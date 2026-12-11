"""
매크로 관제 서버
FastAPI + SQLite + WebSocket
Railway 배포용

환경변수:
  DASHBOARD_PASSWORD  웹 대시보드 비밀번호
  API_KEY             매크로 클라이언트 인증 키 (기본: macro_key_change_me)
  DB_PATH             SQLite 파일 경로 (기본: /tmp/macro_control.db)
  PORT                uvicorn 포트 (Railway 자동 설정)
"""
import os, json, uuid, re, io, zipfile, time, hashlib, hmac, base64, asyncio, sqlite3, sys, math
import database as _database_mod
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, FileResponse, StreamingResponse

from database import (
    init_db, upsert_status, get_all_statuses, get_status, delete_status,
    delete_pc_all_data, clear_acct_rows, get_pc_dump, get_death_counts_since, get_all_death_events,
    insert_command, get_pending_command, get_pending_commands,
    ack_command, cancel_command, get_logs,
    insert_log, insert_logs, log_buffer_put, get_recent_commands, get_command_pc, get_updater_command_pc, latest_command_after,
    set_setting, get_setting,
    upsert_updater_status, get_all_updater_statuses,
    insert_updater_command, get_pending_updater_command, ack_updater_command,
    claim_updater_command_for_fv, finish_updater_command_fv, updater_command_for_fv_id, supersede_updater_command,
    open_fv_claims, maintain_command_tables, heal_reverted_kina, sweep_fv_claims, move_kina_adjust, find_kina_adjust_tids,
    release_updater_command_from_fv, updater_command_status,
    recent_updater_commands,
    pc_clock_get, pc_clock_put, mark_updater_handed,
    upsert_char_info, get_char_info, get_all_char_info, adjust_char_kina, char_info_gen, kina_adjust_row, log_has, KINA_HAND_MIN, fv_notify_get, fv_notify_record, fv_notify_recent, KINA_MAX, KINA_SEQ_MAX, UPDATER_COMMAND_MAX_AGE_SEC,
    upsert_nightmare_progress, get_nightmare_progress, get_all_nightmare_progress,
    upsert_slot_filters, get_slot_filters, get_all_slot_filters,
    tg_map_put, tg_map_get, tg_map_recent, tg_map_delete_pc,
)

# ─────────────────────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────────────────────
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "changeme")
API_KEY            = os.getenv("API_KEY", "macro_key_change_me")
SESSION_TTL        = timedelta(days=7)

# ─── 테넌트(2026-07-25): 비밀번호별 독립 대시보드 ────────────────────────────
# 사용자 설계: "특정 비밀번호로 로그인하면 그 비밀번호 전용 대시보드가 나오게".
#   - 로그인 비밀번호 → 테넌트 결정(세션에 탑재) / 매크로·업데이터 X-Api-Key → 테넌트 결정
#   - 내부 저장 키는 "테넌트::PC-ID" 네임스페이스, 출력 시 벗겨서 노출. DB 스키마 무변경.
#   - "main" = 기존 DASHBOARD_PASSWORD/API_KEY, 접두사 없이 저장 → 기존 함대·데이터 완전 호환.
# 테넌트 추가: Railway env TENANTS_JSON = {"friend1": {"password": "지인비번", "api_key": "지인매크로키"}}
def _load_tenants() -> dict:
    t = {"main": {"password": DASHBOARD_PASSWORD, "api_key": API_KEY, "expires": "",
                  "chat_id": os.getenv("TELEGRAM_CHAT_ID", "").strip()}}
    try:
        extra = json.loads(os.getenv("TENANTS_JSON", "") or "{}")
        for name, v in extra.items():
            name = str(name)
            if not isinstance(v, dict) or name == "main" or NS_SEP in name:
                continue
            t[name] = {"password": str(v.get("password", "")),
                       "api_key": str(v.get("api_key", "")),
                       # 기간제(2026-07-26): "expires": "2026-08-31" (KST 그날 23:59까지 유효, 빈값=무기한)
                       "expires": str(v.get("expires", "")),
                       # 텔레그램 단일봇 중계(2026-07-28): 지인마다 봇을 새로 파지 않고
                       # 봇 1개 + 각자의 chat_id로 분리한다. 빈값이면 그 테넌트는 텔레그램 미사용.
                       "chat_id": str(v.get("chat_id", "")).strip()}
    except Exception as e:
        print(f"[TENANTS] TENANTS_JSON 파싱 실패(무시): {e}")
    return t


def tenant_expired(tenant: str) -> bool:
    """기간제 만료 여부 — expires(YYYY-MM-DD, KST 기준 당일 23:59까지 유효). main/빈값은 무기한."""
    exp = (TENANTS.get(tenant) or {}).get("expires") or ""
    if not exp:
        return False
    try:
        # KST(UTC+9) 자정 경계: 만료일 다음날 00:00 KST = 만료일 15:00 UTC
        end = datetime.strptime(exp, "%Y-%m-%d") + timedelta(hours=15)
        return datetime.now(timezone.utc).replace(tzinfo=None) >= end
    except Exception:
        return False   # 형식 오류 시 잠그지 않음 (오타로 지인 전체 정지 방지)


# ─── 렌탈 킬스위치 (2026-08-06) — 기간제 대신 스위치로 즉시 차단 ─────────────
# 저장: main 테넌트 설정 "rental_kill" (테넌트명 콤마/공백 구분 나열, 빈값=전원 해제).
# 반영: lifespan 로드 + POST /setting/rental_kill 즉시 갱신. 볼륨 DB라 재배포에도 유지.
# 온오프(main 세션): POST /setting/rental_kill {"value":"친구A"} / 해제 {"value":""}
KILLED_TENANTS: set = set()
# 차단 테넌트의 '정지 안내' 텔레그램 예외 사용량 (테넌트 → {n, since}) — 시간당 3건 상한
_KILL_TG: dict = {}


def _parse_killed(raw: str) -> set:
    """"친구A, 친구B" → {"친구A","친구B"}. ★콤마로만 구분★ — 테넌트명에 공백이 있어도 통짜로
    취급(리뷰 2026-08-06: split()이 "홍 길동"을 쪼개 영구 킬 불가였음). main은 어떤 입력이
    와도 킬 불가(자기 잠금 방지). 미등록 이름은 무해(아무와도 일치 안 함) — POST 응답이 에코."""
    return {t.strip() for t in (raw or "").split(",")
            if t.strip() and t.strip() != "main"}


def tenant_blocked(tenant: str) -> bool:
    """만료(기간제) 또는 킬스위치 — 세션·API키·WS·로그인 모든 게이트가 이걸 본다."""
    return tenant_expired(tenant) or (tenant in KILLED_TENANTS)


# ─── 은퇴 PC 목록 (2026-09-22) — 카드 삭제(DELETE /status)만으론 안 끝난다.
#   ★INSERT OR REPLACE★ 라 매크로/업데이터가 그 id 로 다시 보고하면 카드가 바로 되살아난다
#   (실측: 삭제 31개 중 5개가 2.5분 뒤 부활). 은퇴 목록에 있으면 보고를 ★저장하지 않고★
#   조용히 200 으로 받아서 매크로가 에러로 재시도 폭주하지 않게 한다.
#   저장: main 테넌트 설정 "retired_pcs" (KILLED_TENANTS 와 같은 콤마 목록 방식).
#   ★네임스페이스 키(nspc) 그대로 저장한다★ — pc_id 단독이 아니라 "PC-02c"/"친구A::PC-02c".
RETIRED_PCS: set = set()


def _parse_retired(raw: str) -> set:
    """콤마로만 구분(테넌트명에 공백이 있을 수 있어 _parse_killed 와 같은 규칙)."""
    return {p.strip() for p in (raw or "").split(",") if p.strip()}


def _retired_list(tenant: str) -> list:
    """이 테넌트의 은퇴 id 목록(원래 이름, ns 벗김) — /status·WS state·push_state 에 실어
    보낸다(2026-09-22). ★왜 필요한가★ 은퇴로 pc_status 행은 지워도, 형제 카드(예: PC-12)가
    여전히 acct_ids 카탈로그(info.txt 전 계정 지도)를 보고하고 있어서 대시보드 JS 가
    「접속한 적 없는 계정」 자리까지 회색 탭으로 계속 그린다 — 그 탭을 JS 쪽에서 걸러야 한다."""
    return sorted(raw for k in RETIRED_PCS for t, raw in [split_ns(k)] if t == tenant)


# ★은퇴 id 수신은 서버 로그 한 줄만(2026-09-22, 주인님 정정)★ — 처음엔 대시보드에
#   경고 배지를 띄웠는데 ★도움이 안 됐고 오탐이었다★: PC-21 은 계정1(abyss)인데
#   매크로가 부팅/WS재연결 때 「형제 계정 char_info 재전송」으로 PC-21d/21e 를
#   실제로 찔러서 뜬 것 — 사람이 할 행동이 없는 신호였다. UI 에는 다시 안 띄운다
#   (buildCard 의 retiredWarnHtml 은 제거). 콘솔 로그만 남기고, ★같은 id 는 한 번만★
#   찍는다(부팅/재연결마다 여러 건 오므로 매번 찍으면 콘솔 스팸).
RETIRED_SEEN: dict = {}   # nspc(은퇴 id) → 마지막 수신 시각(ISO, 로그 중복 억제용)


def _mark_retired_seen(nspc: str) -> None:
    _new = nspc not in RETIRED_SEEN
    RETIRED_SEEN[nspc] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    if _new:
        print(f"[은퇴] {nspc} 로 보고/연결 수신(버림) — 카드는 안 만듦")


# ★은퇴 id 여도 「빠져나오는」 명령은 허용한다(2026-09-22)★ — 안 그러면 은퇴 계정으로
#   켜진 걸 봐도 그 계정에서 못 나온다(사람이 직접 그 PC 앞에 가야 함).
_RETIRED_ESCAPE_CMDS = frozenset(
    {"switch_launcher", "switch_account", "set_account", "find_host"})


# ─── 계정 없음 표시 (2026-09-22) — 은퇴(데이터 삭제)와 다르다: 컴퓨터·업데이터는
#   ★살려두고★ 계정 칸만 강제로 비운다. ★왜 1회성 /report 로는 안 되나★ 매크로가 살아서
#   계속 실제 상태를 보고하면(예: PC-24 idle) 다음 보고가 그 즉시 덮어써 원상복구된다
#   (실측: 스푸핑 직후엔 no_account 였는데 몇 분 뒤 다시 idle·acct_id 로 돌아옴).
#   → 읽을 때마다(_build_full_state_inner) 강제로 덮어써야 한다.
NO_ACCOUNT_PCS: set = set()


def _parse_no_account(raw: str) -> set:
    return {p.strip() for p in (raw or "").split(",") if p.strip()}


def _no_account_list(tenant: str) -> list:
    return sorted(raw for k in NO_ACCOUNT_PCS for t, raw in [split_ns(k)] if t == tenant)


# ─── 정지 계정 (#276, 2026-09-27 주인님 지시) — 운영정책 이용 제한을 받은 ★계정 슬롯★ ───
#   계정없음(NO_ACCOUNT_PCS)과 같은 자리(카드 id = PC + 계정 접미사, 계정1 은 접미사 없음)에 같은 방식으로
#   덮어쓰되(순환·집계에서 빠지는 status 는 no_account 그대로) 카드 라벨은 「정지(OUT)」 이고,
#   ★사람이 보낸 전환 명령도 그 슬롯으로는 안 나간다★(_ban_check_cmd — 대시보드·FV·순환 세 길 전부).
#   설정 `banned_accts` = 콤마 목록(ns 키). 푸는 손잡이 = DELETE /admin/banned_accts/{acct}.
BANNED_ACCTS: set = set()
BANNED_LABEL = "정지(OUT)"
# ★목록이 진짜인가★(프로그램 방 SHARED_ISSUES_아이온2) — 설정 읽기가 실패하면 BANNED_ACCTS 는 빈 집합인데 그건
#   「정지 없음」이 아니라 「모름」이다. 매크로에 loaded=false 로 알려 캐시를 지키게 한다.
_BANNED_LOADED = [False]
# 주인님 #276 원문 대상 10슬롯 — 설정이 ★한 번도 안 쓰였을 때만★ 이 값으로 심는다(한 번 쓰이면 설정이 정본).
BANNED_SEED_276 = ("PC-01b", "PC-04", "PC-10c", "PC-12b", "PC-15", "PC-16", "PC-17b",
                   "PC-22", "PC-22b", "PC-22c")


def _ban_card_id(raw) -> str:
    """「PC-01#2」·「PC-01b」 → 카드 id 「PC-01b」. 못 읽으면 ""."""
    t = str(raw or "").strip()
    n = 1
    if "#" in t:
        t, _, k = t.partition("#")
        if not k.strip().isdecimal():
            return ""
        n = int(k.strip())
        if not 1 <= n <= MAX_ACCT:
            return ""
        t = _base_pc(clean_pc_id(t))
    else:
        t = clean_pc_id(t)
        n = _rot_acct_no(t)
        t = _base_pc(t)
    if not re.fullmatch(r"PC-\d{2,}", t or ""):     # PC-1 처럼 카드에 없는 모양은 받지 않는다(반증 minor)
        return ""
    return t + ("" if n == 1 else ACCT_LABELS[n - 1])


def _banned_list(tenant: str) -> list:
    return sorted(raw for k in BANNED_ACCTS for t, raw in [split_ns(k)] if t == tenant)


def _is_banned(tenant: str, base: str, n: int) -> bool:
    if not base or not 1 <= int(n or 0) <= MAX_ACCT:
        return False
    return ns(tenant, base + ("" if n == 1 else ACCT_LABELS[n - 1])) in BANNED_ACCTS


def _banned_slots(tenant: str, base: str) -> list:
    return [n for n in range(1, MAX_ACCT + 1) if _is_banned(tenant, base, n)]


def _cmd_target_acct(args: dict) -> int:
    """전환 명령이 가려는 계정 번호 — 매크로 loot._swl_restricted 와 같은 순서(chrome_label → label → acct_label, 숫자 라벨도) · 없으면 acct_no. 모르면 0."""
    a = args or {}
    for k in ("chrome_label", "label", "acct_label"):
        v = str(a.get(k) or "").strip().lower()
        if v.startswith("계정"):
            v = v[2:].strip()
        if v.isdecimal() and 1 <= int(v) <= MAX_ACCT:
            return int(v)
        if len(v) == 1 and v in ACCT_LABELS:
            return ACCT_LABELS.index(v) + 1
    try:
        n = int(a.get("acct_no") or 0)
    except (TypeError, ValueError):
        n = 0
    return n if 1 <= n <= MAX_ACCT else 0


BAN_SWITCH_CMDS = ("switch_launcher", "switch_account")   # set_account 는 「카드가 어느 계정인가」 선언뿐이라 막지 않는다(반증 #276-9)


def _cmd_target_accts(args: dict) -> set:
    """전환 명령이 가리키는 계정 번호 ★전부★ — acct_no 와 라벨이 어긋나도(매크로 run_switch 는 acct_no 먼저,
    _swl_restricted 는 라벨 먼저) 어느 하나라도 정지면 거부해야 해서(반증 #276-5)."""
    a = args or {}
    out = set()
    for k in ("chrome_label", "label", "acct_label"):
        n = _cmd_target_acct({k: a.get(k)})
        if n:
            out.add(n)
    n = _cmd_target_acct({"acct_no": a.get("acct_no")})
    if n:
        out.add(n)
    return out


def _ban_check_cmd(tenant: str, pc_id: str, command: str, args: dict) -> tuple:
    """(보낼 args, 거부 사유). 사유가 "" 가 아니면 보내지 않는다.
    전환 3종은 목표 슬롯이 정지면 거부. acct_tour 는 정지 슬롯을 ★빼고★ 보낸다 — accounts 가 없으면
    매크로가 1~MAX_ACCT 전부를 도므로(loot.py acct_tour 기본값) 정지 슬롯을 뺀 목록을 명시해 보낸다."""
    base = _base_pc(clean_pc_id(pc_id or ""))
    slots = _banned_slots(tenant, base)
    if not slots:
        return args, ""
    if command in BAN_SWITCH_CMDS:
        tg = _cmd_target_accts(args)
        hit = sorted(tg & set(slots))
        if hit:
            return args, f"{base} 계정{hit[0]} 은 {BANNED_LABEL} — 전환하지 않습니다(#276)"
        if not tg:      # acct_index 만 온 옛 모양 — 드롭다운 k번째 줄이 정지 계정일 수 있다
            return args, f"{base} 에 {BANNED_LABEL} 계정이 있어 목표 계정 번호(acct_no) 없는 전환은 보내지 않습니다(#276)"
        return args, ""
    if command in ("acct_tour", "find_host"):   # find_host 도 accounts 를 차례로 로그인한다(반증 #276-6)
        raw = (args or {}).get("accounts")
        given = isinstance(raw, (list, tuple)) and bool(raw)
        cur = _rot_acct_no(clean_pc_id(pc_id or ""))
        if given:
            seq = list(raw)
        elif command == "find_host":
            # (재반증 #276-c) 기본 find_host 는 ★지금 계정부터★ 본다(이미 로그인 = 로그인 0회, host_probe._labels).
            #   1부터 채우면 로그인 탐색이 계정1부터 차례로 로그인한다(반복 로그인 = 정지 위험). 지금 계정을 맨 앞에.
            seq = [cur] + [n for n in range(1, MAX_ACCT + 1) if n != cur]
        else:
            seq = list(range(1, MAX_ACCT + 1))
        keep = []
        for x in seq:
            n = _cmd_target_acct({"label": str(x)})
            if not (n and n in slots) or (command == "find_host" and not given and n == cur):
                keep.append(x)
        if not keep:
            return args, f"{base} 순회할 계정이 전부 {BANNED_LABEL}(#276)"
        return {**dict(args or {}), "accounts": keep}, ""
    return args, ""


# ─── 순환 영구 제외 (#460, 2026-10-24 주인님 «다해» — PC-05·PC-09 가 자꾸 다시 무장됨) ───
#   설정 `rot_excluded` = 콤마 목록(ns 키 = 물리 PC, 접미사 없음). _rot_arm 한 곳이 거절하므로 ▶시작(rotate:true)·PageUp 핫키·POST /rotate
#   세 길이 전부 막힌다. 엔진은 이미 무장된 것도 조용히 푼다. 푸는 손잡이 = DELETE /admin/rot_excluded/{pc} (세션=주인님).
ROT_EXCLUDED: set = set()
ROT_EXCLUDED_SEED = ("PC-05", "PC-09")
_ROT_EXCL_LOADED = [False]


def _rot_excluded(tenant: str, pc_id: str) -> bool:
    return ns(tenant, _base_pc(clean_pc_id(pc_id or ""))) in ROT_EXCLUDED


async def _rot_excl_restore() -> bool:
    try:
        raw = await get_setting("rot_excluded")
        if raw is None:                                   # 한 번도 안 쓰였을 때만 씨앗(그 뒤엔 설정이 정본)
            ROT_EXCLUDED.update(ns("main", c) for c in ROT_EXCLUDED_SEED)
            await set_setting("rot_excluded", ",".join(sorted(ROT_EXCLUDED)))
        else:
            ROT_EXCLUDED.update(x.strip() for x in str(raw).split(",") if x.strip())
        _ROT_EXCL_LOADED[0] = True
    except Exception as e:
        print(f"[순환제외] 로드 실패(무시): {e}")
    return _ROT_EXCL_LOADED[0]


async def _banned_restore() -> bool:
    """부팅 복원(#276). 설정이 ★한 번도 안 쓰였으면(None)★ 주인님 #276 대상으로 한 번 심고 저장한다 —
    그 뒤로는 설정이 정본(해제해서 빈 값 "" 이 되면 다시 심지 않는다)."""
    try:
        _ba = await get_setting("banned_accts")
        if _ba is None:
            BANNED_ACCTS.update(ns("main", c) for c in BANNED_SEED_276)
            await set_setting("banned_accts", ",".join(sorted(BANNED_ACCTS)))
            print(f"[정지] #276 첫 심기: {sorted(BANNED_ACCTS)}")
        else:
            BANNED_ACCTS.update(_parse_no_account(_ba))
            if BANNED_ACCTS:
                print(f"[정지] 목록 복원: {sorted(BANNED_ACCTS)}")
        _BANNED_LOADED[0] = True
    except Exception as e:
        print(f"[정지] banned_accts 로드 실패(무시 — loaded=false 로 알린다): {e}")
    return _BANNED_LOADED[0]


MACRO_LIVE_S = 120      # #441 macro_live — 살아 있는 매크로의 서버 수신 나이 실측 최대 47초(하트비트 30초)의 여유


def _blank_acct_fields(_pc: dict) -> None:
    """계정 칸만 비운다(컴퓨터·업데이터 정보는 그대로) — 계정없음·정지 공용."""
    _pc["status"] = "no_account"
    _pc["character"] = ""; _pc["class"] = ""; _pc["chars"] = []
    _pc["acct_id"] = ""; _pc["acct_num"] = 0; _pc["acct_server"] = ""
    _pc["map"] = ""; _pc["map_name"] = ""; _pc["daily_progress"] = []
    _pc["hunt_progress"] = 0.0
    _pc["_total_kina"] = 0
    _pc["dungeon_done_at"] = ""


NS_SEP = "::"
TENANTS: dict = {}
PW_TO_TENANT: dict = {}
KEY_TO_TENANT: dict = {}
CHAT_TO_TENANT: dict = {}


def _init_tenants():
    global TENANTS, PW_TO_TENANT, KEY_TO_TENANT, CHAT_TO_TENANT
    TENANTS = _load_tenants()
    PW_TO_TENANT, KEY_TO_TENANT, CHAT_TO_TENANT = {}, {}, {}
    for name, v in TENANTS.items():
        if v.get("password") and v["password"] not in PW_TO_TENANT:
            PW_TO_TENANT[v["password"]] = name
        if v.get("api_key") and v["api_key"] not in KEY_TO_TENANT:
            KEY_TO_TENANT[v["api_key"]] = name
        if v.get("chat_id") and v["chat_id"] not in CHAT_TO_TENANT:
            CHAT_TO_TENANT[v["chat_id"]] = name


def tenant_chat_id(tenant: str) -> str:
    return (TENANTS.get(tenant) or {}).get("chat_id") or ""


_init_tenants()


_PC_ID_SAFE = re.compile(r"[^A-Za-z0-9가-힣._\- ]")

# ★★계정 개수 — 여기 하나만 고치면 카드 접미사·순환 엔진이 전부 따라간다★★
#
# ★2026-08-24 사고 193★ 주인님이 계정5 를 요청했을 때 '4계정' 가정이 매크로·서버·ops
#   합쳐 ★59곳★ 에 흩어져 있었다. 그중 제일 위험한 게 여기다 —
#   `_base_pc` 가 접미사를 'bcd' 로만 알면 ★PC-20e 를 별개 PC 로 본다★.
#   그러면 순환 엔진이 형제 카드를 못 묶어 계정 전환이 통째로 어긋난다.
#   ★매크로 lc/config.py 의 MAX_ACCT / ACCT_LABELS 와 같은 값이어야 한다★
#   (둘 중 한쪽만 배포하면 어긋난다 — 서버와 exe 를 같이 낸다).
# ★MAX_ACCT 는 9 이하로 유지할 것★ — 라벨 풀이 9글자다. 10 이상이면 ACCT_LABELS[9] 가
#   IndexError 이고, 매크로 쪽 `_INFO_SETTABLE` 의 문자클래스 `[1-N]` 도 같이 깨진다.
MAX_ACCT    = 5
ACCT_LABELS = "abcdefghi"[:MAX_ACCT]   # 계정번호 n ↔ ACCT_LABELS[n-1]
ACCT_SUFFIX = ACCT_LABELS[1:]          # 카드 pc_id 접미사 (계정1 은 접미사 없음)


def acct_no_of_label(lbl) -> int:
    """라벨 → 계정번호. ★모르는 값은 0(없음)★ — 순환 target 판정에 쓰는 쪽 규약."""
    _s = str(lbl or "")
    return (ACCT_LABELS.index(_s) + 1) if (len(_s) == 1 and _s in ACCT_LABELS) else 0


def clean_pc_id(pc_id: str) -> str:
    """★pc_id 화이트리스트 소독(2026-07-27 보안감사).
    pc_id는 화면 텍스트뿐 아니라 onclick="fn('${pc_id}')" 속성과 버그스샷 파일명에까지 들어간다.
    따옴표·꺾쇠·경로문자가 통과하면 XSS와 경로 순회가 동시에 열린다 → 안전 문자만 허용."""
    return _PC_ID_SAFE.sub("_", (pc_id or ""))[:64]


def ns(tenant: str, pc_id: str) -> str:
    """테넌트 네임스페이스 키. main은 접두사 없음(기존 데이터 호환). pc_id는 화이트리스트 소독."""
    pc_id = clean_pc_id(pc_id).replace(NS_SEP, "_")
    return pc_id if tenant == "main" else f"{tenant}{NS_SEP}{pc_id}"


def split_ns(key: str) -> "tuple[str, str]":
    """저장 키 → (테넌트, 원래 pc_id). 접두사 없으면 main."""
    if key and NS_SEP in key:
        t, p = key.split(NS_SEP, 1)
        return t, p
    return "main", (key or "")


def ns_of(key: str) -> str:
    return split_ns(key)[0]

# 프로세스 시작마다 고유 — 대시보드가 /ping으로 폴링해 값이 바뀌면 "서버 재시작"으로 보고 자동 새로고침.
SERVER_BOOT_ID     = uuid.uuid4().hex
SERVER_BOOT_TS     = time.time()   # /health 업타임 계산용 (자발 재시작 원인 추적, 2026-07-25)
# ★★어느 '코드'가 떠 있는지 (2026-08-18)★★ — boot/uptime 으로는 알 수 없다.
#   실사고: 서버 커밋 2개(스프레드 헤더·계정전환 통합)를 푸시하고 재배포를 기다렸는데
#   Railway 가 안 받았다. uptime 은 계속 흘러서 '살아 있음' 으로만 보였고, 결국
#   ★서빙되는 HTML 에서 함수 이름을 grep★ 해서야 옛 빌드인 걸 알았다.
#   → 자기 소스의 sha256 앞 8자리를 내보낸다. 로컬에서 같은 값을 계산해 대조하면
#     "내 코드가 떠 있나?" 가 curl 한 방으로 끝난다. 수동 관리가 필요 없다(자동 계산).
#   로컬 대조:  ★`web/.claude/ops/servercode.py`★ 한 줄 (2026-09-09 정정).
#     작업트리 파일을 sha256 하면 ★윈도우에서 틀린 답★ 이 날 수 있다 — 작업트리가 CRLF 로 체크아웃돼
#     있으면 서버(리눅스)는 LF 바이트라 같은 커밋인데 지문이 다르다(2e02daf7 vs fed5846f 실측, 사고 522 때).
#     servercode.py 는 `git show HEAD:server/main.py` 의 ★커밋된 바이트★ 로 잰다.
try:
    with open(os.path.abspath(__file__), "rb") as _cf:
        SERVER_CODE_ID = hashlib.sha256(_cf.read()).hexdigest()[:8]
except Exception:
    SERVER_CODE_ID = "unknown"

# ==============================================================================
# ★★계측 - 서버가 굳는 것을 잰다 (2026-09-10 주인님 지시)★★
#
#   ★주인님★ 「대시보드에서 명령보내면 프로그램한테 닿는게 너무느린데?」
#
#   ★실측된 모양 (2026-09-10 02:39~02:47)★ - 경로가 느린 게 아니다.
#     · 명령 배달은 평소 ★0~2초★ 다(최근 20건 중 14건).
#     · 그런데 서버가 ★주기적으로 통째로 굳는다★ - 아무 일도 안 하는 `/ping` 이
#       7.7초, 같은 구간 `/status` 가 130초 걸렸다.
#     · 굳는 동안 ★전 함대 WS 가 한꺼번에 끊긴다★ (PC-10·19·16b 가 같은 10초 안에).
#       매크로 ping 응답 한도가 10초라, 루프가 그보다 오래 굳으면 전부 동시에 떨어진다.
#     · 살아있는 매크로 24대 중 WS 보유가 ★정상 18대 → 굳는 동안 1대★.
#
#   ★원인을 짐작하지 않고 잰다★ - 굳은 시각·길이를 남기고, 무거운 함수의 호출수와
#   누적 시간을 센다. 다음에 굳을 때 ★무엇이 그 자리에 있었는지★ 를 본다.
#   ★이 블록은 아무것도 안 고친다. 재기만 한다.★  보는 곳: GET /diag/perf (세션)
# ==============================================================================
STALL_MIN_S = 1.0      # 이만큼 늦게 깨어나면 '굳었다'로 적는다
STALL_KEEP = 300       # 굳음 기록 보관 개수(링)
_STALLS: list[dict] = []
_PERF: dict[str, dict] = {}


def _perf_slot(name: str) -> dict:
    d = _PERF.get(name)
    if d is None:
        d = _PERF[name] = {"n": 0, "ms_total": 0.0, "ms_max": 0.0, "ms_last": 0.0}
    return d


def _perf_note(name: str, ms: float) -> None:
    d = _perf_slot(name)
    d["n"] += 1
    d["ms_total"] += ms
    d["ms_last"] = ms
    if ms > d["ms_max"]:
        d["ms_max"] = ms
        # ★최대가 ★언제★ 났는지(2026-09-23)★ — 운영 push_state 최대 11,734ms 가 한 번 찍혔는데
        #   시각이 없어 재배포·GitHub 지연·느린 소켓 중 무엇과 겹쳤는지 대조할 수 없었다.
        d["ms_max_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()) + "Z"


def _perf_count(name: str, n: int = 1) -> None:
    _perf_slot(name)["n"] += n


# ==============================================================================
# ★★매크로 WS 가 왜 끊기는지 잰다 (2026-09-10) — ★굳음 가설이 반증된 뒤★★★
#
#   ★내가 세운 가설★ 「이벤트 루프가 10초 넘게 굳어서 매크로 ping 이 시간초과 →
#   전 함대가 동시에 떨어진다」. 그럴듯했고 정황도 맞았다(/ping 7.7초와 같은 구간).
#
#   ★그런데 계측이 그 가설을 깼다 (03:46 실측)★
#     굳음 ★0건★ 인데 WS 가 24 → 6 → 14 → 2 → 0 → 4 로 계속 무너진다.
#     ★루프는 안 굳는데 연결만 죽는다.★ 즉 원인은 루프 blocking 이 아니다.
#     (내가 만든 계측이 내 가설을 깼다 — 이게 계측을 먼저 넣은 이유다, §A8)
#
#   ★그래서 다음 재료를 잰다 — 또 짐작하지 않는다★
#     · 끊긴 ★이유★ (WebSocketDisconnect 인가 서버 예외인가 — 지금은 둘 다 삼킨다)
#     · 연결이 ★얼마나 살았나★ (수명이 한 값에 몰리면 그건 프록시 타임아웃이다)
#     · ★몇 개가 같은 초에★ 끊겼나 (동시성이 진짜인지 수로 확인)
# ==============================================================================
WS_EVENT_KEEP = 400
_WS_CLOSES: list[dict] = []          # 최근 끊김 기록
_WS_ACCEPTS = [0]                    # 누적 접속 수
_WS_EVICTED = [0]                    # 새 연결이 밀어낸 옛 연결 수
_WS_KEPT = [0]                       # ★옛 핸들러가 새 연결을 안 지우고 넘어간 횟수★
                                     #   (이 수가 곧 예전 회귀가 일어났을 횟수다)


def _ws_life_bucket(sec: float) -> str:
    for lim, name in ((10, "<10s"), (30, "10-30s"), (60, "30-60s"),
                      (120, "60-120s"), (300, "120-300s")):
        if sec < lim:
            return name
    return ">300s"


# ★느린 대시보드 전송·대시보드 WS 끊김을 따로 남긴다(2026-09-23 반응속도 조사)★ — 운영 push_state
#   최대 11,734ms 는 「느린 대시보드 소켓 하나」 로 재현됐지만(로컬: 4KB/s 로 읽는 소켓 → 9,219ms)
#   운영에서 ★어느 소켓이·언제★ 였는지는 남은 게 없었다. 매크로 끊김(_WS_CLOSES)과 섞으면
#   매크로 끊김 통계(ws_why·left)가 흐려지므로 링을 따로 둔다. 개인정보는 안 남긴다(브라우저 종류만).
SLOW_SEND_MS = 1000
_SLOW_SENDS: list = []
_DASH_CLOSES: list = []


def _ua_of(ws) -> str:
    try:
        return str((ws.headers or {}).get("user-agent") or "")[:60]
    except Exception:
        return ""


def _note_slow_send(ws, ms: float, nbytes: int, kind: str) -> None:
    if ms < SLOW_SEND_MS:
        return
    _SLOW_SENDS.append({"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
                        "ms": round(ms), "bytes": nbytes, "kind": kind, "ua": _ua_of(ws)})
    del _SLOW_SENDS[:-40]


def _note_dash_close(tenant: str, secs: float, why: str, ws=None) -> None:
    _DASH_CLOSES.append({"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
                         "tenant": tenant, "secs": round(secs, 1), "why": why, "ua": _ua_of(ws)})
    del _DASH_CLOSES[:-40]


# ★#431 (2026-10-03)★ «database is locked» — 예전엔 WS 루프 밖으로 새어 소켓을 닫았다(매크로 WS 400건 중 349건).
WS_DB_RETRY = int(os.getenv("WS_DB_RETRY", "3"))
_DB_LOCKED = {"n": 0, "by": {}, "recent": []}


def _db_is_locked(e: BaseException) -> bool:
    return isinstance(e, sqlite3.OperationalError) and "locked" in str(e).lower()


def _db_locked_note(where: str, e: BaseException) -> None:
    """누가·어디서 잠김에 걸렸나 — /diag/perf db_locked. 잠금을 쥔 쪽은 못 잡아도 걸린 쪽의 마지막 프레임은 남긴다."""
    try:
        import traceback as _tb
        fr = [f for f in _tb.extract_tb(e.__traceback__) if "updater" in f.filename.replace("\\", "/") or f.filename.endswith(("main.py", "database.py", "ocr_label.py"))]
        at = ("%s:%s" % (os.path.basename(fr[-1].filename), fr[-1].name)) if fr else "?"
        _DB_LOCKED["n"] += 1
        k = "%s @ %s" % (where, at)
        if k in _DB_LOCKED["by"] or len(_DB_LOCKED["by"]) < 60:
            _DB_LOCKED["by"][k] = _DB_LOCKED["by"].get(k, 0) + 1
        _DB_LOCKED["recent"].append({"at": datetime.now(timezone.utc).strftime("%H:%M:%S"), "k": k})
        del _DB_LOCKED["recent"][:-20]
    except Exception:
        pass


WS_LOGQ_MAX = int(os.getenv("WS_LOGQ_MAX", "200"))
# ★#432 (2026-10-03) 상태 지연 계측★ «Home 누르면 일시정지가 10초 뒤» — 단계마다 «서버가 받은 시각 − 매크로가 찍은 last_active»
#   PC 마다 시계가 어긋나므로(최대 273초, 주석 «_macro_silent») 절대값 대신 ★PC 별 최소값(시계차+망 바닥)을 뺀 초과분★ 을 센다.
#   stage: recv(WS 에서 받음) · stored(DB 저장 뒤) · send(바뀐 카드가 대시보드 방송에 실림)
_LAG: dict = {"recv": [], "stored": [], "send": [], "recv_all": []}
_LAG_ST: dict = {}        # pc → 마지막으로 본 status 문자열 (전이 판정)
# ★#457★ status 전이 흔적 — «카드가 매크로의 실제 상태를 따라가나» 를 서버가 받은 순서·시각으로 되짚는다.
#   (2026-10-15 PC-01 사망→재개: 아이온2 가 «언제 dead 로 들어와 언제 풀렸나» 를 서버에서 볼 길이 없었다.)
TRAIL_KEEP = 40
TRAIL_PCS_MAX = 200
_TRAIL: dict = {}         # nspc → [전이 dict …] 최근 TRAIL_KEEP 건
_TRAIL_LAST: dict = {}    # nspc → 마지막으로 본 status


def _trail_note(nspc: str, payload: dict, via: str) -> None:
    """status 값이 바뀐 보고만 적는다(하트비트는 안 적는다). 절대 던지지 않는다 — 보고 처리를 막으면 안 된다."""
    try:
        st = payload.get("status")
        prev = _TRAIL_LAST.get(nspc)
        if prev == st:
            return
        if nspc not in _TRAIL_LAST and len(_TRAIL_LAST) >= TRAIL_PCS_MAX:
            return
        _TRAIL_LAST[nspc] = st
        a = _TRAIL.setdefault(nspc, [])
        a.append({"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), "from": prev, "to": st, "via": via,
                  "macro_at": payload.get("last_active"), "slot": payload.get("slot"), "map": payload.get("map"),
                  "progress": payload.get("hunt_progress")})
        del a[:-TRAIL_KEEP]
    except Exception:
        pass
_LAG_SEND_ST: dict = {}   # 카드 → 마지막 방송 때 status
_LAG_BASE: dict = {}      # pc → 최근 raw 최소값들
_LAG_PC: dict = {}        # pc → 최근 recv 초과분
LAG_KEEP = 600


def _lag_parse(s):
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return None


def _lag_note(stage: str, pc: str, last_active) -> None:
    try:
        t = _lag_parse(last_active)
        if t is None:
            return
        raw = time.time() - t
        if stage == "recv_all":
            b = _LAG_BASE.setdefault(pc, [])
            b.append(raw)
            del b[:-30]
        if stage != "recv_all" and pc not in _LAG_BASE:
            return                                  # 바닥(시계차)을 모르면 초과분을 못 낸다 — 0 으로 거짓말하지 않는다
        base = min(_LAG_BASE.get(pc) or [raw])
        ex = max(0.0, raw - base)
        a = _LAG[stage]
        a.append(ex)
        del a[:-LAG_KEEP]
        if stage == "recv":
            p = _LAG_PC.setdefault(pc, [])
            p.append(ex)
            del p[:-60]
    except Exception:
        pass


def _lag_pct(a: list) -> dict:
    if not a:
        return {"n": 0}
    s = sorted(a)
    q = lambda f: round(s[min(len(s) - 1, int(f * len(s)))], 2)
    return {"n": len(s), "p50": q(0.5), "p95": q(0.95), "max": round(s[-1], 2)}


def _lag_report() -> dict:
    byp = sorted(((pc, _lag_pct(v)) for pc, v in _LAG_PC.items()), key=lambda x: -(x[1].get("p95") or 0))[:8]
    return {"note": "초과분(s) = (서버 수신시각 − 매크로 last_active) − 그 PC 최근 30건 최소값. ★recv/stored/send 는 status 값이 바뀐 보고(전이: Home→paused 같은)만★ — "
                    "recv_all 은 30초 하트비트까지 전부(하트비트는 마지막 set_status 때 찍힌 옛 last_active 를 그대로 실어 오므로 최대 30초 늙어 보인다 = 전달 지연이 아님). send=그 전이가 방송에 실린 때",
            "stages": {k: _lag_pct(v) for k, v in _LAG.items()}, "worst_pcs_recv": dict(byp)}


def _ws_note_close(nspc: str, secs: float, why: str) -> None:
    try:
        _WS_CLOSES.append({
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
            "pc": nspc, "secs": round(secs, 1),
            "bucket": _ws_life_bucket(secs), "why": why,
            "left": len(macro_ws_connections),      # 이 끊김 직후 남은 수
        })
        if len(_WS_CLOSES) > WS_EVENT_KEEP:
            del _WS_CLOSES[:-WS_EVENT_KEEP]
    except Exception:
        pass


async def _loop_watchdog() -> None:
    """0.5초마다 깨어나 ★얼마나 늦게 깨어났는지★ 를 잰다 = 이벤트 루프가 굳은 시간.

    ★왜 이 방식인가★ 굳는 동안에는 요청이 아예 안 들어오므로 요청 로그로는 안 잡힌다.
    루프 자신이 늦잠을 잤는지 보는 것이 ★밖에서 세는★ 유일한 방법이다(§A8).
    ★이 재기 자체는 루프를 안 막는다★ - sleep 만 하고 깨어나서 뺄셈 한 번을 한다.
    """
    period = 0.5
    while True:
        t0 = time.monotonic()
        try:
            await asyncio.sleep(period)
        except asyncio.CancelledError:
            return
        _mem_sample_tick(t0)
        late = time.monotonic() - t0 - period
        if late >= STALL_MIN_S:
            try:
                # ★★이 WS 수는 「굳는 동안」이 아니라 ★굳음이 풀린 직후★ 다 (2026-09-10)★★
                #   굳는 동안에는 이 코루틴도 안 돈다. 끊긴 소켓의 정리는 그 뒤에
                #   처리되므로 ★여기 적힌 수는 아직 안 떨어진 것을 포함한다.★
                #   「그때 18대였다」로 읽으면 틀린다 — 시점을 이렇게 적어둔다(§A2 ④).
                _STALLS.append({
                    "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
                    "stall_s": round(late, 2),
                    "macro_ws_after": len(macro_ws_connections),
                    "dash_ws_after": len(manager.active),
                })
                if len(_STALLS) > STALL_KEEP:
                    del _STALLS[:-STALL_KEEP]
                print("[멈춤] 이벤트 루프가 %.1f초 굳었다 (매크로WS %d · 대시보드WS %d)"
                      % (late, len(macro_ws_connections), len(manager.active)))
            except Exception:
                pass
# 세션 서명키.
#   Railway env SESSION_SECRET(랜덤 문자열)을 설정하면 재배포 후에도 쿠키 유효 → 재로그인 불필요.
#   미설정 시 부팅마다 랜덤 → 자동 새로고침은 동작하되 재시작 후 1회 재로그인.
#   ★DASHBOARD_PASSWORD/API_KEY에서 파생하지 않음: 파생하면 토큰 1개 캡처로 비번을 오프라인
#     브루트포스할 수 있고(API_KEY는 클라 PC에 배포돼 노출↑), 이는 랜덤 토큰 대비 보안 회귀.★
_SESSION_SECRET_ENV = os.getenv("SESSION_SECRET", "").strip()
SESSION_SECRET      = (hashlib.sha256(("aion2-session-v1:" + _SESSION_SECRET_ENV).encode()).digest()
                       if _SESSION_SECRET_ENV else os.urandom(32))
BUGS_DIR           = os.getenv("BUGS_DIR", "/data/bugs")
SCREENSHOTS_DIR    = os.getenv("SCREENSHOTS_DIR", "/data/screenshots")
os.makedirs(BUGS_DIR, exist_ok=True)
os.makedirs(SCREENSHOTS_DIR, exist_ok=True)

# ─── 음성 알림(TTS) 합성 설정 ────────────────────────────────────────────────
# 브라우저 내장 음성이 기계음이라 서버에서 신경망 음성을 만들어 내려준다(/tts 참조).
# 기본 톤은 낮고 느리게 — 사용자가 고른 값. 대시보드 ⚙ 슬라이더로 그때그때 덮어쓴다.
TTS_DIR   = os.getenv("TTS_DIR", "/data/tts")
TTS_VOICE = os.getenv("TTS_VOICE", "ko-KR-SunHiNeural")   # edge-tts 한국어 여성 신경망
TTS_RATE  = os.getenv("TTS_RATE", "+25%")    # 빠르게 — 텀이 길면 답답하다는 사용자 지적
TTS_PITCH = os.getenv("TTS_PITCH", "+18Hz")  # 귀엽되 콧소리 안 나는 선
os.makedirs(TTS_DIR, exist_ok=True)

# ─── 텔레그램 단일 봇 중계(2026-07-28) ──────────────────────────────────────
# 왜: BotFather는 계정당 봇 20개 제한인데 PC마다 봇을 팠다. 근본 원인은 getUpdates가
#     '먼저 가져간 쪽만' 메시지를 받는 배타 소비라, 19대가 한 봇을 폴링하면 PC-03이
#     요청한 코드를 PC-11이 낚아채기 때문. → 서버 한 곳만 폴링하고, 받은 코드를
#     이미 있는 명령 큐(captcha_code)로 해당 PC에 꽂아준다. 봇은 영원히 1개면 된다.
# ★토큰은 Railway 환경변수로만 둔다(코드·저장소 금지 — 2026-07-27 보안감사).★
TELEGRAM_BOT_TOKEN   = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
# ★60초 (2026-09-30 주인님 #351→#352 «5분이 아니라 1분이면 끝나요»)★ — 캡차 하나는 1분이면 끝난다. 1800초일 땐 끝난 캡차(PC-02b 22:26)의 대기가 남아
#   22:51 에 온 PC-03b 코드가 «어느 PC인지 알 수 없습니다 … 대기 중: PC-02b, PC-03b» 로 거절됐다.
#   ★60초는 «가장 최근 사진» 부터 센다★ — 리셋(오답 재전송)마다 사진이 새로 나가 tg_map 행이 새 시각으로 쌓인다.
#   매크로가 캡차를 끝내면 POST /telegram/captcha_over/{pc_id} 로 대기를 바로 걷는다(아래).
TG_REPLY_WINDOW      = int(os.getenv("TELEGRAM_REPLY_WINDOW", "60"))  # 답장 없이 코드만 왔을 때 추론 유효시간(초)
TG_CODE_RE           = re.compile(r"^[A-Za-z0-9]{3,16}$")
TG_API               = "https://api.telegram.org/bot"
# 폴러 리스: 인스턴스가 둘 이상 떠도 한 놈만 getUpdates를 잡게(중복 소비 시 메시지 유실)
TG_LEASE_KEY         = "tg_poller_lease"
TG_LEASE_TTL         = 90     # 초 — 소유자가 이 시간 갱신 없으면 다른 인스턴스가 인수
TG_OFFSET_KEY        = "tg_offset"

# ─────────────────────────────────────────────────────────────────────────────
# Session (stateless HMAC 서명 토큰 — 서버 재시작에도 유지됨, 인메모리 저장 X)
#   토큰 형식: base64url(만료ts) "." base64url(HMAC-SHA256(secret, 만료ts))
#   재배포 후에도 SESSION_SECRET이 동일해 쿠키가 계속 유효 → 재로그인 불필요.
# ─────────────────────────────────────────────────────────────────────────────
def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64u_dec(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def new_session(tenant: str = "main") -> str:
    exp = int((datetime.now(timezone.utc) + SESSION_TTL).timestamp())
    payload = f"{exp}:{tenant}".encode()   # 테넌트를 서명 페이로드에 탑재(위조 불가)
    sig = hmac.new(SESSION_SECRET, payload, hashlib.sha256).digest()
    return f"{_b64u(payload)}.{_b64u(sig)}"


def valid_session(token: Optional[str]) -> Optional[str]:
    """유효하면 테넌트명("main" 등) 반환, 아니면 None. 구버전 토큰(만료ts만)은 main으로 인정."""
    if not token or "." not in token:
        return None
    try:
        p_b64, s_b64 = token.split(".", 1)
        payload = _b64u_dec(p_b64)
        sig = _b64u_dec(s_b64)
    except Exception:
        return None
    expected = hmac.new(SESSION_SECRET, payload, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        text = payload.decode()
        if ":" in text:
            exp_s, tenant = text.split(":", 1)
        else:
            exp_s, tenant = text, "main"
        exp = int(exp_s)
    except Exception:
        return None
    if datetime.now(timezone.utc).timestamp() > exp:
        return None
    return tenant if tenant in TENANTS else None


def _require_session(request: Request) -> str:
    """세션 필수 — 없으면 401. (2026-09-12 정리: 똑같은 3줄이 30곳에 있었다)"""
    tenant = check_session(request)
    if not tenant:
        raise HTTPException(status_code=401)
    return tenant


def _require_api_key(request: Request) -> str:
    """매크로 API 키 필수 — 없으면 403. (2026-09-12 정리: 똑같은 3줄이 16곳에 있었다)"""
    tenant = check_api_key(request)
    if not tenant:
        raise HTTPException(status_code=403)
    return tenant


def check_session(request: Request) -> Optional[str]:
    """유효 세션이면 테넌트명 반환(truthy), 아니면 None — 기존 `if not check_session(...)` 호환.
    기간제 만료 테넌트는 기존 세션도 즉시 무효(2026-07-26)."""
    tenant = valid_session(request.cookies.get("session"))
    if tenant and tenant_blocked(tenant):
        return None
    return tenant


_KEY_FAILS: dict = {}          # ip -> {"n": int, "since": float}
KEY_MAX_FAILS = 30             # 창 안 API키 실패 상한 (매크로는 정상이면 거의 실패하지 않음)
KEY_WINDOW = 300.0


def _key_probe_blocked(ip: str, now: Optional[float] = None) -> bool:
    """API키 추측 시도 차단 여부 — 헤더/바디/WS 어디로 오든 같은 카운터를 공유한다.
    `now` 를 주면 그 순간으로 판정한다(check_api_key 가 창 판정과 창 초기화를 ★같은 순간★ 으로 하게 — 2026-09-24 반증)."""
    rec = _KEY_FAILS.get(ip)
    t = time.time() if now is None else now
    return bool(rec and t - rec["since"] <= KEY_WINDOW and rec["n"] >= KEY_MAX_FAILS)


def _key_probe_failed(ip: str):
    now = time.time()
    rec = _KEY_FAILS.get(ip)
    if not rec or now - rec["since"] > KEY_WINDOW:
        rec = {"n": 0, "since": now}
        _KEY_FAILS[ip] = rec
    rec["n"] += 1
    if rec["n"] == KEY_MAX_FAILS:
        print(f"[SECURITY] API키 추측 누적 → {ip} {int(KEY_WINDOW)}초 차단")
    if len(_KEY_FAILS) > 5000:
        for kk in [kk for kk, vv in _KEY_FAILS.items() if now - vv["since"] > KEY_WINDOW][:2000]:
            _KEY_FAILS.pop(kk, None)


def _ct_eq(supplied, secret) -> bool:
    """★상수시간 비교는 바이트로 (2026-09-23)★ — str 끼리 compare_digest 는 비ASCII 한 글자에
    TypeError(=500)였다(로그인·키·/license·WS·/check). str 이 아니면(숫자·목록) 그냥 불일치."""
    if not isinstance(supplied, str) or not isinstance(secret, str):
        return False
    return hmac.compare_digest(supplied.encode("utf-8", "replace"), secret.encode("utf-8", "replace"))


def check_api_key(request: Request) -> Optional[str]:
    """키가 유효하면 소속 테넌트명 반환(truthy), 아니면 None. 만료 테넌트 키는 전면 차단.
    ★키 추측 시도 완화(2026-07-27): 상수시간 비교 + IP별 실패 상한. 이 키가 뚫리면
      남의 PC에 원격명령을 넣을 수 있으므로 로그인만큼 중요하다.★"""
    supplied = request.headers.get("X-Api-Key", "")
    if not supplied:
        # ★키를 안 보낸 요청은 추측이 아니다 (2026-09-23)★ — `check_api_key(...) or check_session(...)`
        #   자리(/setting·/parsec/map)에서 대시보드 새로고침이 실패로 세어져 관제컴 IP 가 잠기고
        #   같은 공인 IP 의 매크로까지 /check·WS 가 막혔다.
        return None
    ip = _client_ip(request)
    now = time.time()
    rec = _KEY_FAILS.get(ip)
    if _key_probe_blocked(ip, now):   # ★잠금 판정 한 곳 (2026-09-24)★ · 아래 창 초기화와 같은 now — 키를 훑는 함수는 전부 이 호출을 먼저(test_key_probe K-4, AST)
        return None            # 실패 폭주 IP는 정답 키여도 창이 끝날 때까지 거부
    tenant = None
    for k, tn in KEY_TO_TENANT.items():
        if _ct_eq(supplied, k):
            tenant = tn
    if tenant and tenant_blocked(tenant):
        # ★킬스위치/만료(2026-08-06): 유효한 키의 '차단'은 추측 실패가 아니다 — 여기서
        #   카운터를 올리면 차단된 PC의 하트비트가 자기 IP를 잠가 /license 확인까지 429가
        #   되고, 클라가 '중지'를 network로 오분류해 48시간 유예를 탄다(즉시 정지 실패).★
        return None
    if not tenant:
        if not rec or now - rec["since"] > KEY_WINDOW:
            rec = {"n": 0, "since": now}
            _KEY_FAILS[ip] = rec
        rec["n"] += 1
        if rec["n"] == KEY_MAX_FAILS:
            print(f"[SECURITY] API키 실패 누적 → {ip} {int(KEY_WINDOW)}초 차단")
        if len(_KEY_FAILS) > 5000:
            for kk in [kk for kk, vv in _KEY_FAILS.items() if now - vv["since"] > KEY_WINDOW][:2000]:
                _KEY_FAILS.pop(kk, None)
        return None
    _KEY_FAILS.pop(ip, None)
    return tenant


# ─────────────────────────────────────────────────────────────────────────────
# WebSocket manager
# ─────────────────────────────────────────────────────────────────────────────
BROADCAST_SEND_TIMEOUT_S = 5.0   # 대시보드 한 소켓에 한 메시지를 넘기는 상한(넘으면 그 소켓만 끊는다)
BROADCAST_WAIT_S = 0.5           # 방송을 부른 쪽이 기다리는 상한 — 나머지 전송은 소켓별로 뒤에서 이어간다
BROADCAST_BACKLOG_MAX = 8        # 한 소켓에 밀린 전송이 이만큼이면 그 소켓은 못 따라오는 것 — 끊는다


WS_HIDDEN_OK = ("alert", "ping")   # #271 숨은 대시보드에도 보내는 방송 종류


class ConnectionManager:
    def __init__(self):
        self.active: list["tuple[WebSocket, str]"] = []   # (대시보드 ws, 테넌트)
        self._locks: dict = {}      # id(ws) → asyncio.Lock — 한 소켓에 동시에 두 번 안 쓰고 순서를 지킨다
        self._backlog: dict = {}    # id(ws) → 아직 안 끝난 전송 수
        self._sent_ver: dict = {}   # id(ws) → 그 소켓에 마지막으로 보낸 상태 판 번호(_FEED ver)
        self._pump: dict = {}       # id(ws) → 상태 펌프 작업(소켓당 하나)
        # ★#271 (2026-09-27 주인님 「라이브 안 쓰는데」)★ 소켓마다 누구인지 + 화면이 숨었는지.
        #   숨은 화면(탭 뒤·창 최소화·크기 0 iframe)엔 상태·로그를 안 보낸다 — 보일 때 전량 한 번.
        #   알림(alert, 소리로 읽는다)·ping 은 숨어도 보낸다(작다).
        self.meta: dict = {}        # id(ws) → {"ip","ua","origin","embedded","hidden","at","tx"}

    async def connect(self, ws: WebSocket, tenant: str = "main", meta: Optional[dict] = None):
        await ws.accept()
        self.active.append((ws, tenant))
        self.meta[id(ws)] = dict(meta or {}, at=time.time(), tx=0)

    def hidden(self, ws: WebSocket) -> bool:
        return bool((self.meta.get(id(ws)) or {}).get("hidden"))

    def watching(self, tenant: str) -> bool:
        """그 테넌트 화면 중 ★보이는 것★ 이 하나라도 있나 — 없으면 상태를 만들지도 않는다."""
        return any(t == tenant and not self.hidden(ws) for ws, t in self.active)

    def set_hidden(self, ws: WebSocket, hidden: bool) -> bool:
        """바뀌었으면 True. 보이게 되면 부른 쪽이 새 판을 만든다 — 숨은 사이 판을 건너뛰었으면
        _state_pump 가 판 번호로 알아서 전량을 보낸다(바로 다음 판일 때만 조각)."""
        m = self.meta.get(id(ws))
        if m is None or bool(m.get("hidden")) == hidden:
            return False
        m["hidden"] = hidden
        return True

    def _tx(self, ws: WebSocket, n: int) -> None:
        m = self.meta.get(id(ws))
        if m is not None:
            m["tx"] = m.get("tx", 0) + n

    def disconnect(self, ws: WebSocket):
        self.active = [(c, t) for c, t in self.active if c is not ws]
        self._locks.pop(id(ws), None)
        self._backlog.pop(id(ws), None)
        self._sent_ver.pop(id(ws), None)
        self._pump.pop(id(ws), None)
        self.meta.pop(id(ws), None)

    def _is_active(self, ws: WebSocket) -> bool:
        return any(c is ws for c, _t in self.active)

    async def _drop(self, ws: WebSocket):
        if not any(c is ws for c, _t in self.active):
            return
        self.disconnect(ws)
        _perf_count("broadcast_dropped")
        ws._dash_drop_why = "dropped(1013 느림)"
        try:
            await asyncio.wait_for(ws.close(code=1013), 1.0)   # 1013 = 잠시 뒤 다시(화면은 3초 뒤 재접속)
        except Exception:
            pass

    async def _send_one(self, ws: WebSocket, msg: str):
        k = id(ws)
        # ★끊긴 소켓엔 자물쇠를 새로 만들지 않는다(2026-09-23 반증 #3 — 누수)★
        if not self._is_active(ws):
            self._backlog.pop(k, None)
            return
        lock = self._locks.setdefault(k, asyncio.Lock())
        try:
            async with lock:
                if not self._is_active(ws):
                    return                                   # 기다리는 사이 이미 끊겼다
                _t0 = time.monotonic()
                await asyncio.wait_for(ws.send_text(msg), BROADCAST_SEND_TIMEOUT_S)
                self._tx(ws, len(msg))
                _note_slow_send(ws, (time.monotonic() - _t0) * 1000, len(msg), "event")
        except Exception:
            await self._drop(ws)
        finally:
            if k in self._backlog:
                self._backlog[k] = max(0, self._backlog[k] - 1)

    async def broadcast(self, data: dict, tenant: str = "main"):
        """해당 테넌트의 대시보드에게만 전송 (테넌트 격리).
        ★차단(킬/만료) 재검사(2026-08-06 감사 major)★ — 예전엔 핸드셰이크 때 한 번만 봐서,
        탭을 열어둔 채 킬을 당하면 HTTP는 401인데 WS로는 실시간 데이터가 계속 흘렀다.
        전송 직전마다 확인하고, 차단이면 그 소켓을 닫는다(다음 재접속은 1008로 막힌다)."""
        if tenant_blocked(tenant):
            for ws, t in list(self.active):
                if t == tenant:
                    self.disconnect(ws)
                    try:
                        await ws.close(code=1008)
                    except Exception:
                        pass
            return
        msg = json.dumps(data, ensure_ascii=False)
        _to_hidden = data.get("type") in WS_HIDDEN_OK          # 숨은 화면에도 가는 것(알림·ping)
        # ★느린 대시보드 하나가 전체를 붙잡지 않게 (2026-09-23 반응속도 실측)★
        #   예전엔 한 소켓씩 ★제한 없이★ 차례로 기다렸다 — 휴대폰·백그라운드 탭처럼 받는 쪽이
        #   느리면 그 await 가 끝날 때까지 다음 대시보드도, 이 방송을 부른 요청(매크로 보고)도
        #   멈췄다(운영 /diag/perf push_state 최대 11,734ms · 로컬 재현 3초 소켓 1개 → 보고 1건 3,016ms).
        #   → 소켓마다 따로(자물쇠로 순서 유지) 보내고, 부른 쪽은 BROADCAST_WAIT_S 까지만 기다린다.
        #     한 통에 BROADCAST_SEND_TIMEOUT_S 를 넘기거나 밀린 게 BROADCAST_BACKLOG_MAX 에 닿은
        #     소켓은 끊는다(화면은 3초 뒤 스스로 재접속해 /ws 초기 상태를 새로 받는다).
        tasks, stuck = [], []
        # ★도는 동안엔 await 하지 않는다(2026-09-23 반증 #3)★ — 중간에 _drop 을 기다리면 그사이
        #   끊긴 다른 소켓의 밀림·자물쇠 기록을 다시 만들어 남겼다. 끊을 것은 모아 뒤에서 끊는다.
        for ws, t in list(self.active):
            if t != tenant or (not _to_hidden and self.hidden(ws)):
                continue
            k = id(ws)
            if self._backlog.get(k, 0) >= BROADCAST_BACKLOG_MAX:
                stuck.append(ws)
                continue
            self._backlog[k] = self._backlog.get(k, 0) + 1
            tasks.append(asyncio.create_task(self._send_one(ws, msg)))
        for ws in stuck:
            await self._drop(ws)
        if tasks:
            await asyncio.wait(tasks, timeout=BROADCAST_WAIT_S)

    # ── 카드 상태 방송(2026-09-23 반응속도 2단계, 아이온2 승인) ─────────────────────
    #   ★상태는 「판」 이다★ — 소켓마다 마지막으로 보낸 판(_sent_ver)만 기억하고, 새 판이 나오면
    #   바로 앞 판을 가진 소켓엔 바뀐 카드만(state_diff), 그 밖(새로 붙음·밀림·재요청)엔 전량(state)을
    #   보낸다. 느린 소켓은 중간 판을 건너뛰고 최신 전량 하나만 받으므로 밀림이 쌓이지 않는다
    #   (예전 방식은 낡은 전량이 줄줄이 쌓여 8통에서 끊겼다 — 반증 #2, 폰에서 45초마다 끊김).
    #   같은 소켓 자물쇠를 쓰므로 로그·알림 방송과 동시에 쓰지 않는다.
    async def publish_state(self, tenant: str = "main"):
        if tenant_blocked(tenant):
            await self.broadcast({"type": "ping"}, tenant)   # 차단 소켓 닫기는 broadcast 한 곳에서
            return
        for ws, t in list(self.active):
            if t != tenant or self.hidden(ws):
                continue
            k = id(ws)
            task = self._pump.get(k)
            if task is None or task.done():
                self._pump[k] = asyncio.create_task(self._state_pump(ws, tenant))

    def resync(self, ws: WebSocket, tenant: str = "main"):
        """화면이 판 번호가 어긋났다고 알리면 다음엔 전량을 보낸다."""
        if self._is_active(ws):
            self._sent_ver[id(ws)] = -1

    async def _state_pump(self, ws: WebSocket, tenant: str):
        k = id(ws)
        try:
            while True:
                if not self._is_active(ws):
                    return
                f = _FEED.get(tenant)
                if not f or f.get("full") is None:
                    return
                v = f["ver"]
                sent = self._sent_ver.get(k, -1)
                if sent >= v:
                    return
                # 판 번호와 본문을 ★같은 순간★ 에 읽는다(사이에 await 없음)
                is_diff = (sent == v - 1 and f.get("diff") is not None)
                msg = f["diff"] if is_diff else f["full"]
                lock = self._locks.setdefault(k, asyncio.Lock())
                async with lock:
                    if not self._is_active(ws):
                        return
                    _t0 = time.monotonic()
                    await asyncio.wait_for(ws.send_text(msg), BROADCAST_SEND_TIMEOUT_S)
                    self._tx(ws, len(msg))
                    _ms = (time.monotonic() - _t0) * 1000
                    _perf_note("state_send", _ms)
                    _note_slow_send(ws, _ms, len(msg), "diff" if is_diff else "full")
                # ★끊긴 소켓엔 적지 않는다(2026-09-23 반증 B2-1)★ — broadcast 가 자물쇠 없이 _drop 하면
                #   disconnect 가 _sent_ver 를 지운 ★뒤에★ 이 줄이 돌아 판 번호가 되살아났다(샘 + id() 재사용 시
                #   새 소켓이 전량 없이 조각부터 받음). 보내는 사이 resync 가 왔으면 전량부터 다시.
                if not self._is_active(ws):
                    return
                if self._sent_ver.get(k, -1) == sent:
                    self._sent_ver[k] = v
                _perf_count("state_diff" if is_diff else "state_full")
                _perf_count("state_bytes_diff" if is_diff else "state_bytes_full", len(msg))
        except Exception:
            await self._drop(ws)


manager = ConnectionManager()

# 매크로 WebSocket 연결 관리
macro_ws_connections: dict[str, WebSocket] = {}   # pc_id → WebSocket
WS_RECONNECT_DRAIN = 8       # 재접속 때 밀린 명령을 한 묶음으로 보내는 상한 — 매크로 HTTP drain(report_module) 과 같은 수
LOG_BATCH_MAX = 50           # POST /log 한 배치에 저장하는 상한 — 넘치면 count/dropped 로 정직하게 답한다

# ★★★'살아있다는 증거' 는 상태보고 하나가 아니다 (2026-08-21 실사고)★★★
#   주인님: "사냥 잘하는데 왜 대시보드에는 오프라인 떠잇는경우는 뭐야?"
#           "지금 사냥돌아가고잇는데 오프라인 뜬다니까? 그걸 잘받게 만들던가"
#
#   ★무슨 일이었나★ 매크로의 상태 push 는 ★해시가 바뀔 때만★ 일어나고,
#   하트비트는 `if not _ws_connected:` 라 ★WS 가 붙었다고 믿으면 아무것도 안 보냈다.★
#   그런데 WS 가 ★반쯤 죽으면★(서버는 끊긴 걸로 보는데 클라는 모름) 그 둘이 겹쳐
#   서버는 몇 분씩 아무것도 못 받는다 → last_active 가 늙어 offline 으로 칠해진다.
#   실측 03:0x — PC-09b·10b·12b·20b 가 사냥 중인데 last_active 199~257초.
#
#   ★고친 방향★ 매크로만 고치면 ★업데이트를 받은 PC만★ 낫는다. 서버가
#   ★어떤 종류든 그 PC에서 온 요청★ 을 생존 신호로 받으면 전 버전이 즉시 낫는다.
#   로그 전송·명령 폴링·ack·리포트 — 전부 그 PC 프로세스가 살아있다는 증거다.
_last_seen: dict[str, datetime] = {}          # nspc → 마지막으로 그 PC에서 뭐라도 온 시각


_LAST_SEEN_MAX = 4000                  # 이만큼 넘으면 정리를 한 번 돈다
_LAST_SEEN_TENANT_MAX = 1000           # 한 테넌트가 차지할 수 있는 최대 칸
_LAST_SEEN_TTL_S = 3600                # seen_fresh 가 묻는 최대 창(900초)보다 넉넉히


def _tenant_cap(d: dict, tenant: str, cap: int, age_key) -> None:
    """★테넌트별 상한 (2026-09-23 B2)★ — 그 테넌트 칸이 cap 을 넘으면 age_key 가 작은(오래된) 것부터 버린다.
    남의 테넌트 칸은 절대 안 건드린다(§A11 — 자원 쪽에서 가른다)."""
    mine = [k for k in d if ns_of(k) == tenant]
    if len(mine) <= cap:
        return
    mine.sort(key=age_key)
    for k in mine[:len(mine) - cap]:
        d.pop(k, None)


def mark_seen(nspc: str) -> None:
    """그 PC에서 어떤 요청이든 왔다 = 살아있다. 오프라인 판정에 쓴다."""
    try:
        _new = nspc not in _last_seen
        _last_seen[nspc] = datetime.now(timezone.utc)
        # ★통째로 clear() 하지 않는다 (2026-09-23 B2-11)★ — 한 테넌트의 id 폭주가 주인 함대의
        #   생존 기록까지 지워 멀쩡한 PC 가 offline 으로 칠해졌다. 만료분 → 그 테넌트 오래된 것 순.
        if _new and len(_last_seen) > _LAST_SEEN_MAX:
            _cut = _last_seen[nspc] - timedelta(seconds=_LAST_SEEN_TTL_S)
            for k in [k for k, v in _last_seen.items() if v < _cut]:
                _last_seen.pop(k, None)
            _tenant_cap(_last_seen, ns_of(nspc), _LAST_SEEN_TENANT_MAX, lambda k: _last_seen[k])
    except Exception:
        pass


_lan_cache_last: dict[str, str] = {}   # nspc → 마지막으로 받은 내부망 주소
LAN_CACHE_KEY = "lan_cache_last"
_lan_cache_dirty = [False]


_LAN_URL_RE = re.compile(r"^http://[\d.]+:\d+/(\?k=[\w-]+)?$", re.ASCII)   # 화면 JS 와 같은 규칙
_LAN_URL_MAX = 200
_LAN_CACHE_TENANT_MAX = 300


def _lan_url_ok(u) -> bool:
    """★내부망 주소 검사 (2026-09-23 B2-7)★ — 매크로는 `http://ip:port/?k=토큰` 만 보낸다(lc/live.py lan_url)."""
    return isinstance(u, str) and len(u) <= _LAN_URL_MAX and bool(_LAN_URL_RE.match(u))


async def _lan_cache_restore() -> None:
    """★재배포 뒤 복원 (2026-09-12 전수조사 B6)★ — CORRIDOR_PROG·_ROT 는 영속인데 이것만
    메모리였다. 매크로가 죽은 PC 는 채워줄 주체가 없어 「내부망 주소 없음」이 돌아왔다
    (2026-08-21 주인님 지적의 재발 경로). 토큰은 재기동 때 바뀌므로 다음 push 가 덮는다."""
    try:
        raw = await get_setting(LAN_CACHE_KEY)
        if raw:
            d = json.loads(raw)
            if isinstance(d, dict):
                _lan_cache_last.update({str(k): v for k, v in d.items() if _lan_url_ok(v)})
                print(f"[lan] 내부망 주소 캐시 복원: {len(_lan_cache_last)}건")
    except Exception as e:
        print(f"[lan] 캐시 복원 실패(무시): {e}")


async def _lan_cache_saver() -> None:
    """바뀐 게 있을 때만 60초마다 저장. 저장 실패는 다음 바퀴에 다시."""
    while True:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            return
        if not _lan_cache_dirty[0]:
            continue
        try:
            # ★직렬화본을 자르지 않는다 (2026-09-23 B2-7)★ — [:200000] 은 깨진 JSON 을 남겨 재기동 때
            #   전 함대 주소가 통째로 사라졌다. 크기는 입구(_lan_url_ok)·테넌트별 상한이 막는다.
            await set_setting(LAN_CACHE_KEY, json.dumps(_lan_cache_last, ensure_ascii=False))
            _lan_cache_dirty[0] = False
        except Exception as e:
            print(f"[lan] 캐시 저장 실패(다음 바퀴에 다시): {e}")


def seen_fresh(nspc: str, secs: int) -> bool:
    t = _last_seen.get(nspc)
    if not t:
        return False
    return (datetime.now(timezone.utc) - t).total_seconds() < secs


# ★B-CQ10 (2026-09-23) WS 로 보낸 명령 id★ — 취소 버튼이 「이미 전달됨」 을 가르는 근거(메모리, 상한 있음).
#   서버 재기동이면 비지만 그땐 예전 동작(pending 이면 취소)으로 돌아갈 뿐이다.
_CMD_DELIVERED: dict = {}
_CMD_DELIVERED_MAX = 4000
# ★B-CQ11 (2026-09-23) 재접속 드레인 상한을 넘는 밀린 명령이 남은 PC★ — 여기 있으면 새 명령을
#   WS 로 새치기 전송하지 않는다(더 오래된 것이 DB 에 남아 있는 동안). 폴링이 오래된 순으로 준다.
_WS_BACKLOG: set = set()
# ★B-CQ11★ 드레인 중인(아직 자리에 안 앉은) 소켓 — 더 새 연결이 오면 이것도 닫아 자리 넘김 규칙을 지킨다.
_WS_DRAINING: dict = {}


def _cmd_mark_delivered(cmd_id) -> None:
    try:
        _CMD_DELIVERED[int(cmd_id)] = time.time()
    except Exception:
        return
    if len(_CMD_DELIVERED) > _CMD_DELIVERED_MAX:
        for _k in list(_CMD_DELIVERED)[:len(_CMD_DELIVERED) // 4]:
            _CMD_DELIVERED.pop(_k, None)


async def send_command_to_macro(pc_id: str, command: str, args: dict, cmd_id: int) -> bool:
    """매크로에 WS로 명령 즉시 전송. 실패 시 False (HTTP fallback 필요)."""
    ws = macro_ws_connections.get(pc_id)
    if ws and pc_id in _WS_BACKLOG:
        # ★B-CQ11★ 더 오래된 pending 이 있으면 새치기하지 않는다 — 없어졌으면 표시를 풀고 보낸다.
        try:
            _old = await get_pending_command(pc_id, all_key=ns(ns_of(pc_id), "all"))
        except Exception:
            _old = None
        if _old is not None and int(_old["id"]) < int(cmd_id):
            return False
        _WS_BACKLOG.discard(pc_id)
        ws = macro_ws_connections.get(pc_id)
    if ws:
        try:
            await ws.send_text(json.dumps({"type": "command", "id": cmd_id, "command": command, "args": args}))
            _cmd_mark_delivered(cmd_id)
            return True
        except Exception:
            # ══════════════════════════════════════════════════════════════
            # ★★내 것일 때만 지운다 (2026-09-11 전수조사)★★
            #   위 `await send_text` 는 ★양보점★ 이다. 그 사이 같은 PC 가 재접속하면
            #   macro_ws_connections[pc_id] 는 ★새 소켓★ 으로 바뀌어 있다.
            #   초판은 무조건 pop 이라 ★옛 소켓의 전송 실패가 살아있는 새 소켓의
            #   자리를 지웠다★ — 2026-09-10 에 핸들러 finally 에서 고친 것과
            #   ★똑같은 부류인데 이 자리를 놓쳤다★(§A15: 같은 부류를 코드로 막아야 끝).
            # ══════════════════════════════════════════════════════════════
            if macro_ws_connections.get(pc_id) is ws:
                macro_ws_connections.pop(pc_id, None)
            else:
                _WS_KEPT[0] += 1
    return False


# ─────────────────────────────────────────────────────────────────────────────
# 텔레그램 단일 봇 중계 — 서버가 유일한 폴러
#
#   ① 매크로가 POST /telegram/photo/{pc} (캡차 스샷, expect_reply=1)
#   ② 서버가 sendPhoto → 돌아온 message_id를 telegram_map에 (message_id → 테넌트::PC) 저장
#   ③ 사용자가 그 메시지에 '답장'으로 코드 입력
#   ④ 서버가 reply_to_message.message_id로 PC를 특정 → 명령 큐에 captcha_code 투입
#   ⑤ 매크로가 기존 WS/폴링으로 수신 → recovery.apply_captcha_code()
#
#   ★보내는 쪽까지 서버가 맡아야 ②의 매핑이 성립한다. 매크로가 직접 보내면
#     서버는 message_id를 모르고, 답장은 어느 PC 것인지 영원히 알 수 없다.★
# ─────────────────────────────────────────────────────────────────────────────
def tg_enabled() -> bool:
    return bool(TELEGRAM_BOT_TOKEN)


# ★#124 알람 지연 실측 (2026-09-24 아이온2 결정)★ — 텔레그램 응답의 `date`(텔레그램 서버가 받은 시각, 초 단위)를
#   ★부른 과제에만★ 돌려준다. tg_send_text/photo 의 모양(반환 = message_id)과 시험 가짜들은 그대로 둔다 —
#   부르는 쪽이 `_TG_RES.set({})` 해 두면 _tg_call 이 성공 때 그 dict 에 date 를 적는다(다른 알람 과제와 안 섞인다).
import contextvars as _ctxv
_TG_RES: "_ctxv.ContextVar[dict | None]" = _ctxv.ContextVar("_TG_RES", default=None)


async def _tg_call(method: str, data: dict | None = None,
                   files: dict | None = None, timeout: float = 20.0) -> dict | None:
    """Bot API 호출. 실패는 None (알림 실패로 본 기능이 막히면 안 된다)."""
    if not tg_enabled():
        return None
    import httpx
    url = f"{TG_API}{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        # ★B-TG4 (2026-09-23) 429 는 딱 한 번 기다렸다 다시★ — 텔레그램이 retry_after 를 주는데
        #   예전엔 None 으로 버려 알람이 조용히 사라졌다. 기다림은 min(retry_after, 5)초 상한.
        #   ★timeout 은 두 번을 합친 전체 예산★ — 다시 보내도 매크로 제한시간(B-TG3)을 못 넘게
        #   남은 시간으로만 보내고, 기다린 뒤 2초도 안 남으면 다시 안 보낸다. 두 번째도 429 면 None.
        _t_end = time.monotonic() + float(timeout)
        _left = float(timeout)
        for _try in range(2):
            async with httpx.AsyncClient(timeout=_left) as cli:
                r = await cli.post(url, data=data or {}, files=files)
            if r.status_code == 429 and _try == 0:
                try:
                    _ra = float(((r.json() or {}).get("parameters") or {}).get("retry_after") or 1)
                except Exception:
                    _ra = 1.0
                _ra = max(0.0, min(_ra, 5.0))
                _left = _t_end - time.monotonic() - _ra     # 기다린 뒤 남는 예산(기다림을 미리 뺀다)
                if _left < 2.0:
                    break
                print(f"[TG] {method} 429 — {_ra:.0f}초 뒤 한 번 더")
                await asyncio.sleep(_ra)
                continue
            break
        if r.status_code != 200:
            print(f"[TG] {method} HTTP {r.status_code}: {r.text[:200]}")
            return None
        js = r.json()
        if not js.get("ok"):
            print(f"[TG] {method} not ok: {str(js)[:200]}")
            return None
        _m = _TG_RES.get()
        if isinstance(_m, dict) and isinstance(js.get("result"), dict):
            _m["date"] = js["result"].get("date")      # #124 — 부른 과제에만
        return js.get("result")
    except Exception as e:
        print(f"[TG] {method} 예외: {e.__class__.__name__}: {e}")
        return None


# ★B-TG3 (2026-09-23) 서버 제한시간 < 매크로 제한시간★ — 매크로는 /telegram/send 를 15초,
#   /telegram/photo 를 40초 기다린다. 서버가 텔레그램을 20·40초 기다리면 매크로가 먼저 포기하고
#   ★자기 봇으로 한 번 더 보내 중복★ 이 된다(서버 것도 늦게 도착). 429 한 번 대기(≤5초)를 더해도
#   매크로보다 짧게 — 10·25초.
TG_TEXT_TIMEOUT  = 10.0
TG_PHOTO_TIMEOUT = 25.0


async def tg_send_text(chat_id: str, text: str) -> int | None:
    res = await _tg_call("sendMessage", {"chat_id": chat_id, "text": text[:3500]},
                         timeout=TG_TEXT_TIMEOUT)
    return (res or {}).get("message_id")


async def tg_send_photo(chat_id: str, caption: str, photo: bytes, filename: str = "shot.png") -> int | None:
    _egress_add("out", "telegram sendPhoto", len(photo or b""))   # 나가는 바이트 계기판(2026-09-26)
    res = await _tg_call("sendPhoto", {"chat_id": chat_id, "caption": caption[:900]},
                         files={"photo": (filename, photo, "image/png")}, timeout=TG_PHOTO_TIMEOUT)
    return (res or {}).get("message_id")


async def _tg_route_code(nspc: str, code: str) -> bool:
    """명령 큐에 captcha_code 투입 + WS 연결돼 있으면 즉시 전달."""
    tenant = ns_of(nspc)
    cmd_id = await insert_command(nspc, "captcha_code", {"code": code})
    await send_command_to_macro(nspc, "captcha_code", {"code": code}, cmd_id)
    try:
        await _push_cmd_history(tenant)
    except Exception:
        pass
    return True


async def _tg_handle_update(u: dict) -> None:
    # ★B-TG1/N2 (2026-09-23) 고친 메시지(edited_message)는 안 받는다★ — 이미 라우팅된 코드를
    #   고치면 그 사이 매핑이 지워져 아래 「대기 PC 하나」 추론이 ★다른 PC★ 로 보낼 수 있다.
    msg = u.get("message") or {}
    chat_id = str(((msg.get("chat") or {}).get("id")) or "")
    text = (msg.get("text") or "").strip()
    if not chat_id or not text:
        return
    # ★모르는 채팅은 통째로 무시 — 봇 주소만 알면 누구나 코드를 꽂을 수 있게 되면 안 된다.
    #   등록 경로: main은 env TELEGRAM_CHAT_ID, 지인은 TENANTS_JSON의 chat_id.★
    tenant = CHAT_TO_TENANT.get(chat_id)
    if not tenant:
        print(f"[TG] 미등록 chat_id 무시: {chat_id}")
        return
    if tenant_blocked(tenant):
        return

    if text.startswith("/"):
        if text.split("@")[0] in ("/start", "/help"):
            await tg_send_text(chat_id,
                               "거탐(캡차) 코드 입력용 봇입니다.\n"
                               "캡차 사진이 올라오면 그 사진에 '답장'으로 코드만 보내주세요.\n"
                               "대기 중인 PC가 하나뿐이면 답장 없이 코드만 보내도 됩니다.")
        return

    # ① 답장이면 그 메시지의 주인 PC로
    target = None
    reply_known = False     # ★B-TG1 보강★ 답장한 메시지가 ★PC 요청이었던★ 메시지인가(처리됨·남의 테넌트 포함)
    reply_id = ((msg.get("reply_to_message") or {}).get("message_id"))
    if reply_id:
        row = await tg_map_get(int(reply_id))
        reply_known = row is not None
        # ★테넌트 교차 차단: 남의 PC 메시지 id를 알아내 답장해도 라우팅되면 안 된다.★
        # ★kind='done' = 이미 코드를 받아 처리된 사진(tg_map_delete_pc) — 그 PC 로도 다시 안 보낸다.★
        if row and ns_of(row["pc_id"]) == tenant and (row.get("kind") or "captcha") != "done":
            target = row["pc_id"]

    code_ok = bool(TG_CODE_RE.match(text))
    pending = await tg_map_recent(chat_id, TG_REPLY_WINDOW)

    # ② 답장이 아니어도 대기 중인 'PC'가 하나뿐이면 그리로 (1대만 쓰는 지인용 편의)
    #    ★행 수가 아니라 PC 수로 센다 — 오답 재전송 때 같은 PC의 사진이 여러 장 쌓이는데,
    #      행 수로 세면 그 흔한 경우에 추론이 죽어버린다.★
    waiting_pcs = {p["pc_id"] for p in pending}
    # ★B-TG1 (2026-09-23) 답장인데 주인을 못 찾으면 추론하지 않는다★ — 예전엔 아래 「하나뿐」
    #   추론으로 떨어져, A 사진에 답장한 정정 코드(A 행은 이미 지워짐)가 ★기다리던 B 로★ 갔다.
    #   사람이 사진을 골라 답장했다는 건 「그 PC」라는 뜻이다 — 다른 PC 로 보내면 안 된다.
    # ★B-TG1 보강 (2026-09-23 병합 반증) 거절은 ★PC 요청이었던 메시지★ 에 단 답장만★ — 초판은 매핑에
    #   없는 답장을 전부 거절해, 봇의 「다시 보내주세요」·expect_reply 없는 알림에 답장한 코드까지
    #   (기다리는 PC 가 하나뿐인데도) 버렸다. 처리된 사진은 이제 행이 kind='done' 으로 남으므로
    #   (tg_map_delete_pc) 「처리된 사진」 과 「처음부터 모르는 메시지」 를 가를 수 있다. 모르는 메시지에 단
    #   답장은 답장 아닌 코드와 같이 아래 「대기 PC 하나」 추론을 탄다.
    if reply_id and target is None and reply_known:
        _names = ", ".join(sorted({split_ns(p)[1] for p in waiting_pcs}))
        await tg_send_text(chat_id, "그 사진은 이미 처리됐거나 만료됐습니다"
                           + (f"\n대기 중: {_names} — 그 PC 의 가장 최근 사진에 답장해 주세요"
                              if _names else ""))
        return
    if target is None and code_ok and len(waiting_pcs) == 1:
        target = next(iter(waiting_pcs))

    if target is None:
        if not pending:
            return          # 대기 중인 요청이 없으면 잡담으로 보고 조용히 넘긴다
        names = ", ".join(sorted({split_ns(p)[1] for p in waiting_pcs}))
        await tg_send_text(chat_id, f"어느 PC인지 알 수 없습니다. 캡차 사진에 '답장'으로 보내주세요.\n대기 중: {names}")
        return
    if not code_ok:
        _mid = await tg_send_text(chat_id, "코드는 영문/숫자 3~16자만 됩니다. 다시 보내주세요.")
        # ★B-TG1 보강 (2026-09-23)★ 이 안내문에 단 답장은 ★그 PC★ 로 — 대기 PC 가 여럿이어도 추론 없이 간다.
        if _mid:
            await tg_map_put(int(_mid), target, chat_id)
        return

    pc_name = split_ns(target)[1]
    await _tg_route_code(target, text)
    await tg_map_delete_pc(target)      # 처리했으니 후보에서 제거 (다음 코드가 오라우팅되지 않게)
    _mid = await tg_send_text(chat_id, f"{pc_name} → 코드 '{text}' 전달했습니다")
    # ★B-TG1 보강 (2026-09-23)★ 「전달했습니다」 에 단 정정 답장은 그 PC 에 대한 것이다 — 처리됨(done)으로
    #   적어 둬야 「모르는 메시지」 로 보고 ★다른★ 대기 PC 하나로 추론하지 않는다(TG1 과 같은 사고).
    if _mid:
        await tg_map_put(int(_mid), target, chat_id, kind="done")
    print(f"[TG] 코드 라우팅: {target} ← {text}")


async def _tg_lease_ok() -> bool:
    """폴러 단독 소유권. Railway가 인스턴스를 둘 띄워도 한 놈만 getUpdates를 잡는다
    (동시에 잡으면 텔레그램이 한쪽에만 주므로 메시지가 랜덤하게 사라진다)."""
    now = time.time()
    raw = await get_setting(TG_LEASE_KEY) or ""
    owner, _, ts = raw.partition(":")
    try:
        age = now - float(ts or 0)
    except ValueError:
        age = 1e9
    if owner and owner != SERVER_BOOT_ID and age < TG_LEASE_TTL:
        return False
    await set_setting(TG_LEASE_KEY, f"{SERVER_BOOT_ID}:{now:.0f}")
    return True


async def _tg_poller() -> None:
    if not tg_enabled():
        print("[TG] TELEGRAM_BOT_TOKEN 미설정 → 중계 비활성")
        return
    me = await _tg_call("getMe", timeout=15.0)
    print(f"[TG] 중계 시작 — bot=@{(me or {}).get('username', '?')} "
          f"chats={list(CHAT_TO_TENANT.keys())}")
    offset: int | None = None
    try:
        saved = await get_setting(TG_OFFSET_KEY)
        offset = int(saved) if saved else None
    except Exception:
        offset = None
    while True:
        try:
            if not await _tg_lease_ok():
                await asyncio.sleep(30)
                continue
            if offset is None:
                # 첫 기동: 밀려 있던 옛 메시지를 재생하지 않도록 커서만 끝으로 옮긴다
                res = await _tg_call("getUpdates", {"offset": -1, "timeout": 0}, timeout=15.0) or []
                offset = (res[-1]["update_id"] + 1) if res else 0
                await set_setting(TG_OFFSET_KEY, str(offset))
                continue
            res = await _tg_call("getUpdates",
                                 {"offset": offset, "timeout": 30, "allowed_updates": '["message"]'},
                                 timeout=45.0)
            if res is None:
                await asyncio.sleep(5)
                continue
            for u in res:
                offset = max(offset, int(u.get("update_id", 0)) + 1)
                try:
                    await _tg_handle_update(u)
                except Exception as e:
                    print(f"[TG] update 처리 예외: {e.__class__.__name__}: {e}")
            if res:
                await set_setting(TG_OFFSET_KEY, str(offset))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[TG] 폴러 예외: {e.__class__.__name__}: {e}")
            await asyncio.sleep(10)


# ─────────────────────────────────────────────────────────────────────────────
# 디스크 영속 프로브 (2026-07-28 실사고)
#   증상: 재시작마다 창고키나 합계가 뚝 떨어지고 버그 스샷·로그·악몽진행도가 사라짐.
#   원인: /data 가 Railway 볼륨이 아니라 컨테이너 임시 디스크였다. DB도 스샷도 휘발.
#         살아 있는 매크로는 WS 재연결 때 char_info를 다시 올려 되살아나지만,
#         매크로가 죽은 PC는 되살릴 주체가 없어 그 PC 재산이 합계에서 통째로 빠진다.
#   ★경로만 보고 '/data니까 볼륨이겠지' 하고 판정하면 안 된다(그렇게 짰다가 틀렸다).
#     부팅마다 마커를 남기고, 다음 부팅에서 그 마커가 살아있는지로 '실제로' 확인한다.★
# ─────────────────────────────────────────────────────────────────────────────
VOLUME_DIR = os.path.dirname(os.getenv("DB_PATH", "") or "/data/macro_control.db") or "/data"
_VOL_PROBE = os.path.join(VOLUME_DIR, ".persist_probe.json")
VOLUME_PERSISTED: Optional[bool] = None      # None = 아직 판정 전
VOLUME_PREV: dict = {}


def _probe_volume() -> None:
    global VOLUME_PERSISTED, VOLUME_PREV
    prev = {}
    try:
        with open(_VOL_PROBE, encoding="utf-8") as f:
            prev = json.load(f) or {}
    except Exception:
        prev = {}
    VOLUME_PREV = prev
    VOLUME_PERSISTED = bool(prev.get("boot") and prev["boot"] != SERVER_BOOT_ID)
    try:
        os.makedirs(VOLUME_DIR, exist_ok=True)
        with open(_VOL_PROBE, "w", encoding="utf-8") as f:
            json.dump({"boot": SERVER_BOOT_ID,
                       "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")}, f)
    except Exception as e:
        print(f"[VOL] 프로브 기록 실패: {e}")
    if VOLUME_PERSISTED:
        print(f"[VOL] {VOLUME_DIR} 영속 확인 (이전 boot={prev.get('boot','?')[:8]} @ {prev.get('at')})")
    else:
        print(f"[VOL] ★{VOLUME_DIR} 가 재시작마다 초기화된다★ — Railway 볼륨을 {VOLUME_DIR}에 "
              f"마운트해야 DB·버그스샷·OCR 학습크롭이 살아남는다 "
              f"(첫 부팅이면 다음 재시작 때 확정된다)")


# ─────────────────────────────────────────────────────────────────────────────
# Lifespan
# ─────────────────────────────────────────────────────────────────────────────
async def _cmd_table_maint() -> None:
    await asyncio.sleep(20)            # 헬스체크·첫 보고가 먼저
    try:
        r = await maintain_command_tables()
        print(f"[DB] 명령 표 정리 commands -{r['commands']} updater_commands -{r['updater_commands']} 인덱스 {r['index']}")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"[DB] 명령 표 정리 실패(무시, 다음 부팅에 다시): {e}")
    while True:          # ★팜뷰 claim «모름» 판정을 모든 PC 에 (배포 반증 3차 H7 — 업데이터가 죽은 PC 도)★
        await asyncio.sleep(30)
        try:
            await _fv_claim_sweep_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[FV] claim 정리 실패(다음 30초에 다시): {e}")


async def _fv_claim_sweep_once() -> list:
    _quiet = (time.monotonic() - _FV_LAST_SEEN[0]) > FV_QUIET_SEC
    rows = await sweep_fv_claims(_quiet)
    for _x in rows:
        _fv_q_drop_ucmd(_x["id"])
        try:
            await insert_log(_x["pc_id"], "WARNING",
                             f"[팜뷰] 업데이터 명령 {_x['command']}(#{_x['id']}) — 팜뷰가 집었는데 결과가 안 왔습니다. "
                             f"실행됐는지 모름 → 다시 보내지 않았습니다(필요하면 다시 누르십시오)")
        except Exception:
            pass
    return rows


def _worker_warning(env=None, argv=None) -> str:
    """★프로세스가 둘 이상이면 경고 글 (2026-09-24 아이온2 반증 #2)★ — FV 스냅샷 캐시·폴백 세대(database.char_info_gen)·
    WS 연결·순환 엔진(_ROT)·잠금 칸이 전부 ★프로세스 안★ 상태다. 워커가 둘이면 판매 차감을 한 워커가 받고 다른 워커가 옛 캐시를
    120초까지 줄 수 있다. uvicorn 은 `--workers` 기본값을 $WEB_CONCURRENCY 에서 읽으므로 Railway 변수 하나로 조용히 늘 수 있다.
    돌려주는 값: 경고 문장(한 워커면 "")."""
    env = os.environ if env is None else env
    argv = sys.argv if argv is None else argv
    for k in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_WORKERS"):
        try:
            n = int(str(env.get(k) or "").strip())
        except ValueError:
            continue
        if n > 1:
            return f"{k}={n} — 워커가 {n}개면 FV 스냅샷 캐시·창고키나 세대·WS·순환 상태가 워커마다 따로다(옛 창고키나가 보일 수 있다)"
    a = [str(x) for x in (argv or [])]
    for i, x in enumerate(a):
        v = a[i + 1] if x == "--workers" and i + 1 < len(a) else (x.split("=", 1)[1] if x.startswith("--workers=") else None)
        if v is not None:
            try:
                n = int(v)
            except ValueError:
                continue
            if n > 1:
                return f"--workers {n} — 워커가 {n}개면 FV 스냅샷 캐시·창고키나 세대·WS·순환 상태가 워커마다 따로다"
    return ""


@asynccontextmanager
async def lifespan(app: FastAPI):
    _probe_volume()
    _ww = _worker_warning()
    if _ww:
        for _ in range(3):               # ★크게★ — 배포 로그에서 한 줄은 묻힌다
            print(f"★★★ [경고] 서버 프로세스가 둘 이상입니다: {_ww} — Railway 에서 WEB_CONCURRENCY 를 지우거나 1 로 ★★★",
                  flush=True)
    await init_db()
    # ★되돌려진 창고키나 부팅 복구 (2026-09-23 P0 v3)★ — 옛 서버가 재전송으로 되살린 판매를 다음 재전송까지
    #   기다리지 않고 지금 고친다. 카드마다 로그 한 줄(A2). 실패해도 부팅은 계속.
    try:
        for _h in await heal_reverted_kina():
            print(f"[팜뷰] 창고 키나 부팅 복구 {_h['pc_id']} {_h['before']:,} → {_h['after']:,} tid={_h['tids']}")
            await insert_log(_h["pc_id"], "info",
                             f"[팜뷰] 창고 키나 부팅 복구 {_h['before']:,} → 장부 다시 적용 {_h['after']:,} "
                             f"(tid {', '.join(_h['tids'])})")
    except Exception as _he:
        print(f"[팜뷰] 창고 키나 부팅 복구 실패(무시): {_he}")
    await _kina_fix_moves()            # 엉뚱한 카드에서 뺀 매니아 판매 옮기기(2026-09-27)
    await _idv_load()                  # 사고 667 본인 확인 보류 — /status 칸이 부팅 직후부터 보이게
    # 렌탈 킬스위치 복원(2026-08-06) — 볼륨 DB의 설정을 부팅 시 메모리로
    try:
        KILLED_TENANTS.update(_parse_killed(await get_setting(ns("main", "rental_kill")) or ""))
        if KILLED_TENANTS:
            print(f"[KILL] 렌탈 킬스위치 복원: {sorted(KILLED_TENANTS)}")
    except Exception as e:
        print(f"[KILL] rental_kill 로드 실패(무시): {e}")
    # 은퇴 PC 목록 복원(2026-09-22) — 볼륨 DB의 설정을 부팅 시 메모리로
    try:
        RETIRED_PCS.update(_parse_retired(await get_setting("retired_pcs") or ""))
        if RETIRED_PCS:
            print(f"[은퇴] 목록 복원: {sorted(RETIRED_PCS)}")
    except Exception as e:
        print(f"[은퇴] retired_pcs 로드 실패(무시): {e}")
    # 계정 없음 목록 복원(2026-09-22)
    try:
        NO_ACCOUNT_PCS.update(_parse_no_account(await get_setting("no_account_pcs") or ""))
        if NO_ACCOUNT_PCS:
            print(f"[계정없음] 목록 복원: {sorted(NO_ACCOUNT_PCS)}")
    except Exception as e:
        print(f"[계정없음] no_account_pcs 로드 실패(무시): {e}")
    await _banned_restore()            # 정지 계정(#276)
    await _rot_excl_restore()          # 순환 영구 제외(#460)
    await _corridor_restore()          # 회랑 진행 스냅샷 복원(2026-08-07)
    await _lan_cache_restore()         # 내부망 주소 캐시 복원(2026-09-12)
    await _abyss_restore()             # 어비스 수익 오늘 합계 복원(2026-09-23 장부 #104)
    tg_task = asyncio.create_task(_tg_poller()) if tg_enabled() else None
    # ★계정 자동순환 엔진 (2026-08-20)★ — 무장된 PC 가 하나도 없으면 아무 일도 안 한다.
    rot_task = asyncio.create_task(_rot_engine())
    # ★효율 저하 감시 (2026-08-24 주인님 지시)★ — 순환 무장과 무관하게 항상 돈다.
    eff_task = asyncio.create_task(_eff_watch())
    # ★루프 굳음 감시 (2026-09-10 주인님 지시)★ - 재기만 한다, 아무것도 안 고친다.
    wd_task = asyncio.create_task(_loop_watchdog())
    lan_task = asyncio.create_task(_lan_cache_saver())
    # ★명령 표 정리·인덱스는 부팅 ★뒤★ 백그라운드로 (2026-09-23 배포 반증 #6)★ — init_db 안에서 하면 큰 표에서
    #   Railway healthcheckTimeout(10초)을 넘긴다. 나눠 지우고 사이사이 쉰다.
    maint_task = asyncio.create_task(_cmd_table_maint())
    abyss_task = asyncio.create_task(_abyss_saver())
    bugsweep_task = asyncio.create_task(_bug_sweeper())     # #271 버그스샷 나이 정리
    ka_task = asyncio.create_task(_dash_keepalive())         # #271 숨은 대시보드 ping
    scout_task = asyncio.create_task(_scout_loop())          # #288 🔭 스카우터 알람(서버 안)
    stflush_task = asyncio.create_task(_database_mod.status_flush_loop())   # #432-d 상태 보고 모아 저장
    logflush_task = asyncio.create_task(_database_mod.log_flush_loop())     # #434 WS 로그 모아 저장
    await _database_mod.keeper_open()                                       # #434 마지막 연결 닫힘 체크포인트 방지
    seed_task = asyncio.create_task(_database_mod.seed_hot_task())          # #438-b /data 상태 표 → 뜨거운 DB (앱이 뜬 뒤 백그라운드)
    snap_task = asyncio.create_task(_database_mod.hot_snapshot_loop())      # #438-b 5분마다 뜨거운 상태 표 → /data
    try:
        yield
    finally:
        # ★재배포 순간을 로그에 남긴다(2026-09-23)★ — uvicorn 이 SIGTERM 에 모든 WS 를 1012 로
        #   닫는다. Railway 로그에서 이 줄과 화면·매크로의 1012 시각을 대조하면 재배포인지 가른다.
        try:
            print(f"[shutdown] boot={SERVER_BOOT_ID[:8]} uptime={int(time.time() - SERVER_BOOT_TS)}s "
                  f"macro_ws={len(macro_ws_connections)} dash_ws={len(manager.active)} "
                  f"mem_last={_MEM_SERIES[-1] if _MEM_SERIES else None}", flush=True)
        except Exception:
            pass
        for _t in (tg_task, rot_task, eff_task, wd_task, lan_task, maint_task, abyss_task, bugsweep_task, ka_task, scout_task, stflush_task, logflush_task, seed_task, snap_task):
            if _t:
                _t.cancel()
                try:
                    await _t
                except (asyncio.CancelledError, Exception):
                    pass
        try:
            await asyncio.wait_for(_database_mod.snapshot_hot_to_main(), 6)     # #438-b 종료 전 한 번 — 다음 배포가 더 새 카드로 시작(느리면 포기)
        except Exception:
            pass
        try:
            await _database_mod.flush_statuses()      # #432-d 모아 둔 상태 보고를 종료 전에 한 번 더 저장
        except Exception as _fe:
            print(f"[종료] 상태 flush 실패: {_fe}")
        try:
            await _database_mod.flush_logs()          # #434 모아 둔 로그 줄
        except Exception as _fe:
            print(f"[종료] 로그 flush 실패: {_fe}")
        if _abyss_dirty[0]:                # 모아 두던 gain 을 재배포 전에 한 번 더 저장
            await _abyss_persist()
        await _database_mod.keeper_close()


app = FastAPI(lifespan=lifespan, title="혼종 사령부 — AION2 관제")


@app.exception_handler(UnicodeEncodeError)
async def _unicode_400(request: Request, exc: UnicodeEncodeError):
    """★짝 없는 UTF-16 대리 문자(\\ud800 등) = 400 (반증 v2 #4)★ — JSON 은 받아 주지만 SQLite 에 쓰는 순간
    UnicodeEncodeError 로 500 이었다(kina_adjust tid·why, char_info 캐릭 이름 …). 트랜잭션은 되돌려진다 — 모양만 400.
    팜뷰 에러 모양(ok:false·error·err·code — _fv_err 와 같다, v4 반증 B5)과 대시보드 모양(detail)을 같이 싣는다."""
    _m = "문자열에 짝 없는 대리 문자(\\ud800~\\udfff)가 있습니다"
    return JSONResponse({"ok": False, "error": _m, "err": _m, "code": 400, "detail": _m}, status_code=400)


# ★요청 본문 크기 상한 (2026-09-23)★ — 상한이 핸들러 안(★다 읽은 뒤★)에만 있어서 무인증 /check 에
#   300MB 를 보내면 통째로 RAM 에 올렸다. 자원(본문) 쪽에서 막는다(§A11) — Content-Length 로 먼저,
#   청크 전송은 읽으면서 센다. 정상 최대: 스크린샷 JSON(base64 12MB 상한)·버그/텔레그램 PNG 8MB.
BODY_CAP_DEFAULT = 16 * 1024 * 1024
BODY_CAP_SMALL = 1024 * 1024       # 무인증 입구 — /check(이미지 해시 484개 ≈ 50KB 실측)·/license·/auth/login
BODY_CAP_SMALL_PATHS = ("/check", "/license", "/auth/login")


class _BodyTooLarge(Exception):
    pass


class _BodyCapMiddleware:
    def __init__(self, app):                # starlette 가 app= 키워드로 넘긴다
        self.app = app

    @staticmethod
    async def _reject(send):
        body = b'{"detail":"request body too large"}'
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        cap = BODY_CAP_SMALL if scope.get("path") in BODY_CAP_SMALL_PATHS else BODY_CAP_DEFAULT
        for k, v in scope.get("headers") or ():
            if k == b"content-length":
                try:
                    if int(v) > cap:
                        return await self._reject(send)
                except ValueError:
                    pass
        seen, started = [0], [False]

        async def _recv():
            msg = await receive()
            if msg.get("type") == "http.request":
                seen[0] += len(msg.get("body") or b"")
                if seen[0] > cap:
                    raise _BodyTooLarge()
            return msg

        async def _send(m):
            if m.get("type") == "http.response.start":
                started[0] = True
            await send(m)
        try:
            await self.app(scope, _recv, _send)
        except _BodyTooLarge:
            if not started[0]:
                await self._reject(send)


app.add_middleware(_BodyCapMiddleware)


# ★JSON·글자 응답 gzip (2026-09-26 Railway 나가는 바이트)★ — 실측(Railway HTTP 로그 14분): /logs/PC-* 21.6MB·/status 6.3MB·
#   /characters 1.7MB 가 압축 없이 나갔다(대시보드 HTML·FV 경로만 gzip 이었다). 요청이 gzip 을 받는다고 할 때만,
#   이미 인코딩된 것·그림·exe·SSE·1KB 이하·16MB 넘는 것은 그대로. 나가는 바이트 계기판(_EgressMiddleware)보다 ★안쪽★ —
#   계기판이 압축 뒤를 센다(아래 add_middleware 순서가 곧 그것: 나중에 더한 것이 바깥).
import gzip as _gz_mw                                      # noqa: E402
GZIP_MIN, GZIP_MAX = 1024, 16 << 20


class _GzipJsonMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") == "HEAD":
            return await self.app(scope, receive, send)
        acc = b""
        for k, v in scope.get("headers") or ():
            if k == b"accept-encoding":
                acc = v.lower()
        if b"gzip" not in acc:
            return await self.app(scope, receive, send)
        st = {"start": None, "buf": [], "n": 0, "mode": None}   # mode None=모으는 중 · "pass"=그대로

        async def _send(m):
            t = m.get("type")
            if t == "http.response.start":
                hdr = {k.lower(): v for k, v in m.get("headers") or ()}
                ct = hdr.get(b"content-type", b"").lower()
                ok_ct = (ct.startswith(b"application/json") or ct.startswith(b"text/")) and not ct.startswith(b"text/event-stream")
                if (b"content-encoding" in hdr or not ok_ct or m.get("status") in (204, 304)):
                    st["mode"] = "pass"
                    return await send(m)
                st["start"] = m
                return
            if t != "http.response.body" or st["mode"] == "pass":
                return await send(m)
            body = m.get("body") or b""
            st["buf"].append(body)
            st["n"] += len(body)
            more = m.get("more_body", False)
            if st["n"] > GZIP_MAX:                   # 너무 크다 — 모은 것부터 그대로 흘린다
                st["mode"] = "pass"
                await send(st["start"])
                await send({"type": "http.response.body", "body": b"".join(st["buf"]), "more_body": more})
                st["buf"] = []
                return
            if more:
                return
            raw = b"".join(st["buf"])
            start = st["start"]
            if len(raw) < GZIP_MIN:
                await send(start)
                return await send({"type": "http.response.body", "body": raw})
            gz = _gz_mw.compress(raw, 5)
            hs = [(k, v) for k, v in start.get("headers") or () if k.lower() not in (b"content-length", b"vary")]
            vary = [v for k, v in start.get("headers") or () if k.lower() == b"vary"]
            hs += [(b"content-encoding", b"gzip"), (b"content-length", str(len(gz)).encode()),
                   (b"vary", (vary[0] + b", Accept-Encoding") if vary else b"Accept-Encoding")]
            await send({"type": "http.response.start", "status": start["status"], "headers": hs})
            await send({"type": "http.response.body", "body": gz})
        await self.app(scope, receive, _send)


app.add_middleware(_GzipJsonMiddleware)


# ★★나가는 바이트 계기판 (2026-09-26 주인님 «레일웨이 결제 비용이 왜이러냐» — 한 달 $51.62 = 약 1TB 나감)★★
#   Railway 청구는 경로별로 안 나눠 준다 → 앱이 소켓에 넘기는 바이트를 경로 묶음별로 센다(HTTP 본문 · WS 보낸 글자).
#   gzip 은 앱 안에서 하므로 센 값 = 압축 뒤 · WS permessage-deflate(uvicorn) 는 그 뒤라 WS 는 실제보다 크게 잡힐 수 있다.
#   읽기 = GET /diag/egress (main 세션). 값은 부팅 뒤 누적 — 비율은 uptime 으로 나눈다.
_EGRESS: dict = {"since": time.time(), "route": {}, "img": {}, "img_ip": {}, "check_offer": {}, "out": {}, "dl": {}, "pkt": {}}
_EGRESS_KEYS_MAX = 400


def _egress_key(path: str) -> str:
    """경로 묶음 — 이름·PC·서명 같은 가변 조각은 * 로 (종류 수가 불지 않게)."""
    p = [x for x in (path or "/").split("/") if x]
    if not p:
        return "/"
    if p[0] == "api" and len(p) >= 3:
        return "/" + "/".join(p[:3])
    if p[0] in ("diag", "updater", "setting", "check") and len(p) >= 2:
        return "/" + p[0] + "/" + p[1]
    if p[0] == "bugs" and len(p) >= 2 and p[1] == "image":
        return "/bugs/image/*"
    if p[0] == "pkt" and len(p) >= 2:                 # 2026-12-12 — state/unknowns/reader 를 갈라 본다(한 묶음이면 누가 많은지 안 보인다)
        return "/pkt/" + p[1]
    if p[0] == "ws":
        return "/ws/" + p[1] if len(p) >= 2 else "/ws"
    return "/" + p[0] + ("/*" if len(p) > 1 else "")


def _egress_add(table: str, key: str, n: int) -> None:
    t = _EGRESS[table]
    d = t.get(key)
    if d is None:
        if len(t) >= _EGRESS_KEYS_MAX:
            key = "(기타)"
            d = t.get(key)
        if d is None:
            d = t[key] = {"n": 0, "bytes": 0}
    d["n"] += 1
    d["bytes"] += int(n)


class _EgressMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        typ = scope.get("type")
        if typ not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        key = ("WS " if typ == "websocket" else "") + _egress_key(scope.get("path") or "/")
        tot = [0]
        _pk = None
        if typ == "http" and (scope.get("path") or "").startswith("/pkt/"):   # ★2026-12-12★ /pkt 는 누가(IP·UA)·무엇을(메서드·종류) 부르는지 센다
            _h = {k: v for k, v in scope.get("headers") or ()}
            _ip = (_h.get(b"x-forwarded-for", b"").split(b",")[0].strip().decode("latin-1") or (scope.get("client") or ("-",))[0])
            _pk = f"{scope.get('method')} {key} {_ip} {_h.get(b'user-agent', b'-').decode('latin-1')[:36]}"

        async def _send(m):
            t = m.get("type")
            if t == "http.response.body":
                tot[0] += len(m.get("body") or b"")
            elif t == "websocket.send":
                if m.get("bytes") is not None:
                    tot[0] += len(m["bytes"])
                elif m.get("text") is not None:
                    tot[0] += len(m["text"].encode("utf-8", "ignore"))
                if tot[0] >= 1 << 20:          # 오래 사는 WS 는 1MB 마다 흘려 적는다(끊길 때까지 안 기다림)
                    _egress_add("route", key, tot[0])
                    tot[0] = 0
            await send(m)
        try:
            await self.app(scope, receive, _send)
        finally:
            _egress_add("route", key, tot[0])
            if _pk:
                _egress_add("pkt", _pk, tot[0])


app.add_middleware(_EgressMiddleware)


# ─────────────────────────────────────────────────────────────────────────────
# Helper: broadcast current state to all WS clients
# ─────────────────────────────────────────────────────────────────────────────
OFFLINE_TIMEOUT = timedelta(seconds=90)

# ★★매크로 침묵 임계 (사고 355, 2026-08-31)★★
#   업데이터가 살아 있어도 ★매크로가 서버에 닿은 지★ 이만큼 지나면 카드를 오프라인으로 내린다.
#   실측 근거: 살아있는 매크로의 서버 수신 나이 최대 ★47초★ (하트비트 30초 톱니) → 여유 19배.
#   ★매크로가 찍은 시각(last_active)이 아니라 서버가 받은 시각으로 잰다★ — 시계가 PC 마다
#   최대 273초 어긋나 있어서(실측) 그걸로 재면 멀쩡한 PC 가 오프라인이 된다.
MACRO_SILENT_TIMEOUT = 900


def _age_s(ts_str):
    """타임스탬프가 몇 초 전인가. 못 읽으면 None(=모름) — ★모름을 '늙었다'로 읽지 않는다★."""
    if not ts_str:
        return None
    try:
        ts = datetime.fromisoformat(str(ts_str).replace("Z", ""))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds()
    except Exception:
        return None



def _is_stale(updated_at_str: str | None) -> bool:
    """updated_at 타임스탬프가 ★90초★(OFFLINE_TIMEOUT) 이상 지났으면 True.

    ★주석이 거짓말하고 있었다 (2026-08-20 감사)★ — 여기와 아래 base 카드 분기가
    둘 다 '30초' 라고 적혀 있었지만 상수는 90초다. 업데이터 STATUS_INTERVAL 이
    30초이므로 실제 기준은 ★연속 3회 미보고★ 다. 이 숫자로 타이밍을 계산하면 틀린다.
    """
    if not updated_at_str:
        return True
    try:
        ts = datetime.fromisoformat(updated_at_str)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - ts > OFFLINE_TIMEOUT
    except Exception:
        return True

def _fresh(ts_str: str | None, secs: int) -> bool:
    """pc_status 보고가 secs초 이내로 신선한가 (멀티계정 생사 판정 보조, 2026-08-15).
    ★근거★ idle 매크로는 변경-해시 게이트 때문에 수천 초씩 무보고다(실측 5,500초+).
    따라서 '아주 최근 보고'는 살아있다는 확실한 증거다(반대는 성립하지 않는다)."""
    if not ts_str:
        return False
    try:
        ts = datetime.fromisoformat(str(ts_str).replace("Z", ""))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds() <= secs
    except Exception:
        return False


def tenant_bugs_dir(tenant: str) -> str:
    """테넌트별 버그스샷 폴더. main = 기존 루트(호환), 그 외 = 하위 폴더."""
    return BUGS_DIR if tenant == "main" else os.path.join(BUGS_DIR, tenant)


# ==============================================================================
# ★★버그스샷 개수는 캐시한다 (2026-09-10 주인님 지시)★★
#   _build_full_state 는 ★매크로 상태 보고가 올 때마다★ 불린다(24대 = 초당 약 1회).
#   그때마다 버그스샷 폴더를 통째로 훑고 있었다 - 2026-09-10 실측 ★481장★.
#   os.listdir 은 ★동기★ 라 그 동안 이벤트 루프가 멈춘다(다른 요청·WS 핑이 다 밀린다).
#
#   ★목록은 업로드·삭제 때만 바뀐다★ - 그 자리에서 캐시를 버린다(_bug_cache_bust).
#   TTL 은 밖에서 파일이 사라지는 판(수동 정리·prune)을 위한 뒷받침일 뿐이다.
#   ★개수의 뜻은 안 바꿨다★ - 세는 규칙(PC 단위)은 아래 그대로 옮겨왔다.
# ==============================================================================
BUG_COUNT_TTL = 30.0
_BUG_COUNT_CACHE: dict[str, tuple] = {}      # tenant -> (잰 시각, {pc_id: 개수})


_BUG_LIST_CACHE: dict[str, tuple] = {}       # tenant -> (잰 시각, [(fname, size), ...] 최신순)


def _bug_cache_bust(tenant: str) -> None:
    """버그스샷을 올리거나 지운 직후에 부른다 - 다음 조회가 다시 센다.
    (2026-09-12) 개수 캐시와 ★목록 캐시★ 를 같이 버린다 — 둘이 따로 놀면 배지와 목록이 어긋난다."""
    _BUG_COUNT_CACHE.pop(tenant, None)
    _BUG_LIST_CACHE.pop(tenant, None)


def _bug_scan(tenant: str) -> list:
    """폴더를 ★한 번★ 훑어 (fname, size) 를 최신순으로. TTL 안이면 캐시.
    ★2026-09-12★ 예전 _list_bug_files 는 listdir 뒤 파일마다 getsize 를 따로 불렀다
    (481장 = 481 syscall ≈ 20ms, 그것도 ★동기★ 로 루프 위에서). scandir 의 DirEntry.stat
    은 같은 정보를 한 번에 준다. 무효화는 _bug_cache_bust 한 곳."""
    hit = _BUG_LIST_CACHE.get(tenant)
    if hit and (time.monotonic() - hit[0]) < BUG_COUNT_TTL:
        return hit[1]
    bdir = tenant_bugs_dir(tenant)
    rows: list = []
    if os.path.isdir(bdir):
        try:
            with os.scandir(bdir) as it:
                for e in it:
                    if not e.name.endswith(".png") or not e.is_file():
                        continue
                    try:
                        sz = e.stat().st_size
                    except Exception:
                        sz = 0
                    rows.append((e.name, sz))
        except Exception:
            rows = []
    rows.sort(key=lambda r: r[0], reverse=True)
    _BUG_LIST_CACHE[tenant] = (time.monotonic(), rows)
    return rows


def _bug_counts(tenant: str) -> dict:
    hit = _BUG_COUNT_CACHE.get(tenant)
    if hit and (time.monotonic() - hit[0]) < BUG_COUNT_TTL:
        _perf_count("bug_counts_cached")
        return dict(hit[1])      # ★사본을 준다 (2026-09-10)★ 호출부가 캐시를 못 더럽히게

    _t = time.monotonic()
    counts: dict[str, int] = {}
    try:
        bdir = tenant_bugs_dir(tenant)
        if os.path.isdir(bdir):
            for fname in os.listdir(bdir):
                if fname.endswith(".png"):
                    m = re.match(r"^(.+?)_\d{8}_\d{6}_", fname)
                    if m:
                        # ★★버그 스샷은 ★PC 단위★ 다 (2026-08-23 주인님 지적)★★
                        #   주인님: "대시보드에 스크린샷 아직도 컴퓨터 단위아닌거같은데"
                        #   매크로는 파일을 ★베이스 pc_id★ 로 올린다(PC-24_...). 그런데
                        #   그대로 세면 그 수가 ★계정1 카드에만★ 붙는다. 스샷은 그 물리
                        #   PC 의 화면이지 계정의 것이 아니다 - 계정2 카드를 보고 있을
                        #   때도 같은 수가 보여야 한다.
                        #   → 베이스로 세고, 호출부가 모든 계정 카드에 같은 값을 준다.
                        _pid = _base_pc(m.group(1))
                        counts[_pid] = counts.get(_pid, 0) + 1
    except Exception:
        pass
    _perf_note("bug_counts_scan", (time.monotonic() - _t) * 1000)
    _BUG_COUNT_CACHE[tenant] = (time.monotonic(), counts)
    return dict(counts)


def _attach_char_info(card: dict, ci: dict | None) -> None:
    """char_info 한 행을 카드에 붙인다 — 이름 목록·창고키나·수집 시각.
    (2026-09-12 정리: _build_full_state 안에 똑같은 블록이 두 번 있었다 — base 카드용과
     매크로가 죽어 pc_status 가 없는 업데이터 전용 카드용. 규칙은 하나여야 한다, §A12)"""
    # ★_kina_adj_tids (2026-09-27 아이온2, CONTRACTS_대시보드 §14)★ — 이 카드 창고키나에 판독(_kina_read_at) 뒤 들어간 차감 tid. 늘 목록.
    card["_kina_adj_tids"] = list((ci or {}).get("kina_adj_tids") or [])
    if not ci:
        return
    if ci.get("chars"):
        card["chars"] = [c.get("name") or c.get("char_name") or "" for c in ci["chars"]]
    # ★0 도 «앎» 일 수 있다 (2026-09-24 #114 FV8)★ — 예전엔 `if ci.get("total_kina")` 라 전부 판 뒤의 진짜 0 이 None(=모름)으로
    #   나가 팜뷰 mania 의 되돌림 검사가 그 PC 를 건너뛰었다(FV_API: null = 모름). 0 은 ★장부 행이 있을 때만★ 앎이다 —
    #   장부가 없으면 «한 번도 못 읽음» 의 기본값 0(database.get_all_char_info kina_ledger 설명).
    _tk = ci.get("total_kina")
    if _tk or (_tk == 0 and ci.get("kina_ledger")):
        card["_total_kina"] = _tk
    if ci.get("collected_at"):           # 카드 "수집 X분 전" 표시용 (2026-07-25)
        card["_char_collected_at"] = ci["collected_at"]
    if ci.get("kina_read_at"):           # 마지막으로 받아들인 창고 판독(서버 시계) — FV progress.kina_read_age_s (팜뷰 #201 r3d)
        card["_kina_read_at"] = ci["kina_read_at"]


async def _build_full_state(tenant: str = "main") -> list[dict]:
    """계측 껍데기 (2026-09-10 적대검증) — 몸통은 _build_full_state_inner.

    ★초판은 함수 끝에서만 쟀다★ — 중간에 예외로 죽은 판은 통계에서 통째로 빠진다.
    ★제일 느린 판이 안 세어지면 계측이 「빠르다」고 거짓말한다★(§A2). finally 로 잰다.
    """
    _t0 = time.monotonic()
    try:
        return await _build_full_state_inner(tenant)
    finally:
        _perf_note("build_full_state", (time.monotonic() - _t0) * 1000)


async def _build_full_state_inner(tenant: str = "main") -> list[dict]:
    """해당 테넌트의 pc_status + updater_status + bug_count + char_info + slot_filters 병합 목록.
    저장 키는 네임스페이스("t::PC-01")지만 반환 pc_id는 원래 이름으로 벗겨서 냄."""
    def _mine(rows: list) -> list:
        out = []
        for r in rows:
            t, raw = split_ns(r.get("pc_id") or "")
            if t == tenant:
                r = dict(r)
                r["pc_id"] = raw
                out.append(r)
        return out

    statuses = _mine(await get_all_statuses())
    # ★카드마다 열지 않는다 (2026-09-11)★ — 아래 두 루프가 카드마다 get_char_info 를
    #   불러 SQLite 연결을 새로 열고 있었다(카드 72장 = 연결 72개 = 실측 124ms).
    #   한 번에 읽어 dict 로 들고 간다. 이 파일의 _fv_char_agg 가 이미 그 규칙을
    #   주석으로 적어놨는데(「카드마다 쿼리 금지」) 여기만 안 지켰다.
    #   ★#435★ 아래 읽기 셋은 캐시(만료돼도 옛 값을 바로 주고 갱신은 뒤에서) — 방송 조립이 느린 볼륨을 기다리지 않는다.
    _ci_all = {r.get("pc_id"): r for r in (await _database_mod.cached_read("char_info", get_all_char_info) or [])}
    updater_statuses = _mine(await get_all_updater_statuses())
    _filters_raw = await _database_mod.cached_read("slot_filters", get_all_slot_filters)
    all_filters = {split_ns(k)[1]: v for k, v in _filters_raw.items() if ns_of(k) == tenant}

    # 최근 30분 사망 횟수 (pc_id별)
    _death_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S")
    _deaths_raw = await _database_mod.cached_read("deaths", lambda: get_death_counts_since(_death_cutoff))
    death_counts = {split_ns(k)[1]: v for k, v in _deaths_raw.items() if ns_of(k) == tenant}

    updater_map: dict[str, dict] = {}
    for u in updater_statuses:
        pid = u.get("pc_id")
        if pid:
            updater_map[pid] = u

    # ★세는 규칙은 그대로, 훑기만 캐시로 (2026-09-10 - 위 _bug_counts 주석)★
    bug_counts: dict[str, int] = _bug_counts(tenant)

    seen: set[str] = set()
    for pc in statuses:
        pid = pc.get("pc_id"); seen.add(pid)
        # ★멀티계정(v1.1.412 리뷰 결함 1)★ 업데이터는 PC 단위라 base id(PC-03)로만 보고한다.
        #   부계정 카드(PC-03b)는 pc_status만 올리고 updater_map엔 'PC-03b'가 영영 없어
        #   무조건 offline으로 강등됐다. 접미사(b/c/d)를 벗긴 base id로 updater를 조인한다.
        is_sub = bool(pid and pid[-1] in ACCT_SUFFIX and pid[:-1] in seen | set(updater_map))
        ukey = pid[:-1] if (pid and pid[-1] in ACCT_SUFFIX and pid[:-1] in updater_map) else pid
        if ukey in updater_map:
            u = updater_map[ukey]
            pc["_updater_state"]   = u.get("macro_state", "unknown")
            pc["_updater_version"] = u.get("updater_version", "")
            # ★사고 384 (주인님 지시)★ 매크로가 죽어도 보이는 화면 주소.
            #   「오프라인되면 볼수가없네」 — 매크로 lan_url 이 안 될 때 이걸로 본다.
            pc["_view_url"]        = u.get("view_url", "")
            # ★★업데이터 보고가 얼마나 낡았는지 같이 싣는다 (2026-08-20 PC-23)★★
            #   _updater_state 는 업데이터가 ★마지막으로 전송에 성공한★ 값이다.
            #   그런데 카드는 신선도를 전혀 안 보고 그대로 초록색으로 칠했다.
            #   → PC-23 이 14.6시간 죽어 있는 내내 "업데이터 running" 이 초록으로
            #     떠 있었고, 그래서 아무도 못 봤다. 함대 전 카드가 running 이었다
            #     (PC-17b 는 08-17 21:18 에 얼어붙은 값이 그대로 초록).
            #   ★HTTP 200 = 전달됨이지 적용됨이 아니다★ 의 표시판 버전이다(A2).
            try:
                _uat = u.get("_updated_at")
                if _uat:
                    _ud = datetime.fromisoformat(str(_uat).replace("Z", ""))
                    if _ud.tzinfo is None:
                        _ud = _ud.replace(tzinfo=timezone.utc)
                    pc["_updater_age_s"] = int(
                        (datetime.now(timezone.utc) - _ud).total_seconds())
            except Exception:
                pass
        if is_sub:
            # ★부계정 생사 = WS 접속 OR 아주 최근 보고(2026-08-15 실사고 수정)★
            #   WS 단독 판정은 WS가 순간 끊긴(재연결 중·HTTP 폴백) 매크로를 오프라인으로
            #   깔아뭉갰다 — PC-20b가 54초 전까지 사냥 로그를 찍는데 카드가 offline이었고,
            #   그 바람에 3.7시간 전 상태로 박제된 계정1 카드가 스택 맨 앞을 차지했다
            #   (사용자: "계정2 돌리고 있는데 왜 계정1이 카드 맨 앞이냐").
            # ★seen_fresh 추가★ — WS 가 반쯤 죽어도 로그/폴링/ack 가 오고 있으면 살아있다.
            if (ns(tenant, pid) not in macro_ws_connections
                    and not _fresh(pc.get("last_active"), 180)
                    and not seen_fresh(ns(tenant, pid), 180)):
                pc["status"] = "offline"
        elif ukey in updater_map:
            # base 카드: 업데이터 ★90초★ 타임아웃 → offline (상수 OFFLINE_TIMEOUT) (★기존 규칙 그대로 — 단일계정
            #   함대 회귀 0★). 계정 전환으로 버려진 base 카드의 '얼어붙은 사냥중' 문제는
            #   서버 추측이 아니라 ★매크로가 떠나며 마지막 offline 보고★로 푼다
            #   (config.switch_account_and_restart — 재리뷰 결함 2).
            # ★업데이터가 늦어도 매크로에서 뭐라도 오고 있으면 오프라인이 아니다★
            if _is_stale(u.get("_updated_at")) and not seen_fresh(ns(tenant, pid), 180):
                pc["status"] = "offline"
        else:
            # base 카드인데 updater 기록 자체가 없으면 offline (기존 규칙)
            pc["status"] = "offline"

        # ══════════════════════════════════════════════════════════════════
        # ★★사고 355 — 매크로가 죽어도 카드가 「사냥중」으로 영원히 남았다★★
        #   주인님(2026-08-31): "14번컴퓨터 플도 꺼졋는데 왜자꾸 사냥중이라고 떠잇는거임?"
        #
        # ★실측★ PC-14: 10:14:27 사냥 도중 매크로가 죽었고(마지막 로그가 「[키나] 패널
        #   열림 확인 ✓」, 작별 인사 없음 · 내부망 8765 접속 타임아웃 = 프로세스 없음),
        #   ★11.5시간 뒤에도 카드가 hunting★ 이었다. 서버 수신 나이 41,460초.
        #
        # ★왜 기존 규칙이 못 잡았나★
        #   · 위 elif(833) 는 ★업데이터★ 보고 나이만 본다. PC-14 의 업데이터는 17초마다
        #     멀쩡히 보고 중이라 영원히 안 걸린다. PC 는 켜져 있고 매크로만 죽은 것이다.
        #   · 위 if(823) 는 ★부계정 카드★ 에만 적용된다. base 카드(PC-14)는 매크로 자신의
        #     신선도를 ★한 번도 안 본다.★
        #   · 설계 의도는 「매크로가 떠나며 마지막 offline 보고」(829~831) 였는데,
        #     그 작별은 exit/restart/계정전환 세 경로에만 있다(loot.py:752·820, config.py:575).
        #     ★크래시·강제종료·정전에는 작별이 없다★ (main.py 의 finally 에도 없다).
        #
        # ★임계는 음성이 정했다★ — 살아있는 매크로의 ★서버 수신★ 나이 실측 최대 47초
        #   (하트비트 30초, report_module._heartbeat_thread). 900초면 여유 19배다.
        #   ★last_active(매크로가 찍은 시각)로 재면 안 된다★ — PC 마다 시계가 최대 273초
        #   어긋나 있어(PC-09 실측: 수신 27초인데 매크로시각 301초) 그걸로 재면
        #   멀쩡한 PC 가 상수 오프셋만으로 오프라인이 된다. ★서버가 받은 시각으로만 잰다.★
        #
        # ★세 가지가 ★전부★ 죽었을 때만 내린다★ — 하나라도 살아 있으면 손대지 않는다.
        # ══════════════════════════════════════════════════════════════════
        _sil = _age_s(pc.get("_updated_at"))
        pc["_macro_silent_s"] = int(_sil) if _sil is not None else -1
        if (ns(tenant, pid) not in macro_ws_connections
                and not seen_fresh(ns(tenant, pid), MACRO_SILENT_TIMEOUT)
                and _sil is not None and _sil > MACRO_SILENT_TIMEOUT
                and pc.get("status") != "offline"):
            pc["_stale_flip"] = pc.get("status")      # ★무엇을 내렸는지 남긴다★
            pc["status"] = "offline"
        pc["_bug_count"] = bug_counts.get(_base_pc(pid), 0)   # ★PC 단위★ (2026-08-23)
        pc["deaths_30m"] = death_counts.get(pid, 0)
        pc["slot_filters"] = all_filters.get(pid, {})
        pc["_ws_live"] = ns(tenant, pid) in macro_ws_connections   # 2차 패스(한 PC=한 매크로)용
        # ★★내부망 주소는 마지막으로 받은 값을 유지한다 (2026-08-21 주인님 지적)★★
        #   주인님: "뭐만하면 내부망연결할수없다고 하는데 그것좀수정해"
        #   lan_url 은 상태 push 에만 실려온다. push 가 뜸해지면 카드에서 빈 값이 되고
        #   대시보드는 '내부망 주소 없음' 토스트를 띄운다 — ★주소가 없는 게 아니라
        #   최근에 안 받은 것뿐이다.★ 마지막으로 받은 값을 기억했다가 채워 준다.
        #   (토큰은 매크로 재기동 때 바뀌므로, 재기동하면 다음 push 가 새 값으로 덮는다)
        _lk = ns(tenant, pid)
        if pc.get("lan_url") and not _lan_url_ok(pc["lan_url"]):
            pc["lan_url"] = ""                 # ★DB 에 남은 옛 이상값도 여기서 거른다 (2026-09-23 B2-7)★
        if pc.get("lan_url"):
            if _lan_cache_last.get(_lk) != pc["lan_url"]:
                _lan_cache_dirty[0] = True
                if _lk not in _lan_cache_last:
                    _lan_cache_last[_lk] = pc["lan_url"]
                    _tenant_cap(_lan_cache_last, tenant, _LAN_CACHE_TENANT_MAX,
                                lambda k: 1 if k == _lk else 0)   # 새 칸은 남기고 먼저 들어온 것부터
            _lan_cache_last[_lk] = pc["lan_url"]
        elif _lan_cache_last.get(_lk):
            pc["lan_url"] = _lan_cache_last[_lk]
            pc["_lan_url_cached"] = True
        # char_info 이름 항상 로드 (OCR 수집값 우선)
        if pid:
            _attach_char_info(pc, _ci_all.get(ns(tenant, pid)))   # ★한 번에 읽어둔 것에서★

    for pid, u in updater_map.items():
        if pid not in seen:
            # setup_complete=False (pc_id 미설정 or token 없음)이면 카드 표시 안 함
            if not u.get("setup_complete", True):
                continue
            # ★B-DB5 (2026-09-23)★ 은퇴한 id 는 업데이터 보고만으로 카드를 되살리지 않는다
            #   (/updater/status 는 은퇴 가드가 없어 은퇴한 base 카드가 offline 으로 부활했다).
            if ns(tenant, pid) in RETIRED_PCS:
                continue
            row = {
                "pc_id":            pid,
                "status":           "offline",
                "_updater_state":   u.get("macro_state", "unknown"),
                "_updater_version": u.get("updater_version", ""),
                # ★사고 384★ 매크로가 죽은 카드 — 여기가 오히려 화면이 제일 필요한 자리다
                "_view_url":        u.get("view_url", ""),
                "_bug_count":       bug_counts.get(_base_pc(pid), 0),   # ★PC 단위★
                "deaths_30m":       death_counts.get(pid, 0),
            }
            # ★여기도 char_info를 붙인다(2026-07-28): 매크로가 죽어 pc_status 행이 없는 PC는
            #   이 분기로 오는데, 예전엔 char_info를 안 붙여 '창고키나 합계'에서 통째로 빠졌다.
            #   전광판 합계는 마지막으로 알던 값을 계속 세야 한다 — 꺼졌다고 재산이 준 게 아니다.★
            _attach_char_info(row, _ci_all.get(ns(tenant, pid)))
            statuses.append(row)

    # ★2차 패스 — 한 PC = 한 매크로(2026-08-15 사용자: "컴퓨터가 같은데... 한 번에 한
    #   아이디밖에 못 들어가는데")★ 같은 base에 계정 카드가 2장 이상이면 ★반드시 하나만★
    #   현역이다. 나머지는 마지막 보고가 뭐였든(재연결중 등 박제) '다른 계정'으로 강등하고,
    #   exe는 PC당 하나뿐이라 macro_version도 현역 카드 것으로 통일한다.
    #   현역 선택: ①WS 접속 카드 ②없으면 ★마지막 보고가 가장 최신인 카드★.
    #   ②가 필수다(2026-08-15 실사고) — WS만 보면 PC-20b(WS 순간 끊김, 54초 전 보고)가
    #   현역으로 안 뽑혀 아무도 강등되지 않았고, 3.7시간 전 'reconnecting'으로 굳은 계정1이
    #   업데이터 생존 덕에 온라인 취급되어 스택 맨 앞을 차지했다.
    #   카드가 1장뿐인 PC(단일계정 함대 17대)는 건드리지 않는다 = 회귀 0.
    def _base_of(p: str) -> str:
        return p[:-1] if p and p[-1] in ACCT_SUFFIX else p
    by_base: dict[str, list] = {}
    for pc in statuses:
        by_base.setdefault(_base_of(pc.get("pc_id") or ""), []).append(pc)
    for members in by_base.values():
        if len(members) < 2:
            continue
        live = next((m for m in members if m.get("_ws_live")), None)
        if live is None:
            live = max(members, key=lambda m: str(m.get("last_active") or ""))
        for m in members:
            if m is live:
                continue
            m["status"] = "other_account"
            if live.get("macro_version"):
                m["macro_version"] = live.get("macro_version")

    # ★파섹 주소록 주입(2026-08-15)★ — 카드에 parsec_peer_id 를 붙여 [🎮 파섹] 버튼을 만든다.
    #   ★매크로가 보고하지 않는다★. 처음엔 각 PC의 매크로가 자기 peer_id를 보고하게 만들었는데,
    #   사용자가 정확히 짚었다: "매크로는 파섹이랑 상관이 없어". 실제로 그 설계는 순환 의존이었다 —
    #   매크로가 죽으면 보고가 끊겨 파섹 버튼도 사라지는데, ★파섹으로 들어가야 할 상황이 바로
    #   그 상황★이다(PC-13: 게임 끊기고 멈춰 있어 원격으로 봐야 하는 상태). 그래서 주소록은
    #   관제컴이 파섹 계정 API에서 뽑아 POST /parsec/map 으로 밀어넣고, 서버가 들고 있는다.
    #   → 대상 PC가 꺼져 있든 매크로가 죽었든 버튼은 항상 살아 있다.
    pmap = await _get_parsec_map(tenant)
    if pmap:
        for pc in statuses:
            n = _pc_num(pc.get("pc_id"))
            if n is None:
                continue
            peer = pmap.get(str(n))
            if peer:
                pc["parsec_peer_id"] = peer
    # ★★'오늘 완주' 를 날짜로 검증해서 붙인다 (2026-08-20 PC-12 실측)★★
    #   ★무엇이 문제였나★ daily_progress 의 completed 플래그는 ★늙지 않는다.★
    #   리셋은 매크로가 ★자기 로컬 파일에만★ 한다(새벽 5시). 그래서 며칠째 안 뜬 계정
    #   카드는 옛날 completed=true 를 그대로 달고 있고, 서버는 그걸 오늘 것으로 내보냈다.
    #   실측 2026-08-20: 함대 계정2 카드 ★6장★ 이 08-18~19 완주를 '오늘 완주'로 표시 중.
    #     PC-12b 슬롯1·2 completed_time=2026-08-18  (이틀 전)
    #   → 대시보드 숫자·감시기 미완 판정·계정 순환이 전부 이 값을 보므로 여기서 한 번에 고친다.
    #   ★completed 자체는 지우지 않는다★ — 매크로가 보낸 사실은 보존하고, 판정용
    #     today 플래그만 얹는다(되돌릴 수 있고, 옛 소비자도 안 깨진다).
    # ★PC 마다 따로 try + 모양 검사 (2026-09-23 B2-10)★ — 한 대가 [null] 을 보내면 루프 전체가
    #   멈춰 ★뒤 PC 들★ 의 today 가 안 붙었고(어제 완주가 오늘로), /summary·FV 스냅샷이 500 이었다.
    #   객체가 아닌 칸은 버린다(A2 계약: daily_progress[{slot,completed,completed_time,today}]).
    for pc in statuses:
        try:
            _dp = pc.get("daily_progress")
            if _dp and not (isinstance(_dp, list) and all(isinstance(_e, dict) for _e in _dp)):
                pc["daily_progress"] = [_e for _e in (_dp if isinstance(_dp, list) else []) if isinstance(_e, dict)]
            for _e in (pc.get("daily_progress") or []):
                _e["today"] = bool(_e.get("completed")) and _rot_is_today(_e.get("completed_time"))
        except Exception:
            pass
    # ★순환 무장 상태를 카드에 싣는다 (2026-08-20 감사)★ — 무장됐는지 화면에서 볼 수
    #   없으면 "▶시작을 눌렀는데 계정이 안 넘어간다"를 아무도 진단할 수 없다.
    try:
        for pc in statuses:
            _rk = ns(tenant, _base_pc(str(pc.get("pc_id") or "")))
            _rs = _ROT.get(_rk)
            if _rs:
                pc["_rot"] = str(_rs.get("stage") or "")
                # ★작업 순환이면 무슨 작업인지도 싣는다 (2026-08-23)★ — 뱃지가
                #   "🔄 계정 전환중" 만 뜨면 사냥 순환인지 회랑 순환인지 구분이 안 된다.
                _tk = str(_rs.get("task") or "")
                if _tk:
                    pc["_rot_task"] = ROT_TASK_LABEL.get(_tk, _tk)
                    # ★계정-우선이 되면서 한 PC 가 tasking 에 훨씬 오래 머문다 (2026-08-28)★
                    #   「이 계정에서 몇 개 남았나」가 없으면 화면에서 진단이 안 된다.
                    pc["_rot_left"] = len([x for x in (_rs.get("queue") or []) if x])
                # ★「사냥만 도는 순환」과 「할일까지 도는 순환」을 화면이 갈라야 한다★
                #   (2026-08-28) 안 그러면 자동진행이 사냥 순환을 「이미 무장됨」으로
                #   제외해 그 PC 는 할 일을 영영 안 한다.
                if _rs.get("full"):
                    pc["_rot_full"] = True
                    pc["_rot_plan"] = " → ".join(
                        ROT_TASK_LABEL.get(t, t)
                        for t in (_rs.get("plan") or []) if t)
                # ★전환 목표도 싣는다 (2026-08-21 주인님 요청 "전환중이라는 표시")★
                #   stage 만으로는 '어디로' 가 안 보여서 화면에서 진단이 안 된다.
                # ★★2026-08-23 수리: target 은 'b' 같은 ★글자★ 인데 int() 로 읽고 있었다.★★
                #   ValueError 가 이 for 문을 감싼 except 에 먹혀서, ★전환 중인 PC 가
                #   한 대라도 있으면 그 뒤 카드들은 _rot 를 통째로 못 받았다.★
                #   증상: 순환은 도는데 대시보드에 순환 뱃지가 안 보인다(= 진단 불가).
                _tg = str(_rs.get("target") or "")
                if _tg:
                    pc["_rot_target"] = acct_no_of_label(_tg)
    except Exception:
        pass
    # ★계정 없음 강제(2026-09-22) — ★맨 마지막에 덮어쓴다★★
    #   ★왜 여기인가★ 처음엔 statuses 를 막 읽은 직후에 덮었는데, 그 뒤 신선도 판정
    #   (offline 강등 세 곳)·2차 패스(other_account 강등)가 ★차례로 status 를 다시 써서★
    #   결국 원래 값으로 돌아갔다(실측: no_account 로 세팅해도 응답은 offline/idle).
    #   매크로가 계속 살아 보고해도(=위 로직이 다시 실행돼도) 이 마지막 한 번이 이긴다.
    #   컴퓨터·업데이터 정보(_updater_state 등, 위에서 이미 붙였다)는 안 건드린다.
    if NO_ACCOUNT_PCS:
        for _pc in statuses:
            if ns(tenant, _pc.get("pc_id") or "") in NO_ACCOUNT_PCS:
                _blank_acct_fields(_pc)
                # ★2026-09-23 주인님 — 「24번이 구독으로 표시돼서 구독 자료 자체를 흐린다」★
                #   위 필드는 pc_status 쪽이라 여기서 비워지는데, 이 둘은 ★다른 표(char_info)★
                #   에서 위 _attach_char_info 가 이미 붙여놨다(계정 없어져도 char_info 행은
                #   안 지운다 — 업데이터 생존은 살려야 하니까). 전광판 합계(창고키나·완주 PC 수)
                #   가 이 옛 값을 그대로 더해 숫자를 흐렸다. 여기서 같이 비운다.
                #   (그 두 칸도 _blank_acct_fields 가 같이 비운다)
    # ★정지 계정(#276)★ — 같은 덮어쓰기 + banned 표식. 같은 PC 의 모든 카드에 banned_slots 를 실어
    #   카드가 아직 없는 계정 탭(보고한 적 없는 슬롯)도 「정지」로 그린다.
    if BANNED_ACCTS:
        for _pc in statuses:
            _id = str(_pc.get("pc_id") or "")
            _sl = _banned_slots(tenant, _base_pc(_id))
            if not _sl:
                continue
            _pc["banned_slots"] = _sl
            if ns(tenant, _id) in BANNED_ACCTS:
                # (반증 #276-1·2) 매크로가 ★지금 이 정지 슬롯에 있으면★(살아 있는 status) status 를 그대로 둔다 —
                #   no_account 로 덮으면 대시보드 sendCmd 가 「도는 매크로가 없다」로 막혀 다른 계정으로 전환조차 못 했고,
                #   순환은 _rot_active=None 으로 영원히 멈췄다. 계정 칸·합계 재료는 어느 쪽이든 비운다.
                _live = str(_pc.get("status") or "") not in ("other_account", "offline", "no_account", "")
                _st = _pc.get("status")
                # ★#441 (2026-10-04)★ status 문자열과 별개로 «매크로가 지금 이 슬롯에서 돌고 있나» — WS 접속이거나 최근 수신(≤MACRO_LIVE_S).
                #   매크로가 정지 슬롯에서 스스로 no_account 등을 보고하면 위 _live 가 거짓이 돼 대시보드가 명령을 전부 막았다(PC-23b).
                #   표시·합계는 그대로 비우고(아래), 이 한 칸만 라우팅용으로 싣는다.
                try:
                    _sil441 = int(_pc.get("_macro_silent_s", -1))
                except Exception:
                    _sil441 = -1
                _pc["macro_live"] = bool(_pc.get("_ws_live")) or (0 <= _sil441 <= MACRO_LIVE_S)
                _blank_acct_fields(_pc)
                if _live:
                    _pc["status"] = _st
                _pc["banned"] = True
                _pc["status_label"] = BANNED_LABEL
    # 사고 667 — 보류를 카드에 보이게(숨은 상태 금지 · 아이온2 2026-09-29). 읽기는 부팅 때 한 번(_idv_load) —
    #   여기서 DB 를 열면 /status 마다 연결이 는다(test_regressions ⑧).
    for _pc in statuses:
        _h = _idv_held(tenant, _pc.get("pc_id"))
        if _h:
            _pc["idverify_hold"] = {"since": _h.get("at"), "acct": _rot_acct_no(_h.get("pc")), "pc": _h.get("pc")}
    return statuses


# ─── 파섹 주소록 (관제컴 → 서버, 매크로 무관) ─────────────────────────────────
PARSEC_MAP_SETTING = "parsec_map"
# peer_id 는 27자 base62(+ - _) 였다(실측). 길이는 넉넉히 잡되 형식은 좁게 검증한다.
_PEER_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def _pc_num(pc_id: str):
    """'PC-18' → 18, 'PC-18b'(부계정 카드) → 18. 번호를 못 뽑으면 None.

    ★부계정 접미사를 먼저 벗긴다★ — 파섹 호스트는 '물리 PC' 하나뿐이므로 같은 본체의
    계정 카드는 모두 같은 peer_id 를 가리켜야 한다.
    """
    if not pc_id:
        return None
    s = pc_id[:-1] if pc_id[-1] in ACCT_SUFFIX else pc_id
    m = re.search(r"(\d{1,3})\s*$", s)
    return int(m.group(1)) if m else None


async def _get_parsec_map(tenant: str) -> dict:
    """파섹 주소록. ★못 읽은 것을 「없다」로 돌려주지 않는다 (2026-09-11 전수조사)★

    초판은 조회 실패·JSON 깨짐도 `{}` 로 돌려줘서 「설정이 없다」와 구분이 안 됐다.
    그 결과 `enrich_cmd_args` 가 peer_id 를 빈 값으로 지우고, 계정전환 5종
    (switch_launcher·acct_tour·switch_account·kill_game·plrow_shot)이 시작조차 못 했다.
    그런데 서버는 `ok:True` 를 돌려주고 이력에도 정상 전송으로 남는다 —
    원인이 두 단계 뒤(「런처가 안 보인다」)에 나타난다(사고 419·476 계통).
    ★적어도 흔적은 남긴다.★
    """
    try:
        raw = await get_setting(ns(tenant, PARSEC_MAP_SETTING))
        return json.loads(raw) if raw else {}
    except Exception as _pe:
        print(f"[파섹] ★주소록을 못 읽었다★ (없는 것이 아니다): "
              f"{_pe.__class__.__name__}: {_pe}", flush=True)
        return {}


@app.post("/parsec/map")
async def set_parsec_map(request: Request):
    """관제컴의 updater/parsec_multi.py 가 밀어넣는 {"번호": "peer_id"} 주소록.

    파섹 세션 토큰은 관제컴 밖으로 나오지 않는다 — 여기 올라오는 건 peer_id 뿐이고,
    peer_id 만으로는 접속이 안 된다(호스트가 내 파섹 계정으로 로그인돼 있어야 한다).
    """
    # ★주인님 결정 2026-09-13 (CONTRACTS_대시보드 #2, 「더 쉽고 확실한 방법으로」)★ 쓰기는 ★세션 로그인★ 으로만.
    #   공용 API 키는 공개 exe 에 각인돼 유출 전제다 — 그 키로 주소록을 덮으면 다음 계정전환이 남의 호스트로 간다.
    #   관제컴 parsec_multi.py 는 seed_secret.txt(시드가 쓰는 비번)로 /auth/login 해서 쿠키로 보낸다. GET 은 그대로.
    tenant = check_session(request)
    if not tenant:
        raise HTTPException(status_code=401, detail="파섹 주소록 쓰기는 대시보드 세션 로그인으로만 받습니다 — "
                                                    "parsec_multi.py 를 최신으로(비번은 seed_secret.txt / --pw / AION2_PW)")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON 파싱 실패")
    src = body.get("map")
    if not isinstance(src, dict):
        raise HTTPException(status_code=400, detail="map 은 {\"번호\": \"peer_id\"} 객체여야 합니다")
    clean: dict = {}
    for k, v in list(src.items())[:200]:
        ks, vs = str(k).strip(), str(v).strip()
        if ks.isdigit() and _PEER_RE.match(vs):
            clean[str(int(ks))] = vs          # "08" 과 "8" 을 같은 칸으로 정규화
    await set_setting(ns(tenant, PARSEC_MAP_SETTING), json.dumps(clean, ensure_ascii=False))
    await push_state(tenant)                   # 대시보드 즉시 반영
    return JSONResponse({"ok": True, "count": len(clean), "skipped": len(src) - len(clean)})


@app.get("/parsec/map")
async def get_parsec_map(request: Request):
    tenant = check_api_key(request) or check_session(request)
    if not tenant:
        raise HTTPException(status_code=401)
    return JSONResponse({"map": await _get_parsec_map(tenant)})


async def push_state(tenant: str = "main"):
    # ======================================================================
    # ★★보는 사람이 없으면 만들지 않는다 (2026-09-10 주인님 지시)★★
    #   이 함수는 ★매크로 상태 보고가 올 때마다★ 불린다(24대 x 30초 = 초당 약 1회).
    #   그때마다 카드 72장을 통째로 만들고 155KB JSON 을 직렬화했는데,
    #   ★대시보드를 아무도 안 보고 있어도 그 비용을 다 냈다★ - broadcast 는 보낼
    #   곳이 없으면 조용히 끝나지만, 만드는 값은 그 앞에서 이미 다 치른 뒤다.
    #
    #   ★낡을 걱정은 없다★ (이게 이 가드가 안전한 이유다)
    #     · 대시보드가 새로 붙으면 /ws 가 _build_full_state 로 최신을 직접 보낸다.
    #     · FarmView 는 /api/fv/* 에서 따로 만든다(브로드캐스트를 안 본다).
    #     · /status 도 직접 만든다.
    #   즉 ★이 브로드캐스트를 기다리는 것은 '지금 열려 있는 대시보드' 뿐★ 이다.
    # ======================================================================
    # ★★부른 쪽은 기다리지 않는다 (2026-09-23 반응속도 실측)★★
    #   예전엔 여기서 카드 조립 + 방송을 ★끝까지 await★ 했다 — 매크로 보고(/report·WS)
    #   14곳이 이 함수를 기다리므로, 대시보드 하나가 느리거나 version.json 캐시가 만료돼
    #   GitHub 을 기다리면(최악 14초) ★매크로 보고 응답이 그만큼 늦었다★
    #   (운영 /diag/perf push_state 최대 11,734ms · 로컬 재현: 3초 소켓 1개 → 보고 1건 3,016ms).
    #   게다가 보고마다(초당 ~1.7회) 72장 조립을 한 벌씩 새로 시작해 겹쳤다.
    #   → 「더러움」 표시만 하고 테넌트당 ★작업 하나★(_push_loop)가 모아서 방송한다.
    #     첫 변화는 바로(앞 방송에서 PUSH_MIN_GAP_S 가 지났으면), 이어지는 변화는 간격당 한 번.
    if not manager.watching(tenant):
        _perf_count("push_state_skipped")
        return
    st = _PUSH.setdefault(tenant, {"task": None, "dirty": False, "last": 0.0})
    st["dirty"] = True
    t = st["task"]
    if t is None or t.done():
        st["task"] = asyncio.create_task(_push_loop(tenant))


PUSH_MIN_GAP_S = 1.0     # 대시보드 상태 방송 최소 간격(초) — 보고가 몰려도 초당 한 번
PUSH_BUILD_TIMEOUT_S = 30.0   # 한 판 조립·발행 상한 — 넘으면 그 판만 버리고 일꾼은 산다
RESYNC_MIN_GAP_S = 2.0   # 한 화면의 resync(전량 다시) 최소 간격
STATE_PING_S = 20.0      # 바뀐 카드가 없어도 이만큼 조용하면 ping 한 통(화면 45초 감시견이 괜히 재접속 안 하게, #448)


def _ping_msg(tenant: str) -> dict:
    """★#448★ ping 은 «서버가 가진 최신 상태 판 번호» 를 싣는다(숫자 하나). 화면이 받은 판과 계속 다르면
    «연결은 살아 있는데 상태가 안 들어오는» 반쪽 죽음이다 — 화면이 전량을 한 번 조르고 그래도 같으면 재접속한다."""
    m = {"type": "ping"}
    try:
        v = (_FEED.get(tenant) or {}).get("ver")
        if v:
            m["ver"] = v
    except Exception:
        pass
    return m
UPDATER_STALE_S = 270    # 화면 buildCard 의 「업데이터 N분전」 문턱(_ustale) — 둘이 같아야 한다(test_push)
STATE_VOLATILE = ("_macro_silent_s", "_updater_age_s")   # 매 조립마다 1초씩 커지는 칸 — 비교에서 뺀다
# ★#457 (2026-10-15 주인님 「죽엇는데 어비스사냥한다고 떠잇고」)★ 매크로 무보고 표시 문턱.
#   서버는 매크로가 죽어도 900초(MACRO_SILENT_TIMEOUT)까지 마지막 상태를 그대로 냈고, 화면은 그 나이를 아예 안 봤다
#   (_macro_silent_s 는 STATE_VOLATILE 이라 카드가 안 바뀌면 화면에 안 닿는다) → 죽은 PC 가 15분간 「어비스 사냥」.
#   하트비트 30초 · 살아있는 매크로의 서버 수신 나이 실측 최대 47초 → 90초(=3번 거름)부터 «N분째 무보고» 칩.
#   업데이터 「N분전」(UPDATER_STALE_S)과 같은 방식: 문턱을 넘으면 분이 바뀔 때만 카드를 다시 보낸다.
MACRO_SILENT_WARN_S = 90
SILENT_SKIP_STATUS = ("offline", "no_account", "other_account")   # 이미 «보고 없음»을 말하는 상태 — 칩을 또 달지 않는다
_FEED: dict = {}         # tenant → {"ver","keys","full","diff","retired","latest","at"}
_PUSH: dict = {}         # tenant → {"task", "dirty", "last"}


async def _push_loop(tenant: str):
    """테넌트당 하나만 도는 방송 일꾼 — dirty 가 남아 있는 동안만 돈다.
    ★끝나는 자리에 await 가 없다★ — while 검사에서 빠져나오면 바로 반환하므로, 그 사이에
    push_state 가 dirty 를 세우고 「아직 도는 중」 이라 새 일꾼을 안 만드는 틈이 없다."""
    st = _PUSH[tenant]
    while st["dirty"]:
        gap = PUSH_MIN_GAP_S - (time.monotonic() - st["last"])
        if gap > 0:
            await asyncio.sleep(gap)
        st["dirty"] = False
        st["last"] = time.monotonic()
        try:
            # ★한 판이 멈추면 방송 전체가 멈춘다 — 상한을 건다(2026-09-23 반증 #1)★
            #   일꾼은 테넌트당 하나라, 조립 하나가 영영 안 끝나면 뒤의 보고가 전부 묻혔다.
            await asyncio.wait_for(_push_state_now(tenant), PUSH_BUILD_TIMEOUT_S)
        except asyncio.TimeoutError:
            _perf_count("push_state_timeout")
            print(f"[push_state] {PUSH_BUILD_TIMEOUT_S}초 넘김 — 이번 판 버림")
        except Exception as e:      # 이미 push_state_failed 로 셌다 — 일꾼은 죽지 않는다
            print(f"[push_state] 실패: {e.__class__.__name__}: {e}")


async def _push_drain(tenant: str = "main"):
    """시험용 — 밀린 방송이 끝날 때까지 기다린다(운영 경로는 부르지 않는다)."""
    t = (_PUSH.get(tenant) or {}).get("task")
    if t is not None:
        await t
    # 상태 펌프(소켓별 전송)까지 — 한 바퀴 더 돌 수 있으니 빌 때까지
    for _ in range(10):
        pumps = [x for x in list(manager._pump.values()) if x is not None and not x.done()]
        if not pumps:
            break
        await asyncio.wait(pumps)


_VERSION_REFRESH: list = [None]   # 뒤에서 도는 버전 갱신 작업 하나


def _version_latest_nowait() -> dict:
    """★방송에 싣는 최신 버전은 기다리지 않는다★ — 캐시를 바로 쓰고, 5분이 지났으면
    갱신은 뒤에서 한 번만(_load_version_json_async 의 단일 비행 잠금). 예전엔 방송마다
    잠금 없는 to_thread(_load_version_json) 를 기다려, 만료 순간 들어온 보고들이
    각자 GitHub 을 두드리며 줄줄이 늦었다.
    ★작업 하나만(2026-09-23 반증 #5)★ — 잠금은 작업이 ★돌기 시작해야★ 잡히므로, 같은 순간
    여러 번 불리면 작업이 여러 개 떴다(5번 → 5개). 뜬 작업을 기억해 끝나기 전엔 안 띄운다."""
    d = _version_cache.get("data") or {}
    if not d or time.time() - _version_cache.get("ts", 0) >= VERSION_CACHE_TTL_S:
        t = _VERSION_REFRESH[0]
        if (t is None or t.done()) and not _version_lock.locked():
            try:
                _VERSION_REFRESH[0] = asyncio.get_running_loop().create_task(_load_version_json_async())
            except RuntimeError:
                pass
    return d if isinstance(d, dict) else {}


def _card_key(p: dict) -> str:
    """카드가 ★화면에서 달라 보이는지★ 를 가르는 열쇠. 매 조립마다 커지는 초 단위 칸은 빼고,
    화면이 쓰는 모양으로만 남긴다 — 업데이터 나이는 「270초 넘음 + 몇 분째」 만 화면에 보인다.
    (운영 60초 실측: 카드 변경 2,220건 중 2,154건이 이 두 칸뿐이었다.)"""
    q = {k: v for k, v in p.items() if k not in STATE_VOLATILE}
    a = p.get("_updater_age_s")
    q["__ua"] = (int(a) // 60) if isinstance(a, (int, float)) and a > UPDATER_STALE_S else 0
    q["__ms"] = _silent_minutes(p)      # ★#457★ 매크로 무보고 «N분째» — 문턱 안이면 0(칩 없음)
    return json.dumps(q, ensure_ascii=False, sort_keys=True, default=str)


def _silent_minutes(p: dict) -> int:
    """★#457★ 화면이 «N분째 무보고» 칩을 달아야 하는 카드면 그 분(1 이상), 아니면 0. 화면 buildCard 의 규칙과 같다(test_silent_457)."""
    s = p.get("_macro_silent_s")
    if not isinstance(s, (int, float)) or isinstance(s, bool) or s <= MACRO_SILENT_WARN_S:
        return 0
    if str(p.get("status") or "") in SILENT_SKIP_STATUS:
        return 0
    if p.get("banned") and not p.get("macro_live"):    # 정지(OUT) 슬롯 — 매크로가 거기 없으니 무보고가 당연하다(#276·#441)
        return 0
    return max(1, int(s) // 60)


def _feed_update(tenant: str, statuses: list, retired: list, latest) -> bool:
    """새 판을 만든다. 달라진 게 없으면 False(판 번호 그대로)."""
    f = _FEED.setdefault(tenant, {"ver": 0, "keys": {}, "full": None, "diff": None,
                                  "retired": None, "latest": None, "at": 0.0})
    order, keys, body = [], {}, {}
    for p in statuses:
        pid = str(p.get("pc_id") or "")
        if pid in keys:
            continue
        order.append(pid)
        keys[pid] = _card_key(p)
        body[pid] = json.dumps(p, ensure_ascii=False, default=str)
    retired_s = json.dumps(retired, ensure_ascii=False)
    latest_s = json.dumps(latest, ensure_ascii=False) if latest else None
    upd = [pid for pid in order if f["keys"].get(pid) != keys[pid]]
    f["upd_ids"] = list(upd)          # ★#432★ 이번 판에 바뀐 카드 — 방송 지연 계측용
    dels = [pid for pid in f["keys"] if pid not in keys]
    r_ch = retired_s != f["retired"]
    l_ch = latest_s is not None and latest_s != f["latest"]
    if f["full"] is not None and not (upd or dels or r_ch or l_ch):
        return False
    prev_ver = f["ver"]
    v = prev_ver + 1 if prev_ver else int(time.time() * 1000)
    lat = latest_s or f["latest"]
    if f["full"] is not None:
        f["diff"] = ('{"type":"state_diff","ver":%d,"base":%d,"upd":[%s],"del":%s%s%s}' % (
            v, prev_ver, ",".join(body[x] for x in upd), json.dumps(dels, ensure_ascii=False),
            (',"retired":' + retired_s) if r_ch else "", (',"latest":' + latest_s) if l_ch else ""))
    else:
        f["diff"] = None
    f["full"] = ('{"type":"state","ver":%d,"pcs":[%s],"retired":%s%s}' % (
        v, ",".join(body[x] for x in order), retired_s, (',"latest":' + lat) if lat else ""))
    f.update(ver=v, keys=keys, retired=retired_s, latest=lat)
    _perf_count("state_cards_changed", len(upd) + len(dels))
    return True


async def _push_state_now(tenant: str = "main"):
    """실제 조립 + 방송(예전 push_state 몸통). 보는 사람이 없으면 여기서도 안 만든다."""
    if not manager.watching(tenant):
        _perf_count("push_state_skipped")
        return
    # ★어느 길로 나가든 잰다 (2026-09-11)★ — 2026-09-10 에 _build_full_state 를
    #   finally 로 고쳤는데 ★그것을 부르는 이 자리는 안 고쳤다★(§A15).
    #   실패 판이 통계에서 빠지면 「푸시는 빠르고 정상」인데 화면은 안 갱신된다.
    _t0 = time.monotonic()
    try:
        statuses = await _build_full_state(tenant)
        _perf_note("push_build", (time.monotonic() - _t0) * 1000)
        ver = _version_latest_nowait()
        # 캐시가 아직 비었으면(부팅 직후) latest 를 빼고 보낸다 — 화면은 msg.latest 가 있을 때만
        #   갈아끼우므로 빈 값("")으로 「전 PC 구버전」 을 잠깐 그리는 일이 없다.
        latest = None
        if (ver.get("exe") or {}).get("version"):
            latest = {
                "macro": ver.get("exe", {}).get("version", ""),
                "updater": ver.get("updater", {}).get("version", ""),
            }
        # ★바뀐 카드만 보낸다(2026-09-23 반응속도 2단계)★ — 운영 60초 실측: 전량 111통 11.4MB 중
        #   화면에서 실제로 달라진 카드는 66장(163KB). 판 번호(ver)를 붙여, 앞 판을 못 받은
        #   소켓엔 전량을 보낸다(ConnectionManager.publish_state).
        changed = _feed_update(tenant, statuses, _retired_list(tenant), latest)
        f = _FEED[tenant]
        now = time.monotonic()
        if changed:
            f["at"] = now
        elif now - f["at"] >= STATE_PING_S:
            f["at"] = now
            await manager.broadcast(_ping_msg(tenant), tenant)
        else:
            _perf_count("push_state_unchanged")
        await manager.publish_state(tenant)      # 바뀐 게 없어도 — 새로 붙은 소켓은 전량을 받아야 한다
        if changed:                               # ★#432★ send 단계: 바뀐 카드의 last_active 지연(초과분)
            _byid = {str(p.get("pc_id") or ""): p for p in statuses}
            for _pid in (f.get("upd_ids") or [])[:80]:
                _p = _byid.get(_pid)
                if _p and _p.get("last_active"):
                    if _LAG_SEND_ST.get(_pid) != _p.get("status"):     # 전이된 카드만(진행도·하트비트 갱신은 지연 표본이 아니다)
                        _lag_note("send", _pid, _p.get("last_active"))
                    _LAG_SEND_ST[_pid] = _p.get("status")
    except Exception:
        _perf_count("push_state_failed")
        raise
    finally:
        _perf_note("push_state", (time.monotonic() - _t0) * 1000)


async def push_log(tenant: str, pc_id: str, message: str, level: str = "info"):
    """pc_id는 원래 이름(네임스페이스 벗긴 것)으로 호출할 것."""
    await manager.broadcast({"type": "log", "pc_id": pc_id, "level": level, "message": message}, tenant)


async def push_alert(tenant: str, pc_id: str, kind: str, message: str,
                     speak: bool = True, say: str = ""):
    """매크로가 올린 알림을 그 테넌트의 대시보드로 즉시 전달 (배너 + TTS 음성).
    message=화면에 띄울 자세한 문장, say=소리내어 읽을 짧은 문구.
    pc_id는 네임스페이스를 벗긴 원래 이름으로 호출할 것."""
    await manager.broadcast({"type": "alert", "pc_id": pc_id, "kind": kind,
                             "message": message, "speak": bool(speak),
                             "say": say}, tenant)
    # ★FarmView 도 보게 링버퍼에 남긴다 (2026-09-08)★ — 화면 배너는 휘발이라
    #   폴링으로 오는 FarmView 는 알림을 영영 못 본다. 브로드캐스트는 그대로다.
    if tenant == FV_TENANT:
        _fv_note_alert(pc_id, kind, message, say)


# ─────────────────────────────────────────────────────────────────────────────
# Auth routes
# ─────────────────────────────────────────────────────────────────────────────
HTML_LOGIN = """<!DOCTYPE html>
<html lang="ko" class="dark">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>⚔ 혼종 사령부 — Login</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@600;800&display=swap" rel="stylesheet">
<style>
  body{background:
    radial-gradient(900px 600px at 20% 0%,rgba(99,102,241,.22),transparent 60%),
    radial-gradient(800px 600px at 80% 100%,rgba(34,211,238,.14),transparent 55%),
    #070b17!important}
  @keyframes aurora{0%,100%{transform:translate3d(-4%,-2%,0) scale(1)}50%{transform:translate3d(4%,3%,0) scale(1.12)}}
  body::after{content:'';position:fixed;top:-20vh;left:50%;width:90vw;height:60vh;margin-left:-45vw;pointer-events:none;z-index:-1;
    background:radial-gradient(closest-side,rgba(99,102,241,.25),transparent 70%);filter:blur(60px);animation:aurora 14s ease-in-out infinite}
  @keyframes shine{to{background-position:200% center}}
  .brand-title{background:linear-gradient(90deg,#c7d2fe,#67e8f9 35%,#f0abfc 70%,#c7d2fe);background-size:200% auto;
    -webkit-background-clip:text;background-clip:text;color:transparent;-webkit-text-fill-color:transparent;animation:shine 7s linear infinite}
  .brand-sub{font-family:'Orbitron',sans-serif;font-size:.62rem;letter-spacing:.34em;color:#818cf8}
  @keyframes floaty{0%,100%{transform:translateY(0)}50%{transform:translateY(-3px)}}
  .brand-emblem{filter:drop-shadow(0 0 12px rgba(129,140,248,.95));animation:floaty 3s ease-in-out infinite;display:inline-block}
  .login-card{background:linear-gradient(165deg,rgba(17,24,39,.88),rgba(10,14,28,.94));backdrop-filter:blur(12px);
    border:1px solid rgba(99,102,241,.3);box-shadow:0 20px 60px -20px rgba(79,70,229,.45)}
  .login-btn{background:linear-gradient(90deg,#4f46e5,#7c3aed 50%,#06b6d4);background-size:200% auto;transition:background-position .3s,transform .15s}
  .login-btn:hover{background-position:right center;transform:translateY(-1px)}
  /* 별밭 + 신스웨이브 지평선 (대시보드와 동일 테마) */
  #bg-fx{position:fixed;inset:0;pointer-events:none;z-index:-1;overflow:hidden}
  #bg-fx .stars{position:absolute;left:0;right:0;top:-100%;height:200%;
    background-image:radial-gradient(1px 1px at 25px 35px,rgba(255,255,255,.9),transparent 45%),
      radial-gradient(1.5px 1.5px at 210px 160px,rgba(165,243,252,.9),transparent 45%),
      radial-gradient(1px 1px at 125px 90px,rgba(240,171,252,.7),transparent 45%),
      radial-gradient(1px 1px at 80px 225px,rgba(255,255,255,.5),transparent 45%);
    background-size:340px 290px;animation:star-drift 160s linear infinite}
  @keyframes star-drift{to{transform:translateY(50%)}}
  #bg-fx .horizon{position:absolute;left:-25%;right:-25%;bottom:-2px;height:32vh;opacity:.5;
    transform:perspective(430px) rotateX(63deg);transform-origin:50% 100%;overflow:hidden;
    -webkit-mask-image:linear-gradient(to top,#000 25%,transparent 96%);mask-image:linear-gradient(to top,#000 25%,transparent 96%)}
  #bg-fx .horizon::before{content:'';position:absolute;left:0;right:0;top:-88px;bottom:-88px;
    background:repeating-linear-gradient(90deg,rgba(129,140,248,.42) 0 1px,transparent 1px 64px),
      repeating-linear-gradient(0deg,rgba(232,121,249,.36) 0 1px,transparent 1px 44px);
    animation:grid-run 3s linear infinite}
  @keyframes grid-run{to{transform:translateY(44px)}}

/* ══════════════════════════════════════════════════════════════════════════
   ★로그인 — 커맨드 덱 (2026-08-16)★  대시보드와 같은 언어로 맞춘다.
   차가운 잉크 바닥 + 따뜻한 앰버. 예전 보라/시안 그라데이션 글자는 걷어냈다
   (대시보드와 안 맞고, 흔한 AI 화면 인상).
   ★주의★ 이 블록 안에 절대 문자열 "</st"+"yle>" 를 쓰지 말 것 — HTML 파서가
   거기서 스타일을 끊어 뒤쪽 CSS가 전부 죽고 본문에 글자로 쏟아진다(실사고).
   ══════════════════════════════════════════════════════════════════════════ */
  :root{
    --lg-ink0:#05070d; --lg-ink1:#0c1120; --lg-line:#1a2237; --lg-line2:#26314b;
    --lg-t0:#eef2fa; --lg-t1:#9aa7c2; --lg-t2:#5c6b8a; --lg-t3:#3a4762;
    --lg-gold:#f2b53c; --lg-gold-s:#ffd479; --lg-coral:#ff5d6e; --lg-mint:#3ddc9a;
    --lg-disp:"Bahnschrift","DIN Alternate","Segoe UI Variable Display","Pretendard",system-ui,sans-serif;
  }
  body{background:
    radial-gradient(1000px 620px at 22% -10%, #16233f 0%, transparent 60%),
    radial-gradient(760px 520px at 82% 108%, #2a1e0c 0%, transparent 58%),
    var(--lg-ink0)!important}
  /* 위쪽에서 내려오는 광원 하나만 — 예전 aurora 는 끈다 */
  body::after{background:radial-gradient(closest-side,rgba(79,211,232,.16),transparent 70%)!important;
    filter:blur(70px)!important;animation:aurora 18s ease-in-out infinite}
  /* 지평선 격자는 살리되 색만 덱으로 */
  #bg-fx .horizon{opacity:.32}
  #bg-fx .horizon::before{
    background:repeating-linear-gradient(90deg,rgba(79,211,232,.30) 0 1px,transparent 1px 64px),
      repeating-linear-gradient(0deg,rgba(242,181,60,.22) 0 1px,transparent 1px 44px)!important}

  .login-card{
    position:relative;overflow:hidden;
    background:linear-gradient(168deg,#101827 0%,#0a0f1c 58%,#080c17 100%)!important;
    border:1px solid var(--lg-line)!important;
    box-shadow:0 34px 80px -34px rgba(0,0,0,.95),inset 0 1px 0 rgba(255,255,255,.055)!important;
    backdrop-filter:none!important}
  /* 카드 윗면을 훑는 앰버 실선 — '전원이 들어온 판' */
  .login-card::before{content:'';position:absolute;left:22px;right:22px;top:0;height:1px;
    background:linear-gradient(90deg,transparent,var(--lg-gold),transparent);opacity:.75}

  /* 인장(seal) — 예전 ⚔ 이모지 대신 금빛 젬 안에 넣는다 */
  .seal{width:54px;height:54px;margin:0 auto;border-radius:15px;display:flex;
    align-items:center;justify-content:center;font-size:25px;line-height:1;
    background:linear-gradient(145deg,var(--lg-gold-s),var(--lg-gold) 45%,#8a5f10);
    box-shadow:0 0 26px rgba(242,181,60,.34),inset 0 1px 0 rgba(255,255,255,.55);
    animation:floaty 4s ease-in-out infinite}
  .lg-title{font-family:var(--lg-disp);font-size:26px;font-weight:700;letter-spacing:.01em;
    color:var(--lg-t0);background:none!important;-webkit-text-fill-color:currentColor!important;
    animation:none!important}
  .lg-sub{font-family:'Orbitron',var(--lg-disp);font-size:9.5px;letter-spacing:.32em;
    color:var(--lg-gold);opacity:.78;margin-top:5px}
  .lg-note{color:var(--lg-t3);font-size:11.5px;margin-top:11px;letter-spacing:.01em}

  .lg-field{position:relative;margin-bottom:13px}
  .lg-lab{display:block;font-size:10px;letter-spacing:.14em;color:var(--lg-t3);
    font-weight:700;margin-bottom:7px}
  #pw{
    width:100%;background:#070b14!important;border:1px solid var(--lg-line2)!important;
    border-radius:10px!important;padding:12px 14px!important;font-size:13.5px!important;
    color:var(--lg-t0)!important;letter-spacing:.16em;
    box-shadow:inset 0 1px 3px rgba(0,0,0,.6);transition:border-color .16s,box-shadow .16s}
  #pw::placeholder{color:var(--lg-t3);letter-spacing:.02em}
  #pw:focus{border-color:rgba(242,181,60,.62)!important;
    box-shadow:inset 0 1px 3px rgba(0,0,0,.6),0 0 0 3px rgba(242,181,60,.14)!important}

  .login-btn{
    background:linear-gradient(180deg,var(--lg-gold-s),var(--lg-gold))!important;
    background-size:auto!important;border:1px solid #c9922a!important;border-radius:10px!important;
    color:#2a1c02!important;font-family:var(--lg-disp);font-size:14px!important;font-weight:700!important;
    letter-spacing:.06em;box-shadow:0 10px 24px -12px rgba(242,181,60,.7)}
  .login-btn:hover{background:linear-gradient(180deg,#ffdd8f,#f7bd46)!important;transform:translateY(-1px)}
  .login-btn:active{transform:translateY(0) scale(.985)}
  .login-btn[disabled]{opacity:.62;cursor:default;transform:none!important;
    background:linear-gradient(180deg,#4a5163,#3a3f4d)!important;
    border-color:#3a4250!important;color:#aab3c4!important;box-shadow:none}

  #err{background:rgba(255,93,110,.1)!important;border:1px solid rgba(255,93,110,.34)!important;
    color:#ffb3ba!important;border-radius:10px!important;font-size:12px!important;
    letter-spacing:.01em;animation:shake .3s}
  @keyframes shake{0%,100%{transform:translateX(0)}25%{transform:translateX(-4px)}75%{transform:translateX(4px)}}
  @media (prefers-reduced-motion:reduce){
    .seal,body::after,#bg-fx .horizon::before,#err{animation:none!important}}
</style>
<!--TW_CSS-->
</head>
<body class="text-gray-100 flex items-center justify-center min-h-screen">
<div id="bg-fx" aria-hidden="true"><div class="stars"></div><div class="horizon"></div></div>
<div class="w-full max-w-sm">
  <div class="login-card rounded-2xl p-8">
    <div class="text-center mb-7">
      <div class="seal">⚔</div>
      <h1 class="lg-title mt-4">혼종 사령부</h1>
      <p class="lg-sub">HONJONG COMMAND</p>
      <p class="lg-note">AION2 함대 관제</p>
    </div>
    <div id="err" class="hidden px-4 py-2.5 mb-4"></div>
    <div class="lg-field">
      <label class="lg-lab" for="pw">비밀번호</label>
      <input id="pw" type="password" placeholder="••••••••" autofocus autocomplete="current-password"
        onkeydown="if(event.key==='Enter')login()">
    </div>
    <button id="lg-btn" onclick="login()" class="login-btn w-full py-3">
      들어가기
    </button>
  </div>
</div>
<script>
// ★상태 전부 구현(2026-08-16)★ — 예전엔 누르고 나서 응답이 올 때까지 아무 반응이
//   없어서 두 번 세 번 누르게 됐다(그만큼 잠금 카운터도 빨리 찬다). 누르는 즉시
//   버튼을 잠그고 '확인 중'으로 바꾼다. 서버가 잠금(429)을 주면 그 문구를 그대로 보여준다.
async function login() {
  const btn = document.getElementById('lg-btn');
  const e   = document.getElementById('err');
  const pw  = document.getElementById('pw').value;
  if (btn.disabled) return;
  e.classList.add('hidden');
  btn.disabled = true; btn.textContent = '확인 중…';
  try {
    const r = await fetch('/auth/login', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({password: pw})
    });
    if (r.ok) { btn.textContent = '들어가는 중…'; location.href = '/'; return; }
    let msg = '비밀번호가 틀렸습니다.';
    try { const j = await r.json(); if (j && j.detail) msg = j.detail; } catch(_) {}
    if (r.status === 429 && msg === '비밀번호가 틀렸습니다.') msg = '시도가 너무 많습니다. 잠시 후 다시 시도하세요.';
    e.textContent = msg; e.classList.remove('hidden');
  } catch(_) {
    e.textContent = '서버에 연결할 수 없습니다.'; e.classList.remove('hidden');
  } finally {
    if (btn.textContent !== '들어가는 중…') { btn.disabled = false; btn.textContent = '들어가기'; }
    const p = document.getElementById('pw'); p.value = ''; p.focus();
  }
}
</script>
</body></html>"""


# ─────────────────────────────────────────────────────────────────────────────
# 로그인 무차별 대입(brute force) 방어 — 2026-07-27
# 배경: 프로그램이 외부로 배포되면서 대시보드 주소가 알려짐. 비밀번호가 짧으면
#       조합 수가 적어 자동화 도구로 수 초 내 전수 시도가 가능하다. 레이트 리밋이 없으면
#       그 시도를 막을 수단이 전혀 없으므로, IP별 실패 누적 + 점증 잠금으로 차단한다.
# 구현: Railway 단일 인스턴스라 인메모리로 충분(재시작 시 초기화되지만 공격도 처음부터).
# ─────────────────────────────────────────────────────────────────────────────
LOGIN_MAX_FAILS   = 5           # 이 횟수를 넘기면 잠금
LOGIN_WINDOW      = 300.0       # 실패 누적 관측 창(초)
LOGIN_LOCK_STEPS  = (60, 300, 900, 3600)   # 잠금 시간 점증(초) — 반복 공격일수록 길게
GLOBAL_MAX_FAILS  = 60          # 창 안 전체 실패 상한(여러 IP 분산 시도 완화)
_LOGIN_FAILS: dict = {}         # ip -> {"n": int, "since": float, "until": float, "step": int}
_LOGIN_GLOBAL = {"n": 0, "since": 0.0}


def _ip_from_xff(xff: str, peer: str) -> str:
    """★X-Forwarded-For 위조 방어(2026-07-27 보안감사 critical).
    XFF는 'client, proxy1, proxy2…' 순서로 각 프록시가 '자기가 본 주소'를 뒤에 붙인다.
    따라서 맨 앞 값은 클라이언트가 마음대로 적어 보낼 수 있다 — 그걸 신뢰하면
      ① 매 요청 다른 IP를 적어 레이트리밋을 무한 우회하고
      ② 남의 IP를 적어 그 사람을 잠가버리는 역공격(DoS)까지 된다.
    신뢰할 수 있는 건 '우리 앞단 프록시가 붙인' 맨 뒤 값이므로 오른쪽부터 채택한다."""
    parts = [p.strip() for p in (xff or "").split(",") if p.strip()]
    if parts:
        return parts[-1]
    return peer or "unknown"


def _client_ip(request: Request) -> str:
    """프록시(Railway) 뒤 실제 클라이언트 IP — 위조 불가한 최우측 항목 사용"""
    peer = request.client.host if request.client else ""
    return _ip_from_xff(request.headers.get("x-forwarded-for", ""), peer)


def _login_locked_for(ip: str) -> float:
    """남은 잠금 시간(초). 0이면 시도 허용. (전역 상한은 '잠금'이 아니라 '지연'으로만 쓴다)"""
    now = time.time()
    rec = _LOGIN_FAILS.get(ip)
    if rec and rec["until"] > now:
        return rec["until"] - now
    return 0.0


def _global_overloaded() -> bool:
    """★전역 실패 상한은 '차단'이 아니라 '지연'에만 쓴다(2026-07-27 보안감사).
    차단으로 쓰면 공격자가 일부러 실패를 60회 쌓아 주인님까지 못 들어오게 만드는
    값싼 서비스 거부 스위치가 된다. 분산 시도 속도만 떨어뜨리는 용도로 격하.★"""
    now = time.time()
    g = _LOGIN_GLOBAL
    if now - g["since"] > LOGIN_WINDOW:
        g["n"], g["since"] = 0, now
    return g["n"] >= GLOBAL_MAX_FAILS


def _login_failed(ip: str):
    now = time.time()
    rec = _LOGIN_FAILS.get(ip)
    if not rec or now - rec["since"] > LOGIN_WINDOW:
        rec = {"n": 0, "since": now, "until": 0.0, "step": 0}
        _LOGIN_FAILS[ip] = rec
    rec["n"] += 1
    g = _LOGIN_GLOBAL
    if now - g["since"] > LOGIN_WINDOW:
        g["n"], g["since"] = 0, now
    g["n"] += 1
    if rec["n"] >= LOGIN_MAX_FAILS:
        lock = LOGIN_LOCK_STEPS[min(rec["step"], len(LOGIN_LOCK_STEPS) - 1)]
        rec["until"] = now + lock
        rec["step"] += 1
        rec["n"] = 0
        rec["since"] = now
        print(f"[SECURITY] 로그인 실패 누적 → {ip} {lock}초 차단 (누적 잠금 {rec['step']}회)")
    if len(_LOGIN_FAILS) > 5000:        # 메모리 폭주 방지
        for k in [k for k, v in _LOGIN_FAILS.items() if v["until"] < now - 3600][:2000]:
            _LOGIN_FAILS.pop(k, None)


def _login_ok(ip: str):
    _LOGIN_FAILS.pop(ip, None)


# ★Tailwind 는 미리 뽑은 CSS 를 인라인으로(2026-09-23 반응속도)★ — 예전엔 두 화면이
#   cdn.tailwindcss.com(Play CDN, 브라우저 안 JIT)을 받아 ★브라우저에서★ 클래스를 만들었다:
#   첫 화면이 그 스크립트를 받고·돌리길 기다렸고, 처음 쓰는 클래스는 한 프레임 뒤에 칠해졌다.
#   이제 tw_build.py 가 같은 생성기로 뽑아 둔 static/tw.css 를 </head> 바로 앞(= Play CDN 이
#   <style> 을 붙이던 자리, 캐스케이드 순서가 같다)에 넣는다. 파일이 없으면 예전 CDN 으로 돌아간다.
#   새 클래스를 쓰면 tests/test_tailwind.py 가 빨간불 → `python tw_build.py`.
TW_CSS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "tw.css")
_TW_CDN = ('<script src="https://cdn.tailwindcss.com"></script>\n'
           "<script>tailwind.config={darkMode:'class'}</script>")


def _tw_inline(html: str) -> str:
    try:
        css = open(TW_CSS_PATH, encoding="utf-8").read()
        if "--tw-" not in css or "</style" in css.lower():
            raise ValueError("tw.css 가 이상하다")
        tag = '<style id="tw-built">\n' + css + '</style>'
    except Exception as e:
        print(f"[tailwind] static/tw.css 를 못 씀({e.__class__.__name__}) — Play CDN 으로 대신한다")
        tag = _TW_CDN
    return html.replace("<!--TW_CSS-->", tag, 1)


HTML_LOGIN = _tw_inline(HTML_LOGIN)       # HTML_DASHBOARD 는 정의 뒤(대시보드 라우트 앞)에서 같은 함수로


@app.get("/login", response_class=HTMLResponse)
async def login_page():
    return HTML_LOGIN


@app.post("/auth/login")
async def do_login(request: Request, response: Response):
    ip = _client_ip(request)
    wait = _login_locked_for(ip)
    if wait > 0:
        raise HTTPException(status_code=429,
                            detail=f"로그인 시도가 너무 많습니다. {int(wait) + 1}초 후 다시 시도하세요.")
    if _global_overloaded():
        await asyncio.sleep(1.5)      # 분산 시도 감속 — 차단이 아니라 지연(정상 로그인은 통과)
    try:
        body = await request.json()
    except Exception:
        _login_failed(ip)
        raise HTTPException(status_code=400, detail="잘못된 요청")
    # 비밀번호 → 테넌트 결정 (테넌트별 독립 대시보드, 2026-07-25)
    # 타이밍 차이로 비번을 좁히지 못하게 상수시간 비교로 전체 후보를 훑는다
    supplied = (body.get("password") if isinstance(body, dict) else "") or ""   # 목록 본문 500 (2026-09-23)
    tenant = None
    for pw, tn in PW_TO_TENANT.items():
        if _ct_eq(supplied, pw):
            tenant = tn
    if tenant and tenant in KILLED_TENANTS:
        raise HTTPException(status_code=403, detail="이용이 중지되었습니다. 판매자에게 문의하세요")
    if tenant and tenant_expired(tenant):
        raise HTTPException(status_code=403, detail="이용 기간이 만료되었습니다")
    if not tenant:
        _login_failed(ip)
        await asyncio.sleep(0.5)        # 자동화 도구의 초당 시도 수를 떨어뜨림
        raise HTTPException(status_code=401, detail="Wrong password")
    _login_ok(ip)
    token = new_session(tenant)
    secure = request.headers.get("x-forwarded-proto", "http") == "https"
    response.set_cookie("session", token, httponly=True, samesite="lax",
                        secure=secure, max_age=604800)
    return {"ok": True}


@app.get("/auth/logout")
async def do_logout(response: Response):
    response.delete_cookie("session")
    return RedirectResponse("/login")


@app.get("/ping")
async def ping():
    """재시작 감지용 — 대시보드가 폴링해서 boot 값이 바뀌면 자동 새로고침. (인증 불필요, 랜덤 id만 노출)"""
    return JSONResponse({"boot": SERVER_BOOT_ID})


# 렌탈 exe ↔ 서버 라이선스 응답 서명용 공유 비밀 (exe에도 동일 값 각인 — 가짜 서버로 우회 방지)
LICENSE_SECRET = os.getenv("LICENSE_SECRET", "aion2-license-v1-7f3a")


# ─── 전역 설정 KV (각성 난이도 프리셋 등, 2026-07-26) — 테넌트 스코프 ────────
# ★비밀 설정은 API 키로 못 읽는다 (2026-08-16)★
#   매크로 API 키는 ★공개 exe·공개 저장소에 각인★돼 있어(구조적) 유출을 전제해야 한다.
#   그런데 /setting/{key} 는 API 키 조회를 허용하므로, 여기에 비번을 넣으면
#   ★exe 받은 사람 누구나 꺼낼 수 있다★ — 내가 "대시보드 세션 전용이라 막힌다"고
#   설명했는데 이 엔드포인트를 못 봐서 틀린 말이었다(사용자 확인 중 발견).
#   매크로가 실제로 읽는 설정은 awakening_preset / sale_price 둘뿐이라(실측) 무해하다.
#   parsec_pw 는 명령 args 로만 배달된다(enrich_cmd_args) — 매크로는 조회할 필요가 없다.
SECRET_SETTINGS = {"parsec_pw", "parsec_id"}
# ★매크로(API 키)가 읽어도 되는 키 — 허용 목록 (2026-09-12 전수조사 D5)★
#   예전엔 「비밀 두 개만 빼고 전부」였다(부정 목록). 그래서 유출 전제인 API 키로
#   `corridor_prog_all`(전 테넌트 회랑 진행)·`rental_kill`(차단된 지인 목록)이 읽혔다.
#   매크로가 실제로 읽는 키는 lc/ 전수 grep 으로 둘뿐이다. 새 키가 필요하면 여기 더한다.
MACRO_READABLE_SETTINGS = {"awakening_preset", "sale_price", "pkt_info_pcs"}   # pkt_info_pcs = 2026-12-03 패킷 값을 쓸 PC 목록(콤마, 기본 빈값)
# ★서버가 스스로 관리하는 키 — /setting/{key} POST 로는 못 쓴다 (2026-09-24 #114 B-DB10)★
#   이 키들은 전용 엔드포인트(은퇴·계정없음 표시)나 서버 내부(순환·회랑·어비스·텔레그램 커서)가 통째로 쓴다.
#   /setting 은 100자에서 자르므로, 세션으로 retired_pcs 를 한 번 POST 하면 메모리(RETIRED_PCS)는 그대로인데
#   저장본만 잘려 ★다음 재시작에 은퇴 PC 가 되살아났다★(콤마 목록 중간 절단). 순환 상태·텔레그램 오프셋도 같다.
#   rot_allow(카나리아 게이트)·parsec_map 은 /rotate/allow·파섹 지도 엔드포인트가 검증하고 쓴다 — /setting 은 그 검증을 건너뛴다.
#   읽기(GET, 세션)는 그대로 둔다. 새 서버 관리 키를 만들면 여기 더한다(시험 test_setting_reserved 가 set_setting 호출처와 대조).
SERVER_MANAGED_SETTINGS = {"retired_pcs", "no_account_pcs", "banned_accts", "rot_excluded", "abyss_acc_all", "corridor_prog_all", "lan_cache_last",
                           "acct_rotate", "acct_rotate.broken", "tg_poller_lease", "tg_offset",
                         "rot_allow", "parsec_map", "bug_pins", "scout_alerted", "idverify_hold", "pkt_reader"}   # bug_pins = #271 버그스샷 핀(POST /bugs/pin 만 쓴다)
_SERVER_MANAGED_NS = {ns("main", k) for k in SERVER_MANAGED_SETTINGS}   # 소독 뒤 모양(/setting 이 실제로 쓰는 키)


@app.get("/setting/{key}")
async def get_setting_ep(key: str, request: Request):
    """매크로(X-Api-Key)와 대시보드(세션) 양쪽 조회 허용 — ★비밀 키는 세션만★."""
    if key in SECRET_SETTINGS:
        tenant = check_session(request)          # API 키로는 못 읽는다
    elif key in MACRO_READABLE_SETTINGS:
        tenant = check_api_key(request) or check_session(request)
    else:
        tenant = check_session(request)          # ★그 밖은 세션만★ (2026-09-12)
    if not tenant:
        raise HTTPException(status_code=401)
    val = await get_setting(ns(tenant, key))
    return JSONResponse({"key": key, "value": val})


@app.post("/setting/{key}")
async def set_setting_ep(key: str, request: Request):
    """대시보드(세션)에서 설정 변경."""
    tenant = _require_session(request)
    # ★B-DB10★ 전용 길이 있는 서버 관리 키 — 잘린 값으로 덮지 않게.
    #   ★저장 키로 대조한다 (2026-09-24 아이온2 반증)★ — 값은 ns(tenant, key) = clean_pc_id 소독 뒤 키에 저장되므로
    #   날 키만 보면 `retired%23pcs`(→ retired_pcs)·`tg%40offset`·`rot%2Callow` 가 200 으로 통과해 그 키를 덮었다.
    if key in SERVER_MANAGED_SETTINGS or ns("main", key) in _SERVER_MANAGED_NS:
        raise HTTPException(status_code=400, detail="서버가 관리하는 설정이라 /setting 으로는 못 바꿉니다: %s" % key)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400)
    val_raw = str(body.get("value", ""))
    # rental_kill은 테넌트 나열이라 100자 상한이 이름을 중간에서 잘라 '무경고 킬 누락/오차단'을
    # 만들 수 있다(리뷰 2026-08-06 major) — 이 키만 1000자. 나머지 설정은 기존 100자 유지.
    # ★★키마다 상한이 다르다 — 넘치면 ★조용히 잘려서★ 값이 깨진다★★
    #   rental_kill : 테넌트 나열이라 100자면 이름이 중간에서 잘려 '무경고 킬 누락/오차단'
    #                 (리뷰 2026-08-06 major)
    #   ai_dungeon_done : ★AI 던전 추천의 완료 체크★ (2026-08-22). {"day":"...","keys":[...]}
    #                 형태이고 캐릭이 150명대라 100자는 ★수십 배 부족★ 하다.
    #                 100자로 자르면 JSON 이 깨져 파싱 실패 → 체크가 매번 초기화된다
    #                 (직원분들이 "체크했는데 사라진다" 를 겪게 된다). 배포 전 게이트에서 잡음.
    # ★B-NEW1 (2026-09-23)★ ai_kina_sold 는 {"day","keys":[PC…]} JSON 이라 기본 100자면 PC 9대쯤에서
    #   잘려 ★깨진 JSON★ 이 저장되고 판매완료 체크가 통째로 풀렸다. (ops/02_서버_대시보드.py 에 _CAP 사본 있음)
    #   exe_test_pin : ★시험 exe 핀★ (2026-10-11) {"PC-01":{"version","sha256"(64),"until","seed"?}} — PC 하나가 ~175자, 24대여도 6000 안.
    #                 기본 100자면 64자리 sha 에서 잘려 JSON 이 깨진다. 잘리면 핀이 통째로 무시된다(_pin_pick) — 안전한 쪽이지만 시험이 안 먹는다.
    _CAP = {"rental_kill": 1000, "ai_dungeon_done": 8000, "ai_kina_sold": 4000, "exe_test_pin": 6000, "pkt_info_pcs": 600}
    val = val_raw[:_CAP.get(key, 100)]
    if len(val_raw) > len(val):
        print(f"[설정] ★{key} 값이 상한({_CAP.get(key,100)})을 넘어 잘렸다★ — {len(val_raw)}자")
    await set_setting(ns(tenant, key), val)
    # 렌탈 킬스위치(2026-08-06): main 세션의 rental_kill 저장 즉시 메모리 반영.
    # 지인 테넌트가 같은 키를 저장해도 자기 네임스페이스 설정일 뿐 여기 안 닿는다.
    if tenant == "main" and key == "rental_kill":
        KILLED_TENANTS.clear()
        KILLED_TENANTS.update(_parse_killed(val))
        # 오타·미등록 이름을 응답에 실어 무음 실패를 막는다(리뷰: ok:true만 주면 킬 실패를 모름)
        unknown = sorted(t for t in KILLED_TENANTS if t not in TENANTS)
        print(f"[KILL] 렌탈 킬스위치 갱신: {sorted(KILLED_TENANTS) or '(전원 해제)'}"
              + (f" / ★미등록 이름(효과 없음): {unknown}★" if unknown else ""))
        return JSONResponse({"ok": True, "killed": sorted(KILLED_TENANTS),
                             "unknown": unknown, "truncated": len(val_raw) > len(val)})
    return JSONResponse({"ok": True})


@app.post("/license")
async def license_check(request: Request):
    """렌탈 exe 기간제 검증(2026-07-26). 만료 키는 check_api_key에서 이미 None이므로
    여기서는 '키 자체는 등록돼 있으나 만료'까지 구분해 알려준다. 응답은 HMAC 서명."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400)
    key = body.get("api_key", "")          # str 아니면 _ct_eq 가 불일치로 본다 (2026-09-23)
    nonce = str(body.get("nonce", ""))[:64]   # 리플레이 방지용 클라 난수(서명에 포함)
    # ★키 판별 오라클 차단(2026-07-27 보안감사 critical): 이 엔드포인트는 무인증이라
    #   check_api_key의 실패 카운터를 우회해 무제한으로 키 정오를 물어볼 수 있었다.
    #   → 같은 IP 실패 카운터를 공유하고, 상수시간 비교를 쓰고, 지연을 준다.★
    ip = _client_ip(request)
    if _key_probe_blocked(ip):
        raise HTTPException(status_code=429, detail="too many attempts")
    tenant = None
    for _k, _tn in KEY_TO_TENANT.items():
        if _ct_eq(key, _k):
            tenant = _tn
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    if not tenant:
        _key_probe_failed(ip)
        await asyncio.sleep(0.4)
        # ★reason을 'unknown_key'로 구분해주면 '등록된 키인지'까지 알려주는 셈 → 단일화★
        payload = {"valid": False, "reason": "invalid", "expires": "", "now": now, "nonce": nonce}
    elif tenant in KILLED_TENANTS:
        # ★킬스위치(2026-08-06): 기간 만료가 아니라 판매자가 서버에서 내린 즉시 중지.
        #   클라(license_guard)는 이 reason을 받으면 재시도 없이 바로 정지한다.★
        payload = {"valid": False, "reason": "killed", "expires": "", "now": now, "nonce": nonce}
    elif tenant_expired(tenant):
        payload = {"valid": False, "reason": "expired", "expires": (TENANTS[tenant].get("expires") or ""), "now": now, "nonce": nonce}
    else:
        payload = {"valid": True, "reason": "", "expires": (TENANTS[tenant].get("expires") or ""), "now": now, "nonce": nonce}
    base = f"{payload['valid']}|{payload['reason']}|{payload['expires']}|{payload['now']}|{nonce}"
    payload["sig"] = hmac.new(LICENSE_SECRET.encode(), base.encode(), hashlib.sha256).hexdigest()
    return JSONResponse(payload)


def _bucket_count(items, top: int = 0) -> dict:
    """[진단] 값별 개수. top>0 이면 많은 순 top 개만 (2026-09-10)."""
    d: dict[str, int] = {}
    for x in items:
        d[str(x)] = d.get(str(x), 0) + 1
    if top:
        return dict(sorted(d.items(), key=lambda kv: -kv[1])[:top])
    return dict(sorted(d.items()))


@app.get("/diag/egress")
async def diag_egress(request: Request):
    """[진단] 나가는 바이트(Railway 청구 Network) — 경로 묶음별 · /img 파일별 · /check 가 권한 이미지별.
    ★/check 가 같은 이미지를 계속 권하고(check_offer) /img 가 같은 파일을 계속 내주면 = 업데이터 재다운로드 고리★."""
    if check_session(request) != "main":
        raise HTTPException(status_code=401)
    up = max(1.0, time.time() - _EGRESS["since"])

    def _top(t, n=20):
        rows = sorted(t.items(), key=lambda kv: -kv[1]["bytes"] if "bytes" in kv[1] else -kv[1]["n"])[:n]
        out = []
        for k, v in rows:
            r = {"key": k, "n": v["n"], "n_per_h": round(v["n"] * 3600 / up, 1)}
            if "bytes" in v:
                r.update(bytes=v["bytes"], mb_per_h=round(v["bytes"] * 3600 / up / 1e6, 2),
                         gb_per_month=round(v["bytes"] * 86400 * 30 / up / 1e9, 1))
            out.append(r)
        return out
    tot = sum(v["bytes"] for v in _EGRESS["route"].values())
    return {"uptime_s": int(up), "total_bytes": tot,
            "total_gb_per_month": round(tot * 86400 * 30 / up / 1e9, 1),
            "usd_per_month_at_0.05": round(tot * 86400 * 30 / up / 1e9 * 0.05, 2),
            "route": _top(_EGRESS["route"], 30), "img": _top(_EGRESS["img"]),
            "img_ip_capped": _IMG_CAP_HITS, "check_offer": _top(_EGRESS["check_offer"]),
            "out": _top(_EGRESS["out"]), "dl": _top(_EGRESS["dl"], 30), "pkt": _top(_EGRESS["pkt"], 30),
            "ws_clients": [dict(manager.meta.get(id(w)) or {}, tenant=t,
                                age_s=int(time.time() - (manager.meta.get(id(w)) or {}).get("at", time.time())))
                           for w, t in list(manager.active)],
            "note": "앱이 소켓에 넘긴 바이트(HTTP 는 gzip 뒤, WS 는 permessage-deflate 앞). Railway 청구와 ±."}


# ==============================================================================
# [진단] 메모리 (2026-09-27 Railway 청구 Memory ≈920MB 평균 · $9.24/월 — ★재기만 한다★)
#   청구는 컨테이너 cgroup 사용량이라 ★파이썬 객체만이 아니다★ — 페이지 캐시(SQLite·버그 PNG·exe 를
#   읽은 흔적)와 glibc 가 OS 에 안 돌려준 빈 칸(단편화)이 같이 잡힌다. 그래서 셋을 갈라 보여준다:
#     cgroup(anon/file) · 프로세스 RSS · 큰 전역 캐시 크기.  ?types=1 은 객체 종류별 개수(느림 ~1초).
#   MEM_TRACE=1 로 띄우면 tracemalloc 상위 줄도 준다(메모리 더 먹는다 — 잴 때만).
#   POST /diag/mem/trim = malloc_trim(0) 전후 RSS — ★줄면 단편화, 안 줄면 진짜 들고 있는 것★.
# ==============================================================================
if os.environ.get("MEM_TRACE") == "1":
    import tracemalloc as _tm
    _tm.start(1)


def _mem_proc() -> dict:
    out = {}
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as f:
            for ln in f:
                k, _, v = ln.partition(":")
                if k in ("VmRSS", "VmHWM", "RssAnon", "RssFile", "VmSwap"):
                    out[k] = int(v.split()[0]) * 1024
    except Exception:
        pass
    for p, name in (("/sys/fs/cgroup/memory.current", "cg_current"), ("/sys/fs/cgroup/memory.peak", "cg_peak")):
        try:
            with open(p) as f:
                out[name] = int(f.read().strip())
        except Exception:
            pass
    try:
        with open("/sys/fs/cgroup/memory.stat") as f:
            for ln in f:
                k, _, v = ln.partition(" ")
                if k in ("anon", "file", "kernel", "sock", "shmem", "file_mapped", "inactive_file", "active_file"):
                    out["cg_" + k] = int(v)
    except Exception:
        pass
    return out


MEM_SAMPLE_S = 300.0                         # 5분마다 한 점 — 부팅 뒤 기울기(새는가·단편화인가)를 본다
_MEM_SERIES: list = []                       # [{"up_s","rss","anon","file","cg"}] 최근 576점(48시간)
_MEM_NEXT = [0.0]
_MEM_N = [0]                                 # 찍은 점 수(누적) — len(_MEM_SERIES) 는 576 에서 멈춘다(반증 2026-09-27)


_LIBC = [None]


def _malloc_trim() -> int:
    """glibc 가 쥐고 있는 빈 칸을 OS 에 돌려준다. 리눅스 밖이면 -1."""
    try:
        if _LIBC[0] is None:
            import ctypes
            _LIBC[0] = ctypes.CDLL("libc.so.6")
        return int(_LIBC[0].malloc_trim(0))
    except Exception:
        _LIBC[0] = False
        return -1


def _mem_sample_tick(now: float) -> None:
    """감시견이 0.5초마다 부른다 — 5분에 한 번만 /proc 두세 줄을 읽는다(루프 안 막음). 1시간마다 로그 한 줄."""
    if now < _MEM_NEXT[0]:
        return
    _MEM_NEXT[0] = now + MEM_SAMPLE_S
    try:
        m = _mem_proc()
        pt = {"up_s": int(time.time() - SERVER_BOOT_TS), "rss": m.get("VmRSS"), "anon": m.get("cg_anon"),
              "file": m.get("cg_file"), "cg": m.get("cg_current")}
        _MEM_SERIES.append(pt)
        del _MEM_SERIES[:-576]
        _MEM_N[0] += 1
        if _MEM_N[0] % 12 == 0:
            _malloc_trim()                   # 한 시간마다 — +1h 실측: 불어난 anon 12.6MB 가 trim 으로 전부 돌아왔다(단편화)
        if _MEM_N[0] % 12 == 1:
            print(f"[mem] up={pt['up_s']}s rss={(pt['rss'] or 0) >> 20}MB cg={(pt['cg'] or 0) >> 20}MB "
                  f"anon={(pt['anon'] or 0) >> 20}MB file={(pt['file'] or 0) >> 20}MB", flush=True)
    except Exception:
        pass


def _mem_deep(obj, budget: int = 300_000) -> tuple:
    """(대략 바이트, 다 셌나) — dict/list/tuple/set/bytes/str 만 따라간다. 너무 크면 budget 에서 멈춘다."""
    seen, stack, total, n = set(), [obj], 0, 0
    while stack:
        o = stack.pop()
        if id(o) in seen:
            continue
        seen.add(id(o))
        n += 1
        if n > budget:
            return total, False
        try:
            total += sys.getsizeof(o)
        except Exception:
            continue
        if isinstance(o, dict):
            stack.extend(o.keys())
            stack.extend(o.values())
        elif isinstance(o, (list, tuple, set, frozenset)) or type(o).__name__ == "deque":
            stack.extend(o)
    return total, True


@app.get("/diag/mem")
async def diag_mem(request: Request, types: int = 0):
    if check_session(request) != "main":
        raise HTTPException(status_code=401)
    g = globals()
    rows = []
    for name, v in list(g.items()):
        if not name.startswith("_") or not (isinstance(v, (dict, list, set)) or type(v).__name__ == "deque"):
            continue
        b, full = _mem_deep(v)
        if b >= 64 << 10:
            rows.append({"name": name, "len": len(v), "bytes": b, "complete": full})
    rows.sort(key=lambda r: -r["bytes"])
    out = {"proc": _mem_proc(), "globals_over_64k": rows[:30], "series_5min": _MEM_SERIES[-288:],
           "note": "cg_* = Railway 가 재는 컨테이너(파일 캐시 포함) · RssAnon = 파이썬 힙 · globals = 우리가 쥔 것(대략)"}
    try:
        import gc
        out["gc_counts"] = gc.get_count()
        if types:
            cnt: dict = {}
            for o in gc.get_objects():
                t = type(o).__name__
                cnt[t] = cnt.get(t, 0) + 1
            out["types_top"] = sorted(cnt.items(), key=lambda kv: -kv[1])[:25]
    except Exception as e:
        out["gc_err"] = str(e)[:80]
    if os.environ.get("MEM_TRACE") == "1":
        snap = _tm.take_snapshot()
        out["tracemalloc_top"] = [{"at": str(s.traceback[0]), "bytes": s.size, "n": s.count}
                                  for s in snap.statistics("lineno")[:25]]
    return out


@app.post("/diag/mem/trim")
async def diag_mem_trim(request: Request):
    if check_session(request) != "main":
        raise HTTPException(status_code=401)
    before = _mem_proc()
    try:
        import ctypes
        freed = ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception as e:
        return {"ok": False, "why": f"malloc_trim 없음: {e.__class__.__name__}", "before": before}
    return {"ok": True, "released": bool(freed), "before": before, "after": _mem_proc()}


@app.get("/diag/volume")
async def diag_volume(request: Request):
    """[진단] #432-d 데이터 볼륨의 실제 쓰기 속도 — 1MB 순차 쓰기+fsync, 4KB×20 쓰기+fsync 를 볼륨과 /tmp 에서 각각 잰다.
    ★이 천장을 알아야 «쓰기량을 얼마로 줄여야 하나» 가 숫자가 된다.★ main 세션만. 임시 파일은 바로 지운다(DB 는 안 건드림)."""
    if check_session(request) != "main":
        raise HTTPException(status_code=401)

    def _probe(dirpath: str) -> dict:
        out = {"dir": dirpath}
        p = os.path.join(dirpath, ".diag_vol_%d.tmp" % os.getpid())
        try:
            blob = os.urandom(1024 * 1024)
            t = time.perf_counter()
            with open(p, "wb") as f:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            out["w1mb_fsync_ms"] = round((time.perf_counter() - t) * 1000, 1)
            small = os.urandom(4096)
            lat = []
            with open(p, "r+b") as f:
                for i in range(20):
                    t = time.perf_counter()
                    f.seek(i * 4096)
                    f.write(small)
                    f.flush()
                    os.fsync(f.fileno())
                    lat.append((time.perf_counter() - t) * 1000)
            lat.sort()
            out["w4kb_fsync_x20_ms"] = {"p50": round(lat[10], 1), "max": round(lat[-1], 1), "total": round(sum(lat), 1)}
        except Exception as e:
            out["err"] = "%s: %s" % (e.__class__.__name__, str(e)[:100])
        finally:
            try:
                os.remove(p)
            except OSError:
                pass
        return out

    import tempfile as _tf
    vdir = os.path.dirname(_database_mod.DB_PATH) or "."
    return {"volume": await asyncio.to_thread(_probe, vdir), "tmp": await asyncio.to_thread(_probe, _tf.gettempdir())}


@app.get("/diag/status_trail")
async def diag_status_trail(request: Request, pc: str = "", n: int = 20):
    """[진단] ★서버가 받은 status 전이(어느 값에서 어느 값으로, 몇 시에, WS/HTTP 어느 길로)★ — #457.
    pc 를 주면 그 PC 의 최근 n 건, 안 주면 PC 별 최근 3건. 시각은 UTC(서버 수신). main 세션만. 아무것도 안 고친다."""
    if check_session(request) != "main":
        raise HTTPException(status_code=401)
    n = max(1, min(int(n or 20), TRAIL_KEEP))
    if pc:
        return JSONResponse({"pc": pc, "trail": list(_TRAIL.get(ns("main", pc)) or [])[-n:], "keep": TRAIL_KEEP})
    out = {}
    for k, v in _TRAIL.items():
        t, raw = split_ns(k)
        if t == "main":
            out[raw] = v[-3:]
    return JSONResponse({"pcs": out, "keep": TRAIL_KEEP})


@app.get("/diag/perf")
async def diag_perf(request: Request):
    """[진단] ★서버가 굳는가★ 를 보는 창구 (2026-09-10 주인님 지시).

    ★읽는 법★
      · stalls        : 이벤트 루프가 1초 이상 늦게 깨어난 기록(최근 300건).
                        ★여기 줄이 있으면 그 시각에 서버가 통째로 굳은 것★ 이고,
                        같은 시각에 함대 WS 가 한꺼번에 떨어졌을 것이다(macro_ws 를 같이 적는다).
      · perf          : 무거운 함수의 호출수·누적/최대 시간(ms).
                        build_full_state 의 ms_max 가 크면 그것이 굳음의 자리다.
                        push_state_skipped 는 ★보는 사람이 없어 안 만든 횟수★ (= 아낀 일).
                        bug_counts_cached 는 ★폴더를 안 훑고 넘어간 횟수★.
      · ws            : 지금 붙어 있는 매크로/대시보드 수.
    ★이 창구는 아무것도 안 고친다.★ 세션 인증이 필요하다(공개 /health 와 다르다).
    """
    # ★★테넌트 격리 (2026-09-10 적대검증이 잡음)★★
    #   초판은 `check_session` 이 truthy 이기만 하면 다 줬다 — 그런데 그 안에
    #   ★다른 지인 테넌트 이름 목록★(bugs_cached_tenants)과 ★전 테넌트 합계 함대 규모★
    #   (ws.macro)가 들어 있었다. 바로 옆 `/health` 가 정확히 이 이유로
    #   `check_session(request) == "main"` 으로 갈라놨는데(2026-08-06 감사 minor)
    #   내가 새 창구를 내면서 그 결정을 되돌린 것이다.
    #   → ★main 세션만★ 준다. 다른 테넌트는 401(그들에게 쓸 일이 없는 창구다).
    if check_session(request) != "main":
        raise HTTPException(status_code=401)
    perf = {}
    for k, v in sorted(_PERF.items()):
        d = dict(v)
        d["ms_avg"] = round(v["ms_total"] / v["n"], 1) if v["n"] else 0.0
        d["ms_total"] = round(v["ms_total"], 1)
        d["ms_max"] = round(v["ms_max"], 1)
        d["ms_last"] = round(v["ms_last"], 1)
        perf[k] = d
    return JSONResponse({
        "code": SERVER_CODE_ID,
        "uptime_s": int(time.time() - SERVER_BOOT_TS),
        "stall_min_s": STALL_MIN_S,
        "stalls_n": len(_STALLS),
        "stalls": _STALLS[-60:],
        "stall_worst": max([x["stall_s"] for x in _STALLS], default=0.0),
        "perf": perf,
        "ws": {"macro": len(macro_ws_connections), "dashboard": len(manager.active),
               "accepts_total": _WS_ACCEPTS[0],
               "evicted_old": _WS_EVICTED[0],    # 새 연결이 밀어낸 옛 연결
               "kept_new": _WS_KEPT[0]},         # ★옛 핸들러가 새 자리를 안 지운 횟수★
        # ★끊김의 모양 (2026-09-10)★ — 수명이 한 통에 몰리면 프록시 타임아웃,
        #   why 가 예외 이름이면 서버 쪽, 같은 초에 여럿이면 진짜 동시 사건이다.
        "ws_closes_n": len(_WS_CLOSES),
        "ws_life_buckets": _bucket_count([x["bucket"] for x in _WS_CLOSES]),
        "ws_why": _bucket_count([x["why"] for x in _WS_CLOSES]),
        "status_store": _database_mod.st_stats(),
        "db_files": _database_mod.db_files(),
        "db_held": _database_mod.held_report(),
        "db_timing": {k: dict(v, ms_avg=round(v["ms_total"] / max(1, v["n"]), 2), ms_max=round(v["ms_max"], 1)) for k, v in _database_mod.TIMING.items()},
        "status_lag": _lag_report(),               # #432
        "db_locked": _DB_LOCKED,                  # #431 «database is locked» 에 걸린 곳(n·by·recent) — 쥔 쪽 단서
        "ws_per_second": _bucket_count([x["at"] for x in _WS_CLOSES], top=8),
        "ws_closes": _WS_CLOSES[-40:],
        "slow_sends": _SLOW_SENDS[-40:],          # 대시보드 한 통에 SLOW_SEND_MS 넘은 전송(2026-09-23)
        "dash_closes": _DASH_CLOSES[-40:],        # 대시보드 /ws 끊김 — why 에 code(1005·1012…)
        "bugs_cached_tenants": sorted(_BUG_COUNT_CACHE.keys()),
    })


@app.get("/health")
async def health(request: Request):
    """[진단] 업타임+메모리 — Railway 자발 재시작(배포 무관 boot 변경) 원인 추적용(2026-07-25).
    uptime이 짧으면 최근 크래시/재시작, rss가 계속 오르면 메모리 누수→OOM 의심.
    ★상세(볼륨 경로·DB 크기·버그스샷 수)는 main 세션에만(2026-08-06 감사 minor)★ —
    무인증 응답은 헬스체크에 필요한 최소치만. Railway healthcheck는 /login을 쓰므로 무관."""
    _detail = check_session(request) == "main"
    rss_mb = None
    try:
        import resource
        rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)  # Linux: KB→MB
    except Exception:
        pass
    # ★DB 영속 여부(2026-07-28 실사고): 재시작마다 pc_status/char_info가 통째로 날아가
    #   '창고키나 합계'가 뚝 떨어졌다. 살아 있는 매크로는 WS 재연결 때 char_info.json을
    #   다시 올려 복구되지만, 매크로가 죽은 PC는 복구 주체가 없어 영영 빠진다.
    #   원인은 DB_PATH가 볼륨(/data) 밖을 가리키는 것 — 여기서 바로 보이게 노출한다.
    _dbp = os.getenv("DB_PATH") or "(기본값)"
    try:
        from database import DB_PATH as _DBP
        _dbp = _DBP
    except Exception:
        pass
    # ★무인증 호출은 훑지 않는다 (2026-09-10 적대검증이 빠뜨린 곳을 잡음)★
    #   이 값은 _detail(main 세션)일 때만 응답에 실리는데 ★계산은 무조건★ 하고 있었다.
    #   레일웨이 헬스체크와 감시 탐침이 그때마다 481장짜리 폴더를 동기 listdir 했다.
    #   ★세는 규칙은 안 바꿨다★ — .png 전부 (파일명 규칙과 무관하게).
    _bugs = 0
    if _detail:
        try:
            _bugs = len([f for f in os.listdir(BUGS_DIR) if f.endswith(".png")])
        except Exception:
            pass
    out = {
        "boot": SERVER_BOOT_ID[:8],
        # ★떠 있는 코드의 지문★ — 로컬 server/main.py 의 sha256[:8] 과 같으면 내 빌드다.
        #   uptime 은 '살아 있나'만 알려주지 '무엇이 떠 있나'는 못 알려준다(2026-08-18 실사고).
        "code": SERVER_CODE_ID,
        "uptime_s": int(time.time() - SERVER_BOOT_TS),
        # ★경로 추측이 아니라 실측: 지난 부팅의 마커가 살아남았는지로 판정(_probe_volume)★
        #   false면 재시작마다 DB·스샷이 전부 사라진다 → Railway 볼륨을 마운트해야 한다.
        "disk_persisted": VOLUME_PERSISTED,
        # ★어느 빌드가 떠 있는지 밖에서 보이게 (2026-08-18)★
        #   이미지 배포처를 raw 로 바꿔 놓고 재배포를 30분 기다렸는데, 배포가 됐는지
        #   안 됐는지 확인할 방법이 없어 /check 응답만 계속 찔러 봤다. 값을 내보내면 끝난다.
        "img_base": _GH_CDN.split("//", 1)[-1][:28],
        # ★#255★ 서버가 GitHub 을 토큰으로 읽는가(값은 절대 안 준다) · 함대가 서버에서 받는가
        "gh_token": GHR.token_state(),
        "dl_relay": DL_RELAY,
        # ★★지금 /check 가 ★무슨 버전을 광고하고 있는지★ 를 밖에서 보이게 (사고 146)★★
        #   2026-08-22 실사고: 605·606·607 을 11분 안에 몰아 올렸더니 _version_cache(300초)
        #   + raw.githubusercontent 엣지 캐시가 겹쳐, 릴리스 후 ~10분간 /check 가 옛 버전을
        #   광고했다. 그동안 [업데이트] 를 누르면 서버가 exe_update 키를 통째로 빼고 주고
        #   업데이터는 그걸 ★'최신'★ 으로 읽고 조용히 끝낸다 → "눌러도 안 한다".
        #   주인님이 확인할 수단이 없었다. 이제 이 두 줄이면 1초에 판정된다.
        "serving_exe": (((_version_cache.get("data") or {}).get("exe") or {}).get("version")
                        if isinstance(_version_cache.get("data"), dict) else None),
        "version_cache_age_s": (round(time.time() - float(_version_cache.get("ts") or 0), 1)
                                if _version_cache.get("ts") else None),
        # ★#288 🔭 스카우터 심장박동★ — ticks 가 늘고 pcs_judged>0 이면 루프가 산 것(알람 0통과 구별)
        "scout": _scout_health(),
        "hot_db": _database_mod.HOT_DB,              # ★#438★ 로그·상태가 로컬 파일에 있나(상세는 main 세션 db_files)
    }
    if _detail:
        out.update({
            "rss_max_mb": rss_mb,
            "db_path": _dbp,
            "db_size_kb": (round(os.path.getsize(_dbp) / 1024, 1) if os.path.exists(_dbp) else 0),
            "db_files": _database_mod.db_files(),        # ★#438★ 주 DB(/data) · 뜨거운 DB(/tmp) 경로·크기·파일별 쓰기 시간
            "bug_files": _bugs,
            "prev_boot": (VOLUME_PREV.get("boot") or "")[:8] or None,
            "prev_boot_at": VOLUME_PREV.get("at"),
        })
    return JSONResponse(out)


@app.get("/debug/deaths")
async def debug_deaths(request: Request):
    """[진단용] death_events 원본 + 현재시각/컷오프/집계. 사망수 안 줄어드는 원인 추적."""
    tenant = _require_session(request)
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S")
    events = [e for e in await get_all_death_events() if ns_of(e.get("pc_id") or "") == tenant]
    counts = {split_ns(k)[1]: v for k, v in (await get_death_counts_since(cutoff)).items()
              if ns_of(k) == tenant}
    # pc별 이벤트 타임스탬프 나열
    by_pc: dict[str, list] = {}
    for e in events:
        by_pc.setdefault(split_ns(e["pc_id"])[1], []).append(e["created_at"])
    return JSONResponse({
        "server_now_utc": now.strftime("%Y-%m-%dT%H:%M:%S"),
        "cutoff_30m_utc": cutoff,
        "total_events": len(events),
        "counts_30m": counts,
        "events_by_pc": by_pc,
    })


# ─────────────────────────────────────────────────────────────────────────────
# Dashboard HTML
# ─────────────────────────────────────────────────────────────────────────────
HTML_DASHBOARD = r"""<!DOCTYPE html>
<html lang="ko" class="dark">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>⚔ 혼종 사령부 — AION2 관제</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<!-- Orbitron=전광판 숫자 / Black Han Sans=오늘의 한마디(굵고 팍 치는 헤드라인체)
     / Nanum Myeongjo=인용 출처(명조로 대비를 준다) -->
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@600;800&family=Black+Han+Sans&family=Nanum+Myeongjo:wght@700;800&display=swap" rel="stylesheet">
<style>
  @keyframes pulse-badge{0%,100%{opacity:1}50%{opacity:.5}}
  .pulse{animation:pulse-badge 1.5s infinite;box-shadow:0 0 9px 1px currentColor}
  .log-box{font-family:'Consolas','D2Coding',monospace}
  .scrollbar-thin::-webkit-scrollbar{width:4px}
  .scrollbar-thin::-webkit-scrollbar-track{background:transparent}
  .scrollbar-thin::-webkit-scrollbar-thumb{background:linear-gradient(#6366f1,#22d3ee);border-radius:4px}
  /* ── 카드 선택 표시 v2: 상태 글로우(초록 등)와 확실히 구분 ──
     ① 시안 이중 링 + 배경 틴트 ② 우상단 "✔ 선택됨" 뱃지 ③ ★선택 중엔 미선택 카드 디밍★ */
  /* ── 멀티계정 카드 스택(2026-08-15 사용자: "포커 카드 여러장처럼") ── */
  /* ══════════════════════════════════════════════════════════════════════
     ★★계정 탭 (2026-08-28 주인님 지시 + 직접 그린 그림)★★
       "카드형식 이렇게 하는게 좋을거같아 ★버튼 누르기도 좇같고★ 해서 내가 직접그림
        그리고 ★한개만있어도 1 표시★ 하게끔하면 ★다 카드 높낮이도 같을거고★"

     ★무엇이 문제였나★ 예전 .stack-layer 는 뒤 카드를 18px 짜리 띠로 엿보이게 했다.
       ① 누를 자리가 ★높이 16px 짜리 가로줄★ 이라 조준이 어렵다(주인님 원문)
       ② 카드 위쪽 padding 이 18px×(계정수-1) 이라 ★계정 수마다 카드 높이가 달랐다.★
          계정 1개 PC 와 5개 PC 가 한 격자에 섞이면 줄이 안 맞는다.
     ★고침★ 브라우저 탭처럼 ★카드 위에 번호 탭★ 을 붙인다.
       · 탭 줄 높이는 ★계정 수와 무관하게 항상 32px★ → 모든 카드가 같은 높이
       · ★계정이 1개여도 「1」 탭을 그린다★ (주인님 명시) → 줄이 어긋나지 않는다
       · 탭 하나가 36×26px(활성 40×29) 이라 예전 16px 띠보다 누르기 쉽다
       ★숫자는 CSS 와 같이 고쳐야 한다★ — 첫 판이 주석 22px / 실제 30px 로 갈렸다(§A4)
     ══════════════════════════════════════════════════════════════════════ */
  /* ★★한 줄 안에서 카드가 같은 높이로 늘어나게 한다 (2026-08-28 적대검증 [높1])★★
     #grid-online 은 display:grid + align-items:stretch 라 ★직계 자식★ 이 늘어난다.
     예전엔 카드 자체가 직계 자식이라 자동으로 맞았는데, 탭 때문에 wrapper 를 끼우면서
     wrapper 만 늘어나고 ★안쪽 카드는 auto 로 남았다★ = 이 수정의 목적과 정반대였다.
     (적대검증 실측: 단일계정 카드 3장이 194/194/194 → 74/194/74 로 무너졌다)
     grid-template-rows:auto 1fr 로 둘째 칸을 늘리고, 그 안에서 카드를 늘린다. */
  /* ★★min-width:0 이 없으면 카드가 옆 카드를 덮는다 (2026-08-28 주인님 스샷)★★
     grid item 과 flex item 의 기본값은 `min-width:auto` = ★내용 최소폭을 존중★ 이다.
     #grid-online 은 minmax(285px,1fr) 인데, 카드 안에 긴 것(이메일 주소·계정 칩 줄)이
     있으면 ★셀보다 넓어져 그대로 옆으로 삐져나간다.★ 예전엔 카드가 grid 직계 자식이라
     한 겹이었는데, 탭 때문에 wrapper(grid) + .acct-body(flex) 를 끼우면서 ★세 겹★ 이
     됐고 그만큼 잘 터진다. 세 곳 전부에 min-width:0 을 박는다.
     ★★내가 세 번 놓친 이유 — 재는 대상이 틀렸다 (2026-08-28)★★
     겹침을 ★wrapper 좌표★ 로만 쟀다. wrapper 는 셀에 맞아 안 겹치고
     ★안쪽 카드★ 가 셀 밖으로 나간다. 그래서 「겹침 0」이 세 번 다 거짓이었다.
     ★프로덕션 실측 (수정 켰다 껐다)★
       셀 291 → 6장이 최대 39px 넘침 / 수정 적용 0장
       셀 290 → 6장이 최대 40px 넘침 / 수정 적용 0장
       셀 289 → 7장이 최대 40px 넘침 / 수정 적용 0장
     주인님: "확대를 하면 안겹쳐지는데 축소하거나 기본 100%일때 겹쳐보여"
     — 축소하면 열이 늘어 셀이 285px(최소)에 붙고, 그때 내용이 밀어낸다. */
  .acct-stack{position:relative;display:grid;grid-template-rows:auto 1fr;min-width:0}
  .acct-stack > .acct-body{display:flex;min-width:0}
  .acct-stack > .acct-body > [id^="card-"]{flex:1 1 auto;width:100%;min-width:0}
  /* ★탭 크기 = 주인님이 지적한 바로 그 문제다★ — "버튼 누르기도 좇같고".
     예전 띠는 높이 16px. 첫 판에서 26×19px 로 만들었는데 ★실측해보니 여전히 작았다★
     → 36×26px(활성 29px). 손가락/마우스 조준이 편해지고, 줄 높이는 30px 로 고정이라
       ★계정 수와 무관하게 모든 카드가 같은 높이★ 라는 요구는 그대로 지킨다. */
  /* height 는 탭(26)+활성(29)+top(1) 보다 커야 한다 — 30 이면 활성 탭 아랫변이 1px
     잘리고 '카드에 이어 붙은' box-shadow 2px 가 통째로 클리핑된다(적대검증 [중1]) */
  /* ★overflow 는 visible 이어야 한다★ — hidden 이면 활성 탭이 카드 쪽으로 1px 겹치는
     것과 box-shadow 2px(카드와 이어 붙은 효과)가 통째로 잘린다(실측: 활성탭 아랫변 678
     vs 탭줄 677). 탭은 최대 5개 x 40px + gap = 216px 이고 카드 최소폭이 285px 이라
     가로로 넘칠 일이 없으므로 hidden 으로 막을 이유가 없다. */
  .acct-tabs{display:flex;align-items:flex-end;gap:3px;height:32px;padding-left:10px;
    min-width:0;overflow:visible}
  .acct-tab{position:relative;top:1px;min-width:36px;height:26px;padding:0 10px;
    display:inline-flex;align-items:center;justify-content:center;gap:5px;
    font-size:13px;font-weight:800;line-height:1;letter-spacing:.02em;
    background:#0d1424;border:1px solid #374151;border-bottom:none;
    border-radius:9px 9px 0 0;color:#7c8aa0;cursor:pointer;
    transition:background .15s,border-color .15s,color .15s,height .12s}
  .acct-tab:hover{background:#16203a;border-color:#6366f1;color:#c7d2fe;height:29px}
  /* ★지금 보고 있는 계정★ — 카드와 이어 붙은 것처럼 아래를 튼다 */
  .acct-tab-on{height:29px;top:1px;background:#1e293b;color:#e2e8f0;
    border-color:#4b5563;cursor:default;z-index:2;box-shadow:0 2px 0 0 #1e293b}
  .acct-tab-on:hover{background:#1e293b;border-color:#4b5563;color:#e2e8f0;height:29px}
  /* ★카드가 아직 없는 계정★ — info.txt 에 자격증명만 선언된 자리. 번호는 보여주되 못 누른다 */
  .acct-tab-none{opacity:.38;cursor:not-allowed}
  .acct-tab-none:hover{background:#0d1424;border-color:#374151;color:#7c8aa0;height:26px}
  /* #276 정지 계정 — 번호에 줄을 긋는다. #456(2026-10-14): 빨강(고장)이 아니라 ★회색 비활성★ + 활성 탭 뒤로 */
  .acct-tab-out{color:#6b7280;text-decoration:line-through;opacity:.7}
  .acct-tab .tout{font-style:normal;font-weight:900;font-size:9px;line-height:1;color:#9ca3af;text-decoration:none}
  /* #456 정지(OUT) 카드 — 점선 테두리 + 내용을 회색으로 흐리게(선택 윤곽·✔ 는 카드 자신이라 그대로) */
  .card-out{border-style:dashed}
  .card-out > *:not(.out-note){opacity:.5;filter:grayscale(1)}
  .card-out .out-note{font-size:11px;color:#9ca3af;margin:0 0 4px;font-weight:600}
  /* ★★총 ★캐릭★ 수 배지 (2026-08-28 주인님 그림 + 정정)★★ 탭 줄 ★오른쪽 끝★.
     margin-left:auto 로 밀되 flex:none 이라 탭을 밀어내지 않는다.
     탭 5개(5x40+gap 12=212) + 배지(~54) = 266 < 카드 최소폭 285 라 겹치지 않는다. */
  .acct-total{margin-left:auto;margin-right:2px;flex:none;align-self:flex-end;
    height:22px;padding:0 9px;display:inline-flex;align-items:center;gap:4px;
    font-size:11px;font-weight:800;line-height:1;letter-spacing:.02em;white-space:nowrap;
    background:#0d1424;border:1px solid #2b3648;border-bottom:none;
    border-radius:9px 9px 0 0;color:#7c8aa0;cursor:default}
  /* 캐릭 정보가 일부 계정에만 있으면(=합계가 실제보다 작을 수 있으면) 앰버로 알린다 */
  .acct-total.acct-total-gap{color:#f59e0b;border-color:#78350f}
  .acct-tab .tdot{width:5px;height:5px;border-radius:50%;background:#22c55e;
    box-shadow:0 0 5px rgba(34,197,94,.9);flex:none}
  .acct-tab .tdot-rot{background:#c084fc;box-shadow:0 0 5px rgba(192,132,252,.9)}
  /* ★사냥 완주한 계정 탭 — 숫자 옆 초록 ✓ (2026-08-29 주인님)★
     ★:hover / .acct-tab-on 이 color 를 다시 칠하므로 반드시 그 규칙들 ★뒤★ 에 온다.★ */
  .acct-tab-done{background:#0c1f16;border-color:#166534;color:#4ade80}
  .acct-tab-done:hover{background:#12301f;border-color:#22c55e;color:#86efac}
  .acct-tab-on.acct-tab-done{background:#14311f;color:#86efac;border-color:#22c55e;
    box-shadow:0 2px 0 0 #14311f}
  .acct-tab-on.acct-tab-done:hover{background:#14311f;color:#86efac;border-color:#22c55e}
  .acct-tab .tchk{font-style:normal;font-weight:900;font-size:12px;line-height:1;flex:none;
    color:#22c55e;text-shadow:0 0 6px rgba(34,197,94,.85)}
  .acct-tab-on .tchk,.acct-tab-done .tchk{color:#4ade80}
  /* ★진행도·효율이 잘 안 보인다 (2026-08-29 주인님)★ 라벨을 밝히고 값을 키운다.
     예전: 라벨 #9ca3af 14px / 값 white 14px medium → 라벨이 배경에 묻혔다. */
  .pv-k{color:#aab6c8;font-size:12px;font-weight:600;letter-spacing:.02em}
  .pv-v{color:#f8fafc;font-size:15px;font-weight:800;font-variant-numeric:tabular-nums}
  .pv-bad{color:#f87171;text-shadow:0 0 9px rgba(248,113,113,.5)}
  /* ★서버 이름이 안 보인다 (2026-08-29 주인님)★ 반투명 글자 → 칩.
     ★왜 Tailwind 클래스로 안 쓰나 (2026-08-29 정정)★ 이 대시보드는 Tailwind
     ★Play CDN★(cdn.tailwindcss.com) = 브라우저 안 JIT 다. ★그 페이지에서 처음 쓰는★
     클래스는 DOM 감시 → 생성 순서라 ★한 프레임 뒤에★ 칠해진다(실측: bg-cyan-900/80 이
     즉시 rgba(0,0,0,0) → 600ms 뒤 rgba(22,78,99,0.8)). 색이 곧 신호인 칩·배지는
     그 번쩍임이 그대로 오독이 되므로 ★자기 <style> 의 클래스★ 로 둔다.
     ※ 처음에 나는 이걸 "번들에 없어서 무시된다" 고 적었는데 ★거짓이었다★ —
        renderCards() 직후 같은 동기 블록에서 재서 생성 전 상태를 본 것이다. */
  .srv-chip{padding:1px 7px;border-radius:6px;font-size:11px;font-weight:800;line-height:1.5;
    letter-spacing:.02em;background:#0e4d5c;color:#a5f3fc;border:1px solid #0e7490}
  /* 선택 강조가 켜지면 남의 탭줄도 같이 죽인다 — 카드만 흐려지면 탭이 떠 보인다 */
  main:has(.card-sel) .acct-stack:not(:has(.card-sel)) .acct-tabs{opacity:.45}
  .card-sel{outline:2.5px solid #22d3ee!important;outline-offset:2px;
    box-shadow:0 0 0 6px rgba(34,211,238,.16),0 0 28px rgba(34,211,238,.55)!important;
    background-image:linear-gradient(160deg,rgba(34,211,238,.10),transparent 55%)!important}
  .card-sel::before{content:'✔ 선택됨';position:absolute;top:-9px;right:10px;z-index:2;
    padding:1px 8px;border-radius:999px;font-size:10px;font-weight:800;color:#04202a;letter-spacing:.02em;
    background:linear-gradient(90deg,#22d3ee,#67e8f9);box-shadow:0 0 12px rgba(34,211,238,.85)}
  main:has(.card-sel) [id^="card-"]:not(.card-sel){opacity:.45;filter:saturate(.5) brightness(.75)}
  main:has(.card-sel) [id^="card-"]:not(.card-sel):hover{opacity:.95;filter:none}
  .card-dragging{opacity:.4;outline:2px dashed #6366f1!important}
  .card-dragover{outline:2px solid #818cf8!important;outline-offset:2px}
  .menu-item{display:block;width:100%;text-align:left;padding:5px 14px;font-size:.75rem;font-weight:600;transition:background .1s}
  .menu-item:hover{background:rgba(255,255,255,.08)}

  /* ══ FABULOUS 스킨 v2 — 사이버펑크 사령부 ══
     별밭 2겹+혜성+신스웨이브 지평선+오로라. 애니메이션은 전부 transform/opacity(GPU)라
     카드 17장+WS 실시간 갱신에서도 부하 없음. 기능/DOM 무관 — 시각 전용. */
  body{background:
    radial-gradient(1400px 900px at 12% -12%,rgba(99,102,241,.30),transparent 55%),
    radial-gradient(1100px 800px at 88% 5%,rgba(232,121,249,.18),transparent 55%),
    radial-gradient(1000px 1000px at 50% 115%,rgba(34,211,238,.15),transparent 55%),
    #04060f!important;background-attachment:fixed}
  body::before{content:'';position:fixed;inset:0;pointer-events:none;z-index:-1;
    background-image:linear-gradient(rgba(129,140,248,.06) 1px,transparent 1px),linear-gradient(90deg,rgba(129,140,248,.06) 1px,transparent 1px);
    background-size:44px 44px;
    -webkit-mask-image:radial-gradient(1100px 650px at 50% 0%,#000 25%,transparent 75%);
    mask-image:radial-gradient(1100px 650px at 50% 0%,#000 25%,transparent 75%)}
  @keyframes aurora{0%,100%{transform:translate3d(-4%,-2%,0) scale(1)}50%{transform:translate3d(4%,3%,0) scale(1.14)}}
  body::after{content:'';position:fixed;top:-28vh;left:50%;width:92vw;height:58vh;margin-left:-46vw;pointer-events:none;z-index:-1;
    background:radial-gradient(closest-side,rgba(99,102,241,.30),rgba(232,121,249,.12) 45%,rgba(34,211,238,.12) 60%,transparent 74%);
    filter:blur(56px);animation:aurora 14s ease-in-out infinite}

  /* ── 배경 FX: 별밭 2겹(드리프트+트윙클) / 혜성 / 신스웨이브 지평선 그리드 ── */
  #bg-fx{position:fixed;inset:0;pointer-events:none;z-index:-1;overflow:hidden}
  #bg-fx .stars{position:absolute;left:0;right:0;top:-100%;height:200%;
    background-image:
      radial-gradient(1px 1px at 25px 35px,rgba(255,255,255,.9),transparent 45%),
      radial-gradient(1px 1px at 125px 90px,rgba(199,210,254,.8),transparent 45%),
      radial-gradient(1.6px 1.6px at 210px 160px,rgba(165,243,252,.9),transparent 45%),
      radial-gradient(1px 1px at 80px 225px,rgba(255,255,255,.55),transparent 45%),
      radial-gradient(1.3px 1.3px at 305px 60px,rgba(240,171,252,.7),transparent 45%),
      radial-gradient(1px 1px at 170px 250px,rgba(255,255,255,.4),transparent 45%);
    background-size:340px 290px;animation:star-drift 160s linear infinite}
  #bg-fx .stars.s2{background-size:560px 470px;opacity:.55;
    animation:star-drift 260s linear infinite reverse,twinkle 6s ease-in-out infinite}
  @keyframes star-drift{to{transform:translateY(50%)}}
  .fx-off #bg-fx *{animation-play-state:paused!important}  /* 탭 백그라운드 시 배경 애니 정지 */
  @keyframes twinkle{0%,100%{opacity:.55}50%{opacity:.2}}
  #bg-fx .comet{position:absolute;top:6%;left:-14%;width:190px;height:2px;border-radius:2px;
    background:linear-gradient(90deg,transparent,rgba(165,243,252,.85) 65%,#fff);
    filter:drop-shadow(0 0 8px rgba(103,232,249,.95));opacity:0;
    animation:comet 12s ease-in 3s infinite}
  @keyframes comet{0%{transform:translate3d(0,0,0) rotate(16deg);opacity:0}
    2%{opacity:1}11%{transform:translate3d(135vw,45vh,0) rotate(16deg);opacity:0}100%{opacity:0}}
  #bg-fx .horizon{position:absolute;left:-25%;right:-25%;bottom:-2px;height:30vh;opacity:.5;
    transform:perspective(430px) rotateX(63deg);transform-origin:50% 100%;overflow:hidden;
    -webkit-mask-image:linear-gradient(to top,#000 25%,transparent 96%);
    mask-image:linear-gradient(to top,#000 25%,transparent 96%)}
  #bg-fx .horizon::before{content:'';position:absolute;left:0;right:0;top:-88px;bottom:-88px;
    background:
      repeating-linear-gradient(90deg,rgba(129,140,248,.42) 0 1px,transparent 1px 64px),
      repeating-linear-gradient(0deg,rgba(232,121,249,.36) 0 1px,transparent 1px 44px);
    animation:grid-run 3s linear infinite}
  @keyframes grid-run{to{transform:translateY(44px)}}
  #bg-fx .hglow{position:absolute;left:6%;right:6%;bottom:20vh;height:2px;border-radius:2px;
    background:linear-gradient(90deg,transparent,rgba(232,121,249,.55) 30%,rgba(34,211,238,.55) 70%,transparent);
    filter:blur(1.5px);opacity:.55}

  /* ── 헤더/명령바: 유리 패널 + 네온 언더라인 스윕 ── */
  /* ★성능(2026-07-21): sticky 요소의 backdrop-filter 제거 — 뒤 배경(별밭/오로라)이 상시
     애니메이션이라 매 프레임 블러 재계산 = 사이트 느려짐의 주범. 불투명도만 올려 동일 룩. */
  .glass-header{background:rgba(6,9,20,.94)!important;
    border-bottom:1px solid rgba(99,102,241,.4);box-shadow:0 2px 28px rgba(79,70,229,.22)}
  .glass-header::after{content:'';position:absolute;left:0;right:0;bottom:-1px;height:2px;pointer-events:none;
    background:linear-gradient(90deg,transparent,#6366f1 25%,#e879f9 50%,#22d3ee 75%,transparent);
    background-size:220% 100%;animation:shine 6s linear infinite;opacity:.9}
  .cmd-bar{background:rgba(8,11,24,.92)!important;border-bottom:1px solid rgba(99,102,241,.2);box-shadow:0 6px 24px -12px rgba(0,0,0,.6)}

  /* ── 명령바 콘솔 그룹 + 네온 칩 ── */
  .cmd-group{position:relative;display:flex;flex-wrap:wrap;align-items:center;gap:6px;
    padding:8px 10px 6px;border:1px solid rgba(99,102,241,.22);border-radius:12px;
    background:linear-gradient(160deg,rgba(20,26,48,.55),rgba(10,14,28,.6))}
  .cmd-group:hover{border-color:rgba(129,140,248,.45)}
  /* ★2026-08-23 주인님: "위쪽상단에 순환용이랑 선택카드만 하는거 두개로 나눠있는게 낫겟네"★
     같은 이름의 버튼이 두 줄로 늘어서므로 ★색 테두리로 갈라놔야★ 직원이 안 헷갈린다.
     순환 = 하늘색(전 계정을 돈다) / 선택 = 회색(그 카드 한 번). */
  /* 순환 = 하늘색 굵은 테두리(전 계정을 돈다) / 선택 = 회색 점선(그 카드 한 번) */
  .cmd-rot{border:2px solid rgba(56,189,248,.75);
    background:linear-gradient(160deg,rgba(8,47,73,.75),rgba(8,20,38,.8));
    box-shadow:inset 0 0 24px -14px rgba(56,189,248,.9)}
  .cmd-rot:hover{border-color:rgba(56,189,248,1)}
  .cmd-rot .cmd-legend{color:#0b0f1f;background:#7dd3fc;border-color:#7dd3fc}
  .cmd-one{border:1px dashed rgba(148,163,184,.45);background:rgba(255,255,255,.02)}
  .cmd-one .cmd-legend{color:#cbd5e1;border-color:rgba(148,163,184,.45)}
  /* ★버튼 자체에도 표식★ — 그룹 테두리를 안 봐도 버튼만으로 갈린다 */
  .cmd-rot .chip::before{content:'🔁 ';font-size:11px}
  /* ★★그룹 라벨은 ★읽히라고★ 있는 것이다 (2026-08-24 주인님 지적)★★
     주인님: "순환용이랑 비순환용 만들어놓으라햇잖아 근데 다 순환용 처럼 보이는데"
     8px + letter-spacing .24em 은 장식이지 글자가 아니었다. 버튼 이름·색까지 두 그룹이
     똑같으니 ★무엇으로도 구분이 안 됐다.★ 라벨을 키우고, 아래에서 버튼에도 표식을 단다. */
  .cmd-legend{position:absolute;top:-10px;left:10px;padding:2px 9px;border-radius:6px;
    font-size:12px;font-weight:800;letter-spacing:.02em;
    color:#a5b4fc;background:#0b0f1f;border:1px solid rgba(99,102,241,.35);pointer-events:none}
  .chip{--c:148,163,184;padding:4px 11px;border-radius:9px;font-size:12px;font-weight:700;line-height:1.25;
    color:rgb(var(--c));border:1px solid rgba(var(--c),.45);background:rgba(var(--c),.09);
    box-shadow:inset 0 0 10px -6px rgba(var(--c),.8);white-space:nowrap}
  .chip:hover{background:rgba(var(--c),.24);color:#fff;border-color:rgba(var(--c),.95);
    box-shadow:0 0 16px -3px rgba(var(--c),.65),inset 0 0 10px -6px rgba(var(--c),.8)}
  .chip-indigo{--c:129,140,248} .chip-gray{--c:148,163,184} .chip-green{--c:74,222,128}
  .chip-red{--c:248,113,113}   .chip-cyan{--c:34,211,238}   .chip-purple{--c:192,132,252}
  .chip-pink{--c:244,114,182}  .chip-orange{--c:251,146,60} .chip-blue{--c:96,165,250}
  .chip-sky{--c:56,189,248}    .chip-yellow{--c:250,204,21} .chip-amber{--c:251,191,36}
  .chip-emerald{--c:52,211,153} .chip-teal{--c:45,212,191} .chip-violet{--c:167,139,250}
  .sel-badge{font-size:11px;font-weight:800;color:#c7d2fe;padding:3px 11px;border-radius:999px;white-space:nowrap;
    background:linear-gradient(90deg,rgba(99,102,241,.35),rgba(34,211,238,.22));
    border:1px solid rgba(129,140,248,.55);box-shadow:0 0 12px -3px rgba(99,102,241,.7)}
  /* ── 카드 컨텍스트 메뉴 v2 ── */
  .cm-panel{width:360px;padding:14px;border-radius:16px;
    background:linear-gradient(165deg,rgba(17,23,45,.97),rgba(8,12,26,.98));
    border:1px solid rgba(99,102,241,.4);
    box-shadow:0 18px 50px -12px rgba(0,0,0,.85),0 0 30px -10px rgba(99,102,241,.5);
    backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px)}
  .cm-head{display:flex;align-items:center;gap:9px;padding:4px 3px 11px;margin-bottom:4px;
    border-bottom:1px solid rgba(99,102,241,.28);font-size:17px;font-weight:800}
  /* ★2026-08-23 주인님: "너무 작아보여 눈에도 잘안들어온다" → 전반 확대★ */
  .cm-sec{font-family:'Orbitron',ui-sans-serif,sans-serif;font-size:12px;font-weight:700;letter-spacing:.16em;
    color:#a5b4fc;opacity:1;margin:13px 2px 8px}
  .cm-grid2{display:grid;grid-template-columns:1fr 1fr;gap:7px}
  .cm-grid3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:7px}
  .cm-grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:7px;margin-bottom:7px}
  .cm-span2{grid-column:span 2}
  /* ★--c 를 여기서 선언하면 안 된다(2026-08-15 리뷰)★ — .cm-btn 이 .chip-* 팔레트보다 뒤에
     오는데 특정도가 같아서(둘 다 클래스 1개) 나중 것이 이긴다. 그래서 chip-teal/violet 등을
     붙여도 전부 회색으로 렌더됐다(파섹 버튼만이 아니라 카드 메뉴 전체가 그랬음).
     선언 대신 var() 폴백으로 두면 팔레트가 있으면 팔레트, 없으면 회색이 된다. */
  .cm-btn{padding:12px 6px;border-radius:10px;font-size:17px;font-weight:800;text-align:center;
    color:rgb(var(--c,148,163,184));border:1px solid rgba(var(--c,148,163,184),.4);
    background:rgba(var(--c,148,163,184),.08);
    white-space:nowrap;overflow:hidden;text-overflow:ellipsis}

  /* ── 계정 세부정보 표 (2026-08-16 재설계) ────────────────────────────────
     20대×최대4계정 = 80줄이 쌓여도 읽히게: 머리줄 고정 + PC 단위 덩어리 +
     빈 칸은 조용히. 값 칸은 ★클릭하면 그 값만 복사★(사용자 지시). */
  .acct-table{width:100%;border-collapse:separate;border-spacing:0;table-layout:fixed}
  .acct-table thead th{position:sticky;top:0;z-index:2;background:#111827;
    padding:9px 10px;text-align:left;font-size:11px;font-weight:600;color:#6b7280;
    letter-spacing:.04em;border-bottom:1px solid #374151}
  .acct-td{padding:7px 10px;font-size:12.5px;vertical-align:middle;
    overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
    border-bottom:1px solid rgba(31,41,55,.55)}
  /* PC가 바뀌는 첫 줄 위에만 선을 굵게 — 덩어리 경계 */
  .acct-row.acct-group td{border-top:1px solid #374151}
  .acct-row:hover td{background:rgba(31,41,55,.35)}
  .acct-pc{color:#a5b4fc;font-weight:700}
  .acct-n{text-align:center}
  .acct-chip{display:inline-block;min-width:19px;padding:1px 6px;border-radius:6px;
    background:rgba(167,139,250,.14);color:#c4b5fd;font-size:11px;font-weight:700}
  .acct-plat{color:#5eead4}
  .acct-id{color:#e5e7eb}
  .acct-em,.acct-ph{color:#9ca3af}
  .acct-ph{font-variant-numeric:tabular-nums}
  /* 클릭 복사 가능한 칸 — 평소엔 조용하고 hover 때만 드러난다 */
  .acct-cp{cursor:pointer;position:relative}
  .acct-cp:hover .acct-val{border-bottom:1px dashed rgba(196,181,253,.6)}
  .acct-cp:hover::after{content:'복사';position:absolute;right:6px;top:50%;
    transform:translateY(-50%);font-size:9.5px;color:#c4b5fd;
    background:rgba(17,24,39,.92);padding:1px 5px;border-radius:5px}
  .acct-cp.acct-hit{background:rgba(52,211,153,.16)!important}
  .acct-cp.acct-hit .acct-val{color:#6ee7b7}
  .cm-btn:hover{background:rgba(var(--c,148,163,184),.24);color:#fff;
    border-color:rgba(var(--c,148,163,184),.95);
    box-shadow:0 0 12px -3px rgba(var(--c,148,163,184),.65)}
  .cm-danger{width:100%;margin-top:9px;padding:5px;border-radius:8px;font-size:11px;font-weight:700;color:#f87171;
    border:1px dashed rgba(248,113,113,.45);background:rgba(248,113,113,.05)}
  .cm-danger:hover{background:rgba(239,68,68,.22);color:#fecaca;border-style:solid;box-shadow:0 0 14px -4px rgba(239,68,68,.6)}

  .price-wrap{position:relative;display:inline-flex;align-items:center}
  .price-wrap .price-k{position:absolute;left:9px;font-size:11px;font-weight:800;color:#fde047;opacity:.85;pointer-events:none}
  #sale-price{width:104px;padding:4px 8px 4px 22px;border-radius:9px;font-size:12px;font-weight:700;color:#fde047;
    font-family:'Orbitron',ui-sans-serif,sans-serif;background:rgba(250,204,21,.07);
    border:1px solid rgba(250,204,21,.4);outline:none;transition:border-color .15s,box-shadow .15s}
  #sale-price:focus{border-color:#facc15;box-shadow:0 0 14px -4px rgba(250,204,21,.75)}
  #sale-price::placeholder{color:rgba(250,204,21,.45);font-family:ui-sans-serif,system-ui,sans-serif;font-weight:500}
  #sale-price::-webkit-outer-spin-button,#sale-price::-webkit-inner-spin-button{-webkit-appearance:none;margin:0}

  /* ── 브랜드 ── */
  @keyframes shine{to{background-position:200% center}}
  .brand-title{background:linear-gradient(90deg,#c7d2fe,#67e8f9 30%,#f0abfc 60%,#fde047 80%,#c7d2fe);background-size:200% auto;
    -webkit-background-clip:text;background-clip:text;color:transparent;-webkit-text-fill-color:transparent;
    animation:shine 6s linear infinite}
  .brand-sub{font-family:'Orbitron',ui-sans-serif,sans-serif;font-size:.6rem;letter-spacing:.3em;color:#818cf8;opacity:.9;transform:translateY(1px)}
  @keyframes floaty{0%,100%{transform:translateY(0) rotate(-4deg)}50%{transform:translateY(-3px) rotate(4deg)}}
  .brand-emblem{display:inline-block;filter:drop-shadow(0 0 10px rgba(129,140,248,1)) drop-shadow(0 0 24px rgba(232,121,249,.7));
    animation:floaty 3s ease-in-out infinite}

  /* ── 전광판 타일: 흐르는 네온 라인 + 그라데이션 발광 숫자 + 호버 리프트 ── */
  .stat-tile{position:relative;background:linear-gradient(160deg,rgba(23,29,52,.88),rgba(9,13,28,.94));
    border:1px solid rgba(99,102,241,.28);border-radius:1rem;padding:1rem;overflow:hidden;
    transition:transform .2s ease,box-shadow .2s ease,border-color .2s ease}
  .stat-tile::before{content:'';position:absolute;top:0;left:0;right:0;height:2px;
    background:linear-gradient(90deg,transparent,var(--tile) 40%,#fff 50%,var(--tile) 60%,transparent);
    background-size:220% 100%;animation:shine 4.5s linear infinite;opacity:.95}
  .stat-tile::after{content:'';position:absolute;top:-42%;left:50%;width:130%;height:85%;transform:translateX(-50%);
    background:radial-gradient(closest-side,var(--tile-glow),transparent 70%);opacity:.26;pointer-events:none}
  .stat-tile:hover{transform:translateY(-4px) scale(1.02);border-color:var(--tile);box-shadow:0 14px 40px -10px var(--tile-glow)}
  .tile-green {--tile:#4ade80;--tile-glow:rgba(74,222,128,.55)}
  .tile-blue  {--tile:#60a5fa;--tile-glow:rgba(96,165,250,.55)}
  .tile-yellow{--tile:#facc15;--tile-glow:rgba(250,204,21,.5)}
  .tile-indigo{--tile:#818cf8;--tile-glow:rgba(129,140,248,.6)}
  .tile-purple{--tile:#c084fc;--tile-glow:rgba(192,132,252,.55)}
  .tile-gold  {--tile:#fde047;--tile-glow:rgba(253,224,71,.5)}
  /* 전광판 그리드: 숫자 긴 타일(오드에너지/거래키나/창고키나)만 넓게, 카운트류는 좁게 */
  .stat-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.75rem}
  /* ★어비스 수익 두 칸(2026-09-23 장부 #104)★ — 10칸. 좁은 화면(640~1279)은 5칸 두 줄로 */
  @media (min-width:640px){.stat-grid{grid-template-columns:repeat(5,minmax(0,1fr))}}
  @media (min-width:1280px){.stat-grid{grid-template-columns:2fr 2fr 3fr 2fr 2fr 2fr 3fr 3fr 3fr 3fr}}
  /* 대당 평균 시간당이 문턱(abyss_red_rate) 아래면 숫자를 빨강으로 — 타일 색 변수만 바꾼다 */
  .stat-tile[data-red="1"]{--tile:#f87171;--tile-glow:rgba(248,113,113,.6)}
  .stat-tile .stat-sub{font-size:10.5px;color:#94a3b8;margin-top:.15rem;line-height:1.3}   /* 좁으면 두 줄로(잘리면 대수가 안 보인다) */
  .stat-tile .stat-num{font-family:'Orbitron',ui-sans-serif,sans-serif;font-size:1.5rem;font-weight:800;line-height:1.25;
    white-space:nowrap;background:linear-gradient(180deg,#fff 15%,var(--tile) 90%);
    -webkit-background-clip:text;background-clip:text;color:transparent;-webkit-text-fill-color:transparent;
    filter:drop-shadow(0 0 14px var(--tile-glow))}
  .stat-tile .stat-label{font-size:.8rem;color:#a5b4c8;margin-top:.3rem;letter-spacing:.08em}
  .stat-tile .stat-icon{position:absolute;right:.8rem;top:.7rem;font-size:1.2rem;opacity:.5;
    filter:drop-shadow(0 0 6px var(--tile-glow))}

  /* ── PC 카드: 상태색 글로우 + 호버 리프트 + 회전 네온 보더(호버) ── */
  div[id^="card-"]{box-shadow:0 6px 22px -10px rgba(0,0,0,.6);
    transition:transform .18s ease,box-shadow .18s ease,opacity .2s ease,filter .2s ease}
  div[id^="card-"]:hover{transform:translateY(-3px) scale(1.008)}
  /* 상태별 은은한 외곽광 (STATUS_CFG border 클래스 기준 — 기능 신호 강화) */
  div[id^="card-"].border-green-700  {box-shadow:0 0 0 1px rgba(34,197,94,.22), 0 6px 26px -8px rgba(34,197,94,.3)}
  div[id^="card-"].border-blue-700   {box-shadow:0 0 0 1px rgba(59,130,246,.25),0 6px 26px -8px rgba(59,130,246,.32)}
  div[id^="card-"].border-indigo-700 {box-shadow:0 0 0 1px rgba(99,102,241,.28),0 6px 26px -8px rgba(99,102,241,.36)}
  div[id^="card-"].border-fuchsia-700{box-shadow:0 0 0 1px rgba(217,70,239,.25),0 6px 26px -8px rgba(217,70,239,.32)}
  div[id^="card-"].border-purple-700 {box-shadow:0 0 0 1px rgba(168,85,247,.25),0 6px 26px -8px rgba(168,85,247,.3)}
  div[id^="card-"].border-orange-700 {box-shadow:0 0 0 1px rgba(249,115,22,.28),0 6px 26px -8px rgba(249,115,22,.34)}
  div[id^="card-"].border-pink-700   {box-shadow:0 0 0 1px rgba(236,72,153,.28),0 6px 26px -8px rgba(236,72,153,.34)}
  div[id^="card-"].border-red-700    {box-shadow:0 0 0 1px rgba(239,68,68,.4),  0 6px 30px -8px rgba(239,68,68,.45)}
  div[id^="card-"].border-cyan-700   {box-shadow:0 0 0 1px rgba(34,211,238,.25),0 6px 26px -8px rgba(34,211,238,.32)}
  div[id^="card-"].border-amber-700  {box-shadow:0 0 0 1px rgba(245,158,11,.28),0 6px 26px -8px rgba(245,158,11,.34)}
  div[id^="card-"].border-lime-700   {box-shadow:0 0 0 1px rgba(132,204,22,.25),0 6px 26px -8px rgba(132,204,22,.3)}
  /* 호버 시 회전하는 네온 테두리 (호버에만 애니 → 평시 부하 0) */
  @property --spin{syntax:'<angle>';inherits:false;initial-value:0deg}
  div[id^="card-"]::after{content:'';position:absolute;inset:-1px;border-radius:.85rem;padding:1.5px;
    background:conic-gradient(from var(--spin),transparent 0deg 120deg,#818cf8 160deg,#e879f9 190deg,#22d3ee 220deg,transparent 260deg 360deg);
    -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);
    -webkit-mask-composite:xor;mask-composite:exclude;
    opacity:0;transition:opacity .25s;pointer-events:none}
  div[id^="card-"]:hover::after{opacity:1;animation:spin-border 2.4s linear infinite}
  @keyframes spin-border{to{--spin:360deg}}

  /* ── 완료 스탬프 (카드 이름 옆, 이모지만 — 색깔 필이 신호) ── */
  .done-badge{padding:1px 5px;border-radius:999px;font-size:11px;line-height:1.4;
    white-space:nowrap;margin-left:4px}
  .done-hunt{color:#bbf7d0;background:rgba(34,197,94,.18);border:1px solid rgba(74,222,128,.55);
    box-shadow:0 0 8px -2px rgba(74,222,128,.6)}
  .done-awaken{color:#c7d2fe;background:rgba(99,102,241,.22);border:1px solid rgba(129,140,248,.6);
    box-shadow:0 0 8px -2px rgba(129,140,248,.65)}
  .done-dungeon{color:#e9d5ff;background:rgba(168,85,247,.2);border:1px solid rgba(192,132,252,.6);
    box-shadow:0 0 8px -2px rgba(192,132,252,.65)}
  .done-corridor{color:#bae6fd;background:rgba(14,165,233,.2);border:1px solid rgba(56,189,248,.6);
    box-shadow:0 0 8px -2px rgba(56,189,248,.65)}

  /* ★구독 O/X 뱃지 — PC명 옆 동그라미 (2026-08-29 주인님: "V(체크) 동그라미 / X 동그라미")★
     판정은 ★오드에너지 분모★ 다: 840(또는 800)=구독 / 560=구독 해제. ★계정 단위 속성★.
     ★모름은 X 가 아니다★ — 회색 ? 로 따로 낸다(사고 219: 모름을 미구독으로 읽지 말 것). */
  .sub-badge{display:inline-flex;align-items:center;justify-content:center;
    width:17px;height:17px;border-radius:999px;font-size:11px;line-height:1;
    font-weight:800;margin-left:6px;flex:0 0 auto;cursor:help}
  .sub-on {color:#bbf7d0;background:rgba(34,197,94,.20);border:1px solid rgba(74,222,128,.75);
    box-shadow:0 0 8px -2px rgba(74,222,128,.7)}
  .sub-off{color:#fecaca;background:rgba(239,68,68,.20);border:1px solid rgba(248,113,113,.8);
    box-shadow:0 0 8px -2px rgba(248,113,113,.7)}
  .sub-unk{color:#6b7280;background:rgba(107,114,128,.15);border:1px solid rgba(107,114,128,.5)}

  /* ── 섹션 헤더 네온 라인 / 토스트 ── */
  main section h2{position:relative}
  main section h2::after{content:'';position:absolute;left:0;bottom:-5px;width:170px;height:2px;border-radius:2px;
    background:linear-gradient(90deg,#6366f1,#22d3ee 55%,transparent);opacity:.75}
  #toast{background:rgba(13,18,38,.92)!important;border:1px solid rgba(129,140,248,.55)!important;
    box-shadow:0 0 26px rgba(99,102,241,.4);backdrop-filter:blur(8px)}

  /* ── 버튼: 떠오르는 손맛 ── */
  button{transition:transform .15s ease,box-shadow .15s ease,background-color .15s,color .15s}
  button:hover{transform:translateY(-1px)}
  button:active{transform:translateY(0) scale(.97)}

/* ══════════════════════════════════════════════════════════════════════════
   ★커맨드 덱 테마 (2026-08-16)★ — 마지막에 오므로 위 규칙을 덮는다.
   ★구조는 하나도 안 건드렸다★ — 카드 HTML에는 주인님이 지적하셨던 사고 수정이
   여러 겹 들어 있다(이름 짤림·뱃지 두 줄·접미사 노출·드래그·우클릭). 마크업을 새로
   짜면 그게 다 날아간다. 그래서 ★기존 클래스에 CSS만 입힌다★.
   되돌리기: 이 블록만 지우면 예전 모습으로 완전 복귀한다.

   언어: 차가운 잉크 바닥 + 따뜻한 앰버 액센트(한난 대비) / 숫자는 Bahnschrift +
        tabular-nums / 판은 위 1px 하이라이트 + 색조 그림자 / 반경 한 체계.
   ══════════════════════════════════════════════════════════════════════════ */
  :root{
    --dk-ink0:#05070d; --dk-ink1:#0c1120; --dk-ink2:#111829;
    --dk-line:#1a2237; --dk-line2:#26314b;
    --dk-t0:#eef2fa; --dk-t1:#9aa7c2; --dk-t2:#5c6b8a; --dk-t3:#3a4762;
    --dk-gold:#f2b53c; --dk-gold-s:#ffd479;
    --dk-mint:#3ddc9a; --dk-coral:#ff5d6e; --dk-cyan:#4fd3e8;
    --dk-disp:"Bahnschrift","DIN Alternate","Segoe UI Variable Display","Pretendard",system-ui,sans-serif;
  }
  /* 바닥 — 기존 별밭 FX는 살리되 잉크 그라운드를 깐다 */
  body.bg-gray-950{
    background:
      radial-gradient(1200px 520px at 18% -6%, #16233f 0%, transparent 62%),
      radial-gradient(900px 420px at 92% -4%, #1d2033 0%, transparent 58%),
      var(--dk-ink0)!important;
  }
  /* 숫자에 성격을 준다 — 값이 바뀌어도 자리가 안 흔들린다 */
  .stat-num,.dk-num,#cnt-online,#cnt-completed{
    font-family:var(--dk-disp);font-variant-numeric:tabular-nums;letter-spacing:-.02em}

  /* ── 전광판: 타일 박스 → 하이라인 스트립 ───────────────────────────── */
  .stat-grid{
    background:linear-gradient(160deg,#0e1526,#0a0f1c 60%,#080c17);
    border:1px solid var(--dk-line);border-radius:18px;overflow:hidden;
    box-shadow:0 22px 56px -30px rgba(0,0,0,.9),inset 0 1px 0 rgba(255,255,255,.05);
    gap:0!important;position:relative;
  }
  .stat-grid::after{content:'';position:absolute;left:6%;top:-72%;width:48%;height:150%;
    pointer-events:none;background:radial-gradient(closest-side,rgba(79,211,232,.13),transparent)}
  .stat-tile{
    background:transparent!important;border:0!important;border-right:1px solid var(--dk-line)!important;
    border-radius:0!important;box-shadow:none!important;padding:14px 16px!important;position:relative;z-index:1}
  .stat-tile:last-child{border-right:0!important}
  .stat-tile::before,.stat-tile::after{display:none!important}
  .stat-icon{opacity:.34;font-size:13px!important}
  .stat-num{font-size:25px!important;font-weight:700!important;line-height:1.05!important}
  /* ★라벨 가독성(2026-08-16 사용자 지적: "숫자는 잘 보이는데 밑에 글자가 너무 안 보여")★
     내가 --dk-t3(#3a4762) 를 10px 에 씌운 게 원인이다. 이 바탕(#0b1120)에서 대비가
     2:1 남짓이라 사실상 안 읽힌다. --dk-t1 로 올리고 크기·굵기를 키운다(대비 ≈8:1).
     ★숫자는 건드리지 않는다★ — 잘 보인다고 하셨다. */
  .stat-label{color:var(--dk-t1)!important;font-size:11.5px!important;
    letter-spacing:.06em;font-weight:700;margin-top:.35rem!important}

  /* ── 명령 버튼줄: 묶음을 판으로 ─────────────────────────────────────── */
  .cmd-group{background:rgba(255,255,255,.022)!important;border:1px solid var(--dk-line)!important;
    border-radius:13px!important;box-shadow:none!important}
  .cmd-legend{color:var(--dk-t3)!important;letter-spacing:.15em!important;font-weight:700}
  .cmd-bar button{border-radius:9px!important}

  /* ── 카드: 납작한 사각형 → 빛이 위에서 오는 판 ─────────────────────── */
  #cards > div, .stack-wrap > div{border-radius:15px}
  [id^="card-"]{
    background:linear-gradient(178deg,var(--dk-ink1),#080b14)!important;
    border-color:var(--dk-line)!important;border-radius:15px!important;
    box-shadow:0 14px 34px -22px rgba(0,0,0,.95),inset 0 1px 0 rgba(255,255,255,.045)!important;
    transition:border-color .18s,box-shadow .18s,transform .18s;
  }
  [id^="card-"]:hover{border-color:var(--dk-line2)!important;transform:translateY(-1px)}
  /* ★이상 상태 = 테두리 대신 윗면에서 빛이 샌다★ — 20장이 액자처럼 안 보인다 */
  [id^="card-"]::before{content:'';position:absolute;left:0;right:0;top:0;height:86px;
    pointer-events:none;border-radius:15px 15px 0 0;opacity:0;transition:opacity .2s;
    background:linear-gradient(180deg,var(--dk-bleed,transparent),transparent)}
  [id^="card-"].bleed::before{opacity:1}
  [id^="card-"].bleed::after{content:'';position:absolute;left:15px;right:15px;top:0;height:1px;
    pointer-events:none;background:linear-gradient(90deg,transparent,var(--dk-edge),transparent);opacity:.9}
  /* 선택 = 앰버 링 (기존 card-sel 위에 덧씌움) */
  .card-sel{box-shadow:0 0 0 1px rgba(242,181,60,.55),0 14px 34px -22px rgba(0,0,0,.95),
    inset 0 1px 0 rgba(255,255,255,.05)!important;border-color:rgba(242,181,60,.45)!important}
  /* 카드 안 숫자·창고키나 */
  [id^="card-"] .text-yellow-400{color:var(--dk-gold)!important}
  /* 슬롯 버튼줄 — 캡슐 */
  [id^="card-"] .slot-btn,[id^="card-"] [class*="slot"]{border-radius:7px}

  /* ── 스프레드 / 모달 표 ─────────────────────────────────────────────── */
  table thead th{background:#0d1322!important;color:var(--dk-t3)!important;
    border-bottom:1px solid var(--dk-line2)!important;letter-spacing:.08em}
  .acct-table thead th{background:#0d1322!important}
  .acct-pc{color:var(--dk-t1)!important;font-family:var(--dk-disp)}
  .acct-chip{background:rgba(242,181,60,.14)!important;color:var(--dk-gold)!important;
    font-family:var(--dk-disp)}
  .acct-plat{color:var(--dk-cyan)!important}
  .acct-cp:hover .acct-val{border-bottom-color:rgba(242,181,60,.6)!important}
  .acct-cp:hover::after{color:var(--dk-gold)!important;background:rgba(10,15,28,.94)!important}
  .acct-cp.acct-hit{background:rgba(61,220,154,.16)!important}
  .acct-cp.acct-hit .acct-val{color:var(--dk-mint)!important}

  /* ── 섹션 헤더: 네온 밑줄 → 잉크 라인 ── */
  main section h2::after{background:linear-gradient(90deg,var(--dk-line2),transparent)!important;
    opacity:1!important;width:220px!important}

  /* ── 상단바 버튼 ── */
  header button,header a{border-radius:9px!important}

/* ══════════════════════════════════════════════════════════════════════════
   ★빛샘 3등급 (2026-08-16 사용자 요청 "사냥중도 초록색 느낌")★
   위 .bleed 규칙은 손대지 않고 변수 두 개만 덧씌운다(원복하기 쉽게).
   높이·모서리선 세기를 JS(DK_TIER)가 넣어 주고, 없으면 예전 값(86px/.9)으로 돈다.
   ★알파만 바꾸지 말 것★ — 정상(초록) 카드가 15장이라 높이까지 같이 줄여야
   빨강 카드가 여전히 먼저 눈에 들어온다.
   ══════════════════════════════════════════════════════════════════════════ */
  [id^="card-"].bleed::before{height:var(--dk-bleed-h,86px)}
  [id^="card-"].bleed::after{opacity:var(--dk-edge-o,.9)}

/* ══════════════════════════════════════════════════════════════════════════
   ★히어로(2026-08-16)★ — 사용자: "아무리봐도 아까 사진처럼 나온 것 같진 않은데"
   맞는 지적이었다. 앞 단계는 팔레트·재질만 옮겼고, 미리보기의 인상을 만들던
   ★큰 요약 한 덩어리★가 빠져 있었다. 전광판을 갈아엎지 않고 그 위에 얹는다.
   ══════════════════════════════════════════════════════════════════════════ */
  .dk-hero{
    position:relative;overflow:hidden;border-radius:18px;
    border:1px solid var(--dk-line);
    background:linear-gradient(160deg,#0e1526 0%,#0a0f1c 58%,#080c17 100%);
    box-shadow:0 24px 60px -30px rgba(0,0,0,.9),inset 0 1px 0 rgba(255,255,255,.055);
    padding:26px 24px 24px;display:flex;align-items:center;gap:30px;flex-wrap:wrap}
  .dk-hero::after{content:'';position:absolute;left:14%;top:-90%;width:56%;height:190%;
    pointer-events:none;background:radial-gradient(closest-side,rgba(79,211,232,.15),transparent)}
  /* ★2026-08-16 사용자 지시★ "오른쪽 요약을 제외하고 가운데쯤 위치하게 / 더 크게 /
     좌우로 길게 / 글씨체 간지나는 걸로 팍팍"
     → 왼쪽 세로선 인용 표시를 버리고, 남은 폭 전체를 차지하는 ★가운데 정렬 헤드라인★.
       flex:1 이라 오른쪽 요약(dk-hero-side)이 가져간 폭을 뺀 나머지의 정중앙에 선다. */
  .dk-hero-main{position:relative;z-index:1;flex:1 1 460px;min-width:280px;max-width:none;
    text-align:center;padding:2px 4px}
  .dk-eyebrow{font-size:9.5px;letter-spacing:.24em;color:var(--dk-t3);font-weight:700}
  /* 눈썹 양옆 실선 — 가운데 정렬이 허전하지 않게 잡아준다 */
  .dk-eyebrow{display:flex;align-items:center;justify-content:center;gap:12px}
  .dk-eyebrow::before,.dk-eyebrow::after{content:'';height:1px;width:min(90px,12%);
    background:linear-gradient(90deg,transparent,var(--dk-line-s,rgba(255,255,255,.16)),transparent)}
  /* ★오늘의 한마디★ — 이 칸의 주인공. Black Han Sans = 굵고 각진 헤드라인체. */
  .dk-quote{
    margin:14px auto 0;font-family:'Black Han Sans',var(--dk-disp),sans-serif;
    font-size:clamp(30px,3.7vw,56px);font-weight:400;
    line-height:1.18;letter-spacing:-.012em;color:var(--dk-t0);
    max-width:30ch;text-wrap:balance;word-break:keep-all;
    text-shadow:0 3px 30px rgba(79,211,232,.12)}
  /* 강조 단어 — ★nowrap★ 을 빼면 balance 가 "안 / 되고" 처럼 금색 구절을 반으로 쪼갠다 */
  .dk-quote em{font-style:normal;color:var(--dk-gold-s);white-space:nowrap;
    text-shadow:0 3px 26px rgba(242,181,60,.30)}
  .dk-quote-by{margin-top:13px;font-family:'Nanum Myeongjo',serif;font-size:13px;
    color:var(--dk-t3);letter-spacing:.03em}
  .dk-quote-by b{color:var(--dk-t2);font-weight:700}
  .dk-quote-by:empty{display:none}   /* 출처 없는 문장에서 빈 여백이 안 생기게 */
  @media(max-width:1100px){.dk-quote{max-width:22ch}}
  /* ★구독 O/X 칸 (2026-08-29 주인님: "큰글자로 적절하게")★ 명언 ★왼쪽★.
     flex:none 이라 명언(flex:1)이 남은 폭을 갖는다 — 줄이 밀리지 않는다. */
  .dk-hero-sub{position:relative;z-index:1;flex:none;display:flex;flex-direction:column;
    gap:7px;justify-content:center;padding-right:22px;margin-right:2px;
    border-right:1px solid rgba(255,255,255,.10)}
  .dk-hero-sub .r{display:flex;align-items:baseline;gap:10px;white-space:nowrap}
  /* ★라벨도 숫자와 같은 크기 (2026-08-29 주인님: "글자크기 숫자랑 같게 맞춰")★ */
  .dk-hero-sub .l{font-family:var(--dk-disp);font-size:34px;font-weight:800;
    line-height:1;letter-spacing:.01em}
  .dk-hero-sub .n{font-family:var(--dk-disp);font-variant-numeric:tabular-nums;
    font-size:34px;font-weight:800;line-height:1;margin-left:auto}
  .dk-hero-sub .on  .l{color:#6ee7b7}  .dk-hero-sub .on  .n{color:#34d399}
  .dk-hero-sub .off .l{color:#fca5a5}  .dk-hero-sub .off .n{color:#f87171}
  /* ★정지 O/X (#459)★ 구독 O/X 아래 한 묶음 — 가는 선으로 갈라 두 분류가 섞여 읽히지 않게. 글자는 구독보다 한 단 작게(박스가 4줄이 되므로) */
  .dk-hero-sub .ban-on{margin-top:4px;padding-top:9px;border-top:1px solid rgba(255,255,255,.10)}
  .dk-hero-sub .ban-on .l,.dk-hero-sub .ban-off .l,.dk-hero-sub .ban-on .n,.dk-hero-sub .ban-off .n{font-size:26px}
  .dk-hero-sub .ban-on  .l{color:#fdba74}  .dk-hero-sub .ban-on  .n{color:#fb923c}
  .dk-hero-sub .ban-off .l{color:#93c5fd}  .dk-hero-sub .ban-off .n{color:#60a5fa}
  .dk-hero-side{position:relative;z-index:1;margin-left:auto;display:flex;gap:24px;align-items:flex-end}
  .dk-sm{text-align:right}
  .dk-sm .k{font-size:9px;letter-spacing:.15em;color:var(--dk-t3);font-weight:700}
  .dk-sm .v{font-family:var(--dk-disp);font-variant-numeric:tabular-nums;
    font-size:24px;font-weight:700;margin-top:3px;line-height:1;color:var(--dk-t0)}
  .dk-sm .v i{font-size:12px;color:var(--dk-t2);font-style:normal;margin-left:2px}
  .dk-sm.gold .v{color:var(--dk-gold)}
  @media(max-width:760px){.dk-hero{gap:16px}.dk-hero-side{margin-left:0;gap:16px}
    .dk-hero-n{font-size:44px}
    .dk-hero-sub{padding-right:14px;gap:4px}
    .dk-hero-sub .n,.dk-hero-sub .l{font-size:26px}
    .dk-hero-sub .ban-on .l,.dk-hero-sub .ban-off .l,.dk-hero-sub .ban-on .n,.dk-hero-sub .ban-off .n{font-size:20px}}

/* ══════════════════════════════════════════════════════════════════════════
   ★덱 테마 2단계 — 캐릭터 스프레드 (2026-08-16)★
   마크업·onclick·정렬 함수는 하나도 안 건드렸다. 전부 CSS 덮어쓰기다.
   근거가 되는 마크업(고치면 아래 선택자가 죽는다):
     · 판  : <section class="bg-gray-900 rounded-xl p-5 border border-gray-800">
     · 표틀: #char-table-wrap > div.overflow-x-auto > table
     · PC 그룹 헤더줄 : <tr class="bg-gray-700/80 cursor-pointer" onclick=togglePcGroup>
       → CSS 에선 슬래시를 이스케이프해서 .bg-gray-700\/80 으로 잡는다.
     · 그룹마다 반복되는 열이름줄 : <tr data-pc=".."> 안이 <th>
     · 실제 데이터줄             : <tr data-pc=".."> 안이 <td>
       (renderCharTable 이 renderRow 결과에 data-pc 를 끼워 넣는다)
     · 경고줄 = .bg-red-950\/40 / 줄무늬 = .bg-gray-900, .bg-gray-800\/50
   되돌리기: 이 주석부터 스타일 블록 끝까지만 지우면 어제 모습으로 돌아간다.
   ★주의★ CSS 주석 안에도 스타일 닫는 태그를 절대 쓰지 말 것 — HTML 파서가 그 자리에서
   스타일을 끝내 버려서 뒤쪽 CSS 전부가 본문에 글자로 쏟아진다(이 블록 작성 중 실제 발생).
   ══════════════════════════════════════════════════════════════════════════ */

  /* ── 표를 담은 판 (캐릭터 현황 + 최근 명령 내역 둘 다) ───────────────── */
  main section.bg-gray-900{
    background:linear-gradient(178deg,var(--dk-ink1),#080b14)!important;
    border-color:var(--dk-line)!important;border-radius:15px!important;
    box-shadow:0 18px 44px -30px rgba(0,0,0,.95),inset 0 1px 0 rgba(255,255,255,.045)!important}
  main section.bg-gray-900 h2{color:var(--dk-t2)!important;letter-spacing:.13em}
  main section.bg-gray-900 h2:hover{color:var(--dk-t1)!important}
  #char-table-arrow{display:inline-block;width:11px;color:var(--dk-gold);font-size:10px}
  #char-table-count{color:var(--dk-t3)!important;
    font-family:var(--dk-disp);font-variant-numeric:tabular-nums}
  /* 우상단 도구 버튼(새로고침·전체열기·인쇄) — 무채색, 손대면 앰버 */
  main section.bg-gray-900 button.bg-gray-800{
    background:rgba(255,255,255,.04)!important;border:1px solid var(--dk-line);
    border-radius:8px!important;color:var(--dk-t2)!important;font-weight:600}
  main section.bg-gray-900 button.bg-gray-800:hover{
    background:rgba(242,181,60,.10)!important;border-color:rgba(242,181,60,.42);
    color:var(--dk-gold-s)!important}
  /* 검색칸 */
  #char-filter{background:rgba(255,255,255,.035)!important;border:1px solid var(--dk-line)!important;
    border-radius:9px!important;color:var(--dk-t0)!important}
  #char-filter::placeholder{color:var(--dk-t3)}
  #char-filter:focus{border-color:rgba(242,181,60,.55)!important;
    box-shadow:0 0 0 3px rgba(242,181,60,.10)}
  #cmd-history{color:var(--dk-t2)!important}

  /* ── 표틀: 잉크 접시 하나로 묶고 세로 스크롤을 준다 ───────────────────
     ★행동 변화 1건★ — thead 에는 원래 sticky top-0 이 붙어 있었지만 감싼 div 에
     높이가 없어 실제로는 고정되지 않았다. max-height 를 줘서 표 안에서 스크롤되게
     하면 비로소 머리줄이 붙는다. 예전처럼 페이지 전체 스크롤로 돌리려면
     아래 max-height/overflow-y 두 줄만 지우면 된다. */
  #char-table-wrap > .overflow-x-auto{
    max-height:min(74vh,900px);overflow-y:auto;
    border:1px solid var(--dk-line);border-radius:12px;background:var(--dk-ink0);
    box-shadow:inset 0 1px 0 rgba(255,255,255,.035)}
  #char-table-wrap > .overflow-x-auto::-webkit-scrollbar{width:9px;height:9px}
  #char-table-wrap > .overflow-x-auto::-webkit-scrollbar-track{background:transparent}
  #char-table-wrap > .overflow-x-auto::-webkit-scrollbar-thumb{
    background:var(--dk-line2);border-radius:6px;border:2px solid var(--dk-ink0)}
  #char-table-wrap > .overflow-x-auto::-webkit-scrollbar-thumb:hover{background:#46567a}

  /* ── 머리줄: 잉크 배경 + 실제로 붙는 sticky ── */
  /* ★머리줄은 항상 한 줄(2026-11-30 주인님: 돋보기 75% 에서 머리가 세로로 쌓임)★ — 칸 줄바꿈 금지·table-row 고정, 넘치면 가로 스크롤 */
  #char-table-wrap table{table-layout:auto;min-width:max-content}
  #char-table-wrap thead tr{display:table-row}
  #char-table-wrap thead th{
    display:table-cell;white-space:nowrap;vertical-align:middle;height:auto;
    position:sticky;top:0;z-index:4;
    background:#0b1018!important;color:var(--dk-t2)!important;
    font-weight:600;letter-spacing:.05em;
    border-bottom:1px solid var(--dk-line2)!important;
    box-shadow:0 1px 0 rgba(0,0,0,.6)}
  #char-table-wrap thead th[onclick]{cursor:pointer}
  #char-table-wrap thead th:hover{color:var(--dk-gold-s)!important}

  /* ── PC 그룹 헤더: 덩어리의 뚜껑 ───────────────────────────────────── */
  #char-tbody tr.bg-gray-700\/80 > td{
    background:linear-gradient(90deg,#17203a,#121a2c 55%,#0e1424)!important;
    border-top:1px solid var(--dk-line2)!important;
    border-bottom:1px solid var(--dk-line)!important;
    box-shadow:inset 3px 0 0 var(--dk-gold);
    padding-top:.5rem!important;padding-bottom:.5rem!important;
    color:var(--dk-t0)!important}
  #char-tbody tr.bg-gray-700\/80:hover > td{
    background:linear-gradient(90deg,#1c2748,#141d33 55%,#101728)!important}
  #char-tbody [id^="pc-arrow-"]{display:inline-block;width:11px;font-size:10px;color:var(--dk-gold)}
  /* 뚜껑에 달린 꼬리표들 — 버튼(중첩 div 안)은 안 건드리도록 > span 으로만 잡는다 */
  #char-tbody tr.bg-gray-700\/80 > td > div > span{
    font-family:var(--dk-disp);font-variant-numeric:tabular-nums;letter-spacing:.01em}
  #char-tbody tr.bg-gray-700\/80 > td > div > span.text-purple-300{color:var(--dk-t2)!important}
  #char-tbody tr.bg-gray-700\/80 > td > div > span.text-gray-500{color:var(--dk-t3)!important}
  #char-tbody tr.bg-gray-700\/80 > td > div > span.text-cyan-400{color:var(--dk-t2)!important}
  #char-tbody tr.bg-gray-700\/80 > td > div > span.text-yellow-300{color:var(--dk-gold)!important}
  #char-tbody tr.bg-gray-700\/80 > td > div > span.text-red-400{color:var(--dk-coral)!important;font-weight:700}
  /* 버튼 묶음 사이의 '|' 구분자 — 버튼 div 안에 있으므로 따로 잡는다 */
  #char-tbody tr.bg-gray-700\/80 > td > div > div > span.text-gray-600{color:var(--dk-line2)!important}
  /* ★뚜껑의 명령 버튼 14개 — 바탕만 무채색으로 눕히고 글자색(의미)은 그대로 둔다★
     20개 그룹이 펼쳐지면 색 버튼 300개가 표를 덮어서 정작 봐야 할 수치가 안 읽혔다. */
  #char-tbody tr.bg-gray-700\/80 button{
    background:rgba(255,255,255,.05)!important;border:1px solid var(--dk-line2);
    border-radius:7px!important;font-weight:600}
  #char-tbody tr.bg-gray-700\/80 button:hover{
    background:rgba(255,255,255,.13)!important;border-color:var(--dk-t3)}

  /* ── 그룹마다 반복되는 열이름줄 (tr[data-pc] 안의 th) ── */
  #char-tbody tr[data-pc] th{
    background:#0a0f1b!important;color:var(--dk-t3)!important;font-weight:600;
    letter-spacing:.05em;border-bottom:1px solid var(--dk-line)!important}

  /* ── 데이터줄 ──────────────────────────────────────────────────────── */
  #char-tbody tr{border-color:var(--dk-line)!important}
  #char-tbody tr.bg-gray-900{background:transparent!important}
  #char-tbody tr.bg-gray-800\/50{background:rgba(255,255,255,.022)!important}
  /* 개입 필요줄 — 빨간 판때기 대신 왼쪽에 코랄 한 줄 + 아주 옅은 틴트 */
  #char-tbody tr.bg-red-950\/40{background:rgba(255,93,110,.07)!important}
  #char-tbody tr.bg-red-950\/40 > td:first-child{box-shadow:inset 2px 0 0 var(--dk-coral)}
  #char-tbody tr[data-pc]:hover > td{background:rgba(242,181,60,.07)}
  #char-tbody tr[data-pc] > td{border-bottom:1px solid rgba(26,34,55,.5)}

  /* 숫자 열만 표시체 + 자릿수 고정 (이름·직업·정기추출·아르카나·장비는 제외) */
  #char-tbody tr[data-pc] > td:nth-child(1),#char-tbody tr[data-pc] > td:nth-child(2),
  #char-tbody tr[data-pc] > td:nth-child(6),#char-tbody tr[data-pc] > td:nth-child(7),
  #char-tbody tr[data-pc] > td:nth-child(8),#char-tbody tr[data-pc] > td:nth-child(9),
  #char-tbody tr[data-pc] > td:nth-child(10),#char-tbody tr[data-pc] > td:nth-child(11),
  #char-tbody tr[data-pc] > td:nth-child(12),#char-tbody tr[data-pc] > td:nth-child(13),
  #char-tbody tr[data-pc] > td:nth-child(14),#char-tbody tr[data-pc] > td:nth-child(18),
  #char-tbody tr[data-pc] > td:nth-child(19),#char-tbody tr[data-pc] > td:nth-child(20),
  #char-tbody tr[data-pc] > td:nth-child(21),#char-tbody tr[data-pc] > td:nth-child(22),
  #char-tbody tr[data-pc] > td:nth-child(23){
    font-family:var(--dk-disp);font-variant-numeric:tabular-nums;letter-spacing:-.01em}

  /* 평상시는 무채색 — 색이 정보를 나를 때만 남긴다.
     ★열 번호로 잡는 이유★ — 4열(직업)의 classColors 가 궁성=green-400 / 검성=orange-400 /
     마도성=cyan-400 … 로 수치 열과 ★같은 Tailwind 클래스★를 쓴다. .text-cyan-400 처럼
     클래스만 보고 칠하면 직업 색까지 같이 죽는다(작업 중 실제로 그랬다). 그래서 열 번호로
     한정하고 4열(직업)·15열(정기추출)은 손대지 않는다. */
  #char-tbody tr[data-pc] > td:nth-child(2){color:var(--dk-t2)!important}   /* # */
  #char-tbody tr[data-pc] > td:nth-child(3){color:var(--dk-t0)!important;font-weight:600} /* 이름 */
  #char-tbody tr[data-pc] > td:nth-child(6){color:var(--dk-t1)!important}   /* 장비전투력 */
  #char-tbody tr[data-pc] > td:nth-child(7){color:var(--dk-t0)!important}   /* 파워전투력 */
  #char-tbody tr[data-pc] > td:nth-child(8){color:var(--dk-t1)!important}   /* 오드에너지 */
  #char-tbody tr[data-pc] > td:nth-child(18),
  #char-tbody tr[data-pc] > td:nth-child(19){color:var(--dk-t1)!important}  /* 각인·거래키나 */
  #char-tbody tr[data-pc] > td:nth-child(21),
  #char-tbody tr[data-pc] > td:nth-child(22){color:var(--dk-t2)!important}  /* 어비스 */
  /* 돈의 총합 한 줄만 앰버 / 완료는 민트 / 개입은 코랄 */
  #char-tbody tr[data-pc] > td:nth-child(20){color:var(--dk-gold)!important}          /* 창고키나 */
  #char-tbody tr[data-pc] > td:nth-child(23).text-sky-300{color:var(--dk-t2)!important}   /* 회랑 미완 */
  #char-tbody tr[data-pc] > td:nth-child(23).text-green-400{color:var(--dk-mint)!important}/* 회랑 완주 */
  #char-tbody tr[data-pc] > td .text-red-400{color:var(--dk-coral)!important}
  #char-tbody tr[data-pc] > td .text-pink-400{color:var(--dk-t2)!important}
  #char-tbody input[type="checkbox"]{accent-color:var(--dk-mint)}
  /* 줄 안의 작은 것들: 📡 수집 버튼 / 보기 링크 */
  #char-tbody tr[data-pc] > td button{
    background:rgba(255,255,255,.05)!important;border:1px solid var(--dk-line2);
    border-radius:7px!important;color:var(--dk-t2)!important}
  #char-tbody tr[data-pc] > td button:hover{
    background:rgba(79,211,232,.16)!important;color:var(--dk-cyan)!important}
  #char-tbody tr[data-pc] > td a{color:var(--dk-t2)!important;
    text-decoration-color:var(--dk-t3)}
  #char-tbody tr[data-pc] > td a:hover{color:var(--dk-gold-s)!important;
    text-decoration-color:var(--dk-gold)}

/* ══════════════════════════════════════════════════════════════════════════
   ★덱 테마 3단계 — 모달 (2026-08-16)★
   겉모습만. id·onclick·열고닫는 JS(classList hidden) 전부 그대로다.
   ══════════════════════════════════════════════════════════════════════════ */
  /* 마스크: 검은 장막 → 짙은 잉크 + 블러 */
  #log-modal,#vietnam-modal,#bug-modal,#liveModal,#rental-modal,#acct-modal,#info-modal{
    background:rgba(4,6,12,.72)!important;
    -webkit-backdrop-filter:blur(6px);backdrop-filter:blur(6px)}
  /* 판: 위 1px 하이라이트 + 깊은 그림자 */
  #log-modal > div,#vietnam-modal > div,#bug-modal > div,#liveModal > div,
  #rental-modal > div,#acct-modal > div,#info-modal > div,#voice-panel{
    background:linear-gradient(178deg,var(--dk-ink1),#070a12)!important;
    border-color:var(--dk-line)!important;
    box-shadow:0 40px 90px -42px rgba(0,0,0,1),
               inset 0 1px 0 rgba(255,255,255,.05)!important}
  /* 가운데 뜨는 판은 카드와 같은 반경 / 옆에서 나오는 서랍은 각지게 둔다 */
  #vietnam-modal > div,#bug-modal > div,#liveModal > div,
  #rental-modal > div,#acct-modal > div{border-radius:15px!important}
  #voice-panel{border-radius:13px!important}
  /* 머리줄·바닥줄 구분선 */
  #log-modal .border-b,#vietnam-modal .border-b,#bug-modal .border-b,#liveModal .border-b,
  #rental-modal .border-b,#acct-modal .border-b,#info-modal .border-b{
    border-bottom-color:var(--dk-line)!important}
  #log-modal .border-t,#liveModal .border-t,#info-modal .border-t{
    border-top-color:var(--dk-line)!important}
  /* 제목: 알록달록한 색 이름표 → 무채색. 단 버그 모달만 코랄(개입 신호) */
  #log-modal h2,#vietnam-modal h2,#liveModal h2,#acct-modal h2,#info-modal h2{
    color:var(--dk-t0)!important;font-weight:700;letter-spacing:.01em}
  #bug-modal h2,#rental-modal h2{color:var(--dk-coral)!important;font-weight:700}
  #acct-count{color:var(--dk-t3)!important;font-family:var(--dk-disp)}
  /* 모달 안 버튼: 반경 한 체계 + 무채색 바탕(글자색=의미는 유지) */
  #log-modal button,#vietnam-modal button,#bug-modal button,#liveModal button,
  #rental-modal button,#acct-modal button,#info-modal button,#voice-panel button{
    border-radius:8px!important}
  #log-modal [class*="bg-gray-7"],#bug-modal [class*="bg-gray-7"],
  #acct-modal button[class*="bg-gray-7"],#info-modal button[class*="bg-gray-7"]{
    background:rgba(255,255,255,.05)!important;border:1px solid var(--dk-line2)}

  /* ── 계정 세부정보 표 ── */
  .acct-table thead th{color:var(--dk-t3)!important;letter-spacing:.06em;
    border-bottom:1px solid var(--dk-line2)!important}
  .acct-td{border-bottom:1px solid rgba(26,34,55,.6)!important}
  .acct-row.acct-group td{border-top:1px solid var(--dk-line2)!important}
  .acct-row:hover td{background:rgba(242,181,60,.055)!important}
  .acct-id{color:var(--dk-t0)!important}
  .acct-em,.acct-ph{color:var(--dk-t2)!important}
  .acct-ph,.acct-n{font-family:var(--dk-disp);font-variant-numeric:tabular-nums}

  /* ── 캐릭터 세부정보(서랍) ── */
  #info-content > div{
    background:linear-gradient(180deg,#101627,#0a0f1a)!important;
    border-color:var(--dk-line)!important;border-radius:13px!important;
    box-shadow:inset 0 1px 0 rgba(255,255,255,.04)!important}
  #info-content .bg-gray-750{background:rgba(255,255,255,.035)!important}
  #info-content .border-gray-700,#info-content .border-gray-800\/60{
    border-color:var(--dk-line)!important}
  #info-content .text-indigo-400{color:var(--dk-gold)!important;
    font-family:var(--dk-disp)}
  #info-content .text-gray-500{color:var(--dk-t3)!important}
  #info-content .text-gray-100{color:var(--dk-t0)!important}
  #info-content .text-gray-200{color:var(--dk-t0)!important;
    font-family:var(--dk-disp);font-variant-numeric:tabular-nums}
  #info-content .text-yellow-300{color:var(--dk-gold)!important;
    font-family:var(--dk-disp);font-variant-numeric:tabular-nums;letter-spacing:-.01em}
  #info-collected-at{color:var(--dk-t3)!important;font-family:var(--dk-disp)}

  /* ── 버그 스크린샷 목록 ── */
  #bug-list > div{background:rgba(255,255,255,.035)!important;
    border-color:var(--dk-line)!important;border-radius:11px!important}
  #bug-list .font-mono{color:var(--dk-t2)!important}
  #bug-list .text-gray-600{color:var(--dk-t3)!important}
  #bug-clear-btn{background:rgba(255,93,110,.12)!important;
    border:1px solid rgba(255,93,110,.35);color:var(--dk-coral)!important}
  #bug-clear-btn:hover{background:rgba(255,93,110,.22)!important}
</style>
<!--TW_CSS-->
</head>
<body class="bg-gray-950 text-gray-100 min-h-screen">

<!-- 배경 FX (별밭 2겹 + 혜성 + 신스웨이브 지평선) — 시각 전용, pointer-events 없음 -->
<div id="bg-fx" aria-hidden="true">
  <div class="stars"></div>
  <div class="stars s2"></div>
  <div class="comet"></div>
  <div class="horizon"></div>
  <div class="hglow"></div>
</div>

<!-- HEADER -->
<header class="glass-header px-4 sm:px-6 py-3 flex items-center gap-3 sticky top-0 z-30">
  <span class="brand-emblem text-2xl">⚔</span>
  <h1 class="brand-title font-extrabold tracking-wide text-base sm:text-lg whitespace-nowrap">혼종 사령부</h1>
  <span class="brand-sub hidden md:inline">HONJONG COMMAND</span>
  <button onclick="openVietnamModal()" class="px-3 py-1 rounded-lg text-sm font-semibold bg-red-700/70 hover:bg-red-600 text-white transition-colors whitespace-nowrap">Việt Nam</button>
  <div class="ml-auto flex items-center gap-3">
    <!-- ★★AI 던전 추천 (2026-08-22 주인님 지시)★★
         원문: "직원들이 존나 헷갈려하고있어 오늘 어떤 캐릭터의 던전을 돌아야할지
                그래서 내가 그걸 일일이 얘기해주는건 너무 번잡하고 내가 부재일때가 있으니까"
         → 사람이 매일 불러주던 판단을 화면이 대신한다. 기준은 주인님이 준 그대로:
           ①일일 에너지(앞 숫자)를 먼저 태운다  ②구독 계정이 2배 효율  ③파워 30만+ 만 투입 -->
    <button id="ai-btn" onclick="openAiPlan()" class="px-3 py-1 rounded-lg text-xs font-extrabold bg-gradient-to-r from-fuchsia-600 to-indigo-600 hover:from-fuchsia-500 hover:to-indigo-500 text-white transition-colors whitespace-nowrap shadow" title="오늘 어느 계정의 어느 캐릭으로 던전을 돌면 좋은지 — 지금 정보수집 상태 기준">🤖 AI</button>
    <button id="tts-btn" onclick="toggleTts()" class="px-3 py-1 rounded-lg text-xs font-semibold bg-gray-700/70 hover:bg-gray-600 text-gray-300 transition-colors whitespace-nowrap">🔇 음성 꺼짐</button>
    <button onclick="toggleVoicePanel()" class="px-2 py-1 rounded-lg text-xs bg-gray-700/70 hover:bg-gray-600 text-gray-300 transition-colors" title="설정 — 파섹 계정 · 목소리">⚙ 설정</button>
    <a href="#" onclick="window.open('/manual?t='+Date.now(),'_blank');return false;" class="px-3 py-1 rounded-lg text-xs font-semibold bg-indigo-800/70 hover:bg-indigo-600 text-indigo-100 transition-colors whitespace-nowrap" title="이용 매뉴얼 PDF 열기 / 내려받기 (항상 최신본)">📘 매뉴얼</a>
    <a href="/updater.exe" class="px-3 py-1 rounded-lg text-xs font-semibold bg-teal-800/70 hover:bg-teal-600 text-teal-100 transition-colors whitespace-nowrap" title="설치용 업데이터 내려받기 — 로그인 계정에 맞는 파일명으로 받아집니다 (본판 updater.exe / 렌탈 rental_updater.exe)">⬇ 업데이터</a>
    <button onclick="openAcctModal()" class="px-3 py-1 rounded-lg text-xs font-semibold bg-violet-900/70 hover:bg-violet-700 text-violet-100 transition-colors whitespace-nowrap" title="계정 세부정보 — PC별 계정 아이디·이메일·휴대폰 (info.txt 에서 모아옵니다)">📇 계정정보</button>
<!-- ★[🛑 렌탈] 버튼 제거 (2026-08-16 → 2026-08-23 렌탈 사업 폐기)★
     ★킬스위치 자체는 살아 있다★ — 버튼(화면)만 뺀 것이지 차단을 푼 게 아니다.
     ★모달·서버 코드는 지우지 않는다★ (48h 유예 함정 — 지우면 휴면 테넌트가 되살아난다).
     되살리려면 이 자리에 버튼 한 줄만 다시 붙이면 된다
     (openRentalModal · #rental-modal · loadRentalTenants 전부 남아 있고,
      loadRentalTenants 는 btn 이 없으면 아무 것도 안 하는 가드가 있어 무해하다).

     ★★2026-08-24 수리 — 여기 주석이 ★중첩★ 돼 있었다★★
     HTML 주석은 중첩이 안 된다. 안쪽 주석의 닫는 태그가 바깥 주석까지 닫아버려
     그 뒤 문장이 ★대시보드 화면에 그대로 출력★ 됐다(주인님 발견). 게다가 새어나온 줄이
     하필 rental_kill 엔드포인트 사용법이라 ★운영 정보가 화면에 노출★ 됐다.
     → HTML 주석 안에 주석 기호를 절대 쓰지 않는다(이 문장을 쓰면서 또 그랬다).
     조작법은 파이썬 코드 주석(파일 상단 83~85행)에만 둔다. -->
    <span id="ws-dot" class="w-2.5 h-2.5 rounded-full bg-red-500 transition-colors" title="WebSocket"></span>
    <span id="ws-age" class="text-xs text-gray-500" title="마지막으로 서버 소식을 받은 뒤 지난 시간"></span>
    <span id="pc-count" class="text-xs text-gray-500">PC 0대</span>
    <a href="/auth/logout" class="text-xs text-gray-500 hover:text-gray-300 transition-colors">로그아웃</a>
  </div>
</header>

<!-- 명령 바 (콘솔 그룹 패널 — 기능/핸들러 무변경, 스킨만) -->
<div class="cmd-bar px-4 pt-3 pb-2 flex flex-wrap gap-x-3 gap-y-2 items-stretch sticky top-[52px] z-20">
  <!-- 그룹 1: 선택 -->
  <div class="cmd-group">
    <span class="cmd-legend">SELECT</span>
    <span id="sel-label" class="sel-badge shrink-0">0개 선택</span>
    <button onclick="selectAllPcs()" class="chip chip-indigo">전체선택</button>
    <button onclick="clearSelection()" class="chip chip-gray">전체해제</button>
    <button onclick="switchAllToFirst()" class="chip chip-indigo"
            title="지금 계정1 이 아닌 PC 만 골라 계정1 로 통짜 전환합니다 (이미 계정1·오프라인은 제외)">↩ 전부 1번으로</button>
  </div>

  <!-- 그룹 2: 매크로 제어 -->
  <div class="cmd-group">
    <span class="cmd-legend">MACRO</span>
    <button onclick="selCmd('start')" class="chip chip-green">▶ 시작</button>
    <button onclick="selCmd('exit')" class="chip chip-red">✕ 종료</button>
    <button onclick="selUpdaterCmd('update')" class="chip chip-cyan">↑ 업데이트+재시작</button>
    <button onclick="switchAccountSelected()" class="chip chip-purple"
            title="선택한 PC들을 한꺼번에 지정 계정으로 통짜 전환 — 각 PC가 ★본컴 런처(파섹) → 원격컴 크롬 → 매크로 재시작★ 까지 (물리 PC당 1건, 이미 그 계정인 PC는 제외, 대당 1~2분)">🔁 계정전환</button>
  </div>

  <!-- ★그룹 3: 전 계정 순환 (2026-08-23 주인님 지시)★
       "일일던전 악몽 각성 회랑 정보수집은 다 피씨의 전체계정순환으로 되야할거야"
       한 계정에서 작업이 끝나면 서버가 스스로 다음 계정으로 통짜 전환해 또 시킨다.
       ★[⚡ 자동진행] 처럼 작업을 여러 개 실으면 2026-08-28 부터 ★계정-우선★ 이다 —
         한 계정에서 실은 작업을 ★전부★ 끝내고 다음 계정으로 간다(전환 횟수 1/3).
       계정을 한 바퀴 다 돌면 자동 종료(텔레그램 ✅). ★물리 PC당 1건★ 으로 접어 보낸다. -->
  <div class="cmd-group cmd-rot">
    <span class="cmd-legend">🔁 전 계정 순환 (PC의 계정 전부)</span>
    <button onclick="rotExclToggle()" class="chip chip-gray" title="순환 영구 제외 목록(#460) 보기 · PC 번호를 넣어 풀기/추가">🔒 순환 제외</button>
    <button onclick="rotCmd('daily_dungeon')" class="chip chip-purple" title="선택 PC의 ★모든 계정★ 을 돌며 일일던전. 한 계정이 끝나면 자동으로 다음 계정으로 전환합니다">일일던전</button>
    <button onclick="rotCmd('nightmare')" class="chip chip-pink" title="선택 PC의 ★모든 계정★ 을 돌며 악몽">악몽</button>
    <button onclick="rotCmd('awakening')" class="chip chip-orange" title="선택 PC의 ★모든 계정★ 을 돌며 각성전">각성</button>
    <button onclick="rotCmd('corridor')" class="chip chip-blue" title="선택 PC의 ★모든 계정★ 을 돌며 어비스 회랑">회랑</button>
    <button onclick="rotCmd('collect_info')" class="chip chip-sky" title="선택 PC의 ★모든 계정★ 을 돌며 캐릭터 정보수집">정보수집</button>
  </div>

  <!-- ★그룹 3-b: 노는 PC 자동진행 (2026-08-25 주인님 지시)★
       "버튼 딱 누르면 아무것도 안하는 컴퓨터를 대상으로 전체 계정들 중에 할일
        즉, 일일던전 악몽 회랑 같은거 해야할거 딱 자동진행하게 했으면좋겠어"
       대상 = ★오늘 완주한 PC★ (주인님: "완주안한애들은 사냥 계속하고잇을거니까").
       오프라인도 포함(주인님 명시). 순서 = 일일던전 → 회랑 → 악몽(주인님 지정).
       PC 를 고를 필요가 없다 — 버튼이 스스로 찾는다. -->
  <div class="cmd-group cmd-rot">
    <span class="cmd-legend">⚡ 노는 PC 자동진행</span>
    <button onclick="autoIdleCmd()" class="chip chip-green"
            title="카드를 ★고르고★ 누르면 그 PC 만, ★아무것도 안 고르고★ 누르면 사냥만 돌거나 놀고 있는 PC 전부.
한 계정에서 ★사냥(전 캐릭 완주) → 일일던전 → 회랑 → 악몽 → 정보수집★ 을 다 끝내고
다음 계정으로 전환해 또 처음부터 합니다. 계정을 한 바퀴 다 돌면 종료합니다.
누르기 전에 대상과 할 일을 전부 보여주고, 제외한 PC 는 사유까지 보여줍니다.">⚡ 남은 할 일 자동진행</button>
    <!-- ★★사고 395 — ★켤 손잡이가 없는 옵트인은 꺼진 기능이다★★ (주인님 2026-09-01)
         원문: 「지금 계정하나의 사냥 다끝나고 난뒤에 정보수집하는것도 없어진거같고」
         ★실측★ `rot_allow` 가 ★빈 문자열★ 이었다 = 카나리아 게이트가 아무도 통과
         못 시킨다. ▶시작을 눌러도 「허용 목록이 비어 있음」으로 조용히 거부된다.
         그런데 이 값을 켜는 길이 ★POST /rotate/allow 뿐★ 이었고 대시보드 JS 는
         `/rotate` 를 ★한 번도 안 불렀다.★ = 사람이 켤 수가 없는 기능이었다
         (사고 345 와 같은 부류). → 화면에서 보고 켤 수 있게 만든다. -->
    <button onclick="rotAllowDlg()" class="chip chip-indigo"
            title="완주 후 자동으로 정보수집 → 다음 계정으로 넘어가는 ★자동순환★ 을
어느 PC 에 허용할지 정합니다. 비어 있으면 ▶시작을 눌러도 무장되지 않습니다.
★한 대로 시작해 넓히는 것이 원칙입니다★ (CLAUDE.md A7).">🔁 자동순환…</button>
  </div>

  <!-- 그룹 4: 선택 카드만 (예전 CONTENT — 그 계정 한 번, 순환 없음) -->
  <div class="cmd-group cmd-one">
    <span class="cmd-legend" title="선택한 카드 ★전부★ 에 보냅니다. '1회' 는 순환 없이 그 계정에서 한 번만 한다는 뜻입니다(PC 대수가 아닙니다). 2대 이상이면 대상을 보여주고 물어봅니다.">🎯 선택한 카드 — 순환 없이 ★1회★</span>
    <button onclick="selCmd('daily_dungeon')" class="chip chip-purple">일일던전</button>
    <button onclick="selCmd('nightmare')" class="chip chip-pink">악몽</button>
    <button onclick="selCmd('awakening')" class="chip chip-orange">각성</button>
    <select id="awaken-preset" onchange="setAwakenPreset(this.value)" class="chip chip-orange"
            title="각성전 난이도 프리셋 — 저장 즉시 전 PC 다음 입장부터 적용"
            style="appearance:auto;background:rgba(249,115,22,.12);cursor:pointer">
      <option value="default">난이도: 기본 (20/30/50/60만)</option>
      <option value="hard_up">난이도: 상향 (15/25/40/55만)</option>
    </select>
    <button onclick="selCmd('abyss')" class="chip chip-blue">어비스</button>
    <button onclick="selCmd('corridor')" class="chip chip-blue" title="어비스 회랑 순회 — 전 캐릭 (하층+중층 우리 진영 아티팩트), 진입=완료, 미완만 재개">회랑</button>
    <button onclick="selCmd('surface')" class="chip chip-blue" title="표층 준비 — 왼쪽 캐릭부터 장비전투력 ≤4,300·파워 ≤400K·기본 이용 시간이 00:00:00 이 아닌 캐릭으로 어비스 표층에 들어가 준비완료 알람 1건. 어느 화면에서 눌러도 됨 (사고 574, 1.1.961+)">표층</button>
    <button onclick="selCmd('collect_info')" class="chip chip-sky">정보수집</button>
  </div>

  <!-- 그룹 4: 거래 -->
  <div class="cmd-group">
    <span class="cmd-legend">TRADE</span>
    <!-- 가격은 프리셋만(2026-07-30) — 자유 입력을 열면 폭탄가가 들어온다.
         ★2026-09-12 주인님 「99999 까지 만들어놔」 → 2026-09-16 주인님 「89999 도」★ = 13종.
         상단 6종(159,999~209,999)만 saleprice_*.png 2중 게이트가 있고, 나머지 7종
         (89,999~149,999)은 템플릿이 없어 sale.py::_sell_verify_price_img 가 False(=미확정)
         → ★기존 OCR 검증으로 폴백★ 한다(판정 공백 없음, 그 함수 독스트링).
         하한은 sale.py SELL_MIN_PRICE=1000 이라 89,999 도 그대로 전달된다(실측 2026-09-16).
         새 가격으로 실제 판매를 한 번 돌리면 넘패드 크롭을 수확해 템플릿을 채운다. -->
    <span class="price-wrap"><span class="price-k">₭</span><select id="sale-price" title="거래소 등록 가격 (전체 공통) — 확정하면 사이트 닫았다 열어도 유지">
      <option value="">가격 선택</option>
      <option value="89999">89,999</option>
      <option value="99999">99,999</option>
      <option value="109999">109,999</option>
      <option value="119999">119,999</option>
      <option value="129999">129,999</option>
      <option value="139999">139,999</option>
      <option value="149999">149,999</option>
      <option value="159999">159,999</option>
      <option value="169999">169,999</option>
      <option value="179999">179,999</option>
      <option value="189999">189,999</option>
      <option value="199999">199,999</option>
      <option value="209999">209,999</option>
    </select></span>
    <button id="sale-price-btn" onclick="toggleSalePrice()" class="chip chip-gray">확정</button>
    <button onclick="sellAllSel()" class="chip chip-yellow">판매</button>
    <button onclick="settleSel()" class="chip chip-amber" title="전 캐릭 준비 — 정산(계정 1회) → 추출 → 개인/서버창고 보관 → 인벤정렬 → 귀환주문서 보충">준비</button>
  </div>

  <!-- 그룹 5: 정리 -->
  <div class="cmd-group ml-auto">
    <span class="cmd-legend">CLEAN</span>
    <button onclick="clearAllBugs()" class="chip chip-gray" title="모든 PC의 버그 스크린샷을 서버에서 전부 삭제">🧹 스샷 비우기</button>
  </div>
</div>

<main class="p-4 sm:p-6 space-y-6">

  <!-- ★히어로(2026-08-16)★ — 전광판은 '숫자 7개'라 무엇부터 봐야 할지 안 알려준다.
       그 위에 ★지금 손봐야 할 게 몇 대인지★를 제일 크게 얹는다. 기존 전광판은
       그대로 두고(id 하나도 안 건드림) 위에 얹기만 하므로 되돌리기 쉽다.
       값은 renderCards 끝에서 dkHero()가 채운다 — 실패해도 화면은 멀쩡하다. -->
  <div class="dk-hero">
    <!-- ★구독 O/X (2026-08-29 주인님)★ 판정은 오드에너지 분모(840=구독/560=해제),
         ★계정 단위★. AI 던전 목록과 ★같은 파서★ 를 쓴다 — 어긋나면 안 된다. -->
    <div class="dk-hero-sub" id="dk-h-subbox">
      <div class="r on"><span class="l">구독 O :</span><span class="n" id="dk-h-sub-on">–</span></div>
      <div class="r off"><span class="l">구독 X :</span><span class="n" id="dk-h-sub-off">–</span></div>
      <!-- ★정지 O/X (#459, 2026-10-17 주인님 «여기에 분류중에 정지 X 정지 O 이분류 두개도 추가해줘»)★ 칸(계정 카드) 단위 —
           정지 O = banned_accts 에 든 칸(정지(OUT)) · 정지 X = 그 밖의 계정 칸(계정 없음·은퇴·가짜 PC 제외). 센 곳은 dkBanCount 한 곳. -->
      <div class="r ban-on" id="dk-h-ban-on-row"><span class="l">정지 O :</span><span class="n" id="dk-h-ban-on">–</span></div>
      <div class="r ban-off" id="dk-h-ban-off-row"><span class="l">정지 X :</span><span class="n" id="dk-h-ban-off">–</span></div>
    </div>
    <div class="dk-hero-main">
      <div class="dk-eyebrow" id="dk-q-day">오늘의 한마디</div>
      <blockquote class="dk-quote" id="dk-q-text">…</blockquote>
      <div class="dk-quote-by" id="dk-q-by"></div>
    </div>
    <div class="dk-hero-side">
      <div class="dk-sm"><div class="k">평균 효율</div><div class="v" id="dk-h-eff">–</div>
        <svg width="104" height="26" id="dk-spark" aria-hidden="true"></svg></div>
      <!-- ★'창고 키나' → '키나' (창고+거래 합) (2026-08-29 주인님)★
           '완료 캐릭' 타일은 뺐다 — 전광판에 같은 숫자가 그대로 있다. -->
      <div class="dk-sm gold"><div class="k">키나</div><div class="v" id="dk-h-kina">–</div></div>
    </div>
  </div>

  <!-- 전광판 (순서: 온라인 → 완료 → 오드에너지 → 각성전 → 일일던전 → 거래키나 → 창고키나)
       — 열 폭은 .stat-grid(숫자 긴 오드에너지/거래키나/창고키나=3fr, 나머지=2fr) -->
  <div class="stat-grid">
    <!-- ★캐릭터 수 기준(2026-08-07 사용자 요청)★ — PC 대수가 아니라 실제로 돌고 있는/끝낸
         캐릭터 수를 본다. 대수는 툴팁과 아래 '온라인' 섹션 헤더에 남아 있다. -->
    <div class="stat-tile tile-green">
      <div class="stat-icon">🖥️</div>
      <div class="stat-num text-green-400" id="cnt-online" title="함대가 굴리는 전체 캐릭터 수 (뒷카드·오프라인 PC 포함)">0</div>
      <div class="stat-label">캐릭터</div>
    </div>
    <div class="stat-tile tile-blue">
      <div class="stat-icon">✅</div>
      <div class="stat-num text-blue-400" id="cnt-completed" title="오늘 사냥을 끝낸 캐릭터 수 (오프라인 PC 포함, 새벽 5시 초기화)">0</div>
      <div class="stat-label">완료 캐릭</div>
    </div>
    <div class="stat-tile tile-yellow">
      <div class="stat-icon">⚡</div>
      <div class="stat-num text-yellow-400" id="cnt-odd-energy">–</div>
      <div class="stat-label">오드에너지</div>
    </div>
    <div class="stat-tile tile-indigo">
      <div class="stat-icon">⚔️</div>
      <div class="stat-num text-indigo-400" id="cnt-awakening">–</div>
      <div class="stat-label">각성전</div>
    </div>
    <!-- ★★설명을 사실대로 (2026-08-24)★★ 이 숫자는 ★PC 대수가 아니라 계정 카드 수★ 다.
         일일던전 티켓은 계정마다 따로 있어서 계정 단위로 세는 게 맞다. 그런데 설명에
         "PC" 라고 적혀 있어서 24대 함대에 30 이 뜨니 주인님이 이상하게 보실 수밖에 없었다.
         (2026-08-24 01:24 실측: 카드 53장 중 30장이 이번 주 티켓 미소진) -->
    <div class="stat-tile tile-purple" title="일일던전 티켓이 남은 ★계정★ 수 (PC 대수 아님 — 티켓은 계정마다 따로)&#10;아직 안 열어본 계정 카드도 포함 · 수요일 05시 초기화">
      <div class="stat-icon">🏰</div>
      <div class="stat-num text-purple-400" id="cnt-dungeon-left">–</div>
      <div class="stat-label">일일던전 남음<span style="opacity:.55">(계정)</span></div>
    </div>
    <div class="stat-tile tile-blue" title="회랑을 아직 다 못 돈 캐릭터 수 (적 진영 제외, 함대 합계 · 수·토 22시 리셋)">
      <div class="stat-icon">🌀</div>
      <div class="stat-num text-sky-400" id="cnt-corridor">–</div>
      <div class="stat-label">회랑 남음</div>
    </div>
    <div class="stat-tile tile-gold">
      <div class="stat-icon">🪙</div>
      <div class="stat-num text-yellow-400" id="cnt-trade-kina">–</div>
      <div class="stat-label">거래키나</div>
    </div>
    <div class="stat-tile tile-gold">
      <div class="stat-icon">💰</div>
      <div class="stat-num text-yellow-300" id="cnt-total-kina">–</div>
      <div class="stat-label">창고키나</div>
    </div>
    <!-- ★어비스 수익(2026-09-23 주인님 장부 #104)★ — 서버 /summary 의 abyss(팜뷰와 같은 계산).
         모르면 「측정 대기」 — 0 은 재서 0 일 때만. 오늘 = KST 달력 하루(00:00 초기화). -->
    <div class="stat-tile tile-gold" id="tile-abyss-today">
      <div class="stat-icon">🌋</div>
      <div class="stat-num text-amber-300" id="cnt-abyss-today">측정 대기</div>
      <div class="stat-label">어비스 수익 (오늘)</div>
    </div>
    <div class="stat-tile tile-gold" id="tile-abyss-rate">
      <div class="stat-icon">⏱️</div>
      <div class="stat-num text-amber-300" id="cnt-abyss-rate">측정 대기</div>
      <div class="stat-label">시간당</div>
      <div class="stat-sub" id="cnt-abyss-rate-sub"></div>
    </div>
  </div>

  <!-- 온라인 섹션 -->
  <section id="online-section">
    <h2 class="text-xs font-semibold text-gray-500 uppercase tracking-widest mb-3 flex items-center gap-2">
      <span class="w-2 h-2 rounded-full bg-green-500 pulse inline-block"></span>
      온라인 <span id="online-count" class="text-gray-600 normal-case">(0)</span>
    </h2>
    <div id="grid-online" class="gap-3" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(285px,1fr))">
      <div class="text-gray-600 text-sm col-span-full text-center py-10">대기 중... (매크로 연결 없음)</div>
    </div>
  </section>

  <!-- 오프라인 섹션 -->
  <section id="offline-section" class="hidden">
    <h2 class="text-xs font-semibold text-gray-500 uppercase tracking-widest mb-3 flex items-center gap-2">
      <span class="w-2 h-2 rounded-full bg-gray-600 inline-block"></span>
      오프라인 <span id="offline-count" class="text-gray-600 normal-case">(0)</span>
    </h2>
    <div id="grid-offline" class="gap-3" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(285px,1fr))"></div>
  </section>

  <!-- 전체 캐릭터 현황 테이블 -->
  <section class="bg-gray-900 rounded-xl p-5 border border-gray-800">
    <div class="flex items-center justify-between mb-3">
      <h2 class="text-sm font-semibold text-gray-400 uppercase tracking-widest flex items-center gap-2 cursor-pointer" onclick="toggleCharTable()">
        <span id="char-table-arrow">▶</span> 전체 캐릭터 현황
        <span id="char-table-count" class="text-gray-600 normal-case">(0)</span>
      </h2>
      <button onclick="loadCharTable()" class="text-xs text-gray-600 hover:text-gray-300 px-2 py-1 bg-gray-800 rounded">↻ 새로고침</button>
      <button onclick="toggleAllPcGroups(true)" class="text-xs text-gray-600 hover:text-gray-300 px-2 py-1 bg-gray-800 rounded ml-2">▼ 전체 열기</button>
      <button onclick="toggleAllPcGroups(false)" class="text-xs text-gray-600 hover:text-gray-300 px-2 py-1 bg-gray-800 rounded ml-1">▲ 전체 닫기</button>
      <button onclick="printCharTable()" class="text-xs text-gray-600 hover:text-gray-300 px-2 py-1 bg-gray-800 rounded ml-2">🖨 인쇄</button>
    </div>
    <div id="char-table-wrap" class="hidden">
      <div class="flex gap-2 mb-3">
        <input id="char-filter" type="text" autocomplete="off" placeholder="PC번호 / 이름 검색..."
          class="bg-gray-800 border border-gray-700 rounded px-3 py-1.5 text-sm text-gray-200 w-64 focus:outline-none focus:border-indigo-500"
          oninput="filterCharTable()">
      </div>
      <!-- ★스프레드 압축(2026-08-01 사용자: "회랑 열이 스크롤해야 보인다 — 좌우 안 넘치게")★
           23열이라 px-3(칸당 24px)만 552px를 먹는다. 셀 좌우 여백·글자를 CSS로 일괄 축소해
           1920 화면에 전 열이 들어가게 한다(td/th의 Tailwind px-3을 !important로 덮음). -->
      <style>
        #char-table-wrap table td, #char-table-wrap table th{
          padding-left:.3rem!important;padding-right:.3rem!important;font-size:.72rem}
      </style>
      <div class="overflow-x-auto">
        <table class="w-full text-left whitespace-nowrap">
          <thead class="text-xs text-gray-400 uppercase bg-gray-800/80">
            <tr>
              <th class="px-3 py-2 text-center w-8">✓</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white" onclick="sortCharTable('slot')"># ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white" onclick="sortCharTable('name')">이름 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white" onclick="sortCharTable('char_class')">직업 ⇅</th>
              <th class="px-3 py-2 text-center">수집</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-right" onclick="sortCharTable('gear_power')">장비전투력 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-right" onclick="sortCharTable('power_power')">파워전투력 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white" onclick="sortCharTable('odd_energy')">오드에너지 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-center" onclick="sortCharTable('daily_ticket')">일일던전 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-center" onclick="sortCharTable('nightmare_ticket')">악몽 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-center" onclick="sortCharTable('awakening_ticket')">각성 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white" onclick="sortCharTable('sanctuary')">성역 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-center" onclick="sortCharTable('mail_count')">우편 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-center" onclick="sortCharTable('return_scroll_count')">귀환 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white" onclick="sortCharTable('extract_level')">정기추출 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-center">아르카나</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-center">장비</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-right" onclick="sortCharTable('gakin_kina')">각인키나 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-right" onclick="sortCharTable('enh_stone')">강화석 ⇅</th>
              <th class="px-3 py-2 text-right" title="패킷 로스터 — 안 들어간 캐릭의 오드·가방 키나(ESC·캐릭 변경 창을 열 때만 갱신)">패킷 로스터</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-right" onclick="sortCharTable('trade_kina')">거래키나 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-right" onclick="sortCharTable('total_kina')">창고키나 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-center" onclick="sortCharTable('abyss_time')">어비스 ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-right" onclick="sortCharTable('abyss_point')">어비스P ⇅</th>
              <th class="px-3 py-2 cursor-pointer hover:text-white text-center" onclick="sortCharTable('corridor_progress')">회랑 ⇅</th>
            </tr>
          </thead>
          <tbody id="char-tbody" class="divide-y divide-gray-800"></tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- 최근 명령 내역 -->
  <section class="bg-gray-900 rounded-xl p-5 border border-gray-800">
    <h2 class="text-sm font-semibold text-gray-400 uppercase tracking-widest mb-3">최근 명령 내역</h2>
    <div id="cmd-history" class="space-y-1 text-xs log-box max-h-40 overflow-y-auto scrollbar-thin text-gray-400">
      <div class="text-gray-600">없음</div>
    </div>
    <h3 class="text-xs font-semibold text-gray-500 mt-3 mb-1">업데이터 명령 (업데이트·재시작)</h3>
    <div id="upd-history" class="space-y-1 text-xs log-box max-h-40 overflow-y-auto scrollbar-thin text-gray-400">
      <div class="text-gray-600">없음</div>
    </div>
  </section>

</main>

<!-- 로그 모달 -->
<div id="log-modal" class="hidden fixed inset-0 bg-black/70 z-50 flex justify-end">
  <div class="bg-gray-900 w-full max-w-lg h-full flex flex-col border-l border-gray-800 shadow-2xl">
    <div class="flex items-center justify-between px-5 py-4 border-b border-gray-800">
      <h2 class="font-bold text-indigo-400" id="log-modal-title">로그</h2>
      <div class="flex items-center gap-2">
        <button onclick="requestLogs()" class="text-xs px-2 py-1 bg-cyan-700/60 hover:bg-cyan-600/80 text-cyan-200 rounded">📥 로그 요청</button>
        <button onclick="closeLogModal()" class="text-gray-500 hover:text-gray-200 text-xl leading-none">✕</button>
      </div>
    </div>
    <!-- ★로그 출처 탭 (2026-08-20)★ 매크로가 죽으면 그 PC 가 실명이 된다 → 업데이터
         로그를 같이 본다. className 은 renderLogTabs() 가 통째로 덮으므로 여기 두지 않는다
         (마크업과 JS 두 군데에 색을 적으면 반드시 한쪽만 고쳐서 어긋난다). -->
    <div class="flex items-center gap-1 px-4 pt-3 pb-1 text-xs shrink-0">
      <button id="log-tab-both"  onclick="setLogSrc('both')">합침</button>
      <button id="log-tab-macro" onclick="setLogSrc('macro')">매크로</button>
      <button id="log-tab-upd"   onclick="setLogSrc('upd')">업데이터</button>
    </div>
    <div id="log-entries" class="flex-1 overflow-y-auto p-4 log-box text-xs space-y-0.5 scrollbar-thin"></div>
  </div>
</div>

<!-- 베트남어 캐릭터 뷰 모달 (모바일 가시성 + 언어토글 + 자가체크) -->
<div id="vietnam-modal" class="hidden fixed inset-0 bg-black/70 z-50 flex items-center justify-center p-2 sm:p-4">
  <div class="bg-gray-900 w-full max-w-3xl max-h-[93vh] flex flex-col rounded-xl border border-gray-700 shadow-2xl">
    <div class="flex items-center justify-between px-3 py-2.5 border-b border-gray-800 gap-2">
      <h2 class="font-bold text-red-400 text-base shrink-0" id="vn-title">🇻🇳 Nhân vật</h2>
      <div class="flex items-center gap-1.5 flex-wrap justify-end">
        <div class="flex rounded-lg overflow-hidden border border-gray-700 text-xs font-semibold">
          <button id="vn-lang-vi" onclick="vnSetLang('vi')">VI</button>
          <button id="vn-lang-ko" onclick="vnSetLang('ko')">KO</button>
        </div>
        <button id="vn-reset" onclick="vnResetAll()" class="text-xs px-2 py-1 bg-gray-700/70 hover:bg-gray-600 text-gray-200 rounded whitespace-nowrap">Đặt lại</button>
        <button onclick="loadVietnam()" class="text-xs px-2 py-1 bg-red-800/60 hover:bg-red-700 text-red-200 rounded">↻</button>
        <button onclick="closeVietnamModal()" class="text-gray-400 hover:text-gray-200 text-xl leading-none px-1">✕</button>
      </div>
    </div>
    <div class="flex-1 overflow-auto p-2 scrollbar-thin">
      <table class="w-full text-sm text-left whitespace-nowrap">
        <thead class="text-xs text-gray-400 uppercase bg-gray-800/90 sticky top-0"><tr id="vietnam-head"></tr></thead>
        <tbody id="vietnam-body" class="divide-y divide-gray-800"></tbody>
      </table>
    </div>
  </div>
</div>

<!-- 카드 컨텍스트 메뉴 v2 — 2열 콘솔 그리드 (핸들러 전부 보존, 구조만 재편)
     기존 세로 19줄(~615px)이 하단서 잘리고 스캔 느리던 것 → 그룹 그리드 ~440px.
     '재시작'은 updaterCmd(프로세스 kill+재기동)=진짜 재시작. 업데이터 줄의 ▶■는
     매크로 '프로세스' 제어(크래시된 PC 살리기/강제종료), ✕는 업데이터 자체 종료. -->
<div id="card-menu" class="hidden fixed z-50 cm-panel" onclick="event.stopPropagation()">
  <div class="cm-head" id="menu-pc-label">PC-??</div>
  <div class="cm-sec">MACRO</div>
  <div class="cm-grid2">
    <!-- ★★버튼 이름을 '실제로 하는 일' 로 바꿨다 (2026-08-23 주인님 지시)★★
         이름은 코드를 실측해서 붙였다 — 이름과 동작이 다르면 그게 거짓말이다.
           start   → loot.py: config.running = True            = 사냥을 시작한다
           stop    → loot.py: config.running = False (프로세스는 살아 있다) = 일시정지
           exit    → loot.py: should_exit + mark_no_restart    = 매크로만 종료
                     ★업데이터는 안 죽는다★ (그래서 원격으로 다시 켤 수 있다)
           restart → updater.py: stop_macro() → 2초 → start_macro()
                     꺼져 있으면 stop 은 무해하고 start 가 켠다 = ★주인님이 원한 그대로★ -->
    <button class="cm-btn chip-green"  onclick="cardCmd('start')"
            title="사냥을 시작합니다 (running=True). 프로그램이 이미 떠 있어야 합니다">▶ 사냥 시작</button>
    <button class="cm-btn chip-gray"   onclick="cardCmd('stop')"
            title="사냥만 멈춥니다 — 프로그램은 살아 있어서 ▶ 사냥 시작으로 바로 재개됩니다">⏸ 일시정지</button>
    <button class="cm-btn chip-red"    onclick="cardCmd('exit')"
            title="매크로 프로그램을 끕니다. ★업데이터는 안 끕니다★ — 그래서 ↺ 로 다시 켤 수 있습니다">✕ 프로그램 종료</button>
    <button class="cm-btn chip-yellow" onclick="updaterCmd('restart')"
            title="꺼져 있으면 켜고, 켜져 있으면 껐다 켭니다 (업데이터 경유 — 진짜 재기동)">↺ 껐다 켜기</button>
  </div>
  <div class="cm-sec">ACTION</div>
  <div class="cm-grid2">
    <!-- ★[⇄ 캐릭 전환...] 제거 (2026-08-23 주인님 지시 "안 쓸 것 같다")★
         함수 cardCmdSwitch() 는 남겨둔다 — 되살릴 때 버튼만 다시 붙이면 된다. -->
    <button class="cm-btn chip-yellow" onclick="sellAllFromMenu()" title="전 캐릭 순회 판매 (상단 거래소가 확정 필요)">$ 판매</button>
    <button class="cm-btn chip-amber"  onclick="settleFromMenu()" title="전 캐릭 준비 — 정산 → 추출 → 개인/서버창고 보관 → 인벤정렬 → 귀환주문서 보충">🧰 준비</button>
    <button class="cm-btn chip-cyan"   onclick="collectInfoFromMenu()">📡 정보수집</button>
    <button class="cm-btn chip-gray"   onclick="cardCmd('go_home')">⌂ 귀환</button>
    <!-- ★계정 버튼 = 본컴+원격컴 통짜 전환(2026-08-16 사용자 지시)★
         "계정1 2 3 이거는 없애고, 본컴 전환하면 원격컴에 원격 계정도 바꾸게끔"
         예전엔 원격컴 크롬만 바꾸는 switch_account 였는데, 본컴 런처가 그대로면
         ★짝이 안 맞아 스트림이 영영 안 뜬다★. 이제 한 번 누르면
         본컴 런처(파섹) → 원격컴 크롬 → 재시작 까지 이어서 간다.
         openCardMenu 가 열 때마다 있는 계정만 활성화 -->
    <!-- ★버튼은 JS 가 MAX_ACCT 에서 만든다 (2026-08-24 사고 193)★ — 예전엔 여기에
         4개를 손으로 박아놔서 계정을 늘려도 5번 버튼이 영영 안 생겼다.
         ★display:contents 는 인라인 스타일로 적는다★ — Tailwind 의 `contents` 클래스를
         쓰면 CDN 이 안 뜨는 순간 span 이 inline 이 되어 버튼 5개가 그리드 칸 하나에
         뭉친다(199px→60px 실측). .cm-grid2/.cm-btn 은 이 파일 <style> 이라 살아남는데
         이것만 외부 의존이었다 = 새로 만든 단일 실패점. 생성은 refreshAcctButtons(). -->
    <span id="cm-acct-box" style="display:contents"></span>
  </div>
  <!-- ★★카드만 강제 변경 (2026-08-27 주인님 지시)★★
       주인님: "대시보드에 카드 강제로 바꾸는거 만들어놔"

       ★위의 [계정 N] 과 무엇이 다른가★
         · [계정 N]      = 본컴 런처 + 원격컴 크롬 + 재시작 (3~4분, 파섹 경유)
         · [카드만 N]    = ★account.txt 만 바꾸고 매크로가 자기만 재시작★ (10초)
                           본컴은 ★건드리지 않는다★

       ★언제 쓰나★ 본컴 계정을 사람이 직접 바꿨을 때. 그러면 카드(매크로의 자칭값)만
       어긋나 있는데, 통짜 전환을 돌리면 3~4분을 헛쓰고 본컴을 또 만진다.
       실측 2026-08-27: 본컴을 손으로 계정5로 바꾼 뒤 이 명령 하나로 짝을 맞췄다.

       ★위험★ 본컴과 안 맞는 계정을 고르면 ★짝이 어긋난 채로 돌아간다★ —
       매크로는 계정N 이라고 보고하는데 실제 게임은 다른 계정이다. 그래서 확인을 받는다. -->
  <!-- ★PIN 막힘 풀기 (2026-09-26 PIN 3차 · SHARED_ISSUES_아이온2 «pin_reset»)★ — 맞는 PIN 인데 막힌 계정의 PIN 예산
       (확인된 실패·사람 대기·재요구 기록)을 매크로가 푼다. 매크로가 인라인 처리(도는 작업을 안 끊는다). 비밀 없음.
       ★한 PC 명령 — 일괄·함대 버전은 만들지 않는다★. 버튼은 JS refreshPinButtons() 가 MAX_ACCT 에서 만든다. -->
  <div class="cm-sec">PIN 막힘 풀기 (그 계정만)</div>
  <div class="cm-grid2">
    <span id="cm-pin-box" style="display:contents"></span>
  </div>
  <div class="cm-sec">카드만 (본컴 안 건드림)</div>
  <div class="cm-grid2">
    <span id="cm-cardonly-box" style="display:contents"></span>
    <!-- ★[🌐 크롬 제어모드 전환] 제거 (2026-08-23 주인님 지시)★
         함수 chromeCdpFromMenu() 와 chrome_cdp 원격명령은 남는다 —
         CDP 없는 PC 를 살릴 때 ops 스크립트로 여전히 쓴다. -->
    <!-- ★계정 순회(2026-08-17)★ — 계정을 바꾸면 매크로가 재시작되므로 순회는 한 프로세스
         안에 못 둔다. 매크로가 C:\auto\acct_tour.json 에 진행도를 남기고 부팅 때 이어받는다.
         그래서 이 버튼은 '시작 신호' 하나만 보내고, 진행은 텔레그램으로 온다. -->
    <!-- ★본컴 계정 찾기(2026-08-18)★ — 직원이 아무 계정이나 켜두면 원격컴은 어느 계정으로
         붙어야 할지 모른다. 이건 ★본컴을 건드리지 않고★ 원격컴 크롬 로비 계정 메뉴로만
         갈아타며 "호스트가 살아있는 계정"을 찾아 스트리밍 직전에서 멈춘다(계정당 20~30초).
         계정 순회(위)와 혼동 금지 — 저건 본컴 런처 교체+재시작이라 20~40분이다. -->
    <button class="cm-btn chip-amber cm-span2" onclick="findHostFromMenu()" title="본PC가 지금 어느 계정으로 켜져 있는지 원격컴 크롬만으로 찾습니다(1~2분). 찾으면 ★스트리밍 직전★ 상태로 세워두고 멈춥니다. 본PC 런처는 건드리지 않습니다.">🔎 본컴 계정 찾기</button>
    <!-- ★[🔄 계정 순회] 제거 (2026-08-23 주인님 지시)★ — 20~40분이 걸리고
         서버 자동순환(rotate)과 역할이 겹친다. 함수 acctTourFromMenu() 는 남는다. -->
  </div>
  <div class="cm-sec">VIEW</div>
  <div class="cm-grid3">
    <button class="cm-btn chip-indigo" onclick="openLogFromMenu()">📋 로그</button>
    <button class="cm-btn chip-sky"    onclick="openInfoFromMenu()">📊 정보</button>
    <button class="cm-btn chip-pink"   onclick="screenshotFromMenu()">📸 스샷</button>
  </div>
  <div class="cm-sec">화면 · 원격</div>
  <!-- ★한 줄 3칸 (2026-08-23 주인님 지시)★ — "화면 내부망원격 파섹웹 이거 보기 안좋아
       줄나눠줘서 … 화면, 원격, 파섹 이렇게 이름 바꾸고 한줄에 나오게해"
       긴 이름은 title 로 내렸다 — 버튼은 짧게, 설명은 마우스를 올리면 나온다. -->
  <div class="cm-grid3">
    <button class="cm-btn chip-emerald" onclick="liveFromMenu()" title="실시간 화면 — 어디서나 됨 (Railway 경유, 960x540 · 3fps)">🖵 화면</button>
    <button class="cm-btn chip-teal" id="cm-lan" onclick="lanFromMenu()" title="내부망 직결 원격 — 원본 해상도 + 마우스/키보드 조작 (같은 내부망에서만)">⚡ 원격</button>
    <button class="cm-btn chip-violet" id="cm-parsec-web" onclick="parsecWebFromMenu()" title="파섹 웹으로 ★본컴★ 보기 — 새 탭으로 열립니다. 탭을 여러 개 열면 여러 대를 동시에 볼 수 있습니다 (설치 불필요, 크롬 전용, H.264)">🌐 파섹</button>
    <!-- ★[🎮 파섹 앱] 제거 (2026-08-23 주인님 지시)★ — 창이 한 번에 하나뿐이라
         여러 대를 동시에 못 본다. 본컴 보기는 [🌐 파섹 웹] 하나로 통일. -->
  </div>
  <!-- ★[🖥 본컴 화면 받기] 제거 (2026-08-23 주인님 지시)★ — [🌐 파섹 웹] 이 같은
       화면을 더 빠르게 보여준다. 함수 bonComViewFromMenu() 와 chrome_view 원격명령은
       그대로 남는다(매크로가 자동화 안에서 쓴다). -->
  <!-- ★[🔄 본컴 계정 전환] 제거(2026-08-16)★ — 위 ACTION 의 [계정 1~4] 가 같은 일을
       ★더 정확하게★ 한다(목표 계정 번호를 알아 이메일 줄 템플릿으로 찾는다).
       이 버튼은 '몇 번째 줄'만 물어봐서 acct_no 가 안 실렸고, 실제로 계정1 을 원하는데
       계정2 로 가는 사고를 냈다(2026-08-16 로그: 대상=계정#1(계정None)). -->
  <div class="cm-sec">UPDATER · 프로세스</div>
  <!-- ★[▶ ■ ✕ ↺] 아이콘 4개 제거 (2026-08-23 주인님 지시)★
       · ↺ 는 위 MACRO 의 [↺ 재시작] 과 ★완전히 같은 함수★ updaterCmd('restart') 였다
       · ▶ ■ 는 MACRO 의 [▶시작] [■정지] 와 역할이 겹쳐 직원이 헷갈렸다
       · ✕ 는 ★업데이터 자체를 끄는★ 버튼이라 잘못 누르면 그 PC 원격제어가 끊긴다
         — 없애는 것이 사고 예방이다
       업데이트 두 줄([↑ 업데이트+재시작] [⬆ 업데이트만])은 그대로 남는다. -->
  <div class="cm-grid2">
    <button class="cm-btn chip-cyan cm-span2"   onclick="updaterCmd('update')">↑ 업데이트+재시작</button>
    <button class="cm-btn chip-purple cm-span2" onclick="updaterCmd('update_only')">⬆ 업데이트만</button>
  </div>
  <button class="cm-danger" onclick="deletePCFromMenu()">🗑 이 PC를 목록에서 삭제</button>
</div>

<!-- 버그 모달 -->
<!-- ★★AI 던전 추천 모달 (2026-08-22)★★ 기본 언어 = 베트남어(직원분들), 한국어 전환 가능 -->
<div id="ai-modal" class="hidden fixed inset-0 bg-black/75 z-50 flex items-center justify-center p-4">
  <div class="bg-gray-900 rounded-2xl shadow-2xl border border-gray-800 w-full max-w-5xl max-h-[92vh] flex flex-col">
    <div class="flex items-center justify-between px-5 py-4 border-b border-gray-800 shrink-0">
      <div class="flex items-center gap-2 flex-wrap">
        <h2 class="font-extrabold text-lg text-fuchsia-300" id="ai-title">🤖 Hầm ngục hôm nay</h2>
        <!-- ★던전 탭 — 상위/하위 통합 (2026-09-09 주인님 지시)★
             원문: "ai 버튼에 상위던전 하위던전 나눠서 나열했잖아 이젠 이름 던전 으로 해서
                    통합시켜서 리스팅해"
             2026-08-23 의 상위(≥280k)/하위(<280k) 두 버튼을 하나('dg')로 합쳤다. 파워 기준선은 안 쓴다. -->
        <button onclick="setAiFilter('dg')" id="ai-f-dg"
                class="text-xs px-2.5 py-1 rounded font-bold bg-fuchsia-700 text-white"></button>
        <!-- ★★사냥 탭 (2026-08-28 주인님 지시)★★
             원문: "AI 버튼 안에 사냥 이라는 탭도 하나 만들고 거기다가 실시간으로
                    아직 사냥 안끝난애들 표시하게끔해놓고 만약 그컴퓨터의 다른계정이
                    사냥중이면 사냥중이라고 표시하게끔도 해줘"
             던전 추천(charTableData=정보수집)과 달리 이 탭은 ★state(실시간 카드)★ 를 본다. -->
        <button onclick="setAiFilter('hunt')" id="ai-f-hunt"
                class="text-xs px-2.5 py-1 rounded font-bold bg-gray-700 text-gray-300"></button>
        <!-- ★★키나 탭 (2026-08-31 주인님 지시)★★
             원문: "사냥 옆에 탭하나 더만들자 키나 라고 만들고, 여기는 구독한거만
                    나타나게하고 하는 PC 랑 서버 창고키나 딱 나오게"
             구독 판정은 subState(문턱 700) 하나만 쓴다 — 탭마다 다른 답이 나오면 안 된다. -->
        <button onclick="setAiFilter('kina')" id="ai-f-kina"
                class="text-xs px-2.5 py-1 rounded font-bold bg-gray-700 text-gray-300"></button>
      </div>
      <div class="flex items-center gap-2">
        <button onclick="setAiLang('vi')" id="ai-lang-vi" class="text-xs px-2 py-1 rounded bg-fuchsia-700 text-white font-bold">🇻🇳 VI</button>
        <button onclick="setAiLang('ko')" id="ai-lang-ko" class="text-xs px-2 py-1 rounded bg-gray-700 text-gray-300 font-bold">🇰🇷 KO</button>
        <button onclick="renderAiPlan()" id="ai-refresh" class="text-xs px-2 py-1 rounded bg-gray-700 hover:bg-gray-600 text-gray-200">↻</button>
        <button onclick="document.getElementById('ai-modal').classList.add('hidden')" class="text-gray-500 hover:text-gray-300 text-2xl leading-none px-1">&times;</button>
      </div>
    </div>
    <!-- ★파워 필터(2026-11-24 주인님)★ — 던전 탭 전용, 화면에서만 거른다(API 무관) -->
    <div class="px-5 py-2 border-b border-gray-800 shrink-0 flex items-center gap-1.5 flex-wrap" id="ai-pw-bar" style="flex-wrap:nowrap;overflow-x:auto"></div>
    <div class="px-5 py-2 border-b border-gray-800 shrink-0 text-xs text-gray-400" id="ai-summary"></div>
    <div class="overflow-y-auto px-5 py-3 grow" id="ai-body"></div>
    <div class="px-5 py-3 border-t border-gray-800 shrink-0 text-[11px] text-gray-500" id="ai-foot"></div>
  </div>
</div>

<div id="bug-modal" class="hidden fixed inset-0 bg-black/70 z-50 flex items-center justify-center p-4">
  <div class="bg-gray-900 rounded-2xl shadow-2xl border border-gray-800 w-full max-w-2xl max-h-[90vh] flex flex-col">
    <div class="flex items-center justify-between px-5 py-4 border-b border-gray-800 shrink-0">
      <h2 class="font-bold text-red-400" id="bug-modal-title">버그 스크린샷</h2>
      <div class="flex items-center gap-2">
        <a id="bug-download-link" href="#" class="text-xs text-gray-400 hover:text-gray-200 px-2 py-1 bg-gray-700 rounded transition-colors">⬇ ZIP</a>
        <button id="bug-clear-btn" class="text-xs text-red-300 hover:text-red-200 px-2 py-1 bg-red-900/50 rounded transition-colors" title="이 PC의 스샷 전부 삭제">🧹 전체삭제</button>
        <button onclick="closeBugsModal()" class="text-gray-500 hover:text-gray-200 text-xl leading-none">✕</button>
      </div>
    </div>
    <div id="bug-list" class="flex-1 overflow-y-auto p-4 space-y-3 scrollbar-thin"></div>
  </div>
</div>

<!-- 실시간 화면 보기 (2026-07-31) — 열려 있는 동안만 프레임이 흐른다 -->
<div id="liveModal" class="hidden fixed inset-0 bg-black/80 z-50 flex items-center justify-center p-4">
  <div class="bg-gray-900 rounded-2xl shadow-2xl border border-gray-800 w-full max-w-4xl flex flex-col">
    <div class="flex items-center justify-between px-5 py-3 border-b border-gray-800 shrink-0">
      <h2 class="font-bold text-emerald-400" id="liveTitle">실시간 화면</h2>
      <div class="flex items-center gap-3">
        <span class="text-[11px] text-gray-500">🔴 클릭 지점 · 창을 닫으면 전송이 멈춥니다</span>
        <button onclick="closeLive()" class="text-gray-500 hover:text-gray-200 text-xl leading-none">✕</button>
      </div>
    </div>
    <div class="relative bg-black">
      <img id="liveShot" class="w-full block" style="aspect-ratio:16/9;object-fit:contain" alt="">
      <canvas id="liveCanvas" class="absolute inset-0 w-full h-full pointer-events-none"></canvas>
    </div>
    <div class="px-5 py-2 border-t border-gray-800 text-xs text-gray-400 font-mono truncate" id="liveStep">—</div>
  </div>
</div>

<!-- 렌탈 관리(킬스위치) — main 계정에서만 버튼이 보인다 (2026-08-06) -->
<div id="rental-modal" class="hidden fixed inset-0 bg-black/80 z-50 flex items-center justify-center p-4">
  <div class="bg-gray-900 rounded-2xl shadow-2xl border border-gray-800 w-full max-w-lg flex flex-col">
    <div class="flex items-center justify-between px-5 py-3 border-b border-gray-800">
      <h2 class="font-bold text-rose-400">🛑 렌탈 계정 관리</h2>
      <button onclick="closeRentalModal()" class="text-gray-500 hover:text-gray-200 text-xl leading-none">✕</button>
    </div>
    <div class="px-5 py-3 text-xs text-gray-400 border-b border-gray-800">
      <b class="text-gray-300">이용 중지</b>를 켜면 그 계정은 <b>즉시</b> 대시보드 로그인이 막히고,
      대여 프로그램은 <b>10분 안에 자동 정지</b>됩니다. 끄면 재설치 없이 자동으로 다시 이용됩니다.
      <span class="text-gray-500">(내 함대 20대는 영향 없음)</span>
    </div>
    <div id="rental-list" class="px-5 py-3 space-y-2 max-h-[50vh] overflow-y-auto text-sm">불러오는 중…</div>
  </div>
</div>

<!-- 계정 세부정보(스프레드) — info.txt 계정N_* 를 PC×계정 표로 (2026-08-16) -->
<div id="acct-modal" class="hidden fixed inset-0 bg-black/80 z-50 flex items-center justify-center p-4">
  <div class="bg-gray-900 rounded-2xl shadow-2xl border border-gray-800 w-full max-w-5xl flex flex-col max-h-[85vh]">
    <div class="flex items-center justify-between px-5 py-3 border-b border-gray-800 shrink-0">
      <h2 class="font-bold text-violet-300">📇 계정 세부정보 <span id="acct-count" class="ml-2 text-xs font-normal text-gray-500"></span></h2>
      <div class="flex items-center gap-2">
        <button onclick="copyAcctTable()" class="text-xs px-3 py-1.5 bg-gray-700 hover:bg-gray-600 text-gray-200 rounded-lg font-semibold transition-colors" title="표 전체를 엑셀에 그대로 붙여넣기">📋 표 전체</button>
        <button onclick="closeAcctModal()" class="text-gray-500 hover:text-gray-200 text-xl leading-none ml-1">✕</button>
      </div>
    </div>
    <div class="px-5 py-2 text-xs text-gray-500 border-b border-gray-800 shrink-0 flex items-center justify-between gap-4">
      <span>각 PC의 <b class="text-gray-400">C:&#92;auto&#92;info.txt</b> 에 적힌 값입니다. 고치려면 그 PC의 info.txt 를 수정하세요.</span>
      <span class="shrink-0 text-violet-400/80">칸을 클릭하면 그 값만 복사됩니다</span>
    </div>
    <div id="acct-table" class="flex-1 overflow-auto text-sm"></div>
  </div>
</div>

<!-- 캐릭터 세부정보 모달 -->
<div id="info-modal" class="hidden fixed inset-0 bg-black/70 z-50 flex justify-end">
  <div class="bg-gray-900 w-full max-w-md h-full flex flex-col border-l border-gray-800 shadow-2xl">
    <div class="flex items-center justify-between px-5 py-4 border-b border-gray-800 shrink-0">
      <h2 class="font-bold text-cyan-400" id="info-modal-title">세부정보</h2>
      <div class="flex items-center gap-2">
        <button id="info-collect-btn" onclick="collectInfo()" class="text-xs px-3 py-1.5 bg-cyan-800/60 hover:bg-cyan-700 text-cyan-200 rounded-lg font-semibold transition-colors">📡 정보수집</button>
        <button onclick="openLogFromInfo()" class="text-xs px-3 py-1.5 bg-gray-700 hover:bg-gray-600 text-gray-300 rounded-lg font-semibold transition-colors">📋 로그</button>
        <button onclick="closeInfoModal()" class="text-gray-500 hover:text-gray-200 text-xl leading-none ml-1">✕</button>
      </div>
    </div>
    <div id="info-content" class="flex-1 overflow-y-auto p-4 scrollbar-thin space-y-4"></div>
    <div class="px-5 py-3 border-t border-gray-800 shrink-0">
      <span id="info-collected-at" class="text-xs text-gray-600">수집 시각: –</span>
    </div>
  </div>
</div>

<!-- 토스트 -->
<div id="toast" class="hidden fixed bottom-6 left-1/2 -translate-x-1/2 bg-gray-800 border border-gray-700 text-gray-200 text-xs font-semibold px-4 py-2 rounded-full shadow-xl z-50 transition-opacity duration-300"></div>
<div id="alert-stack" class="fixed top-4 right-4 z-50 flex flex-col gap-2 pointer-events-auto"></div>
<div id="voice-panel" class="hidden fixed top-14 right-4 z-50 w-72 bg-gray-900/95 border border-gray-700 rounded-xl shadow-2xl p-4 text-xs text-gray-300">
  <div class="flex items-center justify-between mb-3">
    <b class="text-sm text-gray-100">⚙ 설정</b>
    <button onclick="toggleVoicePanel()" class="text-gray-500 hover:text-gray-200">✕</button>
  </div>
  <!-- ★파섹 계정을 맨 위로(2026-08-16)★ — 사용자: "파섹 아이디 비번 넣는거 대시보드에 없잖아".
       실제로는 있었는데 ★'목소리 설정' 패널 맨 아래★ 였다. 파섹 비번을 목소리 설정에서
       찾을 사람은 없다 — 내 배치 실수. 제일 위로 올리고 패널 이름도 '설정'으로 바꾼다. -->
  <div class="mb-4 pb-3 border-b border-gray-700/70">
    <b class="block mb-2 text-gray-200">🔑 파섹 계정 <span class="text-gray-500 font-normal">(전 PC 공용 · 한 번만)</span></b>
    <input id="ps-id" type="text" autocomplete="off" placeholder="파섹 이메일"
           class="w-full bg-gray-800 border border-gray-700 rounded-lg px-2 py-1.5 mb-2 text-gray-200">
    <input id="ps-pw" type="password" autocomplete="new-password" placeholder="파섹 비밀번호"
           class="w-full bg-gray-800 border border-gray-700 rounded-lg px-2 py-1.5 mb-2 text-gray-200">
    <button onclick="saveParsecCreds()" class="w-full py-1.5 rounded-lg bg-indigo-700/80 hover:bg-indigo-600 text-indigo-50 font-semibold">저장</button>
    <p class="mt-2 text-[10px] leading-relaxed text-gray-500">카드 메뉴 <b>[🔄 본컴 계정 전환]</b>이 씁니다. 원격컴 크롬이 본컴 런처에 붙을 때 파섹 로그인 폼이 뜨면 이걸로 자동 입력합니다. 서버에만 저장되고 <b>화면으로 다시 불러오지 않습니다</b>. 명령 이력에도 <code>***</code> 로만 남습니다.</p>
  </div>
  <b class="block mb-2 text-gray-200">🎙 목소리</b>
  <label class="block mb-1 text-gray-400">목소리 (⭐ = 가장 자연스러움)</label>
  <select id="tts-voice" onchange="onVoiceChange()" class="w-full bg-gray-800 border border-gray-700 rounded-lg px-2 py-1.5 mb-3 text-gray-200"></select>
  <label class="block mb-1 text-gray-400">속도 <span class="text-gray-600">느리게 ↔ 빠르게</span></label>
  <input id="tts-rate" type="range" min="-20" max="55" step="5" oninput="onVoiceTune()" class="w-full mb-3">
  <label class="block mb-1 text-gray-400">톤 <span class="text-gray-600">낮게 ↔ 높게</span></label>
  <input id="tts-pitch" type="range" min="-30" max="30" step="2" oninput="onVoiceTune()" class="w-full mb-3">
  <button onclick="previewVoice()" class="w-full py-1.5 rounded-lg bg-emerald-700/80 hover:bg-emerald-600 text-emerald-50 font-semibold">▶ 미리듣기</button>
  <p class="mt-3 text-[10px] leading-relaxed text-gray-500">기본은 <b>서버 사람 목소리</b>입니다. 서버가 음성을 못 만들면 브라우저 내장 음성으로 자동 전환되니 알림 자체는 끊기지 않습니다. 슬라이더를 내릴수록 낮고 느려집니다.</p>
</div>

<script>
// ★★계정 개수 — 여기 하나만 고치면 접미사·칩·메뉴가 전부 따라간다 (2026-08-24 사고 193)★★
//   ★서버 파이썬 쪽 MAX_ACCT / 매크로 lc/config.py 의 MAX_ACCT 와 같은 값이어야 한다★
//   `const` 는 호이스팅돼도 초기화 전엔 못 쓴다(TDZ) → ★스크립트 맨 앞★ 에 둔다.
//   ★MAX_ACCT 는 9 이하★ — 라벨 풀이 9글자다. 10 이면 ACCT_LABELS[9] 가 undefined 라
//   조용히 빈 chrome_label 이 나간다(파이썬은 IndexError 로 터지지만 JS 는 안 터진다).
const MAX_ACCT    = 5;
// ★pin_reset 최소 매크로 버전 — ★정본은 이 한 줄★(서버 _PIN_RESET_MIN_VER 가 이 줄을 파싱한다, 2026-09-26 아이온2 HIGH)★
//   옛 매크로(1.1.1012 = lc a701b11)엔 처리기가 없다 — 사람 명령이라 도는 전환·던전을 끊고(cmd_cancel) 모르는 명령
//   알람+버그스샷까지 낸다. 릴리스 때 아이온2 가 확정·조정한다.
const PIN_RESET_MIN_VER = '1.1.1013';
// 버전 비교 — ★숫자로★(문자열 비교면 '1.1.999' > '1.1.1013'). 못 읽으면 null.
function verTuple(v){
  const m = String(v == null ? '' : v).match(/\d+/g);
  return m ? m.map(Number) : null;
}
function verAtLeast(v, min){
  const a = verTuple(v), b = verTuple(min);
  if (!a || !b) return false;
  for (let i = 0; i < Math.max(a.length, b.length); i++){
    const x = a[i] || 0, y = b[i] || 0;
    if (x !== y) return x > y;
  }
  return true;
}
const ACCT_LABELS = 'abcdefghi'.slice(0, MAX_ACCT);   // 계정번호 n ↔ ACCT_LABELS[n-1]
const ACCT_SUFFIX = ACCT_LABELS.slice(1);             // 카드 pc_id 접미사(계정1 은 없음)
// ★정규식은 리터럴 대신 new RegExp★ — 리터럴 안에 줄바꿈이 섞여 <script> 가 통째로
//   죽은 적이 있다(2026-07-27 대시보드 백지). 문자열 조립이면 그 사고가 안 난다.
const ACCT_SUF_RE  = new RegExp('([' + ACCT_SUFFIX + '])$');       // 'PC-20c' → 'c'
const ACCT_SUF_RE2 = new RegExp('[0-9][' + ACCT_SUFFIX + ']$');    // 숫자 뒤 접미사만
// ★''.includes('') 가 true 라 빈 문자열을 따로 막는다★ — 옛 'bcd'.includes(c) 의 잠복 버그
function isAcctSuf(c){ return !!c && c.length === 1 && ACCT_SUFFIX.includes(c); }
// ★검증용 가짜 PC 판정 한 곳(2026-09-23)★ — 서버 _is_fake_pc 와 같은 규칙. 예전엔 renderCards 는
//   PC-TEST 만, dkSubCount 는 PC-TEST·PC-DEMO 를 따로 빼서 전광판 칸마다 모집단이 달랐다.
const FAKE_PC_BASES = ['PC-TEST', 'PC-DEMO'];
function isFakePc(id){ const s = String(id || '').trim(); return FAKE_PC_BASES.includes(baseId(s).toUpperCase()); }
// 접미사 → 계정번호(2~). 접미사가 아니면 0 → 호출부의 `|| 1` 폴백이 살아난다.
function acctNoOfSuf(c){ return isAcctSuf(c) ? ACCT_SUFFIX.indexOf(c) + 2 : 0; }

// ─── 상태 ────────────────────────────────────────────────────────────────────
let state = {};
let latestVersions = {macro:'', updater:''};
let selectedPcs = new Set();
// ★은퇴 목록(2026-09-22)★ — 서버 RETIRED_PCS 를 그대로 받는다. pc_status 행은 지워도
//   형제 카드(계정1)가 여전히 acct_ids 카탈로그를 보고해서, 이게 없으면 buildStack 이
//   "접속한 적 없는 계정" 자리에 회색 탭을 계속 그린다 — 그 탭을 여기서 거른다.
let RETIRED = new Set();
let logModalPc = null;
let logModalSrc = 'both';   // 'both' | 'macro' | 'upd' — 로그 모달이 지금 보고 있는 출처
let menuPcId = null;

// ★XSS 방어(2026-07-27 보안감사): 매크로가 보낸 값(PC이름/캐릭명/에러/맵/파일명)이
// innerHTML로 그대로 들어가고 있었다. API키를 가진 자(유출키·렌탈 고객)가 악성 문자열을
// 보고에 실어 보내면 대시보드를 여는 순간 실행되어 세션이 탈취된다(무클릭 저장형 XSS).
function esc(v){ return String(v==null?'':v).replace(/[&<>"'`=\/]/g, c => ({
  '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;','`':'&#96;','=':'&#61;','/':'&#47;'}[c])); }
function escAttr(v){ return esc(v); }
// ═══════════════════════════════════════════════════════════════════════════
// ★★사고 308-b (2026-08-28 주인님) — 「내가 눌렀는지」가 카드에 안 보인다★★
//   주인님 원문: "내가 만약에 시작을 눌럿는데 대시보드 카드는 이제 막 준비하고 시작은
//                하는데 카드를 보면 ★대기★ 라고 떠잇거든. 그래서 내가 실수로
//                '어? 내가 안눌럿나?' 이러면서 ★또 누르는 경우★ 가 있었거든.
//                그래서 뭐가 진행이 되면 ★어떤 상태인지 표기★ 되면 좋을거같은데"
//
// ★왜 안 보였나 (2026-08-28 실측)★
//   ① 카드의 상태 글자는 100% 매크로가 보고한 status 파생이다(STATUS_CFG → buildCard).
//      ★명령 큐를 카드 렌더가 한 번도 안 본다.★
//   ② 같은 날 낮에 넣은 낙관적 표시는 setCardOnly 안의 showToast 한 줄뿐이었고,
//      그건 카드가 아니라 ★화면 하단 토스트★ 다 — 다음 토스트가 0.3초 만에 덮고
//      2.5초면 사라지며, 여러 대에 보내면 마지막 하나만 남는다.
//   ③ status 가 실제로 바뀌기까지 수십 초~3분 걸린다. start 는 매크로가
//      _ensure_char_select_screen(timeout 60 · hard_cap 90) + 슬롯 진입을 다 지나야
//      report_status("hunting") 을 부르고, 보고 하트비트가 30초, 렌더 디바운스가 700ms 다.
//      ★그 구간 내내 카드는 정직하게 「대기」다.★ 그게 주인님이 또 누르시는 창이다.
//
// ★어디에 두나 — ★state 바깥★★
//   WS 가 msg.type==='state' 마다 `state={}` 로 통째로 갈아엎는다(함대 24대 × 30초
//   하트비트 = 1~2초에 한 번). state 에 얹은 표식은 그 즉시 소멸한다.
//   키는 ★물리 PC(base)★ 다 — 매크로는 물리 PC 당 한 대뿐이고, set_account 는
//   카드 pc_id 자체를 바꾸므로(PC-20b→PC-20c) pc_id 키는 미아가 된다.
//
// ★★해제 조건 — 유령 표시를 막는 5겹. 이 표가 곧 명세다★★
//   ┌─ ①효과 관측 : 누를 때 찍어둔 st0/acct0 와 ★달라졌고★ 기대값에 들어오면 즉시 제거
//   │                (CMD_TRACK.exp = 기대 status · CMD_TRACK.acct = 계정번호 변화)
//   │                → pendStep() 앞부분. WS state 가 올 때마다 pendSweep 이 돌린다.
//   ├─ ②ack       : 서버 cmd_history 의 acked → ⏳ 를 📨 로 ★올린다.★
//   │                ★ack 은 '받았다' 이지 '끝났다' 가 아니다★ 이므로 기대값이 있는
//   │                명령은 여기서 안 지운다. 기대값이 없는 명령만 4초 뒤 제거.
//   │                → pendFromHistory() (WS cmd_history / loadCmdHistory 공통 싱크)
//   ├─ ③서버 종결 : cmd_history 의 expired/cancelled → ⛔ 로 바꿔 ★남긴다★
//   │                (조용히 지우면 "됐나?" 가 다시 시작된다)
//   ├─ ④시간 초과 : 명령별 ttl(기본 90초 · start 3분 · 계정전환 7분) 넘으면 ⚠ 로 바꾸고
//   │                5분 뒤 자동 제거. 절대 상한은 서버 큐 만료 900초(COMMAND_MAX_AGE_SEC).
//   └─ ⑤사람      : ⚠/⛔ 막대를 클릭하면 지운다(pendDismiss). 진행 중인 것은 안 지운다.
//   그리고 새로고침·서버 재시작(checkServerBoot → location.reload)이면 이 맵은
//   메모리라 통째로 사라진다. ★사라져도 카드는 그대로 그려진다★ —
//   pendBar/pendChip 이 빈 문자열을 돌려줄 뿐이다(카드 구조를 안 건드린다).
// ═══════════════════════════════════════════════════════════════════════════
const PEND_TTL_DEFAULT = 90000;    // 기대 신호가 없는 명령의 기본 상한
const PEND_WARN_KEEP   = 300000;   // ⚠/⛔ 를 화면에 남겨두는 시간(그 뒤 자동 제거)
const PEND_HARD_MAX    = 900000;   // 서버 큐 만료(COMMAND_MAX_AGE_SEC=900)를 넘겨 우기지 않는다
// exp  = 이 status 가 되면 '진짜 시작됐다' (매크로 report_status 실측 기준)
// acct = status 가 아니라 ★계정번호 변화★ 로만 확인되는 명령(set_account 는 status 를 안 바꾼다)
// ttl  = 이 시간을 넘기면 ⚠. start 3분은 _ensure_char_select_screen(60+90초) 실측에서 나왔다.
const CMD_TRACK = {
  start:           {t:'▶ 사냥 시작',      ttl:180000, exp:['hunting','moving','selling','subquest','dungeon','nightmare','awakening','corridor','surface','abyss']},
  stop:            {t:'■ 정지',           ttl: 90000, exp:['idle','paused']},
  exit:            {t:'✕ 매크로 종료',    ttl:120000, exp:['offline']},
  restart:         {t:'♻ 매크로 재시작',  ttl:180000, exp:['offline']},
  go_home:         {t:'⌂ 귀환',           ttl:120000, exp:['moving','idle']},
  sell:            {t:'💰 판매',          ttl:180000, exp:['selling']},
  sell_all:        {t:'💰 전체 판매',     ttl:180000, exp:['selling']},
  prepare:         {t:'🧰 준비',          ttl:180000, exp:['selling','moving']},
  settle:          {t:'🧾 정산',          ttl:180000, exp:['selling','moving']},
  collect_info:    {t:'📋 정보수집',      ttl:180000, exp:['collecting']},
  switch_char:     {t:'🔀 캐릭 전환',     ttl:180000, exp:['switching']},
  daily_dungeon:   {t:'🏰 일일던전',      ttl:180000, exp:['dungeon']},
  kibel:           {t:'🏰 키벨',          ttl:180000, exp:['dungeon']},
  nightmare:       {t:'😈 악몽',          ttl:180000, exp:['nightmare','nightmare_wait']},
  awakening:       {t:'⚔ 각성전',         ttl:180000, exp:['awakening','awakening_wait']},
  corridor:        {t:'🌀 회랑',          ttl:180000, exp:['corridor']},
  surface:         {t:'🏔 표층',          ttl:600000, exp:['surface','abyss','idle','hunting','corridor','paused']},   // 사고 574 · #208 새 매크로는 `surface` 를 보낸다 — 옛 판 어휘(abyss…)도 그대로 받는다
  abyss:           {t:'🌌 어비스',        ttl:180000, exp:['abyss']},
  // ★사고 392★ 순회의 전환 구간은 이제 acct_switching 을 보고한다 — 안 넣으면
  //   전환 중인데 「기대 상태 미도달」로 보인다(캐릭 전환과 라벨을 갈랐기 때문).
  acct_tour:       {t:'🔁 전 계정 순회',  ttl:300000, exp:['collecting','switching','acct_switching']},
  set_account:     {t:'🪪 카드 계정 변경', ttl:300000, acct:true},
  switch_launcher: {t:'🔄 계정 전환(본컴+원격컴)', ttl:420000, acct:true},
  switch_account:  {t:'🔄 계정 전환(원격컴)',      ttl:300000, acct:true},
  find_host:       {t:'🔎 본컴 찾기',     ttl:180000},
  chrome_cdp:      {t:'🌐 크롬 재발사',   ttl:180000},
  chrome_view:     {t:'🖥 화면 보기',     ttl: 60000},
  kill_game:       {t:'⛔ 게임 강제종료', ttl:180000},
  plrow_shot:      {t:'📸 계정줄 수집',   ttl:120000},
  reset_progress:  {t:'↺ 진행도 초기화',  ttl: 60000},
  forget_char_info:{t:'🧹 캐릭 캐시 잊기', ttl: 60000},   // 2026-12-02 매크로 lc 1f35e70 — 로컬 char_info*.json 을 .forgot-<시각> 으로 ★이름만 바꾼다(지우지 않음)★. 되돌리기 = 그 PC 에서 .forgot 이름 복구
};
// ★칩을 안 띄우는 명령★ — 라이브 화면·로그 요청처럼 사람이 결과를 즉시 눈으로 보는 것들.
//   여기에까지 칩을 띄우면 라이브를 켤 때마다 카드가 깜빡여 ★진짜 신호를 가린다.★
const CMD_SILENT = ['live_on','live_off','get_logs','request_logs','set_slot_filter',
                    'captcha_code','set_info','stop_tour','stop_nightmare','stop_corridor','stop_surface','netprobe',
                    // ★pin_reset(2026-09-26 PIN 3차)★ — 칩을 띄우면 물리 PC 당 한 칸인 pendingCmds 에서 ★막혀 있던 전환의 칩을
                    //   덮어★ 전환 실패 ⚠ 가 사라진다(반증 3). 결과는 토스트·로그·텔레그램으로. ★팜뷰 명령표에서는 뺀다★(_FV_EXCLUDED_CMDS).
                    'pin_reset'];

let pendingCmds = {};   // base(물리 PC) → 진행 표시 1건. 같은 PC 에 새 명령이 오면 ★덮어쓴다★
                        //   (누적하면 영영 안 지워진다 — 그 PC 의 매크로는 어차피 한 대뿐이다)
let _pendDupMemo = {cmd:'', at:0, yes:false};   // 일괄 전송(Promise.all) 때 confirm 을 1회로

// ★업데이트/재시작 결과만(2026-09-22, 주인님 지시)★ — pendingCmds 는 건드리지 않는다
//   (범위가 넓고 손대면 회귀 위험). ★기준은 버전★ — updater.version 이 바뀌면 ✓,
//   3분 안 안 바뀌면 ✗. 설명 문구는 카드에 안 띄운다(hover title 만).
// ★★B-CQ8 (2026-09-23) 증거가 없으면 ✗ 가 아니라 ?★★ — 예전엔 _updater_version 하나로만 봤다.
//   그런데 restart 와 「매크로만 바뀐 update」 는 업데이터 버전을 ★안 바꾼다★ → 멀쩡히 된 것이
//   3분 뒤 전부 ✗ 였다. 이제 증거 두 가지:
//     ① 버전 — macro_version 또는 _updater_version 이 바뀜(update 의 ✓)
//     ② 재기동 — uptime_hours(매크로 프로세스 시작부터, config._report_start_time)가 ★줄어듦★
//        (restart 의 ✓ · 이미 최신이던 update 의 ✓). 0.01h 반올림이라 0.02h 넘게 줄어야 인정.
//   ✗ 는 ★반대 증거★ 가 있을 때만: 3분 동안 uptime 이 끊김 없이 늘었다(=안 껐다) 또는
//   재기동은 됐는데 최신이 아닌 버전 그대로(update). 둘 다 없으면 '?'(판정 불가).
let UPD_RESULT = {};   // base → {cmd, before, beforeMacro, beforeUp, deadline, result: null|'ok'|'fail'|'unknown'}
function updResultStart(base, beforeVer, command){
  const p = state[base]||{};
  const up = (typeof p.uptime_hours === 'number') ? p.uptime_hours : null;
  UPD_RESULT[base] = {cmd: command||'update', before: beforeVer||'', beforeMacro: p.macro_version||'',
                      beforeUp: up, deadline: Date.now()+180000, result: null};
}
function updResultSweep(){
  let changed = false;
  Object.keys(UPD_RESULT).forEach(b=>{
    const e = UPD_RESULT[b];
    if (e.result) return;   // 이미 확정된 건 재판정 안 한다(다음 시도가 덮어씀)
    const p = state[b]||{};
    const curU = p._updater_version || '';
    const curM = p.macro_version || '';
    const verChanged = (curU && curU !== e.before) || (curM && e.beforeMacro && curM !== e.beforeMacro);
    const up = (typeof p.uptime_hours === 'number') ? p.uptime_hours : null;
    const hasUp = (up !== null && e.beforeUp !== null);
    const rebooted = hasUp && up < e.beforeUp - 0.02;
    const kept = hasUp && up > e.beforeUp + 0.02;          // 안 끊기고 계속 늘었다 = 재기동 없음
    const lm = (typeof latestVersions === 'object' && latestVersions) ? (latestVersions.macro || '') : '';
    const atLatest = !!(lm && curM && curM === lm);
    const done = Date.now() >= e.deadline;
    let r = null;
    if (e.cmd === 'restart') {
      if (rebooted) r = 'ok';
      else if (done) r = kept ? 'fail' : 'unknown';
    } else {
      if (verChanged || (rebooted && atLatest)) r = 'ok';
      else if (done) r = (kept || rebooted) ? 'fail' : 'unknown';
    }
    if (r) { e.result = r; changed = true; }
  });
  return changed;
}

// ★빠른 재렌더★ — 기존 scheduleRender 는 700ms 디바운스(WS 폭주용)라 버튼을 누른
//   사람에게는 늦다. 사람 클릭 경로만 80ms 로 따로 판다(둘이 겹쳐도 렌더가 두 번일 뿐 무해).
let _renderTimerFast=null;
function scheduleRenderNow(){ if(_renderTimerFast) return;
  _renderTimerFast=setTimeout(()=>{_renderTimerFast=null; try{renderCards();}catch(e){}},80); }

function pendSecs(e){ return Math.max(0, Math.round((Date.now()-e.at)/1000)); }
// 그 명령을 실제로 받은 ★카드★ 의 status. liveCardOf 는 온라인 카드만 돌려주므로
// exit/restart 처럼 offline 을 기대하는 명령에는 못 쓴다.
function pendStatusOf(e){ const p = state[e.pcId]; return p ? (p.status||'offline') : 'offline'; }

// ★★적대검증 치명2 — 일괄 전송 중에는 「또 누르기」를 묻지 않는다★★
//   키가 ★물리 PC(base)★ 인데 bulkCmd/selCmd/rotCmd 는 ★카드★ 단위로 돈다.
//   다계정 PC 는 카드가 2~5장이고, 뒷카드(other_account)는 사고 307 리다이렉트로
//   전부 같은 live 카드로 접힌다 → 두 번째 카드부터 pendingCmds[base] 가 이미 있어
//   confirm 이 뜬다. ★주인님은 한 번 눌렀는데 「0초 전에 이미 보냈습니다」★
//   그리고 「아니오」면 나머지가 조용히 드롭되는데 토스트는 「전체 N대」라고 말한다(§A2).
//   → 사람이 일괄을 ★의도적으로★ 누른 것이므로 그 안에서는 되묻지 않는다.
//     (일괄 자체의 확인창은 selCmd/rotCmd 가 이미 따로 갖고 있다)
let _bulkDepth = 0;
async function withBulk(fn){
  _bulkDepth++;
  try { return await fn(); } finally { _bulkDepth--; }
}

function pendRegister(pcId, command, args){
  if (CMD_SILENT.indexOf(command) >= 0) return null;
  const base = baseId(pcId);
  const spec = CMD_TRACK[command] || {};
  const st0  = ((state[pcId]||{}).status) || '';
  let exp = spec.exp || null;
  // ★이미 그 상태면 status 로는 못 가른다★ — '바뀌었을 때만' 인정해야 하는데
  //   처음부터 기대값이면 조건이 항상 참이라 ★누르자마자 거짓 성공★ 이 된다.
  //   → 기대값을 버리고 ack 해제로 정직하게 강등한다(그러면 ②·④ 가 받는다).
  if (exp && exp.indexOf(st0) >= 0) exp = null;
  // ★★적대검증 높음3 — 계정번호 변화로 못 재는 판이 둘 있다★★
  //   (a) ★같은 계정으로 강제 재정렬★ — 주인님이 2026-08-23 에 지시하신 기능이다
  //       ("현재 계정 버튼도 누를 수 있게 둔다 … 어긋난 짝을 맞춥니다").
  //       계정1 카드에서 [계정 1] 을 누르면 전환이 성공해도 번호는 1 그대로라
  //       `cur !== acct0` 가 영영 거짓 → ttl 420초 뒤 ★성공한 전환에 ⚠ 「응답 없음」★.
  //       그러면 주인님이 또 누르신다 = 308-b 가 막으려던 행동을 새로 만든다.
  //   (b) 온라인 카드가 없으면 currentAcctNum 이 0 을 준다 → 조건이 영영 거짓.
  //   → 둘 다 ★계정 기대값을 버리고★ ack+ttl 로 정직하게 강등한다.
  let _wantAcct = !!spec.acct;
  let _a0 = _wantAcct ? currentAcctNum(base) : 0;
  if (_wantAcct) {
    let _tgt = 0;
    try {
      const _v = args && (args.acct || args.account || args.acct_no || args.n);
      _tgt = parseInt(_v, 10) || 0;
    } catch (err) { _tgt = 0; }
    if (!_a0 || (_tgt && _tgt === _a0)) { _wantAcct = false; _a0 = 0; }
  }
  const e = {base:base, pcId:pcId, cmd:command, label:(spec.t||command),
             at:Date.now(), ttl:(spec.ttl||PEND_TTL_DEFAULT),
             exp:exp, acct:_wantAcct, acct0:_a0,
             st0:st0, id:null, idResolved:false, phase:'sent', icon:'⏳', note:'', clearAt:0};
  pendingCmds[base] = e;
  return e;
}

// 한 건을 한 칸 전진시킨다. ★화면에 보이는 변화가 있으면 true★ (호출부가 재렌더한다)
function pendStep(e){
  if (!e) return false;
  const age = Date.now() - e.at;
  // ══════════════════════════════════════════════════════════════════
  // ★★2026-09-08 주인님 — 「사냥시작 4분 52초째 응답없음, 이미 사냥은 하고있어」★★
  //   ★효과 관측(①)을 warn 이어도 계속 본다.★
  //   옛 코드는 warn 분기가 ★맨 앞에서 return★ 이라, 한 번 ⚠ 가 되면 그 뒤에
  //   실제로 사냥이 시작돼도 ★다시 안 봤다.★ 그런데 start 의 ttl 이 ★정확히 180초★
  //   인데 확인창 문구조차 「사냥 중으로 바뀌는 데 ★최대 3분★ 걸립니다」 라고 적어놨다 —
  //   ★3분을 넘기는 판은 정상인데도 반드시 ⚠ 로 남는다.★ 그리고 warn 은
  //   PEND_WARN_KEEP(5분) 을 더 버틴다 = ★도는 PC 에 「응답없음」이 최대 8분.★
  //   사람이 새로고침으로 지우는 수밖에 없었다(pendingCmds 는 브라우저 안에만 있다).
  //   ★효과가 왔으면 warn 이든 아니든 지운다★ — 그게 이 표시의 원래 뜻이다.
  // ══════════════════════════════════════════════════════════════════
  if (e.acct) {                                                // ①-a 계정번호가 실제로 바뀜
    const cur = currentAcctNum(e.base);
    if (cur && e.acct0 && cur !== e.acct0) { delete pendingCmds[e.base]; return true; }
  }
  if (e.phase === 'warn') {                                    // ⑤ ⚠/⛔ 는 잠깐 남기고 치운다
    if (e.exp) {                                               // ★warn 이어도 ①-b 를 본다★
      const stW = pendStatusOf(e);
      if (stW !== e.st0 && e.exp.indexOf(stW) >= 0) { delete pendingCmds[e.base]; return true; }
    }
    if (age > e.ttl + PEND_WARN_KEEP || age > PEND_HARD_MAX) { delete pendingCmds[e.base]; return true; }
    return false;
  }
  if (e.exp) {                                                 // ①-b status 가 실제로 바뀜
    // ★★적대검증 높음4 — 명령과 ★무관한★ 상태 전이가 표시를 지웠다★★
    //   start 의 기대값이 온라인 상태 9종이라, 매크로가 자기 사정으로 selling 이 되면
    //   (사고 234 자동재개 · 판매 루틴 · 순환) 우리 명령을 안 받았는데도 즉시 지워졌다.
    //   = 「눌렀나?」 창이 그대로 복구된다.
    //   ★ack 을 받았으면 그건 우리 명령이 확실하다★ → 바로 인정.
    //   ★ack 을 못 받았어도 5초는 기다린다★ — 누르자마자 뜬 낡은 상태로 지우지 않게.
    //   ※정직하게: ack 이 안 오는 판에서는 여전히 무관한 전이로 지워질 수 있다.
    //     그건 ★예전 상태(표시 없음)로 돌아가는 것★ 이라 새 소음은 아니다.
    //     반대로 ack 을 강제하면 ack 을 놓칠 때마다 ⚠ 가 떠서 더 나쁘다 — 그래서 안 했다.
    const st = pendStatusOf(e);
    if (st !== e.st0 && e.exp.indexOf(st) >= 0
        && (e.phase === 'ack' || age >= 5000)) {
      delete pendingCmds[e.base]; return true;
    }
  }
  if (e.phase === 'ack' && !e.exp && !e.acct) {                 // ② 기대 신호가 없는 명령만 ack 로 종료
    if (!e.clearAt) e.clearAt = Date.now() + 4000;              //    사람이 읽을 4초는 남긴다
    if (Date.now() >= e.clearAt) { delete pendingCmds[e.base]; return true; }
    return false;
  }
  if (age > e.ttl) {                                           // ④ 시간 초과 — 조용히 안 지운다
    e.phase = 'warn'; e.icon = '⚠';
    e.note = '응답 없음 — 맨 아래 「최근 명령 내역」 확인';
    return true;
  }
  return false;
}
function pendSweep(){
  let changed = false;
  Object.keys(pendingCmds).forEach(k => { if (pendStep(pendingCmds[k])) changed = true; });
  return changed;
}
// ②③ 서버 명령 이력에서 ack/만료/취소를 읽어 반영한다. cmd_history 는 WS 로 실시간으로 온다.
function pendFromHistory(cmds){
  let changed = false;
  (cmds||[]).forEach(c => {
    const b = baseId(String(c.pc_id||''));
    const e = pendingCmds[b];
    // ★warn 이어도 계속 본다 (2026-09-11)★ — 한 번 ⚠ 가 되면 그 뒤 서버가 보내는
    //   acked/expired/cancelled 를 영영 안 보던 자리다. pendStep 은 2026-09-08 에
    //   같은 이유로 고쳤는데 ★이 함수는 안 고쳤다★(같은 부류를 옆에 남겨둠).
    if (!e) return;
    // id 로 맞춘다. 서버 응답 json 을 못 읽었을 때만 (pc_id + command) 로 폴백한다.
    // ★idResolved 를 기다린다★ — 서버는 명령을 넣자마자 cmd_history 를 브로드캐스트하는데
    //   (main.py /command 의 _push_cmd_history), 그때 우리는 아직 fetch 응답을 못 읽어
    //   id 가 없다. 그 틈에 폴백을 쓰면 ★같은 PC·같은 명령의 옛 acked 줄★ 을 지금 것으로
    //   오인해 표시가 먼저 지워진다. 폴백은 'id 를 끝내 못 받았다' 가 확정된 뒤에만 쓴다.
    const same = (e.id != null && c.id === e.id) ||
                 (e.idResolved && e.id == null && String(c.command) === e.cmd && String(c.pc_id) === e.pcId);
    if (!same) return;
    if (c.status === 'acked') {
      if (e.phase !== 'ack') { e.phase = 'ack'; e.icon = '📨'; changed = true; }
    } else if (c.status === 'expired' || c.status === 'cancelled') {
      e.phase = 'warn'; e.icon = '⛔';
      e.note = (c.status === 'cancelled') ? '명령이 취소됐습니다'
                                          : '명령이 만료됐습니다 — 매크로가 안 가져갔습니다';
      changed = true;
    }
  });
  return changed;
}
function pendBarText(e){
  const s = pendSecs(e);
  const t = (s < 60) ? (s + '초째') : (Math.floor(s/60) + '분 ' + (s%60) + '초째');
  const tail = e.note ? e.note
             : (e.phase === 'ack' ? '매크로가 받았습니다 — 실행을 기다립니다'
                                  : '매크로 응답을 기다리는 중');
  return e.icon + ' ' + e.label + ' — ' + t + ' · ' + tail;
}
function pendChipText(e){ return e.icon + ' ' + pendSecs(e) + '초'; }
// ★B-CQ9 (2026-09-24 #114)★ 칩·막대 글자에는 ★매초 바뀌는 경과 초★ 가 들어 있어 대기 중인 카드는 렌더마다
//   HTML 이 달라 reconcileGrid 가 통째로 갈아 끼웠다(열린 메뉴·호버·선택이 매번 날아감). 글자는 data-pt 칸으로
//   표시하고 _rkNorm 이 그 글자를 비교에서 뺀다 — 초는 pendTick 이 제자리 textContent 로 갈아 끼운다.
//   초를 뺀 나머지(아이콘·명령·단계·사유)는 이 키로 속성에 남겨 ★바뀌면 여전히 새로 그린다★.
function pendKey(e){ return [e.icon, e.label, e.phase, e.note || ''].join('|'); }
// ★상태 글자 바로 옆★ 칩 (rotChip 과 같은 슬롯) — 「대기」 옆에 붙어 눈이 같이 본다
function pendChip(pc){
  const e = pendingCmds[baseId(pc.pc_id||'')];
  if (!e) return '';
  const c = e.phase === 'warn' ? 'bg-red-800/85 text-red-100 border-red-500'
          : (e.phase === 'ack' ? 'bg-sky-800/85 text-sky-100 border-sky-400 pulse'
                               : 'bg-amber-600/90 text-amber-50 border-amber-300 pulse');
  return `<span id="pcmd-chip-${escAttr(e.base)}" class="ml-1.5 shrink-0 px-1.5 py-0.5 rounded border text-xs font-bold leading-none ${c}"
                title="${escAttr(e.label)}" data-pt="${escAttr(pendKey(e))}">${esc(pendChipText(e))}</span>`;
}
// ★상태 줄 바로 밑 가로 막대★ — 칩은 좁아서 명령 이름이 안 들어간다.
//   주인님 요구("명령 이름 + 보낸 지 몇 초")를 실제로 채우는 건 이쪽이다.
function pendBar(pc){
  const e = pendingCmds[baseId(pc.pc_id||'')];
  if (!e) return '';
  const c = e.phase === 'warn' ? 'bg-red-900/55 border-red-600 text-red-200'
          : (e.phase === 'ack' ? 'bg-sky-900/60 border-sky-500 text-sky-100'
                               : 'bg-amber-900/60 border-amber-500 text-amber-100 pulse');
  const tip = e.phase === 'warn'
    ? '클릭하면 이 표시를 지웁니다'
    : '이 표시는 ①매크로 상태가 실제로 바뀌거나 ②명령이 만료·취소되거나 ③시간이 지나면 자동으로 사라집니다';
  return `<div id="pcmd-bar-${escAttr(e.base)}" data-base="${escAttr(e.base)}"
      onclick="event.stopPropagation();pendDismiss(this.dataset.base)" title="${escAttr(tip)}"
      class="mb-2 px-2 py-1 rounded border text-xs font-bold leading-tight truncate ${c}" data-pt="${escAttr(pendKey(e))}">${esc(pendBarText(e))}</div>`;
}
// ⑤ 사람이 치운다 — ★진행 중인 것은 안 지운다★(그건 ①~④ 가 할 일이다)
function pendDismiss(base){
  const e = pendingCmds[base];
  if (e && e.phase === 'warn') { delete pendingCmds[base]; scheduleRenderNow(); }
}
// 1초마다: 상태를 한 칸 전진시키고, 변화가 없으면 ★경과 초만 제자리에서 갈아 끼운다.★
//   (초당 카드 전체 innerHTML 재구축은 낭비다. textContent 라 XSS 여지도 없다)
function pendTick(){
  const keys = Object.keys(pendingCmds);
  if (!keys.length) return;
  if (pendSweep()) { scheduleRenderNow(); return; }
  keys.forEach(k => {
    const e = pendingCmds[k]; if (!e) return;
    const bar  = document.getElementById('pcmd-bar-'  + e.base);  if (bar)  bar.textContent  = pendBarText(e);
    const chip = document.getElementById('pcmd-chip-' + e.base);  if (chip) chip.textContent = pendChipText(e);
  });
}
setInterval(pendTick, 1000);
   // esc가 따옴표까지 막으므로 속성값에 그대로 안전

const STATUS_CFG = {
  hunting:      {label:'사냥 중', vi:'Đang săn',   bg:'bg-green-500/20',  border:'border-green-700',  badge:'bg-green-500',  text:'text-green-400',  online:true},
  selling:      {label:'판매 중', vi:'Đang bán',   bg:'bg-blue-500/20',   border:'border-blue-700',   badge:'bg-blue-500',   text:'text-blue-400',   online:true},
  abyss:        {label:'어비스', vi:'Abyss',   bg:'bg-fuchsia-500/20', border:'border-fuchsia-700', badge:'bg-fuchsia-500', text:'text-fuchsia-400', online:true},
  moving:       {label:'사냥 중', vi:'Đang săn',   bg:'bg-green-500/20',  border:'border-green-700',  badge:'bg-green-500',  text:'text-green-400',  online:true},
  switching:    {label:'캐릭 전환', vi:'Đổi nhân vật', bg:'bg-purple-500/20', border:'border-purple-700', badge:'bg-purple-400', text:'text-purple-400', online:true},
  // ★★사고 392 — ★계정전환 중인데 카드가 「대기」였다★★ (주인님 2026-09-01)
  //   원문: 「계정전환하고 있는데 그냥 대기라고 뜨니까 내가 뭐하는지 알수없다는거야」
  //   ★위 `switching` 은 캐릭(슬롯) 전환이다★ — 계정전환은 본컴 런처까지 갈아끼우는
  //   3~5분짜리 다른 일이라 라벨을 가른다. 옆에 switchStepChip 이 몇 단계인지 붙는다.
  acct_switching:{label:'계정 전환', vi:'Đổi tài khoản', bg:'bg-purple-500/20', border:'border-purple-700', badge:'bg-purple-400', text:'text-purple-300', online:true},
  connecting:   {label:'접속 중', vi:'Đang kết nối',   bg:'bg-orange-500/20', border:'border-orange-700', badge:'bg-orange-400', text:'text-orange-300', online:true},   // ★사고 489★ 스트림 붙이는 1~2분 — 「가만히 있네」가 아니라 하는 중
  reconnecting: {label:'재연결 중', vi:'Đang kết nối lại', bg:'bg-orange-500/20', border:'border-orange-700', badge:'bg-orange-400', text:'text-orange-400', online:true},
  captcha:      {label:'캡차', vi:'Captcha',      bg:'bg-pink-500/20',   border:'border-pink-700',   badge:'bg-pink-500',   text:'text-pink-400',   online:true},
  dead:         {label:'사망', vi:'Đã chết',      bg:'bg-red-500/20',    border:'border-red-700',    badge:'bg-red-500',    text:'text-red-400',    online:true},
  idle:         {label:'대기', vi:'Chờ',      bg:'bg-gray-700/20',   border:'border-gray-600',   badge:'bg-gray-500',   text:'text-gray-400',   online:true},
  subquest:     {label:'서브퀘', vi:'Nhiệm vụ phụ',   bg:'bg-lime-500/20',   border:'border-lime-700',   badge:'bg-lime-500',   text:'text-lime-400',   online:true},
  dungeon:      {label:'던전', vi:'Hầm ngục',    bg:'bg-purple-500/20', border:'border-purple-700', badge:'bg-purple-500', text:'text-purple-400', online:true},
  nightmare:    {label:'악몽', vi:'Ác mộng',    bg:'bg-pink-500/20',   border:'border-pink-700',   badge:'bg-pink-500',   text:'text-pink-400',   online:true},
  awakening:    {label:'각성전', vi:'Trận thức tỉnh',  bg:'bg-indigo-500/20', border:'border-indigo-700', badge:'bg-indigo-500', text:'text-indigo-400', online:true},
  awakening_wait:{label:'각성전 대기', vi:'Chờ trận thức tỉnh', bg:'bg-red-500/20', border:'border-red-700', badge:'bg-red-500', text:'text-red-400', online:true},
  nightmare_wait:{label:'악몽전 대기', vi:'Chờ trận ác mộng', bg:'bg-red-500/20', border:'border-red-700', badge:'bg-red-500', text:'text-red-400', online:true},
  corridor:     {label:'회랑', vi:'Hành lang',    bg:'bg-blue-500/20',   border:'border-blue-700',   badge:'bg-blue-500',   text:'text-blue-400',   online:true},
  // ★#208 (2026-09-25 주인님)★ 「표층 중인데 카드가 대기」 — 매크로가 표층 세션 중 `surface` 를 보낸다(회랑과 같은 방식).
  //   여기 없으면 STATUS_CFG[st]||offline 로 빨간 오프라인이 된다. 모양은 회랑과 같게(주인님 지시).
  surface:      {label:'표층 진입중', vi:'Vào tầng mặt', bg:'bg-blue-500/20', border:'border-blue-700', badge:'bg-blue-500', text:'text-blue-400', online:true},
  // ★매크로는 이 상태를 보내는데 대시보드가 몰랐다 (2026-08-28 하네스가 잡음)★
  //   lc/sealed_dungeon.py:49 report_status("sealed_dungeon") — 여기 없으면
  //   STATUS_CFG[st]||STATUS_CFG.offline 로 떨어져 ★봉인던전 도는 PC 가 빨간 오프라인★ 으로 보인다.
  sealed_dungeon:{label:'봉인던전', vi:'Hầm ngục phong ấn', bg:'bg-violet-500/20', border:'border-violet-700', badge:'bg-violet-500', text:'text-violet-400', online:true},
  // ★사고 393★ `wardrobe.py:39 report_status("wardrobe")` — sealed_dungeon 과 같은 부류.
  //   여기 없으면 옷장 합성 도는 PC 가 ★빨간 오프라인★ 으로 보인다. 게이트 18 이 잡았다.
  wardrobe:     {label:'옷장 합성', vi:'Ghép tủ đồ', bg:'bg-teal-500/20', border:'border-teal-700', badge:'bg-teal-500', text:'text-teal-400', online:true},
  collecting:   {label:'정보수집', vi:'Thu thập thông tin', bg:'bg-cyan-500/20',   border:'border-cyan-700',   badge:'bg-cyan-500',   text:'text-cyan-400',   online:true},
  paused:       {label:'일시정지', vi:'Tạm dừng', bg:'bg-amber-500/20',  border:'border-amber-700',  badge:'bg-amber-500',  text:'text-amber-400',  online:true},
  error:        {label:'에러', vi:'Lỗi',      bg:'bg-red-500/20',    border:'border-red-700',    badge:'bg-red-500',    text:'text-red-400',    online:true},
  // ★오프라인은 빨갛게 (2026-08-20 사용자 지시)★ — 카드가 자리를 안 옮기게 바꿨으니
  //   (아래로 안 내려간다) 죽었다는 걸 ★색으로★ 확실히 알려야 한다. 회색은 안 보인다.
  offline:      {label:'오프라인', vi:'Ngoại tuyến',  bg:'bg-red-950/40',    border:'border-red-800/70', badge:'bg-red-700',    text:'text-red-400',    online:false},
  other_account:{label:'다른 계정', vi:'Tài khoản khác', bg:'bg-gray-900/40', border:'border-gray-800', badge:'bg-purple-900', text:'text-purple-400/70', online:false},
  // ★계정 없음(2026-09-22, 주인님 지시)★ — PC-24: 「계정 없으니까 컴퓨터는 띄워 놓고
  //   계정은 없다고 표시해놔」. other_account 와 같은 처지(순환 제외·집계 제외)지만
  //   라벨이 달라야 한다("다른 계정" 이 아니라 "계정 없음") — 그래서 항목을 따로 둔다.
  no_account:   {label:'계정 없음', vi:'Không có tài khoản', bg:'bg-gray-900/40', border:'border-gray-800', badge:'bg-gray-700', text:'text-gray-400', online:false},
  // ★정지 계정(#276, 2026-09-27 주인님)★ — 서버가 status 는 no_account(순환·집계 제외 그대로)로 두고
  //   banned:true 를 싣는다. 모양만 여기서 고른다(cardCfg).
  //   ★#456 (2026-10-14 주인님 «정지(out 된거 대시보드에 비활성해놔 햇걸려»)★ — 빨강은 «죽었다/고장» 으로 읽혀 헷갈린다.
  //   정지(OUT)는 ★회색 비활성★ — 점선 테두리·흐린 내용은 .card-out 이 더한다(buildCard).
  banned:       {label:'정지(OUT)', vi:'Bị khóa (OUT)', bg:'bg-gray-900/40', border:'border-gray-800', badge:'bg-gray-700', text:'text-gray-500', online:false},
};
// #276 카드 모양 한 곳 — 정지 표식이 있으면 status 보다 먼저
function cardCfg(p){ return ((p||{}).banned && STATUS_CFG.banned) || STATUS_CFG[(p||{}).status||'offline'] || STATUS_CFG.offline; }
// ★#456 정지(OUT) 비활성 — 한 곳(§A12)★ 탭·카드·계정 메뉴·전환 가드가 전부 이 한 함수를 본다.
//   outSlotsOf(base) = 그 물리 PC 의 정지 슬롯 번호 집합 — 카드들의 banned_slots 합집합 + banned 인 카드 자신의 번호.
//   서버 _ban_check_cmd 가 정본(전환 명령을 거부한다) — 여기는 «눌러 보기 전에» 회색으로 보여주고 먼저 막을 뿐이다.
function outSlotsOf(base){
  const set = new Set();
  Object.values(state).forEach(p => {
    if (!p || baseId(p.pc_id||'') !== base) return;
    (p.banned_slots || []).forEach(x => { const n = parseInt(x, 10); if (n >= 1) set.add(n); });
    if (p.banned) set.add(acctNumOf(p.pc_id));
  });
  return set;
}
// 탭 순서 — 활성 계정 먼저, 정지(OUT)는 뒤로(번호·서로의 순서는 그대로, 안정 정렬). PC 격자의 자리는 안 건드린다(2026-08-20 지시).
function outLast(items){ return items.filter(x => !x.out).concat(items.filter(x => x.out)); }
const LOG_COLOR = {error:'text-red-400', warn:'text-yellow-400', info:'text-gray-300', debug:'text-gray-600'};

// ★커맨드 덱(2026-08-16)★ — 카드 윗면에서 상태색이 새어 나온다.
//   ★상태 판정은 STATUS_CFG 를 안 건드리고 여기서만 한다★ — 라벨·뱃지·색은 그대로.
//
//   ★세기를 3등급으로 나눈 이유(2026-08-16 사용자 요청 "사냥중도 초록색 느낌")★
//   함대 20대 중 15대가 사냥중이다. 초록을 개입색과 같은 세기로 주면 화면이 초록 잔치가
//   되고 빨강/앰버가 묻힌다 — 이 디자인의 목적(문제 있는 놈만 눈에 띄기)이 죽는다.
//   그래서 색만 다른 게 아니라 ★알파·높이·모서리선 세기까지 3등급★으로 벌려 놓았다.
//     ok   민트 알파 1e(≈12%) · 높이 40px · 모서리선 .38  ← 잘 돌고 있음(대다수)
//     warn 앰버 알파 38(≈22%) · 높이 86px · 모서리선 .9   ← 손이 곧 필요함
//     act  코랄 알파 44(≈27%) · 높이 86px · 모서리선 1    ← 지금 개입
//   카드 바탕(#0c1120) 위에서 민트는 +(6,24,14), 코랄은 +(65,20,21) 만큼 밀린다.
//   밀림 폭이 3배 차이 나는 데다 높이도 2배라 초록이 15장 깔려도 빨강이 먼저 보인다.
//   세기를 바꾸려면 DK_TIER 한 곳만 고치면 된다.
// ★2026-08-16 사용자 지적: "색깔이 좀 옅어서 구분이 안되고, 그라데이션이 적어도
//   카드에 60~70%는 덮게 해"★ — 높이를 px(86/40)에서 ★카드 높이 비율★로 바꾼다.
//   카드는 계정 수·정보량에 따라 높이가 제각각이라 px 로는 어떤 카드는 1/3, 어떤 카드는
//   2/3 가 덮여 들쭉날쭉했다. %로 하면 카드가 커져도 덮는 비율이 같다.
//   ★등급 구분은 이제 '알파'가 맡는다★ — 높이가 다 비슷해졌으므로 색 진하기로 가른다.
//   (정상 초록이 15장 깔려도 빨강이 먼저 보여야 한다는 원칙은 그대로)
const DK_TIER = {
  act:  {a:'59', h:'72%', o:'1'},    // 개입 — 제일 진하게
  warn: {a:'47', h:'68%', o:'.92'},
  ok:   {a:'33', h:'62%', o:'.5'},   // 정상 — 옅지만 ★색은 알아볼 수 있게★
};
// ★★색은 상태마다 다르다, 등급은 급한 정도다 (2026-08-16 사용자 지적으로 재설계)★★
//   사용자 원문: "왜 대기가 노란색이야 헷갈리게. 각 상태들은 색깔이 달라야지"
//   ★내가 만든 문제★ — 첫 판에서 색을 코랄/앰버/민트 ★3개★로 뭉갰다. 그래서
//   대기·일시정지·재연결·판매 넷이 전부 같은 앰버가 됐다(성격이 다 다른데).
//   STATUS_CFG 는 원래 상태마다 색이 다른데(대기=회색) 빛샘만 뭉개서 서로 어긋났다.
//   → ★색 = STATUS_CFG 와 같은 계열로 상태마다 하나씩★ / ★등급 = 급한 정도★ 로 분리.
//     등급은 알파·높이·모서리선을 바꾸므로, 색이 20가지여도 정상(ok, 40px)은 옅게 깔리고
//     개입(act, 86px)은 여전히 먼저 눈에 들어온다 — 원래 의도가 안 깨진다.
const DK_BLEED = {
  // ── 개입(act) : 사람이 지금 손대야 한다 ─────────────────────────────────
  captcha:       ['#ff4fa3','act'],   // 핫핑크
  dead:          ['#ff5a4d','act'],   // 주홍빨강 — ★게임 안에서 죽음★ (매크로는 멀쩡)
  error:         ['#e0234a','act'],   // 진홍(크림슨) — ★매크로 자체 고장★ (성격이 다르다)
  awakening_wait:['#ff7a45','act'],   // 주홍 — 고장이 아니라 '눌러줘야 함'
  nightmare_wait:['#ff7a45','act'],
  offline:       ['#8fa3bd','act'],   // ★차가운 회청★ — 꺼진 건 경보색이 아니라 '부재'다.
                                      //   등급은 act 라 크게 새어 눈에는 띈다.
  // ── 주의(warn) : 곧 손이 필요하다. ★앰버는 '일시정지' 하나뿐★ ──────────
  paused:        ['#f2b53c','warn'],  // 앰버
  reconnecting:  ['#fb923c','warn'],  // 주황
  idle:          ['#94a3b8','warn'],  // ★회색 — STATUS_CFG 의 대기 색과 일치★
  // ── 정상 가동(ok) : 옅게만 ─────────────────────────────────────────────
  // ★hunting 과 moving 은 라벨이 둘 다 '사냥 중'★ 이라 반드시 같이 넣어야 한다
  // (하나만 넣으면 같은 글자인데 카드가 깜빡이며 색이 붙었다 떨어진다).
  hunting:   ['#3ddc9a','ok'], moving:    ['#3ddc9a','ok'],   // 민트
  selling:   ['#4a9eff','ok'],                                 // 파랑 — 판매는 정상 작업이다
  abyss:     ['#e879f9','ok'],                                 // 자홍
  corridor:  ['#38bdf8','ok'],                                 // 하늘
  surface:   ['#38bdf8','ok'],                                 // 하늘 — #208 회랑과 같게
  dungeon:   ['#a78bfa','ok'],                                 // 보라
  nightmare: ['#f472b6','ok'],                                 // 분홍
  awakening: ['#818cf8','ok'],                                 // 남보라
  subquest:  ['#a3e635','ok'],                                 // 라임
  collecting:['#22d3ee','ok'],                                 // 시안
  switching: ['#c084fc','ok'],                                 // 자보라
};
function dkBleed(el, st){
  if(!el) return;
  const b = DK_BLEED[st];
  if(b){
    const t = DK_TIER[b[1]] || DK_TIER.warn;
    el.classList.add('bleed');
    el.style.setProperty('--dk-bleed', b[0]+t.a);
    el.style.setProperty('--dk-edge', b[0]);
    el.style.setProperty('--dk-bleed-h', t.h);
    el.style.setProperty('--dk-edge-o', t.o);
  }else{
    el.classList.remove('bleed');
    ['--dk-bleed','--dk-edge','--dk-bleed-h','--dk-edge-o']
      .forEach(p => el.style.removeProperty(p));
  }
}
// ★히어로 채우기(2026-08-16)★ — 전광판(숫자 7개) 위에 '지금 몇 대를 봐야 하나'를 크게.
//   ★기존 집계 함수(refreshSummary)를 안 건드린다★ — 그쪽은 전광판 전용으로 그대로 두고
//   여기서 state 를 직접 훑는다. 실패해도 renderCards 의 try/catch 가 삼켜 화면은 멀쩡.
// ★오늘의 한마디(2026-08-16 사용자 요청)★ — 매일 하나씩 바뀐다.
//   ★난수를 안 쓴다★ — 새로고침할 때마다 바뀌면 '오늘의' 가 아니게 되고, 화면을
//   하루 종일 켜두는 관제화면에서 글자가 계속 갈아엎히면 산만하다. 날짜를 씨앗으로
//   삼아 ★그날 하루는 무조건 같은 문장★이 나오게 한다(KST 기준, 새벽 5시 리셋과 무관).
//   <em> 로 감싼 단어만 금색이 된다.
// ★★2026-08-18 전면 교체 (사용자 지시)★★
//   "명언 좀 괜찮은걸로 ★진짜 있는걸로★ 해라 / 12시간마다 갱신되게하고 / 명언수도 늘려놔"
//   옛 목록은 출처 없는 자기계발 문구가 대부분이었다("매일 1%씩 1년이면 37배" 는
//   계산 자체는 맞지만 — 1.01^365 ≈ 37.8 — 출처가 없어 울림이 없다는 지적).
//   → ★실존 인물이 실제로 한 말★ 만 남기고 전부 갈아엎었다.
//   원칙 ①출처가 확실한 것만 ②출처가 불분명하면 아예 안 쓴다(지어내지 않는다)
//        ③속담·고전은 출처를 '속담'/'논어'처럼 정직하게 표기
//   <em> 로 감싼 단어만 금색이 된다.
const DK_QUOTES = [
  // ── 동양 고전 ──────────────────────────────────────────────
  ["아는 것은 좋아하는 것만, 좋아하는 것은 <em>즐기는 것</em>만 못하다.", "공자 · 논어"],
  ["잘못하고도 고치지 않는 것, 그것이 <em>잘못</em>이다.", "공자 · 논어"],
  ["세 사람이 길을 가면 그중 반드시 나의 <em>스승</em>이 있다.", "공자 · 논어"],
  ["천 리 길도 <em>발밑</em>에서 시작된다.", "노자 · 도덕경"],
  ["가장 큰 그릇은 <em>늦게</em> 이루어진다.", "노자 · 도덕경"],
  ["남을 아는 자는 지혜롭고, <em>자기를 아는 자</em>는 밝다.", "노자 · 도덕경"],
  ["이기는 군대는 <em>먼저 이겨 놓고</em> 싸운다.", "손자 · 손자병법"],
  ["적을 알고 나를 알면 백 번 싸워도 <em>위태롭지 않다</em>.", "손자 · 손자병법"],
  ["싸우지 않고 굴복시키는 것이 <em>최선</em>이다.", "손자 · 손자병법"],
  ["하늘이 큰 일을 맡기려 할 때 먼저 그 마음을 <em>괴롭게</em> 한다.", "맹자"],
  ["아직 신에게는 <em>열두 척</em>의 배가 남아 있사옵니다.", "이순신"],
  ["오늘 걷지 않으면 내일은 <em>뛰어야</em> 한다.", "속담"],
  ["낙숫물이 <em>바위</em>를 뚫는다.", "속담"],
  ["급할수록 <em>돌아가라</em>.", "속담"],

  // ── 스토아 ────────────────────────────────────────────────
  ["우리가 두려워하는 일은 대개 <em>상상 속</em>에서 더 크다.", "세네카"],
  ["어디로 갈지 모르는 배에겐 어떤 바람도 <em>순풍</em>이 아니다.", "세네카"],
  ["삶이 짧은 게 아니라 우리가 <em>낭비</em>하는 것이다.", "세네카"],
  ["할 수 있는 일과 없는 일을 <em>가르는 것</em>이 자유의 시작이다.", "에픽테토스"],
  ["사건이 아니라 그것에 대한 <em>생각</em>이 우리를 흔든다.", "에픽테토스"],
  ["네가 가진 힘은 지금 <em>이 순간</em>에만 있다.", "마르쿠스 아우렐리우스"],
  ["행동을 가로막는 것이 곧 <em>길</em>이 된다.", "마르쿠스 아우렐리우스"],
  ["완벽한 사람이 되려 애쓰지 말고, 지금 <em>그런 사람이 되라</em>.", "마르쿠스 아우렐리우스"],

  // ── 과학·발명 ─────────────────────────────────────────────
  ["천재는 <em>1%의 영감</em>과 99%의 노력이다.", "에디슨"],
  ["실패한 게 아니다. 안 되는 방법 <em>1만 가지</em>를 찾았을 뿐.", "에디슨"],
  ["기회는 <em>준비된 자</em>에게만 미소짓는다.", "파스퇴르"],
  ["인생은 자전거 타기와 같다. 균형은 <em>움직여야</em> 잡힌다.", "아인슈타인"],
  ["실수해 본 적 없는 사람은 <em>새로운 것</em>을 시도한 적 없는 사람이다.", "아인슈타인"],
  ["거인의 <em>어깨</em> 위에 서서 더 멀리 보았다.", "뉴턴"],
  ["관찰의 영역에서 우연은 <em>준비된 정신</em>을 돕는다.", "파스퇴르"],

  // ── 정치·역사 ─────────────────────────────────────────────
  ["성공은 최종적이지 않고 실패는 치명적이지 않다. <em>계속</em>할 용기다.", "처칠"],
  ["지옥을 지나는 중이라면, <em>계속 걸어라</em>.", "처칠"],
  ["비관론자는 모든 기회에서 <em>어려움</em>을 본다.", "처칠"],
  ["끝나기 전까지는 항상 <em>불가능</em>해 보인다.", "넬슨 만델라"],
  ["나는 지지 않는다. 이기거나 <em>배우거나</em> 한다.", "넬슨 만델라"],
  ["하루라도 책을 읽지 않으면 입에 <em>가시</em>가 돋는다.", "안중근"],

  // ── 문학·예술 ─────────────────────────────────────────────
  ["서두르지 말되, <em>쉬지도</em> 마라.", "괴테"],
  ["할 수 있다고 믿는 순간, 이미 <em>절반</em>은 한 것이다.", "괴테"],
  ["시작하라. 대담함 속에 <em>천재성</em>이 있다.", "괴테"],
  ["나를 죽이지 못하는 것은 나를 <em>강하게</em> 만든다.", "니체"],
  ["왜 살아야 하는지 아는 사람은 <em>어떻게든</em> 견딘다.", "니체"],
  ["완벽함은 더할 게 없을 때가 아니라 <em>뺄 게 없을 때</em> 온다.", "생텍쥐페리"],
  ["배를 만들려면 나무가 아니라 <em>바다</em>를 그리워하게 하라.", "생텍쥐페리"],

  // ── 스포츠 ────────────────────────────────────────────────
  ["9000번 넘게 슛을 놓쳤다. 그래서 <em>성공</em>했다.", "마이클 조던"],
  ["재능은 경기를 이기고, <em>팀워크</em>는 우승을 가져온다.", "마이클 조던"],
  ["1만 가지 발차기를 한 번씩 한 사람보다 <em>한 가지</em>를 1만 번 한 사람이 무섭다.", "이소룡"],
  ["물처럼 되어라, <em>친구여</em>.", "이소룡"],
  ["챔피언은 체육관이 아니라 <em>내면</em>에서 만들어진다.", "무하마드 알리"],
  ["나는 훈련의 매 순간이 <em>싫었다</em>. 하지만 챔피언으로 살고 싶었다.", "무하마드 알리"],
  ["포기하면 그 순간 <em>시합 종료</em>입니다.", "안 선생님 · 슬램덩크"],

  // ── 현대 ─────────────────────────────────────────────────
  ["당신의 시간은 한정돼 있다. <em>남의 삶</em>을 살지 마라.", "스티브 잡스"],
  ["혁신은 <em>1000가지</em>를 거절하는 데서 온다.", "스티브 잡스"],
  ["빨리 움직이고 <em>부딪혀라</em>.", "마크 저커버그"],
  ["실패가 선택지가 아니라면 <em>혁신</em>도 선택지가 아니다.", "일론 머스크"],
  ["가장 위험한 건 <em>아무 위험</em>도 감수하지 않는 것이다.", "마크 저커버그"],
  ["계획이 없는 목표는 그저 <em>소원</em>일 뿐이다.", "생텍쥐페리"],
  ["측정할 수 없으면 <em>개선</em>할 수 없다.", "피터 드러커"],
  ["미래를 예측하는 최선의 방법은 그것을 <em>만드는</em> 것이다.", "피터 드러커"],
  ["단순함이 <em>궁극의 정교함</em>이다.", "레오나르도 다 빈치"],
  ["세상에서 가장 어려운 일은 <em>시작하는</em> 일이다.", "톨스토이"],
  ["아무것도 하지 않으면 <em>아무 일</em>도 일어나지 않는다.", "속담"],
  ["가장 좋은 나무를 심을 때는 20년 전, 그다음은 <em>지금</em>이다.", "속담"],
  ["천 마일의 여정도 <em>한 걸음</em>에서 시작된다.", "노자 · 도덕경"],

  // ── 2026-08-18 증설분 (사용자: "140개로 늘려 나에게 힘을 줄 수 있는 걸로") ──
  // ★흔히 잘못 붙는 말은 '진짜 출처'로 표기했다★ — 예: "탁월함은 습관"은
  //   아리스토텔레스가 아니라 그를 요약한 윌 듀런트의 문장이다.

  // ── 버티는 힘 ─────────────────────────────────────────────
  ["인간은 파괴될지언정 <em>패배하지</em> 않는다.", "헤밍웨이 · 노인과 바다"],
  ["또 실패하라. 더 <em>낫게</em> 실패하라.", "사무엘 베케트"],
  ["본래 땅 위엔 길이 없다. 걷는 사람이 많아지면 <em>길</em>이 된다.", "루쉰 · 고향"],
  ["죽는 날까지 하늘을 우러러 한 점 <em>부끄럼</em>이 없기를.", "윤동주 · 서시"],
  ["죽고자 하면 살고, 살고자 하면 <em>죽는다</em>.", "이순신"],
  ["고통은 피할 수 없지만 괴로움은 <em>선택</em>이다.", "무라카미 하루키"],
  ["절망의 한복판에서도 나는 <em>희망</em>을 세었다.", "괴테"],
  ["넘어지는 건 상관없다. 다만 <em>일어나는</em> 걸 잊지 마라.", "격언"],
  ["곤란은 사람을 <em>키운다</em>.", "마쓰시타 고노스케"],
  ["괴로움을 지나야 <em>즐거움</em>이 온다.", "채근담"],
  ["궁하면 변하고, 변하면 통하고, 통하면 <em>오래간다</em>.", "주역"],

  // ── 꾸준함 ───────────────────────────────────────────────
  ["우리가 반복하는 것이 우리다. 탁월함은 행위가 아니라 <em>습관</em>이다.", "윌 듀런트"],
  ["이기는 것은 <em>습관</em>이다. 불행히 지는 것도 그렇다.", "빈스 롬바르디"],
  ["나는 1526경기 중 80%를 이겼지만, <em>포인트</em>는 54%만 이겼다.", "로저 페더러"],
  ["무슨 생각을 해. <em>그냥 하는</em> 거지.", "김연아"],
  ["성공은 매일 반복한 <em>작은 노력</em>의 합이다.", "로버트 콜리어"],
  ["천리마도 한 번에 <em>열 걸음</em>을 갈 수 없다.", "순자"],
  ["도끼를 갈 시간이 없다는 나무꾼은 <em>영영</em> 나무를 못 벤다.", "격언"],
  ["아침에 일어나 <em>할 일</em>이 있다는 것, 그것이 행운이다.", "격언"],
  ["매일 조금씩. <em>그것이</em> 무서운 것이다.", "속담"],
  ["오늘 할 수 있는 일을 <em>내일로</em> 미루지 마라.", "벤저민 프랭클린"],
  ["준비에 실패하는 것은 곧 <em>실패</em>를 준비하는 것이다.", "벤저민 프랭클린"],
  ["시간을 사랑하라. 그것이 <em>인생</em>을 이루는 재료다.", "벤저민 프랭클린"],

  // ── 시작·용기 ────────────────────────────────────────────
  ["시작이 그 일의 <em>가장 중요한</em> 부분이다.", "플라톤"],
  ["검토되지 않은 삶은 <em>살 가치</em>가 없다.", "소크라테스"],
  ["할 수 있다고 믿으면 이미 <em>절반</em>은 온 것이다.", "시어도어 루스벨트"],
  ["할 수 있다고 생각하든 없다고 생각하든, <em>당신 말이 맞다</em>.", "헨리 포드"],
  ["함께 모이면 시작이고, 함께 일하면 <em>성공</em>이다.", "헨리 포드"],
  ["장애물이란 목표에서 눈을 뗐을 때 <em>보이는</em> 것이다.", "헨리 포드"],
  ["주사위는 <em>던져졌다</em>.", "율리우스 카이사르"],
  ["불가능이란 노력하지 않은 자의 <em>변명</em>이다.", "나폴레옹"],
  ["운명은 우리 행동의 절반을 지배하고, 나머지 절반은 <em>우리에게</em> 맡긴다.", "마키아벨리"],
  ["완벽은 <em>좋음</em>의 적이다.", "볼테르"],
  ["행운의 여신은 <em>대담한 자</em>를 돕는다.", "베르길리우스"],
  ["가장 위대한 영광은 넘어지지 않는 게 아니라 <em>매번 일어서는</em> 것이다.", "격언"],

  // ── 함께·사람 ────────────────────────────────────────────
  ["혼자서는 적은 일을, 함께라면 <em>많은 일</em>을 할 수 있다.", "헬렌 켈러"],
  ["삶은 대담한 모험이거나, <em>아무것도</em> 아니다.", "헬렌 켈러"],
  ["빨리 가려면 혼자, 멀리 가려면 <em>함께</em> 가라.", "아프리카 속담"],
  ["성공은 형편없는 <em>선생</em>이다. 똑똑한 사람을 지게 만든다.", "빌 게이츠"],
  ["능력에 열의를 곱하고, 거기에 <em>사고방식</em>을 곱한다.", "이나모리 가즈오"],
  ["10년을 보유할 생각이 없다면 <em>10분</em>도 보유하지 마라.", "워런 버핏"],
  ["남들이 두려워할 때 욕심을 내고, 욕심낼 때 <em>두려워하라</em>.", "워런 버핏"],

  // ── 생각·태도 ────────────────────────────────────────────
  ["내 삶엔 끔찍한 불행이 가득했다. <em>대부분</em>은 일어나지 않았다.", "몽테뉴"],
  ["우물 안 개구리에게 <em>바다</em>를 말할 수 없다.", "장자"],
  ["문제를 만든 것과 같은 사고로는 그 문제를 <em>못 푼다</em>.", "아인슈타인"],
  ["상상력은 지식보다 <em>중요하다</em>.", "아인슈타인"],

  // ── 실행 ─────────────────────────────────────────────────
  ["계획은 쓸모없지만 <em>계획하는 일</em>은 반드시 필요하다.", "아이젠하워"],
  ["급한 일과 <em>중요한 일</em>은 좀처럼 같지 않다.", "아이젠하워"],
  ["아는 것만으로는 부족하다. <em>적용</em>해야 한다.", "괴테"],
  ["의지만으론 부족하다. <em>실행</em>해야 한다.", "괴테"],
  ["행동이 항상 행복을 주진 않지만, 행동 없는 <em>행복</em>은 없다.", "벤저민 디즈레일리"],
  ["성공의 비결은 <em>목적의 불변</em>이다.", "벤저민 디즈레일리"],
  ["작게 시작하되, <em>시작</em>하라.", "격언"],
  ["잘 시작된 일은 <em>절반</em>이 끝난 것이다.", "아리스토텔레스"],
  ["기회는 <em>일하는 사람</em> 곁을 지나간다.", "격언"],
  ["모든 걸 빼앗겨도 마지막 자유, <em>태도를 고를</em> 자유는 남는다.", "빅터 프랭클"],
  // ── 2026-08-18 재구성 (사용자: "일하면서 힘날 말들로 구성해줘") ────────────
  //   관념적인 문장을 빼고 ★현장에서 손 움직일 때 힘이 되는 말★ 로 갈아끼웠다.
  ["이봐, <em>해봤어</em>?", "정주영"],
  ["길이 없으면 찾고, 찾아도 없으면 <em>만들면</em> 된다.", "정주영"],
  ["마누라와 자식 빼고 <em>다 바꿔라</em>.", "이건희"],
  ["세계는 넓고 <em>할 일</em>은 많다.", "김우중"],
  ["아마추어는 영감을 기다리고, 나머지는 그냥 <em>일하러</em> 간다.", "스티븐 킹"],
  ["영감은 아마추어의 것이다. 나머지는 그냥 <em>나와서 일한다</em>.", "척 클로스"],
  ["영감은 분명 존재한다. 다만 <em>일하는 중</em>에 찾아온다.", "피카소"],
  ["기회는 작업복을 입고 와서 <em>일처럼</em> 보인다.", "에디슨"],
  ["연습을 많이 할수록 <em>운이 좋아진다</em>.", "게리 플레이어"],
  ["아무도 나를 <em>구하러</em> 오지 않는다.", "데이비드 고긴스"],
  ["압박도 시련도 전부 내가 <em>올라설 기회</em>다.", "코비 브라이언트"],
  ["6시간 자고도 모자라면 <em>더 빨리</em> 자라.", "아널드 슈워제네거"],
  ["멈추지 마라. 그냥 <em>계속 가라</em>.", "필 나이트 · 슈독"],
  ["일할 때는 <em>일만</em> 생각하라.", "존 D. 록펠러"],
  ["가장 큰 장애물은 <em>내일부터</em> 하겠다는 마음이다.", "세네카"],
  ["낙망은 <em>청년의 죽음</em>이다.", "안창호"],
  ["졸속이라도 빠른 것이 <em>정교한 지연</em>보다 낫다.", "손자 · 손자병법"],
  ["일어나기 싫은 아침, 나는 <em>사람의 일</em>을 하러 태어났다.", "마르쿠스 아우렐리우스"],
  ["가장 중요한 때는 <em>지금</em>, 가장 중요한 일은 지금 하는 일이다.", "톨스토이"],
  ["비가 오면 <em>우산</em>을 펴라. 그뿐이다.", "마쓰시타 고노스케"],
  ["누구에게도 지지 않을 <em>노력</em>을 하라.", "이나모리 가즈오"],
  ["성공은 99%의 실패에서 태어난 <em>1%</em>다.", "혼다 소이치로"],
  ["오늘은 힘들고 내일은 더 힘들다. 그러나 <em>모레</em>는 아름답다.", "마윈"],
  ["성공은 최선을 다했다는 <em>마음의 평화</em>다.", "존 우든"],
];
function dkQuote(){
  const $ = id => document.getElementById(id);
  const el = $('dk-q-text'); if(!el) return;
  // ★12시간마다 갱신 (2026-08-18 사용자 지시)★ — 하루 종일 같은 문장은 지겹고,
  //   매 새로고침마다 바뀌면 산만하다. KST 기준 오전/오후로 딱 두 번만 바뀐다.
  //   씨앗이 '반나절 번호'라 새로고침해도 같은 문장이 유지된다.
  const kst = new Date(Date.now() + (9*60 + new Date().getTimezoneOffset())*60000);
  const halfDays = Math.floor(
    (Date.UTC(kst.getFullYear(), kst.getMonth(), kst.getDate())/3600000 + kst.getHours()) / 12);
  const n = DK_QUOTES.length;
  const [text, by] = DK_QUOTES[((halfDays % n) + n) % n];
  el.innerHTML = text;
  const byEl = $('dk-q-by');
  if(byEl) byEl.innerHTML = by ? `— <b>${by}</b>` : '';
  const dayEl = $('dk-q-day');
  if(dayEl) dayEl.textContent =
    `${kst.getMonth()+1}월 ${kst.getDate()}일 ${kst.getHours() < 12 ? '오전' : '오후'} · 한마디`;
}

// 전광판(refreshSummary)이 구한 합계를 히어로가 물려받는다 — ★한 곳에서만 센다★
const DK_SUM = {kina: 0, trade: null};

// ★구독 O/X 세기 (2026-08-29)★ — 오드에너지 분모 ≥840 = 구독, 560 = 해제.
//   ★계정(카드) 단위★ 라 pc_id 로 묶고 그 계정 캐릭 중 ★분모 최댓값★ 으로 판정한다
//   (aiBuildPlan 과 같은 규칙·같은 파서 — 두 화면이 다른 답을 내면 안 된다).
//   ★오드에너지를 아직 못 읽은 계정은 어느 쪽도 아니다★ — X 로 세지 않고 따로 알린다.
// ★정지 O / X 세기 (#459, 2026-10-17 주인님 «여기에 분류중에 정지 X 정지 O 이분류 두개도 추가해줘»)★
//   ★칸(= 계정 카드) 단위★ — 구독 O/X 와 같은 모집단(가짜 PC·은퇴·계정없음 제외)에서, 정지(banned) 표식이 있는 칸이 O ·
//   그 밖의 계정 칸이 X. 아직 카드가 없는 정지 슬롯(보고한 적 없는 계정)은 outSlotsOf(#456 한 곳)로 O 에 더한다.
//   정지 O + 정지 X = 센 계정 칸 전부(계정 없음 칸은 계정이 아니라 어느 쪽에도 안 센다).
function dkBanCount(){
  let on = 0, off = 0;
  const seen = {};                                   // base → 카드가 있는 계정 번호 집합
  Object.keys(state || {}).forEach(id => {
    const p = state[id] || {};
    if (!id || RETIRED.has(id) || isFakePc(id)) return;
    const b = baseId(id);
    (seen[b] = seen[b] || new Set()).add(acctNumOf(id));
    if (p.banned) on++;
    else if (p.status !== 'no_account') off++;
  });
  Object.keys(seen).forEach(b => outSlotsOf(b).forEach(n => { if (!seen[b].has(n)) on++; }));
  return {on, off};
}

function dkSubCount(){
  // ★카드 뱃지(subBadge)와 ★같은 함수★ 로 센다 (2026-08-29)★ — 예전엔 여기서 따로
  //   `>= 840` 으로 세는 바람에 전광판 숫자와 카드 뱃지가 어긋날 수 있었다.
  //   ★renderCards 와 같은 모집단★ 을 쓴다 — PC-TEST/PC-DEMO 는 카드로 안 그린다(4409).
  let sub = 0, nosub = 0, unknown = 0;
  Object.keys(state || {}).forEach(id => {
    if (isExcludedPc(id)) return;   // ★가짜·계정없음·은퇴는 분모에서도 뺀다(2026-09-23)★ — unknown 도 아니다(isExcludedPc 한 곳)
    const v = subState(id);
    if (v === 'on') sub++; else if (v === 'off') nosub++; else unknown++;
  });
  return {sub, nosub, unknown};
}

// ★서버 전광판 숫자(2026-09-23)★ — 주인님 「팜뷰 전광판은 대시보드 전광판이 반영 안
//   되냐, 숫자가 왜 이렇게 다르냐」. 오늘 넣은 보정(은퇴·계정없음 제외·각성전 리셋)이
//   이 화면 JS 에만 있고 /api/fv/snapshot 은 옛 계산이라 서로 달랐다. 서버 GET /summary
//   가 /api/fv/snapshot 과 ★같은 함수★(_fv_build_snapshot) 로 계산해 준다.
// ★값을 바로 DOM 에 못 박지 않는다★ — refreshSummary·dkHero·updateCorridorTile 이
//   더 잦은 주기(상태 갱신마다)로 그 자리를 다시 그리므로, fetch 로 한 번 덮어써도
//   바로 다음 렌더에서 클라 계산으로 되돌아간다(깜빡임). 대신 SERVER_SUMMARY 에
//   저장해 두고, 저 세 함수가 ★있으면 그 값을 최종값으로★ 쓰게 한다(§A12 — 규칙은
//   여전히 서버 하나, 클라 계산은 서버값이 오기 전 첫 화면용 폴백으로만 남는다).
let SERVER_SUMMARY = null, SERVER_SUMMARY_AT = 0;
// 폴백 재료가 언제 것인지(2026-09-23 전수 #6·#7) — 서버가 끊겨 화면 계산으로 돌아가도 그 재료
//   (캐릭 표·회랑 목록)가 같이 낡았으면 「화면 계산」 이라는 말만으로는 거짓이 된다. 나이를 같이 적는다.
let CHAR_TABLE_AT = 0, CORRIDOR_AT = 0;
function ageNote(at, label, staleMs, now){
  const t = (now == null ? sumClock() : now);
  if(!at) return ' · ' + label + ' 아직 못 받음';
  return (t - at) > staleMs ? ' · ' + label + ' ' + Math.round((t - at)/60000) + '분째 못 받음' : '';
}
// ★시각은 performance.now()(단조 시계)★ — 벽시계(Date.now)는 PC 시계가 뒤로 가면 낡은 값을
//   그만큼 더 「신선」 하게 보고 「-N초 전」 을 적었다(2026-09-23 반증 B5).
function sumClock(){ return (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now(); }
// ★낡은 서버값을 영원히 믿지 않는다(2026-09-23 반증 #4)★ — /summary 가 실패하면 예전엔
//   마지막 값이 무기한 남았다. 주기(20초)의 세 배가 지나면 서버값을 버리고 화면 계산(폴백)으로
//   돌아간다. 요청 하나가 걸려도 10초에 끊는다.
const SERVER_SUMMARY_TTL_MS = 60000;
// ★#454 (2026-10-06 주인님 «새로고침 안 하면 숫자가 오르락내리락»)★ 한 칸 = 한 출처. 서버값은 ★마지막 값을 계속 쓴다★ —
//   예전엔 60초 묵으면 버리고 화면 계산으로 갈아탔는데(/summary 두 번 실패면 충분), 두 계산이 달라 칸마다 숫자가 튀었다가 돌아왔다.
//   화면 계산은 ★서버값을 한 번도 못 받은 첫 화면★ 에만. 늦으면 툴팁이 «N초 전 값 유지» 를 말한다(serverSumStale).
function serverSum(now){
  return SERVER_SUMMARY || null;
}
function serverSumStale(now){
  return !!SERVER_SUMMARY && ((now == null ? sumClock() : now) - SERVER_SUMMARY_AT) >= SERVER_SUMMARY_TTL_MS;
}
// 전광판 칸 툴팁에 붙일 출처 한 줄 — 서버값인지, 끊겨서 화면 계산인지 사람이 가를 수 있게.
function serverSumNote(now){
  const t = (now == null ? sumClock() : now);
  if(SERVER_SUMMARY && !serverSumStale(t)) return '※ 서버 계산(팜뷰와 같은 값) · ' + Math.round((t - SERVER_SUMMARY_AT)/1000) + '초 전';
  return SERVER_SUMMARY
    ? '※ 서버 요약 갱신 지연 — ★마지막 서버값★ ' + Math.round((t - SERVER_SUMMARY_AT)/1000) + '초 전 것을 유지 중(숫자는 안 바꿉니다)'
    : '※ 서버 요약 대기 중 — 이 화면 계산으로 표시 중' + ageNote(CHAR_TABLE_AT, '캐릭 표', 300000, t);
}
// ★renderCards 와 같은 모집단(가짜 PC 제외)★ — 예전엔 20초마다 여기서만 PC-TEST 가 섞여
//   던전·캐릭 칸이 한 번 튀었다가 다음 renderCards 에 돌아왔다(2026-09-23 반증 B3).
function summaryPcs(){ return Object.values(state||{}).filter(p => !isFakePc(p.pc_id)); }
function redrawSummary(){
  try { refreshSummary(summaryPcs()); } catch(e){ console.error('refreshSummary', e); }
  try { updateCorridorTile(); } catch(e){ console.error('updateCorridorTile', e); }
  try { dkHero(); } catch(e){ console.error('dkHero', e); }
}
async function loadServerSummary(){
  const ac = (typeof AbortController === 'function') ? new AbortController() : null;
  const to = ac ? setTimeout(() => ac.abort(), 10000) : null;
  try{
    const r = await fetch('/summary', ac ? {cache:'no-store', signal: ac.signal} : {cache:'no-store'});
    if(!r.ok) throw new Error('HTTP ' + r.status);
    SERVER_SUMMARY = await r.json();
    SERVER_SUMMARY_AT = sumClock();
  }catch(e){ console.error('서버 전광판 요약 실패', e); }
  finally{ if(to) clearTimeout(to); }
  redrawSummary();   // 실패해도 다시 그린다 — 값은 마지막 서버값 그대로, 툴팁만 «N초 전 값 유지» (#454)
}

function dkHero(){
  const $ = id => document.getElementById(id);
  dkQuote();
  // ★정지 O / X (#459)★ — 아래 «제외 PC 가 없으면 return» 보다 먼저: 전부 정지여도 정지 O 숫자는 떠야 한다
  try {
    const bc = dkBanCount();
    const bo = $('dk-h-ban-on'), bx = $('dk-h-ban-off');
    if (bo) bo.textContent = bc.on;
    if (bx) bx.textContent = bc.off;
    const _t = `정지 O ${bc.on}칸 · 정지 X ${bc.off}칸 (계정 카드 단위)\n정지 O = 정지(OUT) 로 등록된 계정 칸 · 정지 X = 그 밖의 계정 칸 (계정 없음·은퇴·가짜 PC 제외)`;
    const r1 = $('dk-h-ban-on-row'), r2 = $('dk-h-ban-off-row');
    if (r1) r1.title = _t;
    if (r2) r2.title = _t;
  } catch (e) {}
  // ★제외 PC(가짜·은퇴·계정없음)는 평균·스파크라인에서 뺀다(2026-09-23 반증 2바퀴)★ —
  //   카드엔 안 보이는 PC-DEMO 90 이 PC-01 10 과 평균돼 50.0 으로 보였다.
  const pcs = Object.entries(state||{}).filter(([id])=>!isExcludedPc(id)).map(([,p])=>p);
  if(!pcs.length) return;
  const ef = pcs.filter(p=>p.efficiency);
  const avg = ef.length ? ef.reduce((a,p)=>a+p.efficiency,0)/ef.length : 0;
  // 효율을 가진 카드가 하나도 없으면 「0.0」 이 아니라 「–」(모름, 팜뷰 eff:null 과 같게)
  $('dk-h-eff').innerHTML = ef.length ? avg.toFixed(1)+'<i>%/h</i>' : '–';
  // ★키나 = 창고 + 거래 (2026-08-29 주인님)★ — 전광판이 센 값을 그대로 쓴다.
  const kw = DK_SUM.kina || 0, kt = DK_SUM.trade;
  const kEl = $('dk-h-kina');
  kEl.textContent = fmtKinaShort(kw + (kt || 0));
  kEl.parentElement.title = kt == null
    ? `창고키나 ${fmtKina(kw)} — ★거래키나는 아직 수집 전이라 안 더해졌습니다★`
    : `창고키나 ${fmtKina(kw)} + 거래키나 ${fmtKina(kt)} = ${fmtKina(kw + kt)}`;

  // ★구독 O / X★ — 서버값 있으면 그게 최종값(2026-09-23, §A12·/api/fv/snapshot 과 같은 계산)
  const ssH = serverSum();
  const sc = ssH ? (ssH.subscribed || {sub:0,nosub:0,unknown:0}) : dkSubCount();
  const on = $('dk-h-sub-on'), off = $('dk-h-sub-off'), box = $('dk-h-subbox');
  if (on)  on.textContent  = sc.sub;
  if (off) off.textContent = sc.nosub;
  if (box) box.title = `오드에너지 분모로 판정합니다 — 840=구독 / 560=구독 해제 (계정 단위)`
    + `\n구독 ${sc.sub}개 · 해제 ${sc.nosub}개`
    + (sc.unknown ? `\n★${sc.unknown}개는 오드에너지 미수집이라 판정 불가★ — 어느 쪽에도 안 셌습니다 (정보수집을 돌리면 채워집니다)` : '')
    + `\n` + serverSumNote();

  // 스파크라인 — 각 PC 효율을 이어 그린 실제 데이터(장식 아님)
  const vs = ef.map(p=>p.efficiency);
  const sp = $('dk-spark');
  if(sp && vs.length>1){
    const mx=Math.max(...vs), mn=Math.min(...vs), sc=Math.max(1,mx-mn);
    sp.innerHTML = `<polyline points="${vs.map((v,i)=>
      [i/(vs.length-1)*102+1, 24-((v-mn)/sc)*21].map(n=>n.toFixed(1)).join(',')).join(' ')}"
      fill="none" stroke="#3ddc9a" stroke-width="1.6" stroke-linejoin="round" opacity=".85"/>`;
  }
}

// 카드가 다시 그려질 때마다 훑는다(렌더 경로가 여러 갈래라 한 곳에서 처리)
function dkApplyBleed(){
  document.querySelectorAll('[id^="card-"]').forEach(el=>{
    const id = el.id.slice(5);
    const st = ((state[id]||{}).status)||'offline';
    dkBleed(el, st);
  });
}

function fmtKina(n) { return (!n&&n!==0)?'–':'₭'+Number(n).toLocaleString('en-US'); }
function fmtRate(n) { return (!n&&n!==0)?'–':'₭'+Number(n).toLocaleString('en-US')+'/hr'; }
// 큰 키나 축약: 1천만↑ → X.X억, 1만↑ → X만 (카드 창고키나가 길고 작게 보이던 것 개선)
function fmtKinaShort(n) {
  if (n==null) return '–';
  const a=Math.abs(n);
  if (a>=1e7) return '₭'+(n/1e8).toFixed(1)+'억';
  if (a>=1e4) return '₭'+Math.round(n/1e4).toLocaleString('en-US')+'만';
  return '₭'+Number(n).toLocaleString('en-US');
}
// 카드 안의 「N초 전」 은 이 꼴로 — 글자는 매초 바뀌지만 카드 HTML 비교(reconcileGrid)에서는 빼고,
//   남겨 둔 카드는 이 칸 글자만 새로 쓴다(2026-09-23). 없으면 살아 있는 카드가 매 렌더 통째로 갈려
//   호버·포커스·글자 선택이 날아갔다(반증 B2 참고).
function relSpan(iso) { return `<span data-rt="${escAttr(iso||'')}">${relTime(iso)}</span>`; }
function relTime(iso) {
  if (!iso) return '–';
  const d = Math.floor((Date.now()-new Date(iso+'Z').getTime())/1000);
  if (d<5) return '방금'; if (d<60) return d+'초 전';
  if (d<3600) return Math.floor(d/60)+'분 전'; return Math.floor(d/3600)+'시간 전';
}

const CLASS_LABEL = {gungsung:'궁성',spirit:'정령성',kumsung:'검성',chiyousung:'치유성'};

// ─── 완료 뱃지 (사냥=매일 05:00 / 각성전·일일던전=매주 수요일 05:00 초기화) ─────────
// 완료 판정에 '초기화 경계 이후 데이터'만 인정 — PC가 밤새 꺼져 있어도 어제 완료가
// 오늘 완료로 둔갑하지 않게 시각 게이트.
function fmtTs(d){const p=n=>String(n).padStart(2,'0');
  return `${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;}
// ★B-JS11 (2026-09-23) 리셋 경계는 ★KST 로 계산한다★ — 보는 기기 시간대가 아니다★
//   예전엔 브라우저 로컬 05:00 을 썼다. 베트남(UTC+7) 직원 폰에선 경계가 07:00 KST 가 되고,
//   수요일 05~07시 KST 사이엔 주간 경계가 ★지난주★ 로 잡혔다. 게임 리셋은 한국 서버 기준이다.
//   반환값은 ★절대 시각(Date)★ — Date 비교(isBeforeReset)는 그대로 맞다.
//   KST 문자열(completed_time·dungeon_done_at, 매크로가 KST 로 찍는다)과 비교할 땐 fmtKstTs 로.
const KST_OFF_MS = 9 * 3600000, GAME_RESET_MS = 5 * 3600000;
function kstGameDayNum(ms){ return Math.floor((ms + KST_OFF_MS - GAME_RESET_MS) / 86400000); }   // 1970-01-01(목)=0
function fmtKstTs(d){const k=new Date(d.getTime()+KST_OFF_MS), p=n=>String(n).padStart(2,'0');
  return `${k.getUTCFullYear()}-${p(k.getUTCMonth()+1)}-${p(k.getUTCDate())} ${p(k.getUTCHours())}:${p(k.getUTCMinutes())}:${p(k.getUTCSeconds())}`;}
function lastDailyReset(){ return new Date(kstGameDayNum(Date.now()) * 86400000 + GAME_RESET_MS - KST_OFF_MS); }
function lastWeeklyReset(){   // 가장 최근 수요일 05:00 KST
  const D = kstGameDayNum(Date.now()), back = ((D + 4) % 7 - 3 + 7) % 7;   // (D+4)%7 = 요일(0=일), 3=수
  return new Date((D - back) * 86400000 + GAME_RESET_MS - KST_OFF_MS);
}
// ★B-JS6 (2026-09-23)★ 서버 시각(UTC naive) → ★보는 기기의 로컬 시각★ 문자열. 못 읽으면 원문 조각.
function fmtLocalAt(raw, a, b){
  const d = collectedAtDate(raw);
  return d ? fmtTs(d).slice(a, b) : String(raw || '').replace('T', ' ').slice(a, b);
}
function isHuntDone(dp){
  if(!dp||!dp.length) return false;
  const cut=fmtKstTs(lastDailyReset());   // ★B-JS11★ completed_time 은 KST 문자열
  return dp.every(c=>c.completed && ((c.completed_time||'').replace('T',' ')>=cut));
}
// ★2026-11-16 게임 업데이트(주인님)★ 각성전 티켓은 ★계정 공용 9/9★ (예전엔 캐릭터마다 3). 매크로는 계정 값을
//   daily_ticket 처럼 ★모든 슬롯에 같은 값으로★ 보낸다 → 합산하지 않고 ★카드(PC)당 한 번, 가장 늦게 읽은 값★ 으로 센다(awakenByPc).
//   옛 행(0~3, 캐릭별)도 에러 없이 읽힌다(분모만 9) — 다음 정보수집 때 새 값으로 바뀐다. 서버 _FV_AWAKEN_MAX 와 같은 값.
const AWAKEN_MAX = 9;
function awakenByPc(rows){   // pc_id → 계정 각성 티켓. ★가장 늦게 읽은 캐릭의 값★ (슬롯마다 같은 값이 와도 한 번만 · 같은 시각이면 큰 값). 못 읽었으면 키 없음.
  const best = new Map();   // pc_id → {t, n}
  for (const r of rows) {
    if (r.awakening_ticket == null || r.awakening_ticket === '') continue;
    const n = parseInt(r.awakening_ticket);
    if (isNaN(n)) continue;
    const d = collectedAtDate(r.collected_at), t = d ? d.getTime() : 0;
    const b = best.get(r.pc_id);
    if (!b || t > b.t || (t === b.t && n > b.n)) best.set(r.pc_id, {t, n});
  }
  const m = new Map();
  for (const [k, b] of best) m.set(k, b.n);
  return m;
}
function isAwakenDone(pc_id){
  // 규칙(사용자 확정): 각성 티켓 0 이면 스탬프 — 단순 판정(2026-11-16 부터 계정 공용 0/9, 슬롯마다 같은 값).
  // (수요일 05시 초기화 후엔 게임이 9/9로 돌아가고 다음 정보수집 때 DB 갱신돼 자연 소멸)
  const rows=charTableData.filter(r=>r.pc_id===pc_id);
  return rows.length>0 && rows.every(r=>parseInt(r.awakening_ticket)===0);
}
// ★★사고 610 (2026-09-20 주인님)★★ 표층 이용 시간이 0 인 캐릭은 ★카드에서 이름을 빨갛게★
//   주인님: 「표층 시간 00:00:00 이면 … 그 이름들 빨간색으로 표시되게 해줘 글자색」
//   근거 값은 /characters 의 abyss_time — 정보수집이 어비스 창 「기본 이용 시간」을 읽어 넣고,
//   표층 진입에서 0 을 보면 매크로가 00:00:00 으로 merge 한다(lc/surface_zero.record, 사고 574).
//   ★빈 값·null·'–' 는 빨강이 아니다★ — 「못 읽었다」와 「0 이다」는 다르다(사고 464).
//   카드 payload 엔 이름만 있어서(card["chars"]) charTableData 를 pc_id+slot 으로 조인한다.
function isSurfaceZero(v){
  const t = String(v == null ? '' : v).trim();
  if (!t || t === '–' || t === '-') return false;
  return t.includes(':') && /^[0:]+$/.test(t);
}
// ★공용: UTC naive 문자열 → Date (2026-09-23)★ — collected_at 은 lc/report_module._now()
//   (datetime.now(utc)) 문자열이라 ★'Z' 를 붙여야 UTC 로 정확히 파싱된다★(안 붙이면
//   브라우저가 로컬로 오해해 9시간 어긋난다 — 실측: 로그 원문 12:52 vs DB created_at 03:52).
//   isSurfaceZero·displayAbyssTime 이 이 하나만 쓴다(규칙이 둘로 갈리면 화면끼리 싸운다, §A12).
function collectedAtDate(raw){
  const t = String(raw || '').trim();
  if (!t) return null;
  const iso = t.replace(' ', 'T');
  const d = new Date(iso.endsWith('Z') ? iso : iso + 'Z');
  return isNaN(d.getTime()) ? null : d;
}
// ★버전 뱃지 빨강 = 최신보다 ★옛것★ 일 때만(2026-11-17 주인님 「1번컴퓨터 업데이터 왜자꾸 빨간색」)★
//   PC-01 이 시험판 3.1.15(version.json 3.1.13 보다 ★새것★)인데 `!==` 라 빨갰다. 점 숫자 비교,
//   한쪽이라도 숫자 점 형식이 아니면(모름·'dev' 등) 빨강 아님 — 모름 ≠ 옛것(사고 464).
function verOlder(cur, latest){
  const re = /^v?(\d+(?:\.\d+)*)$/;
  const a = re.exec(String(cur == null ? '' : cur).trim()), b = re.exec(String(latest == null ? '' : latest).trim());
  if (!a || !b) return false;
  const x = a[1].split('.').map(Number), y = b[1].split('.').map(Number);
  for (let i = 0; i < Math.max(x.length, y.length); i++) {
    const p = x[i] || 0, q = y[i] || 0;
    if (p !== q) return p < q;
  }
  return false;
}
function isBeforeReset(raw){   // 가장 최근 수요일 05:00(KST) 이전 수집인가 — 모르면 false(모름≠이전)
  const d = collectedAtDate(raw);
  return !!d && d < lastWeeklyReset();
}
// ★주간 초기화 티켓 공용 보정(2026-09-23 — 주인님 「각성전은 왜 초기화 안 돼 있냐」)★
//   각성전(3)·일일던전(14) ★둘 다 확인됨★ 수요일 05시 초기화로 게임이 가득 찬 값으로
//   돌아간다(각성전: isAwakenDone 주석 · 일일던전: isDungeonDone 주석 "각성전과 같은
//   주간 리셋"). 리셋 전에 수집한 낮은 값은 다음 정보수집 전까지 옛 값 그대로였다 —
//   표층(abyss_time)과 ★같은 부류★ 라 같은 판정(isBeforeReset)을 재사용한다.
//   ★이미 가득 찬 값은 안 건드린다★(정말 그 값일 수도 있으니 굳이 덮어쓸 이유가 없다).
function resetAwareTicket(collected_at, raw, full){
  const n = parseInt(raw);
  if (isNaN(n) || n >= full) return raw;
  if (!collected_at || !isBeforeReset(collected_at)) return raw;
  return full;
}
// ★성역(2026-09-23, 주인님 게임 규칙 확정) — 수요일 05:00 초기화★
//   각성전·일일던전과 달리 「몇으로 돌아가는지」가 아니라 ★비었다는 사실★ 만 안다
//   (게임이 다시 채워주는 목표치를 우리가 모른다) — 그래서 값을 지어내지 않고
//   "초기화됨"(미완) 으로만 표시한다. sanctuary 는 "N/M" 문자열이라 숫자 보정과 다르다.
function resetAwareSanctuary(collected_at, raw){
  if (!raw) return raw;
  if (!collected_at || !isBeforeReset(collected_at)) return raw;
  return '초기화됨';
}
// ★2026-09-23 주인님 — 「수요일 새벽 5시 초기화인데 적용된 거지? 아직 빨강 남아있다」★★
//   원인: abyss_time 「00:00:00」 만 보고 ★언제 읽힌 값인지★ 안 봤다 — 리셋 전에 수집한
//   0 이 다음 정보수집 전까지 계속 빨갛다. lc/surface_zero.py 의 리셋 규칙(수요일 05시,
//   RESET_WEEKDAY=2·RESET_HOUR=5)과 ★같은 경계★ 를 여기서도 쓴다 — isDungeonDone 이
//   이미 쓰는 lastWeeklyReset() 그대로(규칙이 둘로 갈리면 화면끼리 싸운다, §A12).
//   ★행 자체에 수집 시각이 있으면 그걸 쓰고, 없으면 카드의 _char_collected_at 으로★.
function surfaceZeroSlots(pc){
  const out = new Set();
  const pc_id = pc && pc.pc_id;
  if (!pc_id) return out;
  for (const r of charTableData) {
    if (r.pc_id !== pc_id || !isSurfaceZero(r.abyss_time)) continue;
    const raw = r.collected_at || (pc && pc._char_collected_at) || '';
    if (!raw || isBeforeReset(raw)) continue;   // 수집 시각 없음·리셋 이전 값 = 빨강 아님
    out.add(Number(r.slot));
  }
  return out;
}
// ★표시값도 14:00:00 으로(2026-09-23 주인님 게임 규칙)★
//   「초기화라서 정보수집 없이도 표층 남은 시간이 14:00:00 이 된다고 생각하면 된다」.
//   ★DB 원본(r.abyss_time)은 안 건드린다★ — 캐릭터 테이블의 화면 표시만 바꾼다.
//   수집 시각을 모르면(collected_at 없음) 원본 그대로 — 모름을 14 로 단정하지 않는다(사고 464).
function displayAbyssTime(r){
  const v = r.abyss_time || '';
  if (!isSurfaceZero(v)) return v || '–';
  if (!r.collected_at || !isBeforeReset(r.collected_at)) return v;
  return '14:00:00';
}
// ★캐릭 표 어비스 칸 빨강(2026-11-17 주인님 「00:00:00 이면 빨간색 글자로 표기하게 하는게 맞잖아」)★
//   카드 이름 빨강(surfaceZeroSlots)과 ★같은 규칙★ — 0 이고 ★리셋 이전 값이 아닐 때만★
//   (리셋 이전 0 은 displayAbyssTime 이 14:00:00 으로 보여 주므로 빨강이 아니다). 수집 시각 모름 = 원본 0 → 빨강.
function isAbyssZeroRed(r){
  if (!isSurfaceZero(r.abyss_time)) return false;
  return !(r.collected_at && isBeforeReset(r.collected_at));
}
// ★구독 O/X — PC명 옆 동그라미 뱃지 (2026-08-29 주인님 요청)★
//   판정은 ★오드에너지 분모★ 다: 840(또는 800)=구독 / 560=구독 해제.
//   ★lc/info_collector._subscribed(사고 219) · dkSubCount(3644) 와 같은 규칙·같은 파서★ —
//   세 곳이 다른 답을 내면 화면끼리 싸운다.
//   ★분모는 계정 단위 속성이다★ — baseId 가 아니라 ★그 카드에 떠 있는 계정(pc_id)★ 으로
//   본다. 스택을 넘겨 뒷계정을 보면 뱃지도 같이 바뀐다(그게 "계정마다" 의 뜻).
//   ★못 읽은 것을 X 로 읽지 않는다★ — 그게 사고 219 의 교훈이다(모름 ≠ 미구독). 회색 ?.
// ★문턱은 700 이다 — 840 이 아니다 (2026-08-29 실측으로 정정)★
//   `lc/info_collector._subscribed` 는 `>= 700` 으로 판정한다(분모 840 ★또는 800★ = 구독).
//   이 화면이 840 을 쓰고 있어서 ★분모 800 인 계정을 매크로는 「구독」, 화면은 「구독 X」★
//   로 서로 다르게 답했다. 실측: PC-17 슬롯1 이 `/800` 이다.
//   ★행동을 가르는 쪽(매크로)이 정본이다★ — 화면이 매크로를 따라간다.
const SUB_DEN_MIN = 700;
function subState(pc_id){
  let max = 0, seen = false;
  (charTableData||[]).forEach(r => {
    if (r.pc_id !== pc_id) return;
    const oe = aiParseOdd(r.odd_energy);
    if (!oe || !oe.max) return;
    seen = true; max = Math.max(max, oe.max);
  });
  if (!seen) return 'unknown';
  return max >= SUB_DEN_MIN ? 'on' : 'off';
}
function subBadge(pc_id){
  // ★은퇴·계정없음은 뱃지 자체를 안 그린다(2026-09-23)★ — "?"(모름)도 아니고 완전히 없음.
  //   charTableData 가 이미 걸러져 subState 는 'unknown' 을 주겠지만, 뱃지를 아예 숨기는
  //   것과 "?" 를 보여주는 것은 다른 신호라 여기서 명시적으로 가른다.
  if (isExcludedPc(pc_id)) return '';
  const s = subState(pc_id);
  const a = esc(pc_id || '');
  if (s === 'on')  return `<span class="sub-badge sub-on" title="구독 O — ${a} · 오드에너지 분모 840 (던전 한 판 80 = 2배 효율, 거래소·원격창고 사용 가능)">✓</span>`;
  if (s === 'off') return `<span class="sub-badge sub-off" title="★구독 X — ${a}★ · 오드에너지 분모 560 (던전 한 판 40, 거래소 판매 불가, 원격창고 불가)">✕</span>`;
  return `<span class="sub-badge sub-unk" title="구독 판정 불가 — ${a} 의 오드에너지를 아직 못 읽었습니다(정보수집을 돌리면 채워집니다). ★모름을 구독 X 로 읽지 않습니다★">?</span>`;
}
function isCorridorDone(pc_id){
  // 어비스 회랑 완료 = 매크로가 보고한 '남은 캐릭 수'가 0 (적 진영 제외 기준, 수·토 22시 리셋).
  // corridorRemaining은 /corridor/progress + WS로 채워진다. 보고가 없으면 뱃지 없음.
  // ★stale 이면 그 0 은 ★지난 판★ 의 0 이다 — 뱃지를 달면 2026-08-05 사고 재발.
  //   (서버가 만료본도 보내기 시작했으므로 여기서 명시적으로 막는다 — 2026-08-24)
  // ★은퇴·계정없음은 옛 스냅샷이 영영 안 지워진다(2026-09-23)★ — corridorRemaining 은
  //   pc_id 키의 클라이언트 캐시라 그 PC 가 다시는 안 돌아도 마지막 값이 그대로 남는다.
  if (isExcludedPc(pc_id)) return false;
  const v = corridorRemaining[pc_id];
  return !!v && !v.stale && typeof v.remaining === 'number' && v.remaining === 0;
}
function isDungeonDone(pc){
  // 일일던전(계정 티켓 14장) 소진 — 매크로가 소진 시각(dungeon_done_at)을 보고.
  // 각성전과 같은 주간 리셋(수요일 05시) 경계 이후 기록만 인정 → 경계 지나면 자연 소멸.
  const t=(pc.dungeon_done_at||'').replace('T',' ');
  return !!t && t>=fmtKstTs(lastWeeklyReset());   // ★B-JS11★ dungeon_done_at = 원격컴 로컬(KST) time.strftime
}

// ★★'오늘 끝냈나' 판정은 여기 한 곳만 쓴다 (2026-08-20 PC-12 실측)★★
//   daily_progress 의 completed 플래그는 늙지 않는다 — 며칠째 안 뜬 계정 카드는
//   옛 완주를 그대로 달고 있다(실측: 계정2 카드 6장이 08-18~19 완주를 오늘로 표시).
//   서버가 붙여주는 today 플래그(completed_time 이 오늘 게임일인가)를 함께 본다.
//   ★한 곳으로 모으는 이유★ 카드 줄·전광판·현재슬롯 판정이 제각각이면 화면 안에서
//   숫자가 서로 안 맞고, 그러면 주인님이 어느 것도 못 믿게 된다.
const dpDone = c => !!(c && c.completed) && c.today !== false;
// ★CDP 뱃지 (2026-08-20 사고 98)★ — find_host·계정전환·자동순환이 전부 CDP 전제다.
//   CDP 없는 PC 에 그 명령을 쏘면 4~5분 낭비하고 "크롬(CDP)이 안 잡힌다" 로 끝난다.
//   매크로가 30초마다 스스로 보고(cdp/cdp_at)하므로, ★명령을 쏘기 전에 여기서 보고 거른다.★
//   계정이 하나뿐인 PC 는 전환할 게 없으니 표시하지 않는다(잡음 제거).
// ★★info.txt 이름 ↔ 수집값 불일치를 보이게 한다 (2026-08-20 주인님 지적)★★
//   주인님: "10번 계정1 info에 캐릭터명 다시적엇는데 뭐가 덧씌어졋는지 대시보드카드에는 안바뀌네"
//   ★카드 이름은 info.txt 가 아니라 char_info(정보수집 OCR)가 이긴다★ (_build_full_state).
//   info.txt 의 acct_names 는 ★계정 순환 판정용★ 이라 카드 표시에 안 쓴다.
//   그래서 info.txt 를 아무리 고쳐도 카드는 안 바뀌고, 사람은 "왜 안 바뀌지" 로 헤맨다.
//   실측 PC-10: info.txt=[미르S2,찬솔S2] / 카드=[폭딜,케피,마리드] — 옛 수집값이 남아 있었다.
//   → 둘이 다르면 ★말해준다.★ 고치는 법(정보수집 재실행)까지 툴팁에 적는다.
const nameMismatch = pc => {
  const n = acctNoOfSuf(String(pc.pc_id||'').slice(-1)) || 1;
  const info = Object.values((pc.acct_names||{})[String(n)] || {}).filter(Boolean);
  const card = (pc.chars||[]).filter(Boolean);
  if (!info.length || !card.length) return '';
  const a = info.slice().sort().join('|'), b = card.slice().sort().join('|');
  if (a === b) return '';
  return ` · <span class="text-orange-400" title="info.txt 에 적힌 이름: ${esc(info.join(', '))}
카드에 보이는 이름(정보수집 OCR): ${esc(card.join(', '))}

카드는 수집값이 이깁니다. info.txt 를 고쳐도 안 바뀝니다 — 정보수집을 다시 돌리십시오.">이름≠</span>`;
};
// ★파섹 네이티브가 안 깔린 PC 를 표시한다★ (사고 326, 2026-08-29)
//   웹 파섹이 안 붙는 PC(15·16·17·21)에 ★네이티브 폴백★ 을 넣는데,
//   ★네이티브가 없으면 폴백 자체가 불가★ 하다 — 사람이 설치해야 한다.
//   ★있으면 아무것도 안 띄운다★ — 정상이 대부분이라 배지를 달면 노이즈만 된다.
//   보고가 아예 없으면(옛 매크로) 조용히 넘어간다 — ★모르는 것을 「없다」로 쓰지 않는다.★
const nativeMark = pc => {
  if (!('parsec_native' in (pc || {}))) return '';      // 옛 매크로 = 판정 불가
  if (String(pc.parsec_native || '').trim()) return ''; // 깔려 있다 = 조용히
  return ` · <span class="text-rose-400" title="파섹 네이티브 클라이언트가 없습니다 — 웹 파섹이 안 붙는 PC 라면 되살릴 방법이 없습니다(사람이 Parsec 을 설치해야 합니다)">파섹✕</span>`;
};

const cdpMark = pc => {
  const multi = Object.values(pc.acct_ids || {}).filter(v => String(v||'').trim()).length > 1;
  if (!multi) return '';
  if (pc.cdp === true)  return ` · <span class="text-emerald-500" title="크롬 CDP 붙음 — 계정전환·find_host·순환 가능">CDP</span>`;
  if (pc.cdp === false) return ` · <span class="text-amber-500" title="크롬 CDP 없음 — 계정전환·find_host·순환 불가 (chrome_cdp 명령 필요)">CDP✕</span>`;
  return ` · <span class="text-gray-600" title="CDP 보고 없음 — 매크로가 옛 버전(1.1.571 이하)이거나 죽어 있음">CDP?</span>`;
};

// ★표식 줄★ — 수집시각·CDP·파섹·이름불일치. cdpMark 류는 자기가 앞에 ' · ' 를 붙이므로
//   맨 앞에 남는 구분자를 여기서 한 번만 걷어낸다(「오늘 완료」를 지우면서 생긴 자리).
function dpMarks(pc) {
  const head = (pc._char_collected_at
      ? `<span class="text-cyan-600">수집 ${relSpan(pc._char_collected_at)}</span>` : '')
    + cdpMark(pc) + nativeMark(pc) + nameMismatch(pc);
  return head.replace(/^\s*\u00b7\s*/, '');
}

// ─── 오늘 진행 현황 ──────────────────────────────────────────────────────────
function buildDailyProgress(dp, activeSlot, charNames, pc) {
  if (!dp || !dp.length) return '';
  // ★오늘 완료만 센다★ — 서버가 붙인 today 플래그(=completed_time 이 오늘 게임일)를 쓴다.
  //   플래그가 없는 옛 응답이면 예전처럼 completed 만 본다(today!==false).
  // ★「오늘 완료 N/M」·「🔁 순환」을 지웠다 (2026-08-29 주인님)★
  //   완료는 아래 슬롯 칸(✓ 초록)과 계정 탭의 ✓ 가 이미 말하고,
  //   순환은 상태 옆 칩이 이미 말한다 — 같은 말을 세 번 하면 아무것도 안 읽힌다.
  const total = dp.length;
  const zeroSlots = surfaceZeroSlots(pc);   // ★사고 610★ 표층 시간 0 인 슬롯(★리셋 이후 값만★ 2026-09-23)
  const nmSlots = nightmareBySlot(pc);      // ★악몽 남은 횟수(2026-11-20 주인님)★ 이름 밑 — 값 없으면 안 그린다
  const slots = dp.map(c => {
    const done = dpDone(c);
    const sZero = zeroSlots.has(Number(c.slot));        // ★사고 610★
    const isActive = !done && c.slot === activeSlot;
    // char_info OCR 이름 우선, 없으면 daily_progress 이름, 없으면 슬롯 번호
    const name = (charNames && charNames[c.slot-1]) || c.name || `${c.slot}`;
    const short = name.length > 3 ? name.slice(0,3) : name;
    const time = String(c.completed_time||'').slice(11,16);
    const cls = done
      ? 'bg-green-900/70 border-green-700 text-green-400'
      : isActive
        ? 'bg-yellow-900/70 border-yellow-600 text-yellow-300'
        : 'bg-gray-800/60 border-gray-700 text-gray-600';
    const icon = done ? '✓' : isActive ? '▶' : String(c.slot);
    const classLabel = isActive && pc.map ? (CLASS_LABEL[pc.map]||'') : '';
    return `<div class="flex flex-col items-center ${cls} border rounded-md px-1 py-0.5 text-center cursor-default"
      style="min-width:0" title="${escAttr(name)}${done?' ✓ '+escAttr(time):isActive?' 진행 중':''}${sZero?' · 표층 시간 0 (00:00:00)':''}">
      <span class="font-bold text-xs leading-none">${esc(icon)}</span>
      <span style="font-size:9px;line-height:1.2;max-width:100%;overflow:hidden;white-space:nowrap${sZero?';color:#f87171;font-weight:700':''}">${esc(short)}</span>
      ${nmSlots.has(Number(c.slot)) ? nightmareCardLine(nmSlots.get(Number(c.slot))) : ''}
      ${classLabel?`<span style="font-size:8px;line-height:1;color:#9ca3af">${classLabel}</span>`:''}
    </div>`;
  }).join('');
  return `<div class="mt-2 pt-2 border-t border-gray-800/60">
    <div class="flex items-center justify-between mb-1">
      <span class="text-gray-400" style="font-size:10px">${dpMarks(pc)}</span>
      ${pc._total_kina?`<span class="text-yellow-400 font-semibold whitespace-nowrap" style="font-size:12px">창고키나 ${fmtKinaShort(pc._total_kina)}</span>`:''}
    </div>
    <div class="grid gap-1" style="grid-template-columns:repeat(${total},minmax(0,1fr))">${slots}</div>
  </div>`;
}

// ★카드 캐릭 이름 밑 «악몽 N/14» (2026-11-20 주인님 「이름 밑에 악몽 남은 횟수」)★
//   값·색은 캐릭 표 「악몽」 열과 ★같은 헬퍼★(nmTicketText·nmTicketFull·nmTicketWarn, §A12): 꽉참(≥14)=빨강,
//   경고(12·13)=호박색. charTableData 를 pc_id+slot 으로 조인(surfaceZeroSlots 와 같은 방식). 못 읽음(null·'') 은 줄 자체를 안 그린다(0 과 구분).
function nightmareBySlot(pc){
  const m = new Map(), pc_id = pc && pc.pc_id;
  if (!pc_id) return m;
  for (const r of charTableData) {
    if (r.pc_id !== pc_id || r.nightmare_ticket == null || r.nightmare_ticket === '') continue;
    m.set(Number(r.slot), r.nightmare_ticket);
  }
  return m;
}
function nightmareCardLine(n){
  const col = nmTicketFull(n) ? '#f87171' : (nmTicketWarn(n) ? '#fbbf24' : '#9ca3af');
  return `<span style="font-size:8px;line-height:1.1;max-width:100%;overflow:hidden;white-space:nowrap;color:${col}${nmTicketFull(n) ? ';font-weight:700' : ''}" title="악몽 도전 티켓">${esc(nmTicketText(n))}</span>`;
}

// ─── 카드 렌더링 ──────────────────────────────────────────────────────────────
// ★멀티계정(v1.1.412): 계정 칩★ — pc_id가 b/c/d로 끝나면 '계정 B' 칩을 붙여 같은 PC의
//   부계정임을 표시. 카드는 pc_id로 정렬돼 PC-03/PC-03b/PC-03c가 자연히 이웃하므로,
//   칩으로 "이 카드는 PC-03의 두 번째 계정"이 한눈에 읽힌다. 본계정(숫자로 끝)은 칩 없음.
// ★계정 표기는 사용자에게 1/2/3/4 (2026-08-15 사용자 지시: "abcd 하지 말고 1,2,3,4로")★
//   내부 프로토콜(account.txt·pc_id 접미사·switch_account args)은 a/b/c/d 그대로 —
//   함대 코드·기존 카드와의 호환을 위해 표기만 숫자로 바꾼다. 변환은 이 두 함수로만.
function acctNum(label){
  const l = String(label||'');
  const i = (l.length === 1) ? ACCT_LABELS.indexOf(l) : -1;
  return i < 0 ? '?' : i + 1;
}
function normAcct(input){
  const v = (input||'').trim().toLowerCase();
  let m = null;
  if (v.length === 1) {
    if (ACCT_LABELS.includes(v)) m = v;
    else if (v >= '1' && v <= '9' && +v <= MAX_ACCT) m = ACCT_LABELS[+v - 1];
  }
  if(!m) { if(v) alert('1~' + MAX_ACCT + ' 중 하나만 됩니다'); return null; }
  return m;
}
// 스프레드 그룹 헤더용 계정 태그 — "몇번 계정 · 어떤 아이디"(2026-08-15 사용자 지시).
// 부계정 카드(접미사) 또는 acct 필드 보고가 있는 카드만 표시. 없으면 기존 화면 불변.
function acctTagSpread(pcid){
  const st = state[pcid] || {};
  const isSub = isAcctSuf((pcid||'').slice(-1));
  // 본계정도 멀티계정 PC면 '계정 1' 표시 (2026-08-15 사용자: "계정1은 안 나온다")
  if (!isSub && !st.acct_id && !isMultiAcct(pcid)) return '';
  const n = acctNumOf(pcid);
  // 자기 카드에 없으면 전 계정 지도에서 — 접속 안 한 계정도 아이디가 나온다
  // ★아이디는 여기서 안 붙인다 (2026-08-18 사용자 지시: '서버 돈 아이디 순')★
  //   순서를 바꾸려면 조각이 나뉘어 있어야 한다 — 태그는 '계정 N' 만 책임진다.
  //
  // ★★'계정 N' 글자 → ★색깔 동그라미 숫자★ (2026-08-22 주인님 지시)★★
  //   원문: "PC-09 계정1 계정2 이렇게 나와있는데 이거 존나 보기힘들어 …
  //          1 에 동그라미 쳐져잇는거 그거 색깔 해가지고 좀크게 보일수잇게 바꿔"
  //   ★왜 안 보였나★ 10~12px 보라 글씨 하나라 PC 이름·서버·키나·아이디 사이에 묻혔다.
  //   스프레드는 ★PC 하나에 계정 줄이 여러 개★ 쌓이는 화면이라, 지금 보는 줄이 몇 번
  //   계정인지가 제일 먼저 읽혀야 한다. 크기(26px)·굵기·색으로 분리한다.
  //   색은 카드 칩(acctChip)과 ★같은 규약★ 을 쓴다 — 두 화면에서 계정1 이 다른 색이면
  //   그게 더 헷갈린다: 1=초록 2=보라 3=청록 4=주황 5=장미.
  //   ★MAX_ACCT 를 올리면 이 맵과 acctChip 의 색 맵을 ★둘 다★ 늘려야 한다★
  //   (2026-08-24 적대 리뷰: 계정5 를 추가하면서 acctChip 만 늘리고 여기를 빠뜨렸다)
  //   ★Tailwind 클래스 대신 인라인 스타일★ — 퍼지(purge)로 색 클래스가 빠져도
  //   이 뱃지는 반드시 보여야 한다(안 보이면 이 수정의 목적 자체가 사라진다).
  const AC = {
    1: {fg:'#6ee7b7', bg:'rgba(16,185,129,.20)', bd:'#34d399'},   // 초록
    2: {fg:'#c4b5fd', bg:'rgba(139,92,246,.20)', bd:'#a78bfa'},   // 보라
    3: {fg:'#5eead4', bg:'rgba(20,184,166,.20)', bd:'#2dd4bf'},   // 청록
    4: {fg:'#fcd34d', bg:'rgba(245,158,11,.20)', bd:'#fbbf24'},   // 주황
    5: {fg:'#fda4af', bg:'rgba(244,63,94,.20)',   bd:'#fb7185'},   // 장미 (2026-08-24 사고 193)
  }[n] || {fg:'#d1d5db', bg:'rgba(107,114,128,.20)', bd:'#9ca3af'};
  return `<span title="계정 ${n}" style="display:inline-flex;align-items:center;justify-content:center;`
       + `width:26px;height:26px;border-radius:9999px;border:2px solid ${AC.bd};`
       + `background:${AC.bg};color:${AC.fg};font-size:15px;font-weight:800;line-height:1;`
       + `flex:none;">${n}</span>`;
}
// 계정 아이디만 따로 — 스프레드 헤더에서 ★서버·돈 다음★에 놓는다 (2026-08-18 사용자 지시)
function acctIdTag(pcid){
  const st = state[pcid] || {};
  const id = st.acct_id || groupAcctMaps(baseId(pcid)).ids[acctNumOf(pcid)] || '';
  return id ? ` <span class="text-purple-300 text-xs font-normal ml-1">${esc(id)}</span>` : '';
}
// ★전 계정 지도(v1.1.424)★ — 살아있는 매크로가 info.txt의 전 계정 아이디/서버를 통째로
// 보고(acct_ids/acct_servers, 키="1".."4")하므로, 접속한 적 없는 계정 카드도 표기 가능
// (사용자: "계정1에 아이디가 안 나오네 / 계정2 서버를 못 읽는 것 같네").
function groupAcctMaps(base){
  // ★합집합 금지(2026-09-22, 주인님 「12번 3·4 아직도 있다」)★ — 예전엔 형제 카드
  //   전부의 acct_ids 를 Object.assign 으로 ★합쳤다★. info.txt 에서 계정을 지워도
  //   ★옛 카드의 스냅샷★(아직 안 갱신된 형제)이 지워진 번호를 계속 들고 있어서
  //   합집합에 그 번호가 되살아났다(실측: PC-12 07:26 스냅샷=1~4, PC-12b 10:57=1~2인데
  //   합치면 여전히 1~4). ★가장 최근에 보고한 카드 하나★ 의 지도만 쓴다 — 서버
  //   _build_full_state_inner 2차 패스(현역 선택)와 같은 규칙(last_active 최신).
  let latest = null;
  Object.values(state).forEach(p=>{
    if (baseId(p.pc_id||'') !== base) return;
    if (!latest || String(p.last_active||'') > String(latest.last_active||'')) latest = p;
  });
  return {
    ids:     (latest && latest.acct_ids) || {},
    servers: (latest && latest.acct_servers) || {},
    plats:   (latest && latest.acct_platforms) || {},   // ★카드 계정줄의 '구글' 표기용 (2026-08-21)★
  };
}
// ★플랫폼이 구글이면 카드에 아이디 대신 '구글' 을 적는다 (2026-08-21 주인님 지시)★
//   원문: "각 카드에 맨밑에 계정1 해서 아이디 나와있는 플랫폼이 구글인 경우에는
//          아이디말고 구글 이라고 적어둬"
//   구글 계정 PC(PC-07 · PC-14 · PC-17)는 지뢰 C1 대로 CDP 로그인이 구조적으로 안 된다.
//   카드에서 한눈에 구분돼야 '왜 이 PC 만 전환이 안 되지' 를 매번 다시 파지 않는다.
//   info.txt 의 플랫폼 표기가 '구글' / 'google' / 'Google 계정' 등으로 흔들리므로
//   ★부분일치 + 대소문자 무시★ 로 본다.
function isGooglePlat(v){
  return /구글|google/i.test(String(v||''));
}
// ★★카드 계정줄을 '아이디' 가 아니라 ★플랫폼★ 으로 적는다 (2026-08-21 주인님 지시)★★
//   원문: "대시보드 카드 밑에 계정해서 계정 나오는거 플램폼으로 표시하는게 나을거같다
//          NC 면 NC, 전화번호면 전화번호, 구글이면 구글"
//   ★왜 나은가★ 아이디는 길고(`selp9qsw539mh8r@naver.com`) 잘려서 식별이 안 되는데,
//   정작 운영에서 필요한 정보는 ★어떤 방식으로 로그인하는 계정인가★ 다.
//   구글이면 CDP 로그인에 세션 이관이 필요하고(§C1), 전화번호면 또 다르다.
//   실측 값(2026-08-21 함대 23대): 'NC' · '전화번호' · '구글' 세 가지.
//   아이디는 title 툴팁에 그대로 남겨 마우스만 올리면 확인된다.
const PLAT_STYLE = [
  [/구글|google/i,            '구글',    'text-amber-300/90'],
  [/전화|폰|phone|mobile/i,   '전화번호', 'text-emerald-300/90'],
  [/^\s*NC\s*$|엔씨|플레이엔씨|plaync/i, 'NC', 'text-sky-300/90'],
];
function platLabel(v){
  const t = String(v||'').trim();
  if (!t) return null;
  for (const [re, label, cls] of PLAT_STYLE) if (re.test(t)) return {label, cls};
  return {label: t, cls: 'text-gray-300/90'};   // 모르는 값도 그대로 보여준다(숨기지 않는다)
}
function acctNumOf(pcid){
  const c = (pcid||'').slice(-1);
  // ★B-JS3 (2026-09-23)★ acct_num 은 매크로 보고값 — ★정수로만★ 돌려준다. 이 값이 acctRow·acctTagSpread·
  //   카드 메뉴 머리에 HTML 로 박힌다(문자열이면 그대로 주입). 0·음수·못 읽음 = 1(예전 `|| 1` 과 같은 뜻).
  const n = parseInt((state[pcid]||{}).acct_num, 10);
  return acctNoOfSuf(c) || (n > 0 ? n : 1);
}
// 이 PC가 멀티계정인가 — 형제 계정 카드가 있거나(접미사 카드 존재) 매크로가 acct_total>1 보고.
function isMultiAcct(pid){
  const b = baseId(pid||'');
  if (((state[pid]||{}).acct_total || 0) > 1) return true;
  if (isAcctSuf((pid||'').slice(-1))) return true;
  return ACCT_SUFFIX.split('').some(s => state[b+s]);
}
// ★★acctChip() 은 2026-08-29 에 지웠다 (호출처 0)★★
//   주인님: "2번째줄에 계정3 이건 없애도될거같아 카드위에서 말해주고잇으니까"
//   — 지금 계정은 ①카드 위 ★계정 탭★ 과 ②카드 맨 아래 ★🔑 계정 N★ 줄이 말한다.
//   되살릴 일이 생기면 색 규약은 acctTagSpread() 의 동그라미 숫자와 맞출 것.
// ★★순환 단계 칩 — '전환중' 이 한눈에 보이게 (2026-08-21 주인님 요청)★★
//   원문: "그리고 대시보드에 전환중이라는 표시도 보여야할거같아"
//   예전엔 카드 맨 아래 10px 회색으로 `🔁 switching` 만 찍혀서 ①영어고 ②안 보였다.
//   순환이 실제로 뭘 하는 중인지가 안 보이면 "왜 안 넘어가지" 를 아무도 진단 못 한다.
//   hunting 은 평상시라 조용히, 나머지 3단계는 ★상태 이름 옆에 크게★ 띄운다.
const ROT_CHIP = {
  collecting: {t:'📋 정보수집중',  c:'bg-cyan-800/80 text-cyan-100 border-cyan-500',    p:true},
  switching : {t:'🔄 계정 전환중', c:'bg-amber-700/85 text-amber-100 border-amber-400', p:true},
  starting  : {t:'▶ 사냥 시작중',  c:'bg-green-800/80 text-green-100 border-green-500', p:true},
  hunting   : {t:'🔁 순환',        c:'bg-purple-900/60 text-purple-300 border-purple-700', p:false},
  // ★작업 순환 (2026-08-23)★ — 무슨 작업인지는 pc._rot_task 로 뒤에 붙는다
  tasking   : {t:'🔁 순환',        c:'bg-sky-800/85 text-sky-100 border-sky-400',       p:true},
};
// ★#460 순환 영구 제외 — 목록 보기 · 풀기 · 추가(주인님 세션)★ 해제해도 자동 무장은 안 된다(▶시작을 다시 눌러야 한다)
async function rotExclToggle(){
  const cur = await (await fetch('/admin/rot_excluded')).json();
  const v = prompt('순환 영구 제외 PC: ' + ((cur.excluded||[]).join(', ') || '없음') + '\n\n풀 PC 는 «-PC-05», 더할 PC 는 «PC-05» 로 입력', '');
  if (!v) return;
  const id = v.trim();
  const r = id.startsWith('-')
    ? await fetch('/admin/rot_excluded/' + encodeURIComponent(id.slice(1)), {method:'DELETE'})
    : await fetch('/admin/rot_excluded', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({pcs:[id]})});
  const j = await r.json().catch(()=>({}));
  showToast(r.ok ? '✓ 순환 제외: ' + ((j.excluded||[]).join(', ') || '없음') : '✗ ' + (j.detail || r.status));
}
function rotChip(pc, silM) {
  const r0 = ROT_CHIP[pc._rot];
  if (!r0) return '';
  // ★#458 순환 칩은 «매크로가 지금 보고하고 있다»일 때만 살아 있게 그린다★ (주인님 2026-10-16 «정지됐는데 활성화되잇는거야»)
  //   무장(_rot)은 PC 가 꺼져도 서버에 남는다(사고 611) — 그걸 그대로 «🔁 순환»(보라/펄스)으로 그리면 죽은 PC 가 도는 것처럼 보인다.
  //   offline·계정없음·다른계정이거나 정지 슬롯에 매크로가 없거나 무보고 N분이면 회색 «보고 없음» 으로 내리고 깜빡임을 끈다.
  //   other_account 는 «이 PC 의 매크로가 다른 계정 슬롯에 있다» 는 뜻이라 보고가 없는 게 아니다 — 말을 «다른 계정» 으로 따로 한다.
  const _other = (pc.status||'') === 'other_account';
  const _gone = ['offline','no_account'].includes(pc.status||'') || (pc.banned && !pc.macro_live);
  const _quiet = _gone || _other || !!silM;
  const r = _quiet ? {t:'🔁 순환', c:'bg-gray-800 text-gray-500 border-gray-700', p:false} : r0;
  const tgt = pc._rot_target ? ` → 계정${pc._rot_target}` : '';
  const tk  = pc._rot_task ? ` ${pc._rot_task}` : '';
  const title = pc._rot === 'switching'
      ? `계정 자동순환: 지금 계정을 바꾸는 중입니다${tgt}. 본컴 런처 → 원격컴 크롬 → 매크로 재시작 순서로 진행됩니다`
      : (pc._rot === 'tasking'    ? `전 계정 순환${tk}: 이 계정에서 작업이 끝나기를 기다리는 중입니다. 끝나면 다음 계정으로 전환합니다`
      : (pc._rot === 'collecting' ? '계정 자동순환: 완주를 감지해 캐릭터 정보를 수집하는 중입니다'
      : (pc._rot === 'starting'   ? '계정 자동순환: 전환이 끝나 사냥을 시작하는 중입니다'
      : '계정 자동순환 무장됨 — 완주하면 정보수집 후 다음 계정으로 넘어갑니다')));
  const _why = !_quiet ? '' : (_gone ? ' · 보고 없음' : (_other ? ' · 다른 계정' : ` · ${silM}분째 무보고`));
  const _title = !_quiet ? title : (_other
      ? '순환 무장은 이 PC 의 지금 계정 카드에서 움직입니다 — 이 카드는 매크로가 있는 계정이 아닙니다'
      : `순환 무장은 서버에 남아 있지만 매크로 보고가 없어 지금 움직이지 않습니다(${_gone ? '꺼짐/끊김' : silM + '분째 무보고'}) — 돌아오면 이어서 합니다`);
  return `<span class="ml-1.5 shrink-0 px-1.5 py-0.5 rounded border text-xs font-bold leading-none ${r.c}${r.p?' pulse':''}"
                title="${_title}">${r.t}${esc(tk)}${esc(tgt)}${_why}</span>`;
}
// ★★사고 391 — ★순회를 걸었는데 메인 카드에 안 보인다★★ (주인님 2026-09-01)
//   원문: 「아직도 대시보드에 순회라고안뜨는데?」
//   ★사고 380 에서 배지를 넣긴 했는데 ★사냥 탭(6689행) 한 곳에만★ 넣었다.★
//   주인님이 늘 보시는 ★메인 카드★ 에는 안 붙어서 「안 걸렸다」로 보였다.
//   /status 는 카드마다 tour("1/2 collect") · tour_seq("1→2") 를 이미 싣고 온다.
//   ★rotChip 과 다른 것이다★ — rotChip 은 `_rot`(완주 감지 자동순환)이고
//   이건 사람이/내가 명시적으로 건 `acct_tour` 다. 둘은 같이 떠도 된다.
//   ★값이 없으면 아예 안 그린다★ — 「안 걸림」과 「옛 매크로라 못 보냄」을 뭉개지 않는다.
function tourChip(pc) {
  // ★사고 391-b★ 순회 값은 ★그 순회를 시작한 계정 카드★ 에 실려 온다.
  //   전환이 끝나면 앞에 보이는 카드는 ★다른 계정★ 이라 자기 tour 가 비어 있고,
  //   그러면 「순회 안 걸림」으로 보인다(PC-01 실측: PC-01 에 '2/2 collect',
  //   화면에 보이는 PC-01b 는 ''). 사냥 탭(6502행)은 이미 스택 전체를 뒤진다 —
  //   ★같은 것을 두 곳이 다르게 보면 안 된다★(§A8-5). 여기도 형제까지 본다.
  let t = pc.tour, seqv = pc.tour_seq;
  if (!t) {
    for (const id of stackIds(pc.pc_id || '')) {
      const sib = state[id];
      if (sib && sib.tour) { t = sib.tour; seqv = sib.tour_seq; break; }
    }
  }
  if (!t) return '';
  const seq = seqv ? ` (${seqv})` : '';
  return `<span class="ml-1.5 shrink-0 px-1.5 py-0.5 rounded border text-xs font-bold leading-none"
                style="background:rgba(129,140,248,.2);color:#c7d2fe;border-color:#818cf8"
                title="${esc('전 계정 순회 진행도: ' + t + seq + ' — 이 계정 작업이 끝나면 다음 계정으로 전환합니다')}">🔁 ${esc(t)}</span>`;
}
// ★★사고 392 — ★몇 단계까지 왔는지★★ (주인님 2026-09-01)
//   「계정 전환」이라고만 떠도 3~5분 내내 같은 글자라 진행이 안 보인다.
//   매크로 Trace._row 가 단계마다 switch_step("09 계정 칩 클릭") 을 실어 보낸다.
//   ★계정전환 중일 때만 그린다★ — 전환이 끝나면 마지막 단계가 카드에 남아
//   「지금 그 단계다」로 읽히기 때문이다(값이 남아 있어도 안 그린다).
function switchStepChip(pc) {
  if ((pc.status || '') !== 'acct_switching') return '';
  const s = pc.switch_step;
  if (!s) return '';
  const bad = (pc.switch_mark === '✘');
  return `<span class="ml-1.5 shrink-0 px-1.5 py-0.5 rounded border text-xs font-bold leading-none"
                style="background:${bad ? 'rgba(244,63,94,.2)' : 'rgba(167,139,250,.18)'};
                       color:${bad ? '#fda4af' : '#ddd6fe'};
                       border-color:${bad ? '#f43f5e' : '#a78bfa'}"
                title="${esc('계정전환 진행 단계 — 총 15단계 (본컴 런처 → 원격컴 크롬 → 매크로 재시작)')}"
          >${esc(pc.switch_mark || '')} ${esc(s)}</span>`;
}
// ★카드 「💰 어비스」 줄 (2026-09-23 주인님 장부 #104)★ — 매크로 1.1.1004 숫자 칸(abyss_kina_state/gain/
//   rate/since/mins)으로 그린다. 옛 매크로(숫자 칸 없음)는 글자 칸 abyss_kina 를 ★예전 그대로★.
//   빨강은 「시간당 < abyss_red_rate」 이고 ★abyss_min_mins 분 넘게 잰 뒤★ 에만 — 그 전엔 튀니까 중립색.
//   문턱은 서버 설정(/summary 의 abyss.red_rate·min_mins) — renderAbyssTiles 가 serverSum() 에서 받아
//   ABYSS_TH 에 남긴다(설정값이라 요약이 낡아도 그대로 유효). 아직 못 받았으면 서버 기본값과 같은 수.
const ABYSS_TH_DEFAULT = {red_rate: 1000000, min_mins: 5};
let ABYSS_TH = null;
function abyssTh(){ return ABYSS_TH || ABYSS_TH_DEFAULT; }
function abyssCardLine(pc){
  const st = pc && pc.abyss_kina_state;
  const box = 'mt-1.5 text-xs rounded px-2 py-0.5 truncate border ';
  // 카드가 좁아 줄이 잘려도(truncate) 호버하면 전부 보이게 — 글자는 숫자·시각뿐이라 본문은 그대로, 툴팁만 escAttr
  const line = (cls, body) => `<div class="${box}${cls}" title="${escAttr(body)} — 어비스(Delete) 세션: 이번 구간(시작 시각부터) 번 키나와 시간당. 다음 세션 시작까지 유지">💰 어비스 ${body}</div>`;
  if (st === 'ok' || st === 'waiting') {
    // ★음수·NaN·문자는 0 으로(글자에 「+-5」·「NaN」 이 안 나가게, 2026-09-23 적대 검증)★
    const nn = v => { const n = Number(v); return Number.isFinite(n) && n > 0 ? Math.floor(n) : 0; };
    const since = nn(pc.abyss_kina_since);
    // ★R7 — 시각은 KST(fmtKstTs)★ 매크로 글자 「(HH:MM부터)」·다른 KST 화면과 같게. 보는 기기(베트남 등) 시간대가 아니다.
    const hm = (since > 0 && since < 1e11) ? fmtKstTs(new Date(since * 1000)).slice(11, 16) : '?';
    const th = abyssTh(), mins = nn(pc.abyss_kina_mins), gain = nn(pc.abyss_kina_gain);
    // ★R5 — 매크로는 10분까지 waiting(lc/loot.py ABYSS_KINA_OK_MINS=10), 주인님 문턱은 min_mins(5)★
    //   waiting 이어도 gain·mins 가 실려 있고 mins ≥ 문턱이면 gain/mins 로 시간당을 재서 빨강/중립(서버 _abyss_billboard 와 같은 식).
    const hasNum = pc.abyss_kina_gain != null && pc.abyss_kina_gain !== '' && Number.isFinite(Number(pc.abyss_kina_gain)) && mins > 0;
    if (st === 'waiting' && !(hasNum && mins >= th.min_mins))
      return line('text-gray-400 bg-gray-800/40 border-gray-700', `측정 중 (${hm}부터)`);
    const rate = st === 'ok' ? nn(pc.abyss_kina_rate) : Math.floor(gain * 60 / mins);
    const txt = `+${fmtKinaKor(gain)} · 시간당 ${fmtKinaKor(rate)} (${hm}부터)`;
    if (mins < th.min_mins)
      return line('text-gray-300 bg-gray-800/60 border-gray-700', `${txt} (측정 ${mins}분)`);
    const cls = rate < th.red_rate ? 'text-red-300 bg-red-950/40 border-red-800' : 'text-amber-300 bg-amber-900/20 border-amber-800/40';
    return line(cls, txt);
  }
  // ★옛 매크로(숫자 칸 없음, 1.1.1003) 글자 칸 (2026-09-24 주인님 #159 «100만 이하 빨간 글씨 빠졌다 · 17번 − 돈 뜬다»)★
  //   ① 음수(「+-6,349,199 키나 · 시간당 -12,622,269」 — 매크로 판독 오류)는 숫자를 ★화면에 안 낸다★ → 회색 한 줄.
  //   ② 「+X 키나 · 시간당 Y (HH:MM~/부터)」 는 숫자 칸과 같은 규칙 — 문턱 분(min_mins) 전엔 중립, 뒤엔 Y < red_rate 빨강.
  //      잰 분은 KST 지금 − HH:MM(자정 넘김은 +24시간, 기기 시계가 1~2분 빨라 미래로 보이면 0분).
  //   ③ 못 읽는 모양은 예전 그대로(글자 esc).
  const lg = pc && pc.abyss_kina;
  if (!lg) return '';
  const ls = String(lg);
  if (/(^|[^\d,])-\s*\d/.test(ls))
    return line('text-gray-400 bg-gray-800/40 border-gray-700', '판독 오류 — 재측정 대기');
  const lm = ls.match(/^\+([\d,]+) 키나 · 시간당 ([\d,]+) \((\d{1,2}):(\d{2})(?:부터|~)/);
  if (lm) {
    const gain = Number(lm[1].replace(/,/g, '')), rate = Number(lm[2].replace(/,/g, ''));
    const nw = fmtKstTs(new Date()).slice(11, 16).split(':').map(Number);
    let mins = (nw[0] * 60 + nw[1]) - (Number(lm[3]) * 60 + Number(lm[4]));
    if (mins < 0) mins += 1440;
    if (mins > 1437) mins = 0;
    const th = abyssTh(), hm = lm[3].padStart(2, '0') + ':' + lm[4];
    const txt = `+${fmtKinaKor(gain)} · 시간당 ${fmtKinaKor(rate)} (${hm}부터)`;
    if (mins < th.min_mins)
      return line('text-gray-300 bg-gray-800/60 border-gray-700', `${txt} (측정 ${mins}분)`);
    return line(rate < th.red_rate ? 'text-red-300 bg-red-950/40 border-red-800' : 'text-amber-300 bg-amber-900/20 border-amber-800/40', txt);
  }
  return `<div class="mt-1.5 text-xs text-amber-300 bg-amber-900/20 border border-amber-800/40 rounded px-2 py-0.5 truncate" title="어비스(Delete) 세션 키나 정산 — 켤 때/끌 때 보유 키나 차액. 다음 세션 시작까지 유지">💰 어비스 ${esc(ls)}</div>`;
}

function buildCard(pc) {
  const st = pc.status||'offline';
  const cfg = cardCfg(pc);
  // ★#457 (2026-10-15 주인님 「죽엇는데 어비스사냥한다고 떠잇고」)★ 서버가 이 매크로의 보고를 받은 지 오래면(서버 규칙 _silent_minutes 와 같다)
  //   카드의 상태·진행도는 ★그때의 마지막 값★ 이다 — 살아 있는 것처럼 깜빡이거나 «어비스 사냥» 이라고만 쓰지 않는다.
  const _silS = (typeof pc._macro_silent_s === 'number') ? pc._macro_silent_s : 0;
  const _silM = (_silS > 90 && !['offline','no_account','other_account'].includes(st) && !(pc.banned && !pc.macro_live))
    ? Math.max(1, Math.floor(_silS / 60)) : 0;
  const pulse = (!pc.banned && !_silM && (st==='hunting'||st==='selling'||st==='abyss'||st==='awakening_wait'))?' pulse':'';   // 각성전 대기 = 깜빡여서 눈에 띄게 (#456 정지(OUT)는 깜빡이지 않는다)
  // ★묶음 중 하나라도 골라져 있으면 ✔(2026-09-23 B-JS8)★ — 고른 뒤 새 계정 id 가 앞장이 되면
  //   명령은 그 PC 로 가는데 카드엔 ✔ 가 없었다. 선택은 묶음(stackIds) 단위다.
  const sel = stackIds(pc.pc_id).some(id => selectedPcs.has(id)) ? ' card-sel' : '';
  const errHtml = (pc.errors||[]).slice(0,3).map(e=>
    `<div class="text-xs text-red-400 bg-red-900/30 rounded px-2 py-0.5">⚠ ${esc(e)}</div>`).join('');
  // ★사고 667 본인 확인 보류 — 숨은 상태를 칩으로 (아이온2 2026-09-29)★ 사람 ▶시작/전환이 푼다
  const idvChip = pc.idverify_hold
    ? `<span class="px-1.5 py-0.5 bg-amber-900/60 text-amber-300 rounded text-xs font-bold leading-none" title="런처 [본인 확인] 은 사람 몫 — 순환·버그스샷 알람을 멈춰 뒀습니다. 사람 ▶시작/전환이 풉니다">🪪 본인 확인 필요 · 계정${esc(String(pc.idverify_hold.acct||'?'))}</span>`
    : '';
  const silentChip = _silM
    ? `<span class="px-1.5 py-0.5 bg-amber-900/60 text-amber-300 rounded text-xs font-bold leading-none" title="서버가 이 PC 매크로의 보고를 받은 지 ${_silM}분 넘음 — 카드의 상태·진행도는 그때 마지막 값입니다. 매크로가 멈췄을 수 있습니다(15분 넘으면 오프라인으로 바뀝니다)">⚠ ${_silM}분째 무보고</span>`
    : '';
  const bugBadge = (pc._bug_count||0)>0
    ? `<span class="px-1.5 py-0.5 bg-red-700/80 text-red-200 rounded text-xs font-bold leading-none cursor-pointer" onclick="event.stopPropagation();openBugsModal('${pc.pc_id}')">🐛 ${pc._bug_count}</span>`
    : '';
  // ★낡은 보고는 색칠하지 않는다 (2026-08-20 PC-23)★ — 업데이터가 마지막으로 전송에
  //   성공한 값을 신선도 검사 없이 초록으로 칠하는 바람에, 14.6시간 죽은 PC 가
  //   "업데이터 running" 으로 멀쩡해 보였다. 서버 OFFLINE_TIMEOUT 이 90초이므로
  //   그 3배(270초)를 넘으면 회색 + '(N분전)' 로 강등한다.
  const _uage = (typeof pc._updater_age_s === 'number') ? pc._updater_age_s : null;
  const _ustale = (_uage !== null && _uage > 270);
  const ucls = _ustale ? 'text-gray-600 line-through'
    : ({'running':'text-green-400','stopped':'text-gray-500','updating':'text-cyan-400','crashed':'text-red-400'}[pc._updater_state]||'text-gray-600');
  const uageTxt = _ustale ? `<span class="text-amber-600" title="업데이터 보고가 ${Math.floor(_uage/60)}분째 없음 — 화면의 상태는 그때 값입니다">(${Math.floor(_uage/60)}분전)</span>` : '';
  const mvcls = verOlder(pc.macro_version, latestVersions.macro) ? 'text-red-400' : 'text-gray-700';
  const uvcls = verOlder(pc._updater_version, latestVersions.updater) ? 'text-red-400' : 'text-gray-700';
  const macroVer = pc.macro_version ? `<span class="${mvcls}">매크로 v${esc(pc.macro_version)}</span>` : '';
  // ★업데이트/재시작 결과만(2026-09-22)★ — 버전이 바뀌면 ✓, 3분 안 안 바뀌면 ✗. 설명은 hover 로만.
  const _ur = UPD_RESULT[baseId(pc.pc_id||'')];
  const updResultTxt = (_ur && _ur.result)
    ? (_ur.result === 'ok'
        ? `<span class="text-green-400" title="${_ur.cmd==='restart'?'매크로 재기동 확인(가동시간 줄어듦)':'버전 바뀜/재기동 확인'}">✓</span>`
        : (_ur.result === 'unknown'
            ? `<span class="text-gray-500" title="3분 안에 판정할 증거 없음(보고 없음) — 로그 확인">?</span>`
            : `<span class="text-red-400" title="${_ur.cmd==='restart'?'3분 동안 가동시간이 안 끊김 — 재기동 안 됨':'3분 안에 버전이 안 바뀜('+esc(_ur.before)+' 그대로)'}">✗</span>`))
    : '';
  const updaterRow = (pc._updater_state&&pc._updater_state!=='unknown')
    ? `<div class="mt-1 flex items-center gap-1 text-gray-600 whitespace-nowrap overflow-hidden" style="font-size:10px">${macroVer}${macroVer?'<span class="text-gray-800">|</span>':''}<span>업데이터</span><span class="${ucls}">${esc(pc._updater_state)}</span>${uageTxt}${pc._updater_version?`<span class="${uvcls}">v${esc(pc._updater_version)}</span>`:''}${updResultTxt}</div>`
    : '';
  const activeSlot = pc.slot||0;
  const isOnline = (STATUS_CFG[st]||STATUS_CFG.offline).online;
  // ★효율 60% 미만은 빨강 (2026-08-29 주인님)★ — ★온라인 카드만★ 칠한다.
  //   꺼진 PC 는 마지막 값이 그대로 박제돼 있어 전부 빨개지면 신호가 노이즈가 된다.
  const _effLow = (typeof pc.efficiency === 'number') && pc.efficiency < 60 && isOnline;
  // ★[슬롯 캐릭이름] 태그는 2026-08-29 에 뺐다 (주인님: "1캐릭터이름 이것도 없애도될거같아")★
  //   지금 도는 캐릭은 아래 진행 칸의 ▶ 가 이미 노랗게 말한다 — 두 번 말하면서
  //   뱃지 줄을 밀어내 🏹⚔🏰🌀 가 잘렸다. 되살릴 거면 ★뱃지 줄이 아닌 곳★ 에 넣을 것.
  // 완료 스탬프(이모지만 — 색이 신호): 🏹초록=오늘 사냥 완료 / ⚔인디고=계정 각성 0/9 / 🏰보라=일일던전 티켓 소진
  const doneBadges =
    (isHuntDone(pc.daily_progress)?`<span class="done-badge done-hunt" title="오늘 사냥 완료 — 매일 새벽 5시 초기화">🏹</span>`:'') +
    (isAwakenDone(pc.pc_id)?`<span class="done-badge done-awaken" title="각성전 완료 — 계정 각성 티켓 0/9 (수요일 새벽 5시 초기화)">⚔</span>`:'') +
    (isDungeonDone(pc)?`<span class="done-badge done-dungeon" title="일일던전 완료 — 계정 티켓 소진 (수요일 새벽 5시 초기화)">🏰</span>`:'') +
    (isCorridorDone(pc.pc_id)?`<span class="done-badge done-corridor" title="어비스 회랑 완료 — 전 캐릭 남은 회랑 0 (수·토 22시 초기화)">🌀</span>`:'');
  return `<div id="card-${pc.pc_id}"
    class="relative bg-gray-900 rounded-xl p-3 border ${cfg.border} ${cfg.bg}${sel}${pc.banned?' card-out':''} transition-all group cursor-pointer select-none"
    onclick="toggleSelect('${pc.pc_id}',event)"
    oncontextmenu="openCardMenu('${pc.pc_id}',event);return false">
    <div class="flex items-start justify-between mb-2">
      <div class="flex items-center gap-2 min-w-0">
        <span class="drag-handle shrink-0 cursor-grab active:cursor-grabbing text-gray-700 hover:text-gray-400 select-none" style="font-size:14px;line-height:1" title="드래그로 순서 변경">⠿</span>
        <div class="min-w-0">
          <!-- ★뱃지는 PC명과 같은 줄에 고정(shrink-0). 예전엔 flex-wrap 한 줄에
               캐릭터명 태그까지 같이 넣어서, 정보수집으로 캐릭명이 붙는 순간
               🏹⚔🏰 뱃지가 아래로 밀려났다(사용자 지적). 캐릭명은 아랫줄로 분리.★ -->
          <!-- ★이름 줄 = PC명(절대 안 잘림)+🐛+상태만. 나머지 뱃지류(계정칩·완료뱃지·캐릭명)는
               '한 줄'로 아랫줄에(2026-08-15 사용자 3연속 정정: "이름이 짤린다" → "스크린샷은
               이름 옆" → "이름이 또 짤리고 뱃지가 두 줄"). 칩이 이름 줄에 있으면 긴 상태
               문구와 겹쳐 PC명이 'PC...'로 뭉개졌다.★ -->
          <div class="font-bold text-base flex items-center gap-0">
            <!-- ★접미사(PC-20b) 노출 금지(v1.1.424 사용자: "20b 필요없어 그냥 20 하면 되고")
                 — 계정은 아랫줄 [계정 N] 칩이 말한다. 단일 계정 PC는 원래 접미사 없음.★ -->
            <span class="shrink-0">${esc(baseId(pc.pc_id||'')||'?')}</span>${subBadge(pc.pc_id)}
          </div>
        </div>
      </div>
      <!-- 상태 쪽이 양보한다(min-w-0+truncate) — PC명은 shrink-0라 절대 안 잘림 -->
      <div class="flex items-center gap-1 min-w-0">
        <span class="inline-flex items-center gap-1.5 text-base font-bold ${cfg.text} min-w-0">
          <span class="w-3 h-3 rounded-full ${cfg.badge}${pulse} shrink-0"></span>
          <span class="truncate">${_silM?'<span class="text-amber-400 text-xs font-medium">마지막</span> ':''}${cfg.label}</span>${switchStepChip(pc)}${tourChip(pc)}${rotChip(pc, _silM)}${pendChip(pc)}
        </span>
      </div>
    </div>
    <!-- ★★뱃지 줄 — 헤더 ★밖★ 전폭 한 줄 (2026-08-29 주인님)★★
         원문: "스크린샷을 2번째 제일왼쪽으로 내리고 뱃지들나오게 …
                2번째줄에서 오른쪽으로 쌓여가면서 좀 짤리는거같은데"
         ★왜 잘렸나★ 예전 2번째줄은 헤더(flex justify-between) ★안★ 에 있어서
         오른쪽 상태 문구와 폭을 나눠 가졌다. 거기에 [계정N]·[1 캐릭이름] 까지
         얹히니 whitespace-nowrap+overflow-hidden 이 뒤쪽 뱃지를 통째로 잘랐다
         (실측 스샷: 상태가 "사.." 로 뭉개질 만큼 왼쪽이 폭을 먹고 있었다).
         → 헤더 밖 전폭 줄로 빼고, 계정칩·캐릭명은 지웠다(탭·아랫줄이 이미 말한다). -->
    ${pc.banned?`<div class="out-note" title="서버 정지 장부(#276)의 계정입니다 — 매크로는 이 계정으로 사냥·전환하지 않습니다. 아래 값은 마지막으로 보고된 옛 값입니다.">⛔ 비활성 — 이 계정으로는 시작·전환하지 않습니다</div>`:''}
    ${(idvChip||silentChip||bugBadge||doneBadges)?`<div class="flex items-center gap-1 mb-1 whitespace-nowrap overflow-hidden">${idvChip}${silentChip}${bugBadge}${doneBadges}</div>`:''}
    ${pendBar(pc)}
    <div class="grid grid-cols-2 gap-x-4 gap-y-1 text-sm mt-2">
      <div><span class="pv-k">진행도</span> <span class="pv-v">${pc.hunt_progress!=null ? Math.round(pc.hunt_progress)+' %' : '–'}</span></div>
      <div class="whitespace-nowrap"><span class="pv-k">효율</span> <span class="pv-v${_effLow?' pv-bad':''}"${_effLow?' title="효율 60%/h 미만 (주인님 기준). ★텔레그램 알람은 이것과 다른 문턱★ 이라 아직 안 나갑니다 — 알람은 15%/h 미만이 45분 이어질 때입니다"':''}>${pc.efficiency!=null ? pc.efficiency.toFixed(1)+'%/h' : '–'}</span></div>
      <div class="col-span-2"><span class="pv-k">맵</span> <span class="text-gray-100 font-medium">${esc(pc.map_name||'–')}</span></div>
      <div><span class="pv-k">업타임</span> <span class="text-gray-100 font-medium">${fmtSlotUptime(pc.slot_uptime, pc.slot||0, pc.uptime_hours)}</span></div>
      ${pc.server?`<div><span class="pv-k">서버</span> <span class="text-gray-100 font-medium">${esc(pc.server)}</span></div>`:''}
      <div><span class="pv-k">최근</span> <span class="text-gray-100 font-medium">${relSpan(pc.last_active)}</span></div>
      <div><span class="pv-k">사망(30분)</span> <span class="${(pc.deaths_30m||0)>0?'text-red-400 font-bold':'text-gray-100 font-medium'}">${pc.deaths_30m||0}회</span></div>
    </div>
    ${abyssCardLine(pc)}
    ${errHtml?`<div class="mt-2 space-y-0.5">${errHtml}</div>`:''}
    ${buildDailyProgress(pc.daily_progress, activeSlot, pc.chars, pc)}
    ${updaterRow}
    ${acctRow(pc)}
  </div>`;
}

// ★카드 맨 아래 '몇번 계정 · 어떤 아이디 · 서버' 줄(2026-08-15 사용자 지시)★ — 매크로가
//   상태 payload(acct_num/acct_id/acct_nick/acct_server, v1.1.422+)로 보고한다.
//   구버전 매크로는 필드가 없어 줄 자체가 안 뜬다(레이아웃 불변 = 함대 무해).
function acctRow(pc){
  // 멀티계정 PC면 acct 필드(v1.1.422+ 매크로)가 아직 없어도 '몇번 계정'만이라도 표시
  if (!pc.acct_id && !pc.acct_num && !isMultiAcct(pc.pc_id)) return '';
  const n = acctNumOf(pc.pc_id);
  // 자기 카드에 값이 없으면 전 계정 지도에서(v1.1.424) — 접속 안 한 계정도 채워진다
  const maps = groupAcctMaps(baseId(pc.pc_id));
  const id = pc.acct_id || maps.ids[n] || '';
  const srv = maps.servers[n] || pc.acct_server || '';
  const plat = maps.plats[n] || '';
  const pl   = platLabel(plat);
  // ★★NC 는 아이디를 다시 보여준다 (2026-08-23 주인님 지시)★★
  //   원문: "계정1 NC 해가지고 아래 나오는곳에 NC는 아이디 다시 나오게 해놔줘"
  //
  //   ★왜 NC 만 되돌리나★ 2026-08-21 에 계정줄을 아이디→플랫폼으로 바꾼 이유는
  //   '구글이냐 아니냐' 가 한눈에 보여야 해서였다(구글은 CDP 로그인이 구조적으로 막힌다, §C1).
  //   그건 지금도 맞다. 그런데 ★함대 대부분이 NC★ 라 카드가 죄다 'NC' 로 똑같아져서
  //   ★어느 계정인지 구분이 안 되는★ 부작용이 생겼다.
  //   → 소수라서 라벨 자체가 신호인 구글·전화번호는 라벨을 유지하고,
  //     다수라서 라벨이 신호가 못 되는 NC 는 아이디를 보여준다. 대신 작은 'NC' 표식은 남긴다.
  const isNC     = !!(pl && pl.label === 'NC');
  const useId    = (!pl || isNC) && !!id;
  const shown    = useId ? id : (pl ? pl.label : id);
  // ★★맨 아랫줄이 안 보인다 (2026-08-29 주인님: "존더 비비드하게")★★
  //   예전: 11px · 컨테이너 text-gray-500 · 아이디 text-gray-400 · 서버 cyan/80.
  //   전부 반투명·회색이라 카드 배경(#111827)에 묻혔다. → 12px + 불투명 + 굵게.
  const shownCls = useId ? 'text-slate-100' : (pl ? pl.cls : '');
  return `<div class="mt-2 pt-1.5 border-t border-gray-700/70 flex items-center gap-1.5 whitespace-nowrap overflow-hidden" style="font-size:12px">
      <span class="shrink-0 font-bold text-violet-300">🔑 계정 ${n}</span>
      ${isNC ? `<span class="shrink-0 font-bold text-sky-300" style="font-size:10px" title="플랫폼: NC">NC</span>` : ''}
      <span class="truncate font-semibold ${shownCls}" title="${esc(id || plat)}">${esc(shown)}</span>
      ${srv?`<span class="ml-auto shrink-0 srv-chip" title="게임 서버">${esc(srv)}</span>`:''}
    </div>`;
}

// ─── 드래그 순서 관리 ─────────────────────────────────────────────────────────
const DRAG_ORDER_KEY_ON  = 'card_order_online';
const DRAG_ORDER_KEY_OFF = 'card_order_offline';
let dragSrcId = null;
let dragSection = null;

function loadOrder(key) {
  try { return JSON.parse(localStorage.getItem(key)) || []; } catch(e) { return []; }
}
function saveOrder(key, ids) {
  localStorage.setItem(key, JSON.stringify(ids));
}
// ★★카드 순서가 제멋대로 날아가던 이유 (2026-08-18 사용자 지적)★★
//   "카드위치조정하는거 뭐 왜 지멋대로 되냐? 내가 수정해도 지멋대로 날아가는데?"
//
//   원인 두 개가 겹쳐 있었다:
//     ① 순서를 ★온라인/오프라인 두 목록으로 따로★ 저장했다.
//     ② saveCurrentOrder 가 ★그 순간 그 칸에 보이는 카드만★ 담아 통째로 덮어썼다.
//   PC 하나가 오프라인이 되면 오프라인 칸으로 옮겨간다. 그 뒤 온라인 칸에서 카드를
//   한 번만 끌면, 저장된 온라인 순서에서 ★그 PC 가 통째로 지워진다.★ 다시 온라인이
//   되면 '처음 보는 카드'라 맨 뒤에 이름순으로 붙는다.
//   계정 카드(PC-20b/c/d)는 전환마다 온·오프를 오가므로 특히 심했다.
//
//   → ★목록을 하나로 합치고, 저장은 '덮어쓰기'가 아니라 '병합'으로 바꾼다.★
//     지금 안 보이는 카드의 자리는 그대로 두고, 보이는 카드끼리만 자리를 재배치한다.
const DRAG_ORDER_KEY = 'card_order_v2';

// ★★순서의 키는 '계정' 이 아니라 '★PC★' 다 (2026-08-18 사용자 지적)★★
//   "지금 카드겹쳐잇는것때문에 그런가? 자리 안바뀌는거 고쳐봐" — 맞았다.
//   겹친 카드(멀티계정 스택)는 ★지금 활성인 계정 카드★ 를 대표로 세운다. 그래서
//   계정을 전환하면 대표 id 가 PC-20 → PC-20b 로 바뀐다. 순서를 그 id 로 저장하면
//   전환할 때마다 ★처음 보는 카드★ 가 돼 맨 뒤로 밀린다 — 자리가 안 지켜지는 이유.
//   → baseId(PC-20b → PC-20) 를 키로 쓴다. 계정이 뭐든 스택의 자리는 하나다.
function sortByOrder(pcs, key) {
  const order = loadOrder(DRAG_ORDER_KEY);
  const idx = {};
  order.forEach((id,i) => idx[id] = i);
  const k = p => baseId(p.pc_id || '');
  const known = pcs.filter(p => idx[k(p)] !== undefined).sort((a,b) => idx[k(a)] - idx[k(b)]);
  const fresh = pcs.filter(p => idx[k(p)] === undefined).sort((a,b) => k(a).localeCompare(k(b)));
  return [...known, ...fresh];
}

// grid 의 직계 자식 하나 = PC 묶음 하나. 그 자식에서 정렬 키(PC base)를 뽑는다.
//   겹친 카드 → <div id="stack-PC-20">, 한 장짜리 → <div id="card-PC-07">
function gridKeyOf(el) {
  const id = (el && el.id) || '';
  if (id.indexOf('stack-') === 0) return id.slice(6);
  if (id.indexOf('card-') === 0) return baseId(id.slice(5));
  return '';
}

function saveCurrentOrder(gridId, key) {
  const seenB = {};
  const visible = [...document.getElementById(gridId).children]
    .map(gridKeyOf)
    .filter(id => id && !seenB[id] && (seenB[id] = 1));
  if (!visible.length) return;
  const stored = loadOrder(DRAG_ORDER_KEY);
  const merged = stored.slice();
  const slots = [];
  merged.forEach((id,i) => { if (visible.indexOf(id) >= 0) slots.push(i); });
  // 저장된 적 없는 카드는 뒤에 자리를 새로 만든다
  visible.forEach(id => {
    if (merged.indexOf(id) < 0) { merged.push(id); slots.push(merged.length - 1); }
  });
  slots.sort((a,b) => a - b);
  slots.forEach((slot,k) => { merged[slot] = visible[k]; });
  saveOrder(DRAG_ORDER_KEY, merged);
}

// 옛 두 목록(card_order_online / card_order_offline)을 한 번만 합쳐 옮긴다
//   ★즉시 실행하지 않는다★ — baseId 는 한참 아래에 정의돼 있어 호이스팅에만 기대게 된다.
//   블록이 쪼개지는 순간 조용히 깨지므로, 첫 렌더 때 renderCards 가 부른다.
let _orderMigrated = false;
function migrateOrder(){
  if (_orderMigrated) return;
  _orderMigrated = true;
  try {
    if (localStorage.getItem(DRAG_ORDER_KEY)) return;
    const a = JSON.parse(localStorage.getItem('card_order_online')  || '[]') || [];
    const b = JSON.parse(localStorage.getItem('card_order_offline') || '[]') || [];
    const seen = {}, out = [];
    // ★옛 목록엔 계정 id(PC-20b)가 섞여 있다 — base 로 정규화하며 합친다★
    [...a, ...b].forEach(id => {
      const k = baseId(id || '');
      if (k && !seen[k]) { seen[k] = 1; out.push(k); }
    });
    if (out.length) saveOrder(DRAG_ORDER_KEY, out);
  } catch(e) {}
}

function setupDrag(gridId, orderKey) {
  const grid = document.getElementById(gridId);
  if (!grid) return;
  // ★grid 의 ★직계 자식★ 을 끈다 — 겹친 카드는 wrapper 가 자식이다 (2026-08-18)★
  //   예전엔 [id^="card-"] 로 찾아서 스택 안쪽 '앞 카드'만 집혔다. 그래서 앞장만
  //   빠져나가는 것처럼 보이고, 저장 때 wrapper 의 id 가 비어 아무것도 안 남았다.
  [...grid.children].forEach(card => {
    const handle = card.querySelector('.drag-handle');
    if (!handle) return;
    // ★부분 갱신 뒤엔 안 바뀐 카드가 그대로 남는다 — 두 번 묶지 않는다(2026-09-23)★
    if (card._dragBound) return;
    card._dragBound = true;
    card.setAttribute('draggable','false');
    // 핸들에서만 드래그 시작
    handle.addEventListener('mousedown', e => {
      e.stopPropagation();
      card.setAttribute('draggable','true');
      dragSrcId = gridKeyOf(card);
      dragSection = orderKey;
      // ★끌지 않고 놓으면 되돌린다(2026-09-23 반증 B2-3)★ — dragend 는 실제로 끌었을 때만 온다.
      //   예전엔 매 렌더가 카드를 새로 깔아 저절로 지워졌는데, 부분 갱신은 안 바뀐 카드를 그대로 둔다
      //   → 카드 몸통 전체가 끌리고, 나중에 다른 카드를 끌면 이 카드가 옮겨졌다.
      document.addEventListener('mouseup', () => {
        if (card.classList.contains('card-dragging')) return;
        card.setAttribute('draggable','false');
        if (dragSrcId === gridKeyOf(card)) { dragSrcId = null; dragSection = null; }
      }, {once: true});
    });
    handle.addEventListener('click', e => e.stopPropagation());
    card.addEventListener('dragstart', e => {
      if (!dragSrcId) { e.preventDefault(); return; }
      e.dataTransfer.effectAllowed='move';
      e.dataTransfer.setData('text/plain', dragSrcId);
      card.classList.add('card-dragging');
    });
    card.addEventListener('dragend', () => {
      card.setAttribute('draggable','false');
      card.classList.remove('card-dragging');
      grid.querySelectorAll('.card-dragover').forEach(el=>el.classList.remove('card-dragover'));
      dragSrcId=null; dragSection=null;
    });
    card.addEventListener('dragover', e => {
      if (!dragSrcId||dragSection!==orderKey) return;
      e.preventDefault();
      e.dataTransfer.dropEffect='move';
      grid.querySelectorAll('.card-dragover').forEach(el=>el.classList.remove('card-dragover'));
      card.classList.add('card-dragover');
    });
    card.addEventListener('dragleave', () => { card.classList.remove('card-dragover'); });
    card.addEventListener('drop', e => {
      e.preventDefault();
      card.classList.remove('card-dragover');
      const fromId = e.dataTransfer.getData('text/plain');
      const toId = gridKeyOf(card);
      if (!fromId || fromId===toId) return;
      // 끌려온 묶음의 ★직계 자식★ 을 찾는다(스택이면 wrapper, 한 장이면 카드)
      const fromEl = [...grid.children].find(el => gridKeyOf(el) === fromId);
      if (!fromEl) return;
      const rect = card.getBoundingClientRect();
      const after = e.clientY > rect.top + rect.height/2;
      if (after) { card.after(fromEl); } else { card.before(fromEl); }
      saveCurrentOrder(gridId, orderKey);
    });
  });
}

// ─── 멀티계정 카드 스택 (2026-08-15 사용자: "아이디 2개면 카드가 포커게임 카드 여러장처럼
//     겹쳐 보이게 — 3개면 3개, 4개면 4개") ─────────────────────────────────────
// base(물리 PC)별로 계정 카드를 묶어 맨 위 1장 + 뒤에 층층이 엿보이는 레이어로 그린다.
// 맨 위 = 클릭으로 앞세운 카드 > 온라인 카드 > 최근 활동 순. ★전환되면 온라인 카드가 자동으로
// 맨 위가 되므로 '내용도 그 계정 것으로 바뀜'이 저절로 성립(계정마다 pc_id·데이터 분리).★
// 장수 = max(실제 계정 카드 수, 매크로가 보고한 자격증명 계정 수 acct_total).
// 단일 계정 PC는 buildCard 그대로 = 함대 17대 화면 불변.
let stackFront = {};   // base → 사용자가 클릭으로 앞세운 pc_id
let stackLastOn = {};  // base → 마지막으로 관측된 온라인 pc_id (전환 감지 → 고정 자동 해제)
// ★★탭으로 계정을 바꾸면 선택(✔)도 같이 옮긴다 (2026-08-28 적대검증 [높2])★★
//   카드는 top 한 장만 그려진다. 계정2 카드를 고른 채 탭「1」로 옮기면 selectedPcs
//   에는 PC-20b 가 남는데 화면엔 ✔ 가 없다 → 하단 바는 "1개 선택" 인데 어디가 골라졌는지
//   안 보이고, 그 상태로 명령을 누르면 ★안 보이는 카드로 나간다.★
//   탭이 생겨 계정 전환이 쉬워진 만큼 훨씬 자주 난다.
function stackShow(base, pcid){
  [...selectedPcs].forEach(id => {
    if (baseId(id) === base && id !== pcid) { selectedPcs.delete(id); selectedPcs.add(pcid); }
  });
  stackFront[base] = pcid;
  renderCards();
  try { updateSelBar(); } catch(e) {}
}
// ═══════════════════════════════════════════════════════════════════════════
// ★★계정 탭 (2026-08-28 주인님 지시 — 직접 그린 그림 그대로)★★
//   ┌─┬─┐
//   │1│2│      ← 카드 ★위★ 에 번호 탭. 지금 보는 계정이 진하다.
//   ├─┴──────┐
//   │  카드   │
//   └────────┘
//   ★계정이 1개여도 「1」 탭을 그린다★ — 주인님: "한개만있어도 1 표시하게끔하면
//   다 카드 높낮이도 같을거고". 탭 줄이 항상 32px 이고, .acct-stack 이 grid 라
//   안쪽 카드까지 stretch 가 전달된다(적대검증 [높1] 수리).
//
//   ★예전 방식(.stack-layer)을 왜 버렸나★
//     · 누를 자리가 높이 16px 짜리 가로 띠였다 — 주인님: "버튼 누르기도 좇같고"
//     · padding-top 이 18px×(계정수-1) 이라 ★계정 수마다 카드 높이가 달랐다★
//
//   ★wrapper id 는 그대로 stack-<base> 다 (2026-08-18 사고)★ — 없으면 드래그가
//   wrapper 가 아니라 안쪽 앞 카드를 집어 "앞장만 넘어가고 원래대로 돌아오는" 버그가
//   난다. gridKeyOf() 가 stack- / card- 둘 다 읽으므로 ★한 장짜리도 wrapper 로 감싼다★
//   (그래야 탭 줄이 붙고 높이가 같아진다).
// ═══════════════════════════════════════════════════════════════════════════
function buildStack(s){
  const maps = groupAcctMaps(s.base);
  // ★★번호가 겹치거나 비어도 ★보고 있는 카드★ 는 반드시 탭을 갖는다 (적대검증 치1)★★
  //   초판은 byNum[acctNumOf(...)] = p 로 ★덮어썼다.★ 두 카드가 같은 번호를 내면
  //   (acctNumOf 는 접미사 우선, currentAcctNum 은 acct_num 우선 — 우선순위가 다르다)
  //   하나가 탭에서 사라지고, 그게 하필 s.top 이면 활성 탭이 0개가 된다.
  //   그 상태에서 다른 탭을 누르면 stackFront 가 고정돼 ★영영 못 돌아온다.★
  //   → ①먼저 온 카드가 이긴다 ②top 은 자기 번호 자리를 강제로 차지한다
  //     ③탭 개수는 실제 카드 번호의 최대값까지 넓힌다(띄엄띄엄 1·4 도 담기게)
  const byNum = {};
  s.list.forEach(p => { const k = acctNumOf(p.pc_id); if (!byNum[k]) byNum[k] = p; });
  const topNum = acctNumOf(s.top.pc_id);
  byNum[topNum] = s.top;
  // ★총 계정 수는 ★자격증명(acct_ids)★ 도 같이 봐야 한다★ — 옛 매크로는 acct_total 을
  //   안 보내므로 카드 수만 세면 「계정 5개인데 탭 2개」가 된다.
  const idNums = Object.keys(maps.ids || {})
      .filter(k => String((maps.ids || {})[k] || '').trim())
      .map(k => parseInt(k, 10)).filter(n => n >= 1 && n <= MAX_ACCT);
  const hiNum = Math.min(MAX_ACCT,
      Math.max(1, s.n, topNum, ...idNums, ...s.list.map(p => acctNumOf(p.pc_id))));
  const tabItems = [];                 // ★#456★ 정지(OUT) 탭은 활성 탭 뒤로(outLast)
  const outSet = outSlotsOf(s.base);
  for (let k = 1; k <= hiNum; k++) {
    const g = byNum[k];
    // ★은퇴한 카드 번호는 회색 탭조차 안 그린다(2026-09-22, 주인님 「회색 카드 다 없애라」)★
    //   카드가 없는(g 없는) 자리만 거른다 — 실제로 도는 카드가 있으면(g 있음) 은퇴 대상이
    //   아닐 것이므로 건드리지 않는다(방어적 스코프).
    if (!g && RETIRED.has(k === 1 ? s.base : s.base + ACCT_LABELS[k-1])) continue;
    const cur = !!g && g.pc_id === s.top.pc_id;
    const on = g ? ((STATUS_CFG[g.status||'offline']||STATUS_CFG.offline).online) : false;
    // 접미사 pc_id 대신 아이디(전 계정 지도)로 — "20b" 노출 금지(v1.1.424 사용자)
    const gid = (g && g.acct_id) || maps.ids[k] || '';
    const plat = (maps.plats||{})[k] || '';
    const idTxt = (String(plat).indexOf('구글') >= 0) ? '구글' : gid;
    const out = outSet.has(k);   // #276 정지 슬롯(카드가 없어도) — #456 outSlotsOf 한 곳
    const stTxt = out ? STATUS_CFG.banned.label : (g ? (cardCfg(g).label || '') : '');
    const rot = g ? (g._rot || '') : '';
    const tip = g
      ? `계정 ${k}${idTxt?' · '+idTxt:''} · ${stTxt}${out?' · 비활성(시작·전환 안 함)':''}${rot?' · 🔁 순환중':''}`
        + (cur ? ' (지금 보는 계정)' : ' — 누르면 이 계정 카드를 봅니다')
      : `계정 ${k}${idTxt?' · '+idTxt:''}${out?' · '+stTxt:' — 아직 카드가 없습니다(자격증명만 등록됨)'}`;
    // ★★사냥 다 끝난 계정은 탭에 ★초록 ✓★ (2026-08-29 주인님)★★
    //   원문: "계정이 사냥이 다끝나면 … 카드위에 숫자 1 V 이런식으로 초록색 체크"
    //   판정은 카드의 🏹 뱃지와 ★같은 함수★(isHuntDone) — 두 곳이 다르게 말하면 안 된다.
    //   ★카드가 없는 계정(acct-tab-none)은 판정 자체가 불가★ 라 아무 표시도 안 한다.
    const hdone = !!(g && isHuntDone(g.daily_progress));
    const cls = 'acct-tab' + (cur ? ' acct-tab-on' : '') + (g ? '' : ' acct-tab-none')
              + (hdone ? ' acct-tab-done' : '') + (out ? ' acct-tab-out' : '');
    const dot = on ? `<i class="tdot${rot?' tdot-rot':''}"></i>` : '';
    const chk = hdone ? `<i class="tchk">✓</i>` : '';
    const click = (g && !cur)
      ? ` onclick="event.stopPropagation();closeCardMenu();stackShow('${s.base}','${g.pc_id}')"` : '';
    tabItems.push({out, html: `<button type="button" class="${cls}"${click} title="${esc(tip)}${hdone?' · 오늘 사냥 완료':''}">${k}${out?'<i class="tout">OUT</i>':''}${chk}${dot}</button>`});
  }
  const tabs = outLast(tabItems).map(x => x.html).join('');
  // ══════════════════════════════════════════════════════════════════════
  // ★★총 ★캐릭★ 수 배지 (2026-08-28 주인님)★★
  //   주인님: "계정수가 아니라 ★캐릭수★ 를 적어야하는데"
  //   근거는 `acct_names` — 매크로가 info.txt 에서 읽어 보고하는
  //   ★{계정번호: {슬롯: 캐릭이름}} 전 계정 지도★ 다. 실측(PC-03):
  //     {"1":{6명}, "2":{2명}, "3":{2명}}  → 총 10캐릭
  //   ★같은 물리 PC 의 모든 카드가 같은 지도를 들고 있다★ 그래서 지금 보는 계정이
  //   어느 것이든 총계가 같다 = 탭을 눌러도 배지가 안 흔들린다.
  //   ★폴백★ 지도가 없으면(옛 매크로/수집 전) 카드별 daily_progress 길이를 더한다.
  //     그건 ★카드가 있는 계정만★ 세므로 실제보다 작을 수 있어 앰버로 알린다.
  // ══════════════════════════════════════════════════════════════════════
  const _cg = groupChars(s.list);          // ★#451★ 전광판과 같은 한 함수(§A12)
  let nChar = _cg.n, nCharAcct = _cg.accts + (_cg.outAccts || 0);     // OUT 계정은 «정보 있음» 으로 본다(갭 문구용)
  let charGap = '';
  if (!_cg.fromMap) {                // 지도가 없다 → 카드에서 센다(모자랄 수 있다)
    charGap = '캐릭 이름 정보가 없어 ★카드에 보인 슬롯만★ 셌습니다 (정보수집을 돌리면 정확해집니다)';
  } else if (nCharAcct < hiNum) {
    charGap = `계정 ${hiNum}개 중 ★${nCharAcct}개만★ 캐릭 정보가 있습니다 `
            + `(나머지는 정보수집이 안 됐거나 info.txt 에 캐릭 이름이 비어 있습니다)`;
  }
  const totTip = `이 PC 의 ★총 캐릭 ${nChar}명★ · 계정 ${hiNum}개`
    + (_cg.out > 0 ? ` · 정지(OUT) 계정 캐릭 ${_cg.out}명 제외` : '')
    + (idNums.length && idNums.length !== hiNum ? ` (아이디 등록 ${idNums.length}개)` : '')
    + (charGap ? ` \u2014 ${charGap}` : '');
  const total = `<span class="acct-total${charGap ? ' acct-total-gap' : ''}" `
    + `title="${esc(totTip)}">캐릭 ${nChar}</span>`;
  return `<div id="stack-${s.base}" class="acct-stack">
    <div class="acct-tabs">${tabs}${total}</div>
    <div class="acct-body relative">${buildCard(s.top)}</div></div>`;
}

// 격자 부분 갱신 — items 순서대로 [{key, html}]. 같은 key 의 html 이 그대로면 그 DOM 을 ★건드리지 않는다★.
//   바뀐 것만 새 노드로 바꾸고, 순서가 다르면 옮기고, 없어진 것은 뺀다. 한 뿌리 요소가 아닌
//   html 이 섞이면 예전처럼 통째로 깐다(안전판). 반환 = 갈아끼운·뺀 노드 수(계측용).
let RENDER_STATS = {calls: 0, replaced: 0, kept: 0, full: 0};
// 「N초 전」 칸(relSpan)은 시각 값·글자를 비교에서 뺀다 — 하트비트마다 last_active 가 바뀌어도 카드는 남긴다.
//   남긴 카드는 새 HTML 의 시각 값을 ★같은 순서로★ 옮겨 적고 글자를 다시 쓴다(정규화가 같으면 칸 수·순서도 같다).
// ★B-CQ9★ 대기 명령 칩·막대(data-pt)의 글자(경과 초)도 뺀다 — 키(data-pt 값)는 남긴다(pendKey 설명).
const _rkNorm = h => String(h).replace(/data-rt="[^"]*">[^<]*/g, 'data-rt="">').replace(/(data-pt="[^"]*">)[^<]*/g, '$1');
const _rkUnesc = v => v.replace(/&quot;/g,'"').replace(/&#39;/g,"'").replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&amp;/g,'&');
function _rkTick(el, html){
  const vals = [...String(html).matchAll(/data-rt="([^"]*)"/g)].map(m => _rkUnesc(m[1]));
  el.querySelectorAll('[data-rt]').forEach((e, i) => {
    if (i < vals.length && e.dataset.rt !== vals[i]) e.dataset.rt = vals[i];
    const t = relTime(e.dataset.rt); if (e.textContent !== t) e.textContent = t;
  });
}
function reconcileGrid(grid, items){
  RENDER_STATS.calls++;
  const tpl = document.createElement('template');
  const cur = new Map();
  let clean = true;
  [...grid.children].forEach(el => { const k = el.dataset ? el.dataset.rk : null; if (k && !cur.has(k)) cur.set(k, el); else clean = false; });
  const fresh = items.map(it => {
    const old = clean ? cur.get(it.key) : null;
    const norm = _rkNorm(it.html);
    if (old && old._rkHtml === norm) { RENDER_STATS.kept++; _rkTick(old, it.html); return old; }
    tpl.innerHTML = String(it.html).trim();
    if (tpl.content.childElementCount !== 1) return null;
    const el = tpl.content.firstElementChild;
    el.dataset.rk = it.key; el._rkHtml = norm;
    RENDER_STATS.replaced++;
    return el;
  });
  if (!clean || fresh.some(x => !x)) {
    RENDER_STATS.full++;
    grid.innerHTML = items.map(it => it.html).join('');
    [...grid.children].forEach((el, i) => { if (items[i]) { el.dataset.rk = items[i].key; el._rkHtml = _rkNorm(items[i].html); } });
    return items.length;
  }
  const keep = new Set(fresh);
  let changed = 0;
  [...grid.children].forEach(el => { if (!keep.has(el)) { el.remove(); changed++; } });
  let prev = null;
  fresh.forEach(el => {
    const want = prev ? prev.nextElementSibling : grid.firstElementChild;
    if (want !== el) { grid.insertBefore(el, want); changed++; }
    prev = el;
  });
  return changed;
}

function renderCards() {
  migrateOrder();          // 옛 순서 목록 1회 이관(baseId 정의 뒤에 안전하게)
  // ★PC-TEST 는 화면에 안 띄운다 (2026-08-20 사용자: "거슬린다")★
  //   배포 검증이 pc_id=PC-TEST 로 /check 를 때리면서 카드가 생긴다. 지워도 다음
  //   검증 때 또 생기므로 ★렌더 단계에서 거른다★ (전광판 합계에서도 같이 빠진다).
  const pcs = Object.values(state)
    .filter(p => !isFakePc(p.pc_id))   // PC-DEMO 도(2026-09-23 — 전광판 모집단을 dkSubCount·서버와 같게)
    .sort((a,b)=>(a.pc_id||'').localeCompare(b.pc_id||''));
  const groups = {};
  pcs.forEach(p => { const b = baseId(p.pc_id||''); (groups[b] = groups[b] || []).push(p); });
  const isOn = p => (STATUS_CFG[p.status||'offline']||STATUS_CFG.offline).online;
  const stacks = Object.entries(groups).map(([b, list]) => {
    // ★계정이 실제로 바뀌면(온라인 카드가 달라지면) 수동 고정(stackFront)을 자동 해제★ —
    //   "전환하면 알아서 그 카드로 바뀌는 거지?"(2026-08-15 사용자)가 수동 고정보다 우선.
    //   고정은 같은 세션 안에서 뒷계정 데이터를 잠깐 볼 때만 유지된다.
    const onNow = (list.find(isOn) || {}).pc_id || '';
    if (stackLastOn[b] !== onNow) { delete stackFront[b]; stackLastOn[b] = onNow; }
    let top = list.find(p => p.pc_id === stackFront[b]);
    if (!top) top = list.find(isOn)
      || list.slice().sort((x,y)=>String(y.last_active||'').localeCompare(String(x.last_active||'')))[0];
    const n = Math.min(MAX_ACCT, Math.max(list.length, ...list.map(p => p.acct_total || 1)));
    return {base: b, list, top, n, online: list.some(isOn)};
  });
  // ★★오프라인 카드를 아래로 내리지 않는다 (2026-08-20 사용자 지시)★★
  //   원문: "오프라인이면 밑으로 내려가잖아 앞으로 그렇게하지말고 ★온라인 자리에 그대로
  //          놔두고 오프라인으로 명시만★ 해놓는걸로하자 오히려 헷갈리네"
  //   ★왜 헷갈렸나★ 카드가 자리를 옮기면 "20번이 어디 갔지" 를 매번 다시 찾아야 한다.
  //   PC 는 물리적으로 고정된 물건인데 화면에서만 돌아다니면 위치 기억이 무용지물이 된다.
  //   → 한 격자에 전부 두고 ★순서를 고정★ 한다. 죽었다는 건 카드 색·뱃지가 말한다.
  //   섹션/격자 자체는 남겨둔다(HTML·드래그 코드 건드리지 않음) — 비워서 숨긴다.
  const byTop = arr => { const m={}; arr.forEach(s=>m[s.top.pc_id]=s); return m; };
  const am = byTop(stacks);
  const all = sortByOrder(stacks.map(s=>s.top), DRAG_ORDER_KEY_ON).map(t=>am[t.pc_id]);
  const offCnt = stacks.filter(s=>!s.online).length;
  const go  = document.getElementById('grid-online');
  const gof = document.getElementById('grid-offline');
  // ★바뀐 카드만 갈아끼운다(2026-09-23 반응속도 2단계)★ — 예전엔 보고가 올 때마다 격자 전체를
  //   innerHTML 로 새로 깔아 스크롤 위치·열린 메뉴·입력 포커스·호버가 매번 날아갔다.
  if (all.length) reconcileGrid(go, all.map(s => ({key: s.base, html: buildStack(s)})));
  else { go.innerHTML = '<div class="text-gray-700 text-sm col-span-full text-center py-10">매크로 연결 없음</div>'; }
  gof.innerHTML = '';
  document.getElementById('online-count').textContent  = `(${all.length - offCnt}/${all.length})`;
  document.getElementById('offline-count').textContent = `(${offCnt})`;
  document.getElementById('offline-section').classList.add('hidden');
  refreshSummary(pcs);
  document.getElementById('pc-count').textContent = `PC ${pcs.length}대`;
  setupDrag('grid-online',  DRAG_ORDER_KEY_ON);
  setupDrag('grid-offline', DRAG_ORDER_KEY_OFF);
  try{ dkApplyBleed(); }catch(e){}   // 커맨드 덱: 이상 카드만 윗면 빛샘 (실패해도 화면은 멀쩡)
  try{ dkHero(); }catch(e){}         // 커맨드 덱: 히어로 요약 (기존 전광판은 그대로)
  // ★★사냥 탭 실시간 갱신 (2026-08-28 주인님 지시 "실시간으로")★★
  //   사냥 탭은 charTableData 가 아니라 ★state★ 를 본다. state 가 바뀌면 renderCards 가
  //   불리므로 여기에 붙여야 '실시간' 이 된다 — loadCharTable 쪽 훅(정보수집 갱신)만으로는
  //   ★사냥 상태가 바뀌어도 탭이 안 움직인다.★
  //   ★모달이 닫혀 있으면 아무 일도 안 한다★ (던전 탭 훅과 같은 규약)
  //   try 로 감싼 이유: aiFilter 는 let 이라 이 함수가 그 선언보다 먼저 불리면 TDZ 에러가
  //   난다. 화면 전체를 죽이느니 이 탭만 조용히 건너뛴다.
  try {
    const _am = document.getElementById('ai-modal');
    if (_am && !_am.classList.contains('hidden') && aiFilter === 'hunt') renderAiHunt();
  } catch(e) {}
}

function fmtKinaKor(n) {
  if (!n || n === 0) return '0';
  const eok = Math.floor(n / 100000000);
  const man = Math.floor((n % 100000000) / 10000);
  if (eok > 0 && man > 0) return `${eok}억 ${man.toLocaleString()}만`;
  if (eok > 0) return `${eok}억`;
  if (man > 0) return `${man.toLocaleString()}만`;
  return n.toLocaleString();
}

function parseOddEnergy(str) {
  // "300(+1,195)/840" → 300 + 1195 = 1495
  if (!str) return 0;
  const m = str.match(/^([\d,]+)(?:\(\+([\d,]+)\))?/);
  if (!m) return 0;
  const a = parseInt(m[1].replace(/,/g,''), 10) || 0;
  const b = m[2] ? parseInt(m[2].replace(/,/g,''), 10) : 0;
  return a + b;
}

// ★#451 (2026-10-05 주인님 「전광판 캐릭터수 맨날 바뀐다」 · 「지금 아웃시킨거 제외하고」)★ 한 물리 PC(묶음) 의 캐릭 수 — 카드 배지와 전광판이 ★같은 함수★ (§A12).
//   정지(OUT) 슬롯(banned_slots, 묶음 카드들의 합집합 — 계정 탭 OUT 과 같은 목록)의 계정은 세지 않는다. 뺀 수는 out 으로 돌려준다.
//   정본 = 묶음 안 모든 카드의 acct_names 를 합친 «전 계정 지도»({계정번호:{슬롯:캐릭이름}}, info.txt 출처) 의 이름 있는 칸 수.
//   카드가 no_account/정지로 비워지거나 순환으로 계정이 바뀌어도 지도는 그대로라 숫자가 안 흔들린다.
//   지도가 없을 때만(옛 매크로·수집 전) 카드의 daily_progress(없으면 chars) 길이를 계정번호별 최대로 더한다 — 모자랄 수 있다.
//   → {n, accts, fromMap, out, outAccts}
// ★2026-11-22★ 전 계정 지도 — 가장 최근에 갱신된 카드가 이긴다(멈춘 뒷카드의 낡은 명단이 덮어쓰지 않게). 서버 _fv_amap 과 같은 규칙.
function groupAmap(list){
  const fresh = p => String((p && (p._char_collected_at || p._updated_at)) || '');
  const map = {};
  (list || []).slice().sort((a, b) => fresh(a) < fresh(b) ? -1 : fresh(a) > fresh(b) ? 1 : 0)
    .forEach(p => Object.assign(map, (p && p.acct_names) || {}));
  return map;
}
function groupChars(list){
  const map = groupAmap(list);
  const banned = new Set();                         // ★정지(OUT) 슬롯(2026-10-05 주인님 «지금 아웃시킨거 제외하고»)★ — 계정 탭 OUT 과 같은 목록
  (list || []).forEach(p => {
    ((p && p.banned_slots) || []).forEach(x => banned.add(String(x)));
  });
  let n = 0, accts = 0, out = 0, outAccts = 0;
  for (const k of Object.keys(map)) {
    const cnt = Object.values(map[k] || {}).filter(v => String(v || '').trim()).length;
    if (cnt <= 0) continue;
    if (banned.has(String(k))) { out += cnt; outAccts++; continue; }      // OUT 계정의 캐릭은 세지 않는다(몇 명 뺐는지만 남긴다)
    n += cnt; accts++;
  }
  if (n + out > 0) return {n, accts, fromMap: true, out, outAccts};    // 전부 OUT 이어도 지도가 있으니 폴백으로 가지 않는다(0)
  const seen = {};
  (list || []).forEach(p => { const k = acctNumOf((p && p.pc_id) || '');
    const c = ((p && p.daily_progress) || []).length || ((p && p.chars) || []).length;
    if (banned.has(String(k))) { out += c; return; }
    seen[k] = Math.max(seen[k] || 0, c); });
  const fb = Object.values(seen).reduce((a, b) => a + b, 0);
  return {n: fb, accts: Object.keys(seen).filter(k => seen[k] > 0).length, fromMap: false, out, outAccts: 0};
}

// ★2026-11-22 «완료 69 인데 13 남았다»★ 한 묶음의 «오늘 끝낸 캐릭» — 분모(groupChars)와 같은 모집단(이름 있는 칸 ∧ 정지 아님). 서버 _fv_group_done 과 같은 규칙.
function groupDone(list){
  const map = groupAmap(list), banned = new Set();
  (list || []).forEach(p => { ((p && p.banned_slots) || []).forEach(x => banned.add(String(x))); });
  const fromMap = groupChars(list).fromMap;
  let n = 0;
  (list || []).forEach(p => {
    const k = String(acctNumOf((p && p.pc_id) || ''));
    if (banned.has(k)) return;
    const names = map[k] || {};
    ((p && p.daily_progress) || []).forEach(c => {
      if (!dpDone(c)) return;
      if (fromMap && !String(names[String(c.slot)] || '').trim()) return;
      n++;
    });
  });
  return n;
}

function refreshSummary(pcs) {
  const c={online:0,offline:0,completedPcs:0,onlineChars:0,completedChars:0,totalKina:0};
  const seenPc = new Set();
  const dungeonLeft = new Set();   // 일일던전(계정 티켓) 안 끝난 PC — 오프라인 포함(계정 기준)
  pcs.forEach(p=>{
    const s=p.status||'offline';
    const isOnline = (STATUS_CFG[s]||STATUS_CFG.offline).online;
    if(isOnline) c.online++; else c.offline++;
    // ★계정 없음은 「안 끝남」 집계에도 안 넣는다(2026-09-23)★ — 할 계정이 없으므로
    //   '아직 못 끝냄'이 아니다. isDungeonDone 이 false(dungeon_done_at 비움)라고 넣으면
    //   완주 집계가 흐려진다(오늘 처음 화면과 같은 부류의 사고).
    if(!isDungeonDone(p) && s !== 'no_account') dungeonLeft.add(p.pc_id);
    const dp = p.daily_progress||[];
    if(dp.length>0 && dp.every(dpDone)) c.completedPcs++;
    // ★캐릭터 수 집계(2026-08-07)★ — 전광판은 대수가 아니라 캐릭터 수를 보여준다.
    //   캐릭 수는 daily_progress 길이(=슬롯 수)가 정본, 아직 없으면 chars 목록으로 보완.
    const nChars = dp.length || ((p.chars && p.chars.length) || 0);
    if(isOnline) c.onlineChars += nChars;   // ↓ 아래에서 '뒷카드 포함'으로 다시 계산한다
    // (completedChars 는 아래 묶음 루프에서 groupDone 으로 — 분모와 같은 모집단, 2026-11-22)
    // 창고키나: PC별 1회만 합산 (창고 공유 → 중복 방지)
    if(p._total_kina && !seenPc.has(p.pc_id)) {
      seenPc.add(p.pc_id);
      c.totalKina += p._total_kina;
    }
  });
  // ★★온라인 캐릭터 수는 '뒷카드까지' 센다 (2026-08-18 사용자 지적)★★
  //   "온라인 캐릭터 갯수가 안맞네? 뒤에카드까지포함해서 갯수맞춰야지"
  //   멀티계정 PC 는 활성 계정 카드만 online 이고, 나머지 계정 카드는 status=
  //   'other_account'(online:false) 라 캐릭터 집계에서 통째로 빠졌다. 하지만 그 PC 는
  //   켜져 있고 그 계정들의 캐릭터도 오늘 돌 대상이다 — 자리(PC)가 하나면 캐릭터도
  //   묶음 전체를 세야 숫자가 맞는다.
  //   → PC 묶음(baseId) 중 ★하나라도 온라인이면★ 그 묶음의 전 계정 캐릭터를 더한다.
  {
    const grp = {};
    pcs.forEach(p => {
      const b = baseId(p.pc_id || '');
      (grp[b] = grp[b] || []).push(p);
    });
    // ★★온라인 여부로 묶음을 건너뛰지 않는다 (2026-08-22 주인님 지시)★★
    //   주인님: "온라인캐릭터 말고 문구를 캐릭터로 바꾸고 카드 뒤의 캐릭터들도
    //            모두포함해서 집계를 하도록하게해"
    //   ★무엇이 틀렸나★ 뒷카드(other_account)는 이미 합치고 있었는데, 그 앞에
    //   `anyOn` 게이트가 있어서 ★묶음에 온라인 카드가 하나도 없으면 통째로 건너뛰었다.★
    //   실측(2026-08-22 16:1x): 표시 122 / 실제 153 — 차이 31.
    //     PC-17(6) · PC-19(9) · PC-20(8) · PC-21(8) 이 빠졌다.
    //     직원분들이 대시보드에서 끈 PC 들이라 카드가 전부 offline/other_account 였다.
    //   ★이 숫자는 '지금 몇 대가 켜져 있나' 가 아니라 '내가 굴리는 캐릭이 몇인가' 다.★
    //   PC 를 껐다고 캐릭터가 사라지는 게 아니므로 온라인 여부와 무관하게 전부 센다.
    //   (대수 정보는 아래 '온라인' 섹션 헤더와 이 칸 툴팁에 그대로 남는다)
    //   ★#451★ 묶음별로 groupChars(전 계정 지도) — 카드 합산(비워진 카드가 빠져 100 vs 149 로 흔들렸다)은 지도 없는 묶음의 폴백만.
    let n = 0, fbPcs = 0, mapPcs = 0, outN = 0, doneN = 0;
    Object.values(grp).forEach(list => {
      const cg = groupChars(list);
      n += cg.n; outN += cg.out || 0;
      doneN += groupDone(list);
      if (cg.fromMap) mapPcs++; else if (cg.n > 0) fbPcs++;
    });
    c.onlineChars = n;
    c.completedChars = doneN;
    c._charSrc = {mapPcs, fbPcs, outN};
  }
  // 오드에너지 + 각성전 티켓 + 거래키나 합산 (charTableData 기준, 거래키나는 캐릭터별 소지라 전 캐릭 합산)
  let totalOdd = 0, totalAwaken = 0, awakenSeen = false, totalTrade = 0, tradeSeen = false;
  charTableData.forEach(r => {
    totalOdd += parseOddEnergy(r.odd_energy);
    // 빈 문자열은 「못 읽음」 — 서버 _fv_char_agg 의 _seen 과 같은 뜻(2026-09-23 반증 B6)
    if (r.trade_kina != null && r.trade_kina !== '') { tradeSeen = true; totalTrade += (Number(r.trade_kina) || 0); }
  });
  // ★각성전은 계정 값(슬롯마다 반복)이라 캐릭 합이 아니라 PC(카드)당 한 번(2026-11-16)★ — 서버 _fv_char_agg 와 같은 뜻
  for (const v of awakenByPc(charTableData).values()) { awakenSeen = true; totalAwaken += v; }
  const elOn = document.getElementById('cnt-online');
  elOn.textContent = c.onlineChars;
  // 숫자는 '전체 캐릭터', 대수 정보는 툴팁에 남긴다 (온라인/오프라인 구분은 여기서 확인)
  elOn.title = `전체 캐릭터 ${c.onlineChars}명 — 뒷카드(다른 계정)·오프라인 PC 포함`
             + ` / PC 온라인 ${c.online}대 · 오프라인 ${c.offline}대`
             + (c._charSrc.outN ? ` / ★정지(OUT) 계정 캐릭 ${c._charSrc.outN}명 제외★` : '')
             + ` / 출처: 계정별 캐릭 명단(info.txt) ${c._charSrc.mapPcs}대` + (c._charSrc.fbPcs ? ` · 명단 없어 카드 합산으로 센 PC ${c._charSrc.fbPcs}대(모자랄 수 있음)` : '');
  // ★#454 캐릭터·완료 칸도 서버값이 최종값★ (char_total·chars_done = 서버 _fv_group_chars/_dp_done — 화면 groupChars/dpDone 과 같은 규칙).
  //   서버가 아직 안 준 첫 화면(또는 옛 서버)만 위에서 센 화면 계산.
  const ssC = serverSum();
  if (ssC && typeof ssC.char_total === 'number') {
    c.onlineChars = ssC.char_total;
    elOn.textContent = c.onlineChars;
    elOn.title = `전체 캐릭터 ${c.onlineChars}명 — 뒷카드(다른 계정)·오프라인 PC 포함`
               + ` / PC 온라인 ${c.online}대 · 오프라인 ${c.offline}대`
               + (ssC.chars_out ? ` / ★정지(OUT) 계정 캐릭 ${ssC.chars_out}명 제외★` : '')
               + ` / 출처: 서버(계정별 캐릭 명단 ${ssC.chars_map_pcs}대` + (ssC.chars_fb_pcs ? ` · 카드 합산 폴백 ${ssC.chars_fb_pcs}대(모자랄 수 있음)` : '') + ')'
               + ' — ' + serverSumNote();
  }
  // ★서버값 있으면 그게 최종값(2026-09-23, §A12)★ — /api/fv/snapshot 과 같은 계산.
  //   아직 안 왔으면(첫 화면) 클라 계산을 폴백으로 보여준다.
  //   ★서버 합계는 「한 카드도 못 읽은 칸」을 null 로 준다(반증 #2)★ — 0 과 모름을 가른다.
  //   ★#454: 낡아도 서버값을 버리지 않는다★ — 마지막 서버값 유지, 화면 계산은 첫 /summary 전에만(serverSum 머리 주석).
  const ss = serverSum();
  const ssNote = serverSumNote();
  const elOdd = document.getElementById('cnt-odd-energy');
  elOdd.textContent = ss
    ? (ss.odd_energy > 0 ? ss.odd_energy.toLocaleString() : '–')
    : (totalOdd > 0 ? totalOdd.toLocaleString() : '–');
  elOdd.title = ssNote;
  const elAw = document.getElementById('cnt-awakening');
  elAw.textContent = ss
    ? (ss.awakening_ticket != null ? ss.awakening_ticket.toLocaleString() : '–')
    : (awakenSeen ? totalAwaken.toLocaleString() : '–');
  elAw.title = ssNote;
  const elTr = document.getElementById('cnt-trade-kina');
  elTr.textContent = ss
    ? (ss.trade_kina != null ? fmtKinaKor(ss.trade_kina) : '–')
    : (tradeSeen ? fmtKinaKor(totalTrade) : '–');
  elTr.title = ssNote;
  // ★#454 일일던전 남음도 서버값이 최종(totals.dungeon_left — isDungeonDone 과 같은 규칙, 마지막 서버값 유지)★ 서버가 아직 안 준 첫 화면만 화면 계산
  const ssD = serverSum();
  document.getElementById('cnt-dungeon-left').textContent = (ssD && typeof ssD.dungeon_left === 'number') ? String(ssD.dungeon_left) : (pcs.length ? String(dungeonLeft.size) : '–');
  const elDone = document.getElementById('cnt-completed');
  if (ssC && typeof ssC.chars_done === 'number') { c.completedChars = ssC.chars_done; c.completedPcs = ssC.pcs_done || 0; }     // #454 서버값이 최종
  elDone.textContent = c.completedChars;
  elDone.title = `오늘 사냥을 끝낸 캐릭터 ${c.completedChars}명 · 전 캐릭 완료한 PC ${c.completedPcs}대 (새벽 5시 초기화)`
    + (ssC && typeof ssC.chars_done === 'number' ? ' — ' + serverSumNote() : '');
  const elTk = document.getElementById('cnt-total-kina');
  elTk.textContent = ss ? fmtKinaKor(ss.total_kina || 0) : fmtKinaKor(c.totalKina);
  elTk.title = ssNote;
  // ★히어로가 ★같은 값★ 을 쓰게 넘겨둔다 (2026-08-29)★ — 따로 더하면 전광판과 갈린다.
  //   renderCards 안에서 refreshSummary 가 dkHero 보다 먼저 불린다(4389 → 4394).
  DK_SUM.kina  = ss ? (ss.total_kina || 0) : c.totalKina;
  DK_SUM.trade = ss ? (ss.trade_kina != null ? ss.trade_kina : null) : (tradeSeen ? totalTrade : null);
  try { renderAbyssTiles(ss, ssNote); } catch(e){ console.error('renderAbyssTiles', e); }
}

// ★어비스 수익 두 칸 (2026-09-23 주인님 장부 #104)★ — ★서버값만★ 쓴다. 「오늘」 은 서버가 PC 마다
//   구간(since)을 은행에 쌓은 값이라 화면에서 다시 셀 재료가 없다. 서버값이 없거나 낡았으면(60초)
//   「측정 대기」 — ★0 으로 칠하지 않는다★(모름 ≠ 0).
function renderAbyssTiles(ss, note){
  const a = ss && ss.abyss;
  const $ = id => document.getElementById(id);
  const tEl = $('cnt-abyss-today'), rEl = $('cnt-abyss-rate'), sub = $('cnt-abyss-rate-sub'), tile = $('tile-abyss-rate');
  if (a && a.red_rate != null)
    ABYSS_TH = {red_rate: a.red_rate, min_mins: a.min_mins != null ? a.min_mins : ABYSS_TH_DEFAULT.min_mins};
  if (!tEl || !rEl) return;
  tEl.textContent = (a && a.today != null) ? fmtKinaKor(a.today) : '측정 대기';
  tEl.title = (a ? `오늘(KST ${a.day}) 어비스에서 번 키나 — PC ${a.today_pcs}대 합 · 00:00 초기화\n` : '') + (note || '');
  const hasRate = !!(a && a.rate_sum != null);
  rEl.textContent = hasRate ? fmtKinaKor(a.rate_sum) : '측정 대기';
  const red = !!(hasRate && a.red);
  if (tile) tile.dataset.red = red ? '1' : '';
  if (sub) sub.textContent = a
    ? (hasRate ? `대당 ${fmtKinaKor(a.rate_avg)} · ` : '') + `${a.rate_n}대 측정 중 / ${a.wait_n}대 대기`
    : '';
  rEl.title = a
    ? `함대 시간당 합계 — ${a.min_mins}분 넘게 잰 PC 만 (${a.rate_n}대 측정 중 / ${a.wait_n}대 대기)`
      + (hasRate ? `\n대당 평균 ${fmtKinaKor(a.rate_avg)}` + (red ? ` — ★문턱 ${fmtKinaKor(a.red_rate)} 아래★` : '') : '')
      + '\n' + (note || '')
    : (note || '');
}

// ─── 선택 ─────────────────────────────────────────────────────────────────────
// ★★사고 337 (2026-08-30) — 선택 단위를 ★사람이 보는 것★ 에 맞춘다★★
//   주인님: "전체선택하고 몇개해제햇는데 ★해제한 번호도 들어가있어★. 저번에 고치라고한거임"
//   ★두 번째다.★ 2026-08-28 의 「선택 안 한 것도 업데이트해버리네」와 같은 뿌리인데,
//   그때는 ★확인창을 붙여 증상만 가렸다★(아래 selUpdaterCmd 주석). 그래서 재발했다.
//
//   화면에는 PC 당 카드가 ★한 장★(스택의 top)만 그려지는데, selectedPcs 에는
//   ★계정 카드 전부★ 가 들어간다(PC-22 · 22b · 22c · 22d · 22e). 그래서
//   전체선택이 24대인데 「61개」 였고, 카드를 눌러 빼면 ★top 하나만★ 빠졌다.
//   → 카드 한 장 = PC 한 대. 스택을 통째로 고르고 통째로 뺀다.
function stackIds(pc_id) {
  const b = baseId(pc_id || '');
  const out = Object.keys(state || {}).filter(id => baseId(id) === b);
  return out.length ? out : [pc_id];
}
function selectedBases() {
  return [...new Set([...selectedPcs].map(id => baseId(id)))].sort();
}
function toggleSelect(pc_id, e) {
  if (e && (e.target.tagName === 'BUTTON' || e.target.closest('.drag-handle'))) return;
  const ids = stackIds(pc_id);
  const on = !ids.some(id => selectedPcs.has(id));   // 하나라도 켜져 있으면 → 통째로 끈다
  ids.forEach(id => { if (on) selectedPcs.add(id); else selectedPcs.delete(id); });
  // 화면에 그려진 건 top 한 장이지만, 탭을 옮기면 다른 카드가 top 이 될 수 있으므로
  // 그 스택의 어떤 카드가 그려져 있든 표시를 맞춘다.
  ids.forEach(id => {
    const c = document.getElementById(`card-${id}`);
    if (c) c.classList.toggle('card-sel', on);
  });
  updateSelBar();
}

function clearSelection() {
  selectedPcs.clear();
  document.querySelectorAll('.card-sel').forEach(el=>el.classList.remove('card-sel'));
  updateSelBar();
}

function updateSelBar() {
  // ★사고 337★ ★물리 PC 수★ 를 센다 — 예전엔 계정 카드를 세서 24대가 「61개」 였다.
  const n = selectedBases().length;
  document.getElementById('sel-label').textContent = n > 0 ? `${n}대 선택` : '선택 없음';
}

function selectAllPcs() {
  // ★B-JS8 (2026-09-23)★ 가짜(PC-TEST·PC-DEMO)·은퇴·계정없음은 전체선택에 안 넣는다 — isExcludedPc 한 곳.
  Object.keys(state).filter(id => !isExcludedPc(id)).forEach(id=>selectedPcs.add(id));
  document.querySelectorAll('[id^="card-"]').forEach(el=>{ if (selectedPcs.has(el.id.slice(5))) el.classList.add('card-sel'); });
  updateSelBar();
}
// ★B-JS4 (2026-09-23) 명령이 ★실제로 닿을 카드★ — sendCmd 의 사고 307 우회와 같은 규칙★
//   안 도는 카드면 같은 PC 의 살아 있는 카드로. 살아 있는 카드가 없으면 자기 자신(큐에 남는다).
function cmdTargetOf(id){
  const st = (state[id]||{}).status || 'offline';
  if (cardOnline(state[id])) return id;
  const live = liveCardOf(baseId(id));
  return (live && live.pc_id) || id;
}
// 카드 id 목록 → 실제 대상 id(중복 없이). 스택 5장을 골라도 도는 매크로엔 ★1건★ 만 간다.
function cmdTargets(ids){ return [...new Set([...ids].map(cmdTargetOf))]; }

// ★멀티계정(v1.1.412 리뷰 결함 4/11): 업데이터 명령은 base id로★ — 업데이터는 PC 단위라
//   base id(PC-03)로만 폴링한다. 부계정 카드(PC-03b)로 보내면 아무도 안 가져가는 고아 명령이
//   된다. 접미사(b/c/d)를 벗겨 base로 보낸다. (매크로 명령 sendCmd는 그대로 계정별로 간다)
function baseId(id){ return (id && isAcctSuf(id.slice(-1))) ? id.slice(0,-1) : id; }
async function selUpdaterCmd(command, args={}) {
  if(selectedPcs.size===0){alert('PC를 선택하세요');return;}
  // ══════════════════════════════════════════════════════════════════════
  // ★★업데이터 명령에도 확인창 (2026-08-28 실사고)★★
  //   주인님: "카드만 업데이트할것만 선택해서 업데이트를 눌럿는데
  //            ★선택안한것도 업데이트해버리네★"
  //   실측: 14:46:54~14:47:00 ★6초 안에 23대★ 에 update 가 나갔다(전부 acked).
  //   곧이어 start{rotate} 8건 — ★사냥 중인 PC 를 끊고 순환이 다시 시작시켰다.★
  //   ★원인은 단정 못 한다★(오클릭인지 선택 잔류인지). 확실한 것은
  //   `selCmd`·`rotCmd`·`autoIdleCmd` 는 전부 묻는데 ★여기만 안 물었다★ 는 것이다.
  //   「전체선택」 버튼이 바로 옆에 있고 selectedPcs 는 카드가 사라져도 남는다.
  //   update 는 매크로를 ★멈췄다 재시작★ 하므로 사냥이 끊긴다 — 물어야 할 일이다.
  // ══════════════════════════════════════════════════════════════════════
  {
    const NL = String.fromCharCode(10);
    const bases = [...new Set([...selectedPcs].map(id => baseId(id)))].sort();
    // 지금 사냥/콘텐츠를 도는 PC 는 ★따로 세어 앞에 보여준다★ — 끊기는 쪽이다
    const busyNow = bases.filter(b => Object.values(state).some(p =>
        baseId(p.pc_id||'') === b && AUTO_IDLE_BUSY.includes(p.status)));
    const LBL = {update:'업데이트 + 재시작', restart:'업데이터 재시작',
                 update_only:'업데이트(재시작 없음)'};
    const what = LBL[command] || command;
    const lines = bases.map(b => '  \u00b7 ' + b
        + (busyNow.includes(b) ? '   \u2190 ★지금 사냥/콘텐츠 중★' : ''));
    if (!confirm('\u2191 ' + what + ' \u2014 ★' + bases.length + '대★' + NL + NL
        + (busyNow.length
             ? '★' + busyNow.length + '대가 지금 사냥/콘텐츠 중입니다 \u2014 끊깁니다.★' + NL + NL
             : '')
        + '대상:' + NL + lines.join(NL) + NL + NL
        + (command === 'update'
             ? '업데이트는 매크로를 ★멈췄다 다시 켭니다.★ 진행 중인 사냥/던전이 끊깁니다.' + NL
             : '')
        + '이 목록이 맞습니까?')) return;
  }
  const sent=new Set(); const failed=[];
  for(const id of selectedPcs) {
    const b=baseId(id); if(sent.has(b))continue; sent.add(b);   // 같은 PC의 여러 계정 카드 중복 제거
    // ★★body 는 {command, args} 다 (2026-08-22)★★ — 옛 코드는 `{command,...args}` 로
    //   args 를 ★평평하게 펴서★ 보냈는데 서버는 body["args"] 만 읽는다(dashboard_send_updater_command).
    //   그래서 인자가 조용히 사라졌다. 'update' 는 인자가 없어 지금껏 안 터졌을 뿐이다.
    //   (§B3 의 set_info 를 {"kv": {...}} 로 감싸는 것과 정확히 같은 함정)
    let ok=false;
    try {
      const res = await fetch(`/updater/command/${b}`, {method:'POST', headers:{'content-type':'application/json'}, body:JSON.stringify({command, args})});
      ok = res.ok;
    } catch(e) { ok = false; }
    if(!ok) failed.push(b);
  }
  loadUpdHistory();
  const n=sent.size;
  // ★★응답을 보고 말한다 (2026-08-22 사고 146)★★
  //   옛 코드는 fetch 결과를 ★쳐다보지도 않고★ 무조건 성공 토스트를 띄웠다.
  //   401/500 이어도 주인님 눈에는 "✓ 22대 업데이터 update" 로 보였다 — §A2 위반.
  //   주인님: "내가 업데이트를 눌러도 뭐 업데이트를 안 하는데 우짜냐 이거"
  if(failed.length){
    showToast(`⛔ ${n}대 중 ${failed.length}대 전송 실패: ${failed.slice(0,5).join(', ')}${failed.length>5?'…':''}`);
  } else if(command === 'update'){
    // ★★서버가 ★지금 무슨 버전을 광고 중인지★ 를 같이 보여준다 (사고 146)★★
    //   릴리스 직후 ~10분은 /check 가 옛 버전을 광고한다(_version_cache 300초 + raw 엣지 캐시).
    //   그 창에서 누르면 서버가 exe_update 를 빼고 주고 업데이터는 '최신' 으로 조용히 끝낸다.
    //   버전을 눈으로 보면 "왜 안 올라가지" 를 1초에 판정할 수 있다.
    let tail = '';
    try {
      const h = await (await fetch('/health')).json();
      if (h && h.serving_exe) {
        const age = Math.round(h.version_cache_age_s || 0);
        tail = ` · 서버가 광고 중인 버전 ${h.serving_exe} (캐시 ${age}초 전)`;
      }
    } catch(e) {}
    showToast(`✓ ${n}대에 update 전송됨${tail}`);
  } else {
    showToast(`✓ ${n}대 업데이터 ${command} 전송됨 (선택 해제)`);
  }
  clearSelection();   // ★명령 전송 완료 = 선택 자동 해제 — 중복 명령 방지★
}

// ─── 슬롯 필터 토글 / 전체선택·해제 ─────────────────────────────────────────
async function selectAllSlots(pc_id, slots, enabled) {
  if (!slots.length) return;
  const filters = {};
  slots.forEach(s => { filters[String(s)] = enabled; });
  const res = await fetch(`/slot_filter/${pc_id}`, {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({filters})
  });
  if (res.ok) {
    if (!state[pc_id]) state[pc_id] = {};
    state[pc_id].slot_filters = filters;
    renderCharTable();
  } else {
    showToast('✗ 필터 저장 실패');
  }
}

async function toggleSlotFilter(pc_id, slot, enabled) {
  const current = (state[pc_id] || {}).slot_filters || {};
  const merged = {...current, [String(slot)]: enabled};
  const res = await fetch(`/slot_filter/${pc_id}`, {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({filters: merged})
  });
  if (!res.ok) showToast('✗ 필터 저장 실패');
}

// ─── 명령 전송 ────────────────────────────────────────────────────────────────
// ═══ 실시간 화면 보기 (2026-07-31) ═══════════════════════════════════════════
// ★열려 있는 동안만 흐른다★ — 열 때 live_on, 닫을 때 live_off. 그리고 서버는 조회가
// 15초 끊기면 매크로에게 204로 '그만'을 돌려주므로, 탭을 그냥 닫아도 알아서 멈춘다.
// (함대 20대가 공인IP 하나를 공유해서, 켠 줄 모르고 계속 흐르는 상태를 만들면 안 된다.)
let livePc = null, liveTimer = null, liveImg = null, liveFails = 0, liveArmedAt = 0;

async function openLive(pc) {
  // ★B-JS5 (2026-09-23)★ 안 도는 계정 카드로 열면 live_on 은 sendCmd 가 살아 있는 카드로 돌리는데
  //   화면은 /live/<누른 id> 를 당겨 영영 안 떴다. 처음부터 실제 대상 id 로 — live_off·beacon 도 이 id.
  pc = cmdTargetOf(pc);
  livePc = pc; liveFails = 0; liveArmedAt = Date.now();
  document.getElementById('liveTitle').textContent = pc + ' — 실시간 화면';
  document.getElementById('liveStep').textContent = '연결 중…';
  document.getElementById('liveModal').classList.remove('hidden');
  await sendCmd(pc, 'live_on');
  if (liveTimer) clearInterval(liveTimer);
  // ★350ms 폴링★ — 매크로가 3fps(0.35초/장)로 올리므로 여기도 같은 박자로 당긴다.
  //   1000ms로 두면 서버엔 새 프레임이 있는데 화면은 1fps로 보인다(실사용 "존나 느리다").
  liveTimer = setInterval(liveTick, 350);
  liveTick();
}

async function closeLive() {
  const pc = livePc;
  livePc = null;
  if (liveTimer) { clearInterval(liveTimer); liveTimer = null; }
  document.getElementById('liveModal').classList.add('hidden');
  document.getElementById('liveShot').src = '';
  if (pc) await sendCmd(pc, 'live_off');
}

async function liveTick() {
  if (!livePc) return;
  const pc = livePc;
  // 이미지: 캐시 무력화용 타임스탬프. onerror로 '아직 프레임 없음'을 구분한다.
  const img = document.getElementById('liveShot');
  img.onerror = () => {
    liveFails++;
    if (liveFails === 3) document.getElementById('liveStep').textContent =
      '프레임 대기 중… (매크로가 실행 중이어야 합니다)';
  };
  img.onload = () => { liveFails = 0; drawLiveOverlay(); };
  img.src = '/live/' + encodeURIComponent(pc) + '.jpg?t=' + Date.now();
  try {
    const r = await fetch('/live/' + encodeURIComponent(pc) + '/meta', {credentials:'include'});
    const m = await r.json();
    window.__liveMeta = m;
    if (m.alive) {
      document.getElementById('liveStep').textContent =
        (m.step || '(단계 없음)') + '   ·   ' + m.age + '초 전';
    }
    // ★live_on 재무장★ — 서버는 조회가 15초 끊기면 매크로에 204를 줘 스트림을 끝낸다.
    //   그런데 크롬은 ★백그라운드(비활성) 탭의 setInterval을 1분에 1회로 조인다★.
    //   다른 탭을 잠깐 보고 돌아오면 그 사이 스트림이 죽어 있고, 대시보드는 live_on을
    //   다시 보내지 않아 영구 정지였다. 프레임이 늙었거나 계속 안 오면 다시 켜라고 보낸다.
    //   live.start()는 이미 돌고 있으면 no-op이라 중복 전송은 무해하다.
    const stale = (!m.alive) || (m.age > 8);
    if (stale && Date.now() - liveArmedAt > 10000) {
      liveArmedAt = Date.now();
      sendCmd(livePc, 'live_on');
    }
  } catch(e) {}
}

// 클릭 좌표를 프레임 위에 겹쳐 그린다.
// ★이게 진단의 핵심★ — 2026-07-31 회랑이 서버선택창에 맹클릭하던 걸 로그 정지로만
// 추론해야 했다. 점이 찍혔으면 "엉뚱한 화면 같은 자리를 계속 누른다"가 한눈에 보인다.
function drawLiveOverlay() {
  const img = document.getElementById('liveShot');
  const cv = document.getElementById('liveCanvas');
  const m = window.__liveMeta || {};
  if (!img.naturalWidth) return;
  cv.width = img.clientWidth; cv.height = img.clientHeight;
  const ctx = cv.getContext('2d');
  ctx.clearRect(0,0,cv.width,cv.height);
  const sw = m.src_w || 1280, sh = m.src_h || 720;
  (m.clicks || []).forEach(c => {
    const [x, y, ago] = c;
    const px = x / sw * cv.width, py = y / sh * cv.height;
    const fade = Math.max(0.15, 1 - ago / 6);       // 오래된 클릭일수록 흐리게
    ctx.beginPath(); ctx.arc(px, py, 9, 0, Math.PI*2);
    ctx.strokeStyle = 'rgba(255,60,60,' + fade + ')'; ctx.lineWidth = 2; ctx.stroke();
    ctx.beginPath(); ctx.arc(px, py, 2.5, 0, Math.PI*2);
    ctx.fillStyle = 'rgba(255,60,60,' + fade + ')'; ctx.fill();
  });
}

window.addEventListener('beforeunload', () => {
  // 탭을 닫아도 명령이 나가게 (실패해도 서버 15초 TTL이 받아준다)
  if (livePc) navigator.sendBeacon('/command/' + encodeURIComponent(livePc),
    new Blob([JSON.stringify({command:'live_off',args:{}})], {type:'application/json'}));
});

async function sendCmd(pc_id, command, args={}) {
  // ★★사고 307 (2026-08-28 주인님 지시) — 아무 카드에서 눌러도 되게 한다★★
  //   주인님: "메인카드에서 오른쪽 클릭해서 카드바꾸면 바뀌긴하는데 ★다른 계정
  //            카드에서는 바뀌기 해도 안바뀌는지 의심된다★ 만약에 그런거면
  //            ★아무카드에서도 바뀌게 해줘★"
  //
  //   ★맞는 의심이었다.★ 매크로는 ★물리 PC 당 한 대★ 만 돌고, 자기 정체성 pc_id
  //   로만 명령을 가져간다. 그래서 활성이 아닌 카드(PC-20d 등)로 보낸 명령은
  //   ★아무도 안 가져가고 15분 뒤 만료★ 된다. 예전 코드는 그걸 ★토스트로 막기만★
  //   했는데(2026-08-15), 막는 것은 '왜 안 됐는지' 를 알려줄 뿐 ★일을 해주지는 않는다★.
  //
  //   ★고침★ 같은 물리 PC 에서 ★실제로 살아 있는 카드★ 로 자동으로 돌린다.
  //   매크로 명령은 어차피 그 한 대가 받아야 하는 것이고, 사람이 어느 카드에서
  //   눌렀는지는 ★의도와 무관한 우연★ 이다. 돌렸다는 사실은 토스트로 알린다
  //   (조용히 바꾸면 그것대로 §A2 위반이다).
  const _base307 = baseId(pc_id);
  const _st307 = ((state[pc_id]||{}).status) || 'offline';
  const _on307 = cardOnline(state[pc_id]);          // ★#441★ 정지 카드라도 매크로가 지금 살아 있으면(macro_live) 그 카드가 명령을 받는다
  if (!_on307) {
    const _live307 = liveCardOf(_base307);
    if (_live307 && _live307.pc_id && _live307.pc_id !== pc_id) {
      showToast(`↪ ${pc_id} 는 지금 안 도는 카드라 ★${_live307.pc_id}★ 로 보냅니다`);
      pc_id = _live307.pc_id;
    } else if (_st307 === 'other_account' || _st307 === 'no_account') {
      showToast(`⚠️ ${_base307} 에 도는 매크로가 없습니다 — 먼저 켜 주세요`);
      return false;
    }
  }
  // ★★사고 308-b — 「또 누르기」 는 막지 말고 ★묻는다★★★
  //   주인님: "내가 실수로 '어? 내가 안눌럿나?' 이러면서 또 누르는 경우가 있었거든"
  //   ★완전 차단은 안 한다★ — 정말 다시 보내야 할 때가 있다(매크로가 씹은 경우).
  //   ★일괄 전송 대응★ bulkCmd/selCmd/rotCmd 는 Promise.all 로 24대에 동시에 부른다.
  //   confirm 이 24번 뜨면 그게 더 나쁘므로 ★3초 안의 같은 명령은 첫 답을 재사용★ 한다
  //   (전부 같은 tick 에서 fetch 앞까지 동기로 달리므로 첫 답이 나머지에 그대로 적용된다).
  const _pk308 = baseId(pc_id);
  const _prev308 = pendingCmds[_pk308];
  //   ★_bulkDepth>0 = 사람이 일괄을 의도적으로 눌렀다★ — 카드마다 되묻지 않는다(치명2)
  if (_bulkDepth === 0 && _prev308 && _prev308.cmd === command && _prev308.phase !== 'warn') {
    if (_pendDupMemo.cmd === command && Date.now() - _pendDupMemo.at < 3000) {
      if (!_pendDupMemo.yes) return false;
    } else {
      const _yes308 = confirm(`⚠️ ${_pk308} 에 「${_prev308.label}」 을 ★${pendSecs(_prev308)}초 전★ 에 이미 보냈습니다.\n\n`
        + `아직 매크로 응답을 기다리는 중입니다.\n`
        + `(▶시작은 캐릭 선택 화면 진입까지 있어서 ★사냥 중으로 바뀌는 데 최대 3분★ 걸립니다)\n\n`
        + `그래도 한 번 더 보낼까요?`);
      _pendDupMemo = {cmd: command, at: Date.now(), yes: _yes308};
      if (!_yes308) return false;
    }
  }
  // ★★계정 자동순환 무장 신호 (2026-08-20)★★
  //   "시작을 눌러줫을때만 그작업을 하면되고" — 방아쇠는 ★사람이 누른 이 버튼★ 이다.
  //   ★왜 서버가 command=='start' 만 보면 안 되나★ /command 로 start 를 쏘는 건 이
  //   버튼만이 아니다 — 운영 스크립트(deploy_to.py·start_idle.py·up_and_start.py …)가
  //   전부 쓴다. 그러면 알람 조치로 한 대를 재개시키는 것만으로 순환까지 켜지고,
  //   up_and_start.py 한 번이면 함대 전체가 무장된다(CLAUDE.md A7 우회).
  //   → ★대시보드에서 나가는 start 에만★ 이 표시를 싣는다. 여기가 단일 초크포인트다.
  if (command === 'start') args = Object.assign({rotate: true}, args);
  // ★★사고 308-b — 누른 ★즉시★ 카드에 띄운다 (낙관적 표시)★★
  //   ★보내기 전★ 에 걸어야 체감이 0.1초가 된다. 서버가 200 을 안 주면 바로 거둬낸다(아래).
  //   ★무엇으로 해제되는지는 파일 위쪽 pendingCmds 주석의 5겹 표에 있다★
  //   (①효과 관측 ②ack ③서버 만료·취소 ④ttl ⑤사람 클릭).
  const _pend308 = pendRegister(pc_id, command, args);
  if (_pend308) scheduleRenderNow();
  // ★★적대검증 치명1 — fetch 는 ★던진다★ (서버 다운·Railway 재배포·와이파이 끊김)★★
  //   예전엔 try 가 없어서 예외가 그대로 위로 튀었고, 표시는 ★fetch 앞★ 에 이미
  //   등록돼 있어 3분 ⏳ + 5분 ⚠ = ★8분짜리 유령★ 이 남았다.
  //   명령은 브라우저 밖으로 한 번도 안 나갔는데 카드는 「수행 중」을 보여준다 —
  //   ★주인님이 「어? 눌렀네」 하고 안 누르시고, 명령은 존재하지 않는다.★
  //   게다가 그 3분 동안 「또 누르기」 가드가 재시도까지 막았고,
  //   안내가 가리키는 「최근 명령 내역」에는 그 줄이 아예 없었다.
  //   부수 피해: bulkCmd/selCmd 의 Promise.all 이 그 예외로 reject 돼
  //   토스트·loadCmdHistory·clearSelection 이 통째로 스킵됐다.
  //   → 여기서 잡고 ★표시를 즉시 거두고 사람에게 말한다.★
  let res;
  try {
    res = await fetch(`/command/${pc_id}`,{
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({command,args})});
  } catch (e308) {
    if (_pend308 && pendingCmds[_pend308.base] === _pend308) {
      delete pendingCmds[_pend308.base]; scheduleRenderNow();
    }
    showToast(`⛔ ${pc_id} 「${command}」 전송 실패 — 서버에 못 닿았습니다`
              + ` (${(e308 && e308.message) ? e308.message : e308})`);
    return false;
  }
  // ★무장이 거부되면 반드시 말한다★ — start 자체는 200 이라 화면엔 아무 표시가 없었다.
  //   순환이 안 켜진 걸 사람이 알 방법이 카드의 🔁 배지 '없음' 뿐이면 아무도 못 알아챈다.
  // ★rotate 가 실린 모든 명령을 본다 (2026-09-12)★ — 예전엔 start 만 봐서, [🔁 전 계정 순환]
  //   으로 보낸 회랑·일일던전이 24대 전부 거부돼도 「시작」 토스트만 떴다.
  //   그리고 `=== false` 대신 `'armed' in j` — 서버가 예외로 armed 를 빼먹던 시절의
  //   「가장 나쁜 경우가 가장 조용한」 모양을 화면 쪽에서도 막는다.
  if (command === 'start' || (args && args.rotate)) {
    try {
      const j = await res.clone().json();
      if (j && ('armed' in j) && !j.armed) showToast(`⚠️ ${pc_id} 「${command}」 — 계정 순환은 무장 안 됨 (${j.why||''})`);
    } catch(e) {}
  }
  // ★사고 308-b — 서버가 주는 cmd_id 를 회수한다★
  //   /command 응답은 예전부터 {ok, id, ws, armed} 를 줬는데 여기서 ★버리고 있었다★.
  //   id 가 있어야 cmd_history 의 ack/만료/취소를 ★그 명령 한 건★ 에 맞출 수 있다.
  //   (res.clone() 은 원본 body 를 안 먹으므로 위 armed 검사와 같이 써도 안전하다)
  if (_pend308) {
    if (res.ok) {
      let _j308 = null;
      try { _j308 = await res.clone().json(); } catch(e) {}
      _pend308.id = (_j308 && typeof _j308.id !== 'undefined') ? _j308.id : null;
      _pend308.idResolved = true;   // 이 뒤에야 (pc_id+command) 폴백 매칭을 허용한다
    } else if (pendingCmds[_pend308.base] === _pend308) {
      // ★명령이 안 나갔으면 표시도 즉시 거둔다★ — 유령 표시의 첫 번째 원인이 이것이다.
      delete pendingCmds[_pend308.base]; scheduleRenderNow();
    }
  }
  return res.ok;
}

async function bulkCmd(command, args={}) {
  // ★★어떤 ▶시작이든 순환을 무장한다 (2026-08-21 주인님 지시)★★
  //   원문: "야 그러면 내가 오늘 새벽에도 전체를 선택하고 시작을해서 무장이 안되서
  //          순환이 안됐다는얘기잖아 뭔시작을눌러도 순환하게 바꿔나"
  //   ★무슨 일이 있었나★ 예전엔 여기서 rotate:false 를 실어 일괄/다중선택 start 가
  //   순환을 ★일부러 껐다.★ A7("한 클릭으로 함대 전원 무장")을 막으려던 것이었는데,
  //   그 결과 2026-08-21 새벽 주인님이 전체선택 → ▶시작을 누르셨을 때 함대 전원이
  //   ★무장 없이★ 돌았고, 완주한 13대가 정보수집도 계정전환도 못 한 채 8시간을 섰다.
  //   주인님이 허용목록을 '*' 로 전체 개방하셨으므로 그 방어의 근거도 사라졌다.
  //   → sendCmd 의 rotate:true 를 그대로 통과시킨다(여기서 덮어쓰지 않는다).
  // ★B-JS4·B-JS8 (2026-09-23)★ 가짜·은퇴·계정없음 제외 + 물리 PC 당 1건(오프라인 형제가 살아 있는 카드로
  //   우회돼 같은 매크로에 최대 5건이 쌓였다). 토스트 숫자도 물리 PC 수.
  const ids=cmdTargets(Object.keys(state).filter(id => !isExcludedPc(id)));
  if(!ids.length){showToast('연결된 PC 없음');return;}
  await withBulk(() => Promise.all(ids.map(id=>sendCmd(id,command,args))));
  showToast(`✓ ${command} → 전체 ${new Set(ids.map(baseId)).size}대`);
  loadCmdHistory();
}

// ★★[폐기됨] 일괄/다중선택 start 는 순환을 무장하지 않는다 (2026-08-20 → 2026-08-21 철회)★★
//   옛 근거: selCmd 는 '전체선택 → ▶시작' 한 클릭으로 함대 전원을 태우니 A7 위반이다.
//   ★왜 철회했나 (주인님 지시)★
//     "뭔시작을눌러도 순환하게 바꿔나"
//   그리고 그 방어가 실제로 만든 피해가 더 컸다 — 2026-08-21 새벽 전체선택 시작이
//   ★무장 없이★ 나가 완주한 13대가 정보수집·계정전환 없이 8시간을 섰다.
//   허용목록도 '*' 로 전체 개방됐으므로 '몰래 전원 무장' 이라는 우려 자체가 없어졌다.
//   ★A7 은 여전히 유효하다★ — 다만 그건 ★사람이 버튼을 누르는 것★ 이 아니라
//   ★내가 스크립트로 쏘는 것★ 을 막는 규칙이다(a7guard.py). 여기는 사람의 클릭이다.
async function selCmd(command, args={}) {
  if(!selectedPcs.size){alert('PC를 선택하세요');return;}
  const n = selectedBases().length;      // ★사고 337★ 물리 PC 수로 묻는다
  // ★★2026-08-28 주인님 지적 — "저거 누르니까 진짜 전pc가 다 돌던데?"★★
  //   이 줄의 이름이 「선택한 카드 1개만」 인데 실제로는 ★선택된 카드 전부★ 에 보낸다.
  //   ('1개만' 은 "순환 없이 그 계정 1회" 라는 뜻이었지 "PC 1대" 가 아니었다)
  //   게다가 rotCmd 와 달리 ★확인창이 없어서★ 한 번 눌리면 그대로 나간다.
  //   실제 이력: collect_info 가 5대(PC-03b·09·16b·17·22)에 나갔다.
  //   ★이게 §A7 이 막으려는 모양이다★ — 한 번 눌러 함대가 움직이는데 아무도 안 묻는다.
  //   → 2대 이상이면 대상 이름을 보여주고 묻는다. 1대면 예전처럼 바로 간다.
  if (n >= 2) {
    // ★사고 337★ 확인창도 ★물리 PC 이름★ 으로 접는다 — 예전엔 PC-22b·22c… 가
    //   그대로 나와서, 해제한 카드가 목록에 남은 것처럼 보였다(주인님 스샷).
    const names = selectedBases().join(', ');
    if (!confirm(`⚠️ ${command} 을 ★${n}대★ 에 보냅니다

${names}

` +
                 `(이 줄은 "순환 없이 1회" 라는 뜻이지 "PC 1대" 가 아닙니다)

진행할까요?`)) return;
  }
  // ★보내는 것은 안 바꾼다★ — 명령은 지금처럼 ★카드별★ 로 나간다(전체선택 때 이미 그랬다).
  //   바뀐 건 고르는 방법과 보여주는 숫자뿐이다(사고 337).
  // ★B-JS4 (2026-09-23)★ 실제 대상으로 접어서 보낸다 — 스택째 고르면(사고 337) 오프라인 형제마다
  //   sendCmd 가 살아 있는 카드로 돌려 같은 명령이 한 매크로에 여러 건 쌓였다.
  await withBulk(() => Promise.all(cmdTargets(selectedPcs).map(id=>sendCmd(id,command,args))));
  showToast(`✓ ${command} → 선택 ${n}대 (선택 해제됨)`);
  loadCmdHistory();
  clearSelection();   // ★명령 전송 완료 = 선택 자동 해제 — 같은 세트에 실수로 중복 명령 방지★
}

// ─── 전 계정 순환 (2026-08-23 주인님 지시) ──────────────────────────────────
// ★왜 selCmd 와 따로 있나★
//   주인님: "카드 오른쪽클릭해서 나오는 메뉴는 전부다 선택된 카드 … 그 계정에만 해당되는
//            일을 시키는거고 대시보드 위에 나와있는건 다들 순환구조 느낌"
//            "위쪽상단에 순환용이랑 선택카드만 하는거 두개로 나눠있는게 낫겟네"
//   selCmd 는 고른 카드 그 계정에 한 번 쏘고 끝이다. rotCmd 는 ★rotate:true★ 를 실어서
//   서버 순환 엔진을 무장시킨다 — 서버가 작업 끝을 보고 다음 계정으로 전환해 또 시킨다.
//
// ★물리 PC당 1건★ — 같은 PC 의 계정 카드가 여러 장 골라져도 매크로는 한 대뿐이다.
//   오프라인 카드로 보내면 아무도 안 가져가는 고아 명령이 되므로 살아있는 카드로 접는다
//   (switchAccountSelected · selUpdaterCmd 와 같은 이유·같은 방식).
const ROT_TASK_LABEL = {daily_dungeon:'일일던전', nightmare:'악몽', awakening:'각성',
                        corridor:'회랑', collect_info:'정보수집'};
// ═══════════════════════════════════════════════════════════════════════════
// ★★노는 PC 자동진행 (2026-08-25 주인님 지시)★★
//   "버튼 딱 누르면 아무것도 안하는 컴퓨터를 대상으로 전체 계정들 중에 할일
//    즉, 일일던전 악몽 회랑 같은거 해야할거 딱 자동진행하게 했으면좋겠어"
//
// ★대상 (주인님 확답)★ "완주한 pc들만 대상이 될수있겠지? 왜냐하면 완주안한애들은
//   사냥 계속하고잇을거니까 오프라인도 포함이지"
//   → 오늘 슬롯을 ★다 끝낸★ PC 만. 사냥/판매/수집/전환 중인 PC 는 건드리지 않는다.
//   → 오프라인도 포함한다. 명령은 큐에 남아 그 PC 가 돌아오면 가져간다.
//
// ★순서 (주인님 확답)★ "우선순위는 일일던전, 회랑, 악몽 순이겟지?"
//   서버 순환 엔진이 한 작업을 전 계정에 돌린 뒤 queue 에서 다음 작업을 꺼낸다.
//
// ★미리보기 후 확인 (주인님 확답)★ — 함대 전체가 움직이는 명령이라 무엇이 어디로
//   가는지 다 보여주고 확인을 받는다(§A7 정신).
// ═══════════════════════════════════════════════════════════════════════════
const AUTO_IDLE_TASKS = ['daily_dungeon', 'corridor', 'nightmare'];
// ★지금 뭘 하고 있는 상태★ — 여기 해당하면 자동으로는 손대지 않는다.
//   ★2026-08-28 정정★ 초판은 hunting/selling/collecting/switching/tasking/
//   reconnecting/starting/captcha 여덟 개뿐이었다. 그런데 STATUS_CFG 에는
//   moving(라벨이 '사냥 중'이다) · abyss · subquest · dungeon · nightmare ·
//   awakening · corridor · dead 도 있고 전부 ★지금 콘텐츠를 도는 중★ 이다.
//   빠져 있으면 「악몽 도는 중인 PC」 위에 순환을 또 걸어 작업이 겹친다.
//   (awakening_wait · nightmare_wait 는 서버 ROT_IDLE_SET 과 같이 '쉬는 자리' 로 본다)
//   ★'tasking'·'starting' 은 STATUS_CFG 에 없는 이름이라 뺐다 (2026-08-28 적대검증)★
//   있으면 AUTO_IDLE_DOING 이 라벨을 못 찾아 확인창에 ★"지금 tasking 중"★ 이 그대로 뜬다.
//   (STATUS_CFG 에 실제로 있는 키만 넣는다 — 아래 자기검사가 콘솔로 알려준다)
const AUTO_IDLE_BUSY = ['hunting','moving','selling','abyss','subquest','dead',
                        'dungeon','nightmare','awakening','corridor','surface','sealed_dungeon',   // #208 표층 = 세션 중
                        'collecting','switching','acct_switching','reconnecting','captcha'];   // ★사고 392★ 계정전환 중인 PC 를 깨우면 전환이 깨진다
// ★사람이 세워둔 것 / 사람이 와야 풀리는 것★ — 자동으로는 안 깨운다. 직접 고르면 예외.
//   ★awakening_wait · nightmare_wait 는 '노는 중' 이 아니다 (2026-08-28 매크로 소스 실측)★
//     · awakening_wait = 캐릭이 ★각성전 던전 안★ 에 서서 사람의 Scroll Lock 을 기다린다.
//       매크로가 daily_dungeon·nightmare 를 ★거부★ 한다(lc/loot.py:260 "세션 파괴").
//     · nightmare_wait = 악몽 최종보스를 ★사람이 손으로★ 잡아야 한다(lc/nightmare.py:404 알람).
//   여기 없으면 자동진행이 그 PC 를 골라 거부 알림을 두 번 울리고,
//   거부 목록에 없는 회랑은 ★진행 중인 각성전을 깬다.★
const AUTO_IDLE_HELD = ['paused', 'error', 'awakening_wait', 'nightmare_wait'];
// ★두 목록이 STATUS_CFG 와 어긋나면 확인창에 영어가 샌다★ — 첫 판이 'tasking'·'starting'
//   이라는 없는 키를 넣어 「지금 tasking 중」 이 뜰 뻔했다(적대검증이 잡음).
//   목록을 고칠 때 여기서 바로 콘솔로 알려준다.
try {
  const _bad = AUTO_IDLE_BUSY.concat(AUTO_IDLE_HELD).filter(k => !STATUS_CFG[k]);
  if (_bad.length) console.warn('[자동진행] STATUS_CFG 에 없는 상태:', _bad);
} catch(e) {}
const AUTO_IDLE_STLABEL = st => (STATUS_CFG[st] || {}).label || st || '오프라인';
// ★라벨 뒤에 '중' 을 또 붙이지 않는다★ — STATUS_CFG 라벨이 이미 '사냥 중'·'판매 중'
//   이라 그대로 이으면 「지금 ★사냥 중 중★」 이 된다(첫 판이 실측으로 그랬다).
const AUTO_IDLE_DOING = st => {
  const l = AUTO_IDLE_STLABEL(st);
  return (l.slice(-1) === '중') ? l : (l + ' 중');
};

// ═══════════════════════════════════════════════════════════════════════════
// ★★대상 고르기 — 2026-08-28 주인님 지시로 두 갈래가 됐다★★
//   "내가 ★특정 pc를 선택하고★ 저버튼을 누르면 그 pc만 자동진행 진행하고
//    만약에 ★아무것도 체크안하고★ 누르면 그냥 ★사냥 안하고있는애들★ 진행하면되고"
//
//   ① 선택 모드 — 고른 카드의 물리 PC 만. ★조건을 안 따진다★(주인님이 직접 지목한
//      것이므로). 대신 사냥 중·일시정지·이미 무장됨은 ★확인창에 경고로 전부 띄운다.★
//   ② 무선택 모드 — 함대 전체에서 '지금 사냥/콘텐츠를 안 도는' PC.
//      ★완주 조건을 뺐다★ — 예전 판은 '오늘 슬롯을 다 끝낸 PC' 만 골랐는데
//      주인님의 이번 문장은 「사냥 안 하고 있는 애들」 이다. 완주 여부는 확인창에
//      "완주 3/6" 으로 ★보여주기만★ 한다(조용히 빼지 않는다 — §A2).
//
//   ★제외한 PC 는 사유와 함께 돌려준다★ — 조용히 빼면 "왜 얘는 안 갔지" 가 된다.
// ═══════════════════════════════════════════════════════════════════════════
function autoIdleTargets(){
  const selBases = new Set([...selectedPcs].map(id => baseId(id)).filter(Boolean));
  const picked = selBases.size > 0;
  const byBase = {};
  for (const p of Object.values(state)) {
    const b = baseId(p.pc_id || '');
    if (!b) continue;
    (byBase[b] = byBase[b] || []).push(p);
  }
  const out = [], skip = [];
  // ★고른 카드가 지금 state 에 없으면 조용히 사라진다 (적대검증 [중5])★
  //   selectedPcs 는 WS 가 state 를 통째로 갈아엎어도 그대로 남는다. 그래서 사라진
  //   카드를 고른 상태가 실제로 생기는데, 그때 "대상이 없습니다" 만 뜨고 이유가 없었다.
  if (picked) {
    for (const b of selBases) {
      if (!Object.values(state).some(p => baseId(p.pc_id||'') === b)) {
        skip.push({base:b, why:'지금 화면에 그 PC 카드가 없습니다 (선택이 낡았습니다)'});
      }
    }
  }
  for (const b of Object.keys(byBase).sort()) {
    const cards = byBase[b];
    if (isFakePc(b)) {
      if (picked && selBases.has(b)) skip.push({base:b, why:'검증용 가짜 PC — 순환 대상이 아님'});
      continue;
    }
    if (picked && !selBases.has(b)) continue;             // 고른 것만
    const live = liveCardOf(b);
    // 판정 카드 = 온라인 카드, 없으면 ★가장 최근에 살아 있던★ 카드.
    //   other_account/no_account 카드는 뒤로 민다 — sendCmd 가 그 카드를 거부한다.
    const cur = live || cards.slice().sort((x,y) =>
        ((x.status === 'other_account' || x.status === 'no_account') -
         (y.status === 'other_account' || y.status === 'no_account')) ||
        String(y.last_active||'').localeCompare(String(x.last_active||'')))[0];
    if (!cur) continue;
    const dp = cur.daily_progress || [];
    const done = dp.filter(dpDone).length;
    const busySt = (cards.find(c => AUTO_IDLE_BUSY.includes(c.status)) || {}).status || '';
    const heldSt = (cards.find(c => AUTO_IDLE_HELD.includes(c.status)) || {}).status || '';
    const armed  = (cards.find(c => c._rot) || {})._rot || '';
    // ★★「사냥만 도는 순환」과 「할일까지 도는 순환」은 다르다 (2026-08-28 주인님)★★
    //   주인님: "내가 남은 할일 자동진행을 ★체크를 해서 하든 안해서하든★ 각 계정의
    //            할일들을 다하고 캐릭터들도 다하고 그냥 다음계정으로 넘어가서 또 하게끔"
    //   ★예전 문제★ 사냥 순환이 걸린 PC 를 「이미 무장됨」으로 통째로 제외했는데,
    //   그 순환은 사냥→수집→전환만 돌고 ★일일던전·회랑·악몽을 영영 안 한다.★
    //   그래서 그 PC 들은 자동진행 대상에서도 빠지고 스스로도 할 일을 안 했다.
    //   → 서버가 `_rot_full` 로 「할일까지 도는 순환인가」를 알려준다.
    //     사냥만 도는 순환이면 ★대상에 넣어 할 일을 얹는다.★
    const armedFull = !!(cards.find(c => c._rot_full) || null);
    if (!picked) {
      // 이미 ★할일까지★ 도는 순환이면 또 걸지 않는다 — 두 번 걸면 작업이 겹친다
      if (armedFull) { skip.push({base:b, why:'이미 할 일까지 도는 순환 중 (\u{1F501} ' + armed + ')'}); continue; }
      if (busySt) { skip.push({base:b, why:'지금 ' + AUTO_IDLE_DOING(busySt)}); continue; }
      if (heldSt) { skip.push({base:b, why:AUTO_IDLE_STLABEL(heldSt) + ' \u2014 ★사람이 와야 풀립니다★'}); continue; }
    }
    const warn = [];
    if (armedFull) warn.push('이미 할 일까지 도는 순환 중(\u{1F501} ' + armed + ') \u2014 ★덮어씁니다★');
    else if (armed) warn.push('지금 ★사냥만★ 도는 순환 중(\u{1F501} ' + armed + ') \u2014 여기에 할 일을 얹습니다');
    if (busySt) warn.push('★지금 ' + AUTO_IDLE_DOING(busySt) + '★ \u2014 끊고 시작합니다');
    if (heldSt) warn.push(AUTO_IDLE_STLABEL(heldSt) + ' 상태');
    out.push({base: b, id: cur.pc_id, off: !live,
              slots: dp.length, done: done,
              cur_status: cur.status || 'offline', warn: warn});
  }
  return {picked: picked, targets: out, skipped: skip};
}

// ★★사고 395 — ★자동순환을 켤 손잡이★★ (주인님 2026-09-01)
//   「지금 계정하나의 사냥 다끝나고 난뒤에 정보수집하는것도 없어진거같고」
//   실측 `rot_allow=''` = 카나리아 게이트가 아무도 통과 못 시킨다. ▶시작을 눌러도
//   「허용 목록이 비어 있음」으로 조용히 거부된다. 그런데 켜는 길이 API 뿐이었다.
//   ★지금 값을 먼저 보여준다★ — 「내가 뭘 바꾸는지」를 모르고 누르게 하지 않는다.
// ★사고 395★ 자동순환이 켜져 있는지 ★버튼 라벨에서 바로★ 보이게 한다.
//   꺼져 있으면 붉게 — 「기능이 통째로 죽어 있는데 아무도 모르는」 상태를 만들지 않는다.
async function rotAllowBadge(){
  const b = document.querySelector('button[onclick="rotAllowDlg()"]');
  if (!b) return;
  try {
    const j = await (await fetch('/rotate', {credentials:'same-origin'})).json();
    const al = j.allow || [], armed = Object.keys(j.rotating || {}).length;
    let tag;
    if (!al.length)              tag = '★꺼짐★';
    else if (al.indexOf('*')>=0) tag = '전체';
    else                         tag = al.length + '대';
    b.textContent = '🔁 자동순환 ' + tag + (armed ? ' · 무장 ' + armed + '대' : '');
    // ★꺼져 있으면 색으로 말한다★ — 글자만으로는 안 읽힌다(실측: 며칠간 아무도 몰랐다)
    b.style.background = al.length ? '' : 'rgba(244,63,94,.25)';
    b.style.borderColor = al.length ? '' : '#f43f5e';
    b.style.color = al.length ? '' : '#fda4af';
  } catch(e) { /* ★못 읽었다고 라벨을 거짓으로 바꾸지 않는다★ — 그대로 둔다 */ }
}
async function rotAllowDlg(){
  let cur = '', armed = 0;
  try {
    const r = await fetch('/rotate', {credentials:'same-origin'});
    const j = await r.json();
    cur = (j.allow || []).join(',');
    armed = Object.keys(j.rotating || {}).length;
  } catch(e) {
    alert('현재 설정을 못 읽었습니다: ' + e);
    return;
  }
  const NL = String.fromCharCode(10);
  const now = cur ? cur : '(비어 있음 — 아무도 무장하지 못합니다)';
  const v = prompt(
    '🔁 자동순환을 허용할 PC' + NL + NL +
    '완주하면 자동으로 정보수집 → 다음 계정으로 넘어갑니다.' + NL +
    '실제로 걸리려면 그 PC 의 ▶시작을 눌러야 합니다(허용은 전제조건입니다).' + NL + NL +
    '지금 허용: ' + now + NL +
    '지금 무장된 PC: ' + armed + '대' + NL + NL +
    '쉼표로 나열하세요. 전부 허용은 *  ·  전부 끄려면 비워두세요.' + NL +
    '★한 대로 시작해 넓히는 것이 원칙입니다★',
    cur);
  if (v === null) return;                    // 취소
  const pcs = String(v).trim();
  if (pcs === '*' && !confirm('★전 함대★ 에 자동순환을 허용합니다. 계속할까요?')) return;
  try {
    const r = await fetch('/rotate/allow', {
      method:'POST', credentials:'same-origin',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({pcs: pcs})});
    const j = await r.json();
    if (!r.ok || !j.ok) { alert('실패: ' + JSON.stringify(j)); return; }
    alert('자동순환 허용: ' + (j.allow || '(비어 있음)'));
  } catch(e) {
    alert('저장 실패: ' + e);
  }
}
async function autoIdleCmd(){
  const r = autoIdleTargets();
  const tg = r.targets, NLx = String.fromCharCode(10);
  const names = AUTO_IDLE_TASKS.map(t => ROT_TASK_LABEL[t] || t).join(' → ');
  const skipTxt = r.skipped.length
    ? NLx + NLx + '제외 ' + r.skipped.length + '대:' + NLx +
      r.skipped.map(x => '  · ' + x.base + ' \u2014 ' + x.why).join(NLx)
    : '';
  if (!tg.length) {
    alert((r.picked
        ? '고르신 PC 중에 보낼 수 있는 대상이 없습니다.'
        : `지금 자동진행할 PC가 없습니다.

대상 조건: 지금 사냥·콘텐츠·판매·수집·전환 중이 아니고, 일시정지/에러도 아니며,
순환이 아직 무장되지 않은 PC (오프라인 포함).
★특정 PC 만 하려면 카드를 고르고 다시 눌러주세요★ — 그때는 조건을 안 따집니다.`) + skipTxt);
    return;
  }
  const on = tg.filter(t => !t.off).length;
  const off = tg.length - on;
  const lines = tg.map(t => {
    const prog = t.slots ? ('  완주 ' + t.done + '/' + t.slots) : '  완주정보 없음';
    const w = t.warn.length ? NLx + '      \u26a0 ' + t.warn.join(' / ') : '';
    return '  · ' + t.base + (t.off ? '  (오프라인 \u2014 돌아오면 실행)' : '') + prog + w;
  });
  if (!confirm(`⚡ 남은 할 일 자동진행 — ${tg.length}대  ${r.picked ? '(★고른 PC만★)' : '(자동 탐색)'}

할 일: ★사냥(전 캐릭 완주)★ → ${names} → 정보수집
범위 : 각 PC의 ★전 계정★ — ★한 계정에서 위를 전부 끝내고★ 다음 계정으로 넘어가 또 합니다

대상 (온라인 ${on} / 오프라인 ${off}):
${lines.join(NLx)}${skipTxt}

계정 하나 넘어갈 때마다 본컴 런처 + 원격컴 크롬 + 매크로 재시작 = 1~2분.
되돌리려면 각 PC에 ■정지를 눌러야 합니다.

진행할까요?`)) return;
  // ★★start + queue = full 순환★★ (2026-08-28 주인님)
  //   예전엔 첫 작업(일일던전)을 바로 보냈다 = 사냥을 건너뛰고 던전부터 돌았다.
  //   이제 ★사냥부터★ 시작해서 완주하면 그 계정에서 할 일을 펴고, 끝나면 정보수집,
  //   그다음 계정으로 넘어가 또 사냥부터 한다.
  // ★withBulk 로 감싼다★ — 안 감싸면 sendCmd 의 「또 누르셨습니까」 중복확인이
  //   대상 대수만큼 연달아 튀어나온다(rotCmd·selCmd 는 이미 감싸고 있었다).
  await withBulk(() => Promise.all(
      tg.map(t => sendCmd(t.id, 'start', {rotate: true, queue: AUTO_IDLE_TASKS}))));
  showToast(`⚡ ${tg.length}대 자동진행 시작 — ${names}`);
  loadCmdHistory();
  clearSelection();
}

async function rotCmd(command) {
  if(!selectedPcs.size){alert('PC를 선택하세요');return;}
  const label = ROT_TASK_LABEL[command] || command;
  const byBase = {};
  for (const id of selectedPcs) {
    const b = baseId(id);
    const on = cardOnline(state[id]);
    if (!byBase[b] || (on && !byBase[b].on)) byBase[b] = {id, on};
  }
  const targets = Object.values(byBase).map(x => {
    const live = liveCardOf(baseId(x.id));
    return live ? live.pc_id : x.id;
  });
  if(!confirm(`${targets.length}대 → 🔁 전 계정 순환 「${label}」

` +
              `각 PC가 지금 계정에서 ${label} 을 하고, 끝나면 ★다음 계정으로 통짜 전환★ 해서 또 합니다.
` +
              `계정을 한 바퀴 다 돌면 자동으로 끝나고 텔레그램으로 알립니다.
` +
              `(계정 하나 넘어갈 때마다 본컴 런처 + 원격컴 크롬 + 매크로 재시작 = 1~2분)

` +
              `진행할까요?`)) return;
  // ★withBulk 으로 감싼다★ — 안 감싸면 sendCmd 의 「또 누르셨습니까」 중복확인이
  //   대상 대수만큼 연달아 튀어나온다. (2026-08-28 적대검증 [높3] — 주석은
  //   「이미 감싸고 있었다」고 적혀 있었는데 실제로는 안 감싸고 있었다 = §A4)
  await withBulk(() => Promise.all(targets.map(id=>sendCmd(id, command, {rotate:true}))));
  showToast(`🔁 ${targets.length}대 전 계정 순환 「${label}」 시작`);
  loadCmdHistory();
  clearSelection();   // 명령 전송 완료 = 선택 자동 해제 (selCmd 와 같은 규칙)
}

// ─── 멀티계정: 선택 PC 일괄 자동 전환 (2026-08-15 사용자: "멀티선택해서 한꺼번에") ───
// ★물리 PC당 1건★ — 같은 PC의 계정 카드가 여러 장 선택돼도(PC-03 + PC-03b) 매크로는
// 한 대뿐이다. 온라인 카드가 곧 수신자이므로 base별로 온라인 카드를 골라 거기로만 보낸다.
// (오프라인 카드로 보내면 아무도 안 가져가는 고아 명령 — selUpdaterCmd의 dedup과 같은 이유)
// ★2026-08-18: 다중선택 계정전환도 통짜★ — 예전엔 switch_account(원격컴 크롬만)라
//   본컴 런처가 옛 계정 그대로 남았다. 짝이 안 맞으면 스트림이 영영 안 뜬다.
//   → switch_launcher 로 통일(본컴 → 원격컴 → 재시작). peer_id·파섹 비번은 서버가 채운다.
async function switchAccountSelected() {
  if(!selectedPcs.size){alert('PC를 선택하세요');return;}
  const v = normAcct(prompt(
    `선택 PC들을 전환할 계정 번호 (1~${MAX_ACCT})\n1 = 본계정 / 나머지 = 부계정\n` +
    `★본컴 런처 → 원격컴 크롬 → 매크로 재시작★ 까지 각 PC가 자동으로 합니다\n` +
    `(info.txt 계정N_아이디/비번 + 파섹 주소록 peer_id 필요)`));
  if(!v) return;
  const n = acctNum(v);
  const byBase = {};
  for (const id of selectedPcs) {
    const b = baseId(id);
    const on = cardOnline(state[id]);
    if (!byBase[b] || (on && !byBase[b].on)) byBase[b] = {id, on};
  }
  // ★이미 그 계정인 PC는 뺀다★ — 본컴을 괜히 한 번 더 돌리면 게임만 끊긴다
  const targets = [], already = [], outSkip = [];
  for (const x of Object.values(byBase)) {
    const live = liveCardOf(baseId(x.id));
    const t = live ? live.pc_id : x.id;
    if (outSlotsOf(baseId(t)).has(n)) { outSkip.push(baseId(t)); continue; }   // ★#456★ 그 PC 의 계정 n 이 정지(OUT)
    if ((((t.match(ACCT_SUF_RE)||[])[1]) || 'a') === v) { already.push(baseId(t)); continue; }
    targets.push(t);
  }
  if(!targets.length){ showToast(outSkip.length ? `전환할 PC가 없습니다 — 계정 ${n} 이 정지(OUT): ${outSkip.join(', ')}` : `선택한 PC는 이미 전부 계정 ${n} 입니다`); clearSelection(); return; }
  if(!confirm(`${targets.length}대 → 계정 ${n} 통짜 전환` +
              (already.length ? `\n(이미 계정 ${n} 인 ${already.length}대는 제외)` : '') +
              (outSkip.length ? `\n(계정 ${n} 이 정지(OUT)라 제외: ${outSkip.join(', ')})` : '') +
              `\n\n① 본컴 런처 계정 교체 + 게임 실행 (파섹 경유)\n② 원격컴 크롬 로그인 교체\n③ 매크로 재시작\n\n` +
              `★대당 1~2분, 게임 세션 끊김★. 진행할까요?`))return;
  await withBulk(() => Promise.all(targets.map(id=>sendCmd(id,'switch_launcher',
        {acct_no:n, acct_index:1, acct_label:`계정${n}`, chrome_label:v}))));
  showToast(`🔁 ${targets.length}대 계정 ${n} 통짜 전환 시작 (결과는 텔레그램)`);
  loadCmdHistory();
  clearSelection();
}

// ─── ★전부 1번으로★ (2026-09-04 주인님 지시) ────────────────────────────────
//   원문: 「대시보드에 버튼하나 만들어 전부다 1번으로 라는 버튼만들고
//          ★계정1 아닌 컴퓨터들만★ 전환하도록하게 하는 기능이야」
//   ★선택 없이★ 함대 전체를 훑어 ★지금 계정1 이 아닌 물리 PC★ 만 골라 통짜 전환한다.
//   · 물리 PC당 1건 — 온라인 카드(=수신자)로만 보낸다 (switchAccountSelected 와 같은 규칙)
//   · 이미 계정1 인 PC 는 뺀다 — 본컴을 괜히 돌리면 게임만 끊긴다
//   · 오프라인 PC 도 뺀다 — 아무도 안 가져가는 고아 명령이 된다
//   ★A7★ 이건 ★사람이 누르는 버튼★ 이다(a7guard 는 내가 스크립트로 쏘는 것을 막는 규칙).
//     그래도 몇 대가 나가는지·사냥 중이 몇 대인지 ★세어서 보여주고★ 확인을 받는다.
async function switchAllToFirst() {
  const byBase = {};
  for (const id of Object.keys(state)) {
    const b = baseId(id);
    if (isFakePc(id)) continue;
    const on = cardOnline(state[id]);
    if (!byBase[b] || (on && !byBase[b].on)) byBase[b] = {id, on};
  }
  // ★★주인님 지시 (2026-09-04) — 「뭐 하고 있는애들은 그냥 전환 안 시켜도돼」★★
  //   처음엔 사냥 중인 PC 도 대상에 넣고 「끊깁니다」 경고만 했다. 그게 아니라
  //   ★일하고 있으면 아예 건드리지 않는다.★
  //   ★놀고 있는 것만 고른다★ — 화이트리스트로 둔다(블랙리스트는 새 상태가 생기면 샌다.
  //   실제로 sealed_dungeon·wardrobe 가 그렇게 새서 「빨간 오프라인」으로 보였다, 사고 393).
  const FREE = new Set(['idle', 'paused']);
  const targets = [], already = [], offline = [], busy = [], outSk = [];
  for (const x of Object.values(byBase)) {
    const b = baseId(x.id);
    if (!x.on) { offline.push(b); continue; }
    if (outSlotsOf(b).has(1)) { outSk.push(b); continue; }         // ★#456★ 계정1 이 정지(OUT)면 «전부 1번으로» 에서 뺀다
    const live = liveCardOf(b);
    const t = live ? live.pc_id : x.id;
    const suf = (((t.match(ACCT_SUF_RE)||[])[1]) || 'a');
    if (suf === 'a') { already.push(b); continue; }
    const st = (state[t]||{}).status || '';
    if (!FREE.has(st)) {                      // ★일하는 중이면 건너뛴다★
      busy.push(`${b}(${(STATUS_CFG[st]||{}).label || st || '?'})`);
      continue;
    }
    targets.push(t);
  }
  if (!targets.length) {
    showToast(`전환할 PC가 없습니다 — 이미 계정1: ${already.length}대`
              + (busy.length ? ` · 일하는 중 ${busy.length}대` : '')
              + (outSk.length ? ` · 계정1 정지(OUT) ${outSk.length}대` : '')
              + (offline.length ? ` · 오프라인 ${offline.length}대` : ''));
    return;
  }
  if (!confirm(`★${targets.length}대★ 를 계정1 로 통짜 전환합니다

`
      + `대상: ${targets.join(', ')}

`
      + (already.length ? `이미 계정1 (제외): ${already.length}대
` : '')
      + (offline.length ? `오프라인 (제외): ${offline.length}대
` : '')
      + (outSk.length ? `계정1 이 정지(OUT) (제외): ${outSk.join(', ')}
` : '')
      + (busy.length ? `일하는 중이라 ★건너뜁니다★: ${busy.join(', ')}
` : '')
      + `
① 본컴 런처 계정 교체 + 게임 실행 (파섹 경유)
`
      + `② 원격컴 크롬 로그인 교체
③ 매크로 재시작

`
      + `★대당 2~4분, 게임 세션 끊김★. 진행할까요?`)) return;
  await withBulk(() => Promise.all(targets.map(id => sendCmd(id, 'switch_launcher',
        {acct_no: 1, acct_index: 1, acct_label: '계정1', chrome_label: 'a'}))));
  showToast(`🔁 ${targets.length}대 → 계정1 통짜 전환 시작 (결과는 텔레그램)`);
  loadCmdHistory();
}

// ─── 판매(sell_all) — 거래소 지정가를 args.price로 전송 ─────────────────────────
// ★2026-08-14: 확정가의 정본을 localStorage → 서버 설정(/setting/sale_price)으로 이동★
// localStorage는 브라우저별이라 "사이트에서 바꿨는데 함대는 옛 가격" 혼선의 근원이었다.
// 이제 [확정]이 서버에 저장되고, 각 PC의 사냥종료 자동판매가 판매 시작마다 서버 확정가를
// 읽는다(sale.py _fetch_dashboard_price, v1.1.410+). localStorage는 서버 불통 시 폴백 캐시.
let salePriceServerOk=false;   // 이번 세션에 서버 확정가를 성공적으로 읽었는가
function getSalePrice() {
  const el=document.getElementById('sale-price');
  const v=parseInt((el&&el.value)||'0',10);
  return isNaN(v)?0:v;
}
function isSalePriceConfirmed(){ return salePriceServerOk || localStorage.getItem('sale_price_confirmed')==='1'; }
// ─── 각성전 난이도 프리셋 (2026-07-26) ────────────────────────────────────────
async function loadAwakenPreset(){
  try{
    const r=await fetch('/setting/awakening_preset');
    if(!r.ok)return;
    const v=(await r.json()).value||'default';
    const el=document.getElementById('awaken-preset');
    if(el)el.value=(v==='hard_up')?'hard_up':'default';
  }catch(e){}
}
async function setAwakenPreset(v){
  try{
    const r=await fetch('/setting/awakening_preset',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({value:v})});
    showToast(r.ok?(v==='hard_up'?'✓ 각성 난이도: 어려움→극한 (다음 입장부터)':'✓ 각성 난이도: 기본(자동)')
                  :'✗ 프리셋 저장 실패');
  }catch(e){showToast('✗ 프리셋 저장 실패');}
}

async function loadSalePrice() {
  const el=document.getElementById('sale-price'), btn=document.getElementById('sale-price-btn');
  if(!el||!btn) return;
  // 서버 확정가 1순위 — 어느 브라우저에서 열어도 같은 값(=함대가 실제로 쓰는 값)을 보여준다
  let v='';
  try{
    const r=await fetch('/setting/sale_price');
    if(r.ok){ v=String((await r.json()).value||'').trim(); if(v)salePriceServerOk=true; }
  }catch(e){}
  if(!v) v=localStorage.getItem('sale_price')||'';   // 서버 불통/미설정 → 옛 로컬 캐시
  if(v) el.value=v;                       // 프리셋에 없는 옛 저장값이면 select가 빈 값으로 남는다(재확정 유도)
  if(isSalePriceConfirmed()&&el.value){ el.disabled=true; el.classList.add('opacity-60'); btn.textContent='수정'; }
  else { el.disabled=false; el.classList.remove('opacity-60'); btn.textContent='확정'; }
}
async function toggleSalePrice() {
  const el=document.getElementById('sale-price'), btn=document.getElementById('sale-price-btn');
  if(isSalePriceConfirmed()){
    // 수정 모드 진입 — 서버 확정가 자체는 그대로 살아 있다(재확정 전까지 함대는 기존가 유지)
    salePriceServerOk=false;
    localStorage.setItem('sale_price_confirmed','0');
    el.disabled=false; el.classList.remove('opacity-60'); btn.textContent='확정'; el.focus();
  } else {
    const p=parseInt(el.value||'0',10);
    if(!p||p<=0){alert('거래소 가격을 선택하세요');return;}
    // ★서버에 저장해야 확정 — 실패하면 확정으로 치지 않는다(함대에 안 갔는데 갔다고 보이면 안 됨)★
    try{
      const r=await fetch('/setting/sale_price',{method:'POST',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({value:String(p)})});
      if(!r.ok){showToast('✗ 가격 저장 실패 — 다시 시도하세요');return;}
    }catch(e){showToast('✗ 가격 저장 실패 — 다시 시도하세요');return;}
    salePriceServerOk=true;
    localStorage.setItem('sale_price', String(p));
    localStorage.setItem('sale_price_confirmed','1');
    el.disabled=true; el.classList.add('opacity-60'); btn.textContent='수정';
    showToast(`거래소 가격 확정: ${p.toLocaleString()} — 전 함대 다음 판매부터 자동 적용`);
  }
}
async function sellAllSel() {
  const p=getSalePrice();
  if(p<=0||!isSalePriceConfirmed()){alert('먼저 거래소 가격을 입력하고 [확정] 하세요');return;}
  if(!selectedPcs.size){alert('PC를 선택하세요');return;}
  if(!confirm(`선택 ${selectedBases().length}대 판매 실행\n거래소 지정가: ${p.toLocaleString()}`))return;   // ★B-JS4★ 물리 PC 수
  await selCmd('sell_all',{price:p});
}
async function sellAllCard(pc) {
  const p=getSalePrice();
  if(p<=0||!isSalePriceConfirmed()){alert('먼저 상단 거래소 가격을 입력하고 [확정] 하세요');return;}
  if(!confirm(`${pc} 판매 실행\n거래소 지정가: ${p.toLocaleString()}`))return;
  closeCardMenu();
  const ok=await sendCmd(pc,'sell_all',{price:p});
  showToast(ok?`✓ 판매 → ${pc} (거래소가 ${p.toLocaleString()})`:`✗ 판매 전송 실패`);
  loadCmdHistory();
}

// ─── 카드 메뉴 ────────────────────────────────────────────────────────────────
function openCardMenu(pc_id, e) {
  e.stopPropagation();
  const menu=document.getElementById('card-menu');
  // 같은 카드 다시 클릭 → 메뉴 닫기
  if(menuPcId===pc_id && !menu.classList.contains('hidden')) {
    closeCardMenu();
    return;
  }
  menuPcId=pc_id;
  // 헤더에 실시간 상태 + 매크로 버전 표시 (메뉴 v2 — 열 때마다 state에서 스냅샷)
  const pc=state[pc_id]||{};
  const cfg=cardCfg(pc);
  const ver=pc.macro_version?`v${esc(pc.macro_version)}`:'';   // ★B-JS3 (2026-09-23)★ 매크로 보고값 → esc
  const _mAcct = isMultiAcct(pc_id) ? ` <span class="text-purple-300" style="font-size:11px">계정 ${esc(acctNumOf(pc_id))}</span>` : '';
  document.getElementById('menu-pc-label').innerHTML=
    `<span class="font-bold text-gray-100">${baseId(pc_id)}${_mAcct}</span>`+
    `<span class="inline-flex items-center gap-1 ${cfg.text}" style="font-size:11px"><span class="w-2 h-2 rounded-full ${cfg.badge}"></span>${cfg.label}</span>`+
    (ver?`<span class="text-gray-500 ml-auto" style="font-size:10px">${ver}</span>`:'');
  refreshAcctButtons(pc_id);   // 계정 버튼 활성/비활성 (MAX_ACCT 만큼, 있는 계정만, 현재 계정 ✓)
  refreshCardOnlyButtons(pc_id); // ★카드만★ 버튼 (본컴 안 건드림, 2026-08-27)
  refreshPinButtons(pc_id);      // ★PIN 막힘 풀기★ 계정별 (2026-09-26 pin_reset)
  refreshParsecButtons(pc_id); // 파섹 주소 없는 PC는 눌러도 소용없으니 흐리게
  menu.classList.remove('hidden');
  // ★★폭도 ★실측★ 한다 (2026-08-23 주인님 지적)★★
  //   원문: "카드에 오른쪽클릭할때 창을 넘어가서 가릴때가잇는데"
  //   ★내가 만든 회귀다★ — 여기 폭이 상수 246/250 으로 박혀 있었는데(옛 폭 238px),
  //   같은 날 패널을 238 → 360px 로 키우면서 이 숫자를 안 고쳤다. 약 120px 넘쳤다.
  //   ★바로 아래 주석이 "높이는 상수로 박지 말고 실측한다" 고 말하고 있는데
  //     폭에는 그게 적용이 안 돼 있었다★ — 같은 함정이 한 칸 옆에 남아 있던 것이다.
  //   offsetWidth 는 hidden 을 벗긴 뒤라 실제 값을 준다 → 앞으로 폭을 바꿔도 안 깨진다.
  const mw = menu.offsetWidth;
  let left = e.clientX;
  if(left + mw > window.innerWidth - 8) left = window.innerWidth - 8 - mw;
  if(left < 8) left = 8;
  // ★높이는 상수로 박지 말고 실측한다(2026-08-15 리뷰)★ — 예전엔 '472px' 같은 상수를
  //   손으로 적어뒀는데, 메뉴에 줄이 추가될 때마다 상수가 뒤처져서 화면 아래쪽 카드를 누르면
  //   맨 밑 버튼들(업데이트·삭제)이 화면 밖으로 나가 클릭도 스크롤도 안 됐다.
  //   hidden 을 벗긴 뒤라 offsetHeight 가 실제 값을 준다 → 앞으로 줄이 늘어도 안 깨진다.
  // ★메뉴가 화면보다 길면 스크롤 (2026-08-23)★ — 예전엔 top 을 8 로 밀어붙였는데,
  //   그래도 화면보다 길면 ★아래쪽 버튼이 잘려서 못 누른다.★ 잘리느니 스크롤이 낫다.
  menu.style.maxHeight = (window.innerHeight - 16) + 'px';
  menu.style.overflowY = 'auto';
  const mh = Math.min(menu.offsetHeight, window.innerHeight - 16);
  let top = e.clientY + 4;
  if(top + mh > window.innerHeight - 8) top = window.innerHeight - 8 - mh;
  if(top < 8) top = 8;
  menu.style.top=top+'px'; menu.style.left=left+'px';
}

function closeCardMenu(){
  document.getElementById('card-menu').classList.add('hidden');
  menuPcId=null;
}

async function cardCmd(command, args={}) {
  if(!menuPcId) return;
  await sendCmd(menuPcId,command,args);
  showToast(`✓ ${command} → ${menuPcId}`);
  loadCmdHistory();
  closeCardMenu();
}

function cardCmdSwitch() {
  const slot=prompt(`${menuPcId} — 전환할 슬롯 번호 (1~9):`, '1');
  if(slot===null){closeCardMenu();return;}
  const n=parseInt(slot);
  if(isNaN(n)||n<1||n>9){alert('1~9 사이 숫자를 입력하세요');return;}
  cardCmd('switch_char',{slot:n});
}

function openLogFromMenu(){const id=menuPcId; closeCardMenu(); openLogModal(id);}
function liveFromMenu(){const id=menuPcId; closeCardMenu(); openLive(id);}
function lanFromMenu(){
  const id=menuPcId, st=(state[id]||{}), u=st.lan_url||'';
  closeCardMenu();
  // ★내부망 서버가 안 열린 PC★ — 아직 구버전이거나 info.txt에 lan_prefix가 없거나
  //   내부망 랜선이 안 꽂힌 경우다. 조용히 아무 일도 안 하면 원인을 알 수 없으니 알려준다.
  if(!/^http:\/\/[\d.]+:\d+\/\?k=/.test(u)){
    // ★★사고 384 (주인님 지시) — ★매크로가 죽어도 화면은 봐야 한다★★
    //   주인님: 「오프라인되면 볼수가없네」
    //   매크로 화면서버(8765)는 매크로 안에 있어 같이 죽는다. 그런데 화면이
    //   ★제일 필요한 순간이 바로 그때★ 다. 업데이터는 살아 있으므로
    //   보기 전용 서버(8767)를 열어두고, 여기서 그리로 폴백한다.
    //   ★보기만 된다★ — 조작은 8765(매크로)가 계속 맡는다.
    const v = st._view_url||'';
    if(/^http:\/\/[\d.]+:\d+\/frame\.jpg\?k=/.test(v)){
      showToast('매크로가 꺼져 있어 ★업데이터 보기 전용★ 화면을 엽니다 (조작은 안 됩니다)');
      window.open(v,'_blank');
      return;
    }
    showToast('내부망 주소 없음 — 매크로 v1.1.358+ 이고 info.txt에 lan_prefix= 가 있어야 합니다');
    return;
  }
  window.open(u,'_blank');
}

// ─── 파섹 원격 (2026-08-15) ───────────────────────────────────────────────────
// 두 갈래가 있고 성격이 완전히 다르다.
//
//   🌐 파섹 웹 : https://web.parsec.app/?peer_id=<ID>  를 ★새 탭★으로 연다.
//       ★다중 접속은 이쪽만 된다★ — 탭마다 독립 인스턴스(WASM+워커+WebRTC)라 여러 대를
//       동시에 띄울 수 있다. 관제컴에 설치할 게 없다. 크롬 전용·H.264 전용.
//       iframe으로는 못 넣는다(web.parsec.app 이 X-Frame-Options: DENY + frame-ancestors 'self').
//
//   🎮 파섹 앱 : parsec://peer_id=<ID>  — OS 프로토콜 핸들러라 ★이 브라우저를 띄운 PC★
//       (=관제컴)에 설치된 파섹이 열린다. 서버나 대상 PC가 뭘 실행하는 게 아니다.
//       화질·지연은 이쪽이 낫지만 ★창은 한 번에 하나★다: 파섹은 %APPDATA%\Parsec\lock_client
//       를 배타 잠금(CreateFile dwShareMode=0)으로 잡아 인스턴스를 1개만 허용하고, 두 번째
//       실행은 argv를 실행 중인 창에 넘기고 죽는다(2026-08-15 실측: 종료코드 0 + 그 창이
//       대상 PC로 갈아탐). 앱으로도 동시에 여러 대를 띄우려면 ★포터블 모드★를 써야 한다
//       (parsecd.exe + appdata.json + parsecd-<빌드>.dll 을 한 폴더에 두면 그 폴더에만 상태를
//       가둬서 잠금이 갈린다 — 파섹 공식 문서가 안내하는 방식. 폴더마다 로그인 1회 필요).
//
// ★★URI 꼬리 `&host_secret=&a=` 를 절대 빼지 말 것 (2026-08-15 실측으로 잡은 함정)★★
//   `parsec://peer_id=<ID>` 만 쓰면 ★1초 만에 -6107(peer 못 찾음)★ 로 죽는다. 가짜 peer_id를
//   넣었을 때와 완전히 같은 증상이라 원인을 찾기 어렵다.
//   원인: 셸/브라우저가 `scheme://authority` 를 `scheme://authority/` 로 ★정규화하면서 슬래시를
//   덧붙인다★ → peer_id 가 "<ID>/" 가 돼 조회에 실패한다.
//   파섹 자기 대시보드가 만드는 링크에 의미 없어 보이는 꼬리 `&a=` 가 붙어 있는 게 바로 이
//   슬래시를 받아내는 완충장치다(dash.parsec.app 번들:
//   `window.location.assign("parsec://peer_id="+e+"&host_secret="+t+"&a=")`).
//   실측 A/B: 꼬리 없음 → -6107 즉사 / 꼬리 있음 → status 20 정상 진행(명령줄 형식과 동일).
//   ※URI는 `&` 구분, 명령줄(parsecd.exe peer_id=x:client_vsync=1)은 `:` 구분 — 섞으면 안 된다.
//   host_secret 은 남의 PC에 붙는 공유용이라 내 PC엔 빈 값으로 둔다.
// ★peer_id 의 출처 = 서버 주소록(POST /parsec/map), ★매크로가 아니다★.
//   매크로 보고에 의존하면 매크로가 죽는 순간 파섹 버튼도 사라지는데, 원격으로 들어가 봐야
//   하는 때가 정확히 그때다(2026-08-15 사용자 지적). 서버가 주소록을 들고 있으므로 대상 PC가
//   꺼져 있어도 버튼은 살아 있다. 서버가 카드마다(부계정 카드 포함) 이미 채워 보내준다.
// ★형제 카드로 폴백하지 않는다★ — 서버가 번호로 카드마다(부계정 카드 포함) 이미 채워주므로
//   폴백은 불필요하고, 굳이 남겨두면 '내 카드엔 없는데 옆 카드 값으로 열어버리는' 추측이 된다.
//   엉뚱한 PC를 여느니 안 여는 게 낫다는 원칙 그대로.
function parsecPeerOf(id){
  return (((state[id]||{}).parsec_peer_id)||'').trim();
}

// 주소 없는 PC의 파섹 버튼은 흐리게 — 20대를 하나씩 눌러보게 만들지 않는다.
function refreshParsecButtons(pc_id){
  const has = !!parsecPeerOf(pc_id);
  for(const bid of ['cm-parsec-web','cm-parsec-app','cm-bonview']){
    const b=document.getElementById(bid);
    if(!b) continue;
    b.style.opacity = has ? '' : '0.35';
    b.title = has ? b.title : '이 PC는 파섹 주소가 없습니다 — 파섹 컴퓨터 이름을 번호로 바꾼 뒤 관제컴에서 parsec_multi.py push';
  }
}

// ★조용히 죽지 않는다★ — 내부망 버튼과 같은 원칙. 안 되면 왜 안 되는지 말해준다.
function _parsecPeerOrWarn(id){
  const pid=parsecPeerOf(id);
  if(!pid) showToast(`파섹 주소 없음 (${baseId(id)}) — 그 PC 파섹 이름을 번호로 바꾸고 관제컴에서 "parsec_multi.py push" 하세요`);
  return pid;
}

function parsecWebFromMenu(){
  const id=menuPcId; closeCardMenu();
  const pid=_parsecPeerOrWarn(id); if(!pid) return;
  // noopener — 새 탭이 opener.location 으로 이 대시보드 탭을 가짜 로그인 페이지로 바꿔치기하는
  //   경로를 끊는다(대시보드는 비번 로그인이라 피싱 표적이 된다). 반환값은 안 쓴다.
  window.open(`https://web.parsec.app/?peer_id=${encodeURIComponent(pid)}`,'_blank','noopener');
  showToast(`🌐 파섹 웹 → ${baseId(id)} (새 탭 — 탭을 닫으면 접속도 끝납니다)`);
}

// ★본컴 화면 받기(2026-08-16)★ — 위 [🌐 파섹 웹]과 ★주체가 다르다★.
//   파섹 웹  : 이 브라우저(관제컴)가 본컴에 붙는다 → 사람이 본다.
//   본컴 보기: ★원격컴의 크롬(CDP)★이 파섹 웹 탭을 열어 본컴에 붙고, CDP로 찍어
//              버그폴더에 떨군다 → 업데이터가 1분 내 업로드 → 여기 [🐞]에서 보인다.
//   후자가 런처 자동화의 진짜 경로다(조작 주체=원격컴, 본컴엔 설치 0).
//   peer_id 는 서버가 카드에 실어준 parsec_peer_id 를 그대로 args 로 넘긴다 —
//   매크로는 주소록을 조회하지 않는다(매크로↔파섹 분리 원칙).
async function bonComViewFromMenu(){
  const id=menuPcId; closeCardMenu();
  const pid=_parsecPeerOrWarn(id); if(!pid) return;
  const st=((state[id]||{}).status)||'';
  if(st==='hunting' && !confirm(`${id} 는 지금 사냥 중입니다.\n매크로가 거부할 수 있습니다. 그래도 보낼까요?`)) return;
  const ok=await sendCmd(id,'chrome_view',{
    url:`https://web.parsec.app/?peer_id=${encodeURIComponent(pid)}`,
    shots:3, gap:5, tag:'boncom', size:'1280,720'});
  showToast(ok?`🖥 ${id} → 본컴 화면 촬영 지시 (약 30초 뒤 🐞 버그에서 확인)`
              :`✗ ${id} 본컴 보기 명령 실패`);
}

// ★본컴 계정 전환(2026-08-16)★ — args 를 ★비워서★ 보낸다.
//   peer_id 와 파섹 아이디/비번은 ★서버가 배달 직전에 채운다★(enrich_cmd_args).
//   그래서 이 브라우저는 비번을 모르고, 명령 이력에도 '***' 로만 남는다.
// ★switchLauncherFromMenu 제거(2026-08-16)★ — [계정 1~4] 가 대체.
//   그 버튼은 '몇 번째 줄'만 물어 acct_no 가 안 실렸고 계정 오전환 사고를 냈다.

// ★파섹 자격증명 저장(2026-08-16)★ — 서버 설정에 넣어두면 20대가 공용으로 쓴다.
//   ★불러오지 않는다★ — 저장만 하고 화면에는 다시 안 띄운다(브라우저에 남기지 않으려고).
async function saveParsecCreds(){
  const idEl=document.getElementById('ps-id'), pwEl=document.getElementById('ps-pw');
  const pid=(idEl.value||'').trim(), ppw=pwEl.value||'';
  if(!pid && !ppw){ showToast('아이디/비번을 입력하세요'); return; }
  try{
    if(pid) await fetch('/setting/parsec_id',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({value:pid})});
    if(ppw) await fetch('/setting/parsec_pw',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({value:ppw})});
    pwEl.value='';                                  // 입력칸에서 즉시 지운다
    showToast('✓ 파섹 계정 저장됨 (전 PC 공용)');
  }catch(e){ showToast('✗ 저장 실패: '+e); }
}

// ─── 계정 세부정보 표 (2026-08-16) ────────────────────────────────────────────
// 각 PC info.txt 의 계정N_아이디/이메일/휴대폰 을 PC×계정 표로 편다.
// ★한 물리 PC의 값이 형제 카드에 흩어져 있다★ — 지금 돌고 있는 계정의 매크로가 info.txt
//   전체를 보고하는데, 계정 전환 직후엔 카드마다 최신도가 다르다. base 로 묶어 합친다
//   (먼저 찾은 비지 않은 값 우선). 안 그러면 계정2 카드가 현역일 때 계정1 줄이 빈다.
function acctRows(){
  const byBase = {};
  Object.values(state).forEach(p=>{
    const b = baseId(p.pc_id||''); if(!b) return;
    const m = byBase[b] || (byBase[b] = {ids:{}, emails:{}, phones:{}, plats:{}});
    [['acct_ids','ids'],['acct_emails','emails'],['acct_phones','phones'],
     ['acct_platforms','plats']].forEach(([src,dst])=>{
      const o = p[src] || {};
      for(const k in o){ if(o[k] && !m[dst][k]) m[dst][k] = o[k]; }
    });
  });
  const rows = [];
  Object.keys(byBase).forEach(b=>{
    const m = byBase[b];
    for(let n=1; n<=MAX_ACCT; n++){
      const k = String(n);
      const id = m.ids[k]||'', em = m.emails[k]||'', ph = m.phones[k]||'', pl = m.plats[k]||'';
      if(!id && !em && !ph && !pl) continue;   // 아무것도 안 적은 계정은 줄을 만들지 않는다
      rows.push({pc:b, n, pl, id, em, ph});
    }
  });
  const num = s => { const mm = String(s).match(/(\d+)/); return mm ? parseInt(mm[1]) : 9999; };
  rows.sort((a,b)=> num(a.pc)-num(b.pc) || a.n-b.n);
  return rows;
}

// ★칸 하나 = 클릭하면 그 값만 복사(2026-08-16 사용자 지시)★
//   값을 인라인 onclick 에 넣으면 따옴표·역슬래시가 든 값에서 깨진다. data 속성 + 위임으로 받는다.
function acctCell(val, cls, ph){
  if(!val) return `<td class="acct-td ${cls} text-gray-700/70">${ph || '—'}</td>`;
  return `<td class="acct-td acct-cp ${cls}" data-v="${esc(val)}" title="클릭하면 복사: ${esc(val)}">`
       + `<span class="acct-val">${esc(val)}</span></td>`;
}

function renderAcctTable(){
  const rows = acctRows(), el = document.getElementById('acct-table');
  const cnt = document.getElementById('acct-count');
  if(!rows.length){
    if(cnt) cnt.textContent = '';
    el.innerHTML = '<div class="text-gray-500 py-10 text-center">아직 올라온 계정 정보가 없습니다.'
      + '<br><span class="text-xs">각 PC의 info.txt 에 계정N_플랫폼 / 계정N_아이디 / 계정N_이메일 / 계정N_휴대폰 을 채우면 여기에 나옵니다.</span></div>';
    return;
  }
  const pcs = new Set(rows.map(r=>r.pc));
  if(cnt) cnt.textContent = `${pcs.size}대 · 계정 ${rows.length}개`;

  // PC가 바뀌는 줄에만 PC명을 찍고 위쪽에 구분선 — 20대가 쌓여도 덩어리로 읽힌다
  let prev = null;
  const body = rows.map(r=>{
    const head = (r.pc !== prev); prev = r.pc;
    return `<tr class="acct-row${head ? ' acct-group' : ''}">`
      + `<td class="acct-td acct-pc">${head ? esc(r.pc) : ''}</td>`
      + `<td class="acct-td acct-n"><span class="acct-chip">${r.n}</span></td>`
      + acctCell(r.pl, 'acct-plat', '플랫폼?')
      + acctCell(r.id, 'acct-id')
      + acctCell(r.em, 'acct-em')
      + acctCell(r.ph, 'acct-ph')
      + '</tr>';
  }).join('');

  el.innerHTML = '<table class="acct-table"><colgroup>'
    + '<col style="width:88px"><col style="width:52px"><col style="width:104px">'
    + '<col style="width:auto"><col style="width:auto"><col style="width:132px"></colgroup><thead><tr>'
    + '<th>PC</th><th>계정</th><th>플랫폼</th><th>아이디</th><th>이메일</th><th>휴대폰</th>'
    + '</tr></thead><tbody>' + body + '</tbody></table>';
}

// 위임 리스너 — 표를 다시 그려도 한 번만 붙는다
document.addEventListener('click', function(e){
  const td = e.target.closest && e.target.closest('#acct-table td.acct-cp');
  if(!td) return;
  const v = td.getAttribute('data-v') || '';
  if(!v) return;
  navigator.clipboard.writeText(v).then(()=>{
    td.classList.add('acct-hit');
    setTimeout(()=>td.classList.remove('acct-hit'), 600);
    showToast('📋 ' + (v.length > 34 ? v.slice(0,34)+'…' : v));
  }, ()=>showToast('복사 실패 — 브라우저가 클립보드를 막았습니다'));
});

function openAcctModal(){ renderAcctTable(); document.getElementById('acct-modal').classList.remove('hidden'); }
function closeAcctModal(){ document.getElementById('acct-modal').classList.add('hidden'); }
function copyAcctTable(){
  const t = ['PC\t계정\t플랫폼\t아이디\t이메일\t휴대폰']
    .concat(acctRows().map(r=>[r.pc, r.n, r.pl, r.id, r.em, r.ph].join('\t'))).join('\n');
  navigator.clipboard.writeText(t).then(
    ()=>showToast('📋 복사했습니다 — 엑셀에 그대로 붙여넣으세요'),
    ()=>showToast('복사 실패 — 브라우저가 클립보드를 막았습니다'));
}

function parsecAppFromMenu(){
  const id=menuPcId; closeCardMenu();
  const pid=_parsecPeerOrWarn(id); if(!pid) return;
  location.href = `parsec://peer_id=${encodeURIComponent(pid)}&host_secret=&a=`;   // 꼬리 필수 — 위 주석
  showToast(`🎮 파섹 앱 → ${baseId(id)} (관제컴 파섹이 이 PC로 갈아탑니다)`);
}

async function sellAllFromMenu() {
  if(!menuPcId) return;
  const pc=menuPcId, p=getSalePrice();
  if(p<=0||!isSalePriceConfirmed()){alert('먼저 상단 거래소 가격을 입력하고 [확정] 하세요');return;}
  if(!confirm(`${pc} 전 캐릭 판매 실행\n거래소 지정가: ${p.toLocaleString()}`))return;
  closeCardMenu();
  const ok=await sendCmd(pc,'sell_all',{price:p});
  showToast(ok?`✓ 판매 → ${pc} (거래소가 ${p.toLocaleString()})`:`✗ 판매 전송 실패`);
  loadCmdHistory();
}

// ─── 준비(prepare) — 전 캐릭 순회: 정산(계정1회)→추출→개인/서버창고→인벤정렬→귀환주문서 ───
async function settleSel() {
  if(selectedPcs.size===0){showToast('PC를 먼저 선택하세요');return;}
  if(!confirm(`선택 ${selectedBases().length}대 준비 실행\n(전 캐릭: 정산(계정1회)→추출→창고보관→정렬→귀환주문서)`))return;   // ★B-JS4★ 물리 PC 수
  await selCmd('prepare');
}

async function settleFromMenu() {
  if(!menuPcId) return;
  const pc=menuPcId;
  if(!confirm(`${pc} 준비 실행\n(전 캐릭: 정산(계정1회)→추출→창고보관→정렬→귀환주문서)`))return;
  closeCardMenu();
  const ok=await sendCmd(pc,'prepare',{});
  showToast(ok?`✓ 준비 → ${pc}`:`✗ 준비 전송 실패`);
  loadCmdHistory();
}

async function screenshotFromMenu() {
  if(!menuPcId) return;
  const id=menuPcId; closeCardMenu();
  const res = await fetch(`/updater/command/${baseId(id)}`, {   // 업데이터=base id (멀티계정)
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({command:'screenshot'})
  });
  if(res.ok) showToast(`📸 ${id} 스크린샷 명령 전송` + (baseId(id)!==id?` (PC 단위 — 결과는 ${baseId(id)} 버그폴더)`:''));
  else showToast(`✗ 스크린샷 명령 실패`);
}

async function deletePCFromMenu() {
  if(!menuPcId) return;
  if(!confirm(`${menuPcId} 를 목록에서 삭제하시겠습니까?\n(로그, 명령 기록, 업데이터 정보 모두 삭제됩니다)`)) return;
  const id=menuPcId; closeCardMenu();
  const res = await fetch(`/status/${id}`,{method:'DELETE'});
  if(!res.ok){showToast(`✗ 삭제 실패 (${res.status})`);return;}
  delete state[id]; selectedPcs.delete(id);
  renderCards(); updateSelBar();
  showToast(`🗑 ${id} 삭제됨`);
}

// ─── WebSocket ────────────────────────────────────────────────────────────────
// ★WS state 렌더 디바운스(성능, 2026-07-21): 17대가 30초 주기 보고 = state 브로드캐스트가
//   ~2초에 한 번인데 그때마다 카드 전체 innerHTML 재구축은 낭비(장시간 열어두면 체감 느려짐).
//   700ms로 모아서 1회만 렌더.★
let _renderTimer=null;
function scheduleRender(){ if(_renderTimer) return; _renderTimer=setTimeout(()=>{_renderTimer=null; renderCards();},700); }

// ★카드 상태 = 판 번호(2026-09-23 반응속도 2단계)★ — 서버는 앞 판을 가진 화면에 바뀐 카드만
//   보낸다(state_diff: base=앞 판, upd=바뀐 카드, del=없어진 카드, retired·latest 는 바뀔 때만).
//   base 가 내 판과 다르면(끊겼다 붙음·놓침) 적용하지 않고 전량을 다시 달라고 한다 — 틀린
//   조각을 덧대는 것보다 한 통 늦는 게 낫다. 전량(state)은 언제나 통째로 갈아엎는다(예전과 같음).
let STATE_VER = -1, _resyncAsked = false;
function applyStateMsg(msg, sock){
  if (msg.type === 'state') {
    state = {}; (msg.pcs||[]).forEach(p=>{ state[p.pc_id] = p; });
    RETIRED = new Set(msg.retired||[]);
    if (msg.latest) latestVersions = msg.latest;
    STATE_VER = (typeof msg.ver === 'number') ? msg.ver : -1;
    _resyncAsked = false;
    return true;
  }
  if (typeof msg.base !== 'number' || msg.base !== STATE_VER) {
    STATE_VER = -1;
    // 전량이 올 때까지 한 번만 조른다(이미 날아오던 조각들이 줄줄이 또 조르지 않게)
    if (!_resyncAsked) {
      _resyncAsked = true;
      try { if (sock && sock.readyState === 1) sock.send(JSON.stringify({type:'resync'})); } catch(e) {}
    }
    return false;
  }
  (msg.upd||[]).forEach(p=>{ state[p.pc_id] = p; });
  (msg.del||[]).forEach(id=>{ delete state[id]; });
  if (msg.retired) RETIRED = new Set(msg.retired);
  if (msg.latest) latestVersions = msg.latest;
  STATE_VER = msg.ver;
  return true;
}

let _ws=null, _wsLastMsg=0, _wsVisSent=false, _wsFail=0, _wsTimer=null, _wsConnAt=0, _wsStaleSince=0, _wsRetryAt=0;
// ★#448 (2026-10-05 주인님 「F5 안 눌러도 문제없게 · 서버 괴롭히지 말고」)★ 연결 살아 있음 감시.
//   서버는 20초마다 ping(숨은 화면에도, 판 번호 ver 동봉)을 보낸다 → 45초(숨으면 90초) 아무것도 안 오면 죽은 소켓이다.
//   재접속은 2→4→8…60초 + 지터(탭이 여럿이어도 한꺼번에 몰리지 않게). 첫 메시지를 받으면 백오프 초기화.
//   페이지 새로고침·/status 반복 조회는 안 한다 — 재접속하면 서버가 전량 한 번을 준다(기존 길).
const WS_DEAD_MS=45000, WS_DEAD_HIDDEN_MS=90000, WS_CONNECT_MAX_MS=15000, WS_STALE_VER_MS=20000;
// ★#271 (2026-09-27 주인님 「라이브 안 쓰는데」)★ 숨은 화면(탭 뒤·최소화·크기 0 iframe)은 서버에 알려
//   상태·로그를 안 받는다. 보이게 되면 알리고 서버가 전량 한 번. 알림(소리)·ping 은 숨어도 온다.
function _wsHid(){ return document.hidden || innerWidth===0 || innerHeight===0; }
function _wsVis(){ const h=_wsHid(); if(_ws && _ws.readyState===1 && h!==_wsVisSent){ try{ _ws.send(JSON.stringify({t:'vis',h:h?1:0})); _wsVisSent=h; if(!h) _wsLastMsg=Date.now(); }catch(err){} } }
window.addEventListener('resize',_wsVis); setInterval(_wsVis,5000);
function _wsDot(on){ const d=document.getElementById('ws-dot'); if(d) d.className='w-2.5 h-2.5 rounded-full '+(on?'bg-green-500':'bg-red-500')+' transition-colors'; }
function _wsSchedule(){
  if(_wsTimer) return;
  const base=Math.min(60000, 2000*Math.pow(2,Math.min(_wsFail,5)));
  const wait=Math.round(base+Math.random()*base*0.5);
  _wsFail++; _wsRetryAt=Date.now()+wait;
  _wsTimer=setTimeout(()=>{ _wsTimer=null; _wsRetryAt=0; connectWS(); }, wait);
}
// 반개방(close 이벤트가 안 오는) 소켓을 버린다 — close() 만 부르고 onclose 를 기다리면 브라우저에 따라 몇 분이 걸린다.
function _wsAbandon(){
  const old=_ws; _ws=null;
  if(old){ old.onmessage=old.onclose=old.onerror=old.onopen=null; try{old.close();}catch(err){} }
  _wsDot(false); _wsSchedule();
}
// 살아 있나(타이머·보이게 될 때·온라인 복귀 공통). stale 이면 버리고 재접속 예약, 소켓이 없는데 예약도 없으면 바로 접속.
function _wsCheck(){
  if(!_ws){ if(!_wsTimer){ _wsFail=0; connectWS(); } return; }
  if(_ws.readyState===0){ if(Date.now()-_wsConnAt>WS_CONNECT_MAX_MS) _wsAbandon(); return; }
  if(_ws.readyState!==1){ _wsAbandon(); return; }
  if(Date.now()-_wsLastMsg>(_wsHid()?WS_DEAD_HIDDEN_MS:WS_DEAD_MS)) _wsAbandon();
}
// ping 의 ver 가 받은 판과 계속 다르면(연결은 사는데 상태 펌프가 죽은 경우) 전량을 한 번 조르고, 그래도 같으면 재접속.
function _wsPing(msg, ws){
  if(typeof msg.ver!=='number' || _wsHid() || msg.ver===STATE_VER){ _wsStaleSince=0; return; }
  const now=Date.now();
  if(!_wsStaleSince){ _wsStaleSince=now; return; }          // 처음 본 어긋남은 전송 중일 수 있다
  if(now-_wsStaleSince<WS_STALE_VER_MS) return;
  if(!_resyncAsked){ _resyncAsked=true; _wsStaleSince=now; try{ ws.send(JSON.stringify({type:'resync'})); }catch(err){} return; }
  _wsStaleSince=0; _wsAbandon();
}
// 화면 한쪽의 «갱신 N초 전 / 재연결 중» — 텍스트 한 칸만 1초마다 갱신(서버 요청 없음)
function _wsAgeTick(){
  const el=document.getElementById('ws-age'); if(!el) return;
  let t, warn=false;
  if(!_ws || _ws.readyState!==1){ const w=_wsRetryAt?Math.max(0,Math.ceil((_wsRetryAt-Date.now())/1000)):0; t='재연결 중'+(w?' '+w+'초':'…'); warn=true; }
  else { const a=Math.max(0,Math.round((Date.now()-_wsLastMsg)/1000)); t='갱신 '+a+'초 전'; warn=a>30; }
  if(el.textContent!==t){ el.textContent=t; el.className='text-xs '+(warn?'text-amber-400':'text-gray-500'); }
}
setInterval(_wsAgeTick,1000);
function connectWS() {
  const proto=location.protocol==='https:'?'wss':'ws';
  const ws=new WebSocket(`${proto}://${location.host}/ws?h=${_wsHid()?1:0}&e=${window.top!==window?1:0}`);
  _ws=ws; _wsLastMsg=Date.now(); _wsConnAt=Date.now(); _wsVisSent=_wsHid(); _wsStaleSince=0;
  // ★새 소켓은 새 판부터(2026-09-23 반증 B2-2)★ — 앞 소켓에서 resync 를 조르고 전량을 못 받은 채
  //   끊기면 _resyncAsked 가 남아, 새 소켓에서 조각이 어긋나도 다시 안 졸라 화면이 멈췄다.
  STATE_VER = -1; _resyncAsked = false;
  ws.onopen=()=>{ if(_ws===ws) _wsDot(true); };
  ws.onmessage=(e)=>{
    if(_ws!==ws) return;
    _wsLastMsg=Date.now(); _wsFail=0;
    const msg=JSON.parse(e.data);
    if(msg.type==='ping'){ _wsPing(msg, ws); return; }
    if(msg.type==='state'||msg.type==='state_diff'){ if(applyStateMsg(msg, ws)){pendSweep();updResultSweep();scheduleRender();} }   // pendSweep = 사고 308-b ①효과 관측 해제(상태가 실제로 바뀌면 표시를 지운다)
    else if(msg.type==='log'&&logModalPc===msg.pc_id){appendLogLine(msg.level,msg.message);}
    else if(msg.type==='cmd_history'){renderCmdHistory(msg.commands||[]);}
    else if(msg.type==='char_info'){handleCharInfoMsg(msg);}
    else if(msg.type==='corridor_progress'){handleCorridorMsg(msg);}
    else if(msg.type==='alert'){handleAlert(msg);}
  };
  ws.onclose=(e)=>{
    if(_ws!==ws) return;                              // 이미 버린 소켓의 늦은 close
    _ws=null; _wsDot(false);
    if(e&&e.code===1008){location.reload();return;}   // 세션 무효(만료 등) → 새로고침으로 로그인 이동
    _wsSchedule();
  };
}

// ★반개방 소켓 감시(2026-07-25, 사용자: "새로고침해야만 상태 바뀜"): 프록시/절전으로 WS가
//   close 이벤트 없이 조용히 죽으면 '연결된 척 수신 0'이 됨 — 함대가 30초마다 보고하므로
//   90초 무수신이면 죽은 것. close()로 onclose→재연결 경로를 강제 발동.★
setInterval(_wsCheck,5000);   // #448 45초(숨으면 90초) 무수신이면 버리고 재접속 — 숨어도 서버가 20초마다 ping(#271)
window.addEventListener('online',()=>{ if(!_ws && _wsTimer){ clearTimeout(_wsTimer); _wsTimer=null; _wsRetryAt=0; _wsFail=0; connectWS(); } else _wsCheck(); });

// ─── 회랑 진행 (2026-08-01): 전광판 '회랑 남음' 타일 + 스프레드 '회랑' 열 갱신 ──
let corridorRemaining={};   // {pc_id: {remaining, total, stale}}
// ★★'안 돈 PC' 를 0 으로 세지 않는다 (2026-08-24 주인님 지적)★★
//   만료 스냅샷(stale) = 수·토 22시 리셋을 지난 옛 판 → 이번 판은 ★한 칸도 안 돌았다.★
//   그러니 남은 수는 remaining(옛 값)이 아니라 ★total★ 이다.
//   실측 2026-08-24 01:24 — 고치기 전 29 / 참값 102(만료 14대가 통째로 0이었다).
//   ★자기 검증 장치★: 타일 title 에 '신선 n대 + 미착수 m대' 를 적어 둔다.
//   숫자가 또 이상해 보이면 마우스만 올리면 어느 쪽이 부풀었는지 바로 갈린다.
function updateCorridorTile(){
  let rem=0,has=false,nFresh=0,nStale=0,remStale=0;
  // ★은퇴·계정없음은 「회랑 남음」에서도 뺀다(2026-09-23, 주인님 —
  //   「회랑 계정들 전부 뱃지 달려 있는데 남음 31 은 뭐냐」)★
  //   corridorRemaining 은 pc_id 키 클라이언트 캐시라, 그 PC 가 은퇴·계정없음으로
  //   바뀌어도 마지막 스냅샷이 영영 안 지워진다 — stale 이면 ★total 전체★ 를 "안 돈
  //   것"으로 다시 더해서(위 주석 참고) 다시는 안 돌 PC 의 옛 정원이 매번 쌓였다.
  //   isCorridorDone(뱃지)과 ★같은 규칙★(isExcludedPc) 을 쓴다(§A12).
  Object.entries(corridorRemaining).forEach(([pc,v])=>{
    if(!v) return;
    if(isExcludedPc(pc)) return;
    if(v.stale){
      if(typeof v.total==='number'){has=true;nStale++;remStale+=v.total;rem+=v.total;}
    } else if(typeof v.remaining==='number'){has=true;nFresh++;rem+=v.remaining;}
  });
  const el=document.getElementById('cnt-corridor');
  if(el){
    // ★서버값 있으면 그게 최종값(2026-09-23, §A12)★ — 아래 상세(nFresh/nStale)는
    //   클라 계산에서 그대로 보여준다(툴팁용, 서버는 총합만 준다).
    const ss = serverSum();
    // 서버가 회랑 스냅샷을 하나도 못 가졌으면 null → 「–」(폴백의 has=false 와 같은 뜻)
    el.textContent = ss ? (ss.corridor_remaining != null ? String(ss.corridor_remaining) : '–') : (has?String(rem):'–');
    // ★툴팁 내역도 숫자와 같은 출처에서(2026-09-23 반증 #4)★ — 숫자는 서버, 내역은 화면 캐시면
    //   「남음 5 = 신선 3 + 미착수 4」 처럼 어긋났다. 서버값이 있으면 서버 corridor_detail 을 쓴다.
    const cd = (ss && ss.corridor_detail) ? ss.corridor_detail
      : {fresh_n: nFresh, fresh_left: rem-remStale, stale_n: nStale, stale_left: remStale};
    const t=el.closest('.stat-tile');
    // ★줄바꿈은 String.fromCharCode(10) 으로 만든다★ — 이 파일은 파이썬 문자열 안에
    //   들어 있어서 백슬래시 이스케이프가 중간 도구에 먹히는 일이 잦다(실제로 먹혔다).
    const NL = String.fromCharCode(10);
    if(t)t.title = '회랑을 아직 다 못 돈 캐릭터 수 (적 진영 제외 · 수·토 22시 리셋)'
      + NL + `· 이번 판에 보고한 ${cd.fresh_n}대: 남은 ${cd.fresh_left}`
      + NL + `· 리셋 뒤 아직 시작 안 한 ${cd.stale_n}대: 남은 ${cd.stale_left} (지난 판 정원 기준)`
      + NL + '※ 회랑을 한 번도 보고한 적 없는 PC 는 아직 여기에 안 들어갑니다'
      + NL + serverSumNote() + (ss ? '' : ageNote(CORRIDOR_AT, '회랑 목록', 600000));
  }
}
async function loadCorridorSummary(){
  try{
    const r=await fetch('/corridor/progress');if(!r.ok)return;
    const d=await r.json();CORRIDOR_AT=sumClock();corridorRemaining={};
    Object.entries(d.pcs||{}).forEach(([pc,v])=>{corridorRemaining[pc]={remaining:v.remaining,total:v.total,stale:!!v.stale};});
    updateCorridorTile();
    scheduleRender();   // 🌀 뱃지도 갱신 (만료로 사라진 PC 반영)
  }catch(e){}
}
// ★5분 주기 재조회★ — 수·토 22시 리셋 경계가 지나면 서버가 옛 스냅샷을 만료 처리하는데,
// 페이지를 안 새로고침해도 뱃지·타일이 5분 안에 따라오게 한다 (2026-08-05 "뱃지 안 사라짐" 사고)
setInterval(loadCorridorSummary,300000);
function handleCorridorMsg(msg){
  corridorRemaining[msg.pc_id]={remaining:(msg.data||{}).remaining,total:(msg.data||{}).total,stale:false};  // 방금 온 보고 = 신선
  updateCorridorTile();
  scheduleRender();  // 카드 🌀 회랑 완료 뱃지 즉시 반영
  loadCharTable();   // 스프레드 '회랑' 열 갱신 (악몽 진행도와 같은 패턴)
}
loadCorridorSummary();

// ─── 렌탈 계정 관리 (킬스위치) — main 계정 전용 (2026-08-06) ─────────────────
// 서버가 rental_kill 설정 하나에 '차단 테넌트 목록'을 담는다. 화면은 항상 ★전체 목록★을
// 다시 보내 부분 갱신으로 인한 유실을 막는다(체크 두 개를 빠르게 눌러도 마지막 상태가 정답).
let rentalTenants = [];
async function loadRentalTenants(){
  try{
    const r = await fetch('/tenants?t='+Date.now(), {cache:'no-store'});
    if(!r.ok) return;
    const d = await r.json();
    rentalTenants = d.tenants || [];
    // 렌탈 계정이 하나도 없으면 버튼도 숨긴다 (빈 패널을 열 이유가 없다)
    const btn = document.getElementById('rental-btn');
    if(btn && d.is_main && rentalTenants.length) btn.classList.remove('hidden');
  }catch(e){}
}
function openRentalModal(){
  document.getElementById('rental-modal').classList.remove('hidden');
  renderRentalList();
  loadRentalTenants().then(renderRentalList);
}
function closeRentalModal(){ document.getElementById('rental-modal').classList.add('hidden'); }
function renderRentalList(){
  const box = document.getElementById('rental-list');
  if(!box) return;
  if(!rentalTenants.length){ box.innerHTML = '<div class="text-gray-500">등록된 렌탈 계정이 없습니다.</div>'; return; }
  // ★이름이 아니라 인덱스를 넘긴다★ — 테넌트명에 따옴표가 섞이면 onclick 문자열이 깨진다
  box.innerHTML = rentalTenants.map((t,i)=>{
    const killed = !!t.killed;
    return `<div class="flex items-center justify-between gap-3 bg-gray-800/50 border ${killed?'border-rose-800':'border-gray-700'} rounded-lg px-3 py-2">
      <div class="min-w-0">
        <div class="font-semibold text-gray-200 truncate">${esc(t.name)}</div>
        <div class="text-[11px] ${killed?'text-rose-400':'text-emerald-400'}">${killed?'⛔ 이용 중지됨':'✅ 이용 중'}${t.has_chat?'':' · <span class="text-gray-500">텔레그램 미등록</span>'}</div>
      </div>
      <button onclick="toggleRentalKill(${i},${killed?'false':'true'})"
        class="shrink-0 px-3 py-1 rounded-lg text-xs font-semibold ${killed?'bg-emerald-800/70 hover:bg-emerald-600 text-emerald-100':'bg-rose-800/70 hover:bg-rose-600 text-rose-100'}">
        ${killed?'이용 재개':'이용 중지'}</button>
    </div>`;
  }).join('');
}
async function toggleRentalKill(idx, kill){
  const target = rentalTenants[idx];
  if(!target) return;
  const name = target.name;
  const msg = kill ? `'${name}' 계정의 이용을 중지할까요?\n\n· 대시보드 로그인 즉시 차단\n· 대여 프로그램은 10분 안에 자동 정지`
                   : `'${name}' 계정의 이용을 재개할까요?\n\n· 10분 안에 자동으로 다시 동작합니다`;
  if(!confirm(msg)) return;
  // 목록 전체를 다시 계산해서 보낸다 (서버는 이 한 줄이 곧 차단 명단)
  const names = rentalTenants.filter(t => (t.name===name) ? kill : t.killed).map(t=>t.name);
  try{
    const r = await fetch('/setting/rental_kill', {method:'POST', headers:{'Content-Type':'application/json'},
                          body: JSON.stringify({value: names.join(',')})});
    const d = await r.json().catch(()=>({}));
    if(!r.ok || !d.ok){ showToast('✗ 변경 실패'); return; }
    if(d.truncated) showToast('⚠ 목록이 너무 길어 잘렸습니다 — 확인 필요');
    showToast(kill ? `⛔ ${name} 이용 중지` : `✅ ${name} 이용 재개`);
  }catch(e){ showToast('✗ 변경 실패'); return; }
  await loadRentalTenants();
  renderRentalList();
}
loadRentalTenants();

// ─── 서버 재시작 감지 → 자동 새로고침 ────────────────────────────────────────
// ★새로고침 연쇄 막기 (2026-09-23 팜뷰 반증 #2)★ — 재배포 동안 옛·새 인스턴스가 번갈아 /ping 에
//   답하면 boot 가 A→B→A 로 흔들려 새로고침이 이어졌다(팜뷰 옆 창 «응답없음» 방아쇠 후보).
//   ① 진행 중 가드(겹친 폴링·새로고침 중 재호출 무시) ② 같은 새 boot 를 ★연속 두 번★ 봐야 한 번 새로고침
//   ③ 떠난 boot 는 sessionStorage 에 적어 새 화면이 옛 인스턴스 답을 기준값·변화로 안 읽는다
//   ④ 한 탭에서 60초 안 재새로고침 금지. sessionStorage 가 막혀도 ①②는 그대로 돈다.
let serverBoot=null, _bootCand=null, _bootBusy=false, _bootReloading=false;
const _BOOT_SS='dashBootReload', BOOT_RELOAD_MIN_GAP_MS=60000;
let BOOT_PING_TIMEOUT_MS=4000;
// sessionStorage 가 막힌 창(반증 J2 — 막히면 새로고침이 다시 이어졌다)은 window.name 에 적는다(같은 탭 새로고침에 남는다)
function _bootMem(){
  let raw=null;
  try{ raw=sessionStorage.getItem(_BOOT_SS); }catch(e){ try{ const n=String(window.name||''); if(n.startsWith(_BOOT_SS+':')) raw=n.slice(_BOOT_SS.length+1); }catch(_){} }
  try{ const m=JSON.parse(raw||'null'); return (m&&typeof m==='object')?m:{}; }catch(e){ return {}; }
}
function _bootMemSet(v){
  const t=JSON.stringify(v);
  try{ sessionStorage.setItem(_BOOT_SS, t); }catch(e){ try{ window.name=_BOOT_SS+':'+t; }catch(_){} }
}
async function checkServerBoot(){
  if(_bootBusy||_bootReloading) return;
  _bootBusy=true;
  try{
    // ★답 없는 ping 이 가드를 영영 쥐지 않게 4초 제한 (반증 J1)★
    const _ac=(typeof AbortController!=='undefined')?new AbortController():null;
    let _to=null;
    const _late=new Promise((_,rej)=>{ _to=setTimeout(()=>{ try{_ac&&_ac.abort();}catch(e){} rej(new Error('ping 시간초과')); }, BOOT_PING_TIMEOUT_MS); });
    let r; try{ r=await Promise.race([fetch('/ping',_ac?{cache:'no-store',signal:_ac.signal}:{cache:'no-store'}), _late]); } finally { clearTimeout(_to); }
    if(!r.ok)return;
    const b=(await r.json()).boot;
    if(!b) return;
    const m=_bootMem(); const old=Array.isArray(m.old)?m.old:[];
    if(serverBoot===null){ serverBoot=(old.includes(b)&&m.to)?m.to:b; return; }   // 최초 = 기준값(떠난 boot 면 옮겨 간 쪽)
    if(b===serverBoot||old.includes(b)){ _bootCand=null; return; }
    if(_bootCand!==b){ _bootCand=b; return; }                // 한 번 더 같은 새 boot 를 볼 때까지
    if(typeof m.at==='number' && Date.now()-m.at < BOOT_RELOAD_MIN_GAP_MS) return;
    _bootReloading=true;
    _bootMemSet({old:[...old, serverBoot].slice(-5), to:b, at:Date.now()});
    location.reload();                                        // boot 바뀜(두 번 확인) = 서버 재시작 → 새로고침 한 번
  }catch(e){/* 재시작 중이라 연결 실패 = 무시, 다음 폴링에서 감지 */}
  finally{ _bootBusy=false; }
}

// ─── 명령 내역 ────────────────────────────────────────────────────────────────
async function loadCmdHistory() {
  loadUpdHistory();
  const res=await fetch('/commands/recent'); if(!res.ok) return;
  renderCmdHistory((await res.json()).commands||[]);
}
// ★업데이터 명령도 내역에 보인다 (2026-09-23 배포 반증 #2)★ — 업데이터 큐는 10분 만료·같은 종류 덮어쓰기·
//   팜뷰 처리가 있는데 대시보드엔 보이는 곳이 없어 «눌렀는데 사라짐» 을 가를 수 없었다(사고 146 과 같은 눈).
const UPD_ST={pending:['대기','text-yellow-500'], acked:['업데이터 받음','text-green-500'],
  expired:['만료(10분 안 가져감)','text-red-400'], superseded:['덮임(같은 명령 다시 누름)','text-gray-500'],
  handed_noack:['업데이터가 받아감 — ack 없음(돌았을 수 있음)','text-amber-400'],
  fv_claimed:['팜뷰 처리 중','text-yellow-500'], fv_done:['팜뷰 완료','text-green-500'],
  fv_failed:['팜뷰 실패','text-red-400'], fv_unknown:['팜뷰 응답 없음 — 실행됐는지 모름','text-red-400']};
async function loadUpdHistory() {
  try {
    const res=await fetch('/updater/commands/recent?limit=20'); if(!res.ok) return;
    renderUpdHistory((await res.json()).commands||[]);
  } catch(e) {}
}
function renderUpdHistory(cmds) {
  const el=document.getElementById('upd-history'); if(!el) return;
  if(!cmds.length){el.innerHTML='<div class="text-gray-600">없음</div>';return;}
  el.innerHTML=cmds.map(c=>{
    const st=UPD_ST[c.status]||[String(c.status||''),'text-gray-500'];
    return `<div class="flex gap-2 items-center py-0.5">
      <span class="text-gray-600 shrink-0" title="보는 기기의 로컬 시각">${esc(fmtLocalAt(c.created_at, 11, 19))}</span>
      <span class="text-indigo-400 shrink-0">${esc(c.pc_id)}</span>
      <span class="text-gray-200">${esc(c.command)}</span>
      <span class="${st[1]} ml-auto shrink-0" title="${esc(c.status)}">${esc(st[0])}</span>
    </div>`;
  }).join('');
}
function renderCmdHistory(cmds) {
  // ★사고 308-b — ack/만료/취소를 카드 표시에 반영한다★
  //   이 함수는 WS `cmd_history` 와 loadCmdHistory() 의 ★공통 싱크★ 다.
  //   예전엔 여기서 카드를 다시 그리지 않아 ack 이 화면에 못 닿았다.
  try { if (pendFromHistory(cmds)) { pendSweep(); scheduleRenderNow(); } } catch(e) {}
  const el=document.getElementById('cmd-history');
  if(!cmds.length){el.innerHTML='<div class="text-gray-600">없음</div>';return;}
  el.innerHTML=cmds.map(c=>{
    const sc=c.status==='acked'?'text-green-500':(c.status==='pending'?'text-yellow-500':(c.status==='cancelled'?'text-red-400 line-through':'text-gray-500'));
    const cancelBtn = c.status==='pending'
      ? `<button onclick="cancelCmd(${c.id})" class="ml-1 text-gray-600 hover:text-red-400 transition-colors leading-none" title="취소">✕</button>`
      : '';
    return `<div class="flex gap-2 items-center py-0.5">
      <span class="text-gray-600 shrink-0" title="보는 기기의 로컬 시각">${esc(fmtLocalAt(c.created_at, 11, 19))}</span>
      <span class="text-indigo-400 shrink-0">${esc(c.pc_id)}</span>
      <span class="text-gray-200">${esc(c.command)}</span>
      <span class="${sc} ml-auto shrink-0">${esc(c.status)}</span>${cancelBtn}
    </div>`;
  }).join('');
}
async function cancelCmd(cmd_id) {
  // ★B-N1 (2026-09-23) 200 ≠ 취소★ — 서버는 이미 처리된 명령에 200 + {ok:false} 를 준다.
  //   예전엔 res.ok 만 봐서 못 취소한 것도 「✕ 명령 취소됨」 이었다. 본문 j.ok 로 가른다.
  // ★B-CQ10★ WS 로 이미 매크로에 간 명령은 {delivered:true} — 취소가 아니라 정지로 끊어야 한다.
  try {
    const res=await fetch(`/commands/${cmd_id}`,{method:'DELETE'});
    let j=null; try{ j=await res.json(); }catch(e){ j=null; }
    if(res.ok && j && j.ok===true) showToast('✕ 명령 취소됨');
    else if(j && j.delivered) showToast('⚠ 이미 전달됨 — 정지로 끊으세요');
    else showToast(res.ok ? '✗ 취소 못 함 — 이미 처리된 명령' : '✗ 취소 실패');
  } catch(e) { showToast('✗ 취소 실패'); }
}

// ─── 로그 모달 ────────────────────────────────────────────────────────────────
// ★★2026-08-20: 업데이터 로그를 같이 본다★★
//   매크로가 죽으면 그 PC 는 완전 실명이 된다(PC-23 사고). 그때 유일하게 살아 있는 눈이
//   업데이터인데, 그 로그는 C:\auto\updater.log 에만 있어서 대시보드로는 볼 수 없었다.
//   이제 /updater/logs/{basePc} 를 같이 읽어 ★시간순으로 섞어★ 보여준다.
//   줄 앞의 M(매크로)/U(업데이터) 뱃지로 출처를 구분한다.
function _basePc(id){ return ACCT_SUF_RE2.test(id||'') ? id.slice(0,-1) : (id||''); }

async function openLogModal(pc_id) {
  logModalPc=pc_id;
  document.getElementById('log-modal-title').textContent=`로그 — ${pc_id}`;
  document.getElementById('log-modal').classList.remove('hidden');
  renderLogTabs();
  await loadLogs();
}

function setLogSrc(src){ logModalSrc=src; renderLogTabs(); loadLogs(); }

function renderLogTabs(){
  // 탭 색은 ★여기서만★ 정한다(마크업에는 className 을 두지 않는다 — 두 군데에 있으면
  // 반드시 한쪽만 고쳐서 어긋난다).
  const on ='px-2 py-1 rounded bg-indigo-600 text-white font-semibold';
  const off='px-2 py-1 rounded bg-gray-800 text-gray-400 hover:bg-gray-700';
  const m={both:'log-tab-both',macro:'log-tab-macro',upd:'log-tab-upd'};
  for(const k in m){ const b=document.getElementById(m[k]); if(b) b.className=(logModalSrc===k?on:off); }
}

async function loadLogs(){
  const pc=logModalPc, src=logModalSrc;
  const el=document.getElementById('log-entries');
  if(!pc){ return; }
  el.innerHTML='<div class="text-gray-600">로딩 중...</div>';
  const wantM=(src==='both'||src==='macro'), wantU=(src==='both'||src==='upd');
  // ★병렬로 받는다★ — 순차로 받으면 한쪽 서버 지연이 그대로 두 배가 된다.
  //   한쪽이 실패해도(그 PC 는 업데이터 로그가 아직 없을 수 있다) 나머지는 그린다.
  const [rm,ru]=await Promise.all([
    wantM?fetch(`/logs/${encodeURIComponent(pc)}`).then(r=>r.ok?r.json():null).catch(()=>null)
         :Promise.resolve(null),
    wantU?fetch(`/updater/logs/${encodeURIComponent(_basePc(pc))}`).then(r=>r.ok?r.json():null).catch(()=>null)
         :Promise.resolve(null),
  ]);
  // ★늦게 온 결과가 화면을 덮지 않게★ — 탭을 연달아 누르거나 다른 PC 로 옮기면 먼저
  //   띄운 요청이 나중에 도착해 ★엉뚱한 PC 의 로그★를 그린다. 실제로 이 프로젝트에서
  //   "분명히 PC-20 을 열었는데 PC-10 로그가 보인다" 류의 오독이 나오는 경로다.
  if(logModalPc!==pc||logModalSrc!==src) return;
  if(!rm&&!ru){el.innerHTML='<div class="text-red-400">로드 실패</div>';return;}
  let rows=[];
  if(rm&&rm.logs) rows=rows.concat(rm.logs.map(l=>({...l,src:'M'})));
  if(ru&&ru.logs) rows=rows.concat(ru.logs.map(l=>({...l,src:'U'})));
  // created_at 은 "YYYY-MM-DDTHH:MM:SS" 고정폭이라 문자열 비교 = 시간 비교다.
  rows.sort((a,b)=>String(a.created_at||'').localeCompare(String(b.created_at||'')));
  if(rows.length>2000) rows=rows.slice(-2000);   // 두 소스를 합치면 최대 3000줄 — 상한을 건다
  el.innerHTML='';
  // ★B-JS6 (2026-09-23)★ 줄머리 시각은 보는 기기 로컬(created_at 은 UTC naive) — 매크로 원문 로그와 같은 벽시계
  rows.forEach(l=>appendLogLine(l.level,`${fmtLocalAt(l.created_at, 11, 19)} ${l.message}`,l.src));
  el.scrollTop=el.scrollHeight;
}

function appendLogLine(level, msg, src) {
  const el=document.getElementById('log-entries');
  const d=document.createElement('div');
  d.className=`${LOG_COLOR[level]||'text-gray-400'} whitespace-pre-wrap break-all leading-5`;
  // ★뱃지는 createElement + textContent 로만 붙인다★
  //   여기서 innerHTML 을 쓰면 ★로그 본문이 HTML 로 해석★돼 2026-07-27 XSS 감사 결론
  //   (로그는 전부 textContent 로만 그린다)이 통째로 되돌아간다. 로그 문자열에는
  //   게임/서버가 준 임의 문자가 그대로 들어온다.
  if(src){
    const b=document.createElement('span');
    b.className=(src==='U')?'mr-1 px-1 rounded bg-amber-900/60 text-amber-300'
                           :'mr-1 px-1 rounded bg-sky-900/60 text-sky-300';
    b.textContent=src;
    d.appendChild(b);
  }
  // src 없이 부르던 기존 호출(WS 실시간 로그)은 뱃지 없이 예전과 똑같이 그려진다.
  d.appendChild(document.createTextNode(msg));
  el.appendChild(d); el.scrollTop=el.scrollHeight;
}
function closeLogModal(){logModalPc=null;document.getElementById('log-modal').classList.add('hidden');}

async function requestLogs() {
  if (!logModalPc) return;
  await sendCmd(logModalPc, 'get_logs', {});
  showToast(`📥 ${logModalPc} 로그 요청 전송`);
  // 3초 후 자동 새로고침
  setTimeout(() => { if (logModalPc) openLogModal(logModalPc); }, 3000);
}

// ─── 토스트 ──────────────────────────────────────────────────────────────────
// ═══════════════════════════════════════════════════════════════════════════
// ★★AI 던전 추천 (2026-08-22 주인님 지시)★★
//
//   주인님 원문: "직원들이 존나 헷갈려하고있어 오늘 어떤 캐릭터의 던전을 돌아야할지
//     … 내가 그걸 일일이 얘기해주는건 너무 번잡하고 내가 부재일때가 있으니까 힘들어"
//
//   ★기준은 주인님이 준 그대로다 (추측 금지)★
//     · 오드에너지 `840(+115)/840` 에서
//         앞 숫자   = ★매일 차는 에너지★ → 이걸 먼저 태워야 안 버린다
//         괄호 안   = 아이템으로 충전해둔 별도 에너지 (급하지 않다)
//         분모      = ★계정 단위★ 속성. 840=구독 / 560=구독 해제
//     · 구독이면 던전 한 판에 80 소모 = ★2배로 돈다★ → 우선순위 위
//     · 구독 해제면 한 판 40 + 거래소 판매 불가 + 원격창고 불가
//     · ★파워 전투력 300,000 이상만 던전 투입★ (주인님 운영 기준)
//
//   ★계정 단위다★ — 주인님: "840 560 이게 계정단위야 캐릭터단위가 아니라".
//   그래서 계정(카드)으로 묶고, 구독 배지는 계정에 붙인다.
//
//   완료 체크는 ★서버★ 에 저장한다 — 직원이 여러 명이라 브라우저에 두면 공유가 안 된다.
//   게임일은 ★새벽 5시★ 기준(주인님 지시). 5시 전이면 전날로 친다.
// ═══════════════════════════════════════════════════════════════════════════
let aiLang = localStorage.getItem('aiLang') || 'vi';   // ★기본 베트남어 (직원분들)★
// ★AI 모달 ★안에서만★ 쓰는 상태 라벨★ — 이름에 ai 를 박은 이유가 있다.
//   카드·전광판·자동진행 confirm 문장은 ★한국어 전용 영역★ 이다(페이지에 언어 전환이 없다).
//   거기서 이 함수를 부르면 주인님 화면이 베트남어로 바뀐다. ★부르지 말 것.★
//   AI 모달만 aiLang 을 따르는데 STATUS_CFG 라벨이 한국어라 한 줄에 두 언어가 섞였다
//   (실측 2026-08-28 프로덕션: `ĐANG SĂN` 배지 옆에 「사냥 중」).
function aiStLabel(st) {
  const c = STATUS_CFG[st];
  if (!c) return st || '';
  return (aiLang === 'vi' && c.vi) ? c.vi : (c.label || st || '');
}
// ★★던전 탭 — 상위/하위 통합 (2026-09-09 주인님 지시)★★
//   원문: "ai 버튼에 상위던전 하위던전 나눠서 나열했잖아 이젠 이름 던전 으로 해서
//          통합시켜서 리스팅해"
//   2026-08-23 에 파워 280,000 기준선으로 '상위'/'하위' 두 목록으로 갈랐던 것을
//   한 목록('dg')으로 합쳤다. ★파워로 거르지 않는다★ — 오드에너지를 읽은 캐릭은 전부 나온다.
//   정렬·구독배지·에너지 표시·완료 체크(키 'pc:slot')는 ★그대로★.
//   옛 저장값 'hi'/'lo' 는 'dg' 로 읽는다(통합 전에 열어 둔 브라우저).
let aiFilter = localStorage.getItem('aiFilter') || 'dg';   // 'dg' 던전 / 'hunt' 사냥 / 'kina' 키나
if (aiFilter === 'hi' || aiFilter === 'lo') aiFilter = 'dg';
let aiDone = { day: '', keys: [] };
// ★파워 필터(2026-11-24 주인님 「800K 이상, 800아래 400이상, 400아래 280이상, 280아래 200이상」)★
//   구간은 [min, max) — 800K 이상 / 400K~800K 미만 / 350K~400K 미만 / 280K~350K 미만 / 200K~280K 미만 (겹치지 않는 다섯 구간). '' = 전체.
//   파워 모름(0)·200K 미만은 «전체»에서만 보인다. 같은 버튼을 다시 누르면 해제.
const AI_PW_BANDS = [
  {k:'800', min:800000, max:Infinity, ko:'800K 이상', vi:'≥800K'},
  {k:'400', min:400000, max:800000, ko:'800K~400K', vi:'800K~400K'},
  {k:'350', min:350000, max:400000, ko:'400K~350K', vi:'400K~350K'},
  {k:'280', min:280000, max:350000, ko:'350K~280K', vi:'350K~280K'},   // ★2026-11-30 정정★ 옛 키 '280'(280~400) 저장값은 이 구간으로 읽힌다 — 멈춘 필터 없음
  {k:'200', min:200000, max:280000, ko:'280K~200K', vi:'280K~200K'},
];
let aiPwFilter = '';
try { const _pf = localStorage.getItem('aiPwFilter') || ''; if (AI_PW_BANDS.some(b => b.k === _pf)) aiPwFilter = _pf; } catch(e) {}
function aiPwMatch(pw, key){
  if (!key) return true;
  const b = AI_PW_BANDS.find(x => x.k === key);
  const n = Number(pw);
  if (!b || !isFinite(n) || n <= 0) return false;
  return n >= b.min && n < b.max;
}
function setAiPw(k){
  aiPwFilter = (aiPwFilter === k) ? '' : (AI_PW_BANDS.some(b => b.k === k) ? k : '');
  try{ localStorage.setItem('aiPwFilter', aiPwFilter); }catch(e){}
  renderAiPlan();
}

const AI_T = {
  vi: { title:'🤖 Hầm ngục hôm nay', power:'Lực', energy:'Năng lượng', bonus:'thêm', conquest:'Chinh phục', transcend:'Siêu việt', sanc:'Thánh địa', gakin:'Kina khắc',
        slot:'Ô', chars:'nhân vật', sub:'Có đăng ký', nosub:'KHÔNG đăng ký',
        warn:'⚠ Không đăng ký — 1 lượt chỉ 40 NL, không bán được ở chợ, không dùng được kho từ xa',
        empty:'Chưa có dữ liệu. Hãy chạy thu thập thông tin trước.',
        fDg:'🏰 Hầm ngục', fHunt:'🏹 Đang săn', fKina:'💰 Kina',
        kinaTitle:'💰 Kina kho (chỉ tài khoản có gói)',
        kinaFoot:'Chỉ hiện tài khoản đang có gói (mẫu số Odd ≥700). Kina kho dùng chung theo tài khoản.',
        kinaNone:'Chưa đọc được kina kho của tài khoản có gói nào.',
        kinaSummary:(n,k)=>`${n} tài khoản · tổng ${k}`,
        kinaHPc:'PC', kinaHSrv:'Máy chủ', kinaHKina:'Kina kho',
        kinaHAcct:'Tài khoản', kinaAcct:(n)=>`TK${n}`,
        kinaSearch:'🔍 Tìm máy chủ…',
        kinaNoHit:(q)=>`Không có máy chủ nào khớp "${q}".`,
        kinaHSold:'Đã bán', kinaReset:'↺ Xoá dấu',
        kinaSold:(n,m)=>`Đã bán ${n}/${m}`,
        kinaResetTip:'Xoá toàn bộ dấu đã bán (tự động xoá lúc 5h sáng)',
        kinaResetAsk:(n)=>`Xoá ${n} dấu đã bán?`,
        kinaResetOk:'✓ Đã xoá dấu đã bán',
        huntTitle:'🏹 Chưa săn xong', huntNone:'✅ Tất cả tài khoản đã săn xong hôm nay.',
        huntBusy:'ĐANG SĂN', huntOff:'ngoại tuyến', huntSlot:'ô', huntLeft:'còn',
        huntBusyOther:(a)=>`máy này đang chạy tài khoản ${a}`,
        huntHuman:'⚠ CẦN NGƯỜI', huntHumanWhy:(a,w)=>`tài khoản ${a}: ${w} — máy tự đánh 2 lần không qua, cần người vào đánh tay`,
        huntHumanWho:(n,sl)=>` · nhân vật ${n} (ô ${sl})`,
        huntStale:(d)=>`im lặng ${d} ngày`, huntStaleNote:'thẻ cũ — không tính vào số còn lại',
        huntFoot:'Tài khoản chưa xong hôm nay (theo ô). Nếu máy đó đang săn bằng tài khoản khác thì có nhãn ĐANG SĂN. Tài khoản im lặng nhiều ngày được tách riêng và KHÔNG tính vào số còn lại. Tự cập nhật theo thời gian thực.',
        huntSummary:(pc,ac,sl)=>`${pc} máy · ${ac} tài khoản · còn ${sl} ô`,
        foot:'Tất cả nhân vật (không lọc theo lực) · tài khoản CÓ đăng ký lên trước · ưu tiên nhân vật còn nhiều năng lượng hằng ngày. Đánh dấu xong sẽ được lưu (vẫn ở nguyên chỗ), tự reset lúc 5 giờ sáng.',
        summary:(a,c,d)=>`${a} tài khoản · ${c} nhân vật · đã xong ${d}` },
  ko: { title:'🤖 오늘의 던전', power:'파워', energy:'에너지', bonus:'보너스', conquest:'정복', transcend:'초월', sanc:'성역', gakin:'각인키나',
        slot:'슬롯', chars:'캐릭', sub:'구독 O', nosub:'구독 X',
        warn:'⚠ 구독 해제 — 한 판 40에너지, 거래소 판매 불가, 원격창고 불가',
        empty:'데이터가 없습니다. 먼저 정보수집을 돌려주세요.',
        fDg:'🏰 던전', fHunt:'🏹 사냥', fKina:'💰 키나',
        kinaTitle:'💰 창고키나 (구독한 계정만)',
        kinaFoot:'구독한 계정만 보입니다(오드에너지 분모 ≥700). 창고키나는 계정 단위 공유값입니다.',
        kinaNone:'창고키나를 읽은 구독 계정이 아직 없습니다.',
        kinaSummary:(n,k)=>`구독 계정 ${n}개 · 합계 ${k}`,
        kinaHPc:'PC', kinaHSrv:'서버', kinaHKina:'창고키나',
        kinaHAcct:'계정', kinaAcct:(n)=>`계정${n}`,
        kinaSearch:'🔍 서버 검색…',
        kinaNoHit:(q)=>`"${q}" 에 맞는 서버가 없습니다. (읽은 게 없는 게 아니라 검색 결과입니다)`,
        kinaHSold:'판매완료', kinaReset:'↺ 체크 리셋',
        kinaSold:(n,m)=>`판매 ${n}/${m}`,
        kinaResetTip:'판매완료 체크를 전부 지웁니다 (새벽 5시에도 자동으로 지워집니다)',
        kinaResetAsk:(n)=>`판매완료 체크 ${n}개를 전부 지울까요?`,
        kinaResetOk:'✓ 판매완료 체크를 지웠습니다',
        huntTitle:'🏹 아직 사냥 안 끝난 계정', huntNone:'✅ 오늘 전 계정이 사냥을 마쳤습니다.',
        huntBusy:'사냥중', huntOff:'오프라인', huntSlot:'슬롯', huntLeft:'남음',
        huntBusyOther:(a)=>`이 컴퓨터는 지금 계정${a} 이 돌고 있습니다`,
        huntHuman:'⚠ 사람이 가야 함', huntHumanWhy:(a,w)=>`계정${a}: ${w} — 매크로가 2회 시도하고 못 잡았습니다`,
        huntHumanWho:(n,sl)=>` · ${n} (슬롯 ${sl})`,
        huntStale:(d)=>`${d}일째 소식 없음`, huntStaleNote:'옛 카드 — 남은 수에 안 셉니다',
        huntFoot:'오늘 슬롯을 다 못 끝낸 계정만 (슬롯 기준). 그 컴퓨터가 다른 계정으로 사냥 중이면 사냥중 배지가 붙습니다. 며칠째 안 뜬 계정은 따로 갈라 놓고 남은 수에 안 셉니다(옛 카드가 박제된 것이라 오늘 안 한 게 아닙니다). 실시간으로 갱신됩니다.',
        huntSummary:(pc,ac,sl)=>`${pc}대 · 계정 ${ac}개 · 남은 슬롯 ${sl}`,
        foot:'파워 구분 없이 전부 · 구독 계정이 위 · 매일 차는 에너지 많은 순. 완료 체크는 저장되며(자리는 안 움직임) 새벽 5시에 리셋됩니다.',
        summary:(a,c,d)=>`계정 ${a}개 · 캐릭 ${c}명 · 완료 ${d}` },
};

// ★게임일 — 새벽 5시 경계 (주인님 지시)★ 5시 전이면 전날로 친다.
function aiGameDay(){
  // ★B-JS11 (2026-09-23)★ 5시 경계는 ★KST★ — 베트남 폰에서도 한국 리셋에 맞춰 체크가 풀린다.
  return fmtKstTs(new Date(kstGameDayNum(Date.now()) * 86400000 - KST_OFF_MS)).slice(0, 10);
}

// `840(+115)/840` → {daily:840, bonus:115, max:840}. 못 읽으면 null.
// ★파워 전투력 표시(2026-11-17 주인님)★ 천 단위 ★내림★ + K — 400,912 → «400K». ≥400K 노랑 · <400K 빨강. 0(못 읽음)은 «–».
function aiPowerK(pw){
  const n = Math.floor((Number(pw) || 0) / 1000);
  if (!(Number(pw) > 0)) return {txt:'–', color:'#9ca3af'};
  return {txt: n + 'K', color: n >= 400 ? '#facc15' : '#f87171'};
}
// ★계정 단위 횟수(정복 62·초월 14)★ 한도를 넘으면 빨강. 모름(''·null·undefined·숫자 아님) = «—» (0 과 구분).
// ★주간 플레이 횟수는 수요일 05:00 에 0 으로 초기화(주인님 «주간 정복 횟수»)★ — 리셋 이전에 읽은 값은 0 으로 본다.
//   모름(''·null)은 그대로 모름. resetAwareTicket 과 같은 판정(isBeforeReset) · 수집 시각 모름이면 원본 그대로.
function resetAwarePlays(collected_at, raw){
  if (raw === '' || raw == null) return raw;
  if (!collected_at || !isBeforeReset(collected_at)) return raw;
  return 0;
}
// ★에너지 꽉참 = 진한 파랑(2026-11-19 주인님 «840/840 꽉차면 파란색 진한걸로»)★ — 분모 모르면(0) 꽉참 아님.
function aiEnergyFull(daily, max){ return Number(max) > 0 && Number(daily) >= Number(max); }
// ★성역(루드라) 티켓 칸(2026-11-19)★ — ★캐릭터 표 성역 열과 같은 값·같은 규칙★(§A12): charTableData 의 sanctuary
//   (loadCharTable 이 resetAwareSanctuary 를 이미 적용 — 리셋 이전이면 «초기화됨»). 못 읽음(빈 값·null) = «?» (0 아님).
// ★각인키나(2026-11-23 주인님)★ — 캐릭터 표 각인키나 열과 같은 값(charTableData.gakin_kina). 매크로는 못 읽으면 0 을 보내므로
//   값 없음·0·숫자 아님은 «모름»(0 으로 보여 주지 않는다). 읽은 값은 천 단위 쉼표.
// ★직업(2026-11-25 주인님 「직업도 나오면 좋겠는데 파워 앞에」)★ — 서버가 이미 주는 char_class. 모르면 아무것도 안 그린다(자리표시 없음).
//   색은 캐릭터 표 직업 열과 같은 표(classColors)를 쓴다.
const AI_CLS_COLOR = {'궁성':'text-green-400','검성':'text-orange-400','치유성':'text-pink-400','호법성':'text-purple-400','정령성':'text-blue-400','살성':'text-red-400','마도성':'text-cyan-400'};
//   ★열 맞춤(2026-11-25 주인님 「직업이 다르다고 삐뚤빼뚤」)★ — 직업 글자 수(살성 2·치유성 3)와 무관하게 칸 폭 고정. 모르면 빈 칸(폭 유지).
function aiClsHtml(v){
  const t = (v == null) ? '' : String(v).trim();
  const w = 'display:inline-block;flex:none;width:3.2rem';
  if (!t || t === '-' || t === '—') return `<span class="text-xs" style="${w}"></span>`;
  return `<span class="text-xs font-bold ${AI_CLS_COLOR[t] || 'text-gray-300'}" style="${w}">${esc(t)}</span>`;
}
// 칸 폭 한 곳(각 칸이 flex 에서 줄어들지 않게 flex:none) — 값 길이가 달라도 다음 칸 시작 x 가 같다
function aiCell(w){ return `display:inline-block;flex:none;width:${w}`; }
// ★강화석(2026-11-30 주인님 「강화석 정보가 나오는데는 따로없네」)★ — 매크로 enh_inject 가 싣는 enh_stone(정수)·enh_stone_at(UTC).
//   키 없음 = 모름 → «—»(0 이 아니다). 읽은 지 2일이 넘으면 흐리게 + 나이 표시(매크로의 일일던전 고르기도 2일 지난 값은 무시한다).
function enhStoneHtml(r){
  const n = (r && r.enh_stone != null && r.enh_stone !== '') ? Number(r.enh_stone) : NaN;
  if (!isFinite(n)) return '<span class="text-gray-600">—</span>';
  const t = r.enh_stone_at ? Date.parse(String(r.enh_stone_at).replace(' ', 'T') + (/[zZ]|[+-]\d\d:?\d\d$/.test(String(r.enh_stone_at)) ? '' : 'Z')) : NaN;
  const ageD = isFinite(t) ? (Date.now() - t) / 86400000 : NaN;
  const old = isFinite(ageD) && ageD > 2;
  const tip = isFinite(ageD) ? ` title="읽은 지 ${ageD < 1 ? Math.max(0, Math.round(ageD * 24)) + '시간' : Math.floor(ageD) + '일'} 전"` : '';
  return `<span class="${old ? 'text-gray-500' : 'text-sky-300'}" style="${old ? 'opacity:.55' : ''}"${tip}>${n.toLocaleString()}${old ? ' ·' + Math.floor(ageD) + '일' : ''}</span>`;
}
// ★패킷 로스터(2026-12-12)★ — 매크로 pkt_publish 가 싣는 pkt_roster {odd, odd_bonus, kina, at(본컴 시계 초)}. 없으면 «—».
//   ESC·캐릭 변경 창을 열 때만 갱신되므로 «나이» 를 같이 보인다(10분↑ 흐리게, 1일↑ 더 흐리게). 값이 null 이면 그 칸만 «?» (0 이 아니다).
function pktRosterAge(at){
  const t = Number(at);
  if (!isFinite(t) || t <= 0) return NaN;
  return Math.max(0, Date.now() / 1000 - t);
}
function pktRosterHtml(r){
  const p = r && r.pkt_roster;
  if (!p || typeof p !== 'object') return '<span class="text-gray-600">—</span>';
  const num = v => (v == null || v === '' || !isFinite(Number(v))) ? '?' : Number(v).toLocaleString();
  const age = pktRosterAge(p.at);
  const old = isFinite(age) && age > 600;
  const ageTxt = !isFinite(age) ? '' : age < 90 ? Math.round(age) + '초' : age < 5400 ? Math.round(age / 60) + '분' : age < 129600 ? Math.round(age / 3600) + '시간' : Math.floor(age / 86400) + '일';
  const bonus = (p.odd_bonus != null && Number(p.odd_bonus) > 0) ? '<span class="text-gray-500" data-bonus="1">(+' + num(p.odd_bonus) + ')</span>' : '';
  return `<span class="${old ? 'text-gray-500' : 'text-emerald-300'}" style="${old ? 'opacity:.6' : ''}" title="패킷 로스터 · ${ageTxt ? ageTxt + ' 전' : '시각 모름'}">오드 ${num(p.odd)}${bonus} · 키나 ${num(p.kina)}${ageTxt ? ' <span class="text-gray-500">' + ageTxt + '</span>' : ''}</span>`;
}
function aiGakinTxt(v){ const n = Number(v); return (v === '' || v == null || !isFinite(n) || n <= 0) ? '모름' : n.toLocaleString(); }
// ★PC 번호순(2026-11-23 주인님)★ — PC-01, 02 … 숫자순, 같은 PC 안에서는 본카드 → b → c → d. 모르는 이름은 맨 뒤(이름순).
function aiPcOrder(pc){
  const m = /^PC-(\d+)([a-z]?)$/i.exec(String(pc || ''));
  return m ? [Number(m[1]), m[2] ? m[2].toLowerCase().charCodeAt(0) - 96 : 0] : [1e9, 0];
}
// ★성역 «안 쓴 티켓»(꽉참) 판정 한 곳(2026-12-01 주인님 「성역 1/1 은 빨간색」, §A12)★ — 캐릭터 표·그룹 뱃지·AI 모달이 같은 규칙.
//   `N/M` 과 보너스형 `N(+K)/M` 모두 첫 수 N ≥ 분모 M 이면 꽉참. 장비전투력 2700 미만은 성역 대상이 아니라 제외(기존 규칙).
function sancIsFull(sanc, gearPower){
  const m = (sanc && sanc !== '–') ? String(sanc).match(/(\d+).*\/(\d+)/) : null;
  return !!m && Number(gearPower) >= 2700 && parseInt(m[2]) > 0 && parseInt(m[1]) >= parseInt(m[2]);
}
function aiSancTxt(v){ const t = String(v == null ? '' : v).trim(); return t ? t : '?'; }
function aiCountFmt(v, limit){
  if (v === '' || v == null) return {txt:'—', color:'#9ca3af'};
  const n = Number(v);
  if (!isFinite(n)) return {txt:'—', color:'#9ca3af'};
  return {txt: n + '/' + limit, color: n > limit ? '#f87171' : '#d1d5db'};
}
function aiParseOdd(s){
  const m = String(s||'').match(/^\s*([\d,]+)\s*(?:\(\+?([\d,]+)\))?\s*\/\s*([\d,]+)/);
  if(!m) return null;
  const n = v => parseInt(String(v||'0').replace(/,/g,''), 10) || 0;
  return { daily:n(m[1]), bonus:n(m[2]), max:n(m[3]) };
}

async function aiLoadDone(){
  try{
    const r = await fetch('/setting/ai_dungeon_done');
    const j = await r.json();
    const v = JSON.parse(j.value || '{}');
    // ★게임일이 바뀌었으면 통째로 버린다 = 새벽 5시 리셋★
    aiDone = (v && v.day === aiGameDay()) ? {day:v.day, keys:v.keys||[]} : {day:aiGameDay(), keys:[]};
  }catch(e){ aiDone = {day:aiGameDay(), keys:[]}; }
}

// ★★판매완료 체크 (2026-08-31 주인님 지시) — aiDone 과 같은 규약★★
//   저장은 서버 설정이다(브라우저가 아니다) — 여럿이 같이 보는 화면이라
//   한 사람이 체크하면 다른 사람 화면에도 있어야 한다.
//   ★게임일(새벽 5시)이 바뀌면 통째로 버린다★ — 어제 판 것이 오늘 체크로 남으면
//   「판 줄 알았는데 안 팔림」이 된다.
let aiKinaSold = { day: '', keys: [] };

async function aiLoadKinaSold(){
  try{
    const r = await fetch('/setting/ai_kina_sold');
    const j = await r.json();
    const v = JSON.parse(j.value || '{}');
    aiKinaSold = (v && v.day === aiGameDay()) ? {day:v.day, keys:v.keys||[]}
                                              : {day:aiGameDay(), keys:[]};
  }catch(e){ aiKinaSold = {day:aiGameDay(), keys:[]}; }
}

async function aiSaveKinaSold(){
  aiKinaSold.day = aiGameDay();
  try{
    await fetch('/setting/ai_kina_sold', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({value: JSON.stringify(aiKinaSold)})});
  }catch(e){ showToast('⛔ 판매완료 저장 실패'); }
}

async function aiToggleKinaSold(key, el){
  const i = aiKinaSold.keys.indexOf(key);
  if (i >= 0) aiKinaSold.keys.splice(i,1); else aiKinaSold.keys.push(key);
  // ★줄은 안 움직인다★ — 그 자리에서 흐려지기만 한다(던전 탭과 같은 규칙)
  const tr = el && el.closest('tr');
  if (tr) tr.style.opacity = (i >= 0) ? '' : '.45';
  const c = document.getElementById('ai-kina-cnt');
  if (c) c.textContent = kinaSoldLabel();
  await aiSaveKinaSold();
}

function kinaSoldLabel(){
  const T = AI_T[aiLang] || AI_T.vi;
  const rows = kinaSorted();
  const n = rows.filter(r => aiKinaSold.keys.includes(r.pid)).length;
  return T.kinaSold(n, rows.length);
}

async function aiResetKinaSold(){
  const T = AI_T[aiLang] || AI_T.vi;
  if (!confirm(T.kinaResetAsk(aiKinaSold.keys.length))) return;
  aiKinaSold.keys = [];
  await aiSaveKinaSold();
  kinaPaint();
  showToast(T.kinaResetOk);
}

async function aiSaveDone(){
  aiDone.day = aiGameDay();
  try{
    await fetch('/setting/ai_dungeon_done', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({value: JSON.stringify(aiDone)})});
  }catch(e){ showToast('⛔ 완료 체크 저장 실패'); }
}

async function aiToggleDone(key, el){
  const i = aiDone.keys.indexOf(key);
  if (i >= 0) aiDone.keys.splice(i,1); else aiDone.keys.push(key);
  await aiSaveDone();
  renderAiPlan();
}

function setAiLang(l){
  aiLang = l; localStorage.setItem('aiLang', l);
  document.getElementById('ai-lang-vi').className = 'text-xs px-2 py-1 rounded font-bold ' + (l==='vi'?'bg-fuchsia-700 text-white':'bg-gray-700 text-gray-300');
  document.getElementById('ai-lang-ko').className = 'text-xs px-2 py-1 rounded font-bold ' + (l==='ko'?'bg-fuchsia-700 text-white':'bg-gray-700 text-gray-300');
  renderAiPlan();
}

// ★★계정 헤더에 '플랫폼 + 아이디' 를 크게 (2026-08-22 주인님 지시)★★
//   원문: "애들이 얘기하는게 컴퓨터에서 계정변경하는게 바로 눈에 안보인다고하니까
//          PC-01 구독 옆에 플랫폼이랑 아이디 빡 적어주는게 좋을거같아"
//   ★이 팝업은 '작업 지시서' 다★ — 직원분은 이걸 보고 ★그 PC 에서 계정을 바꾼다.★
//   그런데 어느 아이디로 바꿔야 하는지가 없으면, 결국 다시 물어봐야 한다
//   (이 기능을 만든 이유 자체가 '물어보는 걸 없애는 것' 이었다).
//   · 플랫폼(NC / 전화번호 / 구글)은 로그인 화면이 서로 달라서 먼저 알아야 한다
//   · ★구글은 눈에 띄게★ — 지뢰 C1: 구글 계정은 CDP 자동 로그인이 구조적으로 안 되고
//     사람이 직접 해야 한다. 색을 달리해 '이건 손이 더 간다' 를 미리 알린다
//   · 아이디는 ★보고 타이핑하는 값★ 이라 monospace + user-select:all (클릭 한 번에 전체 선택)
// info.txt 의 플랫폼 표기(NC / 전화번호 / 구글 …)를 현재 언어로. 모르는 값은 원문 유지.
function aiPlatLabel(raw){
  const v = String(raw||'').trim();
  if (!v) return '';
  if (/구글|google/i.test(v))            return aiLang==='vi' ? 'Google'      : '구글';
  if (/전화|폰|핸드폰|phone|번호/i.test(v)) return aiLang==='vi' ? 'Số điện thoại' : '전화번호';
  if (/카카오|kakao/i.test(v))            return aiLang==='vi' ? 'Kakao'       : '카카오';
  if (/네이버|naver/i.test(v))            return aiLang==='vi' ? 'Naver'       : '네이버';
  if (/애플|apple/i.test(v))              return aiLang==='vi' ? 'Apple'       : '애플';
  if (/^\s*nc\s*$/i.test(v) || /엔씨|플레이엔씨|plaync/i.test(v)) return 'NC';
  return v;                                  // ★모르는 값은 함부로 안 바꾼다★ — 원문이 정보다
}
function aiAcctInfo(pcid){
  const n  = acctNumOf(pcid);
  const M  = groupAcctMaps(baseId(pcid));
  const st = state[pcid] || {};
  const id   = st.acct_id || M.ids[n] || '';
  let   plat = (st.acct_platforms && st.acct_platforms[n]) || M.plats[n] || '';   // ★let★ — 아래에서 번역해 덮는다
  if (!id && !plat) return '';
  const goog = isGooglePlat(plat);
  // ★★플랫폼도 번역한다 (2026-08-22 주인님 지적)★★
  //   주인님: "베트남어로 보여야하는데 전화번호랑 구글은 한글이면 어떻게 ㅋㅋㅋ"
  //   ★i18n 은 '내가 쓴 문장' 만 번역하고 끝나기 쉽다★ — info.txt 에서 올라온 값
  //   (NC / 전화번호 / 구글)은 데이터라서 번역 대상에서 빠져 있었다.
  //   화면에 뜨는 글자는 출처가 어디든 그 화면 언어여야 한다.
  //   info.txt 표기가 흔들리므로(구글/google/Google 계정 …) 부분일치로 본다.
  plat = aiPlatLabel(plat);
  const pchip = plat
    ? `<span style="background:${goog?'rgba(234,179,8,.22)':'rgba(59,130,246,.20)'};`
      + `color:${goog?'#fde047':'#93c5fd'};border:1px solid ${goog?'#eab308':'#60a5fa'};`
      + `padding:1px 7px;border-radius:6px;font-size:12px;font-weight:800;flex:none">${esc(plat)}</span>`
    : '';
  const idtxt = id
    ? `<span style="font-family:ui-monospace,Consolas,monospace;font-size:14px;font-weight:700;`
      + `color:#e5e7eb;user-select:all;cursor:text" title="${aiLang==='vi'?'Nhấp để chọn toàn bộ':'클릭하면 전체 선택'}">${esc(id)}</span>`
    : '';
  return `<span style="display:inline-flex;align-items:center;gap:6px">${pchip}${idtxt}</span>`;
}

async function openAiPlan(){
  document.getElementById('ai-modal').classList.remove('hidden');
  await aiLoadDone();
  await aiLoadKinaSold();          // ★판매완료 체크도 서버에서 받아온다 (2026-08-31)★
  setAiLang(aiLang);
}

// ★항상 지금 정보수집 상태로 다시 계산한다 (주인님 지시)★ — 캐시하지 않는다.
function aiBuildPlan(){
  const acc = {};
  (charTableData||[]).forEach(r => {
    const oe = aiParseOdd(r.odd_energy);
    if (!oe) return;                                   // 오드 미수집 캐릭은 판단 불가 → 제외
    const pc = r.pc_id || '';
    if (isExcludedPc(pc)) return;                      // ★2026-11-20 주인님★ 정지·OUT(5-2·9-2) 빼기 — loadCharTable 이 state 보다 먼저 돌면 거기 필터가 빈 state 를 봐 정지 계정이 샜다
    if (!acc[pc]) acc[pc] = {pc, max:0, chars:[], cq:null, tr:null, _cqT:-1, _trT:-1};
    acc[pc].max = Math.max(acc[pc].max, oe.max);       // ★계정 단위 속성★
    // ★정복·초월 횟수도 계정 값★ — 모든 슬롯에 같은 값이 오므로 가장 늦게 읽은 캐릭의 값을 쓴다(모름은 건너뜀).
    const _d = collectedAtDate(r.collected_at), _t = _d ? _d.getTime() : 0;
    const _cq = resetAwarePlays(r.collected_at, r.conquest_plays), _tr = resetAwarePlays(r.collected_at, r.transcend_plays);
    if (_cq !== '' && _cq != null && _t >= acc[pc]._cqT) { acc[pc].cq = _cq; acc[pc]._cqT = _t; }
    if (_tr !== '' && _tr != null && _t >= acc[pc]._trT) { acc[pc].tr = _tr; acc[pc]._trT = _t; }
    acc[pc].chars.push({slot:r.slot, name:r.name||'', pw:Number(r.power_power)||0,
                        daily:oe.daily, bonus:oe.bonus, sanc:r.sanctuary, gk:r.gakin_kina, cls:r.char_class, gp:r.gear_power});
  });
  const out = [];
  Object.values(acc).forEach(a => {
    // ★2026-08-31 — 여기만 840 으로 남아 있었다★ (2026-08-29 정정 때 빠졌다)
    //   dkSubCount·subBadge 는 SUB_DEN_MIN(700) 인데 여기만 840 이라, 분모 800 계정을
    //   ★던전 탭만 「구독 X」★ 로 봤다. 같은 모달 안에서 탭마다 답이 다르면 안 된다.
    const sub = a.max >= SUB_DEN_MIN;
    // ★파워로 거르지 않는다 (2026-09-09 통합)★ — 정렬 규칙은 그대로.
    //   ★슬롯 번호 오름차순(2026-11-17 주인님)★ — 예전엔 일일 에너지 내림차순이라 슬롯이 뒤섞였다.
    const elig = a.chars.slice().sort((x,y) => (Number(x.slot) - Number(y.slot)) || 0);
    if (!elig.length) return;
    elig.forEach(c => { c.key = a.pc + ':' + c.slot; });
    // ★★정렬은 완료 체크와 ★무관★ 해야 한다 (2026-08-22 주인님 지시)★★
    //   원문: "지금 체크하면 목록에서 없어진단말이야? 그러지말고 체크해도 그자리에 있게"
    //   ★초판 버그★ — 정렬 키를 '아직 안 한 것의 합' 으로 잡아서, 체크하는 순간 그 계정의
    //   점수가 떨어지고 ★목록이 통째로 재정렬★ 됐다. 사람 눈에는 '사라진' 것으로 보인다.
    //   작업 목록에서 자리가 움직이면 지금 어디까지 했는지를 잃는다 — 체크는 ★표시만★ 이고
    //   순서는 화면을 연 시점 그대로 고정한다.
    out.push({pc:a.pc, sub, max:a.max, chars:elig, cq:a.cq, tr:a.tr,
              energy: elig.reduce((s,c) => s + c.daily, 0)});   // 완료와 무관한 고정 키
  });
  // ★PC 번호순(2026-11-23 주인님 「pc 순서대로」)★ — 예전엔 구독 먼저·에너지 순이었다. 체크해도 안 바뀐다.
  out.sort((x,y) => { const a = aiPcOrder(x.pc), b = aiPcOrder(y.pc);
    return (a[0] - b[0]) || (a[1] - b[1]) || String(x.pc).localeCompare(String(y.pc)); });
  return out;
}

// ★던전/사냥/키나 전환 — 완료 체크는 건드리지 않는다(키가 pc:slot 이라 그대로 살아 있다)★
function setAiFilter(f){
  aiFilter = (f === 'hunt' || f === 'kina') ? f : 'dg';
  try{ localStorage.setItem('aiFilter', aiFilter); }catch(e){}
  renderAiPlan();
}

// ═══════════════════════════════════════════════════════════════════════════
// ★★사냥 탭 (2026-08-28 주인님 지시)★★
//
//   원문: "AI 버튼 안에 사냥 이라는 탭도 하나 만들고 거기다가 실시간으로 아직 사냥
//          안끝난애들 표시하게끔해놓고 만약 그컴퓨터의 다른계정이 사냥중이면
//          사냥중이라고 표시하게끔도 해줘"
//
//   ★던전 탭과 데이터가 다르다★ — 던전 추천은 charTableData(정보수집 OCR)를 보지만
//   이 탭은 ★state(실시간 카드)★ 를 본다. 그래서 WS 로 상태가 바뀌면 바로 다시 그린다.
//
//   ★'끝났다' 판정은 dpDone 한 곳만 쓴다★ (3578줄) — daily_progress 의 completed 는
//   늙지 않아서 며칠 전 완주가 오늘 완주로 읽힌다(2026-08-20 PC-12 실측). 서버가 붙여준
//   today 플래그를 함께 봐야 한다. ★여기서 따로 판정하면 카드와 숫자가 어긋난다.★
//
//   ★'사냥중' 은 계정이 아니라 컴퓨터 단위다★ — 한 물리 PC 에 계정 카드가 여러 장이고
//   (PC-22 · PC-22b · PC-22c…) 게임은 ★한 번에 한 계정만★ 돈다. 그래서 그 PC 의 카드
//   중 하나라도 사냥/작업 중이면 나머지 계정은 '지금은 못 도는 게 정상' 이다.
//   이걸 안 보여주면 직원분들이 "왜 안 도냐" 고 그 PC 를 또 건드린다.
// ═══════════════════════════════════════════════════════════════════════════
// ★★며칠째 안 뜬 계정을 '오늘 안 끝냄' 으로 세면 안 된다 (2026-08-28 본방 지적)★★
//   실측: PC-21d last_active=08-26 · PC-21e=08-25 인데 daily_progress 는 0/2 로 박제돼 있다.
//   그건 「오늘 안 했다」가 아니라 ★「그 계정이 요즘 안 돌았다」★ 다.
//   ★목록에서 빼지는 않는다★ — 안 끝난 건 사실이고, 빼면 그 계정이 영영 안 보인다.
//   대신 「N일째 소식 없음」 으로 흐리게 갈라 놔서 직원분들이 헛걸음하지 않게 한다.
//   경계는 게임일(새벽 5시) — aiGameDay 와 같은 규약을 쓴다.
function aiStaleDays(p){
  const la = p && p.last_active;
  if (!la) return 0;
  // ★B-JS2 (2026-09-23)★ last_active 는 UTC naive(lc/report_module._now) — new Date() 로 읽으면
  //   로컬로 오해해 9시간(베트남 7시간) 어긋나 방금 보고한 계정이 「1일째 소식 없음」 이 됐다.
  //   collectedAtDate 로 UTC 파싱 + 게임일은 KST 05:00 경계(kstGameDayNum).
  const a = collectedAtDate(la);
  if (!a) return 0;
  return Math.max(0, kstGameDayNum(Date.now()) - kstGameDayNum(a.getTime()));
}

// ★★「사냥중」과 「사람이 가야 함」은 갈라서 보여준다 (2026-08-28 본방 실측 확인)★★
//   `AUTO_IDLE_HELD` 는 ['paused','error','awakening_wait','nightmare_wait'] 인데
//   이걸 통째로 「사냥중」 으로 쓰면 틀린다 — paused·error 는 게임을 쥐고 있는 게 아니다.
//   ★두 wait 만 다르다★ (매크로 소스 실측):
//     · awakening_wait : 캐릭이 ★각성전 던전 안에 선 채★ 사람의 Scroll Lock 을 기다린다.
//       `lc/loot.py` 가 이 상태에서 daily_dungeon·nightmare·kill_game·plrow_shot 을 ★거부★ 하고
//       주석에 「일일던전이 끼어들면 세션 파괴」 라고 적어놨다. 하루 1회 콘텐츠다.
//     · nightmare_wait : 악몽 최종보스를 ★사람이 손으로★ 잡아야 하는 구간(알람이 이미 울린 뒤).
//   → 화면에서도 갈라야 한다. 「사냥중」은 기다리면 되지만 ★이건 지금 사람이 가야 한다.★
//   ※ 목록을 늘릴 때는 AUTO_IDLE_HELD 와의 차이를 하네스가 감시한다(hunt_test.js).
const HUNT_HUMAN_WAIT = ['awakening_wait', 'nightmare_wait'];

function aiBuildHunt(){
  const byBase = {};
  for (const p of Object.values(state)) {
    const b = baseId(p.pc_id || '');
    if (!b) continue;
    if (isFakePc(b)) continue;
    (byBase[b] = byBase[b] || []).push(p);
  }
  const out = [];
  Object.keys(byBase).sort().forEach(b => {
    const cards = byBase[b];
    // ★이 컴퓨터가 지금 무엇을 하고 있나★ — 계정이 아니라 PC 단위로 한 번만 본다
    const busy = cards.find(c => AUTO_IDLE_BUSY.includes(c.status)) || null;
    // ★사람이 가야 하는 상태는 따로★ — 기다리면 되는 '사냥중' 과 대응이 다르다
    const held = cards.find(c => HUNT_HUMAN_WAIT.includes(c.status)) || null;
    const accts = [];
    cards.forEach(p => {
      if (isExcludedPc(p.pc_id)) return;            // ★2026-11-20★ 정지·OUT 빼기(던전 탭과 같은 한 함수)
      const dp = p.daily_progress || [];
      if (!dp.length) return;                       // 진행 정보 없음 = 판정 불가 → 뺀다
      const done = dp.filter(dpDone).length;
      if (done >= dp.length) return;                // 오늘 완주 → 뺀다
      const cfg = STATUS_CFG[p.status || 'offline'] || STATUS_CFG.offline;
      accts.push({ pc: p.pc_id, n: acctNumOf(p.pc_id) || 1,
                   done: done, total: dp.length, left: dp.length - done,
                   status: p.status || 'offline', label: aiStLabel(p.status || 'offline'),
                   online: !!cfg.online,
                   stale: aiStaleDays(p),          // ★며칠째 소식 없나 (0 = 오늘)★
                   busy: AUTO_IDLE_BUSY.includes(p.status) });
    });
    if (!accts.length) return;
    // ★오늘 도는 계정을 위로, 며칠째 안 뜬 것은 아래로★ 그 안에서 계정번호 순
    accts.sort((x, y) => (x.stale - y.stale) || (x.n - y.n));
    // ★남은 슬롯 합계는 '오늘 도는 계정' 만 센다★ — 박제된 옛 카드까지 더하면
    //   "40개 남았다" 같은 숫자가 부풀어 판단을 흐린다(실측: PC-21 이 6으로 잡혔다).
    const liveLeft = accts.filter(a => !a.stale).reduce((s, a) => s + a.left, 0);
    out.push({ base: b, busy: busy, busyAcct: busy ? (acctNumOf(busy.pc_id) || 1) : 0,
               // ★배지에 「사냥중」을 박아두면 거짓말을 한다★ (실렌더 2026-08-28: reconnecting 인데 「사냥중」)
               //   AUTO_IDLE_BUSY 에는 재연결·캐릭전환·캡차도 들어있다. 실제 상태를 같이 낸다.
               busySt: busy ? (busy.status || '') : '',
               held: held, heldSt: held ? held.status : '',
               // ★막힌 캐릭★ — 매크로가 보내는 wait_slot 으로 daily_progress 에서 이름을 찾는다.
               //   ★카드의 slot(활성 슬롯)을 쓰면 안 된다★ — 실측 PC-07b 는 슬롯1 에서 막혔는데
               //   그 뒤 슬롯2 로 넘어가 카드엔 slot:2 였다. 그대로 쓰면 엉뚱한 캐릭을 가리킨다.
               //   ★wait_slot 을 안 보내는 옛 매크로에서는 아무것도 안 띄운다★ — 틀린 이름보다 없는 게 낫다.
               heldWho: (() => {
                 const w = held && Number(held.wait_slot || 0);
                 if (!w) return null;
                 const row = (held.daily_progress || []).find(c => Number(c && c.slot) === w);
                 return { name: (row && row.name) || ('슬롯' + w), slot: w };
               })(),
               heldAcct: held ? (acctNumOf(held.pc_id) || 1) : 0,
               // ★사고 380 (주인님 지적)★ 「순회걸었다고 대시보드에는안뜨는데?」
               //   매크로가 tour="2/4 hunt" · tour_seq="1→2→3→4" 를 보낸다.
               //   ★옛 매크로는 안 보낸다★ → 값이 없으면 배지를 아예 안 그린다
               //   (없는 것과 「안 걸림」을 뭉개지 않는다).
               tour: (cards.find(c => c && c.tour) || {}).tour || "",
               tourSeq: (cards.find(c => c && c.tour) || {}).tour_seq || "",
               left: liveLeft, staleLeft: accts.reduce((s, a) => s + a.left, 0) - liveLeft,
               // ★live 카드가 하나도 없으면 「0 남음」이 거짓말을 한다★ (실측 PC-23: 2·2·4일)
               //   사람이 「할 일 없음」으로 읽는데 실제로는 며칠째 소식이 없는 PC 다.
               //   ★가장 최근 소식(최솟값)★ 을 쓴다 — 최댓값이면 4일이라 쓰고 2일 전 카드를 못 본 게 된다.
               //   목록에 남은 카드는 전부 left>=1 이므로 liveLeft===0 ⟺ 전부 stale 이다.
               minStale: liveLeft ? 0 : Math.min.apply(null, accts.map(a => a.stale)),
               accts: accts });
  });
  // ★맨 위 = 사람이 가야 하는 PC★ (각성전/악몽 대기 — 캐릭이 던전 안에 서 있다)
  //   그 다음 = 사냥도 안 하면서 안 끝난 PC. 사냥 중인 PC 는 정상 진행이라 맨 아래.
  out.sort((x, y) => (!!y.held - !!x.held) || (!!x.busy - !!y.busy) ||
                     (y.left - x.left) || String(x.base).localeCompare(String(y.base)));
  return out;
}

// ═══════════════════════════════════════════════════════════════════════════
// ★★키나 탭 (2026-08-31 주인님 지시)★★
//   원문: "사냥 옆에 탭하나 더만들자 키나 라고 만들고, 여기는 구독한거만 나타나게하고
//          하는 PC 랑 서버 창고키나 딱 나오게"
//
//   ★값을 새로 만들지 않는다★ — 셋 다 이미 정본이 있다:
//     구독     subState(pc_id)                  (문턱 700, 카드 뱃지와 ★같은 함수★)
//     창고키나  state[pc]._total_kina            (전광판 refreshSummary 가 쓰는 그 값)
//     서버명   groupAcctMaps(base).servers[n]   (카드 계정줄이 쓰는 그 지도)
//   ★창고키나는 계정 단위 공유값★ 이라 캐릭터별로 더하지 않는다(더하면 중복이다).
// ═══════════════════════════════════════════════════════════════════════════
function aiBuildKina(){
  const out = [];
  Object.values(state || {}).forEach(p => {
    const pid = p.pc_id || '';
    if (!pid || /^PC-(TEST|DEMO)/i.test(pid)) return;
    if (isExcludedPc(pid)) return;                      // ★2026-11-20★ 정지·OUT 빼기
    if (subState(pid) !== 'on') return;                 // ★구독한 것만★
    const n = acctNumOf(pid);
    const srv = (p.acct_servers && p.acct_servers[n]) ||
                groupAcctMaps(baseId(pid)).servers[n] || '';
    // ★★주인님 지시 (2026-09-05)★★
    //   「그거 컴퓨터랑 계정번호도 출력해야할거같고 그리고 4번컴퓨터에 계정1, 2
    //     둘다 구독되어잇으면 4번 계정1 서버 얼마, 4번 계정2 서버 얼마 이렇게도
    //     출력이되야할거같아」
    //   ★줄은 원래 계정(카드)마다 하나씩 나온다★ — 이 함수가 pc_id(접미사 포함)를
    //   돌기 때문이다. 문제는 ★화면에 계정 번호가 없어서 구분이 안 됐다★ 는 것이다.
    //   실측 2026-09-05: 구독 22개가 전부 접미사 없는 카드(계정1)라 한 PC 에 두 줄이
    //   나올 일이 없었고, 그래서 이 결함이 안 보였다. 부계정 구독이 켜지는 순간
    //   같은 PC 가 두 줄이 되는데 ★둘이 똑같아 보인다.★
    out.push({pid, base: baseId(pid), srv, no: n,
              kina: Number(p._total_kina) || 0,
              seen: p._total_kina != null});
  });
  return out;
}

// ★정렬·검색 상태 — 화면을 닫았다 열어도 보던 대로 (2026-08-31)★
let aiKinaSort = {key: 'pid', dir: 'asc'};
try {
  const _sv = JSON.parse(localStorage.getItem('aiKinaSort') || 'null');
  if (_sv && _sv.key) aiKinaSort = _sv;
} catch (e) {}
let aiKinaQ = '';

function kinaSorted(){
  const q = (aiKinaQ || '').trim().toLowerCase();
  let rows = aiBuildKina();
  // ★서버로 검색★ (주인님 지시). ★PC·계정번호로도 걸리게 넓혔다★ —
  //   'pc-04' 나 '계정2' 로도 찾을 수 있다. 서버만 되던 때는 못 읽은 서버가
  //   검색어만 넣으면 통째로 사라져 「없다」로 보였다.
  if (q) rows = rows.filter(r =>
      String(r.srv || '').toLowerCase().includes(q) ||
      String(r.pid || '').toLowerCase().includes(q) ||
      String(r.base || '').toLowerCase().includes(q) ||
      ('계정' + r.no).includes(q) || ('tk' + r.no).includes(q));
  const k = aiKinaSort.key, sgn = (aiKinaSort.dir === 'desc') ? -1 : 1;
  rows.sort((x, y) => {
    let d;
    if (k === 'kina') {
      // ★못 읽은 값은 언제나 맨 뒤★ — 0 으로 취급해 섞어버리면 '비었다'로 오해한다
      if (x.seen !== y.seen) return x.seen ? -1 : 1;
      d = x.kina - y.kina;
    } else if (k === 'srv') {
      d = String(x.srv).localeCompare(String(y.srv), 'ko');
    } else if (k === 'acct') {
      // ★계정 번호로 정렬해도 같은 PC 는 붙어 있게★ — 번호 먼저, 그다음 PC
      d = (x.no - y.no) || String(x.base).localeCompare(String(y.base));
    } else {
      d = String(x.base).localeCompare(String(y.base)) ||
          String(x.pid).localeCompare(String(y.pid));
    }
    // 같으면 PC 순으로 고정 — 다시 그릴 때마다 줄이 움직이면 눈이 자리를 잃는다
    return d ? d * sgn : String(x.pid).localeCompare(String(y.pid));
  });
  return rows;
}

function kinaArrow(key){
  if (aiKinaSort.key !== key) return '<span class="opacity-30">⇅</span>';
  return aiKinaSort.dir === 'asc'
    ? '<span class="text-amber-300">▲</span>' : '<span class="text-amber-300">▼</span>';
}

function kinaSortBy(key){
  // 같은 열을 다시 누르면 오름↔내림, 다른 열이면 오름부터
  if (aiKinaSort.key === key) aiKinaSort.dir = (aiKinaSort.dir === 'asc') ? 'desc' : 'asc';
  else aiKinaSort = {key, dir: 'asc'};
  try { localStorage.setItem('aiKinaSort', JSON.stringify(aiKinaSort)); } catch (e) {}
  kinaPaint();
}

function kinaSearch(v){
  aiKinaQ = v || '';
  kinaPaint();                       // ★tbody 만 갈아끼운다 — 입력 커서를 안 건드린다★
}

function kinaPaint(){
  const T = AI_T[aiLang] || AI_T.vi;
  const tb = document.getElementById('ai-kina-tbody');
  if (!tb) { renderAiKina(); return; }
  const rows = kinaSorted();
  const tot = rows.reduce((a, r) => a + (r.seen ? r.kina : 0), 0);
  const sum = document.getElementById('ai-summary');
  if (sum) sum.textContent = T.kinaSummary(rows.length, fmtKinaShort(tot))
                             + (aiKinaQ ? `  ·  🔍 ${aiKinaQ}` : '');
  ['pid', 'acct', 'srv', 'kina'].forEach(k => {
    const el = document.getElementById('ai-kina-h-' + k);
    if (el) el.innerHTML = el.dataset.label + ' ' + kinaArrow(k);
  });
  if (!rows.length) {
    // ★「검색에 안 걸렸다」와 「읽은 게 없다」는 다르다 (2026-08-31)★
    //   검색 중인데 "창고키나를 읽은 구독 계정이 아직 없습니다" 라고 적으면
    //   사람이 정보수집을 의심하러 간다 — 오늘 하루 내내 잡은 그 부류다.
    const msg = aiKinaQ ? T.kinaNoHit(aiKinaQ) : T.kinaNone;
    tb.innerHTML = `<tr><td colspan="5" class="px-3 py-8 text-center text-gray-400">${esc(msg)}</td></tr>`;
    return;
  }
  let h = '';
  rows.forEach(r => {
    // ★못 읽은 것을 0 으로 적지 않는다★ — 0 은 '비었다'로 읽히는데 사실은 '모른다'다.
    //   ★줄임 표기를 써도 원본은 title 에 남긴다★ (6.8억 뒤의 실제 자릿수)
    const kv = r.seen
      ? `<span class="font-extrabold text-amber-300 text-lg" style="font-variant-numeric:tabular-nums"
               title="${esc(fmtKina(r.kina))}">${esc(fmtKinaShort(r.kina))}</span>`
      : `<span class="text-gray-500 text-base" title="아직 안 읽었습니다 — 정보수집을 돌리면 채워집니다">–</span>`;
    // ★체크해도 자리는 그대로★ — 흐리게만 한다(정렬 키에 done 을 안 넣는다)
    const sold = aiKinaSold.keys.includes(r.pid);
    h += `<tr class="border-b border-gray-800/60 hover:bg-gray-800/50" style="${sold?'opacity:.45':''}">
      <td class="px-3 py-2 font-extrabold text-white text-base">${esc(r.base)}</td>
      <td class="px-3 py-2"><span class="px-2 py-0.5 rounded bg-indigo-900/70 text-indigo-200
            font-bold text-sm whitespace-nowrap"
            title="${esc(r.pid)}">${esc(T.kinaAcct(r.no))}</span></td>
      <td class="px-3 py-2"><span class="text-sky-300 font-bold text-base">${esc(r.srv || '–')}</span></td>
      <td class="px-3 py-2 text-right">${kv}</td>
      <td class="px-3 py-2 text-center">
        <input type="checkbox" ${sold?'checked':''}
               onchange="aiToggleKinaSold('${esc(r.pid)}', this)"
               class="w-5 h-5 accent-emerald-500 cursor-pointer" title="${esc(T.kinaHSold)}">
      </td>
    </tr>`;
  });
  tb.innerHTML = h;
  const c = document.getElementById('ai-kina-cnt');
  if (c) c.textContent = kinaSoldLabel();
}

function renderAiKina(){
  const T = AI_T[aiLang] || AI_T.vi;
  document.getElementById('ai-title').textContent = T.kinaTitle;
  document.getElementById('ai-foot').textContent = T.kinaFoot;
  const body = document.getElementById('ai-body');
  const th = 'px-3 py-2 cursor-pointer select-none hover:text-white text-gray-300 font-bold';
  body.innerHTML = `
    <div class="mb-3 flex items-center gap-2">
      <input id="ai-kina-q" type="search" value="${esc(aiKinaQ)}"
             oninput="kinaSearch(this.value)" placeholder="${esc(T.kinaSearch)}"
             class="flex-1 px-3 py-2 rounded-lg bg-gray-800 border border-gray-700 text-base
                    text-gray-100 placeholder-gray-500 focus:outline-none focus:border-amber-500">
      <span id="ai-kina-cnt" class="text-sm text-gray-400 whitespace-nowrap"></span>
      <button onclick="aiResetKinaSold()"
              class="px-3 py-2 rounded-lg bg-gray-700 hover:bg-rose-700 text-gray-200 text-sm
                     font-bold whitespace-nowrap transition-colors"
              title="${esc(T.kinaResetTip)}">${esc(T.kinaReset)}</button>
    </div>
    <table class="w-full text-base">
      <thead><tr class="text-left border-b border-gray-700">
        <th id="ai-kina-h-pid"  data-label="${esc(T.kinaHPc)}"   onclick="kinaSortBy('pid')"  class="${th}"></th>
        <th id="ai-kina-h-acct" data-label="${esc(T.kinaHAcct)}" onclick="kinaSortBy('acct')" class="${th}"></th>
        <th id="ai-kina-h-srv"  data-label="${esc(T.kinaHSrv)}"  onclick="kinaSortBy('srv')"  class="${th}"></th>
        <th id="ai-kina-h-kina" data-label="${esc(T.kinaHKina)}" onclick="kinaSortBy('kina')" class="${th} text-right"></th>
        <th class="px-3 py-2 text-center text-gray-300 font-bold whitespace-nowrap">${esc(T.kinaHSold)}</th>
      </tr></thead>
      <tbody id="ai-kina-tbody"></tbody>
    </table>`;
  kinaPaint();
}

function renderAiHunt(){
  const T = AI_T[aiLang] || AI_T.vi;
  document.getElementById('ai-title').textContent = T.huntTitle;
  document.getElementById('ai-foot').textContent = T.huntFoot;
  const rows = aiBuildHunt();
  const body = document.getElementById('ai-body');
  const sum = document.getElementById('ai-summary');
  if (!rows.length) {
    body.innerHTML = `<div class="text-emerald-400 text-sm py-8 text-center font-bold">${T.huntNone}</div>`;
    sum.textContent = '';
    return;
  }
  // ★남은 수는 '오늘 도는 계정' 만★ — 며칠째 안 뜬 카드까지 더하면 숫자가 부푼다
  const nAcct = rows.reduce((s, r) => s + r.accts.filter(a => !a.stale).length, 0);
  const nLeft = rows.reduce((s, r) => s + r.left, 0);
  const nStale = rows.reduce((s, r) => s + r.accts.filter(a => a.stale).length, 0);
  sum.textContent = T.huntSummary(rows.length, nAcct, nLeft) +
                    (nStale ? `  ·  ${esc(T.huntStaleNote)} ${nStale}` : '');
  let h = '';
  rows.forEach(r => {
    // ★사람이 가야 하는 PC 가 먼저다★ — 「사냥중」은 기다리면 되지만 이건 지금 가야 한다
    const heldBadge = r.held
      ? `<span style="background:rgba(244,63,94,.22);color:#fda4af;border:1px solid #fb7185"
               class="px-2 py-0.5 rounded text-xs font-extrabold">${esc(T.huntHuman)}</span>
         <span class="text-[11px] text-rose-300/90">${esc(T.huntHumanWhy(r.heldAcct, aiStLabel(r.heldSt)))}${
             r.heldWho ? esc(T.huntHumanWho(r.heldWho.name, r.heldWho.slot)) : ''}</span>`
      : '';
    // ★사고 380★ 계정 순회가 걸려 있으면 그걸 보여준다 — 「걸었다」를 화면에서 확인한다
    const tourBadge = r.tour
      ? `<span style="background:rgba(129,140,248,.2);color:#c7d2fe;border:1px solid #818cf8"
               class="px-2 py-0.5 rounded text-xs font-bold" title="계정 순회 ${esc(r.tourSeq)}">🔁 ${esc(r.tour)}</span>`
      : '';
    const busyBadge = (!r.held && r.busy)
      ? `<span style="background:rgba(16,185,129,.2);color:#6ee7b7;border:1px solid #34d399"
               class="px-2 py-0.5 rounded text-xs font-bold">${esc(aiStLabel(r.busySt) || T.huntBusy)}</span>
         <span class="text-[11px] text-emerald-300/80">${esc(T.huntBusyOther(r.busyAcct))}</span>`
      : '';
    h += `<div class="mb-3 rounded-lg border ${r.held ? 'border-rose-700' : (r.busy ? 'border-emerald-800/70' : 'border-amber-800/70')} bg-gray-800/40">
      <div class="flex items-center gap-2 px-3 py-2 border-b border-gray-700/60 flex-wrap">
        <span style="font-size:16px;font-weight:800;color:#fff">${esc(r.base)}</span>
        ${tourBadge}
        ${heldBadge}${busyBadge}
        ${(r.left || !r.minStale)
          ? `<span class="ml-auto text-xs ${r.busy ? 'text-gray-400' : 'text-amber-300 font-bold'}">${r.left} ${esc(T.huntLeft)}</span>`
          : `<span class="ml-auto text-xs text-gray-500 font-bold" title="${esc(T.huntStaleNote)}">${esc(T.huntStale(r.minStale))}</span>`}
        ${r.staleLeft ? `<span class="text-[11px] text-gray-500">(+${r.staleLeft} ${esc(T.huntStaleNote)})</span>` : ''}
      </div>`;
    r.accts.forEach(a => {
      const dot = a.busy ? '#34d399' : (a.online ? '#9ca3af' : '#6b7280');
      // ★며칠째 안 뜬 계정은 흐리게 + 이유를 적는다★ — 지우지 않는 이유는 위 주석 참조
      const staleTag = a.stale
        ? `<span class="text-[11px] px-1.5 py-0.5 rounded"
                 style="background:rgba(148,163,184,.15);color:#94a3b8;border:1px solid #475569"
                 title="${esc(T.huntStaleNote)}">${esc(T.huntStale(a.stale))}</span>` : '';
      h += `<div class="flex items-center gap-2 px-3 py-1.5" style="${a.stale ? 'opacity:.5' : ''}">
        ${acctTagSpread(a.pc)}
        <span class="text-sm font-bold text-gray-100" style="min-width:5.5rem">${esc(a.pc)}</span>
        <span class="text-xs" style="color:${dot}">${esc(a.online ? a.label : T.huntOff)}</span>
        ${staleTag}
        <span class="ml-auto text-xs text-gray-400">${esc(T.huntSlot)}
          <b class="${a.done ? 'text-cyan-300' : 'text-gray-500'}">${a.done}</b>/${a.total}
          <b class="${a.stale ? 'text-gray-500' : 'text-amber-300'}">(${a.left} ${esc(T.huntLeft)})</b></span>
      </div>`;
    });
    h += `</div>`;
  });
  body.innerHTML = h;
}

function renderAiPlan(){
  const T = AI_T[aiLang] || AI_T.vi;
  document.getElementById('ai-title').textContent = T.title;
  document.getElementById('ai-foot').textContent = T.foot;
  // 탭 버튼 라벨 + 활성 표시 (2026-09-09: 던전 하나 · 사냥 · 키나 = 셋)
  const bDg = document.getElementById('ai-f-dg');
  const bHt = document.getElementById('ai-f-hunt');
  if (bDg) {
    bDg.textContent = T.fDg;
    const on = 'text-xs px-2.5 py-1 rounded font-bold bg-fuchsia-700 text-white';
    const off = 'text-xs px-2.5 py-1 rounded font-bold bg-gray-700 text-gray-300 hover:bg-gray-600';
    // ★사냥 탭은 초록 계열★ — 던전(자홍)과 데이터도 목적도 달라서 색으로 갈라 둔다
    const onHunt = 'text-xs px-2.5 py-1 rounded font-bold bg-emerald-700 text-white';
    bDg.className = (aiFilter === 'dg') ? on : off;
    if (bHt) { bHt.textContent = T.fHunt || '🏹'; bHt.className = (aiFilter === 'hunt') ? onHunt : off; }
    // ★키나 탭은 호박색★ — 던전(자홍)·사냥(초록)과 목적이 또 다르다
    const bKi = document.getElementById('ai-f-kina');
    const onKina = 'text-xs px-2.5 py-1 rounded font-bold bg-amber-600 text-white';
    if (bKi) { bKi.textContent = T.fKina || '💰'; bKi.className = (aiFilter === 'kina') ? onKina : off; }
  }
  // ★파워 필터 바 — 던전 탭에서만 보인다★
  const pwBar = document.getElementById('ai-pw-bar');
  if (pwBar) {
    if (aiFilter !== 'dg') { pwBar.classList.add('hidden'); pwBar.innerHTML = ''; }
    else {
      pwBar.classList.remove('hidden');
      // ★한 줄·같은 폭·높은 순(2026-11-30 주인님 «가시성»)★ — 선택된 버튼은 테두리+밝은 색으로 한눈에
      const cellW = 'display:inline-block;flex:none;min-width:6.2rem;text-align:center;';
      const onC = 'text-xs px-2.5 py-1 rounded font-bold bg-fuchsia-600 text-white ring-2 ring-fuchsia-300';
      const offC = 'text-xs px-2.5 py-1 rounded font-bold bg-gray-700 text-gray-400 hover:bg-gray-600';
      pwBar.innerHTML = `<button data-pw="" style="${cellW}" onclick="setAiPw('')" class="${aiPwFilter===''?onC:offC}">${aiLang==='ko'?'전체':'Tất cả'}</button>`
        + AI_PW_BANDS.map(b => `<button data-pw="${b.k}" style="${cellW}" onclick="setAiPw('${b.k}')" class="${aiPwFilter===b.k?onC:offC}">${aiLang==='ko'?b.ko:b.vi}</button>`).join('');
    }
  }
  // ★사냥 탭은 state(실시간 카드)를 보므로 여기서 갈라 나간다★
  if (aiFilter === 'hunt') { renderAiHunt(); return; }
  if (aiFilter === 'kina') { renderAiKina(); return; }
  const plan = aiBuildPlan();
  // ★파워 구간 거르기(화면만)★ — 맞는 캐릭이 없는 PC 는 통째로 뺀다. 완료 체크 키(pc:slot)는 그대로.
  if (aiPwFilter) plan.forEach(a => { a.chars = a.chars.filter(c => aiPwMatch(c.pw, aiPwFilter)); });
  for (let i = plan.length - 1; i >= 0; i--) if (aiPwFilter && !plan[i].chars.length) plan.splice(i, 1);
  const body = document.getElementById('ai-body');
  if (!plan.length) { body.innerHTML = `<div class="text-gray-400 text-sm py-8 text-center">${T.empty}</div>`;
                      document.getElementById('ai-summary').textContent = ''; return; }
  const nChar = plan.reduce((s,a)=>s+a.chars.length,0);
  const nDone = plan.reduce((s,a)=>s+a.chars.filter(c=>aiDone.keys.includes(c.key)).length,0);
  document.getElementById('ai-summary').textContent = T.summary(plan.length, nChar, `${nDone}/${nChar}`);
  let h = '';
  plan.forEach(a => {
    const badge = a.sub
      ? `<span style="background:rgba(16,185,129,.2);color:#6ee7b7;border:1px solid #34d399" class="px-2 py-0.5 rounded text-xs font-bold">${T.sub}</span>`
      : `<span style="background:rgba(239,68,68,.2);color:#fca5a5;border:1px solid #f87171" class="px-2 py-0.5 rounded text-xs font-bold">${T.nosub}</span>`;
    const aDone = a.chars.filter(c=>aiDone.keys.includes(c.key)).length;
    h += `<div class="mb-3 rounded-lg border ${a.sub?'border-gray-700':'border-red-900/60'} bg-gray-800/40">
      <div class="flex items-center gap-2 px-3 py-2 border-b border-gray-700/60 flex-wrap">
        <span style="font-size:16px;font-weight:800;color:#fff">${esc(baseId(a.pc))}</span>
        ${acctTagSpread(a.pc)}
        ${badge}
        ${aiAcctInfo(a.pc)}
        <span class="text-xs text-gray-400">${T.conquest} <b style="color:${aiCountFmt(a.cq,62).color}">${aiCountFmt(a.cq,62).txt}</b></span>
        <span class="text-xs text-gray-400">${T.transcend} <b style="color:${aiCountFmt(a.tr,14).color}">${aiCountFmt(a.tr,14).txt}</b></span>
        <span class="ml-auto text-xs ${aDone===a.chars.length?'text-emerald-400 font-bold':'text-gray-400'}">${aDone}/${a.chars.length}</span>
      </div>`;
    if (!a.sub) h += `<div class="px-3 py-1 text-[11px] text-red-300">${T.warn}</div>`;
    a.chars.forEach(c => {
      const done = aiDone.keys.includes(c.key);
      // ★체크해도 자리는 그대로★ — 흐리게 + 취소선으로만 표시한다(정렬은 위에서 고정).
      // ★키는 data-k 로 (2026-09-23)★ — slot 은 PC 가 보낸 값이라 onchange 문자열에 넣으면 XSS 였다.
      h += `<div class="flex items-center gap-2 px-3 py-1.5" style="${done?'opacity:.45':''}">
        <input type="checkbox" ${done?'checked':''} data-k="${esc(c.key)}" onchange="aiToggleDone(this.dataset.k, this)"
               style="width:18px;height:18px;accent-color:#22c55e;cursor:pointer;flex:none">
        <span class="text-xs text-gray-500" style="${aiCell('2.2rem')}">${T.slot}${esc(c.slot)}</span>
        <span class="text-sm font-bold text-gray-100 truncate" style="${aiCell('7rem')};${done?'text-decoration:line-through':''}">${esc(c.name)}</span>
        ${aiClsHtml(c.cls)}<span class="text-xs text-gray-400" style="${aiCell('6.5rem')}">${T.power} <b style="color:${aiPowerK(c.pw).color};display:inline-block;width:2.8rem;text-align:right;font-variant-numeric:tabular-nums">${aiPowerK(c.pw).txt}</b></span>
        <span class="text-xs text-gray-400" style="${aiCell('13rem')};font-variant-numeric:tabular-nums">${T.energy} ${aiEnergyFull(c.daily, a.max)
          ? `<b style="color:#2563eb;font-weight:800" data-full="1">${c.daily}/${a.max}</b>`
          : `<b class="text-cyan-300">${c.daily}</b>/${a.max}`}${c.bonus > 0 ? ` <span class="text-gray-500" data-bonus="1">(+${c.bonus.toLocaleString()})</span>` : ''}</span>
        <span class="text-xs text-gray-400" style="${aiCell('6.5rem')}">${T.sanc} ${sancIsFull(c.sanc, c.gp)
          ? `<b style="color:#f87171;font-weight:800" data-sanc-full="1">${esc(aiSancTxt(c.sanc))}</b>`
          : `<b class="text-amber-200">${esc(aiSancTxt(c.sanc))}</b>`}</span>
        <span class="text-xs text-gray-400" style="${aiCell('9rem')};font-variant-numeric:tabular-nums">${T.gakin} <b class="text-emerald-400">${esc(aiGakinTxt(c.gk))}</b></span>
      </div>`;
    });
    h += `</div>`;
  });
  body.innerHTML = h;
}

// ─── 음성 알림 (TTS) ─────────────────────────────────────────────────────────
// 브라우저 내장 speechSynthesis. 서버는 텍스트만 보내고 발화는 전부 여기서 한다.
// ★자동재생 정책: 사용자 제스처 없이 speak()를 처음 부르면 크롬이 무시한다.
//   그래서 반드시 '🔊 토글 클릭' 안에서 첫 발화를 태워 잠금을 푼다.★
let ttsOn = localStorage.getItem('ttsOn')==='1';
let _ttsVoice = null;                  // 폴백용 브라우저 음성
let _koVoices = [];
let _audio = null;                     // 현재 재생 중인 서버 음성
const _alertSeen = new Map();          // "kind|pc" → 마지막 발화 시각 (중복 억제)

// ratePct/pitchHz 는 서버(edge-tts) 단위. 브라우저 폴백에서는 배수로 환산해 쓴다.
// 기본값은 낮고 느리게 — 윈도우 기본음성 특유의 기계적인 느낌을 피하는 방향.
// ★최상위 JSON.parse 는 감싼다 (2026-09-11)★ — 여기서 던지면 아래 1,200여 줄이
//   정의조차 안 돼 화면이 백지가 된다(2026-07-27 사고와 같은 증상, 다른 원인).
//   이 파일의 다른 localStorage 파싱은 전부 try 로 감싸져 있는데 여기만 빠져 있었다.
function _ttsSaved(){
  try { return JSON.parse(localStorage.getItem('ttsCfg') || '{}') || {}; }
  catch (e) { return {}; }
}
const ttsCfg = Object.assign(
  { engine: 'server', name: '', ratePct: 25, pitchHz: 18 },
  _ttsSaved()
);
function saveTtsCfg(){ localStorage.setItem('ttsCfg', JSON.stringify(ttsCfg)); }
function _sgn(n){ return (n >= 0 ? '+' : '') + n; }

// 브라우저 음성 품질 점수(폴백 전용). 같은 한국어라도 엔진 차이가 크다.
function voiceScore(v){
  const n = (v.name || ''), low = n.toLowerCase();
  let s = 0;
  if(/^ko/i.test(v.lang || '')) s += 100;
  if(low.indexOf('natural') >= 0 || low.indexOf('neural') >= 0) s += 80;
  if(low.indexOf('google') >= 0) s += 50;
  if(n.indexOf('SunHi') >= 0) s += 30;
  if(n.indexOf('InJoon') >= 0) s -= 30;         // 남성
  if(n.indexOf('Heami') >= 0) s -= 10;          // 윈도우 로컬, 기계적
  if(!v.localService) s += 10;
  return s;
}

function refreshVoices(){
  if(!window.speechSynthesis) return;
  const all = speechSynthesis.getVoices() || [];
  _koVoices = all.filter(v => /^ko/i.test(v.lang || '')).sort((a,b) => voiceScore(b) - voiceScore(a));
  const pool = _koVoices.length ? _koVoices : all;
  _ttsVoice = pool.find(v => v.name === ttsCfg.name) || pool[0] || null;
  renderVoiceOptions();
}
if(window.speechSynthesis){
  refreshVoices();
  speechSynthesis.onvoiceschanged = refreshVoices;   // 크롬은 음성 목록을 비동기로 채운다
  // 크롬이 장시간 유휴 후 큐를 멈춰 세우는 버그 회피
  setInterval(()=>{ try{ if(speechSynthesis.paused) speechSynthesis.resume(); }catch(e){} }, 5000);
}

// ★소리로 나가는 숫자는 한자어로★ (#172, 주인님 2026-09-24 «2번은 두번·9번은 아홉번 — 이 번 구 번 이렇게») — 말하기 직전 한 곳.
//   speak(서버 /tts)·speakLocal(브라우저 음성) 맨 앞에서 부른다. 화면 글자는 그대로.
//   ★팜뷰 ui/index.html ttsSino·ttsText 를 글자 그대로 옮겼다★ = farmview/alarmvoice.speak_text —
//   tests/test_integration_contracts.py I8 이 세 구현(이 JS·팜뷰 JS·팜뷰 파이썬)을 같은 표로 묶는다.
function ttsSino(n){ n=Math.floor(+n)||0; if(n<=0) return '영';
  const D=['','일','이','삼','사','오','육','칠','팔','구'], U=['천','백','십','']; const s=String(n).padStart(4,'0'); let o='';
  for(let k=0;k<4;k++){ const v=+s[k]; if(v) o+=((v===1&&U[k])?'':D[v])+U[k]; } return o; }
//   곁가지: 한글 바로 뒤면 띄움 · 쉼표 든 수·번 뒤 조사 아닌 한글(«2번호»·«3 번개»)은 그대로 · PC_09 도.
function ttsText(t){ t=((t==null)?'':String(t)).replace(/[０-９]/g,c=>String.fromCharCode(c.charCodeAt(0)-0xFEE0)); const SFX={a:'에이',b:'비',c:'씨',d:'디'}; const gap=p=>/[가-힣]/.test(p)?p+' ':p;
  t=t.replace(/(^|[^A-Za-z0-9])[Pp][Cc][-_]?0*(\d{1,3})([a-dA-D])?(?![A-Za-z0-9])(?:\s*번(?![호째개역거갈쩍]))?/g,(m,pre,n,x)=>gap(pre)+ttsSino(n)+' 번'+(x?' '+SFX[x.toLowerCase()]:''));
  return t.replace(/(^|[^\d.,]|,(?!\d{3}(?!\d)))(\d{1,4})\s*번(?![호째개역거갈쩍])/g,(m,pre,n)=>gap(pre)+ttsSino(n)+' 번'); }

// ★1순위는 서버 신경망 음성(사람 목소리). 서버가 못 만들면 브라우저 내장 음성으로
//   자동 폴백한다 — 목소리는 아쉬워도 알림 자체가 끊기면 안 되기 때문.★
function speak(text, force){
  text=ttsText(text);
  if((!ttsOn && !force) || !text) return;
  if(ttsCfg.engine !== 'server'){ speakLocal(text); return; }
  try{
    if(_audio){ try{ _audio.pause(); }catch(e){} }
    const url = '/tts?text=' + encodeURIComponent(text)
              + '&rate=' + encodeURIComponent(_sgn(ttsCfg.ratePct) + '%')
              + '&pitch=' + encodeURIComponent(_sgn(ttsCfg.pitchHz) + 'Hz');
    const a = new Audio(url);
    _audio = a;
    a.onerror = () => speakLocal(text);
    a.play().catch(() => speakLocal(text));
  }catch(e){ speakLocal(text); }
}

function speakLocal(text){
  text=ttsText(text);
  if(!window.speechSynthesis || !text) return;
  try{
    const u = new SpeechSynthesisUtterance(text);
    if(_ttsVoice) u.voice = _ttsVoice;
    u.lang = 'ko-KR';
    u.rate  = Math.min(2, Math.max(0.5, 1 + ttsCfg.ratePct / 100));
    u.pitch = Math.min(2, Math.max(0.1, 1 + ttsCfg.pitchHz / 50));
    u.volume = 1.0;
    speechSynthesis.speak(u);
  }catch(e){}
}

// ─── 목소리 고르기 패널 ──────────────────────────────────────────────────────
function toggleVoicePanel(){
  const p = document.getElementById('voice-panel');
  if(!p) return;
  p.classList.toggle('hidden');
  if(!p.classList.contains('hidden')){ refreshVoices(); }
}

function renderVoiceOptions(){
  const sel = document.getElementById('tts-voice');
  if(!sel) return;
  let html = '<option value="server"' + (ttsCfg.engine === 'server' ? ' selected' : '') + '>'
           + '⭐ 사람 목소리 (서버 · SunHi)</option>';
  const list = _koVoices.length ? _koVoices : (window.speechSynthesis ? speechSynthesis.getVoices() : []);
  html += list.map(v =>
    '<option value="' + escAttr(v.name) + '"'
    + (ttsCfg.engine !== 'server' && v.name === ttsCfg.name ? ' selected' : '') + '>'
    + esc(v.name) + ' (브라우저)</option>').join('');
  sel.innerHTML = html;
  const r = document.getElementById('tts-rate'), p = document.getElementById('tts-pitch');
  if(r) r.value = ttsCfg.ratePct;
  if(p) p.value = ttsCfg.pitchHz;
}

function onVoiceChange(){
  const sel = document.getElementById('tts-voice');
  if(!sel) return;
  if(sel.value === 'server'){ ttsCfg.engine = 'server'; }
  else { ttsCfg.engine = 'browser'; ttsCfg.name = sel.value; }
  saveTtsCfg(); refreshVoices();
  speak('안녕하세요, 이 목소리로 알려드릴게요', true);
}
function onVoiceTune(){
  const r = document.getElementById('tts-rate'), p = document.getElementById('tts-pitch');
  if(r) ttsCfg.ratePct = parseInt(r.value, 10);
  if(p) ttsCfg.pitchHz = parseInt(p.value, 10);
  saveTtsCfg();
}
function previewVoice(){
  speak('칠번, 캡챠! 캡챠!', true);
}

// "PC-07" → "칠번". 그냥 넘기면 TTS가 "피 씨 공 칠"처럼 읽고,
// 숫자로 넘겨도 엔진에 따라 "칠"/"일곱"이 갈려서 한글로 못박는다.
const _SINO = ['','일','이','삼','사','오','육','칠','팔','구'];
function koNum(n){
  if(n < 10) return _SINO[n];
  if(n < 20) return '십' + (n % 10 ? _SINO[n % 10] : '');
  return _SINO[Math.floor(n / 10)] + '십' + (n % 10 ? _SINO[n % 10] : '');
}
function spokenPcName(pc){
  const m = /^PC-?0*(\d+)$/i.exec(pc || '');
  if(!m) return pc || '';
  const n = parseInt(m[1], 10);
  return (n > 0 && n < 100 ? koNum(n) : m[1]) + '번';
}

function renderTtsBtn(){
  const b = document.getElementById('tts-btn');
  if(!b) return;
  b.textContent = ttsOn ? '🔊 음성 켜짐' : '🔇 음성 꺼짐';
  b.className = 'px-3 py-1 rounded-lg text-xs font-semibold transition-colors whitespace-nowrap '
    + (ttsOn ? 'bg-emerald-700/80 hover:bg-emerald-600 text-emerald-50'
             : 'bg-gray-700/70 hover:bg-gray-600 text-gray-300');
  b.title = ttsOn ? '알림이 오면 소리내어 읽습니다 (끄려면 클릭)'
                  : '켜두면 캡차 실패 같은 알림을 음성으로 읽어줍니다';
}

// ★첫 재생 지연 대비: 서버가 처음 만드는 문구는 3초 넘게 걸린다(신경망 합성).
//   알림이 3초 늦게 울리면 의미가 반감되므로, 음성을 켜는 순간 각 PC의 알림 문구를
//   미리 한 번씩 요청해 서버·브라우저 캐시에 올려둔다. 소리는 나지 않는다.★
let _prewarmed = false;
async function prewarmTts(){
  if(_prewarmed || ttsCfg.engine !== 'server') return;
  _prewarmed = true;
  const pcs = Object.keys(state || {}).slice(0, 24);
  for(const pc of pcs){
    const say = spokenPcName(pc) + ', 캡챠! 캡챠!';
    const url = '/tts?text=' + encodeURIComponent(say)
              + '&rate=' + encodeURIComponent(_sgn(ttsCfg.ratePct) + '%')
              + '&pitch=' + encodeURIComponent(_sgn(ttsCfg.pitchHz) + 'Hz');
    try{ await fetch(url, {cache:'force-cache'}); }catch(e){}
    await new Promise(s => setTimeout(s, 150));   // 합성 서버 과부하 방지
  }
}

function toggleTts(){
  ttsOn = !ttsOn;
  localStorage.setItem('ttsOn', ttsOn ? '1' : '0');
  renderTtsBtn();
  if(ttsOn){ refreshVoices(); speak('음성 알림을 켰습니다'); prewarmTts(); }
  else { try{ speechSynthesis.cancel(); }catch(e){} showToast('🔇 음성 알림 꺼짐'); }
}

function handleAlert(msg){
  const pc = msg.pc_id || '';
  const key = (msg.kind || '') + '|' + pc;
  const now = Date.now();
  if(now - (_alertSeen.get(key) || 0) < 60000) return;   // 같은 알림 1분 내 재발화 억제
  _alertSeen.set(key, now);
  showAlertBanner(pc, msg.message || '');
  // ★읽는 문구(say)와 화면 문구(message)를 분리한다 — 화면은 자세히, 귀에는 짧게.
  //   긴 문장을 그대로 읽으면 다 듣기 전에 놓친다(사용자: "말이 길면 별로야").★
  //   ★쉼표로 잇고 통짜로 합성한다. '|'로 쪼개 이어붙이면 조각마다 앞뒤 무음이 붙어
  //     단어 사이 텀이 길어진다(사용자 지적). 억양은 속도·느낌표로 만든다.★
  if(msg.speak !== false) speak(spokenPcName(pc) + ', ' + (msg.say || msg.message || ''));
}

function showAlertBanner(pc, message){
  const wrap = document.getElementById('alert-stack');
  if(!wrap) return;
  const t = new Date().toTimeString().slice(0,8);
  const el = document.createElement('div');
  el.className = 'flex items-start gap-2 bg-rose-900/90 border border-rose-500/60 text-rose-50 '
               + 'text-xs px-3 py-2 rounded-lg shadow-xl cursor-pointer max-w-md';
  // ★esc() 필수 — 매크로가 보낸 문자열이다 (저장형 XSS 전례)★
  el.innerHTML = '<span class="text-base leading-none">🔔</span>'
    + '<span class="flex-1"><b>' + esc(pc) + '</b> · ' + esc(message)
    + '<span class="block text-[10px] text-rose-200/70 mt-0.5">' + t + ' · 클릭하면 닫힘</span></span>';
  el.onclick = () => el.remove();
  wrap.prepend(el);
  while(wrap.children.length > 5) wrap.lastChild.remove();
  setTimeout(()=>el.remove(), 120000);
}

let _toastTimer;
function showToast(msg) {
  const t=document.getElementById('toast');
  t.textContent=msg; t.classList.remove('hidden'); t.style.opacity='1';
  clearTimeout(_toastTimer);
  _toastTimer=setTimeout(()=>{t.style.opacity='0';setTimeout(()=>t.classList.add('hidden'),300);},2500);
}

// ─── 전역 클릭 → 메뉴 닫기 ──────────────────────────────────────────────────
document.addEventListener('click',()=>{
  if(!document.getElementById('card-menu').classList.contains('hidden')) closeCardMenu();
});

// ─── 업데이터 명령 ────────────────────────────────────────────────────────────
async function sendUpdaterCmd(pc_id, command, args={}) {
  // ★★적대검증 중간5 — ↺껐다켜기·업데이트가 표시를 아예 안 걸었다★★
  //   가장 오래 걸리는 조작(재시작 ~40초, 업데이트 수 분)이 여전히 「대기」로 남아
  //   주인님이 또 누르시게 만든다 = 원 요구의 절반이 비어 있었다.
  //   ★업데이터 큐는 다른 엔드포인트(§B3)★ 라 cmd_history ack 이 안 온다 →
  //   해제는 ④ttl 과 ①상태 변화에만 기댄다. 그래서 ttl 을 넉넉히 준다.
  const _pendU = pendRegister(pc_id, command, args);
  if (_pendU) scheduleRenderNow();
  const _base = baseId(pc_id);
  try {
    const res = await fetch(`/updater/command/${_base}`, {   // 업데이터=base id (멀티계정)
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({command, args})
    });
    if (_pendU && !res.ok && pendingCmds[_pendU.base] === _pendU) {
      delete pendingCmds[_pendU.base]; scheduleRenderNow();
    }
    // ★결과만(2026-09-22)★ — update/restart 만 추적. update_only 는 대상 밖(사람이 안 부른다).
    if (res.ok && (command === 'update' || command === 'restart')) {
      updResultStart(_base, (state[_base]||{})._updater_version || '', command);
    }
    return res.ok;
  } catch (e) {          // ★네트워크 예외도 실패다 (2026-08-22)★ 안 잡으면 호출부가 통째로 죽는다
    console.error('sendUpdaterCmd 실패', pc_id, command, e);
    if (_pendU && pendingCmds[_pendU.base] === _pendU) {
      delete pendingCmds[_pendU.base]; scheduleRenderNow();
    }
    return false;
  }
}

// ★전체 대상 업데이터 명령★ — 지금 화면에 호출부가 없다. 생기면 반드시 확인창을 붙일 것.
//   (2026-08-28: selUpdaterCmd 가 확인 없이 23대에 나간 사고가 있었다)
async function bulkUpdaterCmd(command, args={}) {
  const ids = [...new Set(Object.keys(state).map(baseId))];   // 계정 카드 중복 → base로 접어 1대당 1회
  if (!ids.length) { showToast('연결된 PC 없음'); return; }
  // ★결과를 세어서 말한다 (2026-08-22 사고 146)★ — 옛 코드는 Promise.all 반환값을 버렸다.
  const oks = await Promise.all(ids.map(id => sendUpdaterCmd(id, command, args)));
  const bad = oks.filter(v => !v).length;
  if (bad) showToast(`⛔ 업데이터 ${command} — ${ids.length}대 중 ${bad}대 전송 실패`);
  else showToast(`✓ 업데이터 ${command} → 전체 ${ids.length}대 전송됨`);
}

async function updaterCmd(command, args={}) {
  if (!menuPcId) return;
  const ok = await sendUpdaterCmd(menuPcId, command, args);
  showToast(ok ? `✓ 업데이터 ${command} → ${menuPcId} 전송됨`
               : `⛔ 업데이터 ${command} → ${menuPcId} ★전송 실패★`);
  closeCardMenu();
}

// ─── 버그 모달 ────────────────────────────────────────────────────────────────
let bugModalPc = null;

async function openBugsModal(pc_id) {
  // ══════════════════════════════════════════════════════════
  // ★★스샷은 ★계정 스택 공통★ 이다 (2026-08-23 주인님 지적)★★
  //   원문: "지금 계정2가 돌가잇는데 카드에다가 스샷을 요청했는데 이게 꼭 계정1에만
  //          스샷 관련이떠잇네? 이건 공통으로 뜨게해야하는데"
  //
  //   ★왜 그랬나★ 매크로는 스샷을 ★base pc_id★ 로 올린다(파일명 실측:
  //   `PC-24_20260822_222222_PC-24b_...` — 앞이 base, 뒤가 그때 슬롯).
  //   그런데 조회는 `/bugs/${pc_id}` 라 계정2 카드는 `PC-20b` 로 물어보고
  //   ★빈 목록★ 을 받았다. 스샷은 그 PC 한 대의 것이지 계정별로 나뉘지 않는다.
  //   → 조회를 base 로 통일한다. 어느 계정 카드에서 눌러도 같은 목록이 나온다.
  // ══════════════════════════════════════════════════════════
  const _base = (typeof baseId === 'function') ? baseId(pc_id) : String(pc_id).replace(ACCT_SUF_RE, '');
  bugModalPc = _base;
  document.getElementById('bug-modal-title').textContent =
    `버그 스크린샷 — ${_base}` + (_base !== pc_id ? ` (${pc_id} 에서 열음 · 스택 공통)` : '');
  // href 대신 onclick으로 교체 (다운로드 후 모달 갱신)
  const dlBtn = document.getElementById('bug-download-link');
  dlBtn.onclick = (e) => { e.preventDefault(); downloadAndClearBugs(_base); };
  document.getElementById('bug-clear-btn').onclick = () => clearBugsOf(_base);
  document.getElementById('bug-modal').classList.remove('hidden');
  const el = document.getElementById('bug-list');
  el.innerHTML = '<div class="text-gray-600 text-sm">로딩 중...</div>';
  const res = await fetch(`/bugs/${_base}`);
  if (!res.ok) { el.innerHTML = '<div class="text-red-400 text-sm">로드 실패</div>'; return; }
  const data = await res.json();
  const bugs = data.bugs || [];
  if (!bugs.length) { el.innerHTML = '<div class="text-gray-600 text-sm py-6 text-center">버그 없음</div>'; return; }
  el.innerHTML = bugs.map(b => `
    <div class="bg-gray-800 rounded-lg p-3 border border-gray-700">
      <div class="flex items-center justify-between mb-2">
        <span class="text-xs text-gray-400 font-mono truncate mr-2">${esc(b.filename)}</span>
        <div class="flex items-center gap-2 shrink-0">
          <span class="text-xs text-gray-600">${(b.size/1024).toFixed(1)}KB</span>
          <button data-f="${esc(b.filename)}" onclick="deleteBug(this.dataset.f)" class="text-xs text-red-500 hover:text-red-400 transition-colors">🗑</button>
        </div>
      </div>
      <img src="/bugs/image/${esc(encodeURIComponent(b.filename))}?fmt=jpg&q=70&w=640" data-orig="/bugs/image/${esc(encodeURIComponent(b.filename))}" class="w-full rounded border border-gray-700 cursor-pointer hover:opacity-90 transition-opacity" onclick="window.open(this.dataset.orig,'_blank')" alt="${esc(b.filename)}" loading="lazy">
    </div>
  `).join('');
}

function closeBugsModal() {
  bugModalPc = null;
  document.getElementById('bug-modal').classList.add('hidden');
}

async function downloadAndClearBugs(pc_id) {
  const url = `/bugs/download?pc_id=${encodeURIComponent(pc_id)}`;
  try {
    const res = await fetch(url);
    if (res.status === 404) { showToast('다운로드할 이미지 없음'); return; }
    if (!res.ok) { showToast('다운로드 실패'); return; }
    const blob = await res.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `bugs_${pc_id}_${Date.now()}.zip`;
    a.click();
    URL.revokeObjectURL(a.href);
    // 서버에서 이미 삭제됨 → 모달 내용 갱신
    showToast(`⬇ 다운로드 완료 · 서버 이미지 삭제됨`);
    if (bugModalPc) openBugsModal(bugModalPc);
  } catch(e) { showToast('다운로드 오류'); }
}

async function deleteBug(filename) {
  if (!confirm(`${filename}\n삭제하시겠습니까?`)) return;
  const res = await fetch(`/bugs/image/${encodeURIComponent(filename)}`, {method:'DELETE'});
  if (res.ok) { showToast('🗑 버그 삭제됨'); if (bugModalPc) openBugsModal(bugModalPc); }
  else showToast('삭제 실패');
}

// 버그스샷 일괄 삭제 (2026-07-27 사용자 요청 — 하나씩 지우기 번거로움)
async function clearBugsOf(pc_id) {
  if (!confirm(`${pc_id}의 버그 스크린샷을 전부 삭제할까요?`)) return;
  const res = await fetch(`/bugs?pc_id=${encodeURIComponent(pc_id)}`, {method:'DELETE'});
  if (!res.ok) { showToast('삭제 실패'); return; }
  const d = await res.json();
  showToast(`🧹 ${pc_id} 스샷 ${d.removed||0}장 삭제`);
  if (bugModalPc) openBugsModal(bugModalPc);
}

async function clearAllBugs() {
  if (!confirm('모든 PC의 버그 스크린샷을 전부 삭제할까요?')) return;
  const res = await fetch('/bugs', {method:'DELETE'});
  if (!res.ok) { showToast('삭제 실패'); return; }
  const d = await res.json();
  showToast(`🧹 스샷 ${d.removed||0}장 전부 삭제`);
  if (bugModalPc) openBugsModal(bugModalPc);
}

// ─── 캐릭터 세부정보 모달 ────────────────────────────────────────────────────
let infoModalPc = null;
let charInfoCache = {};  // pc_id → {total_kina, chars, collected_at}

function fmtNum(n) { return (n==null||n==='')?'–':Number(n).toLocaleString('en-US'); }
function fmtPower(n) {
  if (n==null||n===''||n===0) return '–';
  const v = Number(n);
  if (!v) return '–';
  const k = v / 1000;
  return (Number.isInteger(k) ? k : k.toFixed(1)) + ' K';
}
function fmtSlotUptime(slotUptime, activeSlot, fallback) {
  let hours = null;
  if (slotUptime && activeSlot) {
    const h = slotUptime[String(activeSlot)];
    if (h != null) hours = h;
  }
  if (hours == null && fallback) hours = Number(fallback);
  if (hours == null) return '–';
  const totalMin = Math.round(hours * 60);
  if (totalMin < 60) return totalMin + 'm';
  const h = Math.floor(totalMin / 60);
  const m = totalMin % 60;
  return m > 0 ? h + 'h ' + m + 'm' : h + 'h';
}
function fmtAt(iso) {
  if (!iso) return '–';
  return fmtLocalAt(iso, 0, 16);   // ★B-JS6 (2026-09-23)★ UTC 원문을 로컬처럼 보이던 것 → 보는 기기 로컬 시각
}

// ─── 전체 캐릭터 테이블 ────────────────────────────────────────────────────
let charTableData = [];
let charTableSort = {key:'pc_id', asc:true};
// ★악몽 도전 티켓 상한 — 한 곳(2026-09-23)★ 예전엔 「N/14」 와 「>=14 빨강」 이 세 곳에 박혀 있었다.
//   ★주인님 결정 #82 (2026-09-24)★ «하루 2장, 최대 14까지 쌓임» → 상한 14 · 12 이상 경고색(곧 가득 — 이틀 안 쓰면 넘친다)
//   · 14 이상 빨강(가득 — 새 티켓이 버려진다). ★상한을 넘는 실측(16 등)은 오류로 버리지 않고 그대로 「16/14」★(빨강).
//   리셋 시각(5시)은 미확인 가정 — 이 표시는 리셋 시각을 쓰지 않는다. null 로 되돌리면 옛 동작(「N」 만·색 없음).
const NIGHTMARE_TICKET_MAX = 14, NIGHTMARE_TICKET_WARN = 12;
function nmTicketText(n){
  if (n == null || n === '') return '–';
  return NIGHTMARE_TICKET_MAX != null ? `${n}/${NIGHTMARE_TICKET_MAX}` : String(n);
}
function nmTicketFull(n){
  return NIGHTMARE_TICKET_MAX != null && n != null && n !== '' && Number(n) >= NIGHTMARE_TICKET_MAX;
}
function nmTicketWarn(n){   // 경고색 = 12·13 (14 이상은 nmTicketFull 빨강이 이긴다). 숫자가 아니면(«?») 색 없음
  return NIGHTMARE_TICKET_WARN != null && n != null && n !== '' && !nmTicketFull(n) && Number(n) >= NIGHTMARE_TICKET_WARN;
}
let charTableVisible = false;
// ★은퇴·계정없음 PC 는 여기서 한 번에 뺀다(2026-09-23 주인님)★ — 「24번이 구독으로
//   표시돼서 구독 자료 자체를 흐린다」. char_info 옛 행은 no_account 로 바뀌어도 안 지운다
//   (업데이터 생존은 살려야 하니까) — 그래서 /characters 는 여전히 옛 캐릭을 준다.
//   ★소스에서 뺀다★ — subState·dkSubCount·isAwakenDone·surfaceZeroSlots·전광판 오드에너지
//   합계까지 전부 charTableData 하나만 보므로, 여기 한 곳만 고치면 전부 같이 빠진다(§A12).
//   은퇴 id 는 사실 char_info 자체가 삭제돼 애초에 안 실려 오지만, 타이밍 방어로 같이 거른다.
function isExcludedPc(pc_id){
  if (!pc_id) return true;
  if (RETIRED.has(pc_id)) return true;
  // ★가짜 PC(PC-TEST·PC-DEMO)도 같은 한 곳에서 뺀다(2026-09-23 반증 2바퀴)★ — 서버
  //   _fv_pc_excluded 와 같은 규칙. 빠져 있으면 /summary 가 낡아 폴백으로 떨어질 때마다
  //   거래키나·각성전·회랑 타일이 가짜 PC 몫만큼 튀었다(서버 K10 vs 폴백 K5010).
  if (isFakePc(pc_id)) return true;
  if ((state[pc_id]||{}).banned) return true;              // #276 정지 슬롯(살아 있어도) — 서버 _fv_pc_excluded 와 같은 규칙
  return (state[pc_id]||{}).status === 'no_account';
}

function toggleCharTable() {
  charTableVisible = !charTableVisible;
  document.getElementById('char-table-wrap').classList.toggle('hidden', !charTableVisible);
  document.getElementById('char-table-arrow').textContent = charTableVisible ? '▼' : '▶';
  if (charTableVisible && charTableData.length === 0) loadCharTable();
}

async function loadCharTable() {
  try {
    // ★캐시버스터+no-store: 브라우저가 GET /characters를 캐시해 새로고침 눌러도 옛 데이터
    //   보여주던 문제 수정(수집 직후 갱신 안 되던 원인).
    const r = await fetch('/characters?t=' + Date.now(), {cache: 'no-store'});
    if (!r.ok) return;
    const d = await r.json();
    CHAR_TABLE_AT = sumClock();
    // ★각성전(3)·일일던전(14) 티켓도 리셋 이전 값이면 가득 찬 값으로 보정(2026-09-23)★
    //   ★한 곳에서 바꾼다★ — 테이블 칸·isAwakenDone·전광판 각성 합계·베트남 표가 전부
    //   이 charTableData 하나만 보므로, 여기서 고치면 전부 같이 고쳐진다(§A12).
    charTableData = (d.characters || []).filter(r => !isExcludedPc(r.pc_id)).map(r => ({
      ...r,
      daily_ticket: resetAwareTicket(r.collected_at, r.daily_ticket, 14),
      awakening_ticket: resetAwareTicket(r.collected_at, r.awakening_ticket, AWAKEN_MAX),
      sanctuary: resetAwareSanctuary(r.collected_at, r.sanctuary),
    }));
    document.getElementById('char-table-count').textContent = `(${charTableData.length})`;
    renderCharTable();
    renderCards();   // 각성완료 뱃지가 charTableData 기반 — 로드 후 카드 재렌더(내부에서 refreshSummary 호출)
    // ★★AI 던전 추천도 같이 다시 그린다 (2026-08-24 주인님 지적)★★
    //   aiBuildPlan() 은 charTableData 를 캐시 없이 매번 다시 읽는다. 그런데 이 함수가
    //   renderCharTable/renderCards 만 부르고 renderAiPlan 은 안 불러서, ★모달을 열어둔 채★
    //   정보수집이 끝나면 화면이 옛 오드에너지 그대로였다(직원분들은 이 모달을 띄워놓고 일한다).
    //   모달이 닫혀 있으면 아무 일도 하지 않는다 — 열려 있을 때만 갱신한다.
    try {
      const _m = document.getElementById("ai-modal");
      if (_m && !_m.classList.contains("hidden")) renderAiPlan();
    } catch(e) { console.error("AI 추천 갱신 실패", e); }
  } catch(e) { console.error('캐릭터 테이블 로드 실패', e); }
}

// 캐릭터 1명(슬롯)만 정보수집 — 스프레드 각 행의 📡 버튼. 나머지 슬롯은 서버가 병합 보존.
async function collectSlot(pc, slot) {
  const ok = await sendCmd(pc, 'collect_info', {slot});
  showToast(ok ? `📡 ${pc} 슬롯 ${slot} 단일 정보수집 요청` : `${pc} 요청 실패`);
  if (typeof loadCmdHistory === 'function') loadCmdHistory();
}

// ─── 베트남어 캐릭터 뷰 (모바일 가시성 + VI/KO 토글 + 행별 자가체크 localStorage) ──────
let vietnamData = [];
let vietnamSort = {key:'pc_id', asc:true};
let vietnamLang = 'vi';   // 기본 베트남어
const VN_T = {
  vi:{title:'🇻🇳 Nhân vật', reset:'Đặt lại tất cả', done:'Xong', nodata:'Không có dữ liệu'},
  ko:{title:'🇰🇷 캐릭터',    reset:'전체 초기화',      done:'완료', nodata:'데이터 없음'},
};
// red: 스프레드와 동일 기준 — 오드 현재≥840(만충), 일일 14/14, 각성 3/3 → 빨간 굵게.
const VIETNAM_COLS = [
  {key:'pc_id',            vi:'PC',        ko:'PC',    align:'left',   fmt:r=>r.pc_id||'–'},
  {key:'slot',             vi:'NV',        ko:'캐릭',   align:'left',   fmt:r=>r.slot||'–'},
  {key:'gear_power',       vi:'Trang bị',  ko:'장비',   align:'right',  fmt:r=>r.gear_power?Number(r.gear_power).toLocaleString():'–', red:r=>{const n=parseInt(r.gear_power)||0;return n>0&&n<3000;}},
  {key:'power_power',      vi:'Power',     ko:'파워',   align:'right',  fmt:r=>r.power_power?Number(r.power_power).toLocaleString():'–', red:r=>{const n=parseInt(r.power_power)||0;return n>0&&n<200000;}},
  {key:'odd_energy',       vi:'Odd',       ko:'오드',   align:'left',   fmt:r=>r.odd_energy||'–', red:r=>{const n=parseInt(r.odd_energy);return !isNaN(n)&&n>=840;}},
  {key:'daily_ticket',     vi:'Ngày',      ko:'일일',   align:'center', fmt:r=>r.daily_ticket||'–', red:r=>{const n=parseInt(r.daily_ticket);return !isNaN(n)&&n>=14;}},
  {key:'awakening_ticket', vi:'Thức tỉnh', ko:'각성',   align:'center', fmt:r=>r.awakening_ticket!=null?r.awakening_ticket+'/'+AWAKEN_MAX:'–', red:r=>r.awakening_ticket!=null&&r.awakening_ticket>=AWAKEN_MAX},
];
function _ta(a){ return a==='right'?'text-right':a==='center'?'text-center':'text-left'; }
// 자가체크(작업완료) — 기기(휴대폰) localStorage에 저장. pc+slot 키라 데이터 갱신돼도 유지.
function vnKey(pc, slot){ return 'vn_done_'+pc+'_'+slot; }
function vnDone(pc, slot){ return localStorage.getItem(vnKey(pc,slot))==='1'; }
function vnToggle(pc, slot, on){ on?localStorage.setItem(vnKey(pc,slot),'1'):localStorage.removeItem(vnKey(pc,slot)); renderVietnam(); }
function vnResetAll(){ Object.keys(localStorage).filter(k=>k.indexOf('vn_done_')===0).forEach(k=>localStorage.removeItem(k)); renderVietnam(); }
function vnSetLang(l){ vietnamLang=l; renderVietnam(); }
async function openVietnamModal(){
  document.getElementById('vietnam-modal').classList.remove('hidden');
  await loadVietnam();
}
function closeVietnamModal(){ document.getElementById('vietnam-modal').classList.add('hidden'); }
async function loadVietnam(){
  try{
    const r = await fetch('/characters?t='+Date.now(), {cache:'no-store'});
    // ★loadCharTable 과 같은 필터·보정(2026-09-23)★ — 이 뷰가 /characters 를 따로
    //   불러서 은퇴·계정없음 제외와 각성전/일일던전 리셋 보정을 안 받고 있었다(§A12).
    if(r.ok) vietnamData = ((await r.json()).characters || []).filter(x => !isExcludedPc(x.pc_id)).map(x => ({
      ...x,
      daily_ticket: resetAwareTicket(x.collected_at, x.daily_ticket, 14),
      awakening_ticket: resetAwareTicket(x.collected_at, x.awakening_ticket, AWAKEN_MAX),
      sanctuary: resetAwareSanctuary(x.collected_at, x.sanctuary),
    }));
  }catch(e){ console.error('vietnam load', e); }
  renderVietnam();
}
function sortVietnam(key){
  if(vietnamSort.key===key) vietnamSort.asc = !vietnamSort.asc;
  else vietnamSort = {key, asc:true};
  renderVietnam();
}
// ★B-JS7 (2026-09-23)★ 'PC-03' 이 숫자만 남겨 -3 이 돼 PC 순서가 거꾸로 섰다 → pc_id 는 문자열로 두고
//   자연 정렬(numeric localeCompare). 빈 값(''·'–'·null)은 null — 정렬에서 방향과 무관하게 맨 뒤.
function _vietnamVal(r, key){
  if(key==='odd_energy') return parseOddEnergy(r.odd_energy);
  const v = r[key];
  const t = String(v==null?'':v).trim();
  if(key==='pc_id') return t || null;
  if(!t || t==='–' || t==='-') return null;
  const n = Number(t.replace(/[^\d.-]/g,''));
  return isNaN(n) ? t : n;
}
function _vietnamCmp(a, b, key, asc){
  const va=_vietnamVal(a,key), vb=_vietnamVal(b,key);
  if(va==null || vb==null) return (va==null) - (vb==null);   // 빈 값은 늘 맨 뒤
  if(typeof va==='number' && typeof vb==='number') return asc?va-vb:vb-va;
  const c = String(va).localeCompare(String(vb), undefined, {numeric:true, sensitivity:'base'});
  return asc?c:-c;
}
function renderVietnam(){
  const L = vietnamLang, T = VN_T[L];
  document.getElementById('vn-title').textContent = T.title;
  document.getElementById('vn-reset').textContent = T.reset;
  const on='px-2 py-1 bg-red-700 text-white', off='px-2 py-1 text-gray-400 hover:text-gray-200';
  document.getElementById('vn-lang-vi').className = L==='vi'?on:off;
  document.getElementById('vn-lang-ko').className = L==='ko'?on:off;
  const {key, asc} = vietnamSort;
  const rows = [...vietnamData].sort((a,b)=>_vietnamCmp(a,b,key,asc));   // ★B-JS7★
  document.getElementById('vietnam-head').innerHTML =
    `<th class="px-2 py-2 text-center">${T.done}</th>` +
    VIETNAM_COLS.map(c=>{
      const arrow = vietnamSort.key===c.key ? (vietnamSort.asc?' ▲':' ▼') : ' ⇅';
      return `<th class="px-3 py-2 cursor-pointer hover:text-white ${_ta(c.align)}" onclick="sortVietnam('${c.key}')">${c[L]}${arrow}</th>`;
    }).join('');
  document.getElementById('vietnam-body').innerHTML = rows.length
    ? rows.map(r=>{
        const d = vnDone(r.pc_id, r.slot);
        return `<tr class="${d?'bg-green-900/40':'bg-gray-900'}">`+
          `<td class="px-2 py-1.5 text-center"><input type="checkbox" ${d?'checked':''} onchange="vnToggle('${r.pc_id}',${Number(r.slot)|0},this.checked)" class="w-5 h-5 cursor-pointer accent-green-500 align-middle"></td>`+
          VIETNAM_COLS.map(c=>{
            const cls = (c.red && c.red(r)) ? 'text-red-400 font-bold' : 'text-gray-200';
            return `<td class="px-3 py-1.5 ${_ta(c.align)} ${cls}">${esc(c.fmt(r))}</td>`;
          }).join('')+
          `</tr>`;
      }).join('')
    : `<tr><td colspan="${VIETNAM_COLS.length+1}" class="text-center text-gray-600 py-8">${T.nodata}</td></tr>`;
}

// ★B-JS10 (2026-09-23) 빨간 줄 판정 한 곳★ — 행 배경(renderRow)과 그룹 헤더 (N) 뱃지가 각자 계산해서
//   성역은 행이 「첫값>=분모」, 뱃지가 「첫값>=2」 로 갈렸다(2/5 → 뱃지만 빨강, 1/1 → 행만 빨강). §A12.
function isRowRed(r){
  const odd = r.odd_energy || '–', daily = r.daily_ticket || '–', sanc = r.sanctuary || '–', ext = r.extract_level || '–';
  const oddFull = (odd !== '–' ? parseInt(odd) : 0) >= 840;
  const dailyFull = (daily !== '–' ? parseInt(daily) : 0) >= 14;
  const sancFull = sancIsFull(sanc, r.gear_power);
  const extFull = String(ext).includes('입문') && String(ext).includes('50');
  return oddFull || dailyFull || nmTicketFull(r.nightmare_ticket) || r.awakening_ticket >= AWAKEN_MAX || sancFull || extFull;
}
function renderCharTable() {
  // ★검색칸에 글자 «null»(2026-11-30 주인님 스샷)★ — 브라우저 자동완성·복원이 문자열 null 을 넣어 두면 표가 «null» 로 거른다. 비운다.
  const _cf = document.getElementById('char-filter');
  if (_cf && (_cf.value === 'null' || _cf.value === 'undefined')) _cf.value = '';
  const filter = (_cf?.value || '').toLowerCase();
  let rows = charTableData;
  if (filter) {
    rows = rows.filter(r => (r.pc_id||'').toLowerCase().includes(filter) || (r.name||'').toLowerCase().includes(filter));
  }
  const {key, asc} = charTableSort;
  rows.sort((a, b) => {
    const _nil = key === 'enh_stone' ? -1 : '';   // 강화석 모름(null)은 숫자 정렬에서 맨 아래
    let va = a[key] ?? _nil, vb = b[key] ?? _nil;
    if (typeof va === 'number' && typeof vb === 'number') return asc ? va - vb : vb - va;
    va = String(va).toLowerCase(); vb = String(vb).toLowerCase();
    return asc ? va.localeCompare(vb) : vb.localeCompare(va);
  });
  const tbody = document.getElementById('char-tbody');

  function renderRow(r, i) {
    const pcFilters = (state[r.pc_id] || {}).slot_filters || {};
    const slotEnabled = pcFilters[String(r.slot)] !== false;
    const gp = r.gear_power ? Number(r.gear_power).toLocaleString() : '–';
    const pp = r.power_power ? Number(r.power_power).toLocaleString() : '–';
    // 저전투력 경고(사용자 기준): 장비 <3,000 / 파워 <200,000 → 빨간 글씨 (0/누락은 '–'라 제외)
    const gpNum = parseInt(r.gear_power) || 0, ppNum = parseInt(r.power_power) || 0;
    const gpLow = gpNum > 0 && gpNum < 3000;
    const ppLow = ppNum > 0 && ppNum < 200000;
    const classColors = {'궁성':'text-green-400','검성':'text-orange-400','치유성':'text-pink-400','호법성':'text-purple-400','정령성':'text-blue-400','살성':'text-red-400','마도성':'text-cyan-400'};
    const cls = r.char_class || '–';
    const clsColor = classColors[cls] || 'text-gray-400';
    const kina = r.total_kina ? '₭' + Number(r.total_kina).toLocaleString() : '–';
    const odd = r.odd_energy || '–';
    const daily = r.daily_ticket || '–';
    const nmTicket = nmTicketText(r.nightmare_ticket);
    const nmProg = r.nightmare_progress || '';
    // ★nm 만 일부러 HTML 을 품는다★ — 조각을 여기서 감싸고, 쓰는 자리는 그대로 둔다 (2026-09-11)
    const nm = nmProg ? `${esc(nmTicket)} <span class="text-pink-400 text-[10px]">${esc(nmProg)}</span>` : esc(nmTicket);
    const aw = r.awakening_ticket != null ? `${r.awakening_ticket}/${AWAKEN_MAX}` : '–';
    const sanc = r.sanctuary || '–';
    const mail = r.mail_count != null ? r.mail_count : '–';
    // 물약 열 제거(2026-07-30 사용자 지시) — v1.1.343부터 매크로가 판독하지 않는다(항상 0)
    const scroll = r.return_scroll_count != null ? r.return_scroll_count : '–';
    const scrollLow = typeof r.return_scroll_count === 'number' && r.return_scroll_count <= 50;
    const ext = r.extract_level || '–';
    const arcanaLink = r.arcana_image ? `<a href="#" onclick="showScreenshot('arcana','${r.pc_id}',${Number(r.slot)|0});return false" class="text-purple-400 hover:text-purple-300 underline">보기</a>` : '–';
    const equipLink = r.equip_image ? `<a href="#" onclick="showScreenshot('equip','${r.pc_id}',${Number(r.slot)|0});return false" class="text-blue-400 hover:text-blue-300 underline">보기</a>` : '–';
    const gakin = r.gakin_kina ? Number(r.gakin_kina).toLocaleString() : '–';
    const trade = r.trade_kina ? Number(r.trade_kina).toLocaleString() : '–';
    const rc = (s) => `<span class="text-red-400 font-bold">${s}</span>`;
    const oddFirst = odd !== '–' ? parseInt(odd) : 0;
    const oddFull = oddFirst >= 840;
    const dailyNum = daily !== '–' ? parseInt(daily) : 0;
    const dailyFull = dailyNum >= 14;
    const nmFull = nmTicketFull(r.nightmare_ticket), nmWarn = nmTicketWarn(r.nightmare_ticket);
    const awFull = r.awakening_ticket >= AWAKEN_MAX;
    const sancFull = sancIsFull(sanc, r.gear_power);
    const extFull = ext.includes('입문') && ext.includes('50');
    const hasRed = isRowRed(r);   // ★B-JS10★ 그룹 뱃지와 같은 판정
    const bg = hasRed ? 'bg-red-950/40' : (i % 2 === 0 ? 'bg-gray-900' : 'bg-gray-800/50');
    return `<tr class="${bg} hover:bg-gray-700/50 transition-colors">
      <td class="px-3 py-1.5 text-center">
        <input type="checkbox" ${slotEnabled ? 'checked' : ''}
          onchange="toggleSlotFilter('${r.pc_id}',${Number(r.slot)|0},this.checked)"
          onclick="event.stopPropagation()" class="cursor-pointer accent-green-500"></td>
      <td class="px-3 py-1.5 text-gray-400">${esc(r.slot||'–')}</td>
      <td class="px-3 py-1.5 text-white">${esc(r.name||'–')}</td>
      <td class="px-3 py-1.5 text-xs font-medium ${clsColor}">${esc(cls)}</td>
      <td class="px-3 py-1.5 text-center"><button onclick="collectSlot('${r.pc_id}',${Number(r.slot)|0})" class="px-2 py-0.5 text-xs rounded bg-sky-900/60 hover:bg-sky-700 text-sky-300 whitespace-nowrap" title="이 캐릭터만 정보수집">📡</button></td>
      <td class="px-3 py-1.5 text-right ${gpLow?'':'text-gray-200'}">${gpLow?rc(gp):gp}</td>
      <td class="px-3 py-1.5 text-right font-medium ${ppLow?'':'text-cyan-400'}">${ppLow?rc(pp):pp}</td>
      <td class="px-3 py-1.5 ${oddFull?'':'text-yellow-400'}">${oddFull?rc(esc(odd)):esc(odd)}</td>
      <td class="px-3 py-1.5 text-center">${dailyFull?rc(esc(daily)):esc(daily)}</td>
      <td class="px-3 py-1.5 text-center">${nmFull?rc(nm):(nmWarn?`<span class="text-amber-400 font-bold">${nm}</span>`:nm)}</td>
      <td class="px-3 py-1.5 text-center">${awFull?rc(esc(aw)):esc(aw)}</td>
      <td class="px-3 py-1.5">${sancFull?rc(esc(sanc)):esc(sanc)}</td>
      <td class="px-3 py-1.5 text-center">${esc(mail)}</td>
      <td class="px-3 py-1.5 text-center">${scrollLow?rc(esc(scroll)):esc(scroll)}</td>
      <td class="px-3 py-1.5">${extFull?rc(esc(ext)):esc(ext)}</td>
      <td class="px-3 py-1.5 text-center">${arcanaLink}</td>
      <td class="px-3 py-1.5 text-center">${equipLink}</td>
      <td class="px-3 py-1.5 text-right text-emerald-400">${gakin}</td>
      <td class="px-3 py-1.5 text-right">${enhStoneHtml(r)}</td>
      <td class="px-3 py-1.5 text-right">${pktRosterHtml(r)}</td>
      <td class="px-3 py-1.5 text-right text-orange-400">${trade}</td>
      <td class="px-3 py-1.5 text-right text-yellow-300 font-medium">${kina}</td>
      <td class="px-3 py-1.5 text-center ${isAbyssZeroRed(r) ? 'font-bold' : 'text-fuchsia-300'}"${isAbyssZeroRed(r) ? ' style="color:#f87171"' : ''}>${esc(displayAbyssTime(r))}</td>
      <td class="px-3 py-1.5 text-right text-fuchsia-200">${r.abyss_point ? Number(r.abyss_point).toLocaleString() : '–'}</td>
      <td class="px-3 py-1.5 text-center ${r.corridor_full ? 'text-green-400 font-medium' : 'text-sky-300'}">${esc(r.corridor_progress || '–')}</td>
    </tr>`;
  }

  // PC별 그룹핑
  const groups = {};
  rows.forEach(r => {
    const pc = r.pc_id || '?';
    if (!groups[pc]) groups[pc] = [];
    groups[pc].push(r);
  });

  let html = '';
  let idx = 0;
  Object.keys(groups).sort().forEach(pc => {
    const pcRows = groups[pc];
    const redCount = pcRows.filter(isRowRed).length;   // ★B-JS10★ 행 배경과 같은 판정
    const redBadge = redCount > 0 ? ` <span class="text-red-400 text-xs">(${redCount})</span>` : '';
    // ★서버는 계정별 우선(v1.1.424, 사용자: "2계정 서버를 못 읽는 것 같네")★ —
    //   info.txt 계정N_서버(지도) > 그 카드의 acct_server > 게임 감지 공통 서버 순.
    const pcServer = groupAcctMaps(baseId(pc)).servers[acctNumOf(pc)]
                  || (state[pc] || {}).acct_server || (state[pc] || {}).server || '';
    const serverTag = pcServer ? ` <span class="text-cyan-400 text-xs font-normal ml-1">[${esc(pcServer)}]</span>` : '';
    const pcKinaRaw = pcRows[0]?.total_kina;
    const kinaTag = pcKinaRaw ? ` <span class="text-yellow-300 text-xs font-normal ml-1">₭${Number(pcKinaRaw).toLocaleString()}</span>` : '';
    html += `<tr class="bg-gray-700/80 cursor-pointer" onclick="togglePcGroup('${pc}')">
      <td colspan="25" class="px-3 py-2 font-bold text-gray-100"><!-- ★colspan=컬럼 수와 동기★ 회랑 열 추가 때 22 그대로라 마지막 열 위가 빈칸(사용자: "회랑 위에 아무것도 없고 짤려있다") -->
        <div class="flex items-center gap-2">
          <span id="pc-arrow-${pc}">▶</span>
          <!-- ★PC 이름도 같이 키운다 (2026-08-22 주인님 지시)★
               "숫자동그라미는 잘나왔는데 이제 PC가 잘안보인다 저것도 글자 키우고 가시성이 좋게해"
               ★뱃지만 키우면 옆 글자가 상대적으로 작아 보인다★ — 한쪽을 키우면 짝도 같이 봐야 한다.
               26px 뱃지에 맞춰 17px/800 + 흰색으로. 접미사(PC-20b)는 계속 감춘다(계정은 뱃지가 말한다). -->
          <span style="font-size:17px;font-weight:800;color:#ffffff;letter-spacing:.01em;">${baseId(pc)}</span>
          ${acctTagSpread(pc)}
          ${serverTag}${kinaTag}${acctIdTag(pc)}
          <span class="text-gray-500 text-xs font-normal">${pcRows.length}캐릭</span>${redBadge}
          <div class="flex items-center gap-1 ml-auto flex-wrap justify-end" onclick="event.stopPropagation()">
            <button onclick="selectAllSlots('${pc}', ${JSON.stringify(pcRows.map(r=>Number(r.slot)|0))}, true)" class="px-1.5 py-0.5 text-xs rounded bg-gray-600/60 hover:bg-gray-500 text-gray-200 whitespace-nowrap">전체선택</button>
            <button onclick="selectAllSlots('${pc}', ${JSON.stringify(pcRows.map(r=>Number(r.slot)|0))}, false)" class="px-1.5 py-0.5 text-xs rounded bg-gray-600/60 hover:bg-gray-500 text-gray-400 whitespace-nowrap">전체해제</button>
            <span class="text-gray-600">|</span>
            <button onclick="sendCmd('${pc}','start')" class="px-1.5 py-0.5 text-xs rounded bg-green-900/60 hover:bg-green-700 text-green-300 whitespace-nowrap">▶ 시작</button>
            <button onclick="sendCmd('${pc}','exit')" class="px-1.5 py-0.5 text-xs rounded bg-red-900/60 hover:bg-red-700 text-red-300 whitespace-nowrap">✕ 종료</button>
            <button onclick="sendUpdaterCmd('${pc}','restart')" class="px-1.5 py-0.5 text-xs rounded bg-yellow-900/60 hover:bg-yellow-700 text-yellow-300 whitespace-nowrap">↺ 재시작</button>
            <button onclick="sendCmd('${pc}','daily_dungeon')" class="px-1.5 py-0.5 text-xs rounded bg-purple-900/60 hover:bg-purple-700 text-purple-300 whitespace-nowrap">일일던전</button>
            <button onclick="sendCmd('${pc}','nightmare')" class="px-1.5 py-0.5 text-xs rounded bg-pink-900/60 hover:bg-pink-700 text-pink-300 whitespace-nowrap">악몽</button>
            <button onclick="sendCmd('${pc}','abyss')" class="px-1.5 py-0.5 text-xs rounded bg-blue-900/60 hover:bg-blue-700 text-blue-300 whitespace-nowrap">어비스</button>
            <button onclick="sendCmd('${pc}','corridor')" class="px-1.5 py-0.5 text-xs rounded bg-indigo-900/60 hover:bg-indigo-700 text-indigo-300 whitespace-nowrap">회랑</button>
            <button onclick="sendCmd('${pc}','surface')" class="px-1.5 py-0.5 text-xs rounded bg-indigo-900/60 hover:bg-indigo-700 text-indigo-300 whitespace-nowrap" title="표층 준비 (사고 574)">표층</button>
            <button onclick="sendCmd('${pc}','netprobe')" class="px-1.5 py-0.5 text-xs rounded bg-slate-800/60 hover:bg-slate-600 text-slate-300 whitespace-nowrap" title="넷프로브 — 이 PC 에서 캡차 업체·관제 서버로 작은/큰(200KB) 요청을 재서 로그 [넷프로브] 4줄 (사냥 안 세움, 사고 579, 1.1.965+)">넷프로브</button>
            <button onclick="sendCmd('${pc}','awakening')" class="px-1.5 py-0.5 text-xs rounded bg-violet-900/60 hover:bg-violet-700 text-violet-300 whitespace-nowrap">각성전</button>
            <button onclick="sendCmd('${pc}','prepare')" class="px-1.5 py-0.5 text-xs rounded bg-amber-900/60 hover:bg-amber-700 text-amber-300 whitespace-nowrap" title="정산→추출→창고→정렬→귀환주문서">준비</button>
            <button onclick="sendCmd('${pc}','collect_info')" class="px-1.5 py-0.5 text-xs rounded bg-sky-900/60 hover:bg-sky-700 text-sky-300 whitespace-nowrap">정보수집</button>
            <button onclick="sellAllCard('${pc}')" class="px-1.5 py-0.5 text-xs rounded bg-yellow-900/60 hover:bg-yellow-700 text-yellow-300 whitespace-nowrap">판매</button>
            <button onclick="openLive('${pc}')" class="px-1.5 py-0.5 text-xs rounded bg-emerald-900/60 hover:bg-emerald-700 text-emerald-300 whitespace-nowrap" title="이 PC의 게임 화면을 실시간으로 봅니다 (열려 있는 동안만 전송)">🖵 화면</button>
            ${(/^http:\/\/[\d.]+:\d+\/(\?k=[\w-]+)?$/.test(((state[pc]||{}).lan_url)||'')) ? `<button onclick="window.open('${(state[pc]||{}).lan_url}','_blank')" class="px-1.5 py-0.5 text-xs rounded bg-teal-900/60 hover:bg-teal-700 text-teal-300 whitespace-nowrap" title="내부망 직결 — 원본 해상도·고프레임, 새 탭으로 열립니다 (같은 내부망에 있어야 열림)">⚡ 내부망</button>` : ''}
          </div>
        </div>
      </td>
    </tr>`;
    html += `<tr data-pc="${pc}" class="bg-gray-800/60 text-xs text-gray-500 uppercase" style="display:none">
      <th class="px-3 py-1 text-center w-8">✓</th>
      <th class="px-3 py-1">#</th>
      <th class="px-3 py-1">이름</th>
      <th class="px-3 py-1">직업</th>
      <th class="px-3 py-1 text-center">수집</th>
      <th class="px-3 py-1 text-right">장비전투력</th>
      <th class="px-3 py-1 text-right">파워전투력</th>
      <th class="px-3 py-1">오드에너지</th>
      <th class="px-3 py-1 text-center">일일던전</th>
      <th class="px-3 py-1 text-center">악몽</th>
      <th class="px-3 py-1 text-center">각성</th>
      <th class="px-3 py-1">성역</th>
      <th class="px-3 py-1 text-center">우편</th>
      <th class="px-3 py-1 text-center">귀환</th>
      <th class="px-3 py-1">정기추출</th>
      <th class="px-3 py-1 text-center">아르카나</th>
      <th class="px-3 py-1 text-center">장비</th>
      <th class="px-3 py-1 text-right">각인키나</th>
      <th class="px-3 py-1 text-right">강화석</th>
      <th class="px-3 py-1 text-right">패킷 로스터</th>
      <th class="px-3 py-1 text-right">거래키나</th>
      <th class="px-3 py-1 text-right">창고키나</th>
      <th class="px-3 py-1 text-center">어비스</th>
      <th class="px-3 py-1 text-right">어비스P</th>
      <th class="px-3 py-1 text-center">회랑</th>
    </tr>`;
    pcRows.forEach(r => {
      html += renderRow(r, idx).replace('<tr ', `<tr data-pc="${pc}" style="display:none" `);
      idx++;
    });
  });
  // 현재 열린 그룹 상태 저장 → innerHTML 후 복구
  const openGroups = new Set();
  document.querySelectorAll('[id^="pc-arrow-"]').forEach(a => {
    if (a.textContent === '▼') openGroups.add(a.id.replace('pc-arrow-', ''));
  });
  tbody.innerHTML = html;
  openGroups.forEach(pc => {
    document.querySelectorAll(`tr[data-pc="${pc}"]`).forEach(r => r.style.display = '');
    const arrow = document.getElementById(`pc-arrow-${pc}`);
    if (arrow) arrow.textContent = '▼';
  });
}

function sortCharTable(key) {
  if (charTableSort.key === key) charTableSort.asc = !charTableSort.asc;
  else { charTableSort.key = key; charTableSort.asc = true; }
  renderCharTable();
}

function filterCharTable() { renderCharTable(); }

function togglePcGroup(pc) {
  const rows = document.querySelectorAll(`tr[data-pc="${pc}"]`);
  const arrow = document.getElementById(`pc-arrow-${pc}`);
  const visible = rows[0]?.style.display !== 'none';
  rows.forEach(r => r.style.display = visible ? 'none' : '');
  if (arrow) arrow.textContent = visible ? '▶' : '▼';
}

function toggleAllPcGroups(open) {
  const arrows = document.querySelectorAll('[id^="pc-arrow-"]');
  arrows.forEach(a => {
    const pc = a.id.replace('pc-arrow-', '');
    const rows = document.querySelectorAll(`tr[data-pc="${pc}"]`);
    rows.forEach(r => r.style.display = open ? '' : 'none');
    a.textContent = open ? '▼' : '▶';
  });
}

function printCharTable() {
  const table = document.getElementById('char-table-wrap');
  if (!table) return;
  const win = window.open('', '_blank');
  win.document.write(`<html><head><title>캐릭터 현황</title>
<style>
  body { font-family: sans-serif; font-size: 11px; margin: 10px; }
  table { border-collapse: collapse; width: 100%; }
  th, td { border: 1px solid #ccc; padding: 4px 6px; text-align: left; white-space: nowrap; }
  th { background: #333; color: #fff; font-size: 10px; }
  tr.red-row { background: #ffe0e0 !important; }
  .text-red-400 { color: #e53e3e; font-weight: bold; }
  @media print { body { margin: 0; } }
</style></head><body>`);
  const clone = table.querySelector('table').cloneNode(true);
  // 빨간 행 표시
  clone.querySelectorAll('tr').forEach(tr => {
    if (tr.innerHTML.includes('text-red-400')) tr.classList.add('red-row');
  });
  // 인쇄에서 링크 제거
  clone.querySelectorAll('a').forEach(a => { a.replaceWith(a.textContent); });
  win.document.write(clone.outerHTML);
  win.document.write('</body></html>');
  win.document.close();
  win.print();
}

function showScreenshot(category, pcId, slot) {
  const url = `/screenshot/${category}/${pcId}/${slot}?t=${Date.now()}`;
  const overlay = document.createElement('div');
  overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.85);z-index:9999;display:flex;align-items:center;justify-content:center;cursor:pointer';
  overlay.onclick = () => overlay.remove();
  const img = document.createElement('img');
  img.src = url;
  img.style.cssText = 'max-width:90vw;max-height:90vh;border:2px solid #555;border-radius:8px';
  img.onerror = () => { overlay.remove(); alert('이미지 없음'); };
  overlay.appendChild(img);
  document.body.appendChild(overlay);
}

function renderInfoContent(info) {
  const el = document.getElementById('info-content');
  if (!info || (!info.chars?.length && !info.total_kina)) {
    el.innerHTML = '<div class="text-gray-600 text-sm text-center py-10">수집된 데이터 없음<br><span class="text-xs text-gray-700">📡 정보수집 버튼을 눌러주세요</span></div>';
    document.getElementById('info-collected-at').textContent = '수집 시각: –';
    return;
  }
  const kinaHtml = info.total_kina
    ? `<div class="bg-gray-800 rounded-xl p-4 border border-gray-700">
        <div class="text-xs text-gray-500 mb-1">창고키나</div>
        <div class="text-xl font-bold text-yellow-300">₭${Number(info.total_kina).toLocaleString('en-US')}</div>
       </div>` : '';
  const LABELS = {
    gear_power:       '장비전투력',
    power_power:      '파워전투력',
    odd_energy:       '오드 에너지',
    nightmare_ticket: '악몽 도전횟수',
    awakening_ticket: '각성전 도전횟수',
    daily_ticket:     '일일던전 티켓',
    sanctuary:        '성역',
    mail_count:       '우편',
    extract_level:    '정기추출',
    gakin_kina:       '각인키나',
    trade_kina:       '거래키나',
  };
  const RAW_FIELDS   = new Set(['odd_energy', 'sanctuary', 'extract_level']);
  const POWER_FIELDS = new Set(['power_power']);
  const charsHtml = (info.chars||[]).map((c,i) => {
    const rows = Object.entries(LABELS).map(([k,lbl]) => {
      const v = c[k];
      if (v == null || v === '') return '';
      const display = RAW_FIELDS.has(k) ? v : POWER_FIELDS.has(k) ? fmtPower(v) : fmtNum(v);
      return `<div class="flex justify-between text-xs py-0.5 border-b border-gray-800/60">
        <span class="text-gray-500">${lbl}</span>
        <span class="text-gray-200 font-medium">${esc(display)}</span>
      </div>`;
    }).join('');
    return `<div class="bg-gray-800 rounded-xl border border-gray-700 overflow-hidden">
      <div class="px-4 py-2.5 bg-gray-750 border-b border-gray-700 flex items-center gap-2">
        <span class="text-xs font-bold text-indigo-400">${i+1}.</span>
        <span class="text-sm font-bold text-gray-100">${esc(c.name||c.char_name||`캐릭${i+1}`)}</span>
        ${c.class?`<span class="text-xs text-gray-500 ml-auto">${esc(c.class)}</span>`:''}
      </div>
      <div class="px-4 py-2">${rows||'<div class="text-xs text-gray-600 py-2">데이터 없음</div>'}</div>
    </div>`;
  }).join('');
  el.innerHTML = kinaHtml + charsHtml;
  document.getElementById('info-collected-at').textContent = `수집 시각: ${fmtAt(info.collected_at)}`;
  document.getElementById('info-collected-at').title = '보는 기기의 로컬 시각';   // ★B-JS6★
}

async function openInfoModal(pc_id) {
  infoModalPc = pc_id;
  document.getElementById('info-modal-title').textContent = `세부정보 — ${pc_id}`;
  document.getElementById('info-modal').classList.remove('hidden');
  // 캐시 있으면 즉시 표시
  if (charInfoCache[pc_id]) {
    renderInfoContent(charInfoCache[pc_id]);
  } else {
    document.getElementById('info-content').innerHTML = '<div class="text-gray-600 text-sm text-center py-10">로딩 중...</div>';
  }
  // 서버에서 최신 데이터 가져오기
  const res = await fetch(`/char_info/${pc_id}`);
  if (res.ok) {
    const data = await res.json();
    charInfoCache[pc_id] = data;
    if (infoModalPc === pc_id) renderInfoContent(data);
  }
}

function closeInfoModal() {
  infoModalPc = null;
  document.getElementById('info-modal').classList.add('hidden');
}

function openInfoFromMenu() { const id=menuPcId; closeCardMenu(); openInfoModal(id); }

async function collectInfoFromMenu() {
  const id = menuPcId;
  closeCardMenu();
  if (!id) return;
  await sendCmd(id, 'collect_info', {});
  showToast(`📡 ${id} 정보수집 시작`);
  loadCmdHistory();
}
// ─── 멀티계정(v1.1.412): 계정 전환 '선언' ───────────────────────────────────
// 게임 계정 전환은 사람이 수동으로 한다. 전환한 뒤 '지금 온라인인 카드'에서 이 버튼을
// 누르면 매크로가 account.txt를 바꾸고 재시작 → PC-03b 같은 계정 카드로 다시 접속한다.
// (기존 카드는 오프라인으로 남는 게 정상 — 어느 계정이 켜져 있는지 그대로 보인다)
async function setAccountFromMenu() {
  const id = menuPcId;
  closeCardMenu();
  if (!id) return;
  const v = normAcct(prompt(`${id} — 지금 게임에 로그인된 계정 번호를 입력하세요\n` +
                    `1 = 본계정 / 2, 3, 4 = 부계정\n` +
                    `(매크로가 재시작하며 해당 계정 카드로 갈아탑니다)`));
  if (!v) return;
  if (!confirm(`${id} → 계정 ${acctNum(v)} 선언 (매크로 재시작됨)`)) return;
  const ok = await sendCmd(id, 'set_account', {label: v});
  showToast(ok ? `👥 ${id} 계정 ${acctNum(v)} 선언 — 재시작 후 새 카드로 접속` : '✗ 전송 실패');
  loadCmdHistory();
}

// ─── 멀티계정(v1.1.412): 계정 '자동 전환' ───────────────────────────────────
// 선언(setAccount)과 달리 매크로가 크롬에서 로그아웃→해당 계정 로그인→AION2까지 자동으로
// 한다(info.txt 계정N_아이디/비번 필요). ★크롬 CDP 기반이 깔린 뒤 실동작★ — 그 전엔
// 매크로가 무해하게 무동작(게임 안 끊김) + 로그로 알린다.
// ─── 오른클릭 메뉴 계정 직행 (2026-08-15 사용자: "계정 1~4 버튼, 있는 것만 활성화") ───
// 존재 판정: 그 계정 카드가 이미 있거나, 매크로 보고 acct_total(자격증명 수, 1..N 연속 가정)
// 범위 안. 현재 접속 계정은 ✓ 표시 + 비활성(자기 자신으로 전환 방지).
function acctAvail(base){
  const avail = new Set();
  let total = 1;
  Object.values(state).forEach(p=>{
    const pid = p.pc_id||'';
    if (baseId(pid) !== base) return;
    total = Math.max(total, p.acct_total||1);
    const c = pid.slice(-1);
    avail.add(acctNoOfSuf(c) || 1);
  });
  for (let n=1; n<=Math.min(MAX_ACCT,total); n++) avail.add(n);
  return avail;
}
// ★★사고 308-b (2026-08-28) — `cmTarget` 은 ★어디에도 없었다★★★
//   `findHostFromMenu()` 가 `const live = cmTarget(); if(!live) return;` 를 부른다.
//   정의가 없으니 ★ReferenceError★ → 「본컴 계정 찾기」 메뉴가 눌러도 아무 일도 안 났다.
//   `toast` 오타(사고 308)와 ★같은 부류★ 이고, 둘 다 `node --check` 를 통과했다.
//   → check_js.py 에 ★미정의 이름 검사★ 를 넣었더니 이게 걸려 나왔다.
//   이름 그대로 '지금 열린 카드메뉴의 실제 대상' 을 준다.
function cmTarget(){
  const live = liveCardOf(baseId(menuPcId || ''));
  if (!live) {
    showToast(`⚠️ ${baseId(menuPcId || '')} 에 도는 매크로가 없습니다 — 먼저 켜 주세요`);
    return null;
  }
  return live;
}
// ★#441 (2026-10-04)★ 명령 라우팅의 «살아 있는 카드» 판정 한 곳. 서버는 정지(OUT) 계정 카드를 표시·합계용으로 status=no_account 로 비우지만
//   그 슬롯에서 매크로가 ★실제로 돌고 있으면★ macro_live=true 를 싣는다(WS 접속 또는 최근 보고) — 이 카드를 «없다» 로 치면
//   정지 계정에서 다른 계정으로 전환하는 명령조차 «도는 매크로가 없습니다» 로 막힌다(PC-23b).
function cardOnline(p){
  p = p || {};
  return !!((STATUS_CFG[p.status||'offline']||STATUS_CFG.offline).online) || !!(p.banned && p.macro_live === true);
}
function liveCardOf(base){
  return Object.values(state).find(p => baseId(p.pc_id||'')===base && cardOnline(p)) || null;
}
function currentAcctNum(base){
  const live = liveCardOf(base);
  if (!live) return 0;
  const c = (live.pc_id||'').slice(-1);
  return live.acct_num || (acctNoOfSuf(c) || 1);
}
function refreshAcctButtons(pc_id){
  const base = baseId(pc_id);
  const avail = acctAvail(base);
  const cur = currentAcctNum(base);
  const outSet = outSlotsOf(base);     // ★#456★ 정지(OUT) 계정 버튼은 처음부터 못 누른다
  // ★버튼을 MAX_ACCT 에서 만든다 — 계정을 늘려도 손으로 HTML 을 안 고치게★
  const box = document.getElementById('cm-acct-box');
  if (box && box.childElementCount !== MAX_ACCT) {
    box.innerHTML = '';
    for (let k=1; k<=MAX_ACCT; k++){
      const nb = document.createElement('button');
      // 계정 수가 홀수면 마지막 버튼을 2칸으로 — 안 그러면 왼쪽에 혼자 서고 오른쪽이 빈다
      nb.className = 'cm-btn chip-purple'
                   + ((MAX_ACCT % 2 === 1 && k === MAX_ACCT) ? ' cm-span2' : '');
      nb.id = 'cm-acct-' + k;
      nb.textContent = '계정 ' + k;
      nb.title = '★본컴 런처와 원격컴 크롬을 함께★ 계정 ' + k + ' 로 바꿉니다 (파섹 경유 → '
               + '게임 종료 → 계정 전환 → 게임 실행, 3~4분). ★이미 계정 ' + k + ' 로 보이는 '
               + '카드에도 누를 수 있습니다★ — 본컴 런처를 직접 읽어 어긋난 짝을 맞춥니다';
      nb.onclick = (function(v){ return function(){ switchAccountDirect(v); }; })(k);
      box.appendChild(nb);
    }
  }
  for (let n=1; n<=MAX_ACCT; n++){
    const b = document.getElementById('cm-acct-'+n);
    if (!b) continue;
    const has = avail.has(n);
    // ★★현재 계정 버튼도 ★누를 수 있게★ 둔다 (2026-08-23 주인님 지시)★★
    //   원문: "카드는 계정1로 되어잇는데 직원들이 작업하고 계정이 어딧는지 모른단말이지.
    //          근데 난 이거 계정1을 틀고 싶거든 … 계정1도 전환할수있게 하긴해야돼"
    //   ★막는 자리가 두 곳이었다★ — fullAccountSwitch 의 조기 return 만 풀었더니
    //   버튼이 애초에 disabled 라 거기까지 가지도 못했다(주인님 스샷: '✓ 계정 1' 회색).
    //   ★없는 계정만★ 막는다(info.txt 에 아이디/비번이 없는 칸). 현재 계정은 '강제 재정렬'
    //   손잡이로 살려둔다 — 카드의 계정은 매크로의 자칭값이라 본컴과 어긋날 수 있다.
    const isOut = outSet.has(n);
    b.disabled = !has || isOut;
    b.style.opacity = b.disabled ? '0.35' : (n===cur ? '0.8' : '');
    b.style.cursor = b.disabled ? 'not-allowed' : '';
    b.textContent = (n===cur ? '✓ 계정 ' : '계정 ') + n + (isOut ? ' OUT' : '');
    b.title = isOut ? '정지(OUT) 계정입니다 — 전환하지 않습니다(서버도 거부합니다)'
            : !has ? 'info.txt에 이 계정의 아이디/비번이 없습니다'
            : (n===cur ? `카드상 현재 계정입니다. 눌러도 됩니다 — ★강제 재정렬★ (본컴 런처를 직접 읽어 계정 ${n} 이 아니면 바꾸고, 맞으면 게임만 다시 켭니다. 매크로 재시작 없음)`
                       : `계정 ${n}로 통짜 전환 (본컴 런처 → 원격컴 크롬 → 재시작)`);
  }
}
// ★★카드만 강제 변경 (2026-08-27 주인님 지시)★★
//   set_account = lc/loot.py:821 — account.txt 를 쓰고 매크로가 ★자기만★ 재시작한다.
//   크롬도 본컴도 안 건드린다(loot.py 주석: '게임 계정 전환 자체는 사람이 수동으로 한다').
function refreshCardOnlyButtons(pc_id){
  const base = baseId(pc_id);
  const cur  = currentAcctNum(base);
  const box  = document.getElementById('cm-cardonly-box');
  if (!box) return;
  if (box.childElementCount !== MAX_ACCT) {
    box.innerHTML = '';
    for (let k=1; k<=MAX_ACCT; k++){
      const nb = document.createElement('button');
      nb.className = 'cm-btn chip-gray'
                   + ((MAX_ACCT % 2 === 1 && k === MAX_ACCT) ? ' cm-span2' : '');
      nb.id = 'cm-cardonly-' + k;
      nb.textContent = '카드 ' + k;
      nb.onclick = (function(v){ return function(){ setCardOnly(v); }; })(k);
      box.appendChild(nb);
    }
  }
  for (let n=1; n<=MAX_ACCT; n++){
    const b = document.getElementById('cm-cardonly-' + n);
    if (!b) continue;
    // ★없는 계정도 막지 않는다★ — 이건 자격증명을 안 쓴다(account.txt 한 글자).
    //   본컴을 사람이 바꿔놓은 상황이 바로 이 버튼이 필요한 상황이라, info.txt 가
    //   아직 안 채워졌을 수 있다. 막으면 정작 필요할 때 못 쓴다.
    b.style.opacity = (n === cur ? '0.55' : '');
    b.textContent = (n === cur ? '✓ 카드 ' : '카드 ') + n;
    b.title = (n === cur
      ? '카드가 이미 계정 ' + n + ' 입니다'
      : '★카드(매크로 정체성)만★ 계정 ' + n + ' 로 바꿉니다 — account.txt + 매크로 자기 재시작(약 10초). '
        + '본컴 런처와 원격컴 크롬은 건드리지 않습니다. 본컴을 사람이 이미 바꿔둔 경우에 쓰십시오.');
  }
}
// ★★PIN 막힘 풀기 (2026-09-26, PIN 3차)★★ — 매크로 명령 pin_reset {label} (lc loot._dispatch_remote_command 인라인).
//   계정 n → label ACCT_LABELS[n-1]. 없는 계정도 막지 않는다(자격증명을 안 쓴다 — 매크로가 모르는 label 이면 로그로 알린다).
//   ★한 PC·한 계정★ — 일괄 버튼은 만들지 않는다(아이온2 지시).
function refreshPinButtons(pc_id){
  const cur = currentAcctNum(baseId(pc_id));
  const box = document.getElementById('cm-pin-box');
  if (!box) return;
  // ★매크로 버전 문★ — 처리기 없는 옛 매크로에 보내면 도는 작업을 끊고 알람을 낸다(아이온2 HIGH). 서버도 409 로 막는다.
  const mv = (state[pc_id] || {}).macro_version || '';
  if (!verAtLeast(mv, PIN_RESET_MIN_VER)) {
    box.innerHTML = '';
    const nb = document.createElement('button');
    nb.className = 'cm-btn chip-gray cm-span2';
    nb.id = 'cm-pin-old';
    nb.disabled = true;
    nb.style.opacity = '0.45';
    nb.style.cursor = 'not-allowed';
    nb.textContent = '🔒 매크로 v' + PIN_RESET_MIN_VER + ' 이상에서만 (지금 ' + (mv ? 'v' + mv : '버전 모름') + ')';
    nb.title = '이 PC 의 매크로에는 PIN 막힘 풀기 명령이 없습니다 — 업데이트 뒤에 보입니다';
    box.appendChild(nb);
    return;
  }
  if (box.childElementCount !== MAX_ACCT || document.getElementById('cm-pin-old')) {
    box.innerHTML = '';
    for (let k=1; k<=MAX_ACCT; k++){
      const nb = document.createElement('button');
      nb.className = 'cm-btn chip-amber'
                   + ((MAX_ACCT % 2 === 1 && k === MAX_ACCT) ? ' cm-span2' : '');
      nb.id = 'cm-pin-' + k;
      nb.onclick = (function(v){ return function(){ pinResetFromMenu(v); }; })(k);
      box.appendChild(nb);
    }
  }
  for (let n=1; n<=MAX_ACCT; n++){
    const b = document.getElementById('cm-pin-' + n);
    if (!b) continue;
    b.textContent = '🔓 PIN 계정 ' + n + (n === cur ? ' ✓' : '');
    b.title = '계정 ' + n + ' 의 PIN 막힘(확인된 실패·사람 대기·재요구 기록)을 풉니다 — 도는 작업은 안 끊습니다. '
            + '★PIN 이 맞는데 막혔을 때만★ 쓰십시오(틀린 PIN 이면 info.txt 를 먼저 고쳐야 합니다).';
  }
}
async function pinResetFromMenu(n){
  const id = menuPcId;
  if (!id) return;
  const label = ACCT_LABELS[n-1];
  if (!label) return;
  if (!verAtLeast((state[id] || {}).macro_version, PIN_RESET_MIN_VER)) {   // 메뉴가 열린 사이 카드가 바뀌었을 때
    showToast('🔒 ' + baseId(id) + ' 매크로가 v' + PIN_RESET_MIN_VER + ' 미만이라 PIN 막힘 풀기를 못 보냅니다');
    return;
  }
  if (!confirm(baseId(id) + ' 계정 ' + n + ' 의 PIN 막힘을 풉니다.' + String.fromCharCode(10) + String.fromCharCode(10)
               + '· PIN 이 맞는데 막혔을 때만 쓰십시오' + String.fromCharCode(10)
               + '· 도는 작업(사냥 등)은 끊지 않습니다')) return;
  closeCardMenu();
  const ok = await sendCmd(id, 'pin_reset', {label: label});
  showToast(ok ? ('🔓 ' + baseId(id) + ' 계정 ' + n + ' PIN 막힘 풀기 전달됨 — 결과는 로그·텔레그램으로')
               : ('✗ ' + baseId(id) + ' PIN 막힘 풀기 ★전송 실패★ (서버 거절 — 매크로 버전이 낮거나 모름)'));
  loadCmdHistory();
}
async function setCardOnly(n){
  const id = menuPcId;
  const base = baseId(id);
  const cur = currentAcctNum(base);
  const label = ACCT_LABELS[n-1];
  // ★확인을 받는다★ — 본컴과 안 맞는 계정을 고르면 짝이 어긋난 채로 돌아간다.
  //   그 상태는 '매크로는 계정N 이라 보고하는데 실제 게임은 딴 계정' 이라
  //   화면만 봐서는 아무도 모른다. 그래서 누를 때 한 번 묻는다.
  const msg = base + ' 카드를 ★계정 ' + n + '★ 로 바꿉니다.' + String.fromCharCode(10)
            + String.fromCharCode(10)
            + '· 본컴 런처와 원격컴 크롬은 건드리지 않습니다' + String.fromCharCode(10)
            + '· 매크로가 자기만 재시작합니다 (★보통 15~30초★, 판매 중이면 최대 3분)'
            + String.fromCharCode(10)
            + (cur ? ('· 지금 카드: 계정 ' + cur + String.fromCharCode(10)) : '')
            + String.fromCharCode(10)
            + '본컴이 실제로 계정 ' + n + ' 인지 확인하셨습니까?';
  if (!confirm(msg)) return;
  closeCardMenu();
  // ★★사고 308 (2026-08-28) — 이 버튼은 느린 게 아니라 ★대답을 안 했다★★★
  //   주인님: "대시보드에서 내가 임의로 카드 바꾸는게 너무느리다"
  //   ★정의된 것은 `showToast` 뿐이고 `toast` 는 어디에도 없다★ →
  //   명령은 정상으로 나가는데 그 다음 줄이 ★ReferenceError★ 로 죽었다.
  //   그래서 토스트도, 카드 변화도, 에러도 ★아무것도 안 보였다.★
  //   실제로 카드가 바뀌기까지 15~30초 걸리는데 그 동안 화면이 완전히 죽어 있었다.
  //   ★`node --check` 는 이걸 못 잡는다★ — 문법은 멀쩡하기 때문이다(게이트 구멍).
  //   → check_js.py 에 ★미정의 식별자 검사★ 를 같이 넣었다.
  //
  //   ★낙관적 갱신★ — 사람이 누른 즉시 무슨 일이 일어나는지 보여준다.
  //   체감 30초를 0.3초로 줄이는 것은 서버가 아니라 이 한 줄이다.
  showToast(`⏳ ${base} 카드 → 계정 ${n} 전환 중… (보통 15~30초, 판매 중이면 최대 3분)`);
  const ok = await sendCmd(id, 'set_account', {label: label});
  showToast(ok ? (base + ' → 계정 ' + n + ' 명령 전달됨 · 매크로 재시작을 기다립니다')
               : (base + ' 카드 변경 ★실패★ — 명령이 안 나갔습니다'));
}

async function switchAccountDirect(n){
  const id = menuPcId;
  closeCardMenu();
  await fullAccountSwitch(id, n);
}
// ★계정전환의 유일한 경로 (2026-08-18 사용자 지시)★
//   "이제 계정전환하면 본컴도 바뀌게" — 예전엔 진입점이 둘로 갈려 있었다:
//     · 카드메뉴 [계정 N]      → switch_launcher (본컴+원격컴) ✅
//     · 카드메뉴 [계정 자동전환] → switch_account  (원격컴만)  ❌
//     · 다중선택 [계정전환]     → switch_account  (원격컴만)  ❌
//   본컴 런처가 계정1인데 원격컴 크롬만 계정2가 되면 ★짝이 안 맞아 스트림이 영영 안 뜬다★.
//   → 세 진입점 전부 여기로 모은다. 명령은 switch_launcher 하나.
async function fullAccountSwitch(id, n){
  if (!id) return false;
  const base = baseId(id);
  // ★계정을 늘려도 따라오게 (2026-08-24 사고 193)★ — 옛 맵은 n=5 에서 undefined 를
  //   내보내 chrome_label 이 비어 나갔다. 라벨은 ACCT_LABELS 가 정본.
  const lab = (n >= 1 && n <= MAX_ACCT) ? ACCT_LABELS[n-1] : '';
  if (!lab) return false;
  // ★#456★ 정지(OUT) 계정으로는 명령을 만들지 않는다 — 서버 _ban_check_cmd 가 정본, 여기는 누르자마자 이유를 알린다.
  if (outSlotsOf(base).has(n)) { showToast(`⛔ ${base} 계정 ${n} 은 정지(OUT) — 전환하지 않습니다`); return false; }
  // 명령은 '지금 온라인인 카드'로 — 매크로는 현재 정체성의 pc_id로만 수신한다
  const live = liveCardOf(base);
  const target = live ? live.pc_id : id;
  const curAcct = ((target.match(ACCT_SUF_RE)||[])[1]) || 'a';
  const same = (curAcct === lab);
  // ══════════════════════════════════════════════════════════════════════════
  // ★★'이미 그 계정' 이어도 막지 않는다 (2026-08-23 주인님 지시)★★
  //   원문: "카드는 계정1로 되어잇는데 직원들이 작업하고 계정이 어딧는지 모른단말이지.
  //          근데 난 이거 계정1을 틀고 싶거든 이런경우도있으니까,
  //          카드 오른쪽 클릭해서 계정1도 전환할수있게 하긴해야돼"
  //
  //   ★왜 옛 가드가 틀렸나★ 카드의 계정은 ★매크로가 자기 info.txt 로 자칭하는 값★ 이다.
  //   본컴 런처를 보고 정한 값이 아니다. 직원이 본컴에서 런처를 갈아놓으면
  //   카드는 옛 계정 그대로고 ★짝이 어긋난 채로 굳는다.★ 그때 필요한 것이 바로
  //   '같은 번호로 한 번 더' = 강제 재정렬인데, 그걸 대시보드가 막고 있었다.
  //
  //   ★풀어도 안전한 이유 — 매크로 코드 실측 (2026-08-23)★
  //     · 본컴 : launcher_ctl._run_switch_locked 가 ★런처 드롭다운★ 으로 진짜 현재 계정을
  //              읽는다(detect_host_acct). 다르면 바꾸고, 같으면 런처를 안 건드리고
  //              [게임 실행]만 확인한다 → "skip · 이미 목표 계정(런처 무변경)"
  //     · 원격컴: loot.py 가 chrome_label == config.ACCOUNT 면 "전환 생략"
  //              → ★매크로 재시작이 아예 안 일어난다★
  //   즉 정말 계정 N 이면 게임만 다시 확실히 켜지고, 아니면 제대로 교정된다.
  //   ※ 상단 다중선택 [🔁 계정전환] 의 '이미 그 계정 제외' 는 ★그대로 둔다★ —
  //     거기서 풀면 한 번에 수십 대의 게임을 재정렬한다. 이건 카드 한 장짜리 손잡이다.
  if (same && !confirm(
      `${base} 카드는 지금 ★계정 ${n}★ 으로 표시돼 있습니다.\n\n` +
      `그래도 계정 ${n} 으로 ★강제 재정렬★ 할까요?\n\n` +
      `· 본컴 런처를 ★직접 읽어서★ 계정 ${n} 이 아니면 바꿉니다\n` +
      `· 맞으면 런처는 안 건드리고 게임만 다시 켭니다\n` +
      `· 원격컴 크롬이 이미 계정 ${n} 이면 매크로 재시작은 하지 않습니다\n\n` +
      `(카드 표시가 실제와 어긋났을 때 쓰는 손잡이입니다)`)) return false;
  const st = ((state[target]||{}).status)||'';
  if (st === 'hunting' && !confirm(`${target} 는 지금 사냥 중입니다.\n★게임을 먼저 끄는 게 맞습니다★ (웹플레이 Quit Game).\n그래도 보낼까요?`)) return false;
  if (!same && !confirm(`${base} → 계정 ${n} 전환\n\n① 본컴 런처 계정 교체 + 게임 실행 (파섹 경유)\n② 원격컴 크롬 로그인 교체\n③ 매크로 재시작\n\n1~2분 걸립니다. 진행할까요?`)) return false;
  // ★한 방에★ — 본컴(런처) 먼저, 성공하면 매크로가 이어서 원격컴 크롬까지 바꾼다.
  //   peer_id·파섹 비번은 서버가 배달 직전에 채운다(enrich_cmd_args).
  //   acct_index=1 : 런처 드롭다운의 '다른 계정' 첫 줄. 계정 2개면 항상 맞다.
  //   ★3개 이상은 줄 간격 미실측★ — 빗나가면 매크로가 '계정 칩 안 바뀜'으로 잡아 실패 처리.
  const ok = await sendCmd(target, 'switch_launcher',
                           {acct_no: n, acct_index: 1, acct_label: `계정${n}`, chrome_label: lab});
  showToast(ok ? (same ? `🔁 ${base} 계정 ${n} ★강제 재정렬★ 시작 (본컴 런처 확인 → 게임 실행)`
                       : `🔁 ${base} → 계정 ${n} 통짜 전환 시작 (본컴→원격컴, 결과는 텔레그램)`)
               : '✗ 전송 실패');
  loadCmdHistory();
  return ok;
}

// ★계정 순회(2026-08-17)★ — 있는 계정 전부를 1→2→3→4 순으로 돌며 작업 1개씩.
//   ★현재 계정도 순서에 포함★한다: 매크로는 '목표 == 현재'면 전환을 건너뛰고 바로 작업한다.
//   peer_id 는 여기서 안 붙인다 — 서버가 배달 직전에 채운다(enrich_cmd_args).
//   진행 상황은 텔레그램으로만 온다(계정마다 매크로가 재시작돼 WS 가 끊기므로 화면 추적 불가).
async function findHostFromMenu(){
  // ★기본은 '찾기만'★ — 정체성 전환은 매크로 재시작을 부르는 별개의 일이라 따로 묻는다.
  //   (사용자 요구 원문: "스트리밍 하기전 상태까지 갖다놓는게 필요하긴할듯")
  const live = cmTarget(); if(!live) return;
  const adopt = confirm(
    "본PC가 어느 계정으로 켜져 있는지 찾습니다 (1~2분, 본PC는 건드리지 않음).\n\n" +
    "[확인] 찾은 계정으로 ★전환까지★ (본컴 런처 + 매크로 재시작 포함, 추가 1~2분)\n" +
    "[취소] 찾아서 ★스트리밍 직전★ 상태로 세워두기만");
  const ok = await sendCmd(live.pc_id, 'find_host', adopt ? {adopt: true} : {});
  if(ok) showToast(adopt ? '본컴 계정 찾기 → 전환까지 진행합니다'
                     : '본컴 계정 찾기 시작 — 결과는 텔레그램/로그로 옵니다');
}

async function acctTourFromMenu(){
  const id = menuPcId;
  closeCardMenu();
  if (!id) return;
  const base = baseId(id);
  let nums = [...acctAvail(base)].sort((a,b)=>a-b);
  if (nums.length < 2) { showToast(`${base} 는 순회할 계정이 1개뿐입니다 (info.txt 확인)`); return; }
  // ★역순 순회 (2026-08-18 사용자 지시: "계정 역순으로 이동해도 가능하게")★
  //   매크로는 원래부터 역순을 지원한다 — acct_tour._norm 이 ★입력 순서를 그대로 보존★한다.
  //   막고 있던 건 여기서 오름차순으로 못박아 보낸 것 하나뿐이었다.
  const dir = prompt(`${base} 순회 방향\n\n1 = 정순 (${nums.join('→')})\n2 = 역순 (${[...nums].reverse().join('→')})`, '1');
  if (dir === null) return;
  if (String(dir).trim() === '2') nums = [...nums].reverse();
  const live = liveCardOf(base);
  if (!live) { showToast(`${base} 매크로가 오프라인입니다 — 순회는 매크로가 받아야 시작됩니다`); return; }
  const st = live.status||'';
  if (st === 'hunting' && !confirm(`${live.pc_id} 는 지금 사냥 중입니다.\n순회는 계정마다 게임을 껐다 켭니다.\n그래도 시작할까요?`)) return;
  if (!confirm(`${base} 계정 순회 — ${nums.join('→')}\n\n각 계정에서 정보수집을 1회씩 합니다.\n계정마다 본컴 런처 전환 + 원격컴 크롬 전환 + 매크로 재시작이 들어갑니다.\n\n★${nums.length*8}~${nums.length*12}분쯤 걸립니다★ (중단은 ■정지)\n결과는 텔레그램으로 옵니다. 시작할까요?`)) return;
  const ok = await sendCmd(live.pc_id, 'acct_tour', {accounts: nums, task: 'collect'});
  showToast(ok ? `🔄 ${base} 계정 순회 시작 (${nums.join('→')}, 결과는 텔레그램)` : '✗ 전송 실패');
  loadCmdHistory();
}

// (옛 switchAccountFromMenu 는 2026-08-18 제거 — 카드메뉴에서 이미 [계정 1~4] 버튼으로
//  대체돼 어디서도 안 불리는 죽은 코드였고, 이름 때문에 '계정전환의 정본' 으로 오해를 샀다.
//  계정전환의 유일한 경로는 위 fullAccountSwitch 다.)

// 크롬 CDP 전환(v1.1.413) — 실측·전환 기반. 게임 1회 끊김을 confirm으로 고지.
async function chromeCdpFromMenu() {
  const id = menuPcId;
  closeCardMenu();
  if (!id) return;
  if (!confirm(`${id} — 크롬을 제어 모드(CDP)로 재기동합니다.\n` +
               `★게임이 1회 끊겼다가 자동 재접속됩니다★\n계속할까요?`)) return;
  // ★★게이트 우회(force) 탈출구 (2026-08-20 적대검증 중3)★★
  //   매크로(v1.1.573+)는 크롬을 죽이기 전에 "다시 로그인할 수단이 있나" 를 확인하고,
  //   없으면 거부한다(2026-08-18 PC-17·19 로그아웃 사고 방지).
  //   그런데 ★구글 계정 PC(07·14·17)는 닭-달걀★ 이다 — CDP 프로필에 쿠키를 넣는 코드가
  //   게이트 뒤에 있어서 첫 1회를 스스로 못 넘는다. 그 3대는 사람이 1회 로그인해야 한다.
  //   여기서 우회 경로를 주지 않으면 API 를 직접 두드리는 수밖에 없다 = 사실상 영구 차단.
  //   ★두 번째 confirm 을 요구한다★ — 실수로 누를 수 없게.
  let force = false;
  if (confirm(`${id} — 로그인 복구수단 확인(게이트)을 ★건너뛸까요?★` +
              `

[취소] = 게이트 켬 (권장). 복구수단이 없으면 크롬을 안 죽입니다.` +
              `
[확인] = 게이트 끔. 로그아웃된 채 멈출 수 있습니다.` +
              `

구글 계정 PC 의 첫 전환일 때만 [확인] 을 누르십시오.`)) force = true;
  const ok = await sendCmd(id, 'chrome_cdp', force ? {force: true} : {});
  showToast(ok ? `🌐 ${id} 크롬 제어모드 전환 시작${force ? ' (게이트 우회)' : ''} (재접속까지 1~3분)` : '✗ 전송 실패');
  loadCmdHistory();
}

function openLogFromInfo() {
  const id = infoModalPc;
  closeInfoModal();
  openLogModal(id);
}

async function collectInfo() {
  if (!infoModalPc) return;
  await sendCmd(infoModalPc, 'collect_info', {});
  showToast(`📡 정보수집 명령 전송 → ${infoModalPc}`);
  loadCmdHistory();
  // 15초 후 자동 새로고침
  setTimeout(async () => {
    if (infoModalPc) {
      const res = await fetch(`/char_info/${infoModalPc}`);
      if (res.ok) { const d=await res.json(); charInfoCache[infoModalPc]=d; if(infoModalPc) renderInfoContent(d); }
    }
  }, 15000);
}

// WebSocket에서 char_info 메시지 수신 시 캐시 갱신 + 모달 갱신
function handleCharInfoMsg(msg) {
  charInfoCache[msg.pc_id] = {
    total_kina: msg.total_kina,
    chars: msg.chars,
    collected_at: msg.collected_at,
  };
  // 카드에 캐릭터 이름 즉시 반영
  if (state[msg.pc_id]) {
    // 인덱스 = slot-1 유지를 위해 filter 없이 빈 문자열로 보존
    state[msg.pc_id].chars = (msg.chars||[]).map(c => c.name||c.char_name||'');
    renderCards();
  }
  if (infoModalPc === msg.pc_id) renderInfoContent(charInfoCache[msg.pc_id]);
  // ★캐릭터 데이터 항상 리로드(2026-07-21 사용자: "각성전 완료돼도 갯수/뱃지 갱신 안 됨") —
  //   전광판 각성전 수치·⚔뱃지가 charTableData 기반인데 기존엔 스프레드 열려있을 때만
  //   리로드해서 새로고침 전까지 안 바뀜. loadCharTable이 내부에서 renderCards까지 해줌.★
  loadCharTable();
  showToast(`✓ ${msg.pc_id} 정보수집 완료`);
}

// ─── 초기화 ──────────────────────────────────────────────────────────────────
(async()=>{
  // ★B-JS9 (2026-09-23)★ 첫 /status 가 던지면(서버 재시작 중·망 끊김) 이 IIFE 가 통째로 죽어
  //   connectWS·setInterval·checkServerBoot 가 한 번도 안 돌았다 = 새로고침 전까지 죽은 화면.
  //   → 실패해도 아래는 전부 돈다. /status 는 5초마다 성공할 때까지 다시 받는다(은퇴 목록은 여기에만 온다).
  const _initStatus = async () => {
    try {
      const res=await fetch('/status', {cache:'no-store'});
      if(!res.ok) return false;
      const j=await res.json();
      // ★WS 전량이 먼저 왔으면 덮지 않는다(2026-09-23 반증 B2-5)★ — 이 /status 는 그보다 낡은 판일 수
      //   있고, 그 사이 지워진 카드를 되살리면 조각(state_diff)은 다시 그 카드를 지우지 않는다.
      if (STATE_VER !== -1) return true;
      j.pcs?.forEach(p=>{state[p.pc_id]=p;});RETIRED=new Set(j.retired||[]);
      return true;
    } catch(e) { console.error('초기 /status 실패 — 5초 뒤 다시', e); return false; }
  };
  if(!(await _initStatus())){
    const _t=setInterval(async()=>{ if(await _initStatus()){ clearInterval(_t); try{renderCards();}catch(e){console.error(e);} } },5000);
  }
  try { renderCards(); } catch(e) { console.error('초기 renderCards 실패', e); }
  loadCmdHistory(); loadCharTable(); connectWS(); loadSalePrice(); loadAwakenPreset();
  loadServerSummary();   // ★전광판 숫자를 팜뷰와 같은 서버 계산으로(2026-09-23)★
  setInterval(loadServerSummary, 20000);   // 정보수집·은퇴 등록은 즉시 안 보여도 20초면 따라잡는다
  setInterval(()=>{ updResultSweep(); renderCards(); },60000);   // ★3분 데드라인의 최소 보장 틱★ — WS state 가 안 와도 1분마다 판정
  // ★★사고 395 — ★꺼져 있는 걸 아무도 모른다★★ (주인님 2026-09-01)
  //   `rot_allow` 가 빈 채로 얼마나 오래 있었는지 아무도 몰랐다. ▶시작은 눌리는데
  //   무장은 매번 조용히 거부됐고(토스트는 몇 초 뒤 사라진다), 주인님은
  //   「정보수집하는것도 없어진거같고」로 ★증상으로만★ 알아채셨다.
  //   → 버튼 라벨에 ★지금 상태★ 를 상시로 박는다. 꺼져 있으면 붉게 보인다.
  rotAllowBadge(); setInterval(rotAllowBadge, 60000);
  setInterval(loadCharTable,120000);   // 각성티켓/뱃지 폴백 갱신(WS char_info 놓쳐도 2분 내 반영)
  checkServerBoot(); setInterval(checkServerBoot,5000);   // 서버 재시작 감지 → 자동 새로고침
  // 탭이 백그라운드면 배경 이펙트(별밭/오로라/혜성) 애니메이션 정지 — GPU 낭비 방지
  // + 복귀 시 즉시 최신화(2026-07-25): 백그라운드 절전으로 밀린 화면/죽은 WS를 그 자리에서 복구
  document.addEventListener('visibilitychange',()=>{
    document.documentElement.classList.toggle('fx-off',document.hidden);
    if(!document.hidden){
      renderCards(); loadCharTable(); loadCmdHistory();
      _wsCheck();                                     // #448 낡았을 때만 재접속(멀쩡하면 건드리지 않는다)
      _wsVis();
    } else _wsVis();
  });
})();
</script>
</body></html>"""


# ─────────────────────────────────────────────────────────────────────────────
# Web routes (session auth)
# ─────────────────────────────────────────────────────────────────────────────

HTML_DASHBOARD = _tw_inline(HTML_DASHBOARD)   # Tailwind 인라인 — _tw_inline 머리 주석


import gzip as _html_gzip
_HTML_GZ: dict = {"src": None, "gz": b""}


def _server_timing(t0: float) -> str:
    """★#114 (2026-09-24 아이온2 결정)★ `Server-Timing: app;dur=<ms>` — 서버 안에서 쓴 시간. 브라우저 개발자도구
    Network → Timing 에 그대로 보여 운영에서 전후를 잴 수 있다(네트워크·화면 그리기와 가른다)."""
    return "app;dur=%.1f" % ((time.perf_counter() - t0) * 1000.0)


def _html_gz(html: str) -> bytes:
    """대시보드 HTML gzip — HTML 은 부팅 뒤 안 바뀌니 한 번만 압축(같은 문자열 객체면 재사용)."""
    if _HTML_GZ["src"] is not html:
        _HTML_GZ["gz"] = _html_gzip.compress(html.encode("utf-8"), 6)
        _HTML_GZ["src"] = html
    return _HTML_GZ["gz"]


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    _t = time.perf_counter()
    if not check_session(request):
        return RedirectResponse("/login")
    # ★no-store: 대시보드 HTML을 브라우저가 캐시해 옛 버전(옛 컬럼/JS)을 보여주던 문제 방지.
    #   배포 때마다 새 대시보드가 바로 뜨게 함(컬럼 어긋남 등 stale 렌더 방지).
    hdr = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache", "Expires": "0", "Vary": "Accept-Encoding",
    }
    # ★#114 gzip (2026-09-24 아이온2 결정)★ — 544KB(tw.css 인라인 뒤) → 약 170KB. FV 경로(_fv_json)와 같은 규칙:
    #   요청이 gzip 을 받는다고 할 때만.
    if "gzip" in (request.headers.get("accept-encoding") or "").lower():
        gz = _html_gz(HTML_DASHBOARD)
        hdr["Content-Encoding"] = "gzip"
        hdr["Server-Timing"] = _server_timing(_t)
        return Response(gz, media_type="text/html; charset=utf-8", headers=hdr)
    hdr["Server-Timing"] = _server_timing(_t)
    return HTMLResponse(HTML_DASHBOARD, headers=hdr)


@app.get("/status")
async def all_statuses(request: Request):
    _t = time.perf_counter()
    tenant = _require_session(request)
    pcs = await _build_full_state(tenant)
    return JSONResponse({"pcs": pcs, "retired": _retired_list(tenant)},
                        headers={"Server-Timing": _server_timing(_t)})    # #114


@app.get("/summary")
async def dashboard_summary(request: Request):
    """전광판 숫자 — /api/fv/snapshot 과 ★같은 함수★(_fv_build_snapshot) 로 만든다(2026-09-23,
    §A12). 「팜뷰 전광판이 대시보드랑 다르다」 는 오늘 보정(은퇴·계정없음 제외·각성전 리셋)이
    대시보드 화면 JS 에만 있었기 때문 — 서버 한 곳으로 모으고 화면은 이 값을 그대로 쓴다."""
    _t = time.perf_counter()
    tenant = _require_session(request)
    snap = await _fv_build_snapshot(tenant)
    return JSONResponse(snap["global"]["totals"], headers={"Server-Timing": _server_timing(_t)})    # #114


def _public_args(a):
    """화면용 args — `_` 로 시작하는 내부 표식(`_by`·`_note`)을 걷어낸다 (2026-09-12).
    문자열(DB 원문)이면 문자열로, dict 면 dict 로 돌려준다(모양을 안 바꾼다)."""
    was_str = isinstance(a, str)
    d = a
    if was_str:
        try:
            d = json.loads(a)
        except Exception:
            return a
    if not isinstance(d, dict):
        return a
    d = {k: v for k, v in d.items() if not str(k).startswith("_")}
    return json.dumps(d, ensure_ascii=False) if was_str else d


def _strip_cmds(cmds: list, tenant: str) -> list:
    """명령 내역을 테넌트 것만 남기고 pc_id 접두사 제거 (+ 내부 표식 제거)."""
    out = []
    for c in cmds:
        t, raw = split_ns(c.get("pc_id") or "")
        if t == tenant:
            c = dict(c)
            c["pc_id"] = raw
            c["args"] = _public_args(c.get("args"))
            out.append(c)
    return out


async def _push_cmd_history(tenant: str):
    # ★보는 사람이 없으면 만들지 않는다 (2026-09-10)★ - push_state 와 같은 이유.
    #   대시보드는 붙을 때 loadCmdHistory() 로 /commands/recent 를 직접 읽는다.
    if not manager.watching(tenant):
        _perf_count("push_cmd_history_skipped")
        return
    cmds = _strip_cmds(await get_recent_commands(20, ns_prefix=("" if tenant == "main" else tenant)), tenant)
    await manager.broadcast({"type": "cmd_history", "commands": cmds}, tenant)


LOG_READ_MAX = 3500   # 보존(database.LOG_KEEP_PER_PC 3000 + 정리 주기 199)보다 커야 ★전부★ 읽힌다

@app.get("/logs/{pc_id}")
async def pc_logs(pc_id: str, request: Request, limit: int = 2000, since: str = "", contains: str = ""):
    """limit 기본 2000(화면용). 보존분 전부를 봐야 할 때만 올린다 — 2026-09-21 사고 612
    감사에서 2000 이 상한이라 ★보존된 줄의 3분의 1을 못 봤다★(없다고 말할 근거가 안 됐다).
    ★since= 를 주면 그 뒤만(커서) — /logs_since 와 같은 모양★(2026-09-26 Railway 나가는 바이트: 감시기가 매번 2000줄)."""
    tenant = _require_session(request)
    if since:
        return JSONResponse(await _logs_since_core(tenant, since, limit, pc_ns=ns(tenant, pc_id), contains=contains))
    try:
        limit = max(1, min(int(limit), LOG_READ_MAX))
    except Exception:
        limit = 2000
    logs = await get_logs(ns(tenant, pc_id), limit=limit)
    return JSONResponse({"logs": logs})


LOGS_SINCE_MAX = 2000
LOGS_CONTAINS_MAX = 200


async def _logs_since_core(tenant: str, since: str, limit, pc_ns: "str | None" = None, contains: str = "") -> dict:
    """★since 뒤 로그를 전 PC(또는 한 PC) 한 번에 — 커서★ (2026-09-26 Railway 나가는 바이트, 아이온2 T2).
    감시기(tgwatch)가 PC 마다 /logs/{pc}(2000줄)를 1분에 60번 당기던 것을 1분에 몇 번으로.
    커서 규칙은 /api/fv/events 와 같다: 위 끝 = 지금-FV_EVENT_SETTLE_S(아직 안 닫힌 초는 다음 판),
    커밋 중인 업데이터 줄 앞까지, 잘리면 경계 초를 통째로 다음 장으로. contains 는 ★읽은 뒤★ 거른다 —
    next_since 는 거르기 전 기준이라 안 맞는 줄이 많아도 커서가 멈추지 않는다."""
    try:
        limit = max(1, min(int(str(limit).strip() or 500), LOGS_SINCE_MAX))
    except Exception:
        raise HTTPException(status_code=400, detail="limit 이 숫자가 아닙니다")
    contains = str(contains or "")
    if len(contains) > LOGS_CONTAINS_MAX:
        raise HTTPException(status_code=400, detail=f"contains 는 {LOGS_CONTAINS_MAX}자까지")
    default_since = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime(_FV_TS_FMT)
    s_since = _fv_iso(since, default_since)
    if since and _fv_iso(since) == "":
        raise HTTPException(status_code=400, detail="since 가 ISO8601 이 아닙니다 (예: 2026-09-26T05:00:00Z)")
    until = (datetime.now(timezone.utc) - timedelta(seconds=FV_EVENT_SETTLE_S)).strftime(_FV_TS_FMT)
    if _FV_INFLIGHT:
        until = min(until, min(_FV_INFLIGHT))
    _lp = _database_mod.log_pending_min()         # ★#434★ 버퍼에 있거나 저장 중인 WS 로그 줄 — 그 시각 미만까지만
    if _lp:
        until = min(until, _lp)
    if until > _FV_HORIZON_HI[0]:
        _FV_HORIZON_HI[0] = until
    nsp = "" if tenant == "main" else tenant
    rows = await _fv_logs_since(s_since, limit + 1, pc_id=pc_ns, until=until, ns_prefix=nsp)
    rows = [r for r in rows if split_ns(str(r.get("pc_id") or ""))[0] == tenant]
    truncated = len(rows) > limit
    if truncated:
        cut_at = str(rows[-1].get("created_at") or "")
        keep = [r for r in rows if str(r.get("created_at") or "") < cut_at]
        rows = keep[:limit] if keep else [r for r in rows if str(r.get("created_at") or "") == cut_at][:limit]
    next_since = str(rows[-1].get("created_at")) if rows else s_since
    out = []
    for r in rows:
        msg = str(r.get("message") or "")
        if contains and contains not in msg:
            continue
        out.append({"id": r.get("id"), "pc": split_ns(str(r.get("pc_id") or ""))[1], "level": r.get("level"),
                    "message": msg, "created_at": r.get("created_at")})
    return {"since": s_since, "next_since": next_since, "truncated": truncated, "count": len(out), "logs": out}


@app.get("/logs_since")
async def logs_since(request: Request, since: str = "", limit: str = "500", contains: str = "", pc: str = ""):
    """전 PC 로그를 since 뒤로 한 번에(커서). pc= 로 한 대만, contains= 로 글자 거르기. 세션 인증."""
    tenant = _require_session(request)
    return JSONResponse(await _logs_since_core(tenant, since, limit, pc_ns=ns(tenant, pc) if pc else None,
                                               contains=contains))


@app.post("/log/{pc_id}")
async def receive_logs(pc_id: str, request: Request):
    """매크로가 보내는 로그 배치 수신"""
    tenant = _require_api_key(request)
    # ★은퇴 가드(2026-09-22)★ — receive_report 와 같은 자리·같은 이유.
    if ns(tenant, pc_id) in RETIRED_PCS:
        _mark_retired_seen(ns(tenant, pc_id))
        return JSONResponse({"ok": True, "retired": True})
    mark_seen(ns(tenant, pc_id))   # ★어떤 요청이든 = 그 PC 프로세스가 살아있다는 증거★
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400)
    logs = data.get("logs", [])
    _saved = 0
    _dropped = max(0, len(logs) - LOG_BATCH_MAX)
    for entry in logs[:LOG_BATCH_MAX]:
        level   = str(entry.get("level", "info"))[:10]
        message = str(entry.get("message", ""))[:500]
        if message:
            await insert_log(ns(tenant, pc_id), level, message)
            _saved += 1
            # ★★로그 경로는 둘이다 — 여기도 부팅을 봐야 한다 [S2 치명]★★
            #   매크로는 WS 가 끊겨 있으면 이 HTTP 로 로그를 보낸다(report_module _flush_logs).
            #   초판은 WS 쪽에만 감지를 달아서, ★부팅 직후 WS 가 아직 안 붙은 경우★ 의
            #   [BOOT] 를 통째로 놓쳤다. 실측: 부팅 83회 중 4회가 서버에 [BOOT] 무기록.
            #   그러면 expect_restart 가 True 로 남아 ★다음번 사람의 재시작을 삼킨다★ =
            #   "껐다 켜면 순환 해제" 보장이 조용히 깨진다.
            if "[BOOT" in message:
                try:
                    _rot_note_boot(ns(tenant, pc_id), message)
                except Exception as _be:
                    print(f"[순환] 부팅 감지 실패(무시): {_be}")
            if _HOTKEY_ARM_MARK in message:        # ★사고 456-b★
                try:
                    await _rot_note_hotkey(tenant, pc_id, message)
                except Exception as _he:
                    print(f"[순환] 핫키 감지 실패(무시): {_he}")
    # ★버린 줄을 증거로 남긴다 (2026-09-11 전수조사)★
    #   초판은 `count: len(logs)` 로 ★받은 개수 전부★ 를 돌려줬다. 매크로는 post 전에
    #   버퍼를 비우고 이 값을 안 보므로 51번째부터는 ★어디에도 안 남았다★(최대 1950줄).
    #   이 경로는 WS 가 끊겼을 때만 타는 폴백이라 ★사고 구간의 로그가 여기서 잘린다.★
    if _dropped:
        try:
            await insert_log(ns(tenant, pc_id), "warn",
                             f"[서버] 로그 배치 {len(logs)}줄 중 {LOG_BATCH_MAX}줄만 저장 — {_dropped}줄 버림")
        except Exception:
            pass
    return JSONResponse({"ok": True, "count": _saved, "received": len(logs),
                         "dropped": _dropped})


@app.get("/commands/recent")
async def recent_commands(request: Request):
    tenant = _require_session(request)
    cmds = _strip_cmds(await get_recent_commands(20, ns_prefix=("" if tenant == "main" else tenant)), tenant)
    return JSONResponse({"commands": cmds})


# ══════════════════════════════════════════════════════════════════════════════
# 실시간 화면 보기 (2026-07-31 신설)
# ══════════════════════════════════════════════════════════════════════════════
# ★디스크·DB를 쓰지 않는다★ — PC별 ★최신 1프레임★만 메모리에 둔다. 프레임은 1.5초마다
# 들어오는 휘발성 데이터라 볼륨에 쌓으면 순식간에 고갈되고(버그스샷 prune을 만든 이유),
# Railway 재배포마다 어차피 사라진다. 지금 보고 있는 것만 보여주면 되는 기능이다.
#
# ★"보는 사람 없으면 매크로가 스스로 끈다"★ — 업로드 응답이 204면 매크로가 전송을 멈춘다.
# 대시보드가 프레임을 마지막으로 가져간 지 LIVE_TTL초가 지나면 아무도 안 본다고 판단한다.
# 탭을 그냥 닫아도(live_off를 못 보내도) 자동으로 멈추는 안전장치 — 함대 20대가 공인IP
# 하나를 공유하므로 '켠 줄도 모르고 계속 흐르는' 상태를 절대 만들면 안 된다.
LIVE_FRAMES: dict = {}          # {"tenant::PC-01": {"jpg": bytes, "meta": dict, "ts": float}}
# ★'보는 중' 표시는 프레임과 분리해서 둔다★ — 프레임 안에 seen을 두면 첫 프레임이 도착할 때
# seen이 아직 0이라 서버가 곧바로 204를 돌려주고 매크로가 꺼진다(= 화면이 영영 안 뜬다).
# 대시보드는 프레임이 없어도 /meta를 1초마다 두드리므로, 여기서 관심을 먼저 등록해 둔다.
LIVE_WATCH: dict = {}           # {"tenant::PC-01": 마지막 조회 epoch}
LIVE_TTL = 15.0                 # 이 시간 동안 조회가 없으면 '보는 사람 없음'
LIVE_MAX_BYTES = 512 * 1024     # 프레임 상한 — 640x360 q40이면 40KB대라 넉넉하다


def _live_touch(key: str):
    """대시보드가 이 PC를 보고 있다고 표시. 오래된 항목은 함께 청소."""
    now = time.time()
    LIVE_WATCH[key] = now
    # 메모리 누수 방지 — 아무도 안 보는 지 오래된 프레임/관심은 버린다(프로세스 메모리 dict).
    for k in [k for k, v in LIVE_WATCH.items() if now - v > 600]:
        LIVE_WATCH.pop(k, None)
        LIVE_FRAMES.pop(k, None)


@app.post("/live/{pc_id}")
async def upload_live_frame(pc_id: str, request: Request):
    """매크로 → 서버. 본문은 JPEG 원본, 메타는 X-Live-Meta 헤더(JSON).
    반환 204 = 보는 사람 없으니 그만 보내라."""
    tenant = _require_api_key(request)
    pc_id = clean_pc_id(pc_id)
    body = await request.body()
    if len(body) > LIVE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="프레임이 너무 큽니다")
    try:
        meta = json.loads(request.headers.get("X-Live-Meta") or "{}")
    except Exception:
        meta = {}
    key = ns(tenant, pc_id)
    now = time.time()
    # ★아무도 안 보는 프레임은 애초에 담지 않는다(2026-08-06 감사 major)★ — 예전엔 무조건 저장한 뒤
    #   204만 돌려줘서, 대시보드가 한 번도 조회하지 않은 pc_id는 LIVE_WATCH에 없어 청소 대상에도
    #   못 들어갔다(=영구 잔류). 매번 다른 이름으로 512KB씩 올리면 서버가 OOM으로 죽는다.
    if now - LIVE_WATCH.get(key, 0.0) > LIVE_TTL:
        LIVE_FRAMES.pop(key, None)
        return Response(status_code=204)      # 아무도 안 봄 → 매크로가 스스로 끈다
    LIVE_FRAMES[key] = {"jpg": body, "meta": meta, "ts": now}
    # 2차 안전망: 시청 중이라도 총량 상한(동시 시청은 한두 대지 수십 대가 아니다)
    if len(LIVE_FRAMES) > 40:
        for k in sorted(LIVE_FRAMES, key=lambda k: LIVE_FRAMES[k]["ts"])[:len(LIVE_FRAMES) - 40]:
            LIVE_FRAMES.pop(k, None)
    return JSONResponse({"ok": True})


@app.get("/live/{pc_id}.jpg")
async def get_live_frame(pc_id: str, request: Request):
    """대시보드 → 서버. 최신 프레임 1장. 가져갈 때마다 '보는 중' 시각을 갱신한다."""
    tenant = _require_session(request)
    key = ns(tenant, clean_pc_id(pc_id))
    _live_touch(key)
    f = LIVE_FRAMES.get(key)
    if not f:
        raise HTTPException(status_code=404, detail="아직 프레임이 없습니다")
    return Response(content=f["jpg"], media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@app.get("/live/{pc_id}/meta")
async def get_live_meta(pc_id: str, request: Request):
    """클릭 좌표 + 단계 자막 + 프레임 나이(초)."""
    tenant = _require_session(request)
    key = ns(tenant, clean_pc_id(pc_id))
    # ★프레임이 없어도 관심은 등록한다★ — 대시보드를 연 직후엔 아직 프레임이 없는데,
    #   여기서 등록해 두지 않으면 매크로의 첫 프레임이 곧바로 204를 맞고 꺼진다.
    _live_touch(key)
    f = LIVE_FRAMES.get(key)
    if not f:
        return JSONResponse({"alive": False})
    return JSONResponse({"alive": True, "age": round(time.time() - f["ts"], 1),
                         **(f.get("meta") or {})})


def _base_pc(pc_id: str) -> str:
    """멀티계정 가상 id → 물리 PC id. 'PC-20b' → 'PC-20' (접미사는 ACCT_SUFFIX)."""
    s = pc_id.strip()
    return s[:-1] if len(s) > 1 and s[-1] in ACCT_SUFFIX and s[-2].isdigit() else s


FAKE_PC_BASES = ("PC-TEST", "PC-DEMO")   # 배포 검증용 가짜 PC(deploy_to·contract_test 가 /check 에 쓰는 이름)


def _is_fake_pc(pc_id) -> bool:
    """★검증용 가짜 PC 판정 — 화면 JS isFakePc 와 글자 하나까지 같은 규칙(2026-09-23 반증)★.
    JS baseId 는 숫자 뒤가 아니어도 끝 글자가 계정 접미사면 뗀다('PC-TESTb'→'PC-TEST'). 여기서
    _base_pc(숫자 뒤만)를 쓰면 'PC-TESTb' 를 화면은 빼고 서버는 세어 「구독 모름」이 또 +1 이 된다."""
    s = str(pc_id or "").strip()
    if len(s) > 1 and s[-1] in ACCT_SUFFIX:
        s = s[:-1]
    return s.upper() in FAKE_PC_BASES


async def enrich_cmd_args(tenant: str, pc_id: str, command: str, args: dict) -> dict:
    """★배달 직전에★ 비밀·주소록을 args 에 채운다. DB 에는 저장하지 않는다.

    ★왜 '배달 직전'인가 (2026-08-16 자기 리뷰에서 잡음)★
    처음엔 insert 할 때 한 번만 채우게 짰는데, 매크로는 WS 가 끊기면 ★HTTP 폴링★으로
    같은 명령을 가져간다. 그 경로는 DB 행을 그대로 읽으므로 마스킹된 '***' 를 비번으로
    받아 로그인에 실패한다. → WS·폴링 ★두 경로 모두★ 여기를 거치게 한다.

    - parsec_id/parsec_pw : 서버 설정(대시보드 세션으로만 수정 가능)
    - peer_id             : 파섹 주소록. ★매크로는 주소록을 조회하지 않는다★
                            (매크로↔파섹 분리 — 매크로가 죽어도 주소록은 서버에 남는다)

    ★acct_tour 도 같은 대접(2026-08-17)★
    계정 순회는 내부에서 switch_launcher 를 계정 수만큼 돌린다. peer_id 를 안 채우면
    acct_tour.start() 가 "peer_id 가 없다"로 ★시작조차 안 한다★. 여기 한 줄이 린치핀.

    ★switch_account 도 같은 대접 (2026-08-18 사용자 지시)★
    "이제 계정전환하면 본컴도 바뀌게" — switch_account 는 오랫동안 ★원격컴 크롬만★
    갈아끼웠다. 이제 매크로가 본컴(파섹→런처)부터 바꾸는 통짜 경로로 승격됐는데,
    peer_id 가 없으면 본컴에 갈 주소가 없어 예전처럼 원격컴만 하고 만다.
    → 여기 목록에 넣는 것이 그 승격의 린치핀이다(switch_launcher 와 같은 이유).

    ★find_host 도 같은 대접 (2026-08-18)★
    본컴이 어느 계정으로 켜졌는지 찾는 명령. 기본은 원격컴 크롬만 훑으므로 peer_id 가
    필요 없지만, adopt=true 로 보내면 찾은 계정으로 ★정식 전환★(switch_account)까지
    이어진다. 그때 peer_id 가 없으면 본컴이 안 바뀌어 반쪽이 된다.
    """
    if command in ("acct_tour", "find_host"):
        args, _bw = _ban_check_cmd(tenant, pc_id, command, dict(args or {}))   # #276 배달 때도 정지 슬롯을 뺀다
    if command == "set_info":
        # ★★마스킹본이 info.txt 의 진짜 비번을 '***' 로 덮는다 (2026-08-20 감사)★★
        #   DB 에는 비번을 '***' 로 마스킹해 저장한다(이력 평문 방지). 그런데 WS 재접속·
        #   폴링으로 ★다시 배달★ 될 때는 그 DB 행이 그대로 나간다. 매크로의 info.txt
        #   화이트리스트는 `계정N_비번` 을 정상 키로 받으므로 ★'***' 를 진짜 비번으로 쓴다.★
        #   → 그 PC 의 비번이 파괴되고, 다음 계정전환부터 로그인이 전부 실패한다.
        #   C6 의 peer_id 3Hx42I… 사고와 ★완전히 같은 기계★ 다.
        #   되살릴 원본이 서버에 없으므로(마스킹이 목적) ★그 칸을 빼는 것★ 이 정답이다.
        #   칸이 빠지면 매크로는 그 칸만 안 바꾼다 — 파괴보다 훨씬 낫다.
        _kv = dict((args or {}).get("kv") or {})
        _drop = [k for k, v in _kv.items() if str(v) == "***"]
        for k in _drop:
            _kv.pop(k, None)
        if _drop:
            print(f"[명령] set_info 마스킹본 {len(_drop)}칸 제외(재배달) — {_drop}")
        return {**dict(args), "kv": _kv}
    # ★kill_game 추가 (2026-08-22)★ — 파섹으로 본컴 작업관리자를 열어 게임을 죽인다.
    #   peer_id 가 없으면 붙을 본컴이 없어 시작조차 못 한다(switch_launcher 와 같은 린치핀).
    if command not in ("switch_launcher", "acct_tour", "switch_account", "find_host",
                       # ★plrow_shot 추가 (2026-08-22)★ — 계정줄 템플릿 촬영도
                       #   connect_parsec 를 타므로 peer_id + 파섹 자격증명이 필요하다.
                       #   ★chrome_view 로는 못 한다★ — 파섹 로그인 화면에서 멈춘다(실측).
                       "kill_game", "plrow_shot"):
        return dict(args)
    out = dict(args)
    # ★★peer_id 는 ★무조건★ 주소록으로 덮어쓴다 (2026-08-19 실사고, PC-21)★★
    #   예전 조건은 `if not out.get("peer_id")` 였다. 그런데 DB 에 저장되는 args 는
    #   ★마스킹본("3Hx42I…")★ 이고 그건 truthy 라 ★덮어쓰지 않고 그대로 배달됐다.★
    #   그래서 두 번째 배달부터 매크로가 ★7자짜리 peer_id★ 로 파섹 [Join] 을 눌렀고,
    #   아무 데도 안 붙어 "런처가 안 보인다"로만 보였다(원인이 두 단계 뒤에 나타남).
    #   PC-21 계정3 전환이 이걸로 실패했다 — 첫 시도 27자 OK, 재시도 7자 FAIL.
    #   parsec_pw 는 원래도 무조건 덮어쓰고 있었다. peer_id 만 조건부였던 게 구멍.
    #   → 주소록에 값이 있으면 항상 그걸 쓴다. 없을 때만 들어온 값을 남긴다.
    pmap = await _get_parsec_map(tenant)
    base = _base_pc(pc_id)
    num = "".join(ch for ch in base if ch.isdigit()).lstrip("0") or base
    _pid = pmap.get(num) or pmap.get(base) or ""
    if _pid:
        out["peer_id"] = _pid
    elif "…" in str(out.get("peer_id") or ""):
        out["peer_id"] = ""          # 주소록에 없는데 마스킹본뿐이면 빈 값이 낫다
                                     # (매크로가 "peer_id 없음"으로 멈춘다 — 오접속보다 안전)
    for key in ("parsec_id", "parsec_pw"):
        v = (await get_setting(ns(tenant, key))) or ""
        if v:
            out[key] = v
    return out


# ★★브로드캐스트 'all' 은 A7 위반 규모다 (2026-08-20 감사)★★
#   get_pending_command(..., all_key=ns(tenant,"all")) 이 설계상 브로드캐스트를 지원해서,
#   POST /command/all 한 번이면 ★폴링 창에 걸린 PC 전부★ 가 그 명령을 실행한다.
#   몇 대가 실행할지가 ack 레이스로 결정된다 = 되돌릴 수도 셀 수도 없다.
#   대시보드 JS 에는 이걸 부르는 코드가 없다(전수 확인) — 즉 잃을 기능이 0 이다.
#   막을 수단이 있는데 안 막으면 '말로 남긴 규칙' 이 되고, 그건 전부 다시 깨졌다(§A6).
_BROADCAST_IDS = {"all", "ALL", "All", "*"}



# ══════════════════════════════════════════════════════════════════════════
# ★★명령 주입의 ★몸통 하나★ (2026-09-08 추출)★★
#   순환 무장/해제 · 비밀 마스킹 · enrich · WS 즉시전달 · 이력 브로드캐스트가
#   전부 여기 있다. 예전엔 `POST /command/{pc_id}` 라우트 ★안에★ 있었는데,
#   FarmView 연동 API(`POST /api/fv/command`)가 같은 일을 해야 해서 ★옮겼다.★
#   ★복붙하지 않는다★ — 규칙이 둘로 갈리면 한쪽만 고쳐지고 다른 쪽으로 샌다(§A12·§A8-5).
#   ★옮기기만 했다★ — 경로·인증·A7 브로드캐스트 가드·응답 모양은 그대로다.
#   호출부는 ★인증과 A7 가드를 먼저★ 통과시킨 뒤 이 함수를 부른다.
# ══════════════════════════════════════════════════════════════════════════
def _ver_tuple(v) -> tuple | None:
    """'1.1.1013' → (1, 1, 1013). ★숫자로 비교★(문자열이면 '1.1.999' > '1.1.1013'). 못 읽으면 None."""
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(x) for x in nums) if nums else None


def _ver_at_least(v, minv) -> bool:
    a, b = _ver_tuple(v), _ver_tuple(minv)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) >= b + (0,) * (n - len(b))


def _parse_pin_reset_min_ver() -> str | None:
    """★정본은 화면 JS 의 `const PIN_RESET_MIN_VER = '…';` 한 줄★ — 두 곳에 적으면 어긋난다. 못 읽으면 None(=전부 거부)."""
    m = re.search(r"const PIN_RESET_MIN_VER = '([0-9][0-9.]*)';", HTML_DASHBOARD)
    return m.group(1) if m else None


# ★pin_reset 버전 문 (2026-09-26 아이온2 HIGH)★ — 함대 1.1.1012(lc a701b11)엔 처리기가 없다: _by=human 명령이라 워커가
#   바쁘면 cmd_cancel + _stop_sessions 로 ★구하려던 전환을 끊고★, 모르는 명령 갈래에서 알람+버그스샷. 함대는 스스로 안 올라간다.
#   → 화면이 버튼을 숨기고, ★서버도 409★(팜뷰·curl·옛 탭이 화면을 우회해도).
_PIN_RESET_MIN_VER = _parse_pin_reset_min_ver()


async def _pc_macro_version(tenant: str, pc_id: str) -> str:
    """그 ★물리 PC★ 의 지금 매크로 버전 — exe 는 PC 당 하나(카드 2차 패스와 같은 뜻): 같은 base 카드 중 보고가 가장 최근인 것."""
    base = _base_pc(ns(tenant, pc_id))
    rows = [r for r in await get_all_statuses() if _base_pc(str(r.get("pc_id") or "")) == base]   # pc_status 키는 ns() 한 값
    rows = [r for r in rows if r.get("macro_version")]
    if not rows:
        return ""
    # 같은 초에 두 카드가 보고했으면(동률) 높은 판 — exe 는 PC 당 하나라 둘 중 새 판이 지금 도는 것이다
    return str(max(rows, key=lambda r: (str(r.get("_updated_at") or ""), _ver_tuple(r.get("macro_version")) or ()))
               .get("macro_version") or "")


async def _pin_reset_ok(tenant: str, pc_id: str) -> tuple:
    """(되나, 설명용 버전). ★둘 다★ 문턱 이상이어야 한다 — ① 그 물리 PC 의 가장 최근 보고(지금 도는 exe)
    ② 받는 카드 id 자신의 보고(있으면) — 한 PC 에 옛 매크로가 옛 카드 id 로 아직 폴링하는 경우(외부 기동·이중 실행, 반증 2차 #2).
    문턱을 못 읽으면 거부(닫힌 채로)."""
    newest = await _pc_macro_version(tenant, pc_id)
    own = str(((await get_status(ns(tenant, pc_id))) or {}).get("macro_version") or "")
    if not _PIN_RESET_MIN_VER or not _ver_at_least(newest, _PIN_RESET_MIN_VER):
        return False, newest
    if own and not _ver_at_least(own, _PIN_RESET_MIN_VER):
        return False, own
    return True, newest


async def _drop_stale_pin_reset(tenant: str, pc_id: str, cmd) -> bool:
    """★배달 때 다시 본다★(반증 2차 #1) — 큐에 넣을 땐 새 판이었는데 재시작·롤백(deploy_to --ver)으로 옛 판이 받아 가면
    도는 작업을 끊고 알람을 낸다. 문을 못 넘으면 그 명령을 취소하고 True(배달하지 말 것)."""
    if not cmd or cmd.get("command") != "pin_reset":
        return False
    ok_, ver = await _pin_reset_ok(tenant, pc_id)
    if ok_:
        return False
    try:
        await cancel_command(int(cmd["id"]))
    except Exception as e:
        print(f"[pin_reset] 배달 전 취소 실패 {pc_id} #{cmd.get('id')}: {e}")
    _why = f"[명령] #{cmd.get('id')} pin_reset 배달 안 함(취소) — 매크로 v{ver or '?'} < v{_PIN_RESET_MIN_VER} (넣은 뒤 옛 판으로 바뀜)"
    print(f"[pin_reset] {ns(tenant, pc_id)} {_why}")
    try:                            # ★사유는 그 PC 로그에★ — 매크로가 돌려보낸 취소(ack cancelled)와 같은 자리(명령 표엔 사유 칸이 없다)
        await insert_log(ns(tenant, pc_id), "warning", _why)
    except Exception as e:
        print(f"[pin_reset] 사유 기록 실패(무시): {e}")
    return True


async def _drop_banned_cmd(tenant: str, pc_id: str, cmd) -> bool:
    """★#276 배달 때 다시 본다★ — 정지 등록 ★전에★ 큐에 들어간 전환(폴링·WS 재접속으로 나중에 배달)이 정지 슬롯으로
    가면 취소하고 True(배달하지 말 것). 사유는 그 PC 로그에(pin_reset 배달 문과 같은 자리). 규칙은 _ban_check_cmd 한 곳."""
    if not cmd:
        return False
    _a, why = _ban_check_cmd(tenant, pc_id, str(cmd.get("command") or ""), dict(cmd.get("args") or {}))
    if not why:
        return False
    try:
        await cancel_command(int(cmd["id"]))
    except Exception as e:
        print(f"[정지] 배달 전 취소 실패 {pc_id} #{cmd.get('id')}: {e}")
    _why = f"[명령] #{cmd.get('id')} {cmd.get('command')} 배달 안 함(취소) — {why}"
    print(f"[정지] {ns(tenant, pc_id)} {_why}")
    try:
        await insert_log(ns(tenant, pc_id), "warning", _why)
    except Exception as e:
        print(f"[정지] 사유 기록 실패(무시): {e}")
    return True


async def _drop_undeliverable(tenant: str, pc_id: str, cmd) -> bool:
    """배달 문 두 개(pin_reset 버전 · #276 정지 슬롯) — 폴링·WS 재접속 두 길이 같은 함수를 부른다."""
    return (await _drop_stale_pin_reset(tenant, pc_id, cmd)) or (await _drop_banned_cmd(tenant, pc_id, cmd))


async def _dispatch_macro_command(tenant: str, pc_id: str,
                                  command: str, args: dict) -> dict:
    """명령을 큐에 넣고 매크로에 전달한다. 응답 dict(ok/id/ws/무장결과)를 돌려준다."""
    args = dict(args or {})
    nspc = ns(tenant, pc_id)
    _rot_result: dict = {}          # ▶시작이면 무장 결과를 응답에 실어 화면에 알린다
    args, _ban_why = _ban_check_cmd(tenant, pc_id, command, args)   # #276 정지 계정으로는 안 간다
    if _ban_why:
        print(f"[정지] {pc_id} ▶ {command} 거부: {_ban_why}")
        raise HTTPException(status_code=409, detail=_ban_why)
    if command == "pin_reset":      # ★버전 문★ — 옛 매크로는 도는 작업을 끊고 알람을 낸다(위 _PIN_RESET_MIN_VER 주석)
        _ok, _mv = await _pin_reset_ok(tenant, pc_id)
        if not _ok:
            raise HTTPException(status_code=409, detail=(
                f"{pc_id} 매크로 v{_mv or '?'} — PIN 막힘 풀기는 v{_PIN_RESET_MIN_VER or '?'} 이상에서만 됩니다"
                " (옛 매크로는 이 명령을 몰라 도는 작업을 끊습니다). 매크로를 먼저 업데이트하십시오"))

    # ★비밀은 서버가 끼워넣는다 (2026-08-16, switch_launcher)★
    #   대시보드는 비번을 ★모른다★ — 브라우저에도, 명령 DB 행에도, 명령 이력 화면에도
    #   안 남는다. 매크로로 나가는 그 순간에만 args 에 실린다.
    #   ★매크로 API 키 경유로 만들면 안 되는 이유★: 그 키는 공개 exe·공개 저장소에 각인돼
    #   있어(구조적) 누구나 꺼낼 수 있다. 여기는 대시보드 세션 전용 경로라 그게 막힌다.
    #   peer_id 도 같은 원리로 서버가 채운다 — 매크로는 파섹 주소록을 조회하지 않는다
    #   (매크로↔파섹 분리 원칙: 매크로가 죽어도 주소록은 서버에 남는다).
    send_args = await enrich_cmd_args(tenant, pc_id, command, args)
    # ══════════════════════════════════════════════════════════════════════
    # ★★사고 523 — ★사람이 보낸 것★ 이라고 매크로에 말해준다 (2026-09-09)★★
    #   ★주인님★ 「사냥시작을 시켯는데 왜 자꾸 계정전환하려고… ★사냥시작
    #              오버라이드가 안되는거야?★」  (그 전 지시: 2026-09-08
    #              「내가 명령을 시키면 그냥 idle 상태로 만들거나 ★오버라이드 해★」)
    #
    #   ★왜 표식이 필요한가★ 매크로는 「이전 명령 처리 중」이면 새 명령을 거부한다
    #   (loot.py 사고 489). 그 규칙은 ★순환 엔진이 스스로 보내는 명령★ 에는 옳다 —
    #   그때 끼어들면 두 워커가 같은 화면을 만진다(§A11). 그런데 ★사람이 누른 것★
    #   까지 같이 거부해서, 주인님이 ▶시작을 눌러도 아무 일이 안 났다
    #   (PC-16 14:36:02·14:36:03 실측 — 두 번 다 거부).
    #
    #   ★여기가 사람 경로다★ — `_rot_send`(순환 엔진)는 이 함수를 안 거치고
    #   `send_command_to_macro` 를 직접 부른다. 그래서 여기 오는 것은
    #   대시보드 · FV API · ops 도구 = ★전부 사람이 시킨 것★ 이다.
    #
    #   ★send_args 에만 단다★ — DB·명령 이력에 남는 `args` 는 안 건드린다(화면 잡음 방지).
    # ══════════════════════════════════════════════════════════════════════
    send_args = {**send_args, "_by": "human"}
    # ★★DB 에도 남긴다 (2026-09-12 전수조사 C1)★★
    #   초판은 「화면 잡음 방지」로 send_args 에만 달았다. 그런데 ★재배달 두 경로★
    #   (HTTP 폴링·WS 재접속)는 DB 행을 읽어 enrich 를 태우므로 표식이 없었다 →
    #   매크로가 「이전 명령 처리 중」으로 거부 = 사고 523 수정이 ★WS 가 그 순간 붙어
    #   있을 때만★ 작동했다. PC-21 peer_id 사고(첫 배달만 맞고 재배달이 틀림)와 같은 기계다.
    #   화면 잡음은 `_strip_cmds` 가 `_` 로 시작하는 키를 걷어내 막는다.
    args = {**args, "_by": "human"}
    if command in IDVERIFY_CLEAR_CMDS:
        await _idv_hold_clear(tenant, pc_id, command)       # 사고 667 — 사람 ▶시작·전환이 보류를 푼다
    if command == "set_info":
        # ★계정 비번을 이력에 남기지 않는다 (2026-08-17)★
        #   set_info 는 info.txt 의 계정 칸(아이디·비번·PIN…)을 채우는 명령이라
        #   args 를 그대로 저장하면 ★21대치 비밀번호가 명령 이력에 평문으로 쌓인다.★
        #   매크로로 나가는 send_args 는 원본 그대로, DB·화면에는 마스킹본만.
        _kv = (args.get("kv") or {})
        args = {"kv": {k: ("***" if ("비번" in k or "PIN" in k) else v)
                       for k, v in _kv.items()},
                "_note": f"{len(_kv)}칸", "_by": "human"}
    elif command in ("switch_launcher", "acct_tour", "switch_account", "find_host"):
        # DB·이력에는 ★마스킹된 것만★ 남긴다 (아래 enrich 가 배달 때마다 다시 채운다)
        args = {**args, "peer_id": (send_args.get("peer_id") or "")[:6] + "…",
                "parsec_pw": "***" if send_args.get("parsec_pw") else ""}

    # ★★계정 자동순환 무장/해제 (2026-08-20 사용자 지시)★★
    #   "이게 플켯다고 하는게 아니라 ★시작을 눌러줫을때만★ 그작업을 하면되고"
    #   → 방아쇠는 ★부팅이 아니라 이 ▶시작 명령★ 이다. 정지/종료는 사람의 뜻이므로 해제.
    #   순환 엔진이 스스로 보내는 start 는 _rot_send 를 쓰므로 여기를 안 거친다
    #   (그쪽은 이미 무장 상태를 들고 있다 — 이중 무장/덮어쓰기 없음).
    try:
        if command == "start" and bool((args or {}).get("rotate")):
            # ★★start 에 queue 를 실으면 ★full 순환★ 이다 (2026-08-28 주인님 지시)★★
            #   "각 계정의 할일들을 다하고 캐릭터들도 다하고 그냥 다음계정으로 넘어가서 또"
            #   → 한 계정에서 ★사냥 완주 → 실은 작업 전부 → 정보수집★ 을 하고 넘어간다.
            #   queue 가 없으면 예전 그대로(사냥만 도는 완주 순환)라 되돌림이 없다.
            _fq = [str(x) for x in ((args or {}).get("queue") or [])
                   if str(x) in ROT_TASKS]
            _ok, _why = await _rot_arm(tenant, pc_id, queue=_fq, full=bool(_fq),
                                       need_card=True)   # ★B-ROT8★
            await _rot_save(force=True)
            _rot_result = {"armed": _ok, "why": _why, "queue": _fq}
            if not _ok:
                print(f"[순환] {pc_id} 무장 거부: {_why}")
        elif command in ROT_TASKS and bool((args or {}).get("rotate")):
            # ★전 계정 순환 작업 (2026-08-23)★ 상단 [🔁 전 계정 순환] 버튼만 rotate 를 싣는다.
            #   카드 우클릭·[🎯 선택 카드만] 은 rotate 가 없으므로 예전처럼 한 번만 하고 끝난다.
            # ★작업 큐 (2026-08-25)★ — args.queue 에 뒤이어 할 작업들을 실으면
            #   이 작업이 전 계정을 다 돌고 나서 큐의 다음 작업으로 이어간다.
            #   [⚡ 노는 PC 자동진행] 버튼이 일일던전 → 회랑 → 악몽 을 이렇게 보낸다.
            _q = [str(x) for x in ((args or {}).get("queue") or [])
                  if str(x) in ROT_TASKS]
            _ok, _why = await _rot_arm(tenant, pc_id, task=command, queue=_q,
                                       need_card=True)   # ★B-ROT8★
            await _rot_save(force=True)
            _rot_result = {"armed": _ok, "why": _why, "queue": _q}
            if not _ok:
                print(f"[순환] {pc_id} 작업순환({command}) 무장 거부: {_why}")
        elif command in ("update", "update_only", "restart"):
            # ══════════════════════════════════════════════════════
            # ★★업데이트/재시작은 '사람이 껐다 켠 것' 이 아니다 (2026-08-23)★★
            #
            # ★실사고★ 주인님이 v1.1.644 전 함대 업데이트를 누르자 순환이 통째로 풀렸다.
            #   디스크에는 14대가 무장돼 있는데 서버 메모리 _ROT 에는 1대만 남았다.
            #   주인님: "위쪽 메뉴로 시작 눌럿는데 순환이 안떠있는데 괜찮은거지?"
            #
            # ★왜 풀렸나★ update 는 updater 에서 stop_macro() → start_macro() 다.
            #   즉 ★새 부팅★ 이고 매크로가 새 부팅 지문 [BOOT#uuid] 을 보낸다.
            #   _rot_note_boot 은 그걸 "사람이 껐다 켬" 으로 읽고 순환을 해제한다.
            #   그 판정 자체는 옳다 — 사람이 끈 건 존중해야 한다. 다만
            #   ★업데이트는 사람이 '끈' 게 아니라 '올린' 것★ 이고, 순환은 유지돼야 한다.
            #
            # ★고치는 법은 이미 있었다★ — 순환 엔진이 자기 재시작을 예고할 때 쓰는
            #   expect_restart 를 여기서도 세워둔다. 그러면 뒤이어 오는 부팅 지문을
            #   "예상된 재시작" 으로 소비하고 순환을 유지한다.
            #   ★기한을 둔다★ — 기한 없이 세우면 며칠 뒤 사람이 껐다 켠 것까지 삼킨다
            #   (그게 바로 8375 줄 주석이 경고하는 그 함정이다). 업데이트는 다운로드+
            #   재기동까지 넉넉잡아 5분이면 끝난다.
            # ══════════════════════════════════════════════════════
            try:
                _rk = ns(tenant, _base_pc(pc_id))
                _rs = _ROT.get(_rk)
                if _rs:
                    _rs["expect_restart"] = True
                    _rs["expect_until"] = _rot_now() + 300.0    # 5분
                    await _rot_save(force=True)
                    print(f"[순환] {_rk} {command} — 재시작 예고(5분) → 순환 유지")
            except Exception as _ue:
                print(f"[순환] {command} 재시작 예고 실패(무시): {_ue}")
        elif command in ("stop", "exit"):
            if _rot_disarm(tenant, pc_id, f"사람이 {command}"):
                await _rot_save(force=True)
                await _rot_say(tenant, pc_id, f"{command} 명령으로 순환을 해제했습니다")
    except Exception as _re:
        # ★거부와 같은 창구로 내보낸다 (2026-09-11 전수조사)★
        #   초판은 print 만 해서 `_rot_result` 가 `{}` 로 남았다. 그러면 응답에
        #   `armed` 키가 ★아예 없고★ 대시보드는 `armed === false` 만 보므로 통과한다.
        #   즉 ★가장 나쁜 경우가 가장 조용했다.★
        print(f"[순환] 무장/해제 실패: {_re}")
        _rot_result = {"armed": False, "why": f"서버 오류: {_re.__class__.__name__}: {_re}"}

    cmd_id = await insert_command(nspc, command, args)
    # 매크로 WS 연결되어 있으면 즉시 전달
    ws_sent = await send_command_to_macro(nspc, command, send_args, cmd_id)
    # 브로드캐스트 (명령 내역 갱신용)
    await _push_cmd_history(tenant)
    return {"ok": True, "id": cmd_id, "ws": ws_sent, **_rot_result}


@app.post("/command/{pc_id}")
async def send_command(pc_id: str, request: Request):
    # ★명령 '주입'은 대시보드 세션 전용(2026-07-27 보안감사 critical).
    #   기존엔 API 키로도 주입이 가능했는데, API 키는 배포되는 exe·공개 소스에 각인될 수밖에
    #   없어(구조적) 유출을 전제해야 한다. 실제로 공개 저장소에 평문 노출돼 있었고,
    #   그 키 하나로 로그인 없이 함대 전체에 시작/정지/판매 명령을 넣을 수 있었다.
    #   매크로·업데이터는 명령을 '폴링(GET)'하고 'ack'만 하므로 이 변경에 기능 손실이 없다.★
    tenant = _require_session(request)
    # ★브로드캐스트 차단 [A7]★ — 위 _BROADCAST_IDS 주석 참조.
    #   막다가 잃는 기능이 0 이라(대시보드에 호출부 없음) 그냥 거부한다.
    if str(pc_id).strip() in _BROADCAST_IDS:
        raise HTTPException(
            status_code=400,
            detail="브로드캐스트 명령은 막혀 있습니다(A7) — PC 를 하나씩 지정하십시오")
    body = await request.json()
    command = body.get("command")
    if not command:
        raise HTTPException(status_code=400, detail="command 필드 필요")
    # ★은퇴 가드(2026-09-22)★ — 은퇴 id 에는 사람 명령도 안 들어간다. ★단 빠져나오는
    #   명령(_RETIRED_ESCAPE_CMDS)은 예외★ — 안 그러면 은퇴 계정으로 켜진 걸 화면에서
    #   봐도 그 계정에서 못 나온다.
    if ns(tenant, pc_id) in RETIRED_PCS and command not in _RETIRED_ESCAPE_CMDS:
        raise HTTPException(status_code=410, detail="은퇴한 PC 입니다")
    # ★몸통은 _dispatch_macro_command 로 옮겼다 (2026-09-08)★ — FarmView API 와
    #   ★같은 코드★ 를 쓰게 하려는 것. 여기서 하는 일은 인증·A7 가드·본문 파싱뿐이다.
    return JSONResponse(await _dispatch_macro_command(tenant, pc_id, command,
                                                      body.get('args', {})))


@app.delete("/status/{pc_id}")
async def remove_pc(pc_id: str, request: Request):
    tenant = _require_session(request)
    await delete_pc_all_data(ns(tenant, pc_id))
    _PC_CLOCK.pop(ns(tenant, pc_id), None)      # 시계 표본 캐시도(표는 delete_pc_all_data 가 지운다)
    await push_state(tenant)
    return JSONResponse({"ok": True})


@app.get("/admin/pc_dump/{pc_id}")
async def admin_pc_dump(pc_id: str, request: Request):
    """카드 삭제(DELETE /status/{pc_id}) 전 백업용 — 읽기 전용, 쓰기 없음(2026-09-22).
    remove_pc 가 지우는 7개 표 + 안 지우는 nightmare_progress·slot_filters 까지 그대로 준다."""
    tenant = _require_session(request)
    return JSONResponse(await get_pc_dump(ns(tenant, pc_id)))


# ★계정 정보 비우기 (2026-12-02 주인님 「2 10 11 12 다 비워둬 — 새 계정 넣을 거니까」)★ — PC 행·명령 이력·업데이터·로그는 그대로, ★계정에 묶인 값만★.
#   비밀번호는 서버에 없다. info.txt 는 건드리지 않는다(프로그램 방 몫). 되돌릴 수 없으니 ★본문 {"confirm": "<물리 PC>"} 가 없으면 400★ — 백업은 부르는 쪽(ops/pc_backup.py).
ACCT_STATUS_KEYS = ("acct_emails", "acct_id", "acct_ids", "acct_names", "acct_nick", "acct_num", "acct_phones", "acct_platforms",
                    "acct_server", "acct_servers", "acct_total", "character", "chars", "class", "daily_progress", "dungeon_done_at",
                    "efficiency", "hunt_progress", "kina", "kina_rate", "map", "map_name", "server", "slot", "slot_filters", "slot_uptime",
                    "tour", "tour_seq", "wait_slot")


def _blank_like(v):
    if isinstance(v, bool):
        return False
    if isinstance(v, (int, float)):
        return 0
    if isinstance(v, str):
        return ""
    if isinstance(v, list):
        return []
    if isinstance(v, dict):
        return {}
    return None


@app.post("/admin/clear_acct_info/{pc_id}")
async def admin_clear_acct_info(pc_id: str, request: Request):
    tenant = _require_session(request)
    base = _base_pc(clean_pc_id(pc_id))
    if not re.fullmatch(r"PC-\d{2,}", base or ""):
        raise HTTPException(status_code=400, detail="물리 PC id (예: PC-02) 가 필요합니다")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict) or body.get("confirm") != base:
        raise HTTPException(status_code=400, detail='되돌릴 수 없음 — 본문 {"confirm": "%s"} 필요(백업 먼저)' % base)
    cards = [base + ("" if n == 1 else ACCT_LABELS[n - 1]) for n in range(1, MAX_ACCT + 1)]
    nscards = [ns(tenant, c) for c in cards]
    rows = await clear_acct_rows(nscards)
    blanked = []
    for c in nscards:
        st = await get_status(c)
        if not isinstance(st, dict):
            continue
        for k in ACCT_STATUS_KEYS:
            if k in st:
                st[k] = _blank_like(st[k])
        await upsert_status(c, st)
        blanked.append(c.split(NS_SEP)[-1])
    nsb = ns(tenant, base)
    abyss = ABYSS_ACC.pop(nsb, None) is not None
    corr = CORRIDOR_PROG.pop(nsb, None) is not None
    if abyss:
        await _abyss_persist()
    if corr:
        await _corridor_persist()
    await push_state(tenant)
    print("[계정비우기] %s 행=%s 상태칸=%s 어비스=%s 회랑=%s" % (nsb, rows, blanked, abyss, corr))
    return JSONResponse({"ok": True, "pc": base, "deleted_rows": rows, "status_blanked": blanked, "abyss_acc": abyss, "corridor": corr})


@app.get("/admin/retire")
async def admin_retire_list(request: Request):
    """이 테넌트의 은퇴 PC 목록(검증용, 2026-09-22)."""
    tenant = _require_session(request)
    return JSONResponse({"retired": _retired_list(tenant)})


@app.post("/admin/retire/{pc_id}")
async def admin_retire_pc(pc_id: str, request: Request):
    """카드 삭제 + 은퇴 등록을 한 번에(2026-09-22) — delete_pc_all_data 로 7개 표를 지우고
    RETIRED_PCS 에 넣어 그 뒤로 오는 /report·/log·/char_info·WS status·/command 를 조용히 막는다.
    ★백업은 미리★(ops/pc_backup.py) — 여기선 안 만든다."""
    tenant = _require_session(request)
    nspc = ns(tenant, pc_id)
    await delete_pc_all_data(nspc, purge_all=True)   # ★B-DB9★ 은퇴는 영구 — 슬롯 필터·악몽 진행까지
    _PC_CLOCK.pop(nspc, None)
    RETIRED_PCS.add(nspc)
    await set_setting("retired_pcs", ",".join(sorted(RETIRED_PCS)))
    await push_state(tenant)
    print(f"[은퇴] {nspc} 등록")
    return JSONResponse({"ok": True, "retired": True, "pc_id": pc_id})


@app.delete("/admin/retire/{pc_id}")
async def admin_unretire_pc(pc_id: str, request: Request):
    """은퇴 해제 — ★데이터는 안 돌아온다★(삭제된 7개 표는 그대로 빈 채). 그 뒤 보고부터 다시 쌓인다."""
    tenant = _require_session(request)
    nspc = ns(tenant, pc_id)
    RETIRED_PCS.discard(nspc)
    await set_setting("retired_pcs", ",".join(sorted(RETIRED_PCS)))
    print(f"[은퇴] {nspc} 해제")
    return JSONResponse({"ok": True, "retired": False, "pc_id": pc_id})


@app.get("/admin/no_account")
async def admin_no_account_list(request: Request):
    """이 테넌트의 「계정 없음」 강제 목록(검증용, 2026-09-22)."""
    tenant = _require_session(request)
    return JSONResponse({"no_account": _no_account_list(tenant)})


@app.post("/admin/no_account/{pc_id}")
async def admin_set_no_account(pc_id: str, request: Request):
    """컴퓨터·업데이터는 살려두고 계정 칸만 강제로 비운다(은퇴와 다름, 2026-09-22).
    ★_build_full_state_inner 가 읽을 때마다 덮어쓴다★ — 매크로가 계속 살아 보고해도 안 풀린다."""
    tenant = _require_session(request)
    nspc = ns(tenant, pc_id)
    NO_ACCOUNT_PCS.add(nspc)
    await set_setting("no_account_pcs", ",".join(sorted(NO_ACCOUNT_PCS)))
    await push_state(tenant)
    print(f"[계정없음] {nspc} 등록")
    return JSONResponse({"ok": True, "no_account": True, "pc_id": pc_id})


@app.delete("/admin/no_account/{pc_id}")
async def admin_unset_no_account(pc_id: str, request: Request):
    """계정 없음 해제 — 다음 실제 보고부터 원래 상태가 다시 보인다."""
    tenant = _require_session(request)
    nspc = ns(tenant, pc_id)
    NO_ACCOUNT_PCS.discard(nspc)
    await set_setting("no_account_pcs", ",".join(sorted(NO_ACCOUNT_PCS)))
    await push_state(tenant)
    print(f"[계정없음] {nspc} 해제")
    return JSONResponse({"ok": True, "no_account": False, "pc_id": pc_id})


@app.get("/banned_accts/{pc_id}")
async def banned_for_pc(pc_id: str, request: Request):
    """#276 매크로가 묻는 곳 — 이 PC 의 정지 슬롯. 매크로(X-Api-Key)·세션 둘 다.
    {"pc": base, "slots": [1,3], "labels": ["a","c"], "label": "정지(OUT)"} — 전환·순회 전에 이 슬롯이면 skip."""
    tenant = check_api_key(request) or check_session(request)
    if not tenant:
        raise HTTPException(status_code=401)
    base = _base_pc(clean_pc_id(pc_id))
    if not _BANNED_LOADED[0]:
        await _banned_restore()         # 부팅 때 실패했으면 한 번 더(DB 한 줄)
    if not _BANNED_LOADED[0]:
        # ★빈 목록을 주지 않는다★ — 「정지 없음」으로 읽히면 매크로가 캐시를 버린다
        return JSONResponse({"pc": base, "loaded": False, "slots": None, "labels": None, "label": BANNED_LABEL})
    sl = _banned_slots(tenant, base)
    return JSONResponse({"pc": base, "loaded": True, "slots": sl, "labels": [ACCT_LABELS[n - 1] for n in sl],
                         "label": BANNED_LABEL})


FLEET_STUTTER_WINDOW_S = 180     # #453 «최근 보고» 창 — 매크로 하트비트 30초의 여유


def _fleet_stutter_core(tenant: str, pc: str) -> dict:
    """★#453 (사고 678)★ 함대 렉 집계 — 메모리 상태(_ST_MEM, 보고마다 갱신되는 뜨거운 캐시)만 훑는다(DB 없음).
    reporting = 최근 FLEET_STUTTER_WINDOW_S 안에 /status 가 온 ★물리 PC★(baseId — b/c/d 카드는 한 대).
    bad_others = 그 PC 중 ★나(pc 의 baseId)를 뺀★ 최신 보고의 stutter.bad 가 true 인 수.
    모르는 pc·자료 없음 → 0/0 (매크로는 reporting==0 을 «함대 상태 모름 = 안 건드린다» 로 읽는다 — 건강한 척 채우지 않는다)."""
    me = _base_pc(clean_pc_id(pc or ""))
    newest: dict = {}                   # base → (수신 나이 초, data json)
    known = False
    for key, m in list(_database_mod._ST_MEM.items()):
        t, raw = split_ns(key)
        if t != tenant:
            continue
        base = _base_pc(raw)
        if base.upper().startswith(FAKE_PC_BASES):
            continue
        if base == me:
            known = True
        age = _age_s(m.get("at"))
        if age is None or age > FLEET_STUTTER_WINDOW_S:
            continue
        cur = newest.get(base)
        if cur is None or age < cur[0]:
            newest[base] = (age, m.get("data"))
    if not me or not known or not newest:
        return {"bad_others": 0, "reporting": 0}
    bad = 0
    for base, (_age, raw) in newest.items():
        if base == me:
            continue
        try:
            st = (json.loads(raw) or {}).get("stutter")
        except Exception:
            continue
        if isinstance(st, dict) and st.get("bad") is True:
            bad += 1
    return {"bad_others": bad, "reporting": len(newest)}


@app.get("/fleet/stutter")
async def fleet_stutter(request: Request, pc: str = ""):
    """#453 매크로(X-Api-Key)가 약 분당 한 번 묻는다 — 읽기 전용 · 메모리만. 계약: CONTRACTS_대시보드.md §18."""
    tenant = _require_api_key(request)
    return JSONResponse(_fleet_stutter_core(tenant, pc), headers={"Cache-Control": "no-store"})


@app.get("/admin/rot_excluded")
async def admin_rot_excl_list(request: Request):
    """#460 순환 영구 제외 목록(물리 PC)."""
    tenant = _require_session(request)
    return JSONResponse({"excluded": sorted(r for k in ROT_EXCLUDED for t, r in [split_ns(k)] if t == tenant)})


@app.post("/admin/rot_excluded")
async def admin_rot_excl_add(request: Request):
    """#460 body {"pcs": ["PC-05", ...]} — 제외에 더한다(이미 무장된 건 엔진이 다음 틱에 푼다)."""
    tenant = _require_session(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    raw = body.get("pcs") if isinstance(body, dict) else None
    ids = [_base_pc(clean_pc_id(x)) for x in raw] if isinstance(raw, list) and raw and len(raw) <= 50 else []
    if not ids or any(not re.fullmatch(r"PC-\d{2,}", i) for i in ids):
        raise HTTPException(status_code=400, detail='{"pcs": ["PC-05", ...]} 가 필요합니다')
    if not _ROT_EXCL_LOADED[0] and not await _rot_excl_restore():
        raise HTTPException(status_code=503, detail="제외 목록을 못 읽었습니다 — 덮어쓰면 저장본이 지워집니다")
    ROT_EXCLUDED.update(ns(tenant, i) for i in ids)
    await set_setting("rot_excluded", ",".join(sorted(ROT_EXCLUDED)))
    return JSONResponse({"ok": True, "excluded": sorted(r for k in ROT_EXCLUDED for t, r in [split_ns(k)] if t == tenant)})


@app.delete("/admin/rot_excluded/{pc_id}")
async def admin_rot_excl_del(pc_id: str, request: Request):
    """#460 제외 해제(푸는 손잡이, 세션=주인님). 해제해도 자동 무장은 안 된다 — 다시 ▶시작."""
    tenant = _require_session(request)
    if not _ROT_EXCL_LOADED[0] and not await _rot_excl_restore():
        raise HTTPException(status_code=503, detail="제외 목록을 못 읽었습니다")
    ROT_EXCLUDED.discard(ns(tenant, _base_pc(clean_pc_id(pc_id))))
    await set_setting("rot_excluded", ",".join(sorted(ROT_EXCLUDED)))
    return JSONResponse({"ok": True, "excluded": sorted(r for k in ROT_EXCLUDED for t, r in [split_ns(k)] if t == tenant)})


@app.get("/admin/banned_accts")
async def admin_banned_list(request: Request):
    """#276 정지 계정 슬롯 목록(카드 id — 계정1 은 접미사 없음)."""
    tenant = _require_session(request)
    return JSONResponse({"banned": _banned_list(tenant), "label": BANNED_LABEL})


@app.post("/admin/banned_accts")
async def admin_banned_add(request: Request):
    """#276 정지 등록 — body {"accts": ["PC-01#2", "PC-04#1", "PC-22c", ...]}. 못 읽는 항목이 하나라도 있으면 아무것도 안 바꾼다."""
    tenant = _require_session(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    raw = body.get("accts") if isinstance(body, dict) else None
    if not isinstance(raw, list) or not raw or len(raw) > 200:
        raise HTTPException(status_code=400, detail='{"accts": [...]} 가 필요합니다')
    if not _BANNED_LOADED[0] and not await _banned_restore():
        raise HTTPException(status_code=503, detail="정지 목록을 못 읽었습니다 — 덮어쓰면 저장본이 지워집니다. 잠시 뒤 다시")
    ids = [_ban_card_id(x) for x in raw]
    bad = [str(x) for x, c in zip(raw, ids) if not c]
    if bad:
        raise HTTPException(status_code=400, detail=f"못 읽은 항목: {bad[:10]}")
    BANNED_ACCTS.update(ns(tenant, c) for c in ids)
    await set_setting("banned_accts", ",".join(sorted(BANNED_ACCTS)))
    await push_state(tenant)
    print(f"[정지] {tenant} 등록 {sorted(set(ids))}")
    return JSONResponse({"ok": True, "banned": _banned_list(tenant)})


@app.delete("/admin/banned_accts/{acct}")
async def admin_banned_del(acct: str, request: Request):
    """#276 정지 해제(푸는 손잡이) — acct 는 「PC-01b」 또는 「PC-01#2」(URL 에선 %23)."""
    tenant = _require_session(request)
    if not _BANNED_LOADED[0] and not await _banned_restore():
        raise HTTPException(status_code=503, detail="정지 목록을 못 읽었습니다 — 덮어쓰면 저장본이 지워집니다. 잠시 뒤 다시")
    c = _ban_card_id(acct)
    if not c:
        raise HTTPException(status_code=400, detail="계정 슬롯을 못 읽었습니다")
    BANNED_ACCTS.discard(ns(tenant, c))
    await set_setting("banned_accts", ",".join(sorted(BANNED_ACCTS)))
    await push_state(tenant)
    print(f"[정지] {tenant} 해제 {c}")
    return JSONResponse({"ok": True, "banned": _banned_list(tenant)})


@app.websocket("/ws/macro/{pc_id}")
async def macro_websocket(websocket: WebSocket, pc_id: str):
    """매크로 클라이언트 WebSocket — 상태 수신 + 명령 송신"""
    # API 키 인증 (쿼리 파라미터) → 테넌트 결정 (만료 테넌트 차단)
    # ★HTTP와 동일한 상수시간 비교 + IP 실패 카운터 공유(2026-07-27): 여기만 딕셔너리 조회라
    #   무제한 키 추측 채널로 쓸 수 있었다.★
    api_key = websocket.query_params.get("key", "")
    _wip = _ip_from_xff(websocket.headers.get("x-forwarded-for", ""),
                        websocket.client.host if websocket.client else "")
    if _key_probe_blocked(_wip):
        await websocket.close(code=1008)
        return
    tenant = None
    for _k, _tn in KEY_TO_TENANT.items():
        if _ct_eq(api_key, _k):
            tenant = _tn
    if not tenant or tenant_blocked(tenant):
        # 미등록 키만 추측 카운터에 계상 — 킬/만료 테넌트의 재접속 폭주가 자기 IP를 잠가
        # /license 확인(429→network 오분류)까지 막는 걸 방지 (check_api_key와 동일 원칙)
        if not tenant:
            _key_probe_failed(_wip)
        await websocket.close(code=1008)
        return
    pc_id = clean_pc_id(pc_id)   # 에코 일관성(저장 키 소독과 동일)
    nspc = ns(tenant, pc_id)
    # ★은퇴 가드(2026-09-22)★ — 줄기(자리 넘김·큐 배달)에 안 들어간다. 연결은 받아주되
    #   (거절하면 매크로가 에러로 재시도 폭주) status/log/ack 를 전부 버리고 명령도 안 보낸다.
    #   macro_ws_connections 에 안 넣는다 — push_state·순환이 이 연결을 「살아있다」로 안 본다.
    if nspc in RETIRED_PCS:
        await websocket.accept()
        _mark_retired_seen(nspc)   # ★연결 자체가 「켜짐」 증거★ — 첫 메시지 전에도 남긴다
        try:
            while True:
                await websocket.receive_text()   # 받기만 하고 버린다(저장·ack·명령 없음)
                _mark_retired_seen(nspc)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        return
    await websocket.accept()
    # ══════════════════════════════════════════════════════════════════════
    # ★★한 PC = 한 매크로 = 한 연결 (2026-09-10)★★
    #   같은 pc_id 로 새 연결이 오면 앞의 것은 ★이미 죽었거나 곧 죽을 것★ 이다
    #   (매크로는 프로세스당 WS 하나 — report_module._ws_thread).
    #   ★명시적으로 닫아준다★ — 안 닫으면 옛 핸들러가 언제 깨어날지 모른 채
    #   남아 있다가 아래 finally 로 ★새 연결의 자리를 지운다.★
    _old = macro_ws_connections.get(nspc)
    if _old is not None and _old is not websocket:
        _WS_EVICTED[0] += 1
        # ★B-CQ11★ 죽은 옛 소켓으로 새 명령이 새지 않게 자리부터 비운다(새 소켓은 드레인 뒤에 앉힌다)
        if macro_ws_connections.get(nspc) is _old:
            macro_ws_connections.pop(nspc, None)
        try:
            await _old.close(code=1012)      # 1012 = Service Restart(자리 넘김)
        except Exception:
            pass
    _drn = _WS_DRAINING.get(nspc)
    if _drn is not None and _drn is not websocket and _drn is not _old:
        try:
            await _drn.close(code=1012)      # ★B-CQ11★ 드레인 중이던 앞 연결도 자리 넘김
        except Exception:
            pass
    _WS_DRAINING[nspc] = websocket
    _ws_t0 = time.monotonic()        # ★수명 계측 (2026-09-10)★
    _ws_why = "루프 이탈"            # 아래에서 덮어쓴다
    async def _handle_logs(_lm):
        """로그 묶음 한 통 — 잠김이면 물러서며 다시(#431), 안 되면 그 묶음만 버린다."""
        for _a in range(WS_DB_RETRY):
            try:
                logs = _lm.get("logs", [])
                _ents = [e for e in logs if isinstance(e, dict)]
                await log_buffer_put(nspc, [(e.get("level", "info"), e.get("message", "")) for e in _ents])   # ★#434★ 소켓 합쳐 몇 초에 한 트랜잭션
                for entry in _ents:
                    _m = entry.get("message", "")
                    # ★매크로 프로세스가 새로 떴는가★ — 순환 해제 판정 근거.
                    #   WS 재연결이 아니라 ★부팅★ 일 때만 나오는 줄을 본다
                    #   (PC-21b 처럼 60초마다 WS 가 끊겼다 붙는 PC 가 있다).
                    if "[BOOT" in str(_m):
                        try:
                            _rot_note_boot(nspc, _m)
                        except Exception as _be:
                            print(f"[순환] 부팅 감지 실패(무시): {_be}")
                    if _HOTKEY_ARM_MARK in str(_m):      # ★사고 456-b★
                        try:
                            _t456, _p456 = split_ns(nspc)
                            await _rot_note_hotkey(_t456, _p456, _m)
                        except Exception as _he:
                            print(f"[순환] 핫키 감지 실패(무시): {_he}")

                return
            except Exception as _de:
                if not _db_is_locked(_de):
                    print(f"[WS] {nspc} 로그 처리 실패: {_de.__class__.__name__}: {_de}")
                    return
                _db_locked_note("ws:log", _de)
                if _a + 1 >= WS_DB_RETRY:
                    return
                await asyncio.sleep(0.5 * (2 ** _a))

    async def _log_worker():
        while True:
            _lm = await _logq.get()
            try:
                await _handle_logs(_lm)
            except asyncio.CancelledError:
                raise
            except Exception as _we:
                print(f"[WS] {nspc} 로그 일꾼 오류(무시): {_we.__class__.__name__}: {_we}")
            finally:
                _logq.task_done()

    _logq: asyncio.Queue = asyncio.Queue(maxsize=WS_LOGQ_MAX)
    _log_task = asyncio.ensure_future(_log_worker())
    _WS_ACCEPTS[0] += 1
    try:
        # ==================================================================
        # ★★재접속하면 밀린 것을 ★전부★ 준다 (2026-09-10 주인님 지시)★★
        #   ★예전★ 한 건만 보냈다. 나머지는 매크로 폴링을 기다렸는데 그 간격이
        #   15초(WS 끊긴 걸 아는 동안) ~ ★60초★(자기는 붙어 있다고 믿는 동안)다.
        #   서버가 굳었다 풀리는 구간마다 그 지연이 사람 눈에 「느리다」로 보였다.
        #   재접속은 ★큐를 비우고 시작하는★ 자리라 여기가 제일 싸게 푸는 자리다.
        #
        #   ★상한 8건★ - 매크로가 HTTP 폴링에서 한 주기에 가져가는 수와 맞췄다
        #     (report_module 폴링 루프의 `for _drain in range(8)`).
        #     ★대칭은 아니다 (2026-09-10 적대검증 정정)★ - 서버의 HTTP 경로는 여전히
        #     ★요청당 1건★ 이고(GET /command/{pc} → get_pending_command), 매크로가
        #     8번 요청하는 것이다. 그래서 「같은 수라서 안전하다」는 근거가 아니라
        #     ★큐 깊이가 예전(HTTP 폴링)과 같아진다★ 는 것이 이 수의 뜻이다.
        #
        #   ★★이렇게 보내면 매크로 큐에 최대 8건이 앉는다 - 그 뒤가 위험하다★★
        #     매크로는 ★실행 전에 즉시 ack★ 하고(report_module on_message), 소비자는
        #     ★한 바퀴에 1건★ 씩 3.3~6초 간격으로 꺼낸다(loot.py loot_routine).
        #     그 사이 새 명령이 2초(ENQUEUE_BATCH_GAP) 넘게 벌어져 들어오면
        #     `drop_pending_commands` 가 ★남은 것을 통째로 버린다★ - 그건 주인님
        #     오버라이드 지시(2026-09-07·09-08)대로라 ★버그가 아니라 설계★ 지만,
        #     서버는 이미 acked 로 적어 ★다시 안 보내고 대시보드에도 안 보인다.★
        #     ★이 창구(거부·유실을 대시보드에 보이기)는 아직 없다 - HANDOFF ③.★
        #   ★밀리초 간격으로 이어 보낸다★ - 매크로의 ENQUEUE_BATCH_GAP(2초)이 이걸
        #     ★같은 배달 묶음★ 으로 보고 앞 명령을 안 덮는다(사고 0-P). 사이를 벌리면
        #     서로 덮어서 ★사람이 먼저 누른 것이 죽는다★ - 그래서 이 루프의 await
        #     사이에 일부러 아무 대기도 두지 않는다.
        #
        # ★★언마스킹을 거쳐야 한다 (2026-08-20 감사)★★
        #   여기만 DB 행을 ★그대로★ 보내고 있었다. 폴링 경로(GET /command/{pc})는
        #   enrich_cmd_args 를 거치는데 이 경로는 안 거쳤다 = PC-21 peer_id 사고가
        #   ★절반만★ 막혀 있었다. WS 가 끊겼다 붙는 건 흔한 일이라 실전 경로다.
        # ==================================================================
        # ★★B-CQ11 (2026-09-23) 드레인이 끝난 ★뒤에★ 자리에 앉힌다★★
        #   예전엔 소켓을 먼저 등록하고 드레인했다 → 드레인의 await 사이에 들어온 새 명령이
        #   send_command_to_macro 로 ★밀린 것보다 먼저★ 가고(순서 역전), 스냅샷 전에 들어왔으면
        #   드레인에도 실려 ★두 번★ 갔다. 이제 ① 등록 안 된 채 스냅샷을 보내고 ② 그 사이 끼어든
        #   것만(id 가 더 큰 것) 다시 읽어 뒤에 붙이고 ③ 빈 조회 직후(await 없이) 등록한다.
        #   상한(WS_RECONNECT_DRAIN)을 넘게 밀렸으면 _WS_BACKLOG 로 표시 — 남은 것이 폴링으로
        #   (오래된 순) 다 나갈 때까지 새 명령은 WS 로 새치기하지 않는다(send_command_to_macro).
        _WS_BACKLOG.discard(nspc)
        _sent_n, _last_id, _more = 0, 0, False
        for _round in range(3):
            _pending = await get_pending_commands(nspc, all_key=ns(tenant, "all"),
                                                  limit=WS_RECONNECT_DRAIN + 1 + _sent_n)
            _pending = [_p for _p in _pending if int(_p["id"]) > _last_id]
            _room = WS_RECONNECT_DRAIN - _sent_n
            if len(_pending) > _room:
                _more = True
                _pending = _pending[:max(0, _room)]
            if not _pending:
                break
            for _p in _pending:
                if await _drop_undeliverable(tenant, pc_id, _p):   # ★배달 문★(pin_reset·#276 정지) — 취소됨, 안 보낸다
                    _last_id = max(_last_id, int(_p["id"]))
                    continue
                _pargs = await enrich_cmd_args(tenant, pc_id,
                                               _p["command"], _p.get("args") or {})
                await websocket.send_text(json.dumps({
                    "type": "command", "id": _p["id"],
                    "command": _p["command"], "args": _pargs
                }))
                _cmd_mark_delivered(_p["id"])
                _last_id = max(_last_id, int(_p["id"]))
                _sent_n += 1
            if _more:
                break
        if _more:
            _WS_BACKLOG.add(nspc)
        # ★자리 넘김 규칙은 그대로★ — 드레인 중 더 새 연결이 왔으면(_WS_DRAINING 을 가져갔으면) 앉지 않는다.
        if _WS_DRAINING.get(nspc) is websocket:
            _WS_DRAINING.pop(nspc, None)
            macro_ws_connections[nspc] = websocket
        if _sent_n > 1:
            print("[WS] %s 재접속 - 밀린 명령 %d건을 한 묶음으로 보냈다%s"
                  % (nspc, _sent_n, " (상한 초과 — 나머지는 폴링 순서대로)" if _more else ""))
        while True:
            raw = await websocket.receive_text()
            # ★차단 재검사(2026-08-06 감사 major)★ — 핸드셰이크 때 한 번만 보면, 이미 붙어 있던
            #   렌탈 매크로가 킬 이후에도 상태·로그를 계속 기록하고 명령까지 받아간다(반쪽 차단).
            if tenant_blocked(tenant):
                await websocket.close(code=1008)
                return
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            msg_type = msg.get("type", "")
            _tm0 = time.monotonic()
            for _att in range(WS_DB_RETRY):   # ★#431★ DB 잠김 한 번에 소켓을 닫지 않는다 — 같은 메시지를 물러서며 다시
                try:
                    if msg_type == "status":
                        payload = msg.get("payload", {})
                        if not isinstance(payload, dict):   # 목록이면 연결째 죽었다 (2026-09-23)
                            break
                        payload["pc_id"] = nspc   # 저장 키와 일치(테넌트 필터 기준) — 출력 시 벗김
                        _lag_note("recv_all", nspc, payload.get("last_active"))
                        _lag_tr = _LAG_ST.get(nspc) != payload.get("status")      # ★전이 보고만 지연으로 센다(하트비트의 옛 last_active 는 지연이 아니다)★
                        _LAG_ST[nspc] = payload.get("status")
                        _trail_note(nspc, payload, "ws")                          # ★#457★ 서버가 받은 status 전이 흔적
                        if _lag_tr:
                            _lag_note("recv", nspc, payload.get("last_active"))
                        _ts = time.monotonic()
                        await upsert_status(nspc, payload)
                        _perf_note("ws_st_upsert", (time.monotonic() - _ts) * 1000)       # ★#432 상태 처리 단계별★
                        if _lag_tr:
                            _lag_note("stored", nspc, payload.get("last_active"))
                        _ts = time.monotonic()
                        await _abyss_note(nspc, payload)    # ★어비스 수익 오늘 합계(2026-09-23 장부 #104)★
                        _perf_note("ws_st_abyss", (time.monotonic() - _ts) * 1000)
                        errors = payload.get("errors") or []
                        if errors:      # ★#433★ 오류 줄 저장은 로그 일꾼에게 — 상태 처리가 DB 쓰기 잠금을 기다리지 않는다
                            try:
                                _logq.put_nowait({"type": "log", "logs": [{"level": "warn", "message": str(e)} for e in errors[:3]]})
                            except asyncio.QueueFull:
                                pass
                        _ts = time.monotonic()
                        await push_state(tenant)
                        _perf_note("ws_st_push", (time.monotonic() - _ts) * 1000)
                    elif msg_type == "log":
                        # ★#432★ 로그 묶음은 별도 일꾼이 처리한다 — 50줄 묶음이 같은 소켓의 status/ack 앞을 막았다
                        try:
                            _logq.put_nowait(msg)
                        except asyncio.QueueFull:
                            await _handle_logs(msg)       # 일꾼이 밀렸으면 예전처럼 여기서(역압)
                    elif msg_type == "ack":
                        cmd_id = msg.get("command_id")
                        if cmd_id and await _cmd_belongs_to(cmd_id, tenant):
                            await ack_command(cmd_id)
                            # ★이력도 알린다 (2026-09-11 전수조사)★ — HTTP ack 라우트는
                            #   이걸 부르는데 WS 갈래만 빠져 있었다(§A12: 규칙이 둘).
                            #   그래서 ★WS 로 붙은 건강한 PC 에서만★ 대시보드의 ②ack 단계가
                            #   안 돌아, 받은 명령이 ⏳ 로 남았다가 ⚠ 로 넘어갔다.
                            await _push_cmd_history(tenant)
                    elif msg_type == "pong":
                        pass
                    break
                except Exception as _de:
                    if not _db_is_locked(_de):
                        raise
                    _db_locked_note("ws:" + msg_type, _de)
                    if _att + 1 >= WS_DB_RETRY:
                        break                     # 이 메시지만 버린다(상태·로그는 다음 보고가 다시 채운다) — 소켓은 산다
                    await asyncio.sleep(0.5 * (2 ** _att))
            _perf_note("ws_msg_" + (msg_type if msg_type in ("status", "log", "ack", "pong") else "other"),
                       (time.monotonic() - _tm0) * 1000)       # ★#432★ 메시지 종류별 처리 시간(로그는 큐에 넣는 시간)
    except WebSocketDisconnect as _wde:
        # ★상대(또는 중간 프록시)가 끊은 것★ — code 가 이유를 말해준다
        _ws_why = "disconnect(code=%s)" % getattr(_wde, "code", "?")
    except Exception as _wse:
        # ★서버 쪽에서 터진 것★ — 예전엔 이걸 통째로 삼켜서 영영 안 보였다
        _ws_why = "%s: %s" % (_wse.__class__.__name__, str(_wse)[:120])
    finally:
        # ══════════════════════════════════════════════════════════════════
        # ★★★내 것일 때만 지운다 — 안 그러면 살아있는 새 연결을 죽인다★★★
        #
        #   ★실사고 (2026-09-10 실측으로 잡음)★ 예전엔 무조건 `pop(nspc)` 였다.
        #   그런데 같은 PC 가 재접속하면 새 핸들러가 먼저 자리에 들어앉고,
        #   ★그 뒤에 옛 핸들러의 이 finally 가 돌면서 새 연결을 목록에서 지웠다.★
        #   소켓은 멀쩡히 살아 있는데 ★서버만 「이 PC 는 WS 가 없다」고 믿는다★
        #   → 명령을 못 밀어주고 매크로 폴링(15~60초)을 기다린다 = 「느리다」.
        #
        #   ★수로 드러났다★ 10분간 accept 80건 · close 56건 → 남아 있어야 할
        #   연결이 24개인데 목록엔 ★2개★ 뿐이었다. 22개가 이 자리에서 지워졌다.
        #   (계측을 넣기 전에는 이걸 볼 방법이 아예 없었다)
        #
        #   ★is 로 본다★ — 같은 pc_id 라도 ★객체가 다르면 남의 것★ 이다.
        # ══════════════════════════════════════════════════════════════════
        if _WS_DRAINING.get(nspc) is websocket:       # ★B-CQ11★ 드레인 중 끊긴 판
            _WS_DRAINING.pop(nspc, None)
        if macro_ws_connections.get(nspc) is websocket:
            macro_ws_connections.pop(nspc, None)
        else:
            _WS_KEPT[0] += 1        # ★새 연결을 안 지우고 살려둔 횟수★
        try:
            await asyncio.wait_for(_logq.join(), 3)      # 남은 로그 묶음은 잠깐 기다려 비운다
        except Exception:
            pass
        _log_task.cancel()
        _ws_note_close(nspc, time.monotonic() - _ws_t0, _ws_why)


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    # session 쿠키로 인증 → 테넌트별 연결
    session_token = websocket.cookies.get("session")
    tenant = valid_session(session_token)
    # ★만료 테넌트 차단(2026-07-27 보안감사): HTTP는 check_session이 만료를 거르는데
    #   여기만 valid_session(서명·유효기간만 확인)이라, 이용 기간이 끝난 지인이
    #   WS로는 실시간 데이터를 계속 받아볼 수 있었다.★
    if not tenant or tenant_blocked(tenant):
        await websocket.close(code=1008)
        return
    _qp = websocket.query_params
    _hd = websocket.headers
    await manager.connect(websocket, tenant, {
        "ip": (_hd.get("x-forwarded-for") or (websocket.client.host if websocket.client else "") or "").split(",")[0].strip(),
        "ua": (_hd.get("user-agent") or "")[:120], "origin": (_hd.get("origin") or "")[:80],
        "embedded": _qp.get("e") == "1", "hidden": _qp.get("h") == "1"})
    _dash_t0 = time.monotonic()
    _dash_why = "?"
    # ══════════════════════════════════════════════════════════════════════
    # ★★등록했으면 어느 길로 나가든 지운다 (2026-09-11 전수조사)★★
    #   초판은 ①초기 상태 조립·전송이 try ★밖★ 이고 ②`WebSocketDisconnect` 만
    #   잡았다. `_build_full_state` 는 DB 를 여러 번 치므로 거기서 터지거나,
    #   lifespan 종료(`CancelledError`)면 `manager.disconnect` 를 건너뛴다.
    #   ★남은 좀비 하나가 `push_state` 의 「보는 사람 없으면 안 만든다」 가드를
    #   통째로 푼다★ — 초당 1회 카드 72장 조립이 되살아난다.
    # ══════════════════════════════════════════════════════════════════════
    try:
        # ★초기 상태도 상태 펌프 한 길로(2026-09-23)★ — 예전엔 여기서 따로 조립해 직접 보냈다.
        #   그 사이 방송이 같은 소켓에 동시에 쓰거나(자물쇠 밖), 더 낡은 판이 나중에 도착했다
        #   (반증 #4: 새 화면이 seq [1, 0] 을 받음). 이제 새 판을 한 번 조르고(push_state),
        #   방금 만든 판이 있으면 그걸 바로 받는다 — 어느 쪽이든 펌프가 순서대로 보낸다.
        _f = _FEED.get(tenant)
        if _f and _f.get("full") is not None and time.monotonic() - _f.get("at", 0) < 5:
            await manager.publish_state(tenant)
        await push_state(tenant)
        _last_resync = 0.0
        while True:
            raw = await websocket.receive_text()
            # ★#271★ 화면이 숨었다/보인다 — {"t":"vis","h":0|1}. 보이게 되면 새 판을 한 번 만들어 전량으로.
            if raw and '"vis"' in raw[:24]:
                try:
                    _h = bool(json.loads(raw).get("h"))
                except Exception:
                    continue
                if manager.set_hidden(websocket, _h) and not _h:
                    _perf_count("ws_unhide")
                    await push_state(tenant)
                continue
            # 화면이 「판 번호가 안 맞는다」 고 하면 다음엔 전량 — 그 밖의 글은 무시(keep alive)
            if raw and "resync" in raw[:64]:
                manager.resync(websocket, tenant)
                _perf_count("state_resync")
                # 연타는 2초에 한 번으로 미룬다(버리지 않는다 — 버리면 화면은 다시 안 조른다)
                _wait = RESYNC_MIN_GAP_S - (time.monotonic() - _last_resync)
                if _wait > 0:
                    await asyncio.sleep(_wait)
                _last_resync = time.monotonic()
                await manager.publish_state(tenant)
    except WebSocketDisconnect as _e:
        _dash_why = "disconnect(code=%s)" % getattr(_e, "code", "?")
    except Exception as _e:
        _dash_why = _e.__class__.__name__
    finally:
        _dash_why = getattr(websocket, "_dash_drop_why", None) or _dash_why
        manager.disconnect(websocket)
        _note_dash_close(tenant, time.monotonic() - _dash_t0, _dash_why, websocket)


# ─────────────────────────────────────────────────────────────────────────────
# Macro API routes (API key auth)
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/report/{pc_id}")
async def receive_report(pc_id: str, request: Request):
    tenant = _require_api_key(request)
    # ★은퇴 가드(2026-09-22)★ — 저장 없이 조용히 받아만 준다. INSERT OR REPLACE 로 카드가
    #   되살아나던 것(실측: 삭제 31개 중 5개가 2.5분 뒤 부활)을 막는 자리.
    if ns(tenant, pc_id) in RETIRED_PCS:
        _mark_retired_seen(ns(tenant, pc_id))
        return JSONResponse({"ok": True, "retired": True})
    mark_seen(ns(tenant, pc_id))   # ★어떤 요청이든 = 그 PC 프로세스가 살아있다는 증거★
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON 파싱 실패")
    if not isinstance(data, dict):             # 목록 본문 500 (2026-09-23)
        raise HTTPException(status_code=400, detail="JSON 객체가 아닙니다")
    nspc = ns(tenant, pc_id)
    data["pc_id"] = nspc
    # ★lan_url 입구 검사 (2026-09-23 B2-7)★ — 길이·모양 무제한이라 한 대가 25만 자를 보내면
    #   내부망 캐시 저장본이 잘려 깨졌다. 모양이 틀리면 비운다(캐시의 마지막 정상값이 대신 뜬다).
    if "lan_url" in data and data.get("lan_url") and not _lan_url_ok(data.get("lan_url")):
        data["lan_url"] = ""
    _trail_note(nspc, data, "http")            # ★#457★ WS 입구와 같은 흔적(HTTP 폴백으로 온 전이도 남긴다)
    await upsert_status(nspc, data)            # NaN/Infinity 는 저장 자리에서 None (2026-09-23)
    await _abyss_note(nspc, data)              # ★어비스 수익 오늘 합계 — WS 입구와 같은 함수(2026-09-23 장부 #104)★
    # 중요 이벤트는 로그 테이블에 저장
    errors = data.get("errors") or []
    if errors:
        for e in errors[:3]:
            await insert_log(nspc, "warn", str(e))
    # WS 브로드캐스트 (updater 정보 포함)
    await push_state(tenant)
    return JSONResponse({"ok": True})


@app.post("/alert/{pc_id}")
async def receive_alert(pc_id: str, request: Request):
    """매크로 → 대시보드 실시간 알림. 캡차 3회 실패처럼 '사람이 지금 봐야 하는' 이벤트용.
    본문이 브라우저 DOM과 TTS로 그대로 흘러가므로 길이·문자 제한을 서버에서 건다."""
    tenant = _require_api_key(request)
    # ★B-TG5 (2026-09-23) 은퇴 가드★ — /report·/log·/char_info 와 같은 자리·같은 모양. 없으면 은퇴 id
    #   (삭제한 카드)의 알림이 logs 행을 다시 만들고 대시보드 배너·음성으로 울렸다.
    if ns(tenant, pc_id) in RETIRED_PCS:
        _mark_retired_seen(ns(tenant, pc_id))
        return JSONResponse({"ok": True, "retired": True})
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON 파싱 실패")
    kind = re.sub(r"[^a-z0-9_]", "", str(data.get("kind") or "info").lower())[:32] or "info"
    message = str(data.get("message") or "").strip()[:200]
    if not message:
        raise HTTPException(status_code=400, detail="message 없음")
    # say = 소리내어 읽을 짧은 문구. 없으면 message를 읽는다.
    say = str(data.get("say") or "").strip()[:60]
    speak = bool(data.get("speak", True))
    nspc = ns(tenant, pc_id)
    await insert_log(nspc, "warn", f"[알림] {message}")
    await push_alert(tenant, clean_pc_id(pc_id), kind, message, speak, say)
    return JSONResponse({"ok": True})


# ─── 텔레그램 중계 API (매크로가 호출) ──────────────────────────────────────

@app.get("/telegram/status")
async def telegram_status(request: Request):
    """매크로가 부팅/주기적으로 물어본다. enabled면 매크로는 자기 봇 폴링을 끄고
    코드 수신을 서버 명령 큐에 맡긴다(봇 1개로 통합되는 지점)."""
    tenant = check_api_key(request)
    if not tenant:
        # ★차단 테넌트도 '중계 가능'만은 알려준다(2026-08-06 리뷰 major)★ — 여기서 403을 주면
        #   클라가 중계를 5분간 꺼버려(report_module.telegram_relay_enabled) 정작 '이용 중지'
        #   안내가 영영 못 나간다. 읽기 전용이라 정보 노출도 없다(자기 테넌트의 on/off뿐).
        # ★probe 잠금을 거친다 (2026-09-24 아이온2 반증)★ — 예전엔 키를 따로 훑으며 잠금을 안 봐서, 잠긴 IP 가
        #   200/403 으로 ★차단 테넌트 키를 끝없이 맞혀 볼 수 있었다★(check_api_key 는 잠긴 IP 에 None 을 주고 세지 않는다).
        #   판정은 /telegram/send·photo 와 같은 _tg_blocked_tenant 한 곳. 틀린 키는 위 check_api_key 가 이미 센다.
        tenant = _tg_blocked_tenant(request)
        if not tenant:
            raise HTTPException(status_code=403)
    return JSONResponse({"enabled": bool(tg_enabled() and tenant_chat_id(tenant))})


# ══════════════════════════════════════════════════════════════════════════
# PC별 텔레그램 음소거 (2026-08-20 사용자 요청)
#
#   사용자: "pc 22, 23 이랑 저거 텔레그램 메세지 안오게 5시간만 안오게해"
#
# ★왜 서버에 두나★ 텔레그램은 두 곳에서 나간다 — ①매크로 자신(핀/사망/전환실패…)
#   ②스카우터(운영 스크립트). manned.txt 는 ②만 막는다. ★여기가 둘의 공통 출구★ 라
#   한 자리에서 막힌다. 그리고 매크로 재배포 없이 즉시 먹는다.
# ★반드시 만료가 있다★ — 무기한 음소거는 잊혀지고, 잊혀진 음소거는 사고를 가린다.
#   (manned.txt 가 08-18 줄을 이틀간 달고 있어 멀쩡한 6대가 감시에서 빠져 있었다)
_TG_MUTE: dict[str, float] = {}      # pc_id(접미사 제거) → 만료 epoch


def _tg_muted(tenant: str, pc_id: str) -> float:
    """음소거 중이면 남은 초, 아니면 0. 만료된 항목은 즉시 청소한다.
    ★키에 테넌트를 넣는다 (2026-09-12 전수조사 D3)★ — 예전엔 `PC-16` 하나였다.
    PC 이름은 테넌트마다 겹치므로(PC-01~24) 지인이 자기 PC-16 을 끄면 ★본판 PC-16 알람★
    이 같이 죽었다. 자원(dict) 쪽에서 가른다(§A11) — 호출부는 셋뿐이다."""
    base = _base_pc(clean_pc_id(pc_id) or "")
    now = time.time()
    for k in [k for k, v in _TG_MUTE.items() if v <= now]:
        _TG_MUTE.pop(k, None)
    return max(0.0, _TG_MUTE.get(ns(tenant, base), 0.0) - now)


def _tg_hard(text, hard=None, expect_reply: bool = False) -> bool:
    """★음소거를 뚫는가 — 한 곳 (2026-09-24 주인님 결정, TG7 후속)★ /telegram/send·/telegram/photo 가 같이 쓴다(§A12).
    ① 본문이 ⛔·🚨 로 시작(2026-09-11 전수조사) ② 요청이 `hard:true`(주인님 «음소거라도 올리기» — 매크로 1.1.1006 이 강제 알람
    [지역차단·재접속 중 캡차·스트리밍 비번 등]에 싣는다. JSON true·1·"1"·"true"·"yes") ③ 사진의 expect_reply(캡차 — 주인님
    «항상 올리기»: 답을 기다리는 사진은 음소거와 상관없이 늘 나간다). ★테넌트 차단은 이 규칙보다 먼저다★ — 차단이면 ⛔ 정지 안내만
    (telegram_send 의 차단 갈래), hard 도 못 뚫는다."""
    if str(text or "").lstrip().startswith(("⛔", "🚨")):
        return True
    if hard is True or (not isinstance(hard, bool) and str(hard).strip().lower() in ("1", "true", "yes")):
        return True
    return bool(expect_reply)


_TG_BLOCKED_DETAIL = "차단 상태에서는 정지 안내만 전송됩니다"   # ★문구 그대로★ — 1.1.1006 매크로(report_module._TG_BLOCKED_DETAIL)가 맞춰 본다
_TG_BLOCKED_CAP_DETAIL = "정지 안내 전송 상한"
# ★reason 글자 셋 = 계약 (CONTRACTS_대시보드 §7 · lc e32c01f report_module.TG_MUTED/TG_BLOCKED/TG_BLOCKED_CAP)★
#   매크로는 대소문자까지 그대로 맞춰 보고, 빈 reason 은 «없음». 바꾸면 tests/test_contracts.py t_tg_reasons 가 빨간불.
_TG_REASON_MUTED, _TG_REASON_BLOCKED, _TG_REASON_BLOCKED_CAP = "muted", "blocked", "blocked_cap"


def _tg_blocked_resp(detail: str = _TG_BLOCKED_DETAIL, status: int = 403,
                     reason: str = _TG_REASON_BLOCKED) -> JSONResponse:
    """★차단 테넌트 응답 — 기계가 읽는 reason (2026-09-24 TG7 클라이언트 반, lc 2a448ed)★
    {"detail": <예전 한국어 문구 그대로>, "reason": "blocked"}. 예전엔 FastAPI 기본 {"detail":…} 뿐이었고, 사진은
    detail 없는 403 "Forbidden" 이라 키 오류·probe 잠금과 못 갈라 매크로가 /telegram/status 를 다시 물었다.
    reason:"blocked" = 처리됨(직접 전송 금지). 그냥 403(Forbidden) = 키 문제 → 매크로는 직접 전송으로 폴백."""
    return JSONResponse({"detail": detail, "reason": reason}, status_code=status)


def _tg_blocked_tenant(request: Request) -> Optional[str]:
    """check_api_key 가 None 일 때 — ★등록된 키 + 차단된 테넌트★면 그 테넌트, 아니면 None(=키 문제).
    probe 잠금 IP 는 None(2026-08-06 2라운드 critical: 이 갈래가 레이트리밋을 우회하면 키 추측 오라클이 다시 열린다).
    /telegram/send·/telegram/photo 가 같이 쓴다(§A12)."""
    if _key_probe_blocked(_client_ip(request)):
        return None
    supplied = request.headers.get("X-Api-Key", "")
    cand = None
    for _k, _tn in KEY_TO_TENANT.items():
        if _ct_eq(supplied, _k):
            cand = _tn
    return cand if (cand and tenant_blocked(cand)) else None


async def _tg_mute_skip(tenant: str, pc_id: str, name: str, text: str, left: float) -> JSONResponse:
    """음소거로 생략 — 그 PC 카드에 남기고 200 {ok:false, reason:"muted"}(= 처리됨. 클라이언트는 ★직접 보내지 않는다★)."""
    print(f"[tg-mute] {name} 음소거 중({left/60:.0f}분 남음) — 전송 생략: {text[:60]}", flush=True)
    # ★생략도 그 PC 카드에 남긴다 (2026-09-11)★ — 초판은 Railway stdout 에만
    #   적어서 「왜 안 왔지」를 추적할 방법이 아예 없었다.
    try:
        await insert_log(ns(tenant, pc_id), "warn",
                         f"[텔레그램] 중계 생략(음소거 {left/60:.0f}분 남음): {text[:120]}")
    except Exception:
        pass
    # ★ok:False 로 답한다★ — 매크로는 200 을 성공으로 읽어 「중계 전송」을
    #   ★안 나갔는데★ 로그에 찍었다(§A2: 로그가 증거인데 거짓이면 전부 무너진다).
    return JSONResponse({"ok": False, "muted": True,
                         "reason": _TG_REASON_MUTED,
                         "minutes_left": round(left / 60.0, 1)})


def _tg_retired_skip(nspc: str, text: str) -> JSONResponse:
    """★은퇴 id 의 보통 알림 (2026-09-24 #114 B-TG5)★ — /alert 와 같이 카드·이벤트 행을 안 만든다. 응답은 ★음소거와 같은 모양★
    {ok:false, muted:true, reason:"muted"} + retired:true — 매크로(lc TG7)가 «처리됨» 으로 읽어 자기 봇으로 폴백하지 않는다
    (새 reason 글자를 만들면 옛·새 매크로 모두 «그 밖의 ok:false» 로 읽고 직접 보낸다 — 은퇴가 뚫린다)."""
    _mark_retired_seen(nspc)
    print(f"[tg-retired] {nspc} 은퇴 id — 전송 생략: {text[:60]}", flush=True)
    return JSONResponse({"ok": False, "muted": True, "reason": _TG_REASON_MUTED, "retired": True, "minutes_left": 0})


@app.post("/telegram/captcha_over/{pc_id}")
async def telegram_captcha_over(pc_id: str, request: Request):
    """매크로 → 「이 PC 의 캡차가 끝났다」 — 코드 대기(tg_map)를 바로 걷는다(주인님 #351, 2026-09-30).
    끝난 캡차의 대기가 남으면 다음 PC 의 코드가 «어느 PC인지 알 수 없습니다» 로 거절된다. ★멱등★ — 대기가 없어도 200.
    지운 행은 kind='done' 으로 묻힌다(tg_map_delete_pc) — 그 사진에 늦게 단 답장은 「이미 처리됐거나 만료」."""
    tenant = check_api_key(request)
    if not tenant:
        raise HTTPException(status_code=403)
    key = ns(tenant, clean_pc_id(pc_id))
    await tg_map_delete_pc(key)
    return JSONResponse({"ok": True, "pc_id": clean_pc_id(pc_id)})


@app.post("/telegram/mute/{pc_id}")
async def telegram_mute(pc_id: str, request: Request):
    """PC 텔레그램 음소거. body: {"hours": 5}  / hours<=0 이면 해제.

    대시보드 세션 전용 — 알림을 끄는 일이라 사람이 눌러야 한다.
    """
    tenant = _require_session(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    # ★숫자가 아니면 400 (2026-09-23)★ — "abc"·[1] 은 500, "nan" 은 만료 없는 항목이 남았다.
    try:
        hours = float((body.get("hours") if isinstance(body, dict) else 0) or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="hours 는 숫자")
    if hours != hours or hours in (float("inf"), float("-inf")):
        raise HTTPException(status_code=400, detail="hours 는 유한한 숫자")
    base = _base_pc(clean_pc_id(pc_id) or "")
    if not base:
        raise HTTPException(status_code=400, detail="pc_id 이상")
    _mk = ns(tenant, base)                    # ★테넌트별 (2026-09-12)★
    if hours <= 0:
        _TG_MUTE.pop(_mk, None)
        return JSONResponse({"ok": True, "pc": base, "muted": False})
    hours = min(hours, 24.0)                  # 하루 넘는 음소거는 만들지 않는다
    _TG_MUTE[_mk] = time.time() + hours * 3600.0
    return JSONResponse({"ok": True, "pc": base, "muted": True,
                         "hours": hours,
                         "until": datetime.fromtimestamp(_TG_MUTE[_mk], timezone(timedelta(hours=9))).strftime("%H:%M")})   # KST (서버는 UTC, 2026-09-23)


@app.get("/telegram/mute")
async def telegram_mute_list(request: Request):
    tenant = _require_session(request)
    now = time.time()
    # ★내 테넌트 것만, 접두사는 벗겨서 (2026-09-12)★ — 예전엔 전 테넌트 목록이 통째로 나갔다
    return JSONResponse({"muted": {split_ns(k)[1]: round((v - now) / 60.0, 1)
                                   for k, v in _TG_MUTE.items()
                                   if v > now and ns_of(k) == tenant}})


_ALARM_BG: set = set()         # #434 백그라운드 저장 과제가 수거되지 않게 붙들어 둔다
ALARM_EVENT_PREFIX = "[알람]"     # 팜뷰 alarmvoice.py 가 이 머리로 알람을 알아본다(FV_API «[알람] 이벤트», #128)


def _alarm_timing(t0, recv: float, sent: float, tg_date) -> str:
    """★#124 알람 지연 실측 (2026-09-24 아이온2 결정)★ — [알람] 줄 끝에 붙는 « (⏱ …)».
    발생→수신 = 서버가 요청을 받은 시각 − 매크로가 본문 `t0`(epoch 초, ★매크로 시계★)로 알려 준 발생 시각 — t0 가 없거나
    숫자가 아니거나 하루 넘게 어긋나면 뺀다(음수면 매크로 시계가 빠른 것 — 그대로 적는다, 시계 차도 측정값이다).
    수신→전송 = 텔레그램 호출이 끝난 시각 − 받은 시각(실패·재시도 대기 포함). 텔레그램 = 응답 `date`(텔레그램 서버 시각, KST 초).
    «(» 로 시작해 팜뷰 alarmvoice.summarize 가 말에서 잘라낸다(목소리 그대로 — 시험 A-8)."""
    parts = []
    try:
        t0f = None if (t0 is None or isinstance(t0, bool)) else float(str(t0).strip())
    except Exception:
        t0f = None
    if t0f is not None and t0f == t0f and abs(recv - t0f) < 86400:
        parts.append("발생→수신 %.2f초" % (recv - t0f))
    parts.append("수신→전송 %.2f초" % max(0.0, sent - recv))
    if isinstance(tg_date, (int, float)) and not isinstance(tg_date, bool) and 0 < tg_date < 10 ** 11:
        parts.append("텔레그램 %s" % datetime.fromtimestamp(tg_date, _KST_TZ).strftime("%H:%M:%S"))
    return " (⏱ " + " · ".join(parts) + ")"


async def _alarm_event(tenant: str, name: str, text: str, tg_failed: bool = False, timing: str = "") -> None:
    """★텔레그램으로 내보낸 알람을 그 PC 로그에 즉시 한 줄 (주인님 #128, 팜뷰 알람 목소리)★
    — 예전엔 매크로가 보낸 ★뒤★ 남기는 «[텔레그램] 중계 전송» info 줄이 하트비트(30초)에 실려 와 팜뷰 목소리가 ~35초
    늦었다(텔레그램보다 늦게). 서버가 보내는 순간 DB 에 쓰면 팜뷰 /api/fv/events(5초 폴링)가 5초 안에 줍는다.
    음소거로 생략한 것은 안 적는다(나가지 않은 알람을 말하지 않게) — 부르는 쪽이 음소거 검사 ★뒤★ 에 부른다.
    텔레그램 전송 ★뒤★ 에 적는다 — 전송이 실패(502)해도 적되 끝에 «(텔레그램 실패)» 를 붙인다(아이온2 v2 반증 2부:
    목소리가 텔레그램보다 조용히 더 많이 말하지 않게 — 주인님은 어느 쪽이든 듣고, 텔레그램엔 안 갔음을 안다).
    본문의 줄바꿈(\\r·\\n)은 빈칸으로 — 로그 한 줄·팜뷰 요약이 줄 단위다. 로그 실패가 알람 응답을 막지 않는다."""
    body = re.sub(r"[\r\n]+", " ", str(text)).strip()[:300]
    if tg_failed:
        body += " (텔레그램 실패)"
    body += timing or ""
    try:
        # ★#434 (2026-10-04) DB 를 기다리지 않는다★ — 느린 볼륨에서 insert_log 가 쓰기 잠금을 기다리는 동안 /telegram/send 응답이
        #   막혔다(PC-06 사망 알람 ~14초). 버퍼에 쌓고(메모리, 즉시) 저장은 백그라운드로 바로 시작한다 — 팜뷰가 줍는 시각은 저장이 끝난 직후.
        #   저장이 끝나기 전엔 log_pending_min 이 팜뷰 커서를 붙들어 줄을 놓치지 않는다.
        if _database_mod.LOG_FLUSH_S > 0:
            await _database_mod.log_buffer_put(ns(tenant, name), [("info", f"{ALARM_EVENT_PREFIX} {name} | {body}")])
            _t = asyncio.ensure_future(_database_mod.flush_logs())
            _ALARM_BG.add(_t)
            _t.add_done_callback(_ALARM_BG.discard)
        else:
            await insert_log(ns(tenant, name), "info", f"{ALARM_EVENT_PREFIX} {name} | {body}")
    except Exception as e:
        print(f"[알람] 이벤트 기록 실패 {name}: {e}", flush=True)


@app.post("/telegram/send/{pc_id}")
async def telegram_send(pc_id: str, request: Request):
    """매크로 → 텔레그램 텍스트 중계. 매크로에 봇 토큰이 없어도 알림이 간다."""
    _recv = time.time()                       # #124 수신 시각
    tenant = check_api_key(request)
    if not tenant:
        # ★차단 테넌트의 '정지 안내' 예외(2026-08-06 리뷰): 킬/만료된 테넌트가 check_api_key에서
        #   막히면 "이용이 중지되었습니다" 텔레그램이 영영 못 나간다. ★단, 이 폴백이 레이트리밋을
        #   우회하면 2026-07-27에 막은 키 추측 오라클이 재개방된다(2라운드 critical)★ —
        #   probe 차단 IP는 여기서도 거부하고, '등록된 키 + 차단된 테넌트'만 통과시킨다.
        #   미등록 키는 위 check_api_key가 이미 실패로 계상했으므로 그냥 403.
        #   전송처는 어차피 아래에서 그 테넌트 '자신의' chat_id로만 조회되므로 남용 여지 없음.★
        cand = _tg_blocked_tenant(request)
        if not cand:
            raise HTTPException(status_code=403)          # 키 문제(미등록·probe 잠금) — reason 없음 = 매크로 폴백
        # ★정지 안내만 통과시킨다(2026-08-07 리뷰)★ — 예산을 다른 알림(회랑 진행·복구 경고 등)이
        #   먼저 써버리면 정작 '이용이 중지되었습니다'가 429로 잘려 이용자는 이유도 모른 채 멈춘다.
        #   _block()의 안내는 "⛔"로 시작한다.
        try:
            _peek = await request.json()
        except Exception:
            _peek = {}
        if not isinstance(_peek, dict):      # 본문이 [] / "x" / 123이면 .get에서 500 (리뷰 minor)
            _peek = {}
        if not str(_peek.get("text") or "").lstrip().startswith("⛔"):
            return _tg_blocked_resp()                     # 403 {"detail": 예전 문구, "reason": "blocked"}
        # ★남용 상한(2026-08-06 감사): 이 예외는 '정지 안내 몇 줄'을 위한 것이다.
        #   상한이 없으면 킬된 지인이 소유자 봇을 무제한 중계기로 계속 쓴다.★
        _rec = _KILL_TG.get(cand)
        _nw = time.time()
        if not _rec or _nw - _rec["since"] > 3600:
            _rec = {"n": 0, "since": _nw}
            _KILL_TG[cand] = _rec
        if _rec["n"] >= 3:
            return _tg_blocked_resp(_TG_BLOCKED_CAP_DETAIL, 429, _TG_REASON_BLOCKED_CAP)   # 상한도 차단(폴백하면 뚫린다)
        _rec["n"] += 1
        tenant = cand
    chat = tenant_chat_id(tenant)
    if not (tg_enabled() and chat):
        return JSONResponse({"ok": False, "reason": "disabled"}, status_code=503)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON 파싱 실패")
    text = str(data.get("text") or "").strip()[:1000]
    if not text:
        raise HTTPException(status_code=400, detail="text 없음")
    name = clean_pc_id(pc_id)
    # ★음소거 확인 (2026-08-20)★ — 조용히 삼키지 않고 ok:true + muted 로 알려준다.
    #   매크로는 실패로 재시도하지 않고, 나중에 로그를 보면 왜 안 왔는지 알 수 있다.
    # ★★⛔·🚨 는 음소거를 무시한다 (2026-09-11 전수조사)★★
    #   같은 파일 `_rot_say` 가 `hard or (...)` 로 이미 그 규칙을 쓰는데 이 창구만
    #   ★본문을 보지도 않고★ 전부 삼켰다(§A12: 규칙이 둘). 정지·사망·캡차·큐브가
    #   전부 이 경로다. ★사람을 세워놓는 알람이 음소거에 같이 죽으면 안 된다.★
    #   ★hard:true 도 (2026-09-24 주인님 «음소거라도 올리기»)★ — 규칙은 _tg_hard 한 곳.
    _hard = _tg_hard(text, data.get("hard"))
    # ★은퇴 id (2026-09-24 #114 B-TG5)★ — 보통 알림은 생략(처리됨), 강제 알람(⛔·🚨·hard)은 텔레그램으로는 보낸다(그 기계가
    #   실제로 돌며 사람을 부르는 중이다 — 버리면 멈춘 채 아무도 모른다). 어느 쪽이든 카드·이벤트 행(_alarm_event)은 안 만든다.
    _retired = ns(tenant, pc_id) in RETIRED_PCS
    if _retired and not _hard:
        return _tg_retired_skip(ns(tenant, pc_id), text)
    if _retired:
        _mark_retired_seen(ns(tenant, pc_id))
    else:
        _laya_label.seed_bg(tenant, name, text)     # 라야 라벨 씨앗(2026-10-11) — 백그라운드, 실패는 삼킨다
    _left = 0 if _hard else _tg_muted(tenant, pc_id)
    if _left > 0:
        return await _tg_mute_skip(tenant, pc_id, name, text, _left)
    _res: dict = {}
    _tok = _TG_RES.set(_res)
    try:
        mid = await tg_send_text(chat, f"{name} | {text}" if name else text)
    finally:
        _TG_RES.reset(_tok)               # 이 과제 밖으로 안 샌다(시험 A-8b)
    if not _retired:                      # 은퇴 id 는 카드·이벤트 행을 안 만든다(B-TG5)
        await _alarm_event(tenant, name, text, tg_failed=mid is None,
                           timing=_alarm_timing(data.get("t0"), _recv, time.time(), _res.get("date")))
    if mid is None:
        return JSONResponse({"ok": False, "reason": "send_failed"}, status_code=502)
    if bool(data.get("expect_reply")):
        await tg_map_put(mid, ns(tenant, pc_id), chat)
    return JSONResponse({"ok": True, "message_id": mid})


@app.post("/telegram/photo/{pc_id}")
async def telegram_photo(pc_id: str, request: Request, file: UploadFile = File(...)):
    """매크로 → 텔레그램 사진 중계(캡차 스샷). expect_reply면 답장 라우팅 대상으로 등록."""
    _recv = time.time()                       # #124 수신 시각(사진은 업로드를 다 받은 뒤 — FastAPI 가 먼저 읽는다)
    tenant = check_api_key(request)
    if not tenant:
        # ★차단 테넌트 사진은 구별되는 403 (2026-09-24 TG7)★ — 예전 _require_api_key 는 detail 없는 "Forbidden" 이라
        #   키 오설정 PC 와 못 갈랐다. 차단이면 사진은 안 보낸다(⛔ 정지 안내는 텍스트 창구만) + reason:"blocked".
        if _tg_blocked_tenant(request):
            return _tg_blocked_resp()
        raise HTTPException(status_code=403)
    chat = tenant_chat_id(tenant)
    if not (tg_enabled() and chat):
        return JSONResponse({"ok": False, "reason": "disabled"}, status_code=503)
    form = await request.form()
    caption = str(form.get("caption") or "").strip()[:800]
    expect_reply = str(form.get("expect_reply") or "").lower() in ("1", "true", "yes")
    raw = await file.read(8 * 1024 * 1024 + 1)       # ★상한+1 만 읽는다 (2026-09-23)★
    if not raw or len(raw) > 8 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="이미지 크기 오류")
    name = clean_pc_id(pc_id)
    # ★사진도 음소거 규칙을 탄다 — 명시적으로 (2026-09-24 주인님 «캡차는 항상 올리기»)★ 예전엔 사진 창구에 음소거 확인이
    #   아예 없어서 캡차가 ★우연히★ 나갔다. 이제 _tg_hard 한 곳: expect_reply(캡차)·⛔/🚨 캡션·hard 는 늘 나가고, 나머지 사진은
    #   음소거면 텍스트와 같은 200 muted(매크로 호출부는 캡차 expect_reply=1 하나뿐 — 2026-09-24 lc/config.py:4504).
    _phard = _tg_hard(caption, form.get("hard"), expect_reply)
    _retired = ns(tenant, pc_id) in RETIRED_PCS          # B-TG5 — 텍스트와 같은 규칙(캡차·강제는 보낸다, 행은 안 만든다)
    if _retired and not _phard:
        return _tg_retired_skip(ns(tenant, pc_id), f"{caption} (사진)" if caption else "(사진)")
    if _retired:
        _mark_retired_seen(ns(tenant, pc_id))
    _left = 0 if _phard else _tg_muted(tenant, pc_id)
    if _left > 0:
        return await _tg_mute_skip(tenant, pc_id, name, f"{caption} (사진)" if caption else "(사진)", _left)
    # 캡션 뒤에 «(사진)» — 팜뷰 alarmvoice.summarize 가 «(» 에서 자르므로 앞에 두면 캡션이 통째로 사라진다
    _res: dict = {}
    _tok = _TG_RES.set(_res)
    try:
        mid = await tg_send_photo(chat, f"{name} | {caption}" if name else caption, raw)
    finally:
        _TG_RES.reset(_tok)
    if not _retired:                      # B-TG5
        await _alarm_event(tenant, name, f"{caption} (사진)" if caption else "(사진)", tg_failed=mid is None,
                           timing=_alarm_timing(form.get("t0"), _recv, time.time(), _res.get("date")))
    if mid is None:
        return JSONResponse({"ok": False, "reason": "send_failed"}, status_code=502)
    if expect_reply:
        await tg_map_put(mid, ns(tenant, pc_id), chat)
    return JSONResponse({"ok": True, "message_id": mid})


@app.get("/command/{pc_id}")
async def poll_command(pc_id: str, request: Request):
    tenant = _require_api_key(request)
    mark_seen(ns(tenant, pc_id))   # ★어떤 요청이든 = 그 PC 프로세스가 살아있다는 증거★
    cmd = await get_pending_command(ns(tenant, pc_id), all_key=ns(tenant, "all"))
    for _ in range(5):              # ★배달 문★(pin_reset·#276 정지) — 못 넘으면 취소하고 다음 것(한 요청에 최대 5건 건너뜀)
        if not await _drop_undeliverable(tenant, pc_id, cmd):
            break
        cmd = await get_pending_command(ns(tenant, pc_id), all_key=ns(tenant, "all"))
    if cmd and await _drop_undeliverable(tenant, pc_id, cmd):
        cmd = None                  # 5건 넘게 밀려 있으면 이번엔 안 준다(다음 폴링에서 이어서 거른다)
    if cmd:
        # ★WS 가 끊겨 폴링으로 받아가는 경로★ — DB 는 마스킹돼 있으므로 여기서 다시 채운다
        # (안 채우면 매크로가 '***' 를 파섹 비번으로 입력해 로그인 실패)
        cargs = await enrich_cmd_args(tenant, pc_id, cmd["command"], cmd["args"] or {})
        return JSONResponse({"command": cmd["command"], "args": cargs, "id": cmd["id"]})
    return JSONResponse({"command": None})


async def _cmd_belongs_to(cmd_id: int, tenant: str) -> bool:
    """명령 id의 소유 테넌트 확인(단건 DB 조회) — 타 테넌트 명령 ack/취소 차단.
    ※최근 N건 창 스캔 방식은 창 밖의 오래된 pending 명령 ack가 404 → 무한 재실행이 되므로 금지."""
    pc = await get_command_pc(cmd_id)
    return pc is not None and ns_of(pc) == tenant


async def _updater_cmd_belongs_to(cmd_id: int, tenant: str) -> bool:
    pc = await get_updater_command_pc(cmd_id)
    return pc is not None and ns_of(pc) == tenant


ACK_DROP_STATUSES = ("cancelled", "rejected")   # 통합 2026-09-12 — CONTRACTS_대시보드 #1

# ══════════════════════════════════════════════════════════════════════════════
# ★사고 667 (2026-09-29 PC-09) — 「본인 확인 필요」 계정은 사람 몫★
#   런처 [본인 확인] 은 주인님만 할 수 있다. 매크로는 알람을 한 번 내고, 그 계정으로 오는 ★자동★ 명령을
#   ack {"status":"cancelled","why":"… 본인 확인 필요(사고 667) …"} 로 접는다(lc loot.IDVERIFY_HOLD_TAG).
#   서버는 그걸 몰라 ⛔ 「▶시작 뒤 7분째 사냥이 안 잡힙니다」 + 🔭 버그스샷 알람을 또 냈다(한 사람 몫에 5통).
#   → 표식 ack 를 받으면 그 물리 PC 에 보류를 걸고: 순환은 ★조용히★(routine) 멈추고, 스카우터는 그 PC 를 안 본다.
#   ★푸는 손잡이★ = 사람 ▶시작 · 사람 전환(_dispatch_macro_command). 재배포해도 남게 설정 `idverify_hold`.
# ══════════════════════════════════════════════════════════════════════════════
IDVERIFY_HOLD_TAG = "본인 확인 필요(사고 667)"      # = lc loot.IDVERIFY_HOLD_TAG (CONTRACTS_대시보드 §16)
IDVERIFY_CLEAR_CMDS = ("start",) + BAN_SWITCH_CMDS
_IDV_HOLD: dict = {}                                 # ns(tenant, 물리 PC) -> {"pc","why","at"}
_IDV_LOADED = [False]


async def _idv_load() -> None:
    if _IDV_LOADED[0]:
        return
    _IDV_LOADED[0] = True
    try:
        raw = await get_setting("idverify_hold")
        d = json.loads(raw) if raw else {}
        if isinstance(d, dict):
            _IDV_HOLD.update({str(k): v for k, v in d.items() if isinstance(v, dict)})
    except Exception as e:
        print(f"[667] 본인 확인 보류 복원 실패(빈손으로): {e}", flush=True)


async def _idv_save() -> None:
    try:
        await set_setting("idverify_hold", json.dumps(_IDV_HOLD, ensure_ascii=False))
    except Exception as e:
        print(f"[667] 본인 확인 보류 저장 실패(메모리엔 있음): {e}", flush=True)


def _idv_held(tenant: str, pc_id: str) -> "dict | None":
    try:
        return _IDV_HOLD.get(ns(tenant, _base_pc(pc_id)))
    except Exception:
        return None


def _idv_stop_msg(pc_id: str) -> str:
    return (f"계정{_rot_acct_no(pc_id)} 본인 확인 필요 — 순환 멈춤 "
            f"(사고 667 · 사람 몫, 매크로가 이미 알렸습니다 · 사람 ▶시작/전환이 풉니다)")


async def _idv_hold_set(tenant: str, pc_id: str, why: str) -> None:
    await _idv_load()
    base = _base_pc(pc_id)
    key = ns(tenant, base)
    _IDV_HOLD[key] = {"pc": clean_pc_id(pc_id), "why": str(why)[:200],
                      "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    await _idv_save()
    if _ROT.get(key) is not None:
        await _rot_stop(tenant, base, _idv_stop_msg(pc_id), routine=True)


IDVERIFY_REMIND_S = 12 * 3600      # 보류가 12시간 살아 있으면 ★한 번★ 텔레그램(다시 안 보냄 — 보류마다 reminded)


async def _idv_remind(tenant: str, now: float) -> list:
    """사고 667 — 본인 확인 보류가 12시간째면 한 번 알린다. ★보낸 것만★ reminded 로 적는다(실패·음소거면 다음 틱에 다시)."""
    await _idv_load()
    sent = []
    chat = tenant_chat_id(tenant)
    if not (tg_enabled() and chat):
        return sent
    for key, h in list(_IDV_HOLD.items()):
        t, base = split_ns(key)
        if t != tenant or not isinstance(h, dict) or h.get("reminded"):
            continue
        try:
            at = datetime.strptime(str(h.get("at")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            continue
        age = now - at
        if age < IDVERIFY_REMIND_S or _tg_muted(tenant, base) > 0:
            continue
        text = (f"{base} 계정{_rot_acct_no(h.get('pc'))} 본인 확인 대기 {int(age // 3600)}시간째 "
                f"— 런처 [본인 확인] 은 사람 몫 (사고 667 · 사람 ▶시작/전환이 풉니다)")
        try:
            mid = await tg_send_text(chat, f"{base} | ⏰ {text}")
        except Exception as e:
            print(f"[667] 텔레그램 실패: {e}", flush=True)
            mid = None
        if mid is None:
            continue
        h["reminded"] = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        await _idv_save()
        sent.append((base, text))
        try:
            await insert_log(ns(tenant, base), "warn", f"[알람] {base} | ⏰ {text}")
        except Exception:
            pass
    return sent


async def _idv_hold_clear(tenant: str, pc_id: str, command: str) -> None:
    await _idv_load()
    if _IDV_HOLD.pop(ns(tenant, _base_pc(pc_id)), None) is None:
        return
    await _idv_save()
    try:
        await insert_log(ns(tenant, clean_pc_id(pc_id)), "info",
                         f"[명령] 사람 {command} — 본인 확인 보류(사고 667) 풀림")
    except Exception:
        pass


@app.post("/command/{pc_id}/ack/{cmd_id}")
async def ack_cmd(pc_id: str, cmd_id: int, request: Request):
    """매크로의 ack. ★통합 2026-09-12 (CONTRACTS_대시보드 #1)★ 본문은 선택 —
    {"status":"acked"|"cancelled"|"rejected", "why":"..."}. 없으면 예전처럼 acked.
    cancelled/rejected 는 pending ★또는 acked★ 일 때 상태를 바꾼다(B-CQ2 2026-09-23 — 매크로는 받자마자 ack) —
    매크로가 오버라이드로 큐를 버리거나 「이전 명령 처리 중」으로 거부한 것이 이력에 ⛔ 로 보인다.
    예전엔 매크로가 실행 전에 ack 하고 그 뒤 버려도 서버는 acked 뿐이라 ★유실이 안 보였다★."""
    tenant = _require_api_key(request)
    if not await _cmd_belongs_to(cmd_id, tenant):
        raise HTTPException(status_code=404)
    status, why = "acked", ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            status = str(body.get("status") or "acked").strip().lower()
            why = str(body.get("why") or "")[:200]
    except Exception:
        pass
    if status in ACK_DROP_STATUSES:
        # ★B-CQ2 (2026-09-23) acked 에서도 내린다★ — 매크로는 ★받자마자★ ack 하고(report_module
        #   on_message) 실행 전에 버리거나 거부하면 그 뒤에 cancelled/rejected 를 보낸다. pending 만
        #   받으면 그 통지가 전부 no-op 이라 CONTRACTS_대시보드 #1 의 ⛔ 가 한 번도 안 떴다.
        #   대시보드 ✕(cancel_cmd) 는 그대로 pending 만 — 매크로가 가진 걸 사람이 「취소됨」 으로 못 덮는다.
        ok = await cancel_command(cmd_id, allow_acked=True)
        try:
            await insert_log(ns(tenant, clean_pc_id(pc_id)), "warning",
                             f"[명령] 매크로가 #{cmd_id} 를 {status} 로 돌려보냈다 — {why or '사유 없음'}")
        except Exception as e:
            print(f"[ack] 취소 기록 실패(무시): {e}")
        if IDVERIFY_HOLD_TAG in why:
            try:
                await _idv_hold_set(tenant, pc_id, why)       # 사고 667 — 순환 조용히 멈춤 · 스카우터 제외
            except Exception as e:
                print(f"[667] 보류 걸기 실패(무시): {type(e).__name__}: {e}", flush=True)
    else:
        status = "acked"
        ok = await ack_command(cmd_id)
    # 내역 브로드캐스트
    await _push_cmd_history(tenant)
    return JSONResponse({"ok": ok, "status": status if ok else None})


@app.delete("/commands/{cmd_id}")
async def cancel_cmd(cmd_id: int, request: Request):
    """pending 명령 취소 (dashboard용)"""
    tenant = _require_session(request)
    if not await _cmd_belongs_to(cmd_id, tenant):
        raise HTTPException(status_code=404)
    # ★B-CQ10 (2026-09-23) WS 로 이미 보낸 명령은 「취소됨」 이라 말하지 않는다★ — 매크로 ack 가
    #   오기 전까지 행은 pending 이라 예전엔 ok:true(✕ 명령 취소됨) 였지만 매크로는 이미 갖고 있다.
    #   행은 그대로 두고(ack 가 오면 acked — 이력이 사실대로) delivered 를 돌려준다 → 화면은 「정지로 끊으세요」.
    if cmd_id in _CMD_DELIVERED:
        return JSONResponse({"ok": False, "delivered": True,
                             "why": "이미 매크로에 전달됨 — 정지 명령으로 끊으세요"})
    ok = await cancel_command(cmd_id)
    await _push_cmd_history(tenant)
    return JSONResponse({"ok": ok, "delivered": False})


# ─────────────────────────────────────────────────────────────────────────────
# Updater API (API key auth) — 업데이터 데몬이 호출
# ─────────────────────────────────────────────────────────────────────────────

# ══════════════════════════════════════════════════════════════════════════════
# 업데이터 원격 로그 (2026-08-20 신설)
# ══════════════════════════════════════════════════════════════════════════════
# ★왜 (PC-23 실사고)★
#   매크로가 죽으면 그 PC 는 완전 실명이 된다. 업데이터는 macro_state 한 칸만 보내고
#   자기 로그는 C:\auto\updater.log 에만 남기니, "되살리려 했나 / 왜 실패했나" 를 볼
#   방법이 없었다. 업데이터도 로그를 올리게 하고, 대시보드에서 매크로 로그와 같이 본다.
#
# ★저장은 기존 logs 표를 그대로 쓴다 — 키만 다르게★
#   "PC-01" → "PC-01.upd" 로 접미사를 붙여 같은 표에 넣는다. 새 표를 만들지 않으므로
#   스키마 변경도, insert_log 의 3000줄 자동 정리도 그대로 따라온다(PC당 3000 + 업데이터
#   3000 으로 자연히 분리된다 — 한쪽 폭주가 다른 쪽을 밀어내지 않는다).
#
# ★멀티계정 접미사는 벗긴다★ — 매크로 pc_id 는 PC-20b/c/d 로 갈라지지만 업데이터는
#   물리 PC 당 하나뿐이다. _base_pc 로 접어야 b/c/d 계정 어느 카드에서 열어도 같은
#   업데이터 로그가 보인다.
UPD_LOG_SUFFIX    = ".upd"
UPD_LOG_BATCH_MAX = 50        # 배치당 최대 줄 수(클라는 25씩 보낸다 — 여유분)
UPD_LOG_TS_SKEW   = 86400.0   # 클라 시각을 믿는 범위(초). 벗어나면 수신 시각을 쓴다


def _upd_log_key(tenant: str, pc_id: str) -> str:
    """업데이터 로그 저장 키. 'PC-20b' → 'PC-20.upd' (테넌트 네임스페이스 포함)."""
    return ns(tenant, _base_pc(clean_pc_id(pc_id)) + UPD_LOG_SUFFIX)


@app.post("/updater/log/{pc_id}")
async def receive_updater_logs(pc_id: str, request: Request):
    """업데이터가 보내는 로그 배치 수신 (API키 인증).

    ★매크로용 /log/ 와 일부러 분리했다★ — 그쪽 수신부는 메시지에 "[BOOT" 가 있으면
      계정 자동순환 상태기계(_rot_note_boot)를 건드린다. 업데이터 부팅은 매크로 부팅이
      아니므로 그 경로를 절대 타면 안 된다. 여기는 순수 저장만 한다.
    """
    tenant = _require_api_key(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON 파싱 실패")
    logs = data.get("logs")
    if not isinstance(logs, list):
        raise HTTPException(status_code=400, detail="logs 는 리스트여야 함")
    key = _upd_log_key(tenant, pc_id)
    now = time.time()
    n = 0
    for entry in logs[:UPD_LOG_BATCH_MAX]:
        if not isinstance(entry, dict):
            continue
        level   = str(entry.get("level", "info"))[:10]
        message = str(entry.get("message", ""))[:500]
        if not message:
            continue
        # ★클라가 찍은 시각을 그대로 쓴다★ — 배치는 20초~5분씩 묶여서 온다. 수신 시각으로
        #   적으면 한 배치가 통째로 같은 시각이 되어 사고 순서를 못 읽는다.
        #   단 시계가 어긋난 PC(부팅 직후 NTP 전 등)의 값을 그대로 믿으면 로그가 1970년이나
        #   2030년으로 튀어 목록에서 사라진다 → 하루 이상 어긋나면 수신 시각으로 대체.
        created = None
        try:
            t = float(entry.get("ts") or 0)
            if t > 0 and abs(now - t) <= UPD_LOG_TS_SKEW:
                # ★B-DB2 (2026-09-23)★ 미래는 지금으로 누른다 — 시계가 빠른 PC 한 대의 줄이 FV
                #   전역 커서(next_since)를 미래로 밀어 ★함대 전체 로그가 그 시각까지 안 보였다★.
                created = datetime.fromtimestamp(min(t, now), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
                # ★B-FV3 (2026-09-23)★ FV 폴링이 이미 지나간 시각이면 그 위 끝으로 올린다 —
                #   20초 배치의 줄은 대개 커서보다 옛날이라 `> since` 에 영영 안 걸렸다. 올려도
                #   id 순서(=업데이터가 찍은 순서)는 그대로다. 원래 시각은 줄 끝에 남긴다.
                if created < _FV_HORIZON_HI[0]:
                    message = f"{message} (찍힘 {created[11:]}Z)"
                    created = _FV_HORIZON_HI[0]
        except Exception:
            created = None
        # ★B-FV3 보강 (2026-09-23 병합 반증) 시각을 정한 뒤 커밋까지 「진행 중」 으로 걸어 둔다★ — insert_log 를
        #   기다리는 사이 FV 폴링이 위 끝을 올리고 커서를 이 줄 시각 너머로 내주면, 뒤늦게 커밋된 줄은
        #   `> since` 에 영영 안 걸렸다. 폴링은 걸린 시각 중 가장 이른 것 ★미만★ 까지만 내준다(fv_events).
        #   시각 결정 → 등록 사이에 await 가 없어야 한다(한 틱 안에서 원자적).
        _fl = created or datetime.now(timezone.utc).strftime(_FV_TS_FMT)
        _FV_INFLIGHT.append(_fl)
        try:
            await insert_log(key, level, message, created_at=created)
        finally:
            _FV_INFLIGHT.remove(_fl)
        n += 1
    return JSONResponse({"ok": True, "count": n})


@app.get("/updater/logs/{pc_id}")
async def updater_logs(pc_id: str, request: Request):
    """대시보드가 읽는다 (세션 인증)."""
    tenant = _require_session(request)
    return JSONResponse({"logs": await get_logs(_upd_log_key(tenant, pc_id), limit=1000)})


@app.post("/updater/status/{pc_id}")
async def updater_report_status(pc_id: str, request: Request):
    tenant = _require_api_key(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON 파싱 실패")
    nspc = ns(tenant, pc_id)
    # ★B-DB5 (2026-09-23)★ 은퇴 id 의 업데이터 보고 — /report 처럼 수신을 한 번 적는다.
    #   ★저장은 한다★: 업데이터 상태는 물리 PC 것이라 형제 카드(PC-07b 등)가 이 행으로 조인한다
    #   (_build_full_state_inner 의 ukey). 은퇴 id 의 ★카드만★ 아래 「업데이터 단독」 갈래에서 안 만든다.
    if nspc in RETIRED_PCS:
        _mark_retired_seen(nspc)
    data["pc_id"] = nspc
    await upsert_updater_status(nspc, data)
    await push_state(tenant)
    return JSONResponse({"ok": True})


@app.get("/updater/command/{pc_id}")
async def updater_poll_command(pc_id: str, request: Request):
    tenant = _require_api_key(request)
    pc_id = _base_pc(clean_pc_id(pc_id))   # ★B-CQ12★ 업데이터 큐 키 = 물리 PC(보내는 쪽과 같은 규칙)
    _key = ns(tenant, pc_id)
    _quiet = (time.monotonic() - _FV_LAST_SEEN[0]) > FV_QUIET_SEC
    cmd = None
    for _ in range(6):
        _unk: list = []
        cmd = await get_pending_updater_command(_key, all_key=ns(tenant, "all"), unknown_out=_unk, fv_quiet=_quiet)
        for _x in _unk:      # ★팜뷰가 집고 ack 없음 → 실행됐는지 모름 (배포 반증 3차 #1)★ — 업데이터엔 안 준다, 사람이 본다
            _fv_q_drop_ucmd(_x["id"])
            try:
                await insert_log(_key, "WARNING",
                                 f"[팜뷰] 업데이터 명령 {_x['command']}(#{_x['id']}) — 팜뷰가 집었는데 결과가 안 왔습니다. "
                                 f"실행됐는지 모름 → 다시 보내지 않았습니다(필요하면 다시 누르십시오)")
            except Exception:
                pass
        if not cmd:
            break
        _cmdname = str(cmd.get("command") or "")
        # ★팜뷰가 이 PC 에서 같은 종류의 더 새 명령을 집었다 (반증 B1)★ — 이 옛 행은 영영 못 받는다. 대기로 두면
        #   get_pending 이 늘 가장 옛 행을 주므로 이 PC 의 큐 머리를 10분 막는다(2차 F1b) → superseded 로 치우고 다음 행.
        if _updcmd_fv_newer(_key, _cmdname, cmd["id"]) and cmd.get("pc_id", _key) == _key:
            await supersede_updater_command(cmd["id"])
            cmd = None
            continue
        # ★한 명령은 한 길로만 (2026-09-23 팜뷰 반증 #1)★ — 팜뷰가 먼저 집은 것은 주지 않고, 여기서 주는
        #   것은 팜뷰 큐에서 뺀다. 판정과 표시는 await 없이 한 번에(_updcmd_take) — 두 폴링이 끼어들 틈이 없다.
        _prev = _UPDCMD_OWNER.get(cmd["id"])
        if not _updcmd_take(cmd["id"], "updater", pc_key=_key, command=_cmdname):
            cmd = None
            break
        # ★집은 뒤 DB 를 다시 본다 (배포 반증 3차 #5)★ — get_pending 을 기다리는 사이 팜뷰가 집고 ok ack 까지 했으면
        #   (재배포가 겹친 두 인스턴스처럼 소유 표가 서로 안 보일 때도) 행은 이미 fv_claimed/fv_done 이다. 대기가
        #   아니면 주지 않는다 — 판정·표시는 위 _updcmd_take 가 먼저 했으니 이 await 사이 팜뷰 쪽도 이 행을 못 집는다.
        try:
            _st = await updater_command_status(cmd["id"])
        except Exception:
            _st = "pending"
        if _st != "pending":
            if _prev is None and _UPDCMD_OWNER.get(cmd["id"]) == "updater":
                _UPDCMD_OWNER.pop(cmd["id"], None)
            if (_UPDCMD_UP_PC.get((_key, _cmdname)) or (None,))[0] == cmd["id"]:
                _UPDCMD_UP_PC.pop((_key, _cmdname), None)
            cmd = None
            continue
        break
    if cmd:
        # ★내준 시각 (v2 반증 1부 B)★ — ack 가 사라진 사이 같은 종류를 또 눌러도 이 행을 superseded 로 안 찍게(DB 라 재배포에도)
        try:
            await mark_updater_handed(cmd["id"])
        except Exception as e:
            print(f"[updater] 내준 시각 기록 실패 #{cmd['id']}: {e}")
        return JSONResponse({"command": cmd["command"], "args": cmd.get("args", {}), "id": cmd["id"]})
    return JSONResponse({"command": None})


async def _upd_has_live_sibling(tenant: str, base: str) -> bool:
    """★B-CQ12 보강 (2026-09-23)★ 물리 PC base 의 계정 카드(base+b/c/…) 중 은퇴 안 했고 카드 행(pc_status)이
    있는 것이 하나라도 있으면 True — 그 PC 의 업데이터는 아직 쓰인다(형제 카드가 업데이터 행을 조인, B-DB5)."""
    for sfx in ACCT_SUFFIX:
        k = ns(tenant, base + sfx)
        if k in RETIRED_PCS:
            continue
        try:
            if await get_status(k) is not None:
                return True
        except Exception:
            continue
    return False


@app.post("/updater/command/{pc_id}")
async def dashboard_send_updater_command(pc_id: str, request: Request):
    tenant = _require_session(request)
    # ★브로드캐스트 차단 [A7] (2026-09-11 전수조사)★ — 매크로 큐(`/command/{pc}`)
    #   에는 이 가드가 있는데 ★업데이터 큐에는 한 줄도 없었다.★
    #   `get_pending_updater_command` 가 all_key 를 지원하므로 `/updater/command/all`
    #   한 번이면 폴링 창에 걸린 업데이터 전부가 그 명령을 집는다.
    #   update 는 stop_macro→start_macro 라 ★사냥이 끊긴다★ — 매크로 쪽보다 반경이 크다.
    if str(pc_id).strip() in _BROADCAST_IDS:
        raise HTTPException(
            status_code=400,
            detail="브로드캐스트 명령은 막혀 있습니다(A7) — PC 를 하나씩 지정하십시오")
    # ★B-CQ12 (2026-09-23) 업데이터 큐 키는 물리 PC★ — 업데이터는 PC 당 하나라 base id 로 폴링한다.
    #   'PC-20b' 로 넣으면 아무도 안 집어 가는 행이 된다(화면은 baseId 로 보내지만 API 는 안 접었다).
    #   은퇴한 물리 PC 에는 넣지 않는다 — 조용히 쌓이는 대신 이유를 돌려준다.
    pc_id = _base_pc(clean_pc_id(pc_id))
    # ★B-CQ12 보강 (2026-09-23 병합 반증) 「은퇴한 PC」 = base 와 형제 카드가 ★전부★ 은퇴(또는 살아 있는 카드 0장)★ —
    #   base id(PC-20) 는 ★계정1 카드★ 이기도 하다. 계정1 만 은퇴하고 PC-20b 가 도는 PC 는 순환(_rot_acct_excluded)도
    #   B-DB5(형제 카드가 업데이터 행을 계속 조인)도 정상으로 보는데, 초판은 base 만 보고 그 PC 의 업데이트를 410 으로 막았다.
    if ns(tenant, pc_id) in RETIRED_PCS and not await _upd_has_live_sibling(tenant, pc_id):
        raise HTTPException(status_code=410, detail=f"은퇴한 PC 입니다({pc_id}) — 업데이터 명령을 넣지 않았습니다")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON 본문이 필요합니다")
    # ★배포 반증 2차 F6★ 배열 본문·목록 command 가 500 이었다
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON 객체가 필요합니다")
    command = body.get("command")
    if not command or not isinstance(command, str) or len(command) > 64:
        raise HTTPException(status_code=400, detail="command 필드(글자) 필요")
    if not isinstance(body.get("args", {}) or {}, dict):
        raise HTTPException(status_code=400, detail="args 는 객체여야 합니다")
    cmd_id = await insert_updater_command(ns(tenant, pc_id), command, body.get("args", {}))
    # ★팜뷰 큐에도 같이 넣는다(2026-09-22, 폴백 겸용)★ — 위 insert_updater_command 는
    #   그대로 둔다(기존 길이 그대로 살아 있어야 팜뷰가 60초 안에 못 받아가도 안전하다).
    #   여기는 ★덮어쓰기★(PC당 최신 1건) — 세 호출부(카드 메뉴·스프레드행·다중선택)가
    #   전부 이 한 엔드포인트로 모이므로 여기 한 곳만 고치면 셋 다 커버된다.
    _fv_act = FV_UPDCMD_ACT.get(str(command))
    if _fv_act:
        _fv_updcmd_push(tenant, pc_id, _fv_act, ucmd_id=cmd_id)
    return JSONResponse({"ok": True, "id": cmd_id})


@app.get("/updater/commands/recent")
async def dashboard_recent_updater_commands(request: Request, limit: int = 60):
    """★업데이터 명령 큐 조회 (2026-08-22 사고 146)★
    /commands/recent 는 ★매크로 큐★ 만 본다. 업데이터 큐는 여태 밖에서 볼 수가 없어서
    "업데이트를 눌러도 안 한다" 를 확증도 반증도 못 했다. 이게 그 눈이다."""
    tenant = _require_session(request)
    limit = max(1, min(int(limit or 60), 300))
    # ★테넌트 격리★ — main 은 접두어가 없으므로 LIKE 로는 못 좁힌다(남의 테넌트가 샌다).
    #   넉넉히 받아서 ns_of() 로 거른 뒤 limit 만큼만 돌려준다.
    raw = await recent_updater_commands(min(limit * 6, 1200))
    out = []
    for r in raw:
        key = str(r.get("pc_id") or "")
        t, pid = split_ns(key)
        if t != tenant:
            continue
        r["pc_id"] = pid
        out.append(r)
        if len(out) >= limit:
            break
    return JSONResponse({"commands": out})


@app.post("/updater/command/{pc_id}/ack/{cmd_id}")
async def updater_ack_command(pc_id: str, cmd_id: int, request: Request):
    tenant = _require_api_key(request)
    if not await _updater_cmd_belongs_to(cmd_id, tenant):
        raise HTTPException(status_code=404)
    ok = await ack_updater_command(cmd_id)
    return JSONResponse({"ok": ok})


# ─────────────────────────────────────────────────────────────────────────────
# Bug API — 스크린샷 업로드/조회/삭제
# ─────────────────────────────────────────────────────────────────────────────

def _list_bug_files(tenant: str, pc_id: Optional[str] = None) -> list[dict]:
    """버그스샷 목록 {filename,size} 최신순. pc_id 를 주면 그 ★물리 PC★ 것만.
    (2026-09-12) 훑기는 _bug_scan 캐시로. 세는 규칙·순서·모양은 그대로다."""
    result = []
    _bp = _base_pc(pc_id) if pc_id else None
    for fname, size in _bug_scan(tenant):
        if pc_id:
            m = re.match(r'^(.+?)_\d{8}_\d{6}_', fname)
            # ★★베이스끼리 비교한다 (2026-08-23)★★ — 예전엔 정확일치라
            #   `PC-24b` 로 물어보면 `PC-24_...` 파일이 하나도 안 걸렸다.
            #   묻는 쪽이 접미사를 달고 오든 아니든, 스샷은 그 PC 의 것이다.
            if not m or _base_pc(m.group(1)) != _bp:
                continue
        result.append({"filename": fname, "size": size})
    return result


# ── 버그스샷 자동 정리 ──────────────────────────────────────────────────────
# 정리 장치가 없어서 무한정 쌓였다(2026-07-30 실측 1032장 → 하루 만에 다시 835장).
# 디스크만 먹는 게 아니라 목록 API·대시보드 뱃지가 전부 느려진다.
# ★학습 크롭(ocrlearn_*)은 따로 더 넉넉히 잡는다★ — 그건 '모아야 뱅크가 채워지는'
#   자산이라 사고 증거와 같은 잣대로 지우면 안 된다.
_BUG_NAME_SAFE = re.compile(r"[^A-Za-z0-9가-힣._\-]")   # 업로드 파일명 허용 문자(2026-09-23)
BUG_KEEP_PER_PC = 40        # PC당 일반 스샷(사고 증거) 보관 수
BUG_KEEP_LEARN  = 120       # PC당 학습 크롭(ocrlearn_/ocrdiff_) 보관 수


# ── #271 (2026-09-27 주인님 「버그 이미지 쓸모없이 쌓인다」) — 개수만이 아니라 ★나이★ 로도 ──────────
#   개수 상한(40/120)만 있으니 PC·접미사(b/c/d)마다 꽉 찬 채로 머물렀다(/health bug_files 730).
#   ★무엇을 누가 여는지 잰 뒤 정했다(2026-09-27 ops 전수)★:
#     · 사고 증거 — alarmshot 최신 6, bugpull 최신 12, bugshots 20. 48시간 지나면 지운다(최신 6장은 남김).
#     · 수확 재료(plrowfull·profcardN·autorowN·plrowmissN·*_CAND·flyout) — plrow_harvest 최신 6,
#       profcard_fill 은 계정마다 최신 한 장을 ★나이와 무관하게★ 찾는다 → (그 PC, 그 종류) 최신 6장은 영구.
#     · 학습 크롭(ocrlearn_·ocrdiff_·oddfail_) — 120장 + 7일. (ocrdiff·oddfail 은 올라올 때 OCR 큐에 복사돼 따로 산다)
#     · 핀(POST /bugs/pin/{fn}) 은 절대 안 지운다.
#   ★이름 정렬 = 시간 정렬★ (서버가 붙인 {pc}_{YYYYMMDD}_{HHMMSS}_ — mtime 은 볼륨 이전 때 무너진다).
BUG_INCIDENT_KEEP_S = 48 * 3600
BUG_INCIDENT_MIN = 6               # 나이와 무관하게 남기는 최신 사고 증거 수(alarmshot --n 6)
BUG_HARVEST_KEEP = 6               # (PC, 종류)마다 남기는 최신 수확 재료 수(plrow_harvest 최신 6)
BUG_LEARN_KEEP_S = 7 * 86400
BUG_SWEEP_S = 1800.0               # 전체 훑기 간격 — 첫 훑기는 부팅 뒤 이만큼 지나서(그 사이 /diag/bugs_prune 로 미리 본다)
_BUG_TS_RE = re.compile(r"^.+?_(\d{8})_(\d{6})_")
_BUG_PINS: set = set()
_BUG_PINS_LOADED = [False]
# ★종류는 매크로와 ★한 표★ — server/bug_kinds.py = lc/bug_kinds.py 의 거울(tests/test_bug_kinds_mirror.py 가 표를 글자 대조)★
#   (반증 2026-09-27) 서버가 따로 정규식을 두자 `lcNN-switch-pl2-login-id-fail` 이 수확으로 묶여 5시간 안에 지워졌고
#   `dropdown-fail` 은 사고로 묶였다. 매크로가 무엇을 올리는지 정하는 그 표로 보관 무리도 정한다.
#   upload-harvest → 수확(최신 6, tag 마다) · upload-learn·local-learn → 학습(120+7일) · 그 밖 → 사고(48시간).
import bug_kinds as BUGK                                   # noqa: E402
_BUG_TAG_RE = re.compile(r"^(.+?)_(\d{8})_(\d{6})_(.+)$")


def _bug_tag(fname: str) -> str:
    """서버 이름 `{pc}_{ts}_{원래이름}` 에서 표가 보는 tag. 원래 이름도 `{pc}_{ts}_{tag}` 라 두 겹을 벗긴다."""
    t = fname[:-4] if fname.lower().endswith(".png") else fname
    for _ in range(2):
        m = _BUG_TAG_RE.match(t)
        if not m:
            break
        t = m.group(4)
    return t


def _bug_kind(fname: str) -> tuple:
    """(무리, 묶음 열쇠) — 무리 = harvest | learn | incident. 열쇠 = tag(수확만)."""
    tag = _bug_tag(fname)
    cls = BUGK.classify(tag)
    if cls == "upload-harvest":
        return "harvest", tag
    if cls in ("upload-learn", "local-learn"):
        return "learn", ""
    return "incident", ""


def _bug_age_s(fname: str, now: float):
    """서버가 붙인 첫 시각(업로드 UTC)으로 잰 나이. 못 읽으면 None(= 지우지 않는다)."""
    m = _BUG_TS_RE.match(fname)
    if not m:
        return None
    try:
        t = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
    return now - t


def _bug_prune_plan(files: list, now: float, pins=frozenset()) -> list:
    """★한 PC(업로드 pc_id) 파일들★ → 지울 이름 목록. 순수 함수(시험이 가상 시계로 부른다)."""
    groups: dict = {}
    for f in files:
        kind, key = _bug_kind(f)
        groups.setdefault((kind, key), []).append(f)
    out = []
    for (kind, _key), fs in groups.items():
        fs = sorted(fs)                                    # 이름순 = 오래된 것부터
        if kind == "harvest":
            drop = fs[:-BUG_HARVEST_KEEP]
        elif kind == "learn":
            head = fs[:-BUG_KEEP_LEARN] if len(fs) > BUG_KEEP_LEARN else []
            drop = head + [f for f in fs[len(head):] if (_bug_age_s(f, now) or 0) > BUG_LEARN_KEEP_S]
        else:
            head = fs[:-BUG_KEEP_PER_PC] if len(fs) > BUG_KEEP_PER_PC else []
            rest = fs[len(head):]
            old = [f for f in rest[:-BUG_INCIDENT_MIN] if (_bug_age_s(f, now) or 0) > BUG_INCIDENT_KEEP_S]
            drop = head + old
        out.extend(f for f in drop if f not in pins)
    return out


def _bug_pc_groups(bdir: str) -> dict:
    """폴더 → {업로드 pc_id: [파일]} (.png 만, 서버 이름 형식만)."""
    out: dict = {}
    for f in os.listdir(bdir):
        if not f.endswith(".png"):
            continue
        m = re.match(r"^(.+?)_\d{8}_\d{6}_", f)
        if m:
            out.setdefault(m.group(1), []).append(f)
    return out


def _prune_bugs(bdir: str, pc_id: str, now: Optional[float] = None) -> int:
    """그 PC 것만 정책대로 지운다(업로드 때마다). 지운 수를 돌려준다.
    실패해도 업로드는 성공시킨다 — 정리하다 증거를 못 받는 게 더 나쁘다.
    ★단순 startswith 금지(2026-07-30 리뷰)★ — 'PC-01' 이 'PC-01_sub' 파일을 자기 것으로 세면 최신부터 지워진다.
      목록 API 와 같은 기준: pc_id 뒤에 곧장 타임스탬프."""
    try:
        files = _bug_pc_groups(bdir).get(pc_id, [])
        n = 0
        for f in _bug_prune_plan(files, now or time.time(), frozenset(_BUG_PINS)):
            try:
                os.remove(os.path.join(bdir, f))
                n += 1
            except Exception:
                pass
        return n
    except Exception as e:
        print(f"[bugs] prune 실패(무시): {e.__class__.__name__}: {e}")
        return 0


def _bug_sweep_all(dry: bool = False, now: Optional[float] = None) -> dict:
    """모든 테넌트·모든 PC 를 정책대로. dry=True 면 지우지 않고 무엇을 지울지만 센다."""
    now = now or time.time()
    rep = {"deleted": 0, "bytes": 0, "kept": 0, "by_kind": {}}
    for tenant in sorted(set(TENANTS) | {"main"}):
        bdir = tenant_bugs_dir(tenant)
        if not os.path.isdir(bdir):
            continue
        n_t = 0
        if not dry:                       # 죽은 쓰기의 임시 파일(.part) — 한 시간 넘은 것만
            try:
                for f in os.listdir(bdir):
                    if f.startswith(".") and f.endswith(".part"):
                        fp = os.path.join(bdir, f)
                        if now - os.path.getmtime(fp) > BUG_PART_STALE_S:
                            os.remove(fp)
            except OSError:
                pass
        for _pc, files in _bug_pc_groups(bdir).items():
            drop = set(_bug_prune_plan(files, now, frozenset(_BUG_PINS)))
            rep["kept"] += len(files) - len(drop)
            for f in drop:
                k = _bug_kind(f)[0]
                p = os.path.join(bdir, f)
                try:
                    sz = os.path.getsize(p)
                    if not dry:
                        os.remove(p)
                except Exception:
                    continue
                rep["deleted"] += 1
                rep["bytes"] += sz
                n_t += 1
                d = rep["by_kind"].setdefault(k, {"n": 0, "bytes": 0})
                d["n"] += 1
                d["bytes"] += sz
        if n_t and not dry:
            _bug_cache_bust(tenant)
    return rep


async def _bug_pins_load() -> None:
    """핀 목록을 한 번 읽는다. 못 읽으면 예외 — 부른 쪽은 그 판을 안 지운다(핀을 모르고 지우지 않는다)."""
    if _BUG_PINS_LOADED[0]:
        return
    raw = await get_setting("bug_pins") or "[]"
    _BUG_PINS.update(x for x in json.loads(raw) if isinstance(x, str))
    _BUG_PINS_LOADED[0] = True


DASH_KEEPALIVE_S = 20.0      # #448 — 화면 감시견이 45초 무수신이면 재접속하므로 두 번 연속 빠져야 오탐


async def _dash_keepalive() -> None:
    """★숨은 대시보드에도 ping★ (반증 2026-09-27) — ping 은 _push_state_now 안에서만 났는데 보이는 화면이
    없으면 그 함수가 일찍 돌아가 숨은 소켓엔 아무것도 안 갔다. 죽은 소켓을 화면이 알아채지 못하면
    소리 알림(alert)을 조용히 잃는다. 붙어 있는 테넌트마다 ping 한 통(작다)."""
    while True:
        try:
            await asyncio.sleep(DASH_KEEPALIVE_S)
        except asyncio.CancelledError:
            return
        try:
            for t in sorted({t for _w, t in list(manager.active)}):
                await manager.broadcast(_ping_msg(t), t)
        except Exception:
            pass


async def _bug_sweeper() -> None:
    """30분마다 전체 정리(첫 판은 부팅 30분 뒤)."""
    while True:
        try:
            await asyncio.sleep(BUG_SWEEP_S)
        except asyncio.CancelledError:
            return
        try:
            await _bug_pins_load()
            rep = await asyncio.to_thread(_bug_sweep_all)
            if rep["deleted"]:
                print(f"[bugs] 정리 {rep['deleted']}장 {rep['bytes'] >> 20}MB 남음 {rep['kept']} {rep['by_kind']}", flush=True)
        except Exception as e:
            print(f"[bugs] 정리 판 건너뜀: {e.__class__.__name__}", flush=True)


@app.get("/diag/bugs_prune")
async def diag_bugs_prune(request: Request):
    """[진단] 지금 훑으면 무엇을 지울지(지우지 않는다)."""
    if check_session(request) != "main":
        raise HTTPException(status_code=401)
    await _bug_pins_load()
    rep = await asyncio.to_thread(_bug_sweep_all, True)
    rep["pins"] = sorted(_BUG_PINS)
    return rep


@app.post("/bugs/pin/{filename:path}")
async def bug_pin(filename: str, request: Request, on: int = 1):
    """손으로 핀 — 정리가 절대 안 지운다. on=0 이면 푼다. 핀 목록은 settings `bug_pins` (재배포에도 남는다)."""
    if check_session(request) != "main":
        raise HTTPException(status_code=401)
    fn = os.path.basename(filename)
    if on and not os.path.exists(os.path.join(tenant_bugs_dir("main"), fn)):
        raise HTTPException(status_code=404)
    await _bug_pins_load()
    (_BUG_PINS.add if on else _BUG_PINS.discard)(fn)
    await set_setting("bug_pins", json.dumps(sorted(_BUG_PINS), ensure_ascii=False))
    return {"ok": True, "pinned": fn in _BUG_PINS, "pins": len(_BUG_PINS)}


@app.post("/bugs/{pc_id}")
async def upload_bug(pc_id: str, request: Request, file: UploadFile = File(...)):
    tenant = _require_api_key(request)
    pc_id = clean_pc_id(pc_id)   # 파일명 접두사도 저장 키 소독과 일관
    bdir = tenant_bugs_dir(tenant)
    os.makedirs(bdir, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    orig = os.path.basename(file.filename or "bug.png")
    # ★파일명 화이트리스트 (2026-09-23)★ — 이 이름이 대시보드 onclick 속성에 들어간다.
    #   따옴표 하나로 deleteBug('…') 를 빠져나와 스크립트가 돌았다(encodeURIComponent 는 ' 를 안 바꾼다).
    orig = _BUG_NAME_SAFE.sub("_", orig)[-120:] or "bug.png"
    # ★.png 강제(2026-07-30 리뷰)★ — 목록·뱃지·prune이 전부 .png만 취급하므로,
    #   다른 확장자는 '보이지도 지워지지도 않는' 무한 축적 경로가 된다(볼륨 고갈).
    #   클라이언트는 항상 png를 보내므로 정상 경로엔 영향 없음. 대문자 .PNG는 소문자화.
    if orig.lower().endswith(".png"):
        orig = orig[:-4] + ".png"
    else:
        raise HTTPException(status_code=400, detail="png만 받습니다")
    # 반드시 {pc_id}_{YYYYMMDD}_{HHMMSS}_{orig} 형태로 저장해야 배지/목록이 작동함
    filename = f"{pc_id}_{ts}_{orig}"
    dest = os.path.join(bdir, filename)
    # ★크기 상한(2026-07-27 보안감사): 무제한이면 통짜로 메모리에 올려 OOM,
    #   반복 업로드로 /data를 채워 DB까지 마비시킬 수 있다. 스샷은 1280x720 PNG라 8MB면 충분.★
    content = await file.read(8 * 1024 * 1024 + 1)   # ★넘치는 만큼만 읽는다 (2026-09-23) — 예전엔 통째로★
    if len(content) > 8 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="파일이 너무 큽니다(최대 8MB)")
    try:
        await asyncio.to_thread(_write_cold, dest, content)
    except OSError as e:
        print(f"[bugs] 저장 실패 {filename}: {e.__class__.__name__}: {e}", flush=True)
        raise HTTPException(status_code=500, detail=f"저장 실패: {e.__class__.__name__}")
    # ★#125 (2026-09-24 아이온2)★ 로컬 OCR 불일치 크롭(ocrdiff_·oddfail_)은 곧바로 OCR 판별 큐에도(복사 — 정리와 무관, 실패 무시)
    await _ocr_label.seed_upload_hook(tenant, bdir, filename)
    try:
        await _bug_pins_load()
        _prune_bugs(bdir, pc_id)
    except Exception:
        pass                                # 핀을 모르면 이번엔 안 지운다(다음 업로드·훑기가 한다)
    _bug_cache_bust(tenant)     # ★파일이 바뀌었다 - 개수 캐시를 버린다 (2026-09-10)★
    await push_state(tenant)
    return JSONResponse({"ok": True, "filename": filename})


@app.get("/bugs/download")
async def download_bugs_zip(request: Request, pc_id: Optional[str] = None):
    tenant = _require_session(request)
    # ★CSRF 방어(2026-07-27 보안감사): 이 GET은 '다운로드 후 서버 파일 삭제'라는 파괴적
    #   부수효과가 있는데, 쿠키가 SameSite=Lax라 다른 사이트의 링크·이미지 태그로도 실행된다
    #   (= 링크 한 번에 증거 스샷 전량 소실). 대시보드에서 온 요청만 허용한다.★
    _ref = request.headers.get("referer", "") or request.headers.get("origin", "")
    _host = request.headers.get("host", "")
    # ★호스트는 정확히 같아야 한다 (2026-09-23)★ — 예전엔 부분문자열이라
    #   `https://<우리호스트>.evil.example/` 에서 온 요청이 통과해 스샷이 전부 지워졌다.
    if _host and _ref and _urlparse.urlsplit(_ref).netloc.lower() != _host.lower():
        raise HTTPException(status_code=403, detail="cross-site request rejected")
    if not _ref:      # 링크·이미지 태그 직접 호출(Referer 없음)도 거부
        raise HTTPException(status_code=403, detail="direct request rejected")
    bugs = _list_bug_files(tenant, pc_id)
    if not bugs:
        raise HTTPException(status_code=404, detail="다운로드할 버그 이미지 없음")
    bdir = tenant_bugs_dir(tenant)

    def _build_zip():
        # ★스레드에서 (2026-09-23)★ — 동기 zip 이 이벤트 루프를 수 초 세웠다(60장 2초 실측).
        #   PNG 는 이미 압축돼 있어 DEFLATE 는 시간만 먹는다 → STORED.
        buf = io.BytesIO()
        done = []
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_STORED) as zf:
            for bug in bugs:
                path = os.path.join(bdir, bug["filename"])
                if os.path.exists(path):
                    zf.write(path, bug["filename"])
                    done.append(path)
        return buf.getvalue(), done

    data, downloaded_paths = await asyncio.to_thread(_build_zip)
    # ★응답을 먼저 만든 뒤에 지운다 (2026-09-23)★ — 한글 pc_id 면 헤더 인코딩이 ★파일을 지운 뒤★
    #   UnicodeEncodeError(500)라 스샷만 사라졌다. ASCII 이름 + filename*=UTF-8''.
    zip_name = f"bugs_{pc_id or 'all'}_{int(time.time())}.zip"
    ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", zip_name)
    resp = Response(
        data,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=\"%s\"; filename*=UTF-8''%s"
                 % (ascii_name, _urlparse.quote(zip_name, safe=""))},
    )

    def _remove_all():
        for path in downloaded_paths:
            try:
                os.remove(path)
            except Exception:
                pass
    await asyncio.to_thread(_remove_all)
    # 상태 브로드캐스트 (뱃지 갱신)
    _bug_cache_bust(tenant)     # ★파일이 바뀌었다 - 개수 캐시를 버린다 (2026-09-10)★
    await push_state(tenant)
    return resp


@app.get("/bugs")
async def list_all_bugs(request: Request):
    tenant = _require_session(request)
    return JSONResponse({"bugs": _list_bug_files(tenant)})


@app.get("/bugs/{pc_id}")
async def list_pc_bugs(pc_id: str, request: Request):
    tenant = _require_session(request)
    return JSONResponse({"bugs": _list_bug_files(tenant, pc_id)})


@app.get("/bugs/image/{filename:path}")
async def serve_bug_image(filename: str, request: Request):
    tenant = _require_session(request)
    filename = os.path.basename(filename)
    path = os.path.join(tenant_bugs_dir(tenant), filename)
    if not os.path.exists(path):
        raise HTTPException(status_code=404)
    # ★나가는 바이트 (2026-09-27 /diag/egress 1위: 한 장 ≈1.1MB PNG)★
    #   기본은 ★원본 PNG 그대로★ — bugpull·템플릿 수확은 무손실 픽셀이 필요하다(계정줄 크롭 등).
    #   ?fmt=jpg[&q=40..90][&w=160..1280] 은 ★보기용★ JPEG(실측 1280x720: q80 ≈ 1/9, w640 q70 ≈ 1/33).
    #   이름에 시각이 박혀 파일이 안 바뀐다 → 브라우저가 다시 안 받게 immutable.
    cc = {"Cache-Control": "private, max-age=604800, immutable"}
    fmt = (request.query_params.get("fmt") or "").lower()
    if fmt in ("jpg", "jpeg"):
        try:
            q = min(90, max(40, int(request.query_params.get("q") or 80)))
            w = int(request.query_params.get("w") or 0)
            w = min(1280, max(160, w)) if w else 0
        except ValueError:
            raise HTTPException(status_code=400, detail="q·w 는 정수")
        data = await asyncio.to_thread(_bug_jpeg, path, q, w)
        if data is not None and len(data) < os.path.getsize(path):    # 작은 단색 크롭은 PNG 가 더 작다 → 원본
            return Response(data, media_type="image/jpeg", headers=cc)
        if data is None:
            cc["X-Fmt-Fallback"] = "png"   # 변환 못 함(Pillow 없음·깨진 파일) → 원본을 준다
    return FileResponse(path, media_type="image/png", headers=cc)


def _drop_page_cache(fd: int) -> None:
    """★다 쓴 파일을 페이지 캐시에서 내린다(2026-09-27 /diag/mem +1h: cg_file 17→83MB, 대부분 inactive)★
    Railway 는 컨테이너 메모리(cgroup, 파일 캐시 포함)를 잰다. 버그스샷은 한 번 쓰고 거의 안 읽는다.
    리눅스 밖(시험)은 조용히 넘어간다."""
    try:
        _FADVISE(fd, 0, 0, getattr(os, "POSIX_FADV_DONTNEED", 4))
    except Exception:
        pass


_FADVISE = getattr(os, "posix_fadvise", None) or (lambda *a: None)


BUG_PART_STALE_S = 3600.0          # 이보다 오래된 .part 는 죽은 쓰기의 찌꺼기 — 훑기가 지운다


def _write_cold(dest: str, content: bytes) -> None:
    """★스레드에서★ 임시 이름에 쓰고 → fsync(더러운 페이지는 DONTNEED 가 못 내린다) → 캐시에서 내리고 → os.replace.
    (반증 2026-09-27) 루프가 도는 동안 스레드가 목적지를 바로 열면 목록·보기·OCR 큐 훑기가 0바이트/반쪽 파일을
    봤고, 같은 초 같은 이름 두 업로드가 섞였다. 임시 이름 `.{이름}.{난수}.part` 는 .png 가 아니라 목록·훑기·정리가
    안 본다. 실패(EIO 등)는 삼키지 않는다 — 임시 파일을 지우고 예외를 올린다(업로드는 500)."""
    d, b = os.path.split(dest)
    tmp = os.path.join(d, f".{b}.{uuid.uuid4().hex[:8]}.part")
    try:
        with open(tmp, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
            _drop_page_cache(f.fileno())
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


BUG_JPEG_CACHE_MAX = 16 << 20                # 변환본 캐시 상한(바이트) — 같은 장을 여러 번 열 때만 쓸모
_BUG_JPEG_CACHE: dict = {}                   # (path, mtime, q, w) → bytes (넣은 순서 = 오래된 순)


def _bug_jpeg(path: str, q: int, w: int):
    """★스레드에서★ PNG → JPEG. 실패하면 None(부르는 쪽이 원본으로)."""
    try:
        key = (path, os.path.getmtime(path), q, w)
    except OSError:
        return None
    hit = _BUG_JPEG_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        from PIL import Image
        with Image.open(path) as im:
            im = im.convert("RGB")
            if w and im.width > w:
                im = im.resize((w, max(1, round(im.height * w / im.width))), Image.BILINEAR)
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=q, optimize=True)
        data = buf.getvalue()
    except Exception as e:
        print(f"[bugs] JPEG 변환 실패(원본으로): {os.path.basename(path)}: {e.__class__.__name__}", flush=True)
        return None
    _BUG_JPEG_CACHE[key] = data
    try:                                     # 스레드 여럿이 동시에 — 목록을 떠서 세고, 없으면 넘어간다
        while _BUG_JPEG_CACHE and sum(len(v) for v in list(_BUG_JPEG_CACHE.values())) > BUG_JPEG_CACHE_MAX:
            _BUG_JPEG_CACHE.pop(next(iter(list(_BUG_JPEG_CACHE))), None)
    except (RuntimeError, StopIteration):
        pass
    return data


@app.get("/tenants")
async def list_tenants(request: Request):
    """대시보드 '렌탈 관리' 패널용 (2026-08-06). ★main 세션에만 목록을 준다★ —
    렌탈 세션엔 is_main=false + 빈 목록(다른 지인이 있는지조차 노출 금지).
    비밀번호·api_key는 절대 싣지 않는다(화면에 필요 없음)."""
    tenant = _require_session(request)
    if tenant != "main":
        return JSONResponse({"is_main": False, "tenants": []})
    rows = []
    for name in sorted(t for t in TENANTS if t != "main"):
        info = TENANTS.get(name) or {}
        rows.append({"name": name, "killed": name in KILLED_TENANTS,
                     "expires": info.get("expires") or "", "has_chat": bool(info.get("chat_id"))})
    return JSONResponse({"is_main": True, "tenants": rows})


def _rental_info_txt(tenant: str) -> str:
    """렌탈 설치용 info.txt — ★키·에디션은 채워서, 본인이 넣을 것만 비워서★ 준다.
    (주석은 '=' 없이 쓴다 — 업데이터/매크로 파서가 '='가 있는 줄을 전부 항목으로 읽는다.)"""
    key = (TENANTS.get(tenant) or {}).get("api_key") or ""
    return (
        "pc_id=PC-01\r\n"
        "edition=rental\r\n"
        f"control_api_key={key}\r\n"
        "server=\r\n"
        "password_digits=\r\n"
        "token=\r\n"
        "telegram_chat_id=\r\n"
        "anthropic_api_key=\r\n"
        "gemini_api_key=\r\n"
        "twocaptcha_api_key=\r\n"
        "total_slots=6\r\n"
        "screenshot_key=ctrl+q\r\n"
        "char1=\r\nchar2=\r\nchar3=\r\nchar4=\r\nchar5=\r\nchar6=\r\n"
        "\r\n"
        "[ 채워야 하는 것 ]\r\n"
        "pc_id       컴퓨터마다 다르게 (PC-01, PC-02 ...)\r\n"
        "server      접속하는 게임 서버 이름\r\n"
        "password_digits  퍼플 웹플레이 재접속 PIN\r\n"
        "telegram_chat_id  userinfobot이 알려주는 숫자 (판매자에게도 알려주세요)\r\n"
        "anthropic / gemini / twocaptcha  본인이 발급한 키\r\n"
        "total_slots 돌릴 캐릭터 수 (매뉴얼 2장 참고)\r\n"
        "token 은 비워두세요 (알림은 판매자 봇이 대신 보냅니다)\r\n"
    )


@app.get("/updater.exe")
async def download_updater(request: Request):
    """대시보드 업데이터 내려받기 (2026-08-06 사용자 요청: 본판 비번 로그인 → updater.exe,
    렌탈 비번 로그인 → rental_updater.exe).
    ★단일 바이너리★ — 내용은 동일하고 에디션은 지인 info.txt의 edition=rental이 결정한다.
    파일명만 테넌트별로 다르게 준다(매뉴얼이 rental_updater.exe로 안내하므로).
    Railway 이미지엔 server/만 있어 exe/updater.exe가 없다 → GitHub raw를 프록시 스트리밍."""
    tenant = check_session(request)
    if not tenant:
        return RedirectResponse(url="/login")
    ver = await _load_version_json_async()
    url = (ver.get("updater") or {}).get("download_url") or \
        "https://raw.githubusercontent.com/kevincom-honjong/aion2-macro-releases/main/exe/updater.exe"
    fname = "updater.exe" if tenant == "main" else "rental_updater.exe"
    # ★#255★ 비공개 저장소 대비 — 함대와 같은 검증 캐시(/dl)에서 먼저 준다. 못 구하면 아래 옛 스트리밍(토큰 실음).
    _upath = None
    _usha = GHR.expected_sha(ver, "updater.exe")
    if _usha:
        try:
            _upath, _ = await _dl_get("updater.exe", _usha)
        except Exception as e:
            print(f"[updater.exe] 캐시 실패 → 스트리밍: {e.__class__.__name__}")
            _upath = None
    if _upath and tenant == "main":
        return FileResponse(_upath, media_type="application/octet-stream", filename=fname)

    # ★렌탈은 exe + 채워진 info.txt를 ZIP으로 준다(2026-08-07 사용자 요청)★
    #   "인포 만들 때 알아서 키를 넣어놔라" — 그런데 업데이터는 main·rental 공용 단일 바이너리라
    #   자기 안에 지인 키를 가질 수 없다(지인마다 별도 빌드를 하지 않는 한). 반면 이 다운로드는
    #   ★이미 그 지인 비번으로 로그인한 상태★라 서버는 키를 안다 → 여기서 info.txt를 만들어 함께 준다.
    #   압축을 C:\auto에 풀면 키·에디션이 이미 들어가 있어 첫 실행부터 렌탈 채널로 붙는다.
    if tenant != "main":
        info = _rental_info_txt(tenant)
        try:
            import httpx as _hx2, zipfile as _zf, tempfile as _tf
            # ★스레드로 (2026-09-12)★ — 바로 아래 main 경로는 AsyncClient 스트리밍인데
            #   이 갈래만 ★동기★ 로 75MB 를 받고 압축했다(read=180초). 지인 하나가
            #   설치 파일을 받는 동안 전 함대의 WS 와 대시보드가 멈추는 구조였다(§A12).
            def _build_zip_sync():
                if _upath:
                    with open(_upath, "rb") as _f:
                        _exe = _f.read()
                else:
                    with _hx2.Client(timeout=_hx2.Timeout(10.0, read=180.0),
                                     follow_redirects=True) as _c:
                        _r = _c.get(url, headers=GHR.gh_headers(url))
                        if _r.status_code != 200:
                            return _r.status_code, None
                        _exe = _r.content
                _t = _tf.NamedTemporaryFile(delete=False, suffix=".zip")
                with _zf.ZipFile(_t, "w", _zf.ZIP_DEFLATED) as z:
                    z.writestr("rental_updater.exe", _exe)
                    z.writestr("info.txt", info)
                _t.close()
                return 200, _t.name
            _sc, _tmpname = await asyncio.to_thread(_build_zip_sync)
            if _sc != 200:
                raise HTTPException(status_code=502, detail="업데이터 원본 조회 실패")
            from starlette.background import BackgroundTask as _BT

            def _rm(p=_tmpname):
                try:
                    os.remove(p)
                except Exception:
                    pass
            return FileResponse(_tmpname, media_type="application/zip",
                                filename="rental_setup.zip", background=_BT(_rm))
        except HTTPException:
            raise
        except Exception as e:
            print(f"[updater.zip] 생성 실패 → exe 단독 제공: {e}")
            # 실패해도 설치는 되게 — 아래 단독 exe 스트리밍으로 폴백
    import httpx as _hx
    client = _hx.AsyncClient(timeout=_hx.Timeout(10.0, read=180.0), follow_redirects=True)
    try:
        req = client.build_request("GET", url, headers=GHR.gh_headers(url))
        resp = await client.send(req, stream=True)
        if resp.status_code != 200:
            await resp.aclose()
            await client.aclose()
            raise HTTPException(status_code=502, detail="업데이터 원본 조회 실패")
    except HTTPException:
        raise
    except Exception:
        await client.aclose()
        raise HTTPException(status_code=502, detail="업데이터 원본 조회 실패")

    async def _stream():
        try:
            async for chunk in resp.aiter_bytes(65536):
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    headers = {"Content-Disposition": f'attachment; filename="{fname}"'}
    if resp.headers.get("content-length"):
        headers["Content-Length"] = resp.headers["content-length"]
    return StreamingResponse(_stream(), media_type="application/octet-stream", headers=headers)


@app.get("/manual")
async def serve_manual(request: Request):
    """이용 매뉴얼 PDF (2026-07-27 사용자 요청 — 대시보드에서 바로 열기/내려받기).
    로그인한 사용자만. 파일은 server/manual.pdf로 함께 배포된다."""
    if not check_session(request):
        return RedirectResponse("/login", status_code=302)
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "manual.pdf")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="매뉴얼 파일 없음")
    # ★no-store 필수: 매뉴얼을 갱신해도 브라우저가 이전 PDF를 계속 보여준다(실제 발생).
    #   파일명에도 갱신시각을 붙여 캐시 키가 달라지게 한다.★
    stamp = time.strftime("%Y%m%d", time.localtime(os.path.getmtime(path)))
    return FileResponse(path, media_type="application/pdf",
                        headers={
                            "Content-Disposition": f'inline; filename="AION2_manual_{stamp}.pdf"',
                            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                            "Pragma": "no-cache",
                            "Expires": "0",
                        })


# ★억양 패턴: 한 문장을 한 톤으로 통째로 읽으면 평문 낭독처럼 들린다(사용자 지적).
#   문구를 '|'로 끊어 보내면 조각마다 아래 만큼 속도·높이를 어긋나게 줘서 억양을 만든다.
#   값은 사용자가 슬라이더로 정한 기준값에 더해지는 '상대 편차'다.★
TTS_PATTERN = [(11, 15), (-19, 5), (6, 20)]   # (rate %p, pitch Hz) — 조각 순서대로 순환


async def _synth_segments(text: str, rate: str, pitch: str) -> bytes:
    """'|'로 끊긴 조각들을 각각 다른 톤으로 합성해 이어붙인다.
    MP3는 프레임 단위라 바이트 이어붙이기만으로 브라우저가 정상 재생한다."""
    import edge_tts
    base_r = int(rate.rstrip("%"))
    base_p = int(pitch[:-2])
    parts = [p.strip() for p in text.split("|") if p.strip()] or [text]
    out = b""
    for i, part in enumerate(parts):
        dr, dp = TTS_PATTERN[i % len(TTS_PATTERN)] if len(parts) > 1 else (0, 0)
        r = max(-50, min(50, base_r + dr))
        p = max(-50, min(50, base_p + dp))
        comm = edge_tts.Communicate(part, TTS_VOICE,
                                    rate=f"{r:+d}%", pitch=f"{p:+d}Hz")
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                out += chunk["data"]
    if not out:
        raise RuntimeError("빈 오디오")
    return out


TTS_MAX_FILES = 400            # 알림 문구는 반복돼서 캐시 적중률이 높다 — 400개면 충분


def _prune_tts(limit: int = TTS_MAX_FILES):
    """TTS 캐시 상한 유지 — 오래된 것부터 버린다(2026-08-06 감사: 정리 루틴이 아예 없어
    임의 문구를 반복 요청하면 /data 볼륨이 차고, 같은 볼륨의 SQLite까지 마비됐다)."""
    try:
        files = [(os.path.getmtime(os.path.join(TTS_DIR, f)), os.path.join(TTS_DIR, f))
                 for f in os.listdir(TTS_DIR) if f.endswith(".mp3")]
        if len(files) <= limit:
            return
        for _mt, fp in sorted(files)[:len(files) - limit]:
            try:
                os.remove(fp)
            except Exception:
                pass
    except Exception:
        pass


@app.get("/tts")
async def synth_tts(request: Request, text: str = "", rate: str = "", pitch: str = ""):
    """알림 문구를 마이크로소프트 신경망 음성(SunHi)으로 합성해 MP3로 돌려준다.

    ★왜 서버에서 만드나: 브라우저 내장 speechSynthesis가 쓰는 윈도우 기본 한국어
      음성(Heami)은 대놓고 기계음이다. 신경망 음성은 브라우저에 없어서 서버가
      만들어 내려줄 수밖에 없다(2026-07-27 사용자: "너무 기계같잖아").
      합성 실패 시 대시보드가 알아서 브라우저 음성으로 폴백하므로 알림은 안 끊긴다.
    같은 (문구·톤) 조합은 디스크에 캐시 → 두 번째부터 즉시 재생."""
    if not check_session(request):
        raise HTTPException(status_code=403)
    return await _tts_file(text, rate, pitch)


@app.get("/api/fv/tts")
async def fv_tts(request: Request, text: str = "", rate: str = "", pitch: str = ""):
    """★팜뷰 전용 목소리 길★ (2026-09-10) — 인증이 세션 쿠키가 아니라 `X-FV-Token` 이다.

    왜 따로 여나: 팜뷰(관제컴 별도 프로그램)는 대시보드 로그인 쿠키가 없다. 화면이 `/tts` 를
      직접 부르면 403 이라 브라우저 내장 음성(Heami)으로 떨어졌다 — 주인님이 «할머니 목소리»
      라고 하신 그것이다. 팜뷰는 FV 토큰을 이미 들고 있으니 그걸로 같은 소리를 받아 간다.
    합성·캐시는 세션판과 ★같은 함수★ 를 쓴다 — 목소리가 갈리면 그게 더 나쁘다."""
    bad = _fv_guard(request)
    if bad:
        return bad
    return await _tts_file(text, rate, pitch)


async def _tts_file(text: str, rate: str = "", pitch: str = ""):
    """문구를 신경망 음성 MP3 로 만들어 파일로 돌려준다(같은 문구·톤은 디스크 캐시)."""
    text = (text or "").strip()[:200]
    if not text:
        raise HTTPException(status_code=400, detail="text 없음")
    # ★edge-tts에 임의 문자열이 흘러가지 않게 형식을 강제한다(값 자체가 SSML로 들어감)★
    if not re.fullmatch(r"[+-]\d{1,2}%", rate or ""):
        rate = TTS_RATE
    if not re.fullmatch(r"[+-]\d{1,2}Hz", pitch or ""):
        pitch = TTS_PITCH
    key = hashlib.sha256(f"{TTS_VOICE}|{rate}|{pitch}|{text}".encode("utf-8")).hexdigest()[:32]
    path = os.path.join(TTS_DIR, key + ".mp3")
    if not os.path.exists(path):
        try:
            audio = await _synth_segments(text, rate, pitch)
            tmp = path + ".part"
            with open(tmp, "wb") as f:
                f.write(audio)
            os.replace(tmp, path)          # 부분 파일이 캐시로 굳는 것 방지
            _prune_tts()                   # ★무한 적재 차단(2026-08-06 감사 major)★
        except Exception as e:
            print(f"[TTS] 합성 실패: {e}")
            raise HTTPException(status_code=503, detail="tts 합성 실패")
    return FileResponse(path, media_type="audio/mpeg",
                        headers={"Cache-Control": "public, max-age=604800"})


@app.delete("/bugs")
async def delete_bugs_bulk(request: Request, pc_id: Optional[str] = None):
    """버그스샷 일괄 삭제. pc_id 주면 그 PC만, 없으면 테넌트 전체(2026-07-27 사용자 요청)."""
    tenant = _require_session(request)
    bugs = _list_bug_files(tenant, pc_id)
    bdir = tenant_bugs_dir(tenant)
    removed = 0
    for b in bugs:
        try:
            os.remove(os.path.join(bdir, os.path.basename(b["filename"])))
            removed += 1
        except Exception:
            pass
    _bug_cache_bust(tenant)     # ★파일이 바뀌었다 - 개수 캐시를 버린다 (2026-09-10)★
    await push_state(tenant)
    return JSONResponse({"ok": True, "removed": removed})


@app.delete("/bugs/image/{filename:path}")
async def delete_bug_image(filename: str, request: Request):
    tenant = _require_session(request)
    filename = os.path.basename(filename)
    path = os.path.join(tenant_bugs_dir(tenant), filename)
    if not os.path.exists(path):
        raise HTTPException(status_code=404)
    os.remove(path)
    _bug_cache_bust(tenant)     # ★파일이 바뀌었다 - 개수 캐시를 버린다 (2026-09-10)★
    await push_state(tenant)
    return JSONResponse({"ok": True})


# ─────────────────────────────────────────────────────────────────────────────
# Char Info API (macro → server, server → dashboard)
# ─────────────────────────────────────────────────────────────────────────────

def _str_or_none(v):
    return v if isinstance(v, str) else None


# ★PC 시계 어긋남 (반증 v2 #1 → v2 반증 1부 A, 2026-09-24)★ — 판독 시각(PC 시계)을 서버 시계로 옮길 «PC 시계로 보낸 시각».
#   ① 요청마다 그 요청 안의 직접 증거만 쓴다: sent_at > (merge·재전송 아님) collected_at = 보내기 직전 _now()
#      > (merge·재전송 아님·창고키나 실음) kina_read_at — `report_module._stamp_kina` 는 새로 읽은 판에만 창고키나를 싣고
#      그때 kina_read_at = 보내기 직전 _now() 다(merge 는 새 판독이 아니면 total_kina 를 뺀다).
#   ② 배운 어긋남은 ★재전송(resend:true)에만★ — 마지막 표본 3개가 2시간 안이고 서로 60초 안에서 맞을 때만 그 가운데값.
#      v2 는 마지막 한 값을 merge 에도 썼다 → NTP 로 고친 PC 의 merge 판독이 두 번 빠지거나(400) 버려져 얼었고(2·2b),
#      엉터리 보고 하나가 배운 값을 뒤집었다(1·1b·1d). 모르거나 낡았으면 None = PC 시계를 믿는다(버리지 않는다).
#   ③ 하루 넘게 어긋난 «증거» 는 증거가 아니다(CMOS·시간대 사고) — 판정에도 배우기에도 안 쓴다.
#   ④ 창고키나를 못 읽은 보고(0)에서는 배우지 않는다. 표본은 pc_clock 표에 남긴다(재배포 뒤에도, 5c).
_PC_CLOCK: dict = {}                # 카드 → [[서버 epoch, 서버−PC 초], …] (pc_clock 표의 캐시)
PC_CLOCK_OFS_MAX_S = 86400          # 이보다 크게 어긋난 증거는 버린다
PC_CLOCK_N = 3                      # 배운 어긋남을 쓰려면 마지막 표본이 이만큼
PC_CLOCK_FRESH_S = 2 * 3600         # …이 시간 안에
PC_CLOCK_AGREE_S = 60               # …서로 이만큼 안에서 맞아야 한다
PC_CLOCK_KEEP = 10


def _parse_utc_naive(v):
    try:
        d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        if d.tzinfo is not None:
            d = d.astimezone(timezone.utc).replace(tzinfo=None)
        return d
    except (ValueError, OverflowError, AttributeError):
        return None


async def _pc_clock_samples(nspc: str) -> list:
    if nspc not in _PC_CLOCK:
        _PC_CLOCK[nspc] = await pc_clock_get(nspc)
    return _PC_CLOCK[nspc]


def _pc_clock_learned(samples: list, now_ts: float):
    """마지막 PC_CLOCK_N 개가 최근이고 서로 맞으면 그 가운데값(초), 아니면 None."""
    last = samples[-PC_CLOCK_N:]
    if len(last) < PC_CLOCK_N or any(now_ts - t > PC_CLOCK_FRESH_S or t - now_ts > 60 for t, _ in last):
        return None
    ofs = sorted(o for _, o in last)
    if ofs[-1] - ofs[0] > PC_CLOCK_AGREE_S:
        return None
    return ofs[len(ofs) // 2]


async def _kina_sent_at(nspc: str, data: dict, merge: bool, total_kina: int = 0) -> "tuple[str | None, bool, bool]":
    """(PC 시계로 보낸 시각 또는 None, 배운 값인가, 방금 보낸 새 전송인가). None = 모름 → PC 시계를 믿는다.
    «방금 보낸 새 전송» = 재전송이 아니고 직접 증거가 있으며 그것까지 넣은 마지막 표본 3개가 서로 맞는다 — 옛 본문이 그대로
    다시 온 것(옛 collected_at)은 표본이 튀어 여기서 걸러진다. upsert 가 «밀려난 옛 판독» 규칙을 이때는 안 쓴다(반증 에이전트 #6:
    순번이 1 로 돌아가고 시계가 뒤로 고쳐진 카드의 새 판독이 전부 버려졌다)."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    now_ts = now.replace(tzinfo=timezone.utc).timestamp()
    resend = data.get("resend") is True
    cands = [_str_or_none(data.get("sent_at"))]
    if not resend and not merge:
        cands.append(_str_or_none(data.get("collected_at")))
    if not resend and merge and total_kina > 0:
        cands.append(_str_or_none(data.get("kina_read_at")))
    for sent in cands:
        if sent is None:
            continue
        d = _parse_utc_naive(sent)
        if d is None:
            return sent, False, False   # 못 읽는 sent_at 은 판정이 알아서 버린다(옛 동작 그대로)
        ofs = (now - d).total_seconds()
        if abs(ofs) >= PC_CLOCK_OFS_MAX_S:
            return None, False, False   # ③ 엉터리 증거 — 모름으로
        fresh = False
        if total_kina > 0:              # ④
            smp = list(await _pc_clock_samples(nspc)) + [[now_ts, ofs]]
            smp = smp[-PC_CLOCK_KEEP:]
            _PC_CLOCK[nspc] = smp
            try:
                await pc_clock_put(nspc, smp)
            except Exception as e:
                print(f"[pc_clock] 저장 실패 {nspc}: {e}")
            fresh = not resend and _pc_clock_learned(smp, now_ts) is not None
        return sent, False, fresh
    if not resend:
        return None, False, False       # merge 인데 창고키나를 안 실음 — 판정할 판독이 없다
    ofs = _pc_clock_learned(await _pc_clock_samples(nspc), now_ts)
    if ofs is None:
        return None, False, False
    return (now - timedelta(seconds=ofs)).strftime("%Y-%m-%dT%H:%M:%S"), True, False


_KINA_STR_RE = re.compile(r"[0-9]{1,3}(,[0-9]{3})+|[0-9]+", re.ASCII)


def _kina_int(v) -> int:
    """창고키나 값 → 정수. ★엄격 (v2 반증 1부)★ — 1.9 가 1 로 잘리고 −0.5 가 0 으로, 전각 «１２３»·«1_000» 이 int() 로
    들어갔다. 받는 것: 정수(불 제외) · 소수부 0 인 실수 · ASCII 숫자(세 자리 쉼표 허용). 나머지는 400. 범위는 호출부."""
    if v is None:
        return 0
    if isinstance(v, bool):                       # True 가 1 키나로 들어갔다 (배포 반증 D)
        raise HTTPException(status_code=400, detail="total_kina 는 숫자")
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")) or not v.is_integer():
            raise HTTPException(status_code=400, detail="total_kina 는 정수")
        return int(v)
    if isinstance(v, str):
        t = v.strip()
        if t == "":
            return 0
        # 길이 먼저 — 4300 자리 넘는 숫자열은 int() 가 ValueError(파이썬 자릿수 상한)로 500 이었다(v3 델타 반증 #2).
        #   KINA_MAX(10^15)는 쉼표 포함 21자라 32자면 넉넉하다(범위 400 은 호출부).
        if len(t) <= 32 and _KINA_STR_RE.fullmatch(t):
            return int(t.replace(",", ""))
    raise HTTPException(status_code=400, detail="total_kina 는 숫자")


@app.post("/char_info/{pc_id}")
async def receive_char_info(pc_id: str, request: Request):
    """매크로가 수집한 캐릭터 세부정보 저장"""
    tenant = _require_api_key(request)
    pc_id = clean_pc_id(pc_id)   # 브로드캐스트 에코도 저장 키 소독과 일관
    # ★은퇴 가드(2026-09-22)★ — receive_report 와 같은 자리·같은 이유.
    if ns(tenant, pc_id) in RETIRED_PCS:
        _mark_retired_seen(ns(tenant, pc_id))
        return JSONResponse({"ok": True, "retired": True})
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON 파싱 실패")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="JSON 객체가 아닙니다")
    nspc = ns(tenant, pc_id)
    # ★받는 자리에서 형을 맞춘다 (2026-09-23)★ — 그대로 저장하면 뒤에서 터졌다:
    #   total_kina "1,234,567" → kina_adjust 500·FV 합계에서 조용히 빠짐 / slot "3" 과 3 이 섞이면
    #   병합 정렬 TypeError / slot 에 꺾쇠를 넣으면 대시보드 AI 계획표 XSS.
    total_kina = _kina_int(data.get("total_kina", 0))
    # ★범위 (배포 반증 D #2)★ — 2^63 이상·1e30·40자리 문자열이 SQLite OverflowError(500)였다
    if not 0 <= total_kina <= KINA_MAX:
        raise HTTPException(status_code=400, detail=f"total_kina 는 0~{KINA_MAX:,}")
    _kseq = data.get("kina_seq")
    if _kseq is not None:
        if isinstance(_kseq, bool) or not isinstance(_kseq, int) or not 0 <= _kseq < KINA_SEQ_MAX:
            raise HTTPException(status_code=400, detail="kina_seq 는 0 이상 정수(2^53 미만)")
    if data.get("collected_at") is not None and not isinstance(data.get("collected_at"), str):
        raise HTTPException(status_code=400, detail="collected_at 는 문자열(UTC 시각)")   # 목록·객체가 500 이었다
    chars = data.get("characters", [])
    if not isinstance(chars, list):
        raise HTTPException(status_code=400, detail="characters 는 목록")
    chars = [c for c in chars if isinstance(c, dict)]
    for c in chars:
        if c.get("slot") is not None:
            try:
                c["slot"] = int(c["slot"])
            except (TypeError, ValueError, OverflowError):
                raise HTTPException(status_code=400, detail="slot 은 정수")
    merge = bool(data.get("merge", False))   # 단일 캐릭 수집: slot 기준 병합(나머지 보존)
    # ★수집 시각 = '전체수집 기준'(2026-07-25, 사용자 정의): 단일수집(merge)은 구버전 매크로가
    #   새 시각을 보내와도 무시하고 기존(전체수집) 시각 유지★
    ca = None if merge else (data.get("collected_at") or None)
    _replay: dict = {}
    # ★창고키나 판독 표식(SHARED_ISSUES_대시보드 KF1)★ — kina_read_at(UTC, 창고를 실제로 읽은 시각)·kina_seq.
    #   있으면 판독 시각으로, 없으면(옛 매크로) 장부 사슬로 재전송을 가른다(database.upsert_char_info).
    #   sent_at(선택, 매크로가 보내는 순간의 PC 시계 UTC) 이 오면 PC 시계 어긋남을 판독 시각에서 뺀다(반증 D #4).
    #   ★sent_at 이 없으면 collected_at 을 쓴다 (반증 v2 #1)★ — 지금 매크로는 sent_at 을 안 보낸다. 대신
    #   `report_module.send_char_info` 는 merge 가 아니면 collected_at = 보내기 직전 _now()(같은 PC 시계, POST 한 번·
    #   15초 상한)라 그게 곧 보낸 시각이다. 재전송(resend:true)·merge 는 옛 collected_at 을 싣으므로 쓰지 않는다.
    #   없으면 PC 시계를 그대로 믿어, 1시간 느린 PC 는 판매를 두 번 빼고(700→400) 10분 빠른 PC 는 창고키나가 얼었다.
    #   재전송은 카드별로 배운 어긋남으로 — 최근 3개가 맞을 때만, 아니면 PC 시계(_kina_sent_at, v2 반증 1부 A).
    _sent, _learned, _fresh = await _kina_sent_at(nspc, data, merge, total_kina)
    merged = await upsert_char_info(nspc, total_kina, chars, merge=merge, collected_at=ca, replay_out=_replay,
                                    kina_seq=_kseq, kina_read_at=_str_or_none(data.get("kina_read_at")),
                                    sent_at=_sent, sent_learned=_learned, fresh_send=_fresh)   # 표식이 엉터리면 무시하고 저장(L-33)
    if _replay:
        # ★재전송된 옛 창고키나에 팜뷰 차감 장부를 다시 적용했다(2026-09-23)★ — 증거는 그 PC 로그줄(A2)
        if _replay.get("why"):
            _msg = (f"[팜뷰] 창고 키나 판독 {_replay['received']:,} 무시 — 저장값 {_replay['applied']:,} 유지"
                    f" ({_replay['why']} — PC 시계를 확인하십시오)")
        elif _replay.get("stale"):
            _msg = (f"[팜뷰] 창고 키나 옛 판독 {_replay['received']:,} 무시 — 저장값 {_replay['applied']:,} 유지"
                    f" (판독 시각이 마지막 판독보다 옛것)")
        else:
            _msg = (f"[팜뷰] 창고 키나 재전송 {_replay['received']:,} → 장부 다시 적용 {_replay['applied']:,} "
                    f"(tid {', '.join(_replay['tids'])})")
        await insert_log(nspc, "info", _msg)
        _fv_snap["body"] = None
    # 최종 total_kina/collected_at을 다시 읽어 브로드캐스트(기존값 유지분·장부 재적용분 반영)
    #   ★merge 가 아니어도 다시 읽는다 (2026-09-23 반증 R-5)★ — 전체수집이 키나를 못 읽어 0 을 보내면 DB 는
    #   기존값을 지키는데 화면 프레임만 0 을 뿌렸다.
    final_kina = _replay["applied"] if _replay else total_kina   # 화면 char_info 프레임도 장부 반영값으로
    final_ca = data.get("collected_at", "")
    info = await get_char_info(nspc)
    if info:
        final_kina = info.get("total_kina", final_kina)
        final_ca = info.get("collected_at", final_ca)
    await manager.broadcast({"type": "char_info", "pc_id": pc_id,
                              "total_kina": final_kina, "chars": merged,
                              "collected_at": final_ca}, tenant)
    return JSONResponse({"ok": True})


@app.post("/slot_filter/{pc_id}")
async def set_slot_filter(pc_id: str, request: Request):
    """대시보드 → 슬롯 활성화/비활성화 저장 + 매크로에 명령 전달"""
    tenant = _require_session(request)
    try:
        body = await request.json()
        filters = body.get("filters", {})
        # int 키로 정규화 — ★숫자 아닌 키·목록 본문은 400 (2026-09-23, 예전엔 500)★
        filters = {int(k): bool(v) for k, v in filters.items()}
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="filters 는 {슬롯번호: bool}")
    nspc = ns(tenant, pc_id)
    await upsert_slot_filters(nspc, filters)
    # 매크로에 set_slot_filter 명령 전달 (※인자 순서 버그 수정: command, args, cmd_id)
    cmd_id = await insert_command(nspc, "set_slot_filter", {"filters": filters})
    await send_command_to_macro(nspc, "set_slot_filter", {"filters": filters}, cmd_id)
    await push_state(tenant)
    return {"ok": True}


@app.get("/char_info/{pc_id}")
async def query_char_info(pc_id: str, request: Request):
    """캐릭터 세부정보 조회 — 대시보드(세션) + ★매크로(API키)★.
    ★2026-07-29: 매크로의 '저레벨 캐릭 스킵'이 이 GET을 쓰는데 세션 전용이라 401 →
      항상 로컬 char_info.json 폴백으로 낡은/오염 값을 읽었다(PC-06/07/09 실사고:
      오염값 10000/10000을 저레벨로 오판해 사냥 없이 완료 도장). 읽기는 자기 테넌트
      데이터뿐이라 API키 허용이 안전하다 — 명령 주입(POST /command)과는 다르다.★"""
    tenant = check_session(request) or check_api_key(request)
    if not tenant:
        raise HTTPException(status_code=401)
    info = await get_char_info(ns(tenant, pc_id))
    if not info:
        return JSONResponse({"pc_id": pc_id, "total_kina": 0, "chars": [], "collected_at": None})
    info = dict(info)
    info["pc_id"] = pc_id
    return JSONResponse(info)


# ─────────────────────────────────────────────────────────────────────────────
# 악몽 진행 상태
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/nightmare/progress/{pc_id}")
async def save_nightmare_progress(pc_id: str, request: Request):
    """매크로가 악몽 진행 상태 전송"""
    tenant = _require_api_key(request)
    pc_id = clean_pc_id(pc_id)   # 브로드캐스트 에코도 저장 키 소독과 일관
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON 파싱 실패")
    slot = data.get("slot", 1)
    tab = data.get("tab", "몽충I")
    bosses = data.get("bosses", {})
    await upsert_nightmare_progress(ns(tenant, pc_id), slot, tab, bosses)
    await manager.broadcast({"type": "nightmare_progress", "pc_id": pc_id,
                              "slot": slot, "tab": tab, "bosses": bosses}, tenant)
    return JSONResponse({"ok": True})


@app.get("/nightmare/progress/{pc_id}")
async def query_nightmare_progress(pc_id: str, request: Request):
    """대시보드가 악몽 진행 상태 조회"""
    tenant = _require_session(request)
    progress = await get_nightmare_progress(ns(tenant, pc_id))
    return JSONResponse({"pc_id": pc_id, "slots": progress})


# ─────────────────────────────────────────────────────────────────────────────
# 스크린샷 업로드/조회 (아르카나, 장비 등)
# ─────────────────────────────────────────────────────────────────────────────
import base64 as _b64

_SS_SAFE = re.compile(r"[^A-Za-z0-9가-힣_-]")


def _screenshot_path(tenant: str, category: str, pc_id: str, slot: int) -> str:
    """테넌트별 스크린샷 경로. main = 기존 경로(호환), 그 외 = 테넌트 하위 폴더.
    ★basename은 봉쇄가 아니다(2026-08-06 감사)★ — basename("..") == ".."이라 상위 폴더로
    새어 나갔다. 화이트리스트로 걸러 경로 구분자·점 자체를 없앤다."""
    category = _SS_SAFE.sub("", category)[:32] or "misc"
    pc_id = _SS_SAFE.sub("", pc_id)[:40] or "unknown"
    slot = max(0, min(int(slot), 99))
    base = SCREENSHOTS_DIR if tenant == "main" else os.path.join(SCREENSHOTS_DIR, _SS_SAFE.sub("", tenant)[:40] or "t")
    return os.path.join(base, category, f"{pc_id}_s{slot}.png")


@app.post("/screenshot/{category}/{pc_id}/{slot}")
async def upload_screenshot(category: str, pc_id: str, slot: int, request: Request):
    """매크로가 스크린샷 업로드 (arcana, equip 등)"""
    tenant = _require_api_key(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400)
    img_b64 = data.get("image", "")
    if not img_b64:
        raise HTTPException(status_code=400, detail="No image")
    # ★크기 상한(2026-08-06 감사 major)★ — 여기만 상한이 없어 공용 볼륨(/data)을 채워
    #   같은 볼륨의 SQLite까지 마비시킬 수 있었다(버그스샷 8MB·라이브 512KB와 눈높이 맞춤).
    if len(img_b64) > 12 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="이미지가 너무 큽니다")
    try:
        img_bytes = _b64.b64decode(img_b64)
    except Exception:
        raise HTTPException(status_code=400, detail="이미지 디코드 실패")
    if len(img_bytes) > 8 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="이미지가 너무 큽니다")
    fpath = _screenshot_path(tenant, category, pc_id, slot)
    os.makedirs(os.path.dirname(fpath), exist_ok=True)
    with open(fpath, "wb") as f:
        f.write(img_bytes)
    return JSONResponse({"ok": True, "path": f"/screenshot/{category}/{pc_id}/{slot}"})


@app.get("/screenshot/{category}/{pc_id}/{slot}")
async def get_screenshot(category: str, pc_id: str, slot: int, request: Request):
    """대시보드가 스크린샷 조회"""
    tenant = _require_session(request)
    fpath = _screenshot_path(tenant, category, pc_id, slot)
    if not os.path.exists(fpath):
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(fpath, media_type="image/png")


# ─────────────────────────────────────────────────────────────────────────────
# 회랑 진행 상태 (2026-08-01) — 스프레드 '회랑' 열 + 전광판 '회랑 남음' 타일
# ─────────────────────────────────────────────────────────────────────────────
# ★메모리 + 볼륨 DB 영속(2026-08-07)★ — 원래 메모리 전용이었는데, "다음 회랑 전송 때 복원된다"는
#   전제가 실사용과 안 맞았다: 회랑은 수·토 리셋 사이에 한 번만 돌기 때문에, 그 사이 서버를
#   재배포하면 다음 리셋까지 진행표가 빈칸으로 남는다(사용자: "정보수집했는데 회랑정보가 다 날아갔네?"
#   — 실제 원인은 정보수집이 아니라 그날의 서버 재배포 5회였다).
#   → 갱신 때마다 설정 KV(볼륨 DB)에 통째로 저장하고 부팅 때 되읽는다. 스키마 변경 없음.
CORRIDOR_PROG: dict = {}    # {"tenant::PC-01": {our, slots, remaining, total, ts}}
CORRIDOR_KEY = "corridor_prog_all"


async def _corridor_persist():
    """CORRIDOR_PROG 전체를 KV에 저장(마지막 쓰기가 곧 전체 상태 — 부분 갱신 경합 없음)."""
    try:
        # ★직렬화본을 자르지 않는다 (2026-09-23 B2-6)★ — [:200000] 은 깨진 JSON 을 남겨 재배포 때
        #   ★전 테넌트★ 회랑 진행이 통째로 사라졌다. 크기는 입구(_corridor_clean)·테넌트별 상한이 막는다.
        await set_setting(CORRIDOR_KEY, json.dumps(CORRIDOR_PROG, ensure_ascii=False))
    except Exception as e:
        print(f"[corridor] 영속 저장 실패(무시): {e}")


async def _corridor_restore():
    try:
        raw = await get_setting(CORRIDOR_KEY)
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                CORRIDOR_PROG.update({str(k): v for k, v in data.items() if isinstance(v, dict)})
                for _t in {ns_of(k) for k in CORRIDOR_PROG}:     # ★옛 저장본의 폭주분도 상한으로 (2026-09-23 B2-6)★
                    _tenant_cap(CORRIDOR_PROG, _t, CORRIDOR_TENANT_MAX,
                                lambda k: _num_or0((CORRIDOR_PROG.get(k) or {}).get("ts")))
                print(f"[corridor] 진행 스냅샷 복원: {len(CORRIDOR_PROG)}대")
    except Exception as e:
        print(f"[corridor] 복원 실패(무시): {e}")


def _num_or0(v) -> float:
    try:
        return float(v or 0)
    except Exception:
        return 0.0


CORRIDOR_TENANT_MAX = 200     # 한 테넌트 스냅샷 최대 수(함대 24대 × 계정 접미사 넉넉히)
CORRIDOR_SLOTS_MAX = 16


def _corridor_clean(data) -> dict:
    """★매크로가 보내는 필드만 받는다 (2026-09-23 B2-6)★ — lc/corridor.py 가 보내는 것:
    our{lower,middle} · slots{"1":{lower,middle}} · remaining · total · reset_key.
    예전엔 본문을 통째로 저장해 한 건 2MB 도 들어갔고 모양이 틀리면 /characters 가 터질 수 있었다."""
    def _num(v):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e9 else None
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="본문은 객체여야 합니다")
    our_in = data.get("our") if isinstance(data.get("our"), dict) else {}
    our = {f: _num(our_in.get(f)) for f in ("lower", "middle") if f in our_in}
    slots = {}
    for k, e in list((data.get("slots") if isinstance(data.get("slots"), dict) else {}).items())[:CORRIDOR_SLOTS_MAX]:
        if isinstance(e, dict):
            slots[str(k)[:8]] = {f: _num(e.get(f)) for f in ("lower", "middle") if _num(e.get(f)) is not None}
    return {"our": our, "slots": slots, "remaining": _num(data.get("remaining")),
            "total": _num(data.get("total")), "reset_key": str(data.get("reset_key") or "")[:32]}


def _corridor_cutoff() -> float:
    """가장 최근 수/토 22:00 KST의 epoch. ★이 경계보다 오래된 스냅샷 = 리셋 전 옛 판★ —
    수요일 22시가 지나도 🌀 뱃지·'회랑 남음'이 옛 값(완료)으로 남아 있던 사고(2026-08-05).
    회랑 장부(corridor.py _reset_key)와 같은 경계 계산."""
    import datetime as _dt
    kst = _dt.timezone(_dt.timedelta(hours=9))
    now = _dt.datetime.now(kst)
    d = now
    for _ in range(8):
        if d.weekday() in (2, 5) and (d.date() < now.date() or now.hour >= 22):
            return d.replace(hour=22, minute=0, second=0, microsecond=0).timestamp()
        d -= _dt.timedelta(days=1)
    return 0.0


@app.post("/corridor/progress/{pc_id}")
async def save_corridor_progress(pc_id: str, request: Request):
    """매크로 → 서버. 회랑 진행 전체 스냅샷."""
    tenant = _require_api_key(request)
    pc_id = clean_pc_id(pc_id)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON 파싱 실패")
    if not isinstance(data, dict):             # 목록 본문 500 (2026-09-23)
        raise HTTPException(status_code=400, detail="JSON 객체가 아닙니다")
    data = _corridor_clean(data)
    data["ts"] = time.time()
    _ck = ns(tenant, pc_id)
    _new = _ck not in CORRIDOR_PROG
    CORRIDOR_PROG[_ck] = data
    if _new:                           # ★테넌트별 상한 — 넘치면 가장 오래 소식 없는 스냅샷부터 (2026-09-23 B2-6)★
        _tenant_cap(CORRIDOR_PROG, tenant, CORRIDOR_TENANT_MAX,
                    lambda k: _num_or0((CORRIDOR_PROG.get(k) or {}).get("ts")) if k != _ck else float("inf"))
    await _corridor_persist()          # 재배포에도 살아남게(2026-08-07)
    await manager.broadcast({"type": "corridor_progress", "pc_id": pc_id,
                             "data": {"remaining": data.get("remaining"),
                                      "total": data.get("total")}}, tenant)
    return JSONResponse({"ok": True})


@app.get("/corridor/progress")
async def all_corridor_progress(request: Request):
    """대시보드 → 서버. 전광판 '회랑 남음' 집계용."""
    tenant = _require_session(request)
    # ══════════════════════════════════════════════════════════════════
    # ★★만료 스냅샷을 버리면 그 PC 가 "남은 것 0" 으로 세어진다 (2026-08-24)★★
    #
    # ★주인님 지적★ "대시보드 집계도 좀 이상한거같은데 일일던전 남은거 회랑남은거"
    #
    # ★무엇이 틀렸나★ 초판은 리셋 경계보다 오래된 스냅샷을 ★통째로 뺐다.★
    #   그 의도는 옳았다 — 옛 "다 돌았음(0)" 이 🌀 뱃지로 눌어붙던 사고(2026-08-05)
    #   를 막으려던 것이다. 그런데 전광판 합계까지 같은 목록을 쓰는 바람에,
    #   ★이번 판에 회랑을 아직 시작도 안 한 PC 가 합계에서 사라졌다.★
    #   실측 2026-08-24 01:24 — 화면 29, 참값 102. 신선 6대 remaining 합 29 뿐이고
    #   만료 14대(total 합 73)가 전부 0 으로 세어졌다. ★안 돈 PC 가 가장 많이 남은 PC 인데
    #   그게 0 으로 세어지니 숫자가 클수록 일이 줄어드는 거꾸로 지표였다.★
    #
    # ★고치는 법★ 버리지 말고 `stale` 을 붙여 보낸다. 판단은 화면이 한다:
    #   · 뱃지(🌀 완료)  = 신선한 0 일 때만  → 2026-08-05 사고 방어는 그대로 유지
    #   · 합계(회랑 남음) = 신선이면 remaining, 만료면 ★total★ (리셋됐으니 전부 남음)
    #   만료 스냅샷의 total 은 ★적 진영을 이미 뺀 값★ 이라 캐릭수보다 정확한 분모다.
    # ══════════════════════════════════════════════════════════════════
    out = {}
    cutoff = _corridor_cutoff()
    for k, v in CORRIDOR_PROG.items():
        t, raw = split_ns(k)
        if t != tenant:
            continue
        ts = v.get("ts") or 0
        out[raw] = {"remaining": v.get("remaining"), "total": v.get("total"),
                    "ts": ts, "stale": ts < cutoff}
    return JSONResponse({"pcs": out})


# ─────────────────────────────────────────────────────────────────────────────
# 전체 캐릭터 테이블 API
# ─────────────────────────────────────────────────────────────────────────────

def _int_or_none(v):
    """정수로 읽히면 int, 아니면 None (bool·NaN·문자 섞임 포함, 2026-09-23)."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        return None
    try:
        return int(v)
    except (ValueError, OverflowError):
        return None


@app.get("/characters")
async def get_all_characters(request: Request):
    """해당 테넌트 PC들의 모든 캐릭터 정보를 플랫 테이블로 반환"""
    tenant = _require_session(request)
    all_info = [i for i in await get_all_char_info() if ns_of(i.get("pc_id") or "") == tenant]
    # 악몽 진행 상태도 같이 조회
    all_nm = [n for n in await get_all_nightmare_progress() if ns_of(n.get("pc_id") or "") == tenant]
    nm_map = {}  # (pc_id, slot) → nightmare summary
    for nm in all_nm:
        bosses = nm.get("bosses", {})
        cleared = sum(1 for b in bosses.values() if b.get("cleared"))
        total = len(bosses) if bosses else 7
        # (best_stage 를 계산만 하고 안 쓰던 죽은 줄을 지웠다 — 2026-09-12 pyflakes)
        nm_map[(split_ns(nm["pc_id"])[1], nm["slot"])] = f"{nm.get('tab','몽충I')} {cleared}/{total}" if bosses else ""
    # 회랑 진행(2026-08-01) — 메모리 스냅샷을 (pc,slot) 문자열로 병합 (사용자: "하2/2·중1/1" 형식)
    cor_map, cor_full = {}, {}
    _cor_cut = _corridor_cutoff()
    for k, v in CORRIDOR_PROG.items():
        t, raw = split_ns(k)
        if t != tenant or (v.get("ts") or 0) < _cor_cut:   # 리셋 경계 지난 스냅샷 제외
            continue
        # ★PC 가 보낸 값 그대로라 형을 믿지 않는다 (2026-09-23)★ — lower=null·"2"·slots=[…] 하나가
        #   GET /characters 를 테넌트 통째로 500 으로 만들었다. 숫자가 아니면 '?'(모름).
        our = v.get("our") if isinstance(v.get("our"), dict) else {}
        ol, om = _int_or_none(our.get("lower")), _int_or_none(our.get("middle"))
        _slots = v.get("slots") if isinstance(v.get("slots"), dict) else {}
        for s_str, e in _slots.items():
            try:
                s = int(s_str)
            except Exception:
                continue
            if not isinstance(e, dict):
                continue
            dl, dm = _int_or_none(e.get("lower", 0)), _int_or_none(e.get("middle", 0))
            cor_map[(raw, s)] = (f"하{dl if dl is not None else '?'}/{ol if ol is not None else '?'}"
                                 f"·중{dm if dm is not None else '?'}/{om if om is not None else '?'}")
            cor_full[(raw, s)] = (ol is not None and dl is not None and dl >= ol
                                  and om is not None and dm is not None and dm >= om)
    rows = []
    for info in all_info:
        pc_id = split_ns(info["pc_id"])[1]
        total_kina = info.get("total_kina", 0)
        collected_at = info.get("collected_at", "")
        for ch in info.get("chars", []):
            slot = ch.get("slot", 0)
            rows.append({
                "pc_id": pc_id,
                "slot": slot,
                "name": ch.get("name", ""),
                "char_class": ch.get("char_class", ""),
                "gear_power": ch.get("gear_power", 0),
                "power_power": ch.get("power_power", 0),
                "odd_energy": ch.get("odd_energy", ""),
                "daily_ticket": ch.get("daily_ticket", ""),
                # 못 읽었으면 null — 0 으로 두면 표에 「0/14」 가 떠서 「다 썼다」 로 읽혔다(2026-09-23)
                "nightmare_ticket": ch.get("nightmare_ticket"),
                "awakening_ticket": ch.get("awakening_ticket", 0),
                "sanctuary": ch.get("sanctuary", ""),
                "mail_count": ch.get("mail_count", 0),
                "extract_level": ch.get("extract_level", ""),
                "potion_count": ch.get("potion_count"),
                "return_scroll_count": ch.get("return_scroll_count"),
                "abyss_time": ch.get("abyss_time", ""),
                # 정복(주간 62)·초월(14) 횟수 — 계정 값, 프로그램방이 /status chars 에 넣는다. 없으면 null(모름).
                "conquest_plays": ch.get("conquest_plays"),
                "transcend_plays": ch.get("transcend_plays"),
                "abyss_point": ch.get("abyss_point", 0),
                "arcana_image": ch.get("arcana_image", False),
                "equip_image": ch.get("equip_image", False),
                "gakin_kina": ch.get("gakin_kina", 0),
                "enh_stone": ch.get("enh_stone"),          # ★2026-11-30 강화석★ 키 없음 = 모름(None) — 0 으로 바꾸지 않는다
                "enh_stone_at": ch.get("enh_stone_at"),    # UTC "YYYY-MM-DDTHH:MM:SS"
                "pkt_roster": ch.get("pkt_roster") if isinstance(ch.get("pkt_roster"), dict) else None,   # ★2026-12-12★ 패킷 로스터 {odd,odd_bonus,kina,at} — 캐릭 변경 창을 열 때만 갱신
                "trade_kina": ch.get("trade_kina", 0),
                "total_kina": total_kina,
                # ★B-JS1 (2026-09-23)★ 단일수집(merge)으로 들어온 캐릭은 자기 시각을 갖는다 —
                #   없으면(옛 행·전체수집) 행 시각. 화면의 리셋 보정이 이 값 하나만 본다.
                "collected_at": ch.get("collected_at") or collected_at,
                "nightmare_progress": nm_map.get((pc_id, slot), ""),
                "corridor_progress": cor_map.get((pc_id, slot), ""),
                "corridor_full": cor_full.get((pc_id, slot), False),
            })
    return JSONResponse({"characters": rows})


# ─────────────────────────────────────────────────────────────────────────────
# 업데이터 버전 체크 (POST /check)
# ─────────────────────────────────────────────────────────────────────────────
import urllib.parse as _urlparse

# GitHub raw URL 베이스
_GH_RAW = "https://raw.githubusercontent.com/kevincom-honjong/aion2-macro-releases/main"
# jsDelivr CDN 베이스 (raw rate limit(429) 우회용 — 작은 파일=이미지 배포에 사용)
# raw는 IP당 요청수 제한이 빡세서 13PC×이미지150개 동시 다운로드 시 429남.
# jsDelivr는 GitHub 미러 CDN이라 rate limit 사실상 없음. (exe는 용량때문에 jsDelivr 불가 → Releases)
_GH_CDN_JSDELIVR = "https://cdn.jsdelivr.net/gh/kevincom-honjong/aion2-macro-releases@main"
# ★2026-08-18: 이미지 배포를 raw 로 되돌렸다★
#   jsDelivr 가 이 레포를 통째로 못 가져온다 — 본문이 그대로
#   "Failed to fetch kevincom-honjong/aion2-macro-releases@main from GitHub." 였고
#   ★기존 파일(ps_login_title.png)까지 503/404★ 였다. 새 파일만의 캐시 문제가 아니다.
#   (레포에 75MB exe 가 여러 개라 jsDelivr 패키지 한도에 걸린 것으로 보인다.)
#   실제 피해: 새 템플릿 ps_login_logo.png 가 함대에 안 내려가 매크로가
#   '로드 스킵(파일 없음) 216/217' 로 떴고, 파섹 로그인 화면 감지가 통째로 죽었다.
#   ★raw 429 걱정★ 은 '13PC × 이미지 150개 첫 동기화' 시나리오였다. 지금은 서버가
#   ★해시가 다른 것만★ 목록에 넣으므로 평상시 0~수 개다. 대량 재동기화가 필요하면
#   그때 _GH_CDN_JSDELIVR 로 되돌리거나 내부망 시드를 쓴다.
_GH_CDN = _GH_RAW

# ★★#255 (2026-09-26 주인님 «서버 중계로 바꾼 뒤 비공개») — 함대는 GitHub 을 직접 안 읽는다★★ (gh_relay.py 머리 참조)
#   /check 의 exe·업데이터 download_url 을 ★서버의 서명된 기한부 주소★ /dl/<tok>/<asset> 로 준다.
#   서버는 GH_READ_TOKEN(Railway env)으로 GitHub 을 읽고 볼륨에 sha256 검증 캐시를 둔다.
#   되돌리는 손잡이: Railway env DL_RELAY=0 → 옛 GitHub 주소(공개 저장소일 때만 된다).
import gh_relay as GHR                                     # noqa: E402
DL_RELAY = os.getenv("DL_RELAY", "1").strip() != "0"
# ★2026-12-12 Railway 나가는 바이트★ /dl 은 월 22~43GB 로 가장 컸다(exe 85MB 를 서버가 흘려보냄). 토큰이 있으면 GitHub 의 서명된
#   단기 주소로 302 — 클라이언트(requests)는 따라간다. 끄는 손잡이: Railway env DL_REDIRECT=0 · 못 구하면 예전처럼 흘려보낸다.
DL_REDIRECT = os.getenv("DL_REDIRECT", "1").strip() != "0"
_DL_LOC: dict = {}                                            # asset → (서명 주소, 만료 시각) — 24대가 한 번에 와도 API 는 한 번
DL_LOC_TTL_S = 90
DL_CACHE_DIR = os.getenv("DL_CACHE_DIR") or os.path.join(VOLUME_DIR, "dlcache")
_DL_INFLIGHT: dict = {}     # (asset, sha) → 채우는 Task 하나 — 기다리는 요청은 스레드를 안 잡고 이것만 await(반증 M2)
_DL_FAIL: dict = {}         # (asset, sha) → 이 시각까지 다시 안 시도(실패 60초 캐시 — 24대가 차례로 GitHub 을 다시 두드리지 않게)
DL_FAIL_HOLD_S = 60
_DL_HITS: dict = {}         # IP → 최근 /dl 시각들(반증 M3 — 키 없는 주소라 Railway 대역을 지킨다)
DL_RATE_N, DL_RATE_WIN_S = 300, 600   # 함대 24대가 한 공인 IP 뒤라도 24×(exe+업데이터)×재시도 4 = 192 < 300


def _dl_base(request) -> str:
    """Railway 는 TLS 를 앞에서 끊어 request.base_url 이 http:// 일 수 있다 — 앞단이 https 라고 하면 https 로(서명 주소를 평문에 안 싣게)."""
    base = str(request.base_url).rstrip('/')
    if base.startswith("http://") and request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https":
        base = "https://" + base[len("http://"):]
    return base


def _dl_sign_key(key_file: str) -> bytes:
    """서명 비밀 — ★재배포해도 같은 값★(반증 2차 #2: SESSION_SECRET 미설정이면 부팅마다 바뀌어 받는 중인 주소가 404,
    업데이터는 같은 주소를 4번 다시 시도하고 /check 를 다시 안 부른다).
    순서: env DL_SIGN_KEY → env SESSION_SECRET(설정됐을 때) → 볼륨 파일(처음 한 번 만든다) → 못 쓰면 부팅마다 랜덤."""
    env = os.getenv("DL_SIGN_KEY", "").strip()
    if env:
        return hashlib.sha256(("aion2-dl-key-v1:" + env).encode()).digest()
    if _SESSION_SECRET_ENV:
        return SESSION_SECRET
    try:
        os.makedirs(os.path.dirname(key_file) or ".", exist_ok=True)
        try:
            fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(os.urandom(32))
        except FileExistsError:
            pass
        with open(key_file, "rb") as f:
            k = f.read()
        if len(k) == 32:
            return k
        print("[dl] 서명 키 파일 길이 이상 — 부팅마다 랜덤", flush=True)
    except OSError as e:
        print(f"[dl] 서명 키 파일 못 씀({e.__class__.__name__}) — 부팅마다 랜덤", flush=True)
    return os.urandom(32)


DL_SIGN_SECRET = _dl_sign_key(os.path.join(VOLUME_DIR, "dl_sign.key"))


class _DlTokMask(__import__("logging").Filter):
    """접근 로그(Railway)에 서명 주소가 그대로 남지 않게 /dl/<서명>/ → /dl/…/ (반증 2차 #5).
    업데이터 쪽 로그(client/updater.py:647 마지막 실패 때 주소 전체)는 그 PC 에만 남고 서명은 그 판 하나·6시간짜리다."""
    _RE = re.compile(r"/dl/[^/\s\"]+/")

    def filter(self, record):
        try:
            if isinstance(record.args, tuple) and record.args:
                record.args = tuple(self._RE.sub("/dl/…/", a) if isinstance(a, str) else a for a in record.args)
            elif isinstance(record.msg, str) and "/dl/" in record.msg:
                record.msg = self._RE.sub("/dl/…/", record.msg)
        except Exception:
            pass
        return True


__import__("logging").getLogger("uvicorn.access").addFilter(_DlTokMask())


def _dl_url(base: str, asset: str) -> str:
    return f"{base}/dl/{GHR.sign(DL_SIGN_SECRET, asset)}/{_urlparse.quote(asset)}"


async def _dl_get(asset: str, sha: str) -> tuple:
    """(경로|None, 사유). 캐시 적중은 스레드 없이 · 빈 캐시는 (asset, sha) 당 채우기 하나를 모두가 같이 기다린다 ·
    실패는 60초 동안 곧바로 None(상류를 24번 줄 세워 두드리지 않는다)."""
    p = GHR.cached_path(DL_CACHE_DIR, asset, sha)
    if os.path.isfile(p):
        return p, "hit"
    key = (asset, sha)
    if _DL_FAIL.get(key, 0) > time.time():
        return None, "recent-fail"
    t = _DL_INFLIGHT.get(key)
    if t is None:
        async def _run():
            try:
                path, why = await asyncio.to_thread(GHR.ensure, DL_CACHE_DIR, asset, sha)
            except Exception as e:
                path, why = None, e.__class__.__name__
            if not path and not _dl_is_timeout(why):     # 시간 초과는 안 잡아 둔다 — 업데이터의 다음 시도가 곧바로 다시 채운다
                _DL_FAIL[key] = time.time() + DL_FAIL_HOLD_S
            _DL_INFLIGHT.pop(key, None)
            return path, why
        t = _DL_INFLIGHT[key] = asyncio.get_running_loop().create_task(_run())
    try:
        return await asyncio.wait_for(asyncio.shield(t), GHR.DL_DEADLINE_S + 20)
    except asyncio.TimeoutError:                     # 채우기는 계속 돈다(shield) — 이 요청만 끝낸다
        return None, "wait-timeout"


def _dl_is_timeout(why: str) -> bool:
    return any(w in str(why) for w in ("deadline", "Timeout", "timeout"))


def _dl_prewarm(ver: dict, asset: str) -> None:
    """새 판을 /check 가 처음 광고할 때 캐시를 미리 채운다 — 24대의 첫 요청이 GitHub 대기를 안 하게(같은 채우기 하나)."""
    sha = GHR.expected_sha(ver, asset)
    if not sha or (asset, sha) in _DL_INFLIGHT or os.path.isfile(GHR.cached_path(DL_CACHE_DIR, asset, sha)):
        return
    try:
        asyncio.get_running_loop().create_task(_dl_get(asset, sha))
    except RuntimeError:
        pass


def _dl_rate_ok(ip: str, now: float) -> bool:
    q = [t for t in _DL_HITS.get(ip, ()) if now - t < DL_RATE_WIN_S]
    if len(q) >= DL_RATE_N:
        _DL_HITS[ip] = q
        return False
    q.append(now)
    _DL_HITS[ip] = q
    if len(_DL_HITS) > 2000:            # 오래된 IP 치우기
        for k in [k for k, v in _DL_HITS.items() if not v or now - v[-1] >= DL_RATE_WIN_S]:
            _DL_HITS.pop(k, None)
    return True


@app.api_route("/dl/{tok}/{asset}", methods=["GET", "HEAD"])   # HEAD — 배포 확인 스크립트(verifyNNN.py)가 쓴다(반증 M1)
async def dl_asset(tok: str, asset: str, request: Request):
    """함대 exe·업데이터 내려받기(#255). 인증 = /check 가 준 서명(업데이터 download_file 은 키를 안 보낸다).
    지금 version.json 의 판만(sha256 이 맞는 파일만) 내준다. ETag = sha256."""
    if not GHR.ASSET_RE.match(asset) or not GHR.verify(DL_SIGN_SECRET, asset, tok):
        raise HTTPException(status_code=404)
    if not _dl_rate_ok(_client_ip(request), time.time()):
        raise HTTPException(status_code=429, detail="너무 자주 받습니다 — 잠시 뒤 다시")
    sha = GHR.expected_sha(await _load_version_json_async(), asset)
    if not sha:
        raise HTTPException(status_code=404)
    etag = f'"{sha}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    _who = f"{_client_ip(request)} {(request.headers.get('user-agent') or '-')[:36]}"
    if DL_REDIRECT and request.method == "GET" and GHR.GH_READ_TOKEN:
        _l = _DL_LOC.get(asset)
        if not _l or _l[1] < time.time():
            _loc = await asyncio.to_thread(GHR.redirect_location, asset)
            _l = _DL_LOC[asset] = (_loc, time.time() + DL_LOC_TTL_S) if _loc else (None, time.time() + 15)   # 못 구해도 15초는 다시 안 묻는다
        if _l[0]:
            _egress_add("dl", f"redirect {asset} {_who}", 0)
            return Response(status_code=302, headers={"Location": _l[0], "Cache-Control": "no-store"})
    path, why = await _dl_get(asset, sha)
    _egress_add("dl", f"stream {asset} {_who}", 0)
    if not path:
        print(f"[dl] {asset} 못 구함: {why}", flush=True)
        raise HTTPException(status_code=502, detail="원본을 가져오지 못했습니다 — 잠시 뒤 다시")
    return FileResponse(path, media_type="application/octet-stream", filename=asset,
                        headers={"ETag": etag, "Cache-Control": "private, max-age=3600"})

_version_cache = {"data": {}, "ts": 0}
_version_lock = asyncio.Lock()
VERSION_CACHE_TTL_S = 300            # version.json 캐시 수명(초) — 함대 21대가 5분마다 /check 를 찌른다


async def _load_version_json_async() -> dict:
    """★async 경로에서는 이것만 쓴다 (2026-09-12)★

    `_load_version_json` 은 ★동기 httpx★ 다(raw 6초 + api 8초 = 최악 14초). 그걸
    async 핸들러 안에서 그대로 부르면 그 시간 동안 ★서버 전체★ 가 멈춘다 — 매크로
    24대의 WS 핑(한도 10초)이 한꺼번에 시간초과한다. 스레드로 보내고, 캐시가 비었을 때
    24대가 동시에 GitHub 을 두드리지 않게 갱신은 ★한 번에 하나★ 만 한다.
    """
    if _version_cache["data"] and time.time() - _version_cache["ts"] < VERSION_CACHE_TTL_S:
        return _version_cache["data"]
    async with _version_lock:
        # ★잠금 안에서 한 번 더 본다★ — 앞사람이 방금 채웠으면 나는 갱신하지 않는다.
        #   이 줄이 없으면 24대가 줄을 서서 ★차례로 24번★ GitHub 을 두드린다(시험으로 확인).
        if _version_cache["data"] and time.time() - _version_cache["ts"] < VERSION_CACHE_TTL_S:
            return _version_cache["data"]
        _t0 = time.monotonic()
        data = await asyncio.to_thread(_load_version_json)
        _perf_note("version_fetch", (time.monotonic() - _t0) * 1000)   # GitHub 대기(최악 14초)를 따로 잰다
        # ★캐시는 여기서도 채운다★ — 안쪽 함수가 어느 갈래(raw·api·구운 사본)로 돌아왔든
        #   결과가 쓸 만하면 다음 사람은 캐시를 보게 한다.
        if isinstance(data, dict) and (data.get("exe") or {}).get("version"):
            _version_cache["data"] = data
            _version_cache["ts"] = time.time()
        return data or {}

def _load_version_json() -> dict:
    """version.json 로드 (5분 캐시).

    ★순서를 뒤집었다: GitHub raw 우선, 로컬 파일은 폴백(2026-07-28).★
    로컬 파일은 **이미지에 구워진 사본**이라 재배포해야만 갱신된다. 그래서 예전엔
    릴리스마다 server/version.json 커밋으로 서버를 재배포시켜 최신을 반영했는데,
    그 재배포가 /data(DB·버그스샷·OCR 학습크롭)를 통째로 날리고 있었다.
    → 감시 패턴에서 version.json을 빼고(railway.toml), 최신값은 raw에서 읽는다.
      raw가 죽어도 구워진 사본으로 서빙은 계속된다(조금 낡을 뿐 함대는 안 멈춤).
    """
    import time as _time
    now = _time.time()
    if _version_cache["data"] and now - _version_cache["ts"] < VERSION_CACHE_TTL_S:
        return _version_cache["data"]
    # 1차: GitHub raw (항상 최신 — 재배포 없이 반영되는 유일한 경로)
    # ★httpx를 쓴다: requests는 requirements.txt에 없다. 예전엔 로컬 파일이 1순위라
    #   이 경로가 한 번도 안 돌아서 아무도 몰랐는데, 순서를 뒤집는 순간 ImportError로
    #   영영 낡은 버전을 서빙할 뻔했다(2026-07-28).★
    try:
        import httpx as _hx
        _vu = "https://raw.githubusercontent.com/kevincom-honjong/aion2-macro-releases/main/server/version.json"
        r = _hx.get(_vu, timeout=6.0, follow_redirects=True, headers=GHR.gh_headers(_vu))   # #255 비공개 대비 토큰
        if r.status_code == 200:
            data = r.json()
            if data.get("exe", {}).get("version"):
                _version_cache["data"] = data
                _version_cache["ts"] = now
                return data
    except Exception as e:
        print(f"[version] raw 조회 실패: {e.__class__.__name__}: {e}")
    # ★1.5차: GitHub API (api.github.com) — raw 가 죽어도 여긴 산다 (2026-08-18)★
    #   raw 는 간헐적으로 통째로 안 된다(503/타임아웃). 그때 바로 '구워진 사본'으로
    #   떨어지는데 그건 ★마지막 서버 재배포 시점★ 이라 몇 버전씩 낡았다.
    #   실제 피해: 1.1.499 를 릴리스했는데 /check 가 1.1.495 를 계속 내보냈고,
    #   그대로 업데이트를 쏘면 함대가 ★다운그레이드★ 될 뻔했다. 6분을 헛기다렸다.
    #   호스트가 다르면 같이 죽을 확률이 확 떨어진다. (미인증 60회/시, 5분 캐시라 여유)
    try:
        import base64 as _b64
        import httpx as _hx2
        _au = ("https://api.github.com/repos/kevincom-honjong/"
               "aion2-macro-releases/contents/server/version.json?ref=main")
        r = _hx2.get(_au, headers=GHR.gh_headers(_au, {"Accept": "application/vnd.github+json"}),
                     timeout=8.0, follow_redirects=True)
        if r.status_code == 200:
            data = json.loads(_b64.b64decode(r.json().get("content", "")).decode("utf-8"))
            if data.get("exe", {}).get("version"):
                _version_cache["data"] = data
                _version_cache["ts"] = now
                print(f"[version] GitHub API 로 조회 성공 (raw 대체) "
                      f"— exe {data['exe']['version']}")
                return data
    except Exception as e:
        print(f"[version] API 조회도 실패 → 로컬 사본: {e.__class__.__name__}: {e}")
    # 2차: 이미지에 구워진 로컬 사본 (raw 장애 시 함대가 멈추지 않게)
    for vpath in [
        os.path.join(os.path.dirname(__file__), "version.json"),
        "/app/version.json",
    ]:
        try:
            with open(vpath, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if data.get("exe", {}).get("version"):
                    _version_cache["data"] = data
                    _version_cache["ts"] = now
                    return data
        except Exception:
            pass
    return _version_cache.get("data", {})

_IMG_PROXY_CACHE: dict = {}          # fname -> (bytes, sha256, 담은시각)
# ★★사고 413 (2026-09-02) — 이 캐시에 ★만료가 없어서★ 함대 업데이트가 통째로 죽었다★★
#   옛 코드는 {fname: bytes} 였고 80장을 넘길 때만 통째로 비웠다. 그래서 템플릿을
#   갱신하고 jsDelivr 를 퍼지해도 ★서버가 자기 메모리의 옛 바이트를 계속 줬다.★
#   업데이터는 version.json 의 sha256 과 안 맞으니 4회 재시도 후 포기하는데,
#   ★이미지 한 장이라도 실패하면 매크로 exe 까지 안 받는다★ — PC-21 실측:
#     [다운로드] plrow_PC-22_2.png 실패 (시도 4/4, 해시 불일치)
#     [업데이트] ★실패★ - 매크로 exe v1.1.852 를 못 받았다 (옛 버전으로 계속한다)
#   레포도 version.json 도 jsDelivr 도 전부 맞았고 ★서버만 옛것★ 이라 아무도 못 봤다.
#   → ①TTL 로 스스로 낡게 하고 ②version.json 해시와 대조해 ★다르면 안 쓴다.★
_IMG_CACHE_TTL = 600.0               # 초 — 이만큼 지나면 상류에서 다시 받는다
_IMG_CACHE_MAX = 300                 # ★장수 상한 (2026-09-12)★ — 템플릿 217장보다 커야 한다.
                                     #   예전엔 80장에서 ★통째로 clear★ 라 대량 동기화 때 캐시가 전멸했다.


def _fetch_image_upstream(fname: str, sources: list):
    """★스레드에서 도는 동기 함수★ — 상류 3곳을 차례로. (data, name, errs) 를 돌려준다.
    (2026-09-12) 예전엔 이 루프가 async 핸들러 안에서 ★동기★ 로 돌아 최악 45초 동안
    서버 전체를 세웠다. 무인증 경로라 아무나 그걸 시킬 수 있었다."""
    import httpx as _hx
    errs = []
    for name, url in sources:
        try:
            r = _hx.get(url, timeout=15.0, follow_redirects=True,
                        headers=GHR.gh_headers(url, {"Accept": "application/vnd.github.raw"}
                                               if name == "ghapi" else None))   # #255 토큰은 GitHub 호스트에만
        except Exception as e:
            errs.append(f"{name}:{e.__class__.__name__}")
            continue
        if r.status_code == 200 and r.content:
            return r.content, name, errs
        errs.append(f"{name}:{r.status_code}")
    return None, "", errs


IMG_IP_CAP_N, IMG_IP_CAP_WIN_S = 600, 3600  # 한 IP 가 한 파일을 한 시간에 — ★함대 24대가 공인 IP 하나 뒤★(아이온2 2026-09-26)
#   업데이터 /img 요청엔 PC 이름이 없다(download_file 은 헤더 없음, 주소는 /check 가 만든다) → IP 로만 센다.
#   정상 함대 업데이트 = 24대 × (한 번 + sha 재시도 최대 3) = 96 — 여섯 배 여유. 고리(5분마다 24대 × 4)는 약 25분 만에 걸린다.
_IMG_IP_HITS: dict = {}
_IMG_CAP_HITS = {"n": 0}


def _img_ip_ok(ip: str, fname: str, now: float) -> bool:
    """★같은 곳이 같은 파일을 계속 당기면(업데이터 고리) 끊는다★ — 작은 429 로 답해 2MB 를 매번 안 보낸다."""
    k = (ip, fname)
    q = [t for t in _IMG_IP_HITS.get(k, ()) if now - t < IMG_IP_CAP_WIN_S]
    if len(q) >= IMG_IP_CAP_N:
        _IMG_IP_HITS[k] = q
        _IMG_CAP_HITS["n"] += 1
        if _IMG_CAP_HITS["n"] in (1, 10, 100) or _IMG_CAP_HITS["n"] % 1000 == 0:
            print(f"[img] ★같은 파일 반복 요청 차단★ {fname} ← {ip} 한 시간 {len(q)}회 (누적 차단 {_IMG_CAP_HITS['n']})", flush=True)
        return False
    q.append(now)
    _IMG_IP_HITS[k] = q
    if len(_IMG_IP_HITS) > 20000:
        for kk in [kk for kk, v in _IMG_IP_HITS.items() if not v or now - v[-1] >= IMG_IP_CAP_WIN_S]:
            _IMG_IP_HITS.pop(kk, None)
    return True


@app.get("/img/{fname}")
async def serve_image(fname: str, request: Request = None):
    """이미지 중계 — ★서버가 GitHub 에서 받아 함대에 넘겨준다★ (2026-08-18 신설)

    ★왜 필요했나★ 함대가 이미지를 받을 통로가 둘 다 죽었다:
      · jsDelivr — 이 레포를 통째로 못 가져온다("Failed to fetch ... from GitHub").
        새 파일뿐 아니라 ★기존 파일까지★ 503/404 였다.
      · raw.githubusercontent.com — 서버(Railway)에서는 되는데 ★함대에서는 안 된다★.
        exe(GitHub Releases)는 멀쩡히 받으므로 인터넷 자체 문제가 아니다.
        현지 ISP 가 raw 를 막는 것으로 보인다(개발 PC 에서도 503/타임아웃).
    증상은 조용했다: 새 템플릿 ps_login_logo.png 하나가 안 내려가
    '이미지 로드 완료 (216/217)' 로 뜨고, 그걸 쓰는 파섹 로그인 감지가 통째로 죽었다.
    ★함대가 확실히 닿는 유일한 곳은 이 서버다.★ 그래서 여기서 중계한다.

    무결성은 그대로 — 업데이터가 version.json 의 sha256 을 받아 검증한다.
    """
    import re as _re2
    if not _re2.fullmatch(r"(?i)[^/\\\x00]{1,120}\.png", fname):
        raise HTTPException(status_code=404)
    if request is not None and not _img_ip_ok(_client_ip(request), fname, time.time()):
        raise HTTPException(status_code=429, detail="같은 이미지를 너무 자주 받습니다", headers={"Retry-After": "600"})
    # ★사고 413★ 캐시를 믿기 전에 ①안 낡았나 ②version.json 해시와 같은가 를 본다
    data = None
    _hit = _IMG_PROXY_CACHE.get(fname)
    if _hit:
        _b, _h, _t = _hit
        if time.time() - _t <= _IMG_CACHE_TTL:
            _want = None
            try:
                _want = ((await _load_version_json_async()) or {}).get("images", {}).get(fname)
            except Exception:
                _want = None
            # 기대 해시를 모르면(매니페스트에 없는 파일) TTL 만으로 판단한다
            if _want is None or _want == _h:
                data = _b
            else:
                print(f"[img] {fname} 캐시가 옛것 — 상류에서 다시 받는다 "
                      f"(캐시 {_h[:10]} ≠ json {_want[:10]}) (사고 413)", flush=True)
    if data is None:
        # ★★상류를 하나만 쓰지 않는다 (2026-08-19 사용자 지적)★★
        #   사용자: "내부망이 실패하면 외부망으로 해야지 왜 그건 안 하냐"
        #   맞는 지적이다. 여기는 상류가 raw.githubusercontent 하나뿐이라,
        #   그게 잠깐만 흔들려도 함대는 ★그 템플릿을 영영 못 받는다★
        #   (업데이터 쪽 URL 도 하나뿐이라 4회 재시도 후 포기한다).
        #   → raw → jsDelivr → GitHub API(base64) 순으로 내려간다.
        #     하나라도 200 이면 성공이고, 무결성은 업데이터가 sha256 으로 본다.
        _q = _urlparse.quote(fname)
        _repo = "kevincom-honjong/aion2-macro-releases"
        _sources = [
            ("raw", f"{_GH_RAW}/images2/{_q}"),
            ("jsdelivr", f"https://cdn.jsdelivr.net/gh/{_repo}@main/images2/{_q}"),
            ("ghapi", f"https://api.github.com/repos/{_repo}/contents/images2/{_q}?ref=main"),
        ]
        # ★매니페스트에 없는 이름은 상류를 안 찌른다 (2026-09-12)★ — 무인증 경로라
        #   아무 이름이나 던지면 GitHub API 60회/시 한도까지 우리가 대신 써버렸다.
        #   업데이터가 요청하는 이름은 전부 version.json 의 images 에 있다.
        #   매니페스트를 못 읽은 판(빈 dict)은 예전처럼 통과시킨다(함대가 멈추면 안 된다).
        _manifest = ((await _load_version_json_async()) or {}).get("images") or {}
        if _manifest and fname not in _manifest:
            raise HTTPException(status_code=404)
        data, _name, _errs = await asyncio.to_thread(_fetch_image_upstream, fname, _sources)
        if data is None:
            print(f"[img] {fname} 전 상류 실패: {_errs}", flush=True)
            raise HTTPException(status_code=404)
        if _name != "raw":
            print(f"[img] {fname} — raw 실패 → {_name} 로 받음", flush=True)
        _dsha = hashlib.sha256(data).hexdigest()
        _want2 = _manifest.get(fname) if _manifest else None
        if _want2 and _dsha != _want2:
            # ★상류가 아직 옛 판(raw 엣지 캐시)이면 내주지도 담지도 않는다★ — 업데이터는 sha 가 틀리면 같은 파일을
            #   4번 다시 받는다(24대 × 4 × 파일 크기). 작은 503 으로 끝내고 다음 /check(5분)에 다시.
            print(f"[img] {fname} 상류({_name}) 해시가 json 과 다름 {_dsha[:10]} ≠ {_want2[:10]} — 안 내줌", flush=True)
            raise HTTPException(status_code=503, detail="이미지 원본이 아직 옛 판입니다", headers={"Retry-After": "300"})
        _IMG_PROXY_CACHE[fname] = (data, _dsha, time.time())
        # ★가장 오래 담긴 것부터 하나씩★ — 통째로 비우지 않는다
        while len(_IMG_PROXY_CACHE) > _IMG_CACHE_MAX:
            _oldest = min(_IMG_PROXY_CACHE, key=lambda k: _IMG_PROXY_CACHE[k][2])
            _IMG_PROXY_CACHE.pop(_oldest, None)
    _egress_add("img", fname, len(data))
    return Response(content=data, media_type="image/png",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.post("/check/purge")
async def check_purge(request: Request):
    """★version.json 캐시를 즉시 비운다 (사고 357)★

    ★왜★ `_load_version_json` 은 300초 캐시라 릴리스 직후에도 옛 버전을 광고한다.
    그동안 배포 스크립트는 ★가만히 기다린다★ — 매 배포마다 최대 5분을 버렸다.
    릴리스가 끝난 쪽에서 이걸 한 번 때리면 다음 `/check` 가 바로 새 값을 읽는다.

    ★캐시를 없애지는 않는다★ — 함대 21대가 5분마다 찌르는 걸 전부 GitHub raw 로
    보내면 rate limit 에 걸린다. ★비우는 문만 열어둔다.★
    """
    # ★main 키만 (2026-09-12)★ — 이 캐시는 테넌트 구분이 없는 ★전역★ 이라 지인 키로도
    #   전 함대의 /check 응답을 흔들 수 있었다. 배포 스크립트는 main 키를 쓴다.
    if check_api_key(request) != "main":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    _old = ((_version_cache.get("data") or {}).get("exe") or {}).get("version")
    _version_cache["data"] = {}
    _version_cache["ts"] = 0
    _new = ((await _load_version_json_async()).get("exe") or {}).get("version")
    return {"ok": True, "was": _old, "now": _new}


# ★시험 exe 핀 (주인님 2026-10-11 「테스트할때는 배포 하지말고 빌드해서 테스트 컴퓨터에 넣어서」)★
#   설정 exe_test_pin = {"PC-01": {"version": "1.1.1049.t3", "sha256": "<64hex>", "until": <unix초>}}
#   /check 가 ★그 PC 한 대에만★ 내부망 시드의 시험 파일을 가리킨다. version.json·릴리스·함대 다른 PC 는 그대로.
#   ★GitHub 주소를 주지 않는다★ — 시험 파일은 GitHub 에 없다(404). 시드 주소(lan_seed)가 없으면 핀을 안 준다.
#   ★PC 를 아는 건 요청 본문 pc_id 뿐이다★ — 업데이터 클라이언트가 본문에 pc_id 를 보내야 맞는다(CONTRACTS_대시보드 §20).
_PIN_VER_RE = re.compile(r"^[0-9.]+\.t[0-9]+$")        # seed_server.py 의 `/macro-([\d.]+\.t\d+)\.exe` 와 같은 모양
_PIN_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
# 핀 항목의 선택 필드 "seed" — 운영 시드(8766)를 못 건드릴 때 시험 파일만 따로 내주는 서버 주소(사설 대역 IPv4:포트만, 끝 `/` 없음).
#   아이온2 지정 `^http://(10|172\.(1[6-9]|2\d|3[01])|192\.168)\.[\d.]+:\d{2,5}$` 의 부분집합(점 넷으로 못 박음, ASCII 숫자만).
_PIN_SEED_RE = re.compile(
    r"^http://(10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}):\d{2,5}$",
    re.ASCII)
_PIN_MAX_AHEAD_S = 7 * 86400     # 이보다 먼 만료는 오입력(밀리초 시각 등)으로 보고 무시 — 영영 안 풀리는 핀 방지
_PIN_NOTED: set = set()          # 같은 사유를 로그에 한 번만


def _pin_note(key: str, msg: str) -> None:
    if key in _PIN_NOTED:
        return
    if len(_PIN_NOTED) > 200:
        _PIN_NOTED.clear()
    _PIN_NOTED.add(key)
    print(f"[핀] {msg}")


def _pin_pick(raw, pc_raw, now: float) -> dict | None:
    """설정 값(JSON 문자열)에서 ★이 PC 의★ 유효한 핀을 꺼낸다. 없음·깨짐·만료·형식 오류는 전부 None(= 정식 경로)."""
    if not raw or not pc_raw:
        return None
    try:
        d = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        _pin_note("badjson", "exe_test_pin 이 JSON 이 아니라 무시한다")
        return None
    if not isinstance(d, dict):
        return None
    pc = _base_pc(clean_pc_id(str(pc_raw))).upper()
    if not pc:
        return None
    ent = None
    for k, v in d.items():
        if _base_pc(clean_pc_id(str(k))).upper() == pc:
            ent = v
            break
    if not isinstance(ent, dict):
        return None
    ver, sha, until = ent.get("version"), ent.get("sha256"), ent.get("until")
    if not (isinstance(ver, str) and _PIN_VER_RE.fullmatch(ver)):
        _pin_note("badver:" + pc, f"{pc} 핀의 version 모양이 아니라 무시한다: {str(ver)[:40]!r}")
        return None
    if not (isinstance(sha, str) and _PIN_SHA_RE.fullmatch(sha.lower())):
        _pin_note("badsha:" + pc, f"{pc} 핀의 sha256 이 64자리 16진이 아니라 무시한다")
        return None
    if isinstance(until, bool) or not isinstance(until, (int, float)) or until != until:
        _pin_note("baduntil:" + pc, f"{pc} 핀의 until 이 숫자가 아니라 무시한다")
        return None
    if until <= now:
        return None                                  # 만료 — 정식 경로로 돌아간다
    if until > now + _PIN_MAX_AHEAD_S:
        _pin_note("farthe:" + pc, f"{pc} 핀의 until 이 7일보다 멀어 무시한다(밀리초 시각?)")
        return None
    seed = ent.get("seed")
    if seed is None or seed == "":
        seed = ""                                    # 없음 → 응답 lan_seed 를 쓴다(예전 그대로)
    elif not (isinstance(seed, str) and _PIN_SEED_RE.fullmatch(seed)):
        _pin_note("badseed:" + pc, f"{pc} 핀의 seed 가 사설 IPv4:포트 모양이 아니라 핀을 무시한다: {str(seed)[:60]!r}")
        return None
    return {"pc": pc, "version": ver, "sha256": sha.lower(), "until": float(until), "seed": seed}


@app.post("/check")
async def updater_check(request: Request):
    """updater.exe가 호출 — exe/이미지/updater 업데이트 필요 여부 응답"""
    try:
        body = await request.json()        # ★깨진 JSON·목록 본문은 400 (2026-09-23, 예전엔 500)★
    except Exception:
        raise HTTPException(status_code=400, detail="JSON 파싱 실패")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON 객체가 아닙니다")
    client_exe_ver     = body.get("exe_version", "0.0.0")
    client_img_hashes  = body.get("image_hashes", {})
    if not isinstance(client_img_hashes, dict):   # 목록이면 .get 에서 500 (2026-09-23)
        client_img_hashes = {}
    client_updater_ver = body.get("updater_version", "0.0.0")
    client_edition     = body.get("edition", "main")   # 렌탈 채널(2026-07-26): rental이면 rental exe 배포

    # ★에디션 자기신고 봉쇄(2026-08-06 감사 critical)★ — info.txt에서 edition=rental 한 줄만 지우면
    #   킬스위치가 없는 본판 exe를 받아 영구히 통제 밖으로 나갈 수 있었다. 키를 보내오면
    #   ★키가 곧 채널★이다(렌탈 테넌트 = 무조건 렌탈 채널). 키가 없으면 구버전 업데이터이므로
    #   기존 동작 유지(하위호환) — 대신 그런 요청엔 내부망 시드를 주지 않는다.
    #   ※차단(killed/만료) 테넌트도 채널 판정에는 그대로 쓴다: 업데이트를 막는 게 목적이 아니라
    #     '렌탈 exe를 유지시켜 라이선스 검사를 계속 받게' 하는 게 목적이다.
    _supplied_key = request.headers.get("X-Api-Key", "")
    _ip = _client_ip(request)
    key_tenant = None
    if _supplied_key and not _key_probe_blocked(_ip):
        for _k, _tn in KEY_TO_TENANT.items():
            if _ct_eq(_supplied_key, _k):
                key_tenant = _tn
        if not key_tenant:
            _key_probe_failed(_ip)      # 키 오라클 방지(2026-07-27 조치를 여기에도 적용)
    if key_tenant and key_tenant != "main":
        client_edition = "rental"
    elif key_tenant == "main":
        client_edition = "main"

    ver = await _load_version_json_async()
    result: dict = {}

    # exe 업데이트 체크 (에디션별 채널)
    if client_edition == "rental":
        exe_info = ver.get("rental", {})
        asset_prefix = "rental"
    else:
        exe_info = ver.get("exe", {})
        asset_prefix = "macro"
    server_exe_ver = exe_info.get("version", "0.0.0")
    # ★키 없는 요청엔 '본판'을 주지 않는다(2026-08-06 리뷰 critical)★ — info.txt에서 edition과
    #   control_api_key 두 줄만 지우면 '자칭 main'으로 킬스위치 없는 본판을 받아갈 수 있었다.
    # ★단 자칭 rental은 준다(2026-08-07 수정)★ — 렌탈 exe는 그 자체가 라이선스 검사를 하므로
    #   키 없이 받아가도 실행이 안 된다(license_guard.boot_check가 키 없으면 시작 차단).
    #   반대로 안 주면 ★첫 설치가 조용히 실패한다★ — 사용자 실사고: "rental_updater 실행하면
    #   업데이트는 하는데(이미지 250장) 프로그램을 안 받는다". 보안은 그대로, 설치는 살린다.
    if not key_tenant and client_edition != "rental":
        exe_info = {}
        result["notice"] = "no_key_no_exe"      # 진단용(구버전 업데이터는 무시)

    # ★시험 핀(2026-10-11)★ — main 키로 확인된 요청에만, 그 PC 한 대에만. 시드 주소는 아래 lan_seed 응답과 같은 값이라 한 번만 읽는다.
    _seed = ""
    _pin = None
    if key_tenant == "main":
        try:
            _seed = await get_setting(ns("main", "lan_seed")) or ""
        except Exception:
            _seed = ""
        try:
            _pin = _pin_pick(await get_setting(ns("main", "exe_test_pin")), body.get("pc_id"), time.time())
        except Exception:
            _pin = None
        if _pin and not (_pin["seed"] or _seed):
            #   시험 파일은 GitHub 에 없다 — 시드 주소(핀의 seed 도 응답 lan_seed 도)가 없으면 정식 주소를 주지도, 404 주소를 주지도 않는다(= 핀 무시).
            _pin_note("noseed", f"{_pin['pc']} 핀이 있지만 seed·lan_seed 가 비어 있어 안 준다(시험 파일은 시드에만 있다)")
            _pin = None

    if _pin:
        # 핀 PC: 정식 주소·_dl_prewarm·DL_RELAY 를 타지 않는다. 이미 그 판이면 아무것도 안 준다 —
        #   정식 버전을 광고하면 5분 뒤 시험판이 정식판으로 되돌아간다.
        if _pin["version"] != client_exe_ver:
            result["exe_update"] = {
                "version":      _pin["version"],
                "sha256":       _pin["sha256"],
                "download_url": f"{str(_pin['seed'] or _seed).rstrip('/')}/macro-{_pin['version']}.exe",
            }
            _pin_note(f"serve:{_pin['pc']}:{_pin['version']}:{int(_pin['until'])}",
                      f"{_pin['pc']} ← 시험판 {_pin['version']} (시드, ~{int(_pin['until'])})")
    elif exe_info and server_exe_ver != client_exe_ver:
        result["exe_update"] = {
            "version":      server_exe_ver,
            "sha256":       exe_info.get("sha256"),
            # exe(71MB)는 GitHub Releases(CDN)에서 배포 — raw 429 우회. jsDelivr는 용량초과라 불가.
            # 규칙: 릴리스 태그 v<버전>, 에셋 이름 macro-<버전>.exe / rental-<버전>.exe
            "download_url": f"https://github.com/kevincom-honjong/aion2-macro-releases/releases/download/v{server_exe_ver}/{asset_prefix}-{server_exe_ver}.exe",
        }
        if DL_RELAY and key_tenant:   # ★#255★ 서버 중계(끝 조각 = 에셋 이름 그대로 → 내부망 시드 주소도 그대로)
            #   ★키가 확인된 요청에만(반증 2차 #3)★ — 키 없는 요청(구버전·자칭 rental 첫 설치)은 예전 GitHub 주소 그대로.
            _asset = f"{asset_prefix}-{server_exe_ver}.exe"
            result["exe_update"]["download_url"] = _dl_url(_dl_base(request), _asset)
            _dl_prewarm(ver, _asset)

    # 이미지 업데이트 체크
    # ★배포처는 이 서버 자신 (/img 중계) — jsDelivr 사망 + 함대에서 raw 차단★
    _img_base = str(request.base_url).rstrip('/')
    server_images = ver.get("images", {})
    images_to_update = []
    for fname, server_hash in server_images.items():
        if fname.startswith("."):
            continue
        client_hash = client_img_hashes.get(fname)
        if client_hash != server_hash:
            _egress_add("check_offer", fname, 0)
            images_to_update.append({
                "filename":     fname,
                "sha256":       server_hash,
                "download_url": f"{_img_base}/img/{_urlparse.quote(fname)}",
            })
    if images_to_update:
        result["images_update"] = images_to_update

    # updater 자가 업데이트 체크
    updater_info = ver.get("updater", {})
    server_updater_ver = updater_info.get("version", "0.0.0")
    # ★★업데이터는 ★올라갈 때만★ 준다 — 다운그레이드 금지 (2026-08-22 사고 146-b)★★
    #   옛 조건은 문자열 `!=` 였다. 그런데 업데이터 클라는 자가업데이트를 ★최우선★ 으로
    #   돌리고 성공하면 sys.exit() 한다(client/updater.py:858-861) — 즉 자가업데이트가
    #   걸리면 그 회차 ★매크로 exe 업데이트에 영영 도달하지 못한다.★
    #   실측 지뢰: 소스는 UPDATER_VERSION="3.1.6"(client/updater.py:34) 인데
    #   version.json 의 updater 는 3.1.5 다. 3.1.6 을 빌드해 함대에 깔면
    #     함대 3.1.6 → 서버가 "3.1.5 로 바꿔라" → 자가업데이트 → 재시작 → 다시 3.1.6…
    #   ★전 함대가 매크로 업데이트를 영원히 못 받는 무한 루프★ 가 된다.
    #   되돌리기가 정말 필요하면 version.json 의 updater 버전을 ★더 큰 수★ 로 올린다.
    def _vtup(s):
        out = []
        for p in str(s or "0").split("."):
            try:
                out.append(int(p))
            except Exception:
                out.append(-1)      # 숫자가 아니면 가장 낮게 — 미지 버전으로 되돌리지 않는다
        return tuple(out)
    if server_updater_ver != client_updater_ver and _vtup(server_updater_ver) > _vtup(client_updater_ver):
        result["updater_update"] = {
            "version":      server_updater_ver,
            "sha256":       updater_info.get("sha256"),
            "download_url": updater_info.get("download_url",
                f"{_GH_RAW}/exe/updater.exe"),
        }
        if DL_RELAY and key_tenant:   # ★#255★ version.json 의 raw 주소 대신 서버 중계(키 확인된 요청만 — 반증 2차 #3)
            result["updater_update"]["download_url"] = _dl_url(_dl_base(request), "updater.exe")
            _dl_prewarm(ver, "updater.exe")

    # ★내부망 시드(2026-08-06, updater 3.0.8+)★ — 설정 lan_seed(예: http://172.30.1.70:8766)가
    #   있으면 응답에 실어, 업데이터가 exe를 내부망에서 먼저 받게 한다(같은 SHA256 검증,
    #   실패 시 GitHub 폴백). ★렌탈(edition=rental)은 다른 내부망이므로 제외★.
    #   끄는 법 = 설정 값 비우기 → 다음 /check부터 전 함대 GitHub 복귀. 구버전 업데이터(≤3.0.7)는
    #   이 필드를 몰라서 무시한다(하위호환).
    #   ★키로 main임이 확인된 요청에만 준다(2026-08-06 감사)★ — 예전엔 무인증 요청이 edition=main만
    #   자칭해도 사설 IP가 나갔다. 구버전 업데이터(키 미동봉)는 시드를 못 받고 GitHub로 받는다(무해).
    if key_tenant == "main" and _seed:      # _seed 는 위(시험 핀 판정)에서 한 번 읽었다
        result["lan_seed"] = _seed

    return JSONResponse(result)


# ─────────────────────────────────────────────────────────────────────────────
# 직접 실행 시 (개발용)
# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    print(f"혼종 사령부: http://localhost:{port}")
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
# Tue Apr  7 08:52:44     2026


# ═════════════════════════════════════════════════════════════════════════════
# 계정 자동순환 (2026-08-20 사용자 지시)
# ═════════════════════════════════════════════════════════════════════════════
# 원문: "계정1이 끝났잖아. 이 끝났을때 정보수집한번때려주고 다음 계정으로 자연스럽게
#        넘어가게끔하고 … 이게 플켯다고 하는게 아니라 ★시작을 눌러줫을때만★ 그작업을
#        하면되고 만약에 ★캐릭터이름이 안적혀잇으면 들어가서 진행하지말고 멈추고
#        나한테 알람★ 주는형식으로해"
#        "계정1을 6개중 4개만 끝내고 계정2로 갔어 … 계정2 2캐릭을 다하고 정보수집을
#        다했어 그러면 끝이아니라 ★계정1로 전환해서 남은 2캐릭하고 정보수집★"
#
# ★왜 매크로가 아니라 서버가 주관하나★
#   본컴 런처 전환(switch_launcher)은 ★peer_id★ 가 있어야 하는데 매크로는 파섹 주소록을
#   조회하지 않는다(매크로↔파섹 분리 원칙). 매크로 혼자 바꾸면 원격컴 크롬만 바뀌고
#   본컴은 그대로 → 짝이 안 맞아 "퍼플온이 실행된 PC가 없습니다"(2026-08-20 PC-20·21 실측).
#
# ★★2026-08-20 적대 리뷰 3건에서 나온 결함 23개를 반영한 재작성판★★
#   초판은 요구사항을 ★정반대로 두 번★ 깼다:
#     · 어제 완주가 오늘 완주로 읽혀 ★둘째 날부터 한 번도 안 돌고★ "전 계정 완주"로 종료
#     · 부팅 감지가 새는 경로가 있어 ★사람이 껐다 켜도 계속 돌았다★
#   아래 주석의 [Sn]/[An]/[Cn] 은 그 리뷰 항목 번호다. 지우지 말 것 — 왜 이렇게
#   생겼는지가 전부 거기 있다.
ROT_KEY          = "acct_rotate"      # DB 설정 키(순환 상태 + 부팅 지문)
ROT_ALLOW_KEY    = "rot_allow"        # ★카나리아 게이트★ 허용 PC 목록(쉼표). 비면 아무도 무장 못 함
ROT_TICK         = 30.0               # 엔진 주기(초)
ROT_COLLECT_MAX  = 420.0              # 정보수집 대기 ★하한★ (실제 상한은 _rot_collect_max)
ROT_COLLECT_PER_CHAR = 250.0          # 캐릭 1명당 여유(초) — ★통합 2026-09-12★ PC-07 실측: 6캐릭 28.5분(=285초/캐릭,
                                      #   어비스 시간 판독 포함). 150 이면 22분에 ★멀쩡한 수집을 죽였다★(SHARED_ISSUES_아이온2 #1, 장부 #756)
ROT_COLLECT_HARD_MAX = 2400.0         # 캐릭이 아무리 많아도 40분 (통합 2026-09-12: 30분은 6캐릭 실측 28.5분에 붙어 있었다)
ROT_SWITCH_MAX   = 1200.0             # 계정전환(본컴+원격컴+재시작) 대기 상한
# ★전환 상한은 «마지막 전환 명령» 부터 잰다 · 전환이 진행 중이면 늘린다 (2026-09-24 PC-21, 사고 522 부류)★
#   00:18:50 순환이 switch_launcher → 00:23 첫 시도 실패 → 00:36 사람이 한 대 재시도(switch_account) → 00:37 본컴 전환 진행 중
#   → 00:38:50 «계정2 전환이 20분째 안 끝났습니다» 로 ★전환 도중★ 순환이 꺼졌다(시계가 첫 명령 기준이었다).
#   ① 이 PC(카드 전부)에 단계 시작 뒤 새 전환 명령이 들어왔으면 시계를 그 명령 시각부터 다시 잰다(명령마다 한 번).
#   ② 그래도 상한을 넘었는데 카드가 지금 acct_switching 을 신선하게(5분 안) 보고 중이면 멈추지 않고
#      ROT_SWITCH_HARD(단계 시작 또는 다시 잰 시각부터)까지 늘린다 — 무한 대기는 없다(그물은 남는다).
ROT_SWITCH_HARD  = 2400.0             # 진행 중 연장의 끝(40분)
ROT_SWITCH_CMDS  = ("switch_launcher", "switch_account")
ROT_SWITCH_PROGRESS_FRESH = 300       # acct_switching 보고가 이 초 안이어야 «진행 중»

# ═════════════════════════════════════════════════════════════════════════════
# ★★사고 188 (2026-08-24) — 순환이 ★자기가 일으킨 재시작★ 에 자살한다★★
#
# ★실사고 (PC-23, 07:47~07:50)★
#   07:47:51  [순환] 계정2 로 전환 시작            ← expect_restart=True (20분)
#   07:50:06  런처 14/14 완주 (128초, 실패 0)
#   07:50:37  원격컴 크롬도 'b' 로 전환 완료
#   07:50:53  [순환] 계정2 로 전환 완료 → ▶시작    ← ★expect_restart 를 지웠다★
#   07:50:58  [BOOT#68ff966458d1] 매크로 기동      ← 전환이 일으킨 바로 그 재시작
#   07:50:53  [순환] 매크로가 재시작돼 순환을 해제했습니다
#   실측: /rotate 에 PC-01~22·24 는 전부 남고 ★PC-23 만 사라졌다.★
#
# ★왜★ 같은 사건의 신호 두 개가 ★서로 다른 속도의 경로★ 로 온다.
#     '카드가 살아났다'  = WS 상태보고  → ★즉시★
#     '[BOOT#uuid] 재시작' = 로그 30초 배치 → ★중앙값 55초 · 최대 278초★
#       (같은 파일 _rot_note_boot 주석의 실측치. 81건 중 37건이 60초 이상)
#   게다가 매크로는 ★재시작하기 전에★ 이미 새 계정 이름으로 상태를 보낸다
#   (PC-23b 카드가 07:50:40 에 살아났고 실제 부팅은 07:50:58 이었다).
#   그래서 아래 ③ 전환 대기 분기가 카드를 보자마자 expect_restart 를 False 로
#   지우고, 뒤늦게 도착한 부팅 지문이 '사람이 껐다 켬' 으로 읽힌다.
#   ★전환이 잘 될수록 확실하게 죽는다.★
#
# ★고치는 법★ 전환 확인은 기대를 ★지우는★ 게 아니라 ★짧게 줄이는★ 것이어야 한다.
#   위 6655 줄(업데이트 재시작)이 이미 같은 처방을 쓰고 있었다 — 전환 경로에만
#   안 넣었을 뿐이다. 5분이면 실측 최대 지연 278초를 덮는다. 5분이 지난 뒤의
#   부팅은 진짜 '사람이 껐다 켬' 이므로 예전대로 순환을 해제한다(요구 1 유지).
# ═════════════════════════════════════════════════════════════════════════════
# ★유예 길이★ 위 실측이 중앙값 55초·최대 278초(81표본)다. 300초면 표본 최대를
#   1.08배로 덮을 뿐이라 꼬리가 넘는 건 시간문제다(적대리뷰 F1). 600초로 잡는다 —
#   ★늘려도 안전한 이유는 아래 조건부 처리 때문★ 이다. 그게 없으면 늘리는 만큼
#   "사람이 껐다 켬" 을 놓치는 창이 커진다.
ROT_BOOT_GRACE   = 600.0              # 전환 확인 뒤 늦게 오는 부팅 지문을 삼킬 유예


def _rot_boot_grace(st: dict) -> dict:
    """전환 확인 시점의 기대치 — ★아직 안 온 부팅에만★ 유예를 준다.

    ★왜 조건부인가 (적대리뷰 F3 — 이게 없으면 §A7 을 깬다)★
      초판은 전환 확인 때 유예를 ★무조건★ 다시 세웠다. 그런데 전환의 부팅 지문이
      이미 switching 단계에서 도착해 소비된 경우가 있다(실측: PC-16·PC-22 는 그렇게
      살아남았다). 그때 유예를 또 세우면 ★그 다음에 오는 부팅★ = 사람이 껐다 켠 것
      까지 삼킨다. 그러면 순환이 살아남아 그 계정이 완주 상태일 때 자동으로
      collect_info → switch_launcher 를 쏜다 = ★"켰을 뿐인데 계정이 넘어간다".★
      2026-08-20 에 주인님이 정확히 이 모양을 프로그램 버그로 오해하셨다(§A7).

    ★그래서★ expect_restart 가 아직 True(= 그 전환의 부팅을 아직 못 봤다) 일 때만
      기한을 늘린다. 이미 소비됐으면 예전처럼 False 로 두어 다음 부팅이 정상적으로
      순환을 해제하게 한다. 결과: 흔한 경우 노출 창 = 0, 늦게 오는 경우만 600초.

    ★F4 (기한이 ROT_SWITCH_MAX 총창을 넘을 수 있다)★ 는 의도한 것이다. 전환이
      느렸다는 건 로그 배송도 밀렸을 가능성이 크다는 뜻이라 여기서 깎으면 F1 이
      되돌아온다. 상한은 이 기한이 아니라 ROT_SWITCH_MAX 알람이 따로 건다.
    """
    if not st.get("expect_restart"):
        return {"expect_restart": False}      # 이미 그 부팅을 봤다 — 다시 세우지 않는다
    return {"expect_restart": True, "expect_until": _rot_now() + ROT_BOOT_GRACE}
ROT_START_MAX    = 420.0              # start 후 사냥 진입 대기 상한
# ★사냥으로 치는 상태 (2026-09-24 재지시 #1 P0 — 「어비스·회랑·악몽 중에 사냥 진입 실패 오탐」)★ — 매크로는 사냥 스레드가
#   돌 때 세션에 따라 hunting 을 awakening·dungeon·nightmare·corridor·abyss 로 바꿔 보고한다(lc/config.py report_status
#   remap). 순환이 hunting·moving 만 사냥으로 보면 어비스에서 ▶시작한 카드가 7분(ROT_START_MAX) 뒤 «사냥이 안 잡힙니다» ⛔.
#   ★단 «사냥 시작 확인» 은 셋뿐이다(v4 반증 F1)★ — corridor·nightmare·dungeon·awakening 은 매크로가 ★세션★ 표시로
#   보고한다(dungeon.py·nightmare.py·awakening.py·corridor.py·config.py remap). 사람이 누른 세션이 ▶start 를 밀어내면
#   (loot.py 684-704 «X 진행 중 → 'start' 거부») 그걸 사냥으로 받는 순간 순환은 사냥 단계로 넘어가 ★12시간 침묵★ 했다.
#   → 세션 넷은 «세션 중 대기»: 끝나 idle 이 되면 start 를 ★한 번★ 다시(전환 단계 idle 길로 되돌려 완주 판정도 같은 길),
#     세션 대기 전체는 ROT_SESSION_MAX 로 묶는다.
ROT_HUNT_OK      = ("hunting", "moving", "abyss")                          # 사냥 시작 확인
ROT_SESSION      = ("corridor", "nightmare", "dungeon", "awakening", "surface")   # 세션 중 — 사냥 아님, 끝나길 기다린다
#   ★surface (#208, 2026-09-25)★ 표층 세션 — 매크로가 회랑처럼 보고한다. 빠지면 순환이 «사냥 안 잡힘»/딴 일로 읽고
#   7분 뒤 ⛔ 하거나 세션 위에 ▶start 를 보낸다. ROT_HUNT_LIKE·ROT_SESS_HOLD 는 여기서 따라온다.
ROT_HUNT_LIKE    = ROT_HUNT_OK + ROT_SESSION                                # 계속 움직이는 상태(_rot_active 신선도)
ROT_SESSION_MAX  = 5400.0             # 세션 중 대기 전체 상한(첫 세션 목격부터, 90분) — 넘으면 ⛔
# ★세션 대기로 기다리는 상태 (v4 델타 반증)★ — 세션 넷 + 사람이 손대야 풀리는 두 대기(ROT_HUMAN_WAIT).
#   전환·시작 대기 중 목표 카드가 이 상태면 명령을 보내지 않고 기다린다(각성전 대기에 start 를 넣으면 세션이 깨지고,
#   악몽 대기는 사람이 보스를 잡는 구간일 수 있다). 옛 판은 이 둘을 «사냥 안 잡힘» 으로 7분(작업은 20분)에 ⛔ 했다.
ROT_SESS_HOLD    = ROT_SESSION + ("nightmare_wait", "awakening_wait")
ROT_SESS_IDLE_N  = 2                  # 세션 뒤 idle 이 이만큼 ★연속 틱★ 이어야 ▶start 재시작(한 번뿐)을 쓴다 — 한 틱 깜빡임에 안 쓴다
# ★사냥 단계 절대 상한★ — 예전엔 「사냥 상한 < 무장 수명(TTL)」 을 지켜야 했다.
#   ★TTL 이 없어졌으므로(2026-09-09 주인님 지시) 이제 이 값이 사냥 단계의 유일한 상한이다.★
# ★사고 611★ ROT_HUNT_MAX(사냥 단계 14시간 상한)는 없앴다 — 주인님 지시. 좀비는 `not active` 로 갈린다.
# ══════════════════════════════════════════════════════════════════════════════
# ★★ROT_TTL 은 없앴다 (2026-09-09 주인님 지시) — 다시 만들지 마라★★
#   ★주인님★ 「야 이딴 좇같은건뭐냐 ★순환무장해제하게끔하지마★ 잘돌다가 꺼지는건 뭐야」
#
#   ★무엇이 있었나 (PC-16 14:15:47 실측)★ 파섹 네이티브로 막 붙어서
#   「✔ 04 파섹 접속」 을 찍은 ★바로 그 초★ 에 18시간 TTL 이 걸려 순환이 해제됐다.
#   전환은 정상으로 굴러가는 중이었다 — ★고장이 아니라 시계 때문에 꺼진 것이다.★
#
#   ★왜 없애도 되는가★ TTL 은 「어느 단계에서 굳었나」를 못 본다. 굳은 것은
#   ★단계마다 붙은 상한★ 이 훨씬 먼저 잡는다:
#       hunting  ★상한 없음(사고 611)★ · switching ROT_SWITCH_MAX · collecting 수집 상한
#       starting ROT_START_MAX 7분 · 전환 횟수 ROT_MAX_HOPS 12
#   그래서 TTL 이 실제로 죽인 것은 ★멀쩡히 오래 도는 순환★ 뿐이었다.
#
#   ★남는 위험 (숨기지 않는다)★ 주인님이 ★매크로 핫키★ 로 멈춰두고 손보시는 동안에는
#   해제 신호가 서버로 안 온다(그 경로는 /command 를 안 거친다). 예전엔 TTL 이 18시간
#   뒤 그 무장을 걷어갔는데 이제 안 걷는다 — ★손볼 땐 대시보드에서 ⏹정지를 눌러야 한다.★
# ══════════════════════════════════════════════════════════════════════════════
ROT_MAX_HOPS     = 12                 # 한 번 무장에 허용하는 계정 전환 횟수(마지막 그물)
ROT_ARM_GRACE    = 90.0               # ★무장 직후 유예★ — 매크로가 그 start 를 소화할 시간
ROT_BOOT_DEBOUNCE = 60.0              # 옛 판(마커 없는) 매크로용 [BOOT] 디바운스 [S2]
# ══════════════════════════════════════════════════════════════════════════════
# ★★작업 순환 (2026-08-23 주인님 지시)★★
#   원문: "일일던전 악몽 각성 회랑 정보수집은 다 피씨의 전체계정순환으로 되야할거야"
#         "위쪽상단에 순환용이랑 선택카드만 하는거 두개로 나눠있는게 낫겟네"
#   → 상단 명령바가 두 벌이다. [🎯 선택 카드만] 은 예전 그대로 그 계정 한 번(selCmd),
#     [🔁 전 계정 순환] 은 그 PC 의 ★모든 계정을 돌며★ 같은 작업을 한다(rotCmd).
#
#   완주 순환(사냥)과 ★같은 상태기계를 쓰되 단계가 둘뿐★ 이다: tasking → switching → tasking
#     tasking   : 그 계정에서 작업이 끝나기를 기다린다
#     switching : 다음 계정으로 통짜 전환(본컴 런처 + 원격컴 크롬 + 매크로 재시작)
#
#   ★완료 판정은 '상태가 쉬는 자리로 돌아왔는가' 다★ — 네 모듈 모두 끝에서
#   report_status("idle") 을 부르고 config.running=False 로 사냥까지 내린다(실측):
#     dungeon.py:261/586 · corridor.py:1569/1623 · nightmare.py:423/1220 · awakening.py:139/492
#   그래서 idle 이 ★안정된 종착역★ 이다(작업 뒤에 사냥이 되살아나 idle 을 덮지 않는다).
#   awakening_wait / nightmare_wait 는 "오늘 더 못 한다"라서 같이 종착으로 친다.
ROT_TASKS = ("daily_dungeon", "nightmare", "awakening", "corridor", "collect_info")
ROT_TASK_LABEL = {"daily_dungeon": "일일던전", "nightmare": "악몽", "awakening": "각성",
                  "corridor": "회랑", "collect_info": "정보수집"}
# ★'쉬는 자리' 목록에 paused 를 넣지 않는다★ — 일시정지는 사람이 잠깐 세운 것이지
#   작업이 끝난 게 아니다. 넣으면 주인님이 화면 보려고 멈춘 순간 계정이 넘어간다.
ROT_IDLE_SET = ("idle", "awakening_wait", "nightmare_wait")
# ★★작업 → 매크로가 ★그 작업을 도는 동안★ 보고하는 status (2026-08-28 실측)★★
#   근거는 짐작이 아니라 매크로 소스다:
#     daily_dungeon → dungeon      (lc/dungeon.py:109)
#     corridor      → corridor     (lc/corridor.py:1252, 1470)
#     nightmare     → nightmare    (lc/nightmare.py:189)
#     awakening     → awakening    (lc/awakening.py:123, 533)
#     collect_info  → collecting   (lc/info_collector.py:2440)
#   ★왜 필요한가★ 아래 tasking 분기가 「idle 이 아니다 = 그 작업 중이다」로 읽고 있었다.
#   PC 가 작업과 무관하게 사냥/판매/재연결 중이어도 busy 가 박히고, 그게 끝나 idle 이
#   되는 순간 서버는 ★작업이 끝났다★ 고 읽어 다음으로 넘어간다 = 조용한 유실.
#   계정-우선이 되면서 유실 폭이 계정당 1개 → ★그 계정의 작업 전부★ 로 커졌다.
#   ★표에 없는 작업은 예전 판정을 그대로 쓴다★ — 모르는 것을 새 규칙으로 재지 않는다.
ROT_TASK_BUSY_ST = {
    "daily_dungeon": ("dungeon",),
    "corridor":      ("corridor",),
    "nightmare":     ("nightmare",),
    "awakening":     ("awakening",),
    "collect_info":  ("collecting",),
}
ROT_TASK_GRACE = 150.0                # 명령을 보내고 '바빠지기' 를 기다리는 시간
# ★★그 작업 말고 ★딴 일★ 을 하고 있을 때 기다려 주는 시간 (2026-08-28)★★
#   busy 를 「그 작업의 status 일 때만」 으로 좁히고 나니 ★새 결함★ 이 생겼다:
#   PC 가 계속 사냥 중이면 유휴 자리에 영영 못 오고, 무진전 상한(ROT_TASK_MAX)도
#   ★사냥 때문에 진행 지문이 계속 바뀌어 리셋★ 되므로 순환이 영원히 멈춰 선다.
#   (옛 코드는 틀린 근거로나마 넘어가긴 했다 — 고치면서 더 나쁘게 만들 뻔했다)
#   → 여기서 따로 끊고, ★못 했다는 사유를 남기며★ 다음으로 넘어간다.
ROT_OTHER_MAX = 1200.0                # 20분
# ★★사람이 와야만 풀리는 상태 (2026-08-28 매크로 소스 실측)★★
#   awakening_wait — 각성전 스텝이 끝나고 ★사람이 Scroll Lock 을 눌러야★ 다음이 진행된다.
#     캐릭이 ★각성전 던전 안에 서 있다.★ (lc/awakening.py:138 · config.py:6485)
#     매크로는 이 상태에서 daily_dungeon·nightmare·kill_game 을 ★명시적으로 거부★ 한다
#     (lc/loot.py:260 "일일던전이 끼어들면 세션 파괴"). 하루 1회 콘텐츠라 되돌릴 수 없다.
#   nightmare_wait — 악몽 최종 보스를 ★사람이 손으로 잡아야★ 하는 구간.
#     매크로가 이미 "악몽 최종 보스! 도와주세요" 알람까지 울린 뒤다 (lc/nightmare.py:404).
#   ★ROT_IDLE_SET 에는 둘 다 들어 있다★ — 그건 ★완주(사냥) 순환★ 이 "사냥이 끝났다" 를
#   판정하는 용도라 맞다. 그런데 ★작업 순환★ 이 같은 집합을 쓰면서 "쉬는 자리 = 다음 작업
#   보내도 된다" 로 읽었다. 그러면 ①거부 + 텔레그램이 두 번 울리고 ②거부 목록에 없는
#   corridor 는 ★각성전 던전 안에서 시작돼 세션을 깬다.★ 그래서 여기서 끊는다.
ROT_HUMAN_WAIT = {
    "awakening_wait": "각성전 대기(사람이 Scroll Lock 을 눌러야 진행됩니다)",
    "nightmare_wait": "악몽 최종보스 대기(사람이 손으로 잡아야 합니다)",
}
# ★사유 문구는 사람이 읽는다★ — 그대로 쓰면 텔레그램에 "hunting 중이라 못 했습니다" 가
#   나간다. 대시보드 STATUS_CFG 와 같은 말로 맞춘다(없는 키는 원문 그대로).
ROT_ST_KOR = {"hunting": "사냥", "moving": "이동", "selling": "판매",
              "collecting": "정보수집", "switching": "캐릭 전환",
              "acct_switching": "계정 전환",   # ★사고 392★
              "reconnecting": "재연결",
              "captcha": "캡차", "dungeon": "일일던전", "nightmare": "악몽",
              "awakening": "각성전", "corridor": "회랑", "surface": "표층 진입중", "abyss": "어비스",
              "subquest": "서브퀘", "dead": "사망", "paused": "일시정지",
              "error": "에러", "starting": "시작",
              "nightmare_wait": "악몽 최종보스 대기", "awakening_wait": "각성전 대기", "offline": "오프라인"}
ROT_TASK_MAX   = 90 * 60.0            # 한 계정에서 한 작업의 절대 상한
_ROT: dict[str, dict] = {}            # "tenant::PC-20" → 순환 상태
_ROT_BOOT: dict[str, dict] = {}       # "tenant::PC-20" → {"id": 부팅지문, "at": epoch}
_ROT_SAVED = ""                       # 마지막으로 DB 에 쓴 직렬화본(변경 없으면 안 쓴다)
# ★★사유 없이 사라지는 무장을 잡는다 (2026-08-21 PC-17 미해결건)★★
#   실측: /command 응답은 armed=true 인데 30초 뒤 /status 의 _rot 가 None 이었다.
#   배제한 것 — 허용목록(*), 서버 재시작(uptime 유지), 워커 분리(8회 폴링 동일),
#   BOOT 늦게 도착(그 경로는 알람을 보내는데 알람 없음), stop/exit(이력 없음).
#   ★원인을 못 찾았다.★ 그래서 다음에 같은 일이 나면 ★그 순간을 잡도록★ 흔적을 남긴다.
#   정상 해제(_rot_disarm·_rot_stop·_rot_note_boot)는 사유를 남기므로 조용히 지나가고,
#   ★사유 없이 사라진 것만★ 텔레그램으로 튀어나온다.
_ROT_SEEN: set = set()                # 직전에 무장돼 있던 키들
_ROT_GONE_WHY: dict = {}              # key -> 정상 해제 사유 (한 번 쓰고 소비)
# ★단계 함수가 지금 들고 있는 무장 (2026-09-12 전수조사 G2)★ — _rot_stop 이 st 없이
#   불릴 때 「내가 방금 보던 그 무장인가」를 확인할 재료. 엔진은 PC 를 ★순차로★ 돌므로
#   한 칸이면 된다. (호출부 18곳에 st= 를 일일이 붙이는 대신 자원 쪽에서 한 번에, §A11)
_ROT_STEP_CUR: dict = {"key": None, "st": None}
ROT_ERR_ALARM_N = 3                   # 같은 PC 단계가 이만큼 연속 터지면 사람에게 알린다
ROT_BOOT_GRACE_S = 25                 # 엔진이 부팅 직후 첫 틱 전에 기다리는 초(상태 보고가 채워질 여유)


def _rot_now() -> float:
    return time.time()


ROT_BOOT_MAX = 2000                   # 부팅지문 칸 상한 (함대 24대 × 테넌트 몇 개면 수십 칸)


def _rot_boot_prune() -> None:
    """★부팅지문 상한 (2026-09-23 B2)★ — pc_id 마다 한 칸씩 늘기만 하고 정리가 없어 30초마다 통째로
    직렬화·저장됐다. ★무장된(_ROT) PC 칸은 절대 안 지운다★(②-a: 비면 사람 재부팅을 삼킨다).
    무장 안 된 칸은 지워도 다음 부팅이 「최초 등록 — 판정 보류」로 다시 깔 뿐이다."""
    over = len(_ROT_BOOT) - ROT_BOOT_MAX
    if over <= 0:
        return
    cand = sorted((k for k in _ROT_BOOT if k not in _ROT),
                  key=lambda k: float((_ROT_BOOT.get(k) or {}).get("at") or 0))
    for k in cand[:over]:
        _ROT_BOOT.pop(k, None)


# ── 게임일(하루) 판정 ────────────────────────────────────────────────────────
# ★왜 필요한가 [S1 — 치명]★
#   서버 DB 의 daily_progress 는 ★늙지 않는다.★ upsert_status 가 마지막 보고를 영구
#   보관하고 날짜로 리셋하는 코드가 없다(리셋은 매크로가 자기 로컬 파일에만 한다).
#   그래서 completed 플래그만 보면 ★어제 완주가 오늘도 완주★ 로 읽히고,
#   순환은 계정을 한 번도 안 갈고 "✅ 전 계정 오늘 완주"로 정상 종료해버린다.
#   → completed_time(로컬 KST 문자열, 실측 "2026-08-20 17:51:16")으로 오늘 것만 센다.
#   ★게임일 경계는 새벽 5시★ (slot_manager 의 새벽리셋과 같은 기준).
def _kst_today_key(ts: "datetime | None" = None) -> str:
    """게임일 키. 새벽 5시 이전은 '어제'로 친다."""
    now = ts or (datetime.now(timezone.utc) + timedelta(hours=9))
    if now.hour < 5:
        now = now - timedelta(days=1)
    return now.strftime("%Y-%m-%d")


def _rot_is_today(ts_str: str | None) -> bool:
    """completed_time("YYYY-MM-DD HH:MM:SS", KST)이 오늘 게임일인가. 모르면 False."""
    if not ts_str:
        return False
    try:
        dt = datetime.strptime(str(ts_str)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
    except Exception:
        return False
    return _kst_today_key(dt) == _kst_today_key()


def _rot_progress(card: dict) -> int:
    """그 계정이 ★오늘★ 끝낸 캐릭 수. 슬롯 정보가 아예 없으면 -1(모름)."""
    dp = card.get("daily_progress") or []
    if not dp:
        return -1
    return sum(1 for x in dp
               if x.get("completed") and _rot_is_today(x.get("completed_time")))


def _rot_done(card: dict) -> bool:
    """★오늘★ 이 계정 완주했나 — 슬롯이 있고 전부 완료이며 그 완료가 오늘일 때만 True.

    ★판정 불가는 '미완'으로 떨어뜨린다 [S1]★ — 모르면 가서 확인하는 쪽이 안전하다.
    (반대로 떨어뜨리면 순환이 통째로 안 돈다.)
    """
    dp = card.get("daily_progress") or []
    if not dp:
        return False
    return all(x.get("completed") and _rot_is_today(x.get("completed_time")) for x in dp)


# ── 저장/복원 ────────────────────────────────────────────────────────────────
def _rot_watch_vanish() -> None:
    """무장이 ★사유 없이★ 사라졌으면 알린다. (원인 미상 사고를 다음번에 현행범으로 잡기 위함)"""
    global _ROT_SEEN
    try:
        now_keys = set(_ROT)
        for k in (_ROT_SEEN - now_keys):
            why = _ROT_GONE_WHY.pop(k, "")
            if why:
                continue                          # 정상 해제 — 이미 알렸다
            print(f"[순환] ★★사유 없이 무장이 사라졌다★★ {k} — 원인 미상")
            try:
                _t, _b = split_ns(k)
                asyncio.create_task(_rot_say(
                    _t, _b, "⚠️ 순환 무장이 ★사유 없이★ 사라졌습니다(원인 미상). "
                            "▶시작을 다시 눌러주세요 — 이 메시지 자체가 버그 신고입니다"))
            except Exception:
                pass
        for k in (now_keys - _ROT_SEEN):
            _ROT_GONE_WHY.pop(k, None)            # 재무장 — 옛 사유는 버린다
        _ROT_SEEN = now_keys
    except Exception as e:
        print(f"[순환] 소실 감시 실패(무시): {e}")


async def _rot_save(force: bool = False) -> None:
    """★변경이 있을 때만 쓴다★ — 30초마다 볼륨 DB 를 두드리지 않는다(리뷰 잔소리)."""
    global _ROT_SAVED
    try:
        _rot_watch_vanish()
        blob = json.dumps({"rot": _ROT, "boot": _ROT_BOOT}, ensure_ascii=False, sort_keys=True)
        if not force and blob == _ROT_SAVED:
            return
        await set_setting(ROT_KEY, blob)
        _ROT_SAVED = blob
    except Exception as e:
        print(f"[순환] 저장 실패(무시): {e}")


async def _rot_load() -> None:
    """부팅 시 복원. ★복원 0건도 조용히 넘기지 않는다 [C6-①]★

    Railway 재배포/재시작은 /data 를 통째로 날릴 수 있다(C6). 그러면 무장해둔 PC 가
    ★아무 말 없이★ 순환을 잃고 완주 후 idle 로 영원히 앉아 있게 된다. 활성 카드는
    미완 슬롯이 없어 감시기에도 안 걸린다 — 완전 무음. 그래서 복원 결과를 반드시 남긴다.
    """
    global _ROT_SAVED
    raw = None
    try:
        raw = await get_setting(ROT_KEY)
        if not raw:
            print("[순환] 복원할 상태 없음 (첫 부팅이거나 /data 초기화 — 무장된 PC 는 "
                  "▶시작을 다시 눌러야 합니다)")
            return
        d = json.loads(raw)
        if isinstance(d, dict) and "rot" in d:
            _ROT.update(d.get("rot") or {})
            _ROT_BOOT.update(d.get("boot") or {})
        else:                                   # 옛 포맷(순환만) 호환
            _ROT.update(d or {})
        _ROT_SAVED = raw
        print(f"[순환] 복원 {len(_ROT)}대: {sorted(_ROT)} / 부팅지문 {len(_ROT_BOOT)}건")
    except Exception as e:
        # ★깨진 저장본을 따로 보관하고 사람에게 알린다 (2026-09-12 전수조사 F4)★
        #   초판은 print 뿐이었고, 그러면 _ROT 가 빈 채로 다음 _rot_save 가 ★깨진 blob 을
        #   빈 상태로 덮어써★ 복구 가능성까지 없앴다. 독스트링이 「반드시 남긴다」고 한
        #   그 자리에 사람에게 닿는 채널이 없었다.
        print(f"[순환] ★복원 실패★ 저장본을 {ROT_KEY}.broken 에 보관: {e}")
        try:
            if raw:
                await set_setting(ROT_KEY + ".broken", str(raw)[:200000])
        except Exception:
            pass
        try:
            _chat = (TENANTS.get("main") or {}).get("chat_id") or ""
            if _chat and tg_enabled():
                await tg_send_text(_chat, "🚨 서버 재시작 — 순환 상태 복원에 실패했습니다. "
                                          "무장해둔 PC 는 ▶시작을 다시 눌러야 합니다 "
                                          f"({e.__class__.__name__})")
        except Exception:
            pass


async def _rot_allow(tenant: str = "main") -> set:
    """★카나리아 게이트 [A7-②]★ — CLAUDE.md A7 "한 대에서 검증되기 전에 함대에 뿌리지 않는다".

    비어 있으면 ★아무도 무장하지 못한다.★ 실패해도 안전한 쪽(안 도는 쪽)으로 기운다.
    켜는 법:  POST /rotate/allow  {"pcs": "PC-10"}      ← 한 대로 시작
    넓히는 법: POST /rotate/allow {"pcs": "PC-10,PC-20"}
    전부 허용: POST /rotate/allow {"pcs": "*"}
    """
    try:
        raw = (await get_setting(ns(tenant, ROT_ALLOW_KEY))) or ""
    except Exception:
        raw = ""
    return {x.strip() for x in raw.split(",") if x.strip()}


# ── 알림 ─────────────────────────────────────────────────────────────────────
async def _rot_say(tenant: str, pc_id: str, text: str,
                   routine: bool = False) -> None:
    """순환 알림 — 로그 + 텔레그램.

    ★routine=True 는 텔레그램을 안 보낸다 (2026-08-25 주인님 지시)★
      주인님: "계정5 완주 → 정보수집 시작 이런건 안울려도 될거같은데"
      순환이 ★잘 돌고 있다★ 는 중계는 24대 x 5계정 x 6단계 = ★하루 700건★ 이다.
      그게 시끄러우면 진짜 알람(⛔ 정지)이 그 사이에 묻힌다.
      ★로그와 대시보드에는 그대로 남는다★ — 없앤 건 텔레그램뿐이다.
      ★기본값은 False(울린다)★ — 새 알림을 넣다가 빠뜨려도 안전한 쪽으로 틀린다.
      되돌리려면 아래 호출부의 routine=True 만 지우면 된다.

    ★⛔(정지)는 음소거를 무시한다 [A6-③]★ — 음소거는 '시끄러운 정상 알림'을 끄려는
    것이지 '기능이 죽었다'를 숨기려는 게 아니다. 음소거 중인 PC 의 순환 정지가 무음이면
    아침에 왜 안 돌았는지 아무도 모른다.
    ★로그에는 반드시 "[텔레그램] 중계 전송" 문구를 넣는다★ — ops/watch_all.py 가 그
    문자열로 알람을 줍기 때문이다(그게 없으면 감시기가 순환 사고를 영영 못 본다).
    """
    base = _base_pc(pc_id)
    hard = text.lstrip().startswith(("⛔", "🚨"))
    # ★N3: 매크로 로그 포맷을 그대로 흉내낸다★ — ops/tg_sweep.py 는 줄 맨 앞의
    #   [YYYY-MM-DD HH:MM:SS] 로 시각을 뽑고, watch_all.py 는 ★텍스트 전체★ 로 중복을
    #   거른다. 접두가 없으면 ①시각이 None 이라 '최근 N분' 에서 영구 제외되고
    #   ②같은 문구가 두 번째부터 영영 안 뜬다.
    _ts = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y-%m-%d %H:%M:%S")
    # ★★로그 문구는 '실제로 보냈는가' 를 말해야 한다 (2026-08-20 최종검증 🟠5)★★
    #   초판은 음소거 확인 ★전에★ "중계 전송" 을 찍어서 ①안 보냈는데 보냈다고 적고
    #   ②로그만 보는 감시기가 음소거를 우회해 그대로 울렸다. 로그가 증거인데 거짓이면
    #   A2("증거를 붙인다")가 통째로 무너진다.
    _chat = (TENANTS.get(tenant) or {}).get("chat_id") or ""
    _will_send = (bool(_chat) and tg_enabled()
                  and (hard or (not routine and not _tg_muted(tenant, base))))
    # ★로그는 '왜' 안 보냈는지도 말해야 한다 (§A2)★ — 초판은 routine 무음까지
    #   "음소거/미설정" 이라고 적어 ★이유를 거짓으로★ 말했다. 나중에 "왜 안 왔지" 를
    #   추적할 때 엉뚱한 곳(테넌트 chat_id·PC 음소거)을 파게 된다.
    # ★보낸 뒤에 적는다 (2026-09-12 전수조사 G4)★ — 초판은 보내기 ★전에★ 「중계 전송」
    #   이라 적어서, 텔레그램이 죽어도 로그는 「보냈다」였다. 감시기(watch_all)는 그
    #   문자열로 알람을 줍는다 = 사람은 못 받았는데 기록은 받은 것으로(§A2).
    _sent_ok, _send_err = False, ""
    if _will_send:
        try:
            _mid = await tg_send_text(_chat, f"🔁 {base} · {text}")
            _sent_ok = _mid is not None
            if not _sent_ok:
                _send_err = "mid=None"
        except Exception as _se:
            _send_err = _se.__class__.__name__
    _why = (("중계 전송" if _sent_ok else f"중계 실패({_send_err})") if _will_send
            else "중계 생략(진행중계·routine)" if routine
            else "중계 생략(음소거/미설정)")
    _line = f"[{_ts}] [텔레그램] {_why}: {base} | [순환] {text}"
    # ★N4: base 카드와 ★현역 카드★ 양쪽에 남긴다★ — 순환이 계정 b/c/d 에 있는 동안
    #   base 카드는 other_account 로 강등되고, 감시기는 그 카드를 통째로 건너뛴다.
    #   그러면 "감시기가 줍게 하려고" 넣은 이 줄이 정확히 반대로 작동한다.
    _targets = {base}
    if str(pc_id) != base:
        _targets.add(str(pc_id))
    for _t in _targets:
        try:
            await insert_log(ns(tenant, _t), "warn" if hard else "info", _line)
        except Exception:
            pass
    # ★⛔·🚨 는 대시보드 배너·음성에도 (2026-09-12)★ — 효율 감시(_eff_say)는 같은 급의
    #   사건에 push_alert 를 부르는데 순환 정지만 텔레그램뿐이었다. 텔레그램이 죽은 5분 동안
    #   3대가 ⛔ 정지해도 화면엔 아무것도 안 떴다.
    if hard:
        try:
            await push_alert(tenant, base, "rot", f"[순환] {text}", speak=True, say=str(text)[:60])
        except Exception:
            pass
    if not _will_send:
        print(f"[순환] {base} 텔레그램 생략(음소거/미설정): {text}")
    elif not _sent_ok:
        print(f"[순환] {base} 텔레그램 실패({_send_err}): {text}")


async def _rot_send(tenant: str, pc_id: str, command: str, args: dict | None = None) -> bool:
    """순환이 쓰는 명령 송신 — /command 핸들러와 ★같은 경로★(enrich + 마스킹 저장).
    ★성공/실패를 반환한다 [S13]★ — 호출부는 성공했을 때만 단계를 넘긴다."""
    args = dict(args or {})
    nspc = ns(tenant, pc_id)
    # ★은퇴 가드(2026-09-22)★ — 순환 엔진이 은퇴 id 를 목표로 골랐어도 여기서 막는다.
    #   (_build_full_state 가 pc_status 없는 id 를 후보에서 이미 빼지만, 무장 상태(_ROT)는
    #   별도 저장이라 base 가 armed 로 남아 있으면 여기까지 올 수 있다 — 그물을 하나 더 둔다.)
    if nspc in RETIRED_PCS:
        print(f"[은퇴] {nspc} ▶ {command} 거부(은퇴 목록)")
        return False
    args, _ban_why = _ban_check_cmd(tenant, pc_id, command, args)   # #276 — 순환이 골랐어도 한 번 더
    if _ban_why:
        print(f"[정지] {pc_id} ▶ {command} 거부(순환): {_ban_why}")
        return False
    try:
        send_args = await enrich_cmd_args(tenant, pc_id, command, args)
        db_args = args
        if command in ("switch_launcher", "acct_tour", "switch_account", "find_host"):
            db_args = {**args, "peer_id": (send_args.get("peer_id") or "")[:6] + "…",
                       "parsec_pw": "***" if send_args.get("parsec_pw") else ""}
        cmd_id = await insert_command(nspc, command, db_args)
        await send_command_to_macro(nspc, command, send_args, cmd_id)
        try:
            await _push_cmd_history(tenant)
        except Exception:
            pass
        print(f"[순환] {pc_id} ▶ {command} (#{cmd_id})")
        return True
    except Exception as e:
        print(f"[순환] {pc_id} ▶ {command} ★송신 실패★: {e}")
        return False


# ── 무장 / 해제 ──────────────────────────────────────────────────────────────
async def _rot_arm(tenant: str, pc_id: str, task: str = "",
                   queue: list | None = None, full: bool = False,
                   need_card: bool = False) -> tuple[bool, str]:
    """▶시작 버튼을 누르면 무장. ★부팅이 아니라 사람의 '시작' 이 방아쇠★ (사용자 지시).

    ★task 를 주면 '작업 순환' 이다 (2026-08-23)★ — 사냥 완주가 아니라 그 작업
    (일일던전·악몽·각성·회랑·정보수집)을 PC 의 전 계정에 한 번씩 돌린다.

    ★A7-① 방어★ 초판은 `command == "start"` 면 발신자를 안 가리고 무장했다. 그런데
    /command 로 start 를 쏘는 것은 대시보드 버튼만이 아니다 — 운영 스크립트
    (deploy_to.py · start_idle.py · up_and_start.py · switch_acct.py …)가 전부 쓴다.
    그러면 내가 알람 조치로 한 대를 재개시키는 것만으로 그 PC 에 순환까지 켜지고,
    up_and_start.py 한 번이면 ★함대 전체가 무장★ 된다 = A7("2대 이상에 상태를 바꾸는
    명령을 내 판단으로 보내지 않는다") 우회.
    → 대시보드 ▶시작만 args {"rotate": true} 를 싣고, 그게 있을 때만 무장한다.
    """
    base = _base_pc(pc_id)
    # ★★가짜 PC 는 무장하지 않는다 (2026-08-23)★★
    #   PC-TEST 는 배포 검증 스크립트가 /check 를 두드릴 때 쓰는 이름이라 카드로 남는데,
    #   한 번 무장되면 ★영원히 사냥 중★ 이라 14시간 뒤 "사냥 단계가 14시간째입니다" 라는
    #   유령 알람이 튀어나온다(2026-08-23 실제로 울렸다). 실체가 없으니 조치도 불가능하다.
    if _is_fake_pc(pc_id):
        return False, f"{base} 는 검증용 가짜 PC — 순환 대상이 아님"
    # ★★B-ROT8 (2026-09-23) — 브로드캐스트 id 는 무장하지 않는다★★
    #   /rotate/all 에 allow="*" 면 "all" 이라는 ★실체 없는 키★ 가 무장됐다. 그 좀비는
    #   카드가 없어 아무것도 안 하지만 해제 사유도 없이 영원히 남는다(TTL 은 사고 522 로 없앴다).
    if str(base).strip() in _BROADCAST_IDS:
        return False, f"'{base}' 는 브로드캐스트 id — 순환은 한 대씩만 무장한다"
    if _rot_excluded(tenant, base):                       # ★#460★ 세 무장 길(▶시작·PageUp·/rotate)이 전부 여기를 지난다
        return False, f"{base} 는 순환 영구 제외(주인님 2026-10-24) — 풀려면 DELETE /admin/rot_excluded/{base} (대시보드 «순환 제외 해제»)"
    allow = await _rot_allow(tenant)
    if not allow:
        return False, "허용 목록이 비어 있음 (POST /rotate/allow 로 대상 PC 지정 필요)"
    if "*" not in allow and base not in allow:
        return False, f"{base} 는 허용 목록에 없음"
    # ★B-ROT8 (2026-09-23)★ 카드(pc_status 행)가 하나도 없는 id 도 거절한다 — 오타·옛 이름이
    #   allow="*" 를 타고 무장되면 위와 같은 좀비가 된다. 계정 카드(PC-20b…) 중 하나라도 있으면 된다.
    #   ★사람 입구(/rotate·/command ▶시작)만 need_card=True★ — 핫키는 매크로 로그로 오므로 카드가
    #   이미 있고, ops 시뮬레이터(autoprog_test 게이트)는 DB 행 없이 _rot_arm 을 직접 부른다.
    _has_card = not need_card
    for _lb in ([""] + list(ACCT_SUFFIX)) if need_card else []:
        try:
            if await get_status(ns(tenant, base + _lb)) is not None:
                _has_card = True
                break
        except Exception:
            _has_card = True                  # DB 오류로 멀쩡한 무장을 막지 않는다
            break
    if not _has_card:
        return False, f"{base} 는 카드(상태 보고)가 없는 PC — 순환 대상이 아님"
    key = ns(tenant, base)
    # ★N7: 재무장이 왕복 방지 가드를 리셋하지 않게 이어받는다★
    #   전환 도중 ▶시작을 한 번 더 누르면 hops/visits 가 0 으로 돌아가 계정1↔계정2
    #   무한 왕복 방지가 통째로 풀렸다.
    _old = _ROT.get(key) or {}
    # ★작업이 바뀌면 왕복 가드도 새로 센다★ — 일일던전 순환 뒤에 회랑 순환을 걸면
    #   그건 새 일이다. 같은 작업을 다시 누른 것만 hops 를 이어받아 폭주를 막는다.
    _same = str(_old.get("task") or "") == str(task or "")
    # ★★full = 사냥 + 할일을 ★한 계정에서 다★ 하고 넘어간다 (2026-08-28 주인님)★★
    #   시작은 ★사냥(hunting)★ 이다 — 캐릭터를 다 돌고 나서 plan 을 편다.
    #   그래서 stage 는 작업 순환이 아니라 완주 순환과 같은 hunting 으로 연다.
    _stage0 = "hunting" if (full or not task) else "tasking"
    _ROT_GONE_WHY.pop(key, None)   # ★재무장 — 옛 해제 사유가 남아 소실 감시를 눈멀게 하지 않게 (2026-09-12)★
    _ROT[key] = {"stage": _stage0, "since": _rot_now(),
                 "armed_at": _rot_now(), "expect_restart": False, "target": "",
                 "day": _kst_today_key(),   # ★게임일 [C3]★
                 "task": ("" if full else str(task or "")),
                 # ★full★ 한 계정에서 사냥까지 끝내고 plan 을 편다(주인님 지시)
                 "full": bool(full),
                 # 작업 순환 전용 — sent_at: 명령을 보낸 시각 / busy: 실제로 시작된 증거 /
                 #                  tvisit: 이번 무장에서 작업을 보낸 계정 번호들
                 "sent_at": _rot_now(), "busy": False,
                 # other: 그 작업 말고 ★다른 일★ 을 하고 있던 status (사유 보고용)
                 # retask: 거부 감지 후 재전송을 이미 한 번 했나 (무한 재시도 금지)
                 "other": "", "retask": False,
                 # ★full 도 ★지금 계정★ 을 방문 완료로 넣는다★ — 안 넣으면 한 바퀴 돈 뒤
                 #   ★계정1 로 되돌아가 같은 일을 또 한다★(하네스 T15 가 실측으로 잡았다).
                 "tvisit": ([str(_rot_acct_no(pc_id))] if (task or full) else []),
                 # ★작업 큐 (2026-08-25 주인님 지시)★ — 한 작업이 전 계정을 돌면
                 #   여기서 다음 작업을 꺼내 이어서 돈다. 비면 그때 종료한다.
                 "queue": ([] if full else [str(q) for q in (queue or []) if str(q)]),
                 # ★★plan — 계정-우선 순환 (2026-08-28 주인님 확답)★★
                 #   주인님: "각 계정에 할일다하고 다음계정으로 넘어가는거 맞지?"
                 #   → ★아니었다.★ 원판은 ★작업-우선★ 이었다:
                 #        일일던전을 전 계정 → 회랑을 전 계정 → 악몽을 전 계정.
                 #   차이는 ★계정 전환 횟수★ 다. 계정 4개 · 작업 3개일 때
                 #     작업-우선 = 3바퀴 × 3홉 = ★9회 전환★ (1회 = 본컴+원격컴+재시작 1~2분)
                 #     계정-우선 = ★3회 전환★.  같은 일을 하고 12~18분을 덜 태운다.
                 #   ROT_MAX_HOPS(12) 에도 훨씬 여유가 생긴다.
                 #   plan = ★계정 하나에서 해야 할 작업 전체★. 계정을 옮길 때마다
                 #   queue 를 plan[1:] 로 되감아 새 계정에서 처음부터 다시 돈다.
                 #   ★plan 이 없는 무장(옛 서버가 디스크에 남긴 것)은 아래에서
                 #     예전 작업-우선 경로로 그대로 흘러간다 = 되돌림 없는 이행.★
                 "plan": ([str(q) for q in (queue or []) if str(q)] if full
                          else ([str(task)] + [str(q) for q in (queue or []) if str(q)]
                                if task else [])),
                 "hops": int(_old.get("hops") or 0) if _same else 0,
                 "visits": dict(_old.get("visits") or {}) if _same else {}}
    # ★★②-a: 부팅지문 자리를 미리 깔아둔다★★
    #   _rot_note_boot 은 그 PC 지문을 ★처음 볼 때★ 판정을 보류한다(엉뚱한 해제 방지).
    #   그런데 무장 시점에 자리가 비어 있으면, 그 뒤 ★사람이 껐다 켠 첫 부팅★ 이
    #   통째로 '최초 등록'으로 흡수돼 순환이 살아남는다 = 이 기능이 막으려던 사고 그 자체.
    #   무장된 PC 는 '보류'를 쓸 이유가 없으므로 빈 지문을 심어 prev 가 절대 비지 않게 한다.
    _ROT_BOOT.setdefault(key, {"id": "", "at": _rot_now()})
    return True, ""


def _rot_disarm(tenant: str, pc_id: str, why: str) -> bool:
    key = ns(tenant, _base_pc(pc_id))
    if key in _ROT:
        _ROT_GONE_WHY[key] = why or "disarm"      # ★사유를 남긴다★ (소실 감시가 조용히 넘기게)
        _ROT.pop(key, None)
        print(f"[순환] {key} 해제 ({why})")
        return True
    return False


_BOOT_RE = re.compile(r"\[BOOT#([0-9a-fA-F]{6,})\]")


# ══════════════════════════════════════════════════════════════════════════
# ★★사고 456-b (2026-09-03, 주인님 지시) — ★핫키(PageUp) 시작도 순환을 건다★★
#   ★주인님★ 「페이지업눌러서 사냥시작하는것도 순환걸리게해주고」
#   무장 방아쇠는 지금까지 ★대시보드 ▶시작(args{rotate:true})★ 하나뿐이었다.
#   PC 앞에서 PageUp 을 누르면 사냥은 도는데 순환이 안 걸린다.
#   매크로는 `/command` 를 못 쏘므로(세션 전용, §C6) ★로그 한 줄★ 로 신호한다.
#   ★A7 안전★ 이 신호는 ★그 PC 앞에서 사람이 누를 때만★ 나온다 —
#   운영 스크립트가 쏘는 start 와 달리 함대 전체를 한 번에 무장시킬 수 없다.
# ══════════════════════════════════════════════════════════════════════════
_HOTKEY_ARM_MARK = "계정 순환 무장 요청"


async def _rot_note_hotkey(tenant: str, pc_id: str, message: str) -> None:
    """매크로가 PageUp 으로 사냥을 시작했다고 알리면 순환을 무장한다 (사고 456-b)."""
    if _HOTKEY_ARM_MARK not in str(message or ""):
        return
    base = _base_pc(pc_id)
    key = ns(tenant, base)
    if _ROT.get(key):
        print(f"[순환] {key} 핫키 시작 — 이미 무장돼 있어 그대로 둔다 (사고 456-b)")
        return
    try:
        ok, why = await _rot_arm(tenant, base, full=True)
        print(f"[순환] {key} ★핫키(PageUp) 시작 → 무장 {'성공' if ok else '거부'}★ "
              f"{'' if ok else '— ' + str(why)} (사고 456-b)")
    except Exception as _he:
        print(f"[순환] 핫키 무장 실패(무시): {_he}")


def _rot_note_boot(nspc: str, message: str) -> None:
    """매크로 부팅 감지 — 순환이 일으킨 재시작이 아니면 ★끈다.★

    ★왜 이렇게까지 하나 [S2 — 치명]★
      초판은 로그에 "[BOOT]" 가 있으면 부팅으로 봤다. 독립 검증에서 실측으로 깨졌다:
        · 서버에 실제로 닿는 [BOOT] 줄은 ★"[BOOT] ✅ Gemini 키 정상" 하나뿐★ 이었다
          (부팅 초반 줄들은 report_module.start() 전이라 send_log 가 버린다).
          즉 순환 해제 전체가 ★OCR 키 검증 로그 한 줄★ 에 얹혀 있었다.
        · 로그 경로가 둘인데(WS / HTTP 폴백) HTTP 쪽엔 이 검사가 없었다.
          실측 83회 부팅 중 ★4회는 서버에 [BOOT] 가 아예 안 남았다.★ 그러면
          expect_restart 가 True 로 남아 ★다음번 사람의 재시작을 삼킨다.★
        · 한 배치에 [BOOT] 가 2줄 오면 첫 줄이 expect_restart 를 먹고 둘째 줄이
          순환을 죽인다(이중발화).
      → ①매크로가 부팅마다 ★고유 지문★ `[BOOT#<uuid>]` 을 한 줄 남기고
        ②서버는 ★지문이 바뀌었을 때만★ 부팅으로 판정한다(재전송·이중발화 면역)
        ③WS·HTTP ★두 경로 모두★ 여기를 거친다
        ④지문 없는 옛 판 매크로는 [BOOT] + 60초 디바운스로 폴백한다
    """
    tenant, raw = split_ns(nspc)
    base = _base_pc(raw)
    key = ns(tenant, base)
    m = _BOOT_RE.search(str(message or ""))
    now = _rot_now()
    prev = _ROT_BOOT.get(key) or {}
    if m:
        fp = m.group(1)
        if prev.get("id") == fp:
            return                                   # 같은 부팅 — 재전송/중복
        _ROT_BOOT[key] = {"id": fp, "at": now}
        if not prev:
            _rot_boot_prune()
            # 이 PC 의 부팅 지문을 처음 본다 = 새 부팅인지 서버가 처음 보는 건지 모른다.
            # ★모를 때는 순환을 건드리지 않는다★ (엉뚱한 해제가 더 나쁘다).
            print(f"[순환] {key} 부팅지문 최초 등록({fp[:8]}) — 판정 보류")
            return
    else:
        if "[BOOT]" not in str(message or ""):
            return
        # ★★②-b: 지문을 한 번이라도 본 PC 는 옛 마커를 아예 무시한다★★
        #   새 매크로는 두 줄을 다 낸다: [BOOT#uuid] 와 "[BOOT] ✅ Gemini 키 정상".
        #   앞줄이 expect_restart 를 먹고 뒷줄이 디바운스를 못 넘기면 ★순환이 자기
        #   전환 직후 스스로 죽는다.★ 그리고 60초 디바운스는 부족하다 — 로그는 30초
        #   배치로 올라오고 전송 지연 실측이 중앙값 55초·최대 278초다(81건 중 37건이 60초 이상).
        if prev.get("id"):
            return
        if now - float(prev.get("at") or 0) < ROT_BOOT_DEBOUNCE:
            return                                   # 같은 부팅의 다른 줄
        _ROT_BOOT[key] = {"id": "", "at": now}
        if not prev:
            _rot_boot_prune()

    st = _ROT.get(key)
    if not st:
        return
    if st.get("expect_restart") and _rot_now() <= float(st.get("expect_until") or 0):
        # ★만료 검사 [C2]★ — 기한이 지난 expect_restart 는 소비하지 않는다.
        #   기한 없이 삼키면 며칠 뒤 주인님이 껐다 켠 것까지 "전환 재시작" 으로 읽는다.
        st["expect_restart"] = False
        # ★★단계 시계는 switching 일 때만 되감는다 (적대리뷰 F2)★★
        #   수정 전에는 늦게 온 부팅이 순환을 ★죽였으므로★ 이 줄이 전환 이후 단계에서
        #   돌 일이 없었다. 사고 188 수정으로 그 경로가 새로 열렸다. starting 단계에서
        #   되감으면 ROT_START_MAX(420초) 알람이 최대 유예만큼 밀리고, collecting 도
        #   같다. ★재시작이 실제로 되감는 것은 그 재시작을 기다리던 단계뿐이다.★
        if str(st.get("stage") or "") == "switching":
            st["since"] = now
        # ★소비도 저장한다 (적대리뷰 F6 / N2 주석과 같은 부류)★ — 해제 경로만 force
        #   저장을 걸고 있어서, 소비 직후 30초 안에 Railway 가 재시작하면
        #   expect_restart=True 인 옛 상태가 부활해 ★다음 부팅을 또 삼킨다.★
        try:
            asyncio.create_task(_rot_save(force=True))
        except Exception:
            pass
        _stg = st.get("stage")
        print(f"[순환] {key} 재시작 확인 — 순환 유지 (stage={_stg})")
        return
    # ══════════════════════════════════════════════════════════════════
    # ★★사고 456 (2026-09-03, 주인님 지시) — ★부팅으로 순환을 끄지 않는다★★
    #   ★주인님★ 「순환해제되는거 안됐으면좋겟는디」
    #   옛 규칙은 2026-08-20 A7 사고("내가 프로그램 업데이트하고 켰을뿐인데 바로
    #   사냥시작하던데")의 방어였다. 그때는 ★내가 18대에 start 를 쏜 것★ 이 진짜 원인이고
    #   순환 해제는 그 위에 덧댄 보험이었다. 지금은 주인님이 ★유지★ 를 원하신다.
    #   ★한 줄 우려★ 매크로를 껐다 켜면 순환이 살아 있어 스스로 다음 계정으로 넘어간다.
    #     (그래도 ★사냥 시작 자체★ 는 여전히 사람/순환의 방아쇠가 있어야 한다 —
    #      매크로는 부팅만으로 running=True 가 되지 않는다. CLAUDE.md A7 그대로다.)
    #   ★되돌리는 법★ 아래 두 줄의 주석을 풀면 옛 동작으로 돌아간다.
    # ══════════════════════════════════════════════════════════════════
    #   ★옛 동작(사고 456 전)★ 은 여기서 이렇게 했다 — 되돌리려면 이 네 줄을 살린다:
    #     _ROT_GONE_WHY[key] = "사람이 껐다 켬(BOOT)" ; _ROT.pop(key, None)
    #     asyncio.create_task(_rot_save(force=True))
    #     asyncio.create_task(_rot_say(tenant, base, "매크로가 재시작돼 순환을 해제했습니다…"))
    print(f"[순환] {key} 부팅 감지 — ★순환은 유지한다★ (주인님 지시, 사고 456)")
    return


# ── 카드 선택 ────────────────────────────────────────────────────────────────
def _rot_cards(pcs: list, base: str) -> list:
    return [p for p in pcs if _base_pc(str(p.get("pc_id") or "")) == base]


def _rot_acct_no(pc_id) -> int:
    """카드 id → 계정 번호. PC-20=1, PC-20b=2 … 접미사 없으면 1(본계정)."""
    s = str(pc_id or "").strip()
    if len(s) > 1 and s[-1] in ACCT_SUFFIX and s[-2].isdigit():
        return ACCT_LABELS.index(s[-1]) + 1
    return 1


def _rot_active(cards: list) -> dict | None:
    """지금 살아있는 계정 카드. ★없으면 None★ — cs[0] 폴백을 쓰지 않는다.

    ★두 가지를 같이 본다 [S3 / 리뷰 ②]★
      ① status 가 other_account/offline/no_account 이 아닐 것
      ② ★보고가 신선할 것★ — base 카드(PC-20)의 offline 판정은 매크로가 아니라
         ★업데이터 신선도★ 로 내려간다. 그래서 매크로가 마지막 offline 보고를 못 하고
         죽으면(taskkill·크래시) 카드가 'hunting' 또는 'idle+완주' 로 ★얼어붙는다.★
         그 박제를 현역으로 읽으면 순환이 죽은 매크로에 명령을 쏘고 20분을 버린다.
      동률이면 last_active 가 가장 최신인 카드를 고른다(대시보드 JS 와 같은 규칙).
    """
    live = []
    for c in cards:
        st = str(c.get("status"))
        if st in ("other_account", "offline", "no_account"):
            continue
        # ★★신선도는 '보고해야 마땅한 상태'에만 요구한다 (2026-08-20 실측으로 정정)★★
        #   처음엔 전부 _fresh(300) 을 걸었는데, 그게 ★기능을 통째로 막았다.★
        #   매크로는 idle 이 되면 변경-해시 게이트 때문에 ★수천 초 무보고★ 다
        #   (실측 PC-10 8014초, PC-14 5488초, PC-08 3926초 — 전부 idle).
        #   그런데 순환이 완주를 감지해야 하는 카드가 바로 그 idle 카드다.
        #   → 사냥/이동/수집/전환처럼 ★계속 움직이는 상태★ 는 무보고면 박제로 보고 버리고,
        #     idle 같은 ★가만히 있는 게 정상인 상태★ 는 무보고를 이유로 버리지 않는다.
        #   (박제된 idle 카드에 명령이 나가는 경우는 switching 20분 상한이 ⛔ 로 잡는다 —
        #    조용히 죽는 게 아니라 시끄럽게 실패한다.)
        # ★v4 반증 F2★ 새 다섯 상태(abyss·corridor·nightmare·dungeon·awakening)도 계속 움직이는 상태다 — 무보고면 박제.
        #   (매크로 _auto_report_thread 가 30초마다 보고한다)
        if st in ("hunting", "moving", "collecting", "switching", "acct_switching",
                  "selling", "settling") + ROT_HUNT_LIKE and not _fresh(c.get("last_active"), 300):
            continue
        live.append(c)
    if not live:
        return None
    return max(live, key=lambda c: str(c.get("last_active") or ""))


def _rot_collect_max(cards) -> float:
    """★정보수집 상한은 ★캐릭 수★ 에 따라 다르다 (2026-08-20 PC-09 실측)★

    ★무엇이 문제였나★ 고정 7분이었다. 그런데 실측:
      PC-09(6캐릭) 22:44:35 → 22:54:26 = ★9분 51초★  (98초/캐릭)
      PC-10(2캐릭) 23:01:12 → 23:05:06 = 3분 54초
    6캐릭 계정은 ★애초에 7분 안에 끝날 수가 없다.★ 그래서 PC-09 는 수집을
    정상적으로 마쳤는데도 순환이 두 번 다 죽었다(22:55 / 23:11).
    PC-10 이 통과한 건 캐릭이 2명이라서였지 코드가 옳아서가 아니다.
    ★한 대에서 됐다고 다 되는 게 아니다 — 규모가 다른 케이스로 재봐야 한다.★

    캐릭 수는 카드의 daily_progress 길이로 센다(그 계정이 오늘 돌 슬롯 수 = 수집 대상).
    """
    try:
        n = max((len(c.get("daily_progress") or []) for c in (cards or [])), default=0)
    except Exception:
        n = 0
    return min(ROT_COLLECT_HARD_MAX,
               ROT_COLLECT_MAX + ROT_COLLECT_PER_CHAR * max(0, n))


def _rot_acct_excluded(tenant: str, active: dict, n: int, cards: list | None = None) -> bool:
    """★B-ROT2 (2026-09-23)★ 계정 n 의 카드가 은퇴(RETIRED_PCS)·계정없음(NO_ACCOUNT_PCS)이면 True.

    acct_ids 카탈로그는 매크로가 info.txt 에서 보고한 ★자격증명 목록★ 이라, 주인님이
    대시보드에서 은퇴/계정없음으로 뺀 계정도 그대로 들어 있다. 그 계정으로 switch_launcher 를
    쏘면 은퇴 카드는 보고가 막혀 ROT_SWITCH_MAX(20분)를 헛돌다 ⛔ 로 죽는다.
    """
    try:
        base = _base_pc(str((active or {}).get("pc_id") or ""))
        if not base or n < 1 or n > len(ACCT_LABELS):
            return False
        k = ns(tenant, base + ("" if n == 1 else ACCT_LABELS[n - 1]))
        if k in RETIRED_PCS or k in NO_ACCOUNT_PCS or k in BANNED_ACCTS:   # #276 정지 계정
            return True
        # 카드 status 「no_account」 는 NO_ACCOUNT_PCS 가 덮어쓴 값이다 — 같은 뜻으로 본다
        return any(str(c.get("status")) == "no_account" and _rot_acct_no(c.get("pc_id")) == n
                   for c in (cards or []))
    except Exception:
        return False


def _rot_next_acct(cards: list, active: dict, tenant: str = "main") -> tuple[int, str]:
    """다음으로 갈 계정 번호. 반환 (번호, 사유).
       번호 > 0 : 그 계정으로 간다
       번호 < 0 : |번호| 계정의 캐릭 이름이 없다 → ★정지 + 알람★
       번호 == 0: 갈 곳 없음(전 계정 오늘 완주)

    ★한 바퀴가 아니라 '미완이 없어질 때까지' 다 (2026-08-20 사용자 지시)★
      원문: "계정1을 6개중 4개만 끝내고 계정2로 갔어 … 계정2 2캐릭을 다하고 정보수집을
             다했어 그러면 끝이아니라 ★계정1로 전환해서 남은 2캐릭하고 정보수집★"
      → 지나간 계정이라도 미완이면 다시 간다. 번호가 낮은 미완 계정부터 고른다.
      ★무한 왕복은 호출부가 막는다★ — 갔다 왔는데 진행이 안 늘었으면 세운다.

    ★판정 근거는 매크로가 보고한 acct_ids(자격증명)와 acct_names(캐릭 이름)★
      info.txt 는 그 PC 만 안다(C7). 서버는 파일을 못 읽으므로 보고값을 쓴다.
      ★보고가 아예 없으면(옛 버전 매크로) 판정하지 않고 0 을 돌려 조용히 끝낸다★ —
      "이름이 없다"고 단정해 헛알람을 내는 것보다 낫다.
    """
    ids, names = {}, {}
    saw_names = False
    # ★오래된 것부터 병합 = 최신이 이긴다 [M5]★ — 예전엔 카드 순서에 그냥 의존했다.
    #   매크로는 빈 계정의 키를 아예 안 넣으므로 '빈 값이 최신을 덮는' 방향은 막혀 있지만,
    #   ★며칠 전 카드의 살아있는 이름이 최신의 '삭제됨' 을 덮는★ 방향은 열려 있었다.
    #   주인님이 info.txt 에서 캐릭 이름을 지운 계정으로 순환이 들어간다 = 요구 4 구멍.
    for c in sorted(cards, key=lambda c: str(c.get("last_active") or "")):
        ids.update(c.get("acct_ids") or {})
        if c.get("acct_names") is not None:
            saw_names = True
            names.update(c.get("acct_names") or {})
    cur = _rot_acct_no(active.get("pc_id"))
    done_no = {_rot_acct_no(c.get("pc_id")) for c in cards if _rot_done(c)}
    done_no.add(cur)                    # 방금 끝낸 계정은 다시 고르지 않는다
    for n in range(1, MAX_ACCT + 1):
        if n in done_no:
            continue
        if not str(ids.get(str(n)) or "").strip():
            continue                    # 자격증명 없는 계정 = 없는 계정
        if _rot_acct_excluded(tenant, active, n, cards):
            continue                    # ★B-ROT2★ 은퇴·계정없음 카드는 순환 대상이 아니다
        if not saw_names:
            return 0, "매크로가 계정별 캐릭 이름을 아직 보고하지 않음(구버전) — 순환 보류"
        if not (names.get(str(n)) or []):
            return -n, f"계정{n} 캐릭 이름이 info.txt 에 없다"
        return n, ""
    return 0, "남은 계정 없음"


def _rot_next_acct_task(cards: list, active: dict, st: dict,
                        tenant: str = "main") -> tuple[int, str]:
    """작업 순환에서 다음 계정. 반환 (번호, 사유). 0 = 갈 곳 없음(끝).

    ★완주 순환과 규칙이 다르다 — 여기는 '한 계정 한 번' 이다★
      완주 순환은 daily_progress(슬롯별 완료 + 완료시각)라는 ★서버가 볼 수 있는 근거★ 가
      있어서 "미완이면 다시 간다" 가 가능했다. 그런데 일일던전·악몽·각성·회랑은 서버에
      그런 계정별 완료 기록이 ★없다★ (일일던전만 dungeon_done_at 이 있고 나머지 셋은
      아무것도 없다). 근거 없이 '미완' 을 추측하면 같은 계정을 밤새 왕복한다.
      → 이 모드는 ★이번 무장에서 이미 작업을 보낸 계정(tvisit)을 다시 고르지 않는다.★

    ★캐릭 이름(acct_names)은 요구하지 않는다★ — 완주 순환의 start 는 이름 목록이 있어야
      슬롯을 돌지만, 이 작업들은 그렇지 않다. 특히 collect_info 는 ★그 이름을 만들러
      가는★ 명령이라 이름을 요구하면 이름 없는 계정에 영영 못 간다.
    """
    ids = {}
    for c in sorted(cards, key=lambda c: str(c.get("last_active") or "")):
        ids.update(c.get("acct_ids") or {})
    seen = {str(x) for x in (st.get("tvisit") or [])}
    seen.add(str(_rot_acct_no(active.get("pc_id"))))
    for n in range(1, MAX_ACCT + 1):
        if str(n) in seen:
            continue
        if not str(ids.get(str(n)) or "").strip():
            continue                    # 자격증명 없는 계정 = 없는 계정
        if _rot_acct_excluded(tenant, active, n, cards):
            continue                    # ★B-ROT2★ 은퇴·계정없음 카드는 순환 대상이 아니다
        return n, ""
    return 0, "남은 계정 없음"


def _rot_undone_lines(st: dict) -> list:
    """★B-ROT4 (2026-09-23)★ 이번 무장에서 ★못 한★ 계정·작업 목록(문구). 없으면 []."""
    _ud = (st or {}).get("undone")
    return [str(v) for v in _ud.values()] if isinstance(_ud, dict) else []


def _rot_log_after(line: dict, t0: float) -> bool:
    """★B-ROT6 (2026-09-23)★ 로그 한 줄이 t0(epoch) ★이후★ 에 찍혔나.

    get_logs 는 최근 N줄을 시각 구분 없이 준다 — 그래서 ★지난번★ 무호스트·거부 줄이
    이번 수집/작업을 ⛔ 로 죽이거나 헛재전송을 부르곤 했다. created_at 은 insert_log 가
    적는 UTC naive "%Y-%m-%dT%H:%M:%S"(초 단위 절삭)라 2초 여유를 둔다.
    ★시각이 없거나 못 읽는 줄은 예전처럼 센다★ — logs.created_at 은 NOT NULL 이라 운영 DB 에는
    그런 줄이 없다. 시각 없는 가짜 로그로 도는 ops 시뮬레이터(autoprog_test T8)를 깨지 않기 위해서다.
    """
    try:
        _ca = str((line or {}).get("created_at") or "").replace("Z", "")[:19]
        if not _ca:
            return True
        _ts = datetime.strptime(_ca, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return True
    return _ts >= float(t0 or 0) - 2.0


def _rot_rejected(msg, cmd: str) -> bool:
    """매크로가 그 명령을 거부했다는 줄인가 — 실제 문구 셋(v4 반증 F3): 로그 «→ 'X' 거부»(loot.py 538·658·667·679·690·700),
    텔레그램 «'X'를 거부했습니다»·«'X' 명령을 거부했습니다». 옛 판정은 «'X'를 거부» 하나만 찾아 로그 줄을 못 잡았다."""
    m, q = str(msg or ""), f"'{cmd}'"
    return (q + "를 거부") in m or (q + " 거부") in m or (q + " 명령을 거부") in m


async def _rot_session_wait(tenant: str, base: str, st: dict, status: str, acct_no) -> bool:
    """★세션 중 대기 (v4 반증 F1·F3)★ 카드가 ROT_SESSION(회랑·악몽·일일던전·각성전) 중이면 사냥도 작업도 아니다 —
    기다린다(True). 첫 목격 시각(sess_since)부터 ROT_SESSION_MAX 를 넘으면 ⛔ 로 세우고 False(호출부는 return).
    말은 한 번만(sess_said). sess_* 는 새 전환 단계·사냥 확인 때 지운다."""
    now = _rot_now()
    if not st.get("sess_since"):
        st["sess_since"] = now
    waited = now - float(st.get("sess_since") or now)
    if waited > ROT_SESSION_MAX:
        await _rot_stop(tenant, base,
                        f"⛔ 순환 정지 — 계정{acct_no} 카드가 {ROT_ST_KOR.get(status, status)} 중으로 {int(waited / 60)}분째입니다 "
                        f"(세션 대기 상한 {int(ROT_SESSION_MAX / 60)}분). 화면 확인 필요")
        return False
    # ★v4 델타 반증 높음 1·2★ 세션을 볼 때마다 단계 시계를 다시 잡는다 — 세션이 7분(작업 전환은 20분)을 넘긴 뒤
    #   captcha·reconnecting·paused 가 한 틱만 떠도 «▶시작 뒤 N분» ⛔ 이 나던 것(90분 상한이 사실상 7분).
    #   세션이 끝난 뒤의 그물(ROT_START_MAX·ROT_SWITCH_MAX)은 ★마지막 세션 틱부터★ 그대로 잰다.
    st["since"] = now
    st["sess_idle_n"] = 0
    if not st.get("sess_said"):
        st["sess_said"] = True
        await _rot_say(tenant, base, f"계정{acct_no} 카드가 {ROT_ST_KOR.get(status, status)} 중입니다 — 끝나면 이어갑니다 "
                       f"(최대 {int(ROT_SESSION_MAX / 60)}분)", routine=True)
    return True


def _rot_recv_fresh(card: dict, secs: float) -> bool:
    """카드를 ★서버가 받은 시각★(_updated_at)으로 secs 초 안에 받았나. 모르면 False(모름을 신선으로 읽지 않는다)."""
    a = _age_s(card.get("_updated_at"))
    return a is not None and a <= secs


async def _rot_switch_age(tenant: str, base: str, st: dict, cards: list, age: float) -> tuple:
    """★전환 단계 상한을 잴 나이 + «진행 중이라 늘림» 여부 (2026-09-24 PC-21, 사고 522 부류)★ → (age, extending).

    상한(ROT_SWITCH_MAX)을 넘었을 때만 본다(그 전엔 DB 를 안 읽는다).
      ① 단계 시작(since) 5초 뒤부터 이 PC 카드 중 하나에 들어온 새 전환 명령(ROT_SWITCH_CMDS — 사람의 한 대 재시도
         switch_acct.py 의 switch_account 포함)이 있으면 since 를 그 명령 시각으로 옮긴다(명령 id 마다 한 번).
         순환이 이 단계를 열며 보낸 자기 명령은 since 보다 앞이라 안 걸린다.
      ② 그래도 넘었는데 카드가 acct_switching/switching 을 ROT_SWITCH_PROGRESS_FRESH 초 안에 보고 중이면
         (★서버가 받은 시각 _updated_at 으로 잰다★ — last_active 는 매크로 시계라 PC 마다 최대 301초 어긋난다(1383 주석),
          그걸로 재면 시계 늦은 PC 는 연장이 톱니에 끊긴다: v4 반증 BRK-1)
         ROT_SWITCH_HARD 까지 멈추지 않는다(늘린다는 말은 한 번만). 그 뒤는 예전처럼 ⛔.
    ★호출부는 await 뒤 _alive() 를 다시 본다★ — 여기서 st 를 바꾸는 것은 since·reclock_cmd·switch_ext 뿐."""
    if age <= ROT_SWITCH_MAX:
        return age, False
    t0 = float(st.get("since") or 0)
    try:
        ids = {ns(tenant, str(c.get("pc_id") or "")) for c in (cards or []) if c.get("pc_id")}
        ids.add(ns(tenant, base))
        after = datetime.fromtimestamp(t0 + 5, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        r = await latest_command_after(sorted(ids), ROT_SWITCH_CMDS, after)
    except Exception as e:
        print(f"[순환] {base} 전환 명령 조회 실패: {e}")
        r = None
    if r and r.get("id") != st.get("reclock_cmd"):
        d = _parse_utc_naive(str(r.get("created_at") or ""))
        ts = d.replace(tzinfo=timezone.utc).timestamp() if d is not None else 0.0
        if ts > t0:
            st.update({"since": ts, "reclock_cmd": r.get("id")})
            st.pop("switch_ext", None)
            age = _rot_now() - ts
            if _ROT.get(ns(tenant, base)) is st:       # 조회 await 사이 해제됐으면 죽은 순환에 말하지 않는다
                await _rot_say(tenant, base,
                               f"새 전환 명령({r.get('command')} #{r.get('id')}, {str(r.get('created_at'))[11:19]}Z)이 들어와 "
                               f"전환 상한 {int(ROT_SWITCH_MAX / 60)}분을 그 시각부터 다시 잽니다", routine=True)
            if age <= ROT_SWITCH_MAX:
                return age, False
    if age <= ROT_SWITCH_HARD and any(
            str(c.get("status")) in ("acct_switching", "switching")
            and _rot_recv_fresh(c, ROT_SWITCH_PROGRESS_FRESH) for c in (cards or [])):
        if not st.get("switch_ext"):
            st["switch_ext"] = True
            await _rot_say(tenant, base,
                           f"전환이 {int(age / 60)}분째지만 지금 진행 중(acct_switching 보고)이라 "
                           f"{int(ROT_SWITCH_HARD / 60)}분까지 기다립니다", routine=True)
        return age, True
    return age, False


# ── 상태 기계 ────────────────────────────────────────────────────────────────
async def _rot_stop(tenant: str, base: str, msg: str, st: dict | None = None, routine: bool = False) -> None:
    """순환 정지 + 알림. ★st 를 주면 '내가 아직 그 무장인가' 를 확인하고 지운다★
    (지금은 호출 직전에 await 가 없어 사고가 안 나지만, 하나만 생겨도 주인님이 방금
     다시 누른 무장을 지우게 된다)."""
    key = ns(tenant, base)
    if st is None and _ROT_STEP_CUR.get("key") == key:
        st = _ROT_STEP_CUR.get("st")           # ★단계 함수가 보고 있던 그 무장★ (2026-09-12)
    if st is not None and _ROT.get(key) is not st:
        # ★그 사이 주인님이 다시 무장했다★ — 옛 판단으로 새 무장을 지우지 않는다.
        #   독스트링은 「호출 직전에 await 가 없다」고 적었지만 실제로는 5곳이 await 뒤였다.
        print(f"[순환] {base} 정지 요청이 ★옛 무장★ 을 가리켜 무시했다(그 사이 재무장): {msg}")
        return
    _ROT_GONE_WHY[key] = "rot_stop: " + str(msg or "")[:40]   # ★소실 감시가 오탐하지 않게★
    _ROT.pop(key, None)
    try:
        await _rot_save(force=True)
    except Exception:
        pass
    await _rot_say(tenant, base, msg, routine=routine)


async def _rot_step_pc(tenant: str, base: str, st: dict, pcs: list) -> None:
    """한 물리 PC 의 순환 한 걸음.

    ★st 는 await 마다 바뀔 수 있다 [S6]★ — 사람이 도중에 정지/시작을 누르면
    _ROT[key] 가 사라지거나 ★새 dict 로 교체★ 된다. 그런데 이 함수는 처음 받은 dict
    ★참조★ 를 계속 들고 있으므로, 확인 없이 명령을 쏘면
      · 정지를 눌렀는데 본컴+원격컴 전환이 나가거나
      · 새로 무장했는데 옛 dict 에 stage 를 써서 추적이 끊긴다.
    → 명령을 쏘기 직전마다 _alive() 로 '내가 아직 그 상태 객체인가' 를 확인한다.
    """
    key = ns(tenant, base)

    def _alive() -> bool:
        return _ROT.get(key) is st

    # ★[M1] 여기 있던 TTL 자동 해제는 없앴다 (2026-09-09 주인님 지시)★ — 상수 자리 묘비 참고.
    #   ★[M1] 이 잡던 「카드가 사라진 좀비 엔트리」는 그대로 남는다★ — 아래 `if not cards`
    #   에서 아무 명령도 안 쏘고 물러나므로 ★해를 끼치지 않는다.★ 무장만 살아 있을 뿐이다.
    if _rot_excluded(tenant, base):                  # ★#460★ 이미 무장돼 있던 것도 조용히 푼다(명령 0건)
        await _rot_stop(tenant, base, f"순환 해제 — {base} 는 순환 영구 제외 목록에 있습니다(#460)", st, routine=True)
        return
    cards = _rot_cards(pcs, base)
    if not cards:
        return                                       # 카드가 사라진 PC — 아무것도 안 한다
    await _idv_load()
    _idv = _idv_held(tenant, base)
    if _idv:
        # 사고 667 — 본인 확인 보류가 살아 있다(재배포로 되살아난 무장 등). ⛔ 7분 대신 조용히 멈춘다.
        await _rot_stop(tenant, base, _idv_stop_msg(_idv.get("pc") or base), st, routine=True)
        return
    active = _rot_active(cards)
    stage = str(st.get("stage") or "")
    _task = str(st.get("task") or "")                 # "" 면 완주(사냥) 순환
    _tlabel = ROT_TASK_LABEL.get(_task, _task or "작업")
    # ★작업 순환은 완주 순환의 단계를 쓰지 않는다★ — 옛 판이 디스크에 남긴 상태나
    #   손상값이 섞여 들어와도 작업 모드의 단계는 tasking / switching 둘뿐이다.
    if _task and stage in ("hunting", "collecting", "starting"):
        print(f"[순환] {key} 작업모드({_task})인데 stage='{stage}' → tasking 으로 복구")
        st.update({"stage": "tasking", "since": _rot_now()})
        stage = "tasking"
    if stage not in ("hunting", "collecting", "switching", "starting", "tasking"):
        # ★미지 stage 는 조용히 굳지 않는다 [S9]★ — 옛 포맷/손상값이 들어오면 영구 정지였다.
        print(f"[순환] {key} 알 수 없는 stage='{stage}' → 처음 단계로 복구")
        st.update({"stage": ("tasking" if _task else "hunting"), "since": _rot_now()})
        stage = "tasking" if _task else "hunting"
    age = _rot_now() - float(st.get("since") or 0)

    # ── ★게임일이 바뀌면 왕복 가드를 새로 센다 [C3]★ ───────────────────────
    #   visits 는 '그 계정에 갔을 때 오늘 몇 칸 끝나 있었나' 를 적어두고, 돌아왔을 때
    #   그대로면 "진행 없음" 으로 순환을 세운다. 그런데 ★새벽 5시 게임일 경계★ 를 넘기면
    #   오늘 완료수가 전부 0 으로 떨어지는데 visits 에는 경계 이전의 양수가 남아 있다.
    #   → 5칸이 통째로 남은 계정을 "3개 그대로입니다" 라는 ★사실과 정반대 문구★ 로 죽였다.
    #   hops(12회 상한)도 같은 이유로 하루를 넘기면 부당하게 소모된다.
    _day = _kst_today_key()
    if str(st.get("day") or "") != _day:
        if st.get("day"):
            print(f"[순환] {key} 게임일 바뀜 {st.get('day')} -> {_day} — 왕복 가드 리셋")
        st.update({"day": _day, "visits": {}, "hops": 0})

    # ── ★무장 수명 [C6-②] 는 없앴다 (2026-09-09 주인님 지시)★ ────────────
    #   상수 자리 묘비에 이유와 ★남는 위험★ 을 적어뒀다. 다시 만들지 마라.

    # ★#276 가드★ 매크로가 지금 정지(OUT) 슬롯에 있으면 순환이 할 일이 없다 — 정지 계정은 완주(daily_progress)가
    #   비워져 ① 이 영원히 기다리고(상한 없음, 사고 611) 작업 순환은 정지 계정에 일을 보낸다. 조용히 멈추지 않고 세운다.
    if stage in ("hunting", "tasking") and active and active.get("banned"):
        await _rot_stop(tenant, base,
                        f"⛔ 순환 정지 — 지금 계정{_rot_acct_no(active.get('pc_id'))} 은 {BANNED_LABEL}(#276)입니다. "
                        f"다른 계정으로 전환한 뒤 ▶시작을 다시 눌러주세요")
        return
    # ★#458 (2026-10-16 주인님 «11번 정지 out … 정지됐는데 왜 대시보드에 활성화되잇는거야»)★ 위 가드는 `active`(살아 있는 카드)가
    #   있어야 켜진다 — 그런데 PC 가 꺼져/끊겨 매크로가 보고를 안 하면 active 가 없어 아래 사냥 단계의 `if not active: return`
    #   (사고 611: 시계로 풀지 않는다)에 걸려 PC-11 이 정지(OUT) 등록 뒤에도 stage=hunting 으로 41000초 남았고 카드엔 «🔁 순환» 이 떴다.
    #   이 PC 의 ★모든 카드가 정지 슬롯★ 이면 순환할 곳이 없다 — 시계가 아니라 사실(정지 등록)로 조용히 푼다. 푸는 길 = ▶시작.
    if stage in ("hunting", "tasking") and not active and cards and all(c.get("banned") for c in cards):
        await _rot_stop(tenant, base,
                        f"순환 해제 — {base} 의 계정이 전부 {BANNED_LABEL}(#276)이라 순환할 곳이 없습니다(#458). "
                        f"정지를 풀고 ▶시작을 누르면 다시 걸립니다", st, routine=True)
        return

    # ── ⑤ 작업 순환: 이 계정에서 작업이 끝나기를 기다린다 (2026-08-23) ──────
    #   ★'보냈다' 와 '했다' 는 다르다 (§A2)★ — 명령을 큐에 넣은 것만으로 넘어가면
    #   매크로가 그 명령을 거부했을 때(다른 세션 진행 중 등) 아무 일도 안 하고
    #   순환만 다음 계정으로 굴러간다. 그래서 ★한 번 바빠진 것을 본 뒤에★ 쉬는 자리로
    #   돌아온 것만 완료로 친다(busy 플래그). 끝내 안 바빠지면 유예 뒤 사유를 남기고 넘어간다.
    if stage == "tasking":
        # ★★상한은 "총 소요시간" 이 아니라 "무진전 시간" 이다 (2026-08-24 사고 177)★★
        #   진행 지문이 바뀌면 시계를 0 으로. 캐릭이 9개라 오래 걸리는 PC 를 안 끊는다.
        _fp = (await _rot_progress_fp(tenant, active)) if active else ""
        if _fp and _fp != st.get("fp"):
            st["fp"] = _fp
            st["fp_at"] = _rot_now()                 # ★앞으로 갔다 → 시계 리셋★
        _stall = _rot_now() - float(st.get("fp_at") or st.get("sent_at") or st.get("since") or 0)
        if _stall > ROT_TASK_MAX:
            await _rot_stop(tenant, base,
                            f"⛔ 순환 정지 — {_tlabel} 이 {int(_stall/60)}분째 "
                            f"★아무 진전이 없습니다★(총 {int(age/60)}분 경과). 화면 확인 필요")
            return
        if not active:
            return                                   # 매크로가 죽음 = 순환이 다룰 일이 아니다
        _s = str(active.get("status") or "")
        # ★사람이 와야 풀리는 상태면 ★작업을 보내지 않고 세운다★ (2026-08-28)★
        #   계정을 바꿔서도 안 된다 — 캐릭이 각성전 던전 안에 서 있는 채로 전환된다.
        if _s in ROT_HUMAN_WAIT:
            # ══════════════════════════════════════════════════════════
            # ★★두 대기는 다르다 — 각성전만 세운다 (2026-08-29 주인님 지시)★★
            #   주인님: "악몽이끝나고 다음계정으로 넘어가야하는데 그게안되네"
            #   · awakening_wait = ★세션이 아직 안 끝났다★ (다음 Scroll Lock 대기).
            #     캐릭이 각성전 던전 안이라 전환하면 하루 1회 콘텐츠가 깨진다 → 그대로 세운다.
            #   · nightmare_wait = ★세션이 끝난 뒤의 표식★ 이다.
            #     `lc/nightmare.py _finish_session` 이 `nightmare_active=False` +
            #     `release_pause("nightmare")` 한 ★뒤에★ 이 상태를 보고한다.
            #     실측(2026-08-29 내부망 촬영, PC-01·PC-07b ★둘 다★): 캐릭터 선택창.
            #     `lc/loot.py` 의 거부 가드도 `awakening_waiting` 만 본다 —
            #     nightmare 대기는 collect_info·switch_launcher 를 막지 않는다.
            #     `ROT_IDLE_SET` 에도 이미 들어 있다(쉬는 자리로 인정된 상태).
            #   → 악몽은 ★이 계정만 접고 다음 계정으로★ 간다. 알림은 계정당 1회 남긴다 —
            #     「손으로 잡을 캐릭이 있다」는 사실이 사라지면 안 된다.
            # ══════════════════════════════════════════════════════════
            if _s != "nightmare_wait":
                await _rot_stop(tenant, base,
                                f"⛔ 순환 정지 — {ROT_HUMAN_WAIT[_s]}. "
                                f"★사람이 처리한 뒤 다시 눌러주세요.★ "
                                f"(여기서 {_tlabel} 을 보내면 매크로가 거부하거나, "
                                f"거부 목록에 없는 작업은 진행 중인 콘텐츠를 깹니다)", st)
                return
            _nm_acct = _rot_acct_no(active.get("pc_id"))
            _nm_seen = [str(x) for x in (st.get("_rot_nm_skipped") or [])]
            if str(_nm_acct) not in _nm_seen:
                _nm_seen.append(str(_nm_acct))
                st["_rot_nm_skipped"] = _nm_seen
                await _rot_say(tenant, base,
                               f"⚠ 계정{_nm_acct} — {ROT_HUMAN_WAIT[_s]} "
                               f"★남은 작업은 접고 다음 계정으로 갑니다.★ "
                               f"(그 캐릭은 나중에 사람이 잡아주십시오)")
            st["queue"] = []          # ★이 계정 남은 작업만 접는다★ — 아래 full 분기로 흘러간다
            st["retask"] = False
        _want_st = ROT_TASK_BUSY_ST.get(_task) or ()
        if _s not in ROT_IDLE_SET:
            # ★'뭔가 하고 있다' 와 '★그 작업★ 을 하고 있다' 는 다르다 (2026-08-28)★
            if (not _want_st) or _s in _want_st:
                if not st.get("busy"):
                    st["busy"] = True                # ★그 작업이 실제로 시작된 증거★
                    st["other"] = ""
                    print(f"[순환] {key} {_tlabel} 진행 확인(status={_s})")
                return
            if st.get("busy"):
                return                               # 이미 시작한 뒤의 딴 상태 — 기다린다
            # ── 그 작업이 아니라 ★딴 일★ 을 하고 있다 (사냥 등) ──────────────
            # ★★B-ROT3 (2026-09-23)★★ 시계는 「딴 일」에 ★들어설 때만★ 건다. 초판은 status 가
            #   바뀔 때마다(사냥↔이동은 2분마다 뒤집힌다) other_at 을 다시 걸어 20분 상한이
            #   ★영영 안 찼다★ — 진행 지문(_rot_progress_fp)도 status 를 담아 무진전 상한까지 같이 리셋됐다.
            #   이름표(other)만 최신으로 바꾸고 시계는 그대로 둔다.
            if not st.get("other") or not st.get("other_at"):
                st["other_at"] = _rot_now()
            st["other"] = _s
            # ★영원히 기다리지 않는다★ — 사냥 중이면 진행 지문이 계속 바뀌어
            #   무진전 상한이 리셋되므로 여기서 끊지 않으면 순환이 굳는다.
            if _rot_now() - float(st.get("other_at") or 0) < ROT_OTHER_MAX:
                return
            # 상한을 넘겼다 → 아래 '쉬는 자리' 로 흘려보내 ★사유를 남기고★ 넘어간다
        # ── 여기부터 — 끝났거나, 아직 시작을 안 했거나, ★딴 일만 하다 상한을 넘겼거나★
        _undone = ""          # 비어 있지 않으면 ★이 계정에서 그 작업을 못 했다★
        _oth = str(st.get("other") or "")
        if not st.get("busy"):
            if (not _oth) and (_rot_now() - float(st.get("sent_at") or st.get("since") or 0)
                               < ROT_TASK_GRACE):
                return                               # 아직 시작 전일 수 있다 — 기다린다
            # ★★거부됐으면 딱 한 번 다시 보낸다 (2026-08-28 적대검증 [높음-2])★★
            #   _rot_send 는 ★큐에 넣기★ 성공만 True 다. 매크로가 "이전 명령 처리 중"
            #   으로 거부하면 ack 도 재큐도 없이 사라진다 — 아래 collecting 분기에는
            #   이미 같은 방어가 있는데(recollect) 작업 순환에는 없었다.
            #   그때 로그의 "'<명령>'를 거부" 는 ★그 PC 가 직접 찍은 확정 증거★ 다.
            if not st.get("retask"):
                try:
                    _tlg = await get_logs(ns(tenant, str(active.get("pc_id") or base)),
                                          limit=40)
                except Exception:
                    _tlg = []
                # ★B-ROT6 (2026-09-23)★ ★이번에 보낸 뒤★ 찍힌 줄만 본다 — 옛 거부 줄에 속지 않게
                _t0 = float(st.get("sent_at") or st.get("since") or 0)
                if any(_rot_rejected(_l.get("message"), _task)
                       for _l in (_tlg or []) if _rot_log_after(_l, _t0)):
                    st["retask"] = True
                    print(f"[순환] {base} {_task} 거부 감지 → 재전송")
                    if not _alive():
                        return
                    if await _rot_send(tenant, str(active.get("pc_id")), _task, {}):
                        if not _alive():
                            return
                        st.update({"sent_at": _rot_now(), "since": _rot_now()})
                        await _rot_say(tenant, base,
                                       f"{_tlabel} 이 거부돼 있었습니다 → 다시 보냈습니다")
                    return
            _undone = (f"★{ROT_ST_KOR.get(_oth, _oth)} 중이라 못 했습니다★" if _oth
                       else f"할 게 없었습니다(status={_s})")
            # ★★B-ROT4 (2026-09-23)★★ 못 한 계정·작업을 적어 둔다 — 초판은 끝에서 이걸 잊고
            #   「✅ 순환 종료 — 전 계정 완료」 라고 ★사실과 다른 초록★ 을 보냈다.
            _ud = st.get("undone")
            if not isinstance(_ud, dict):
                _ud = {}
            _ud[f"{_rot_acct_no(active.get('pc_id'))}:{_task}"] = (
                f"계정{_rot_acct_no(active.get('pc_id'))} {_tlabel}: {_undone}")
            st["undone"] = _ud
        nxt, why = _rot_next_acct_task(cards, active, st, tenant)
        # ══════════════════════════════════════════════════════════
        # ★★계정-우선 — 이 계정에 남은 작업을 ★먼저★ 다 한다 (2026-08-28)★★
        #   주인님: "각 계정에 할일다하고 다음계정으로 넘어가는거 맞지?"
        #   plan 이 있으면 계정을 바꾸기 ★전에★ 이 계정에서 queue 를 비운다.
        #   ★tvisit·hops·visits 는 건드리지 않는다★ — 계정을 옮긴 게 아니다.
        #   ★fp/fp_at 은 반드시 되감는다★ — 무진전 시계(ROT_TASK_MAX)가 앞 작업의
        #     마지막 진전 시각부터 계속 흐르면, 오래 걸린 작업 뒤의 새 작업이
        #     시작하자마자 "N분째 아무 진전이 없습니다" 로 죽는다.
        #     (옛 큐 경로는 fp 만 비우고 fp_at 을 안 비웠다 = 같은 함정)
        # ══════════════════════════════════════════════════════════
        _plan = [str(x) for x in (st.get("plan") or []) if str(x)]
        _aq = [str(x) for x in (st.get("queue") or []) if str(x)]
        if _plan and _aq:
            _nt = _aq.pop(0)
            _acct_now = _rot_acct_no(active.get("pc_id"))
            if not _alive():
                return
            if not await _rot_send(tenant, str(active.get("pc_id")), _nt, {}):
                return                    # ★송신 실패면 단계를 안 넘긴다 [S13]★
            # ★await 뒤에는 반드시 다시 확인한다 [S6]★ — 그 사이 사람이 ■정지를
            #   눌렀으면 _ROT[key] 가 사라졌거나 새 dict 로 바뀌었다. 확인 없이 쓰면
            #   ★없는 순환에 대해 「시작했습니다」를 로그에 남긴다★ (적대검증 [높음-3])
            if not _alive():
                return
            st.update({"queue": _aq, "task": _nt, "stage": "tasking",
                       "since": _rot_now(), "sent_at": _rot_now(), "busy": False,
                       "other": "", "retask": False,
                       "fp": "", "fp_at": _rot_now()})
            await _rot_save(force=True)
            # ★문구가 사실과 달라지면 안 된다 (적대검증 [높음-1])★ — 예전엔
            #   "다음 계정으로" 라고 찍고 바로 같은 계정에 다음 작업을 보냈다.
            #   못 한 경우는 routine 을 풀어 ★텔레그램으로도★ 알린다(조용한 유실 금지).
            await _rot_say(tenant, base,
                           (f"계정{_acct_now} 는 {_tlabel} {_undone} → " if _undone
                            else f"계정{_acct_now} 「{_tlabel}」 끝 → ")
                           + f"★같은 계정★ 에서 「{ROT_TASK_LABEL.get(_nt, _nt)}」 시작 "
                             f"(이 계정 남은 작업 {len(_aq)}개)",
                           routine=not _oth)
            return
        # ══════════════════════════════════════════════════════════
        # ★★full 순환: 이 계정 할 일이 끝났으면 ★정보수집★ 으로 간다 (2026-08-28)★★
        #   계정 전환은 정보수집이 끝난 뒤 완주 순환의 경로가 한다 —
        #   미완 계정 우선·왕복 가드(visits)를 그대로 쓰기 위해서다.
        # ══════════════════════════════════════════════════════════
        if st.get("full") and not _aq:
            st["char_before"] = str(active.get("_char_collected_at") or "")
            st["collect_pc"] = str(active.get("pc_id") or "")   # ★B-ROT1★ 수집 증거는 이 카드에서만
            if not _alive():
                return
            if not await _rot_send(tenant, str(active.get("pc_id")), "collect_info", {}):
                return
            if not _alive():
                return
            _acct_done = _rot_acct_no(active.get("pc_id"))
            st.update({"stage": "collecting", "task": "", "queue": [],
                       "since": _rot_now(), "recollect": False,
                       "other": "", "retask": False})
            await _rot_save(force=True)
            await _rot_say(tenant, base,
                           (f"계정{_acct_done} 는 {_tlabel} {_undone} → " if _undone
                            else f"계정{_acct_done} 「{_tlabel}」 끝 → ")
                           + "이 계정 할 일 완료 → 정보수집",
                           routine=not _oth)
            return
        if nxt == 0:
            # ══════════════════════════════════════════════════════════
            # ★★작업 큐 — 다음 할 일로 이어간다 (2026-08-25 주인님 지시)★★
            #   "버튼 딱 누르면 아무것도 안하는 컴퓨터를 대상으로 전체 계정들 중에
            #    할일 즉, 일일던전 악몽 회랑 같은거 해야할거 딱 자동진행"
            #   한 작업이 전 계정을 다 돌면 여기로 온다. 큐가 남았으면 끄지 않고
            #   ★다음 작업으로 갈아끼운다.★ 계정 순회는 처음부터 다시 센다
            #   (tvisit/hops/visits 리셋) — 새 작업이니 전 계정을 다시 돌아야 한다.
            # ══════════════════════════════════════════════════════════
            _q = [str(x) for x in (st.get("queue") or []) if str(x)]
            if _q:
                _nt = _q.pop(0)
                _acct_now = str(_rot_acct_no(active.get("pc_id")))
                if not _alive():
                    return
                if not await _rot_send(tenant, str(active.get("pc_id")), _nt, {}):
                    return           # ★송신 실패면 단계를 안 넘긴다 [S13]★
                st.update({"queue": _q, "task": _nt, "stage": "tasking",
                           "since": _rot_now(), "sent_at": _rot_now(), "busy": False,
                           "tvisit": [_acct_now], "hops": 0, "visits": {},
                           # ★fp 만 비우면 무진전 시계가 앞 작업 시각부터 계속 흐른다★
                           "fp": "", "fp_at": _rot_now()})
                await _rot_save(force=True)
                await _rot_say(tenant, base,
                               f"✅ {_tlabel} 전 계정 완료 → 다음 작업 "
                               f"「{ROT_TASK_LABEL.get(_nt, _nt)}」 시작 "
                               f"(남은 작업 {len(_q)}개)", routine=True)
                return
            # ★마지막 작업 이름만 말하면 나머지가 돌았는지 알 수 없다 (적대검증 [중간-1])★
            #   이 메시지는 routine 이 아니라 ★텔레그램으로 나간다.★
            _pl = [str(x) for x in (st.get("plan") or []) if str(x)]
            _plt = " → ".join(ROT_TASK_LABEL.get(t, t) for t in _pl) if _pl else _tlabel
            _udl = _rot_undone_lines(st)
            await _rot_stop(tenant, base,
                            (f"⚠ 순환 종료 — 「{_plt}」 {len(st.get('tvisit') or [])}개 계정을 돌았지만 "
                             f"★못 한 것이 {len(_udl)}건★ 있습니다:\n" + "\n".join(_udl)) if _udl else
                            f"✅ 순환 종료 — 「{_plt}」 전 계정 완료 "
                            f"({len(st.get('tvisit') or [])}개 계정)")
            return
        if int(st.get("hops") or 0) + 1 > ROT_MAX_HOPS:
            await _rot_stop(tenant, base,
                            f"⛔ 순환 정지 — 계정 전환을 {ROT_MAX_HOPS}회 했습니다(상한). 확인 필요")
            return
        if not _alive():
            return
        # ★peer_id 없으면 반쪽 전환이 된다 — 완주 순환과 같은 방어 (2026-08-20 PC-22 실사고)★
        try:
            _pm = await _get_parsec_map(tenant)
            if not _alive():
                return                               # ★B-ROT7-b (2026-09-24)★ 주소록 await 사이 정지/재무장
            _num = "".join(ch for ch in base if ch.isdigit()).lstrip("0") or base
            if not (_pm.get(_num) or _pm.get(base)):
                await _rot_stop(tenant, base,
                                f"⛔ 순환 정지 — 파섹 주소록에 {base} 의 peer_id 가 없습니다. "
                                f"본컴 런처를 못 바꿔 반쪽 전환이 됩니다. "
                                f"관제컴에서 parsec_multi.py push 후 다시 눌러주세요")
                return
        except Exception as _pe:
            print(f"[순환] {base} 주소록 확인 실패(계속 진행): {_pe}")
        # acct_index 는 1 고정 [S11] — 완주 순환과 같은 이유(런처 드롭다운의 '다른 계정' 줄 번호)
        if not _alive():
            return                                   # ★B-ROT7-b★ 주소록 확인이 예외로 끝나도 보내기 직전 한 번 더
        ok = await _rot_send(tenant, str(active.get("pc_id")), "switch_launcher", {
            "acct_index": 1, "acct_no": nxt,
            "acct_label": f"계정{nxt}", "chrome_label": ACCT_LABELS[nxt - 1], "launch": True,
        })
        if not ok or not _alive():
            return
        st.setdefault("tvisit", []).append(str(nxt))
        _upd = {"stage": "switching", "since": _rot_now(), "switch_ext": False, "reclock_cmd": None,
                "sess_since": None, "sess_restarted": False, "sess_said": False, "sess_idle_n": 0,
                "expect_restart": True,
                "expect_until": _rot_now() + ROT_SWITCH_MAX,
                "target": ACCT_LABELS[nxt - 1],
                "hops": int(st.get("hops") or 0) + 1}
        # ★새 계정에서는 plan 을 처음부터 다시 돈다 (계정-우선)★
        #   switching 분기가 다음 틱에 st["task"] 를 그대로 보내므로 여기서 갈아둔다.
        if _plan and not st.get("full"):
            _upd.update({"task": _plan[0], "queue": _plan[1:],
                         "other": "", "retask": False,
                         "fp": "", "fp_at": _rot_now()})
        st.update(_upd)
        _rest = (f" (계정{nxt} 에서 {' → '.join(ROT_TASK_LABEL.get(t, t) for t in _plan)})"
                 if len(_plan) > 1 else "")
        await _rot_say(tenant, base,
                       (f"{_tlabel} {_undone} → 계정{nxt} 로 전환" if _undone
                        else f"{_tlabel} 끝 → 계정{nxt} 로 전환") + _rest,
                       routine=not _oth)
        return

    # ── ① 사냥 중 — 완주를 기다린다 ────────────────────────────────────────
    if stage == "hunting":
        # ★★사고 611 (주인님 2026-09-18·19 두 번) — 「아직도 순환 14시간 되면 순환 풀어버리던데
        #   저번에 그거 없애라 했는데」★★ 사고 522 때 ★18시간 ROT_TTL 만★ 없애고 이 사냥 단계
        #   상한(ROT_HUNT_MAX 14h)은 남겨 뒀다 — 내가 「단계별 상한은 그대로」 로 좁게 읽었다.
        #   어비스 무한사냥·긴 사냥은 14시간을 넘기는 게 정상이라 이 상한이 ★멀쩡한 순환을 껐다.★
        #   → 사냥 단계는 ★완주 신호로만★ 넘어간다. 좀비(매크로 죽음)는 바로 아래
        #     `if not active: return` 이 이미 다룬다 — 상한 없이도 갈린다.
        pass
        if not active:
            return                                   # 매크로가 죽음 = 순환이 다룰 일이 아니다
        if str(active.get("status")) != "idle" or not _rot_done(active):
            return
        # ★★무장 직후 유예 [2026-08-21 PC-09 실사고]★★
        #   ★무엇이 있었나★ 주인님이 ▶시작을 누르면 매크로는 그 start 를 소화하느라
        #   30초 넘게 바쁘다(캐릭선택창 이동 → 슬롯 진입 → 완주 판정 = 실측 33초).
        #   그런데 서버는 무장 ★19초 뒤★ 다음 tick 에서 'idle + 완주' 를 보고 곧바로
        #   collect_info 를 쐈고, 매크로는 "이전 명령 처리 중 → 거부" 하며 ★조용히 버렸다.★
        #   loot.py 의 그 경로는 ack 도 재큐도 없다. 그런데 _rot_send 는 '큐에 넣기' 에
        #   성공했으므로 True 를 돌려주고, 순환은 collecting 으로 넘어가
        #   ★아무도 수집을 안 하는 채로★ 상한(최대 30분)을 태웠다.
        #   = A2 그 자리(배달됨 ≠ 실행됨). 실측 PC-09 16:40:50 start / 16:41:09 거부.
        #   → 무장 직후에는 그 start 가 끝날 시간을 준다. 이미 사냥 중이던 PC 는
        #     유예가 그냥 흘러가므로 무해하다.
        if _rot_now() - float(st.get("armed_at") or 0) < ROT_ARM_GRACE:
            return
        acct = _rot_acct_no(active.get("pc_id"))
        # ★수집 전후를 비교할 기준점 [S10 / A2-②]★ — 초판은 존재하지도 않는 필드명
        #   (char_updated_at)을 저장하고 읽지도 않았다. 실제 필드는 _char_collected_at.
        # ══════════════════════════════════════════════════════════════
        # ★★full 순환: 완주했으면 ★이 계정에서 할 일부터★ 한다 (2026-08-28)★★
        #   정보수집은 할 일을 다 끝낸 뒤에 한다 — 수집이 마지막이어야
        #   그 계정의 최종 상태(티켓·진행도)가 서버에 남는다.
        # ══════════════════════════════════════════════════════════════
        _fplan = [str(x) for x in (st.get("plan") or []) if str(x)]
        if st.get("full") and _fplan:
            if not _alive():
                return
            if not await _rot_send(tenant, str(active.get("pc_id")), _fplan[0], {}):
                return                               # ★송신 실패면 단계를 안 넘긴다 [S13]★
            if not _alive():
                return
            st.update({"stage": "tasking", "task": _fplan[0], "queue": _fplan[1:],
                       "since": _rot_now(), "sent_at": _rot_now(), "busy": False,
                       "other": "", "retask": False, "fp": "", "fp_at": _rot_now()})
            await _rot_save(force=True)
            await _rot_say(tenant, base,
                           f"계정{acct} 사냥 완주 → 이 계정에서 "
                           f"「{' → '.join(ROT_TASK_LABEL.get(t, t) for t in _fplan)}」 시작",
                           routine=True)
            return
        st["char_before"] = str(active.get("_char_collected_at") or "")
        st["collect_pc"] = str(active.get("pc_id") or "")   # ★B-ROT1★ 수집 증거는 이 카드에서만
        if not _alive():
            return
        if not await _rot_send(tenant, str(active.get("pc_id")), "collect_info", {}):
            return                                   # ★송신 실패면 단계를 넘기지 않는다 [S13]★
        if not _alive():
            return
        st.update({"stage": "collecting", "since": _rot_now(), "recollect": False})
        await _rot_say(tenant, base, f"계정{acct} 완주 → 정보수집 시작", routine=True)
        return

    # ── ② 정보수집 대기 — ★끝난 증거를 보고 넘어간다★ ─────────────────────
    if stage == "collecting":
        # ★타임아웃을 'active 없음' 보다 ★위에★ 둔다 (재검증 지적)★
        #   초판은 `if not active: return` 이 먼저라, 수집 중 매크로가 죽으면 7분 알람이
        #   아니라 ★18시간 TTL 까지 무음★ 이었다(그 TTL 은 2026-09-09 에 없앴다 —
        #   이제 이 타임아웃이 없으면 ★영영 무음★ 이다). 다른 단계는 타임아웃이 위에 있다.
        # ★★수집 증거를 ★신선도와 무관하게★ 먼저 본다 (2026-08-20 PC-09 실측)★★
        #   ★무엇이 있었나★ PC-09 는 22:54:26 에 "정보수집 완료 (6/6캐릭)" 를 찍었는데
        #   순환은 22:55:42 에 "매크로가 7분째 응답이 없습니다" 로 죽었다. ★76초 차이.★
        #   원인: _rot_active() 가 collecting 카드에 _fresh(last_active,300) 을 요구하는데,
        #   ★정보수집 중에는 status 가 'collecting' 으로 고정이라 _hash_status() 가 안 바뀐다★
        #   → push 가 안 나가고 → last_active 가 5분 넘게 낡는다 → active=None.
        #   사고 99(cdp 를 해시에 안 넣어 idle PC 가 영구 동결)와 ★완전히 같은 기계★ 다.
        #   → 수집 증거(_char_collected_at)는 ★어느 카드에든★ 남는다. 신선도와 상관없이
        #     그것부터 본다. '살아있냐' 보다 '끝냈냐' 가 먼저다.
        # ★★B-ROT1 (2026-09-23)★★ 단 ★수집을 보낸 그 계정 카드★ 에서만 본다. 초판은 형제 카드
        #   (PC-20b 등, 며칠 전 수집값)도 증거로 읽어 _ev 가 즉시 참 → 아래 타임아웃(`not _ev`)이
        #   영영 안 울리고, active=None 인 채 다음 계정 고르기로 내려가 ★매 틱 AttributeError★ 였다.
        #   collect_pc 가 없는 옛 저장본은 ★다른 계정/꺼짐이 아닌 카드★ 만 본다.
        _cpc = str(st.get("collect_pc") or "")
        _ev = ""
        for _c in cards:
            if (str(_c.get("pc_id") or "") != _cpc) if _cpc else (
                    str(_c.get("status")) in ("other_account", "offline", "no_account")):
                continue
            _g = str(_c.get("_char_collected_at") or "")
            if _g and _g != str(st.get("char_before") or ""):
                _ev = _g
                break
        _cmax = _rot_collect_max(cards)
        if age > _cmax and not active and not _ev:
            await _rot_stop(tenant, base,
                            f"⛔ 순환 정지 — 정보수집 중 매크로가 {int(age/60)}분째 "
                            f"응답이 없습니다. 화면 확인 필요")
            return
        # ★A2-① 방어★ 초판은 status 만 보고 60초 뒤 넘어갔다. 그런데 정보수집은
        #   report_status("collecting") ★전에★ 반환하는 중단 경로가 있다
        #   (계정 혼입 의심 → 수집 중단). 하필 가장 갈아서는 안 되는 상황이다.
        #   → 서버가 실제로 char_info 를 ★새로 받았는지★ 로 판정한다.
        #     그 값은 전송에 성공한 것만 갱신되므로 '전달됨 ≠ 적용됨' 함정을 넘는다.
        if not active and not _ev:
            return
        if not active:
            # ★★B-ROT1 (2026-09-23)★★ 수집 증거는 있는데 살아있는 카드가 없다 — 다음 계정을 고를
            #   기준(현재 계정)도, 전환을 쏠 곳도 없다. idle 보고(= 수집 잠금 해제, 🔴2)를 기다린다.
            #   ★무한 무음 금지★(TTL 은 사고 522 로 없앴다) — 상한 + 5분이 지나도 안 오면 세운다.
            if age > _cmax + 300.0:
                await _rot_stop(tenant, base,
                                f"⛔ 순환 정지 — 정보수집은 끝났는데(char_info 갱신) 매크로가 "
                                f"{int(age/60)}분째 idle 보고를 안 합니다. 화면 확인 필요", st)
            return
        # ★B-ROT1-b (2026-09-24 #114 재반증)★ collect_pc 가 있으면 증거는 ★그 카드의 것(_ev)만★ — 초판은 살아있는 카드(active)의
        #   값을 봤다. 수집 중 PC-20 이 other_account 로 가고 PC-20b(4일 전 수집값)가 active 가 되면 그 옛 값을 «수집됨» 으로
        #   읽고 switch_launcher 를 쏴 계정1 수집이 영영 빠졌다. collect_pc 없는 옛 저장본만 예전대로.
        #   (여기선 active 가 늘 있다 — 바로 위 `if not active: … return`)
        got = _ev if _cpc else str(active.get("_char_collected_at") or "")
        if st.pop("skip_collect", False):
            pass                                     # 수집을 보낸 적이 없다(위 S-F 경로)
        elif (got and got != str(st.get("char_before") or "")
              and (not active or str(active.get("status")) == "idle")):
            # ★★status=="idle" 을 같이 요구한다 (2026-08-20 최종검증 🔴2)★★
            #   매크로는 char_info 를 ★보낸 뒤에도★ 뱅크 자가점검 +
            #   _ensure_char_select_screen(재연결 사다리·비번·출석부 내장) 을 더 돌고,
            #   그 finally 에서야 release_pause("collecting") 과 report_status("idle") 을
            #   ★함께★ 놓는다(info_collector.py 2300-2301). 그 창은 분 단위일 수 있다.
            #   그 사이에 전환을 쏘면 loot.py 의 '수집 중 거부' 가드가 ★조용히 버린다★
            #   (ack 없음·재큐 없음). 서버는 배달 성공만 보고 넘어가 20분 뒤
            #   "전환이 20분째 안 끝났다" 라는 ★진짜 원인과 무관한 사유★ 로 죽었다.
            #   → 잠금이 실제로 풀린 신호(idle)를 같이 본다. 두 값이 같은 finally 라 정확히 일치.
            pass                                     # 수집 확인 — 아래로 진행
        elif age <= _cmax:
            # ★★본컴이 스트리밍 대기가 아니면 7분을 버리지 않는다 (2026-08-20 PC-12 실측)★★
            #   ★무엇이 문제였나★ 정보수집은 ★게임 화면★ 을 요구한다. 그런데 본컴이
            #   퍼플 런처에서 '재시작'(스트리밍 대기)을 안 눌렀으면 웹플레이는
            #   "퍼플온이 실행된 PC가 없습니다" 이고, 매크로는 20초마다 새로고침만 한다.
            #   ★그 상태에서는 수집이 절대 성공할 수 없다.★ 그런데 순환은 그걸 모르고
            #   ROT_COLLECT_MAX(7분)를 다 태운 뒤 "정보수집이 확인되지 않습니다" 라고
            #   ★원인과 다른 문구★ 로 죽는다 — 주인님이 엉뚱한 데를 찾아가게 된다.
            #   주인님: "12번 화면봐로 엉망진창이다"
            #   → 매크로가 nohost 를 찍고 있으면 ★즉시★ 진짜 사유로 세운다.
            #     (호스트는 원격컴이 못 만든다 — 본컴 런처를 눌러야 하므로 사람/파섹 일이다)
            try:
                _lg = await get_logs(ns(tenant, str(active.get("pc_id") or base)), limit=25)
                # ★B-ROT6 (2026-09-23)★ ★이번 수집을 보낸 뒤★ 찍힌 줄만 센다 — 옛 무호스트·거부
                #   줄이 남아 있으면 멀쩡한 수집을 ⛔ 로 죽이거나 헛재전송을 불렀다.
                _t0 = float(st.get("since") or 0)
                _lg = [_l for _l in (_lg or []) if _rot_log_after(_l, _t0)]
                _nh = sum(1 for _l in (_lg or [])
                          if "아직 호스트 없음" in str(_l.get("message") or ""))
            except Exception:
                _lg, _nh = [], 0
            if not _alive():
                return                               # ★B-ROT7 (2026-09-23)★ await 사이 정지/재무장
            if _nh >= 3:                             # 새로고침 3회 = 최소 60초째 무호스트
                await _rot_stop(
                    tenant, base,
                    # ★B-TG6 (2026-09-23) 관측만 적는다★ — nohost = 본컴에 그 계정이 로그인 안 된 것(§C8·사고 309),
                    #   「퍼플 런처 '재시작'」 처방은 폐기됐다. 알람 문구에 원인 단정·폐기된 처방 금지(§D).
                    "⛔ 순환 정지 — 웹플레이 '퍼플온이 실행된 PC가 없습니다' 3회+ (nohost) — "
                    "본컴에 이 계정이 로그인 안 됐을 수 있음 · 계정전환으로 호스트 잡기",
                    st)
                return
            # ★★매크로가 수집을 '거부' 했으면 한 번 다시 보낸다 (2026-08-21 PC-09)★★
            #   위 유예(ROT_ARM_GRACE)가 못 막는 경합이 아직 남는다 — 주인님이나 내가
            #   다른 긴 명령(switch·screenshot…)을 쏜 직후에도 같은 거부가 난다.
            #   그때 로그의 "'collect_info'를 거부" 는 ★버려졌다는 확정 증거★ 다.
            #   (추측이 아니라 그 PC 가 직접 찍은 줄이다 — A2 를 만족한다)
            #   → 딱 한 번만 재전송한다. 무한 재시도로 바꾸지 않는다.
            if not st.get("recollect") and any(
                    _rot_rejected(_l.get("message"), "collect_info")
                    for _l in (_lg or [])):
                st["recollect"] = True
                print(f"[순환] {base} 수집 거부 감지 → collect_info 재전송")
                if await _rot_send(tenant, str(active.get("pc_id")), "collect_info", {}):
                    if not _alive():
                        return                       # ★B-ROT7★ 송신 await 사이 정지됐으면 옛 무장에 안 쓴다
                    st["since"] = _rot_now()         # 상한도 그 시점부터 다시 센다
                    await _rot_say(tenant, base,
                                   "정보수집이 거부돼 있었습니다 → 다시 보냈습니다")
                return
            return                                   # 아직 기다린다
        else:
            await _rot_stop(tenant, base,
                            f"⛔ 순환 정지 — 정보수집이 {int(age/60)}분째 "
                            f"확인되지 않습니다(상한 {int(_cmax/60)}분)"
                            f"(char_info 갱신 없음). 화면 확인 필요")
            return

        # ══════════════════════════════════════════════════════════════
        # ★★full 순환은 「미완 계정」이 아니라 「아직 안 간 계정」으로 간다 (2026-08-28)★★
        #   _rot_next_acct 는 ★오늘 사냥이 미완인 계정★ 을 찾는다 — 완주 순환에는 맞다.
        #   그런데 [⚡ 자동진행] 의 대상은 ★전부 오늘 완주한 PC★ 다. 그 규칙을 그대로 쓰면
        #   계정1 에서 할 일을 하고 곧바로 「✅ 남은 계정 없음」 으로 끝나
        #   ★계정2·3·4 는 영영 안 간다★ (하네스 T15 가 실측으로 잡았다).
        #   full 은 할 일을 하러 가는 것이므로 ★이번 무장에서 안 간 계정★ 을 고른다.
        # ══════════════════════════════════════════════════════════════
        if st.get("full"):
            nxt, why = _rot_next_acct_task(cards, active, st, tenant)
        else:
            nxt, why = _rot_next_acct(cards, active, tenant)
        if nxt < 0:
            await _rot_stop(tenant, base,
                            f"⛔ 순환 정지 — {why}\n"
                            f"info.txt 에 캐릭 이름을 적고 ▶시작을 다시 눌러주세요")
            return
        if nxt == 0:
            # ★N8★ '남은 계정 없음' 은 성공이지만 '구버전이라 보류' 는 실패다.
            #   둘 다 0 이라 초판은 배포 안 된 PC 에서 ★초록 ✅ 로 조용히 끝났다.★
            _ok_end = "남은 계정" in why
            _udl = _rot_undone_lines(st)             # ★B-ROT4★ full 순환에서 못 한 작업
            await _rot_stop(tenant, base,
                            ((f"⚠ 순환 종료 — {why}. ★못 한 것이 {len(_udl)}건★ 있습니다:\n"
                              + "\n".join(_udl)) if (_ok_end and _udl) else
                             f"✅ 순환 종료 — {why}" if _ok_end else f"⛔ 순환 정지 — {why}"))
            return

        # ★무한 왕복 방지★ 미완 계정을 계속 도는 설계라, 어떤 계정이 영영 진행이 안 되면
        #   계정1↔계정2 를 밤새 왕복하며 전환만 반복한다(1회 = 본컴+원격컴+재시작).
        _tgt = next((c for c in cards if _rot_acct_no(c.get("pc_id")) == nxt), None)
        _prog = _rot_progress(_tgt) if _tgt else -1
        _vis = st.setdefault("visits", {})
        _prev = _vis.get(str(nxt))
        if _prev is not None and _prog >= 0 and _prog <= _prev:
            await _rot_stop(tenant, base,
                            f"⛔ 순환 정지 — 계정{nxt} 로 갔다 왔는데 오늘 끝낸 캐릭이 "
                            f"{_prev}개 그대로입니다(진행 없음). 화면 확인 필요")
            return
        if int(st.get("hops") or 0) + 1 > ROT_MAX_HOPS:
            await _rot_stop(tenant, base,
                            f"⛔ 순환 정지 — 계정 전환을 {ROT_MAX_HOPS}회 했습니다(상한). 확인 필요")
            return

        if not _alive():
            return
        # ★★peer_id 가 없으면 아예 시작하지 않는다 (2026-08-20 PC-22 실사고)★★
        #   주소록에 없는 PC 로 switch_launcher 를 쏘면 매크로가 ★반쪽만★ 한다:
        #     "[원격명령] 계정전환 'b': peer_id 가 없어 ★원격컴 크롬만★ 바꾼다"
        #   그러면 원격컴은 계정2, 본컴은 계정1 — 짝이 안 맞아 스트림이 영영 안 뜬다.
        #   그런데 명령 응답은 200 이라 겉으로는 성공으로 보인다(A2 그 자리).
        #   → 순환은 반쪽 전환을 만들지 않는다. 세우고 알린다.
        try:
            _pm = await _get_parsec_map(tenant)
            if not _alive():
                return                               # ★B-ROT7-b (2026-09-24)★ 주소록 await 사이 정지/재무장
            _num = "".join(ch for ch in base if ch.isdigit()).lstrip("0") or base
            if not (_pm.get(_num) or _pm.get(base)):
                await _rot_stop(tenant, base,
                                f"⛔ 순환 정지 — 파섹 주소록에 {base} 의 peer_id 가 없습니다. "
                                f"본컴 런처를 못 바꿔 반쪽 전환이 됩니다. "
                                f"관제컴에서 parsec_multi.py push 후 ▶시작을 다시 눌러주세요")
                return
        except Exception as _pe:
            print(f"[순환] {base} 주소록 확인 실패(계속 진행): {_pe}")
        # ★acct_index 는 1 고정 [S11]★ — 이 값은 계정 번호가 아니라 런처 드롭다운의
        #   '다른 계정' 몇 번째 줄인가다. 목록은 ★현재 계정을 뺀 것★ 이라 nxt 로
        #   유추하면 틀린다(계정3→계정2 역주행에서 계정1 을 가리킨다). 대시보드의 다른
        #   두 호출부도 전부 1 고정이고, 정확한 판정은 acct_no(이메일 줄 템플릿)가 한다.
        if not _alive():
            return                                   # ★B-ROT7-b★ 주소록 확인이 예외로 끝나도 보내기 직전 한 번 더
        ok = await _rot_send(tenant, str(active.get("pc_id")), "switch_launcher", {
            "acct_index": 1, "acct_no": nxt,
            "acct_label": f"계정{nxt}", "chrome_label": ACCT_LABELS[nxt - 1], "launch": True,
        })
        if not ok or not _alive():
            return
        _vis[str(nxt)] = _prog
        if st.get("full"):
            st.setdefault("tvisit", []).append(str(nxt))   # ★안 간 계정 목록을 갱신★
        st.update({"stage": "switching", "since": _rot_now(), "switch_ext": False, "reclock_cmd": None,
                   "sess_since": None, "sess_restarted": False, "sess_said": False, "sess_idle_n": 0,
                   # ★만료를 같이 심는다 [C2]★ — 부팅 지문이 유실되면(실측 83회 중 4회)
                   #   expect_restart 가 True 로 남아 ★다음번 주인님의 재시작을 삼킨다.★
                   #   그러면 "껐다 켜면 순환 해제"(요구 1) 가 조용히 깨진다.
                   "expect_restart": True,
                   "expect_until": _rot_now() + ROT_SWITCH_MAX,
                   "target": ACCT_LABELS[nxt - 1],
                   "hops": int(st.get("hops") or 0) + 1})
        await _rot_say(tenant, base, f"계정{nxt} 로 전환 시작 (본컴 런처 + 원격컴 크롬)", routine=True)
        return

    # ── ③ 전환 대기 — 목표 계정 카드가 살아나면 ▶시작 ──────────────────────
    if stage == "switching":
        want = str(st.get("target") or "")
        want_no = acct_no_of_label(want)
        # ★target 이 비었으면 여기서 끊는다 (2026-08-24 적대 리뷰 S3)★
        #   옛 코드는 `"" in "abcd"` 가 True 라 want_no=1 로 떨어졌고(파이썬 부분문자열),
        #   그게 우연히 본계정 카드와 맞아 순환이 굴러갔다. 새 판정은 정직하게 0 을 주는데
        #   _rot_acct_no 는 ★최소 1★ 이라 0 은 어떤 카드와도 안 맞는다 →
        #   ROT_SWITCH_MAX(20분) 를 헛돌다 "계정0 전환이 20분째" 라는 말이 안 되는 알림으로 죽는다.
        #   상태가 손상된 것이므로 기다리지 말고 즉시 세운다.
        if not want_no:
            await _rot_stop(tenant, base,
                            "⛔ 순환 정지 — 전환 목표 계정이 비어 있습니다(순환 상태 손상). "
                            "다시 무장해 주십시오")
            return
        # ★작업 순환은 전환이 끝나면 start 가 아니라 ★그 작업★ 을 보낸다 (2026-08-23)★
        #   여기서 완주 순환 코드로 흘려보내면 사냥만 시작하고 작업은 영영 안 한다
        #   = "버튼은 있는데 안 도는" 반쪽 실행(§A4). 그래서 이 분기는 자기 상한까지
        #   전부 들고 ★반드시 return 한다.★
        if _task:
            _s = str((active or {}).get("status") or "")
            if active and _rot_acct_no(active.get("pc_id")) == want_no and _s in ROT_SESS_HOLD:
                await _rot_session_wait(tenant, base, st, _s, want_no)   # 상한 넘으면 안에서 ⛔
                return                               # ★v4 반증 F3★ 세션 중 — 작업을 보내면 거부돼 버려진다
            if active and _rot_acct_no(active.get("pc_id")) == want_no                     and _s in ("idle",) + ROT_HUNT_OK:
                if not _alive():
                    return
                if not await _rot_send(tenant, str(active.get("pc_id")), _task, {}):
                    return                           # ★송신 실패면 단계를 넘기지 않는다 [S13]★
                if not _alive():
                    return
                st.update({"stage": "tasking", "since": _rot_now(), "sent_at": _rot_now(),
                           "busy": False, **_rot_boot_grace(st)})   # ★전환 확인 → 아직 안 온 부팅에만 유예 (사고 188)★
                await _rot_say(tenant, base, f"계정{want_no} 전환 완료 → {_tlabel} 시작", routine=True)
                return
            age, _ext = await _rot_switch_age(tenant, base, st, cards, age)   # 새 전환 명령·진행 중 (2026-09-24 PC-21)
            if not _alive():
                return
            if age > ROT_SWITCH_MAX and not _ext:
                _sw = (f"세션 대기가 끝나고 {int(age/60)}분째 작업을 못 보냈습니다" if st.get("sess_since")
                       else f"전환이 {int(age/60)}분째 안 끝났습니다")
                await _rot_stop(tenant, base,
                                f"⛔ 순환 정지 — 계정{want_no} {_sw}"
                                f"(status={_s or '카드 없음'}). 화면 확인 필요")
            return
        if active and _rot_acct_no(active.get("pc_id")) == want_no:
            s = str(active.get("status"))
            if s in ROT_SESS_HOLD:
                # ★v4 반증 F1★ 전환은 됐다(목표 계정 카드) — 그런데 세션 중이라 사냥이 아니다. start 도 지금은 거부된다.
                #   starting 으로 넘겨 세션이 끝나길 기다리고, idle 이 되면 이 단계로 되돌아와 start 를 보낸다.
                st.update({"stage": "starting", "since": _rot_now(), **_rot_boot_grace(st)})
                await _rot_session_wait(tenant, base, st, s, want_no)
                return
            if s in ROT_HUNT_OK:
                st.update({"stage": "hunting", "since": _rot_now(),
                           **_rot_boot_grace(st)})   # ★전환 확인 → 아직 안 온 부팅에만 유예 (사고 188)★
                await _rot_say(tenant, base, f"계정{want_no} 사냥 시작 확인", routine=True)
                return
            if s == "idle":
                # ★이미 오늘 할 게 없는 계정이면 start 를 쏘지 않는다 [S12]★
                #   loot.py 의 start 는 "오늘 모든 슬롯 완료 → 시작 불가"로 조용히 반환한다.
                #   그러면 7분 뒤 오경보로 순환이 죽는다. 여기서 미리 걸러 다음 계정으로.
                if _rot_done(active):
                    # ══════════════════════════════════════════════════════
                    # ★★full 순환은 완주한 계정에도 ★할 일★ 이 남아 있다 (2026-08-28)★★
                    #   주인님: "각 계정의 할일들을 다하고 캐릭터들도 다하고 다음계정으로"
                    #   여기서 건너뛰면 ★완주한 계정은 던전·회랑·악몽을 영영 안 한다.★
                    #   (하네스 T15 실측: 계정2 도착 → 「이미 완주」 → 계정1 → 종료)
                    #   stage 를 hunting 으로 두면 다음 틱에 위 hunting 분기가
                    #   `_rot_done` 을 보고 ★plan 을 펴는 같은 경로★ 를 탄다(중복 없음).
                    # ══════════════════════════════════════════════════════
                    if st.get("full") and [x for x in (st.get("plan") or []) if x]:
                        st.update({"stage": "hunting", "since": _rot_now(),
                                   **_rot_boot_grace(st)})
                        await _rot_say(tenant, base,
                                       f"계정{want_no} 전환 완료 — 오늘 사냥은 끝난 계정이라 "
                                       f"★할 일부터★ 합니다", routine=True)
                        return
                    # ★수집을 안 했으니 수집 증거를 요구하면 안 된다 [재검증 S-F]★
                    #   초판은 char_before 에 ★현재값★ 을 넣고 collecting 으로 넘겼다.
                    #   수집을 보낸 적이 없으니 그 값은 영원히 안 바뀌고, 7분 뒤
                    #   "⛔ 정보수집이 확인되지 않습니다" 라는 ★엉뚱한 사유로 순환이 죽었다.★
                    #   (텔레그램은 "다음 계정을 찾습니다" 라고 말해놓고 못 찾는다 =
                    #    미완 계정이 남아 있어도 거기서 끝 → 사용자 요구 4가 깨진다.)
                    st.update({"stage": "collecting", "since": _rot_now(),
                               "char_before": "", "skip_collect": True,
                               "collect_pc": str(active.get("pc_id") or ""),   # ★B-ROT1★
                               **_rot_boot_grace(st)})   # ★전환 확인 → 아직 안 온 부팅에만 유예 (사고 188)★
                    await _rot_say(tenant, base,
                                   f"계정{want_no} 는 오늘 이미 완주 — 다음 계정을 찾습니다", routine=True)
                    return
                if not _alive():
                    return
                if not await _rot_send(tenant, str(active.get("pc_id")), "start", {}):
                    return
                if not _alive():
                    return
                st.update({"stage": "starting", "since": _rot_now(),
                           **_rot_boot_grace(st)})   # ★전환 확인 → 아직 안 온 부팅에만 유예 (사고 188)★
                await _rot_say(tenant, base, f"계정{want_no} 로 전환 완료 → ▶시작", routine=True)
                return
            # ★★여기서 return 하면 아래 20분 상한이 ★영원히 평가되지 않는다★ [C1]★★
            #   2026-08-20 적대검증에서 잡혔다. 목표 계정 카드가 살아는 있는데 상태가
            #   captcha·reconnecting·error 면 매 틱 이 줄로 빠져나가 ROT_SWITCH_MAX 를
            #   건너뛰었다. 캡차는 ★계정 전환 직후 가장 흔한 상태★ 라 실전에서 바로 걸린다.
            #   증상: 20분 뒤 떠야 할 "⛔ 계정N 전환이 20분째" 알람이 안 뜬다.
            #   (예전엔 그 뒤 18시간 TTL 이 ★원인과 무관한 문구★ 로 끝냈다. TTL 은
            #    2026-09-09 에 없앴으므로 ★이제 이 상한이 유일한 그물이다★.)
            #   → return 이 아니라 pass. 더 기다리되 ★상한은 적용한다.★
            pass
        age, _ext = await _rot_switch_age(tenant, base, st, cards, age)   # 새 전환 명령·진행 중 (2026-09-24 PC-21)
        if not _alive():
            return
        if age > ROT_SWITCH_MAX and not _ext:
            await _rot_stop(tenant, base,
                            f"⛔ 순환 정지 — 계정{want_no} 전환이 {int(age/60)}분째 "
                            f"안 끝났습니다. 화면 확인 필요")
        return

    # ── ④ 시작 대기 ────────────────────────────────────────────────────────
    if stage == "starting":
        _ss = str((active or {}).get("status") or "")
        if active and _ss in ROT_SESS_HOLD:
            await _rot_session_wait(tenant, base, st, _ss, _rot_acct_no(active.get("pc_id")))
            return                                   # ★v4 반증 F1★ 세션은 사냥이 아니다 — 상한은 _rot_session_wait
        if _ss != "idle":
            st["sess_idle_n"] = 0                   # ★연속★ 이어야 한다 — 다른 상태가 끼면 처음부터
        if active and _ss == "idle" and st.get("sess_since") and not st.get("sess_restarted"):
            st["sess_idle_n"] = int(st.get("sess_idle_n") or 0) + 1
            if st["sess_idle_n"] < ROT_SESS_IDLE_N:
                return                              # ★v4 델타 반증 중간★ 세션 도중 idle 한 틱 — 한 번뿐인 재시작을 아직 안 쓴다
            # 세션이 끝났다 → ▶start 를 ★한 번★ 다시(세션 가드가 밀어낸 start 를 대신). 오늘 할 게 끝난 카드면
            #   전환 단계 idle 길(완주 → 할 일·다음 계정)로 되돌린다 — 그 판정은 거기 한 곳에만 있다(§A12).
            st["sess_restarted"] = True
            _an = _rot_acct_no(active.get("pc_id"))
            if _rot_done(active) and st.get("target"):
                st.update({"stage": "switching", "since": _rot_now()})
                await _rot_say(tenant, base, f"계정{_an} 세션이 끝났습니다 — 오늘 사냥은 끝난 계정이라 다음 할 일을 봅니다",
                               routine=True)
                return
            if not await _rot_send(tenant, str(active.get("pc_id")), "start", {}):
                return
            if not _alive():
                return
            st["since"] = _rot_now()
            await _rot_say(tenant, base, f"계정{_an} 세션이 끝났습니다 → ▶시작을 다시 보냈습니다", routine=True)
            return
        if active and _ss in ROT_HUNT_OK:
            st.update({"stage": "hunting", "since": _rot_now(),
                       "sess_since": None, "sess_restarted": False, "sess_said": False})
            await _rot_say(tenant, base, f"계정{_rot_acct_no(active.get('pc_id'))} 사냥 시작 확인", routine=True)
            return
        if age > ROT_START_MAX:
            if st.get("sess_since"):
                # ★v4 델타 반증★ 세션 대기 뒤의 ⛔ — start 를 안 보냈는데 «▶시작 뒤» 라고 하지 않는다. 관측만 적는다(§D).
                _why = (f"사냥이 안 잡힙니다(status={ROT_ST_KOR.get(_ss, _ss)})" if active
                        else "카드 보고가 없습니다(오프라인·보고 끊김)")
                _sm = int((_rot_now() - float(st.get("sess_since") or _rot_now())) / 60)
                await _rot_stop(tenant, base,
                                f"⛔ 순환 정지 — 세션 대기가 끝나고 {int(age/60)}분째 {_why} "
                                f"(세션 대기 {_sm}분{', ▶시작 한 번 다시 보냄' if st.get('sess_restarted') else ''}). "
                                f"화면 확인 필요")
                return
            await _rot_stop(tenant, base,
                            f"⛔ 순환 정지 — ▶시작 뒤 {int(age/60)}분째 사냥이 안 잡힙니다. "
                            f"화면 확인 필요")
        return




# ═════════════════════════════════════════════════════════════════════════════
# ★★효율 저하 감시 (2026-08-24 주인님 지시)★★
#
#   원문: "효율이 비정상적으로 오랫동안 낮은건 알람띄우는것도 해놔"
#
# ★왜 서버에 넣나★ 매크로에 넣으면 함대 24대가 업데이트를 받아야 켜진다(§A7 — 그건
#   주인님이 누르는 일이다). 서버는 이미 30초마다 모든 PC 의 efficiency 를 받고 있으니
#   여기서 보면 ★배포 없이 오늘부터★ 전 함대에 적용된다.
#
# ★임계값은 실측으로 잡았다 (2026-08-24 01:40 함대 스냅샷)★
#   정상 사냥: 67.7 · 71.9 · 71.9 · 83.9 · 83.9 %/h
#   의심 상태: PC-24c 0.0(hunting 인데 진행 0) · PC-16b 14.1
#   → 15 %/h 아래를 '낮다' 로 본다. 정상값과 4배 이상 떨어져 있어 경계가 넉넉하다.
#
# ★45분이나 기다리는 이유 (제일 중요)★
#   효율은 analytics.py 가 ★20분 슬라이딩 윈도우★ 로 계산한다. 슬롯이 바뀌거나
#   계정을 전환하면 _samples 가 비워져서 ★한동안 0 이 정상★ 이다. 20분보다 짧게 잡으면
#   '방금 시작한 캐릭' 마다 알람이 울리고, 그러면 주인님이 알람을 통째로 무시하게 된다
#   (2026-08-23~24 알람 다이어트를 두 번 한 이유가 정확히 그것이다).
#   → 워밍업의 2배 이상인 45분을 쓴다.
#
# ★사냥(hunting)만 본다★ 던전·회랑·악몽·각성은 진행도 막대가 안 오르는 게 정상이라
#   같은 잣대를 대면 전부 오탐이 된다. 상태가 사냥이 아니면 카운터를 지운다
#   (= 전환·던전을 다녀오면 시계가 0 부터 다시 간다).
# ═════════════════════════════════════════════════════════════════════════════
EFF_LOW_PCT  = 15.0            # %/h — 이 아래면 '낮다'
EFF_LOW_SEC  = 45 * 60.0       # 이만큼 계속 낮으면 알람 (20분 워밍업의 2배 이상)
EFF_RENOTIFY = 3 * 3600.0      # 같은 PC 재알람 간격 — 안 고치면 3시간마다 한 번 더
EFF_TICK     = 120.0           # 감시 주기(초)
EFF_TG_RETRY = 600.0           # ★B-TG2★ 텔레그램 전송 실패 뒤 다시 보내볼 간격(초) — 3시간을 안 기다린다
_EFF: dict = {}                # ns키 → {'since': ts, 'last': ts, 'worst': float}


async def _eff_say(tenant: str, pc_id: str, text: str, tg_only: bool = False) -> "bool | None":
    """효율 알람 — 로그 + 텔레그램. _rot_say 와 ★같은 로그 포맷★ 을 쓴다.

    ★B-TG2 (2026-09-23) 반환값 = 텔레그램 결과★ True 보냄 · False 보내려다 실패 · None 미설정.
      예전엔 보내기 ★전★ 에 「중계 전송」 을 적고 결과(tg_send_text 는 실패 때 None)를 안 봤다
      → 실패해도 로그·watch_all 은 「보냈다」, 호출부는 3시간 재알람을 걸었다(= 알람 유실).
      tg_only=True 는 실패 뒤 재시도 — 대시보드 알림(말하기)·로그를 또 울리지 않고 텔레그램만.

    ★포맷을 흉내내는 이유★ ops/watch_all.py 는 '[텔레그램] 중계 전송' 이라는
      문자열로 알람을 줍는다. 접두 [YYYY-MM-DD HH:MM:SS] 가 없으면 tg_sweep 이
      시각을 못 뽑아 '최근 N분' 에서 통째로 빠진다(_rot_say N3 주석과 같은 함정).
    """
    base = _base_pc(pc_id)
    _ts = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime('%Y-%m-%d %H:%M:%S')
    _chat = (TENANTS.get(tenant) or {}).get('chat_id') or ''
    # ⚠ 효율 저하는 '멈춘 것' 에 준한다 — 음소거된 PC 라도 보낸다(_rot_say 의 hard 와 같은 취급)
    _will = bool(_chat) and tg_enabled()
    if not tg_only:
        try:
            await push_alert(tenant, str(pc_id), 'warn', f'효율 저하 — {text}',
                             speak=True, say='효율이 오래 낮습니다')
        except Exception:
            pass
    _sent = None
    if _will:
        try:
            _sent = bool(await tg_send_text(_chat, f'📉 {base} · {text}'))
        except Exception as e:
            print(f'[효율] 텔레그램 실패: {e}')
            _sent = False
    else:
        print(f'[효율] {base} 텔레그램 생략(미설정): {text}')
    # ★B-TG2★ 로그는 보낸 ★뒤★ 에 실제 결과로 — 「중계 전송」 은 텔레그램이 message_id 를 준 때만.
    _line = (f'[{_ts}] [텔레그램] '
             + ('중계 전송' if _sent else ('중계 실패' if _will else '중계 생략(미설정)'))
             + f': {base} | [효율] {text}')
    _targets = {base}
    if str(pc_id) != base:
        _targets.add(str(pc_id))
    for _t in _targets:
        try:
            await insert_log(ns(tenant, _t), 'warn', _line)
        except Exception:
            pass
    return _sent


# ── 🔭 스카우터 알람 (주인님 #288, 2026-09-27) ────────────────────────────────────────────────────────
#   #270 에서 스카우터 프로세스를 폐기하자 그 텔레그램도 같이 끊겼다(「알람 울렸던 것도 안 울리는 거는 뭐야」).
#   조건·유예·재알림은 scout_alarm.py(순수, 가상 시계 시험) 한 곳. 여기는 배선만: 60초마다 이미 만드는 /status 카드를
#   넘기고, 로그·버그 이름은 DB·디스크에서 ★알릴 후보일 때만★ 읽는다. 폴링·나가는 바이트 없음. 끄기: SCOUT_ALARM=off.
import scout_alarm as _scout_mod

SCOUT_TENANT = "main"                  # 주인님 함대만(렌탈 테넌트에는 안 보낸다)
SCOUT_POLL_S = 60.0
SCOUT_BOOT_GRACE_S = 120.0             # 부팅 직후 WS 재접속이 채워질 여유(재배포마다 offline 오탐 방지)
_SCOUT = _scout_mod.Scout()
_SCOUT_LOADED = [False]
# ★/health 심장박동 (아이온2 #288 교차검증)★ — 알람 0통은 「조용함」과 「루프가 죽음」이 똑같아 보였다.
_SCOUT_HB = {"ticks": 0, "last_tick_at": None, "last_err": None, "last_err_at": None,
             "pcs_judged": 0, "candidates_last": 0, "sent_total": 0}


def _scout_hb_err(msg: str) -> None:
    _SCOUT_HB["last_err"] = str(msg)[:200]
    _SCOUT_HB["last_err_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _scout_health() -> dict:
    d = dict(_SCOUT_HB)
    d["on"] = (os.getenv("SCOUT_ALARM") or "").strip().lower() not in ("off", "0", "false")
    return d


def _scout_muted(tenant: str, pc_id: str) -> bool:
    """음소거·은퇴 — 이런 PC 는 후보도 안 만들고 집단 사망 셈에도 안 넣는다(반증 MED-6)."""
    try:
        return ns(tenant, pc_id) in RETIRED_PCS or _tg_muted(tenant, pc_id) > 0
    except Exception:
        return False


async def _scout_say(tenant: str, pc_id: str, text: str) -> bool:
    """🔭 한 통 — 옛 스카우터와 같은 글(「🔭 스카우터: PC — 이유」). ★실제로 텔레그램이 나갔을 때만 True★(그때만 장부에 적는다).
    함대 알람(FLEET_ID)은 PC 음소거를 안 탄다(한 대가 음소거라고 회선 알람이 삼켜지지 않게 — 반증 MED-6)."""
    msg = f"🔭 스카우터: {pc_id} — {text}"
    fleet = pc_id == _scout_mod.FLEET_ID
    chat = tenant_chat_id(tenant)
    if not (tg_enabled() and chat):
        return False
    if not fleet and _scout_muted(tenant, pc_id):
        return False
    try:
        mid = await tg_send_text(chat, f"{pc_id} | {msg}")
    except Exception as e:
        print(f"[스카우터] 텔레그램 실패: {e}", flush=True)
        mid = None
    print(f"[스카우터] {msg}{'' if mid else ' (텔레그램 실패 — 다음 틱에 다시)'}", flush=True)
    if mid is None:
        return False
    if not fleet:
        try:
            await insert_log(ns(tenant, pc_id), "warn", f"[스카우터] {text}")
            await _alarm_event(tenant, pc_id, msg)
        except Exception:
            pass
    return True


async def _scout_logs(tenant: str, pc_id: str) -> list:
    return [(x.get("created_at"), str(x.get("message") or "")) for x in await get_logs(ns(tenant, pc_id), 80)]


async def _scout_tick(tenant: str, now: "float | None" = None) -> list:
    """한 틱 — ★보낸★ 것 [(pc, key, text)] 을 돌려준다(시험이 부른다)."""
    if not _SCOUT_LOADED[0]:
        try:
            raw = await get_setting("scout_alerted")
            d = json.loads(raw) if raw else {}
            _SCOUT.alerted.update({k: float(v) for k, v in d.items() if isinstance(v, (int, float))})
        except Exception as e:
            print(f"[스카우터] 장부 복원 실패(빈손으로): {e}", flush=True)
        _SCOUT_LOADED[0] = True
    now = time.time() if now is None else now
    await _idv_load()
    pcs = await _build_full_state(tenant)
    names = [x.get("filename") for x in _list_bug_files(tenant)]      # _bug_scan 캐시(엔드포인트와 같은 부름 — 스레드 안 씀)
    cands = await _SCOUT.step(pcs, now, lambda p: _scout_logs(tenant, p), names,
                              lambda p: _scout_muted(tenant, p),
                              # 사고 667 — 본인 확인 보류는 ★버그스샷(구조 실패 등) 알람만★ 뺀다. 죽음·error·무보고는 그대로 운다
                              #   (아이온2 2026-09-29: 주인님이 조용한 알람에 데였다 #288)
                              bug_muted_fn=lambda p: bool(_idv_held(tenant, p)))
    sent = []
    for pc_id, key, text in cands:
        if await _scout_say(tenant, pc_id, text):
            _SCOUT.mark(pc_id, key, now)
            sent.append((pc_id, key, text))
    try:
        await _idv_remind(tenant, now)
    except Exception as e:
        print(f"[667] 본인 확인 12시간 알림 실패(다음 틱에 다시): {type(e).__name__}: {e}", flush=True)
    _SCOUT_HB["ticks"] += 1
    _SCOUT_HB["last_tick_at"] = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _SCOUT_HB["pcs_judged"] = _SCOUT.judged
    _SCOUT_HB["candidates_last"] = len(cands)
    _SCOUT_HB["sent_total"] += len(sent)
    if _SCOUT.last_row_err:
        _scout_hb_err(_SCOUT.last_row_err)
        _SCOUT.last_row_err = ""
    if _SCOUT.dirty:
        _SCOUT.dirty = False
        keep = {k: v for k, v in _SCOUT.alerted.items() if now - v < 2 * _scout_mod.RENOTIFY}
        _SCOUT.alerted.clear()
        _SCOUT.alerted.update(keep)
        try:
            await set_setting("scout_alerted", json.dumps(keep))
        except Exception as e:
            print(f"[스카우터] 장부 저장 실패(무시): {e}", flush=True)
    return sent


async def _scout_loop() -> None:
    if (os.getenv("SCOUT_ALARM") or "").strip().lower() in ("off", "0", "false"):
        print("[스카우터] SCOUT_ALARM=off — 서버 알람 꺼짐", flush=True)
        return
    await asyncio.sleep(SCOUT_BOOT_GRACE_S)
    print("[스카우터] 서버 알람 시작 (#288)", flush=True)
    while True:
        try:
            await _scout_tick(SCOUT_TENANT)
        except Exception as e:
            _scout_hb_err(f"tick: {type(e).__name__}: {e}")
            print(f"[스카우터] 틱 실패(계속): {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(SCOUT_POLL_S)


async def _eff_watch() -> None:
    """사냥 중인데 효율이 EFF_LOW_SEC 넘게 EFF_LOW_PCT 미만이면 알람."""
    await asyncio.sleep(90)          # 부팅 직후 상태가 채워질 여유
    print('[효율] 감시 시작')
    while True:
        try:
            now = time.time()
            for tenant in list(TENANTS):
                try:
                    pcs = await _build_full_state(tenant)
                except Exception:
                    continue
                # 함대 중앙값 — 알람 문구에 같이 실어 '나만 낮은가' 를 바로 보이게 한다
                vals = sorted(float(p.get('efficiency'))
                              for p in pcs
                              if p.get('status') == 'hunting'
                              and isinstance(p.get('efficiency'), (int, float)))
                med = vals[len(vals) // 2] if vals else 0.0
                alive = set()
                for p in pcs:
                    pid = str(p.get('pc_id') or '')
                    key = ns(tenant, pid)
                    eff = p.get('efficiency')
                    # ★사냥이 아니거나 값이 없으면 시계를 지운다★
                    #   (전환·던전·회랑을 다녀오면 0부터 다시 — 오탐의 최대 원인)
                    if p.get('status') != 'hunting' or not isinstance(eff, (int, float)):
                        _EFF.pop(key, None)
                        continue
                    alive.add(key)
                    if float(eff) >= EFF_LOW_PCT:
                        _EFF.pop(key, None)      # 회복 → 시계 리셋
                        continue
                    st = _EFF.get(key)
                    if not st:
                        _EFF[key] = {'since': now, 'last': 0.0, 'worst': float(eff)}
                        continue
                    st['worst'] = min(st['worst'], float(eff))
                    dur = now - st['since']
                    if dur < EFF_LOW_SEC:
                        continue
                    if now - st.get('last', 0.0) < EFF_RENOTIFY:
                        continue
                    # ★B-TG2 (2026-09-23) 'last' 는 보냈을 때만 찍는다★ — 예전엔 보내기 전에 찍어
                    #   전송 실패(None)도 3시간 침묵이 됐다. 실패면 EFF_TG_RETRY 뒤 ★텔레그램만★ 다시.
                    _r = await _eff_say(tenant, pid,
                                        f'⚠️ 효율이 {int(dur // 60)}분째 낮습니다 — '
                                        f'지금 {float(eff):.1f}%/h (가장 낮았을 때 {st["worst"]:.1f}) · '
                                        f'사냥 중인 다른 PC 중앙값 {med:.1f}%/h · 화면 확인 필요',
                                        tg_only=bool(st.get('tg_retry')))
                    if _r is False:
                        st['last'] = now - EFF_RENOTIFY + EFF_TG_RETRY
                        st['tg_retry'] = True
                    else:
                        st['last'] = now
                        st['tg_retry'] = False
                # ★사라진 카드 청소 — 접두사가 아니라 split_ns 로 판정한다★
                #   ns() 는 main 테넌트에 접두사를 ★안 붙인다★(기존 데이터 호환).
                #   그래서 startswith(tenant+'::') 로 거르면 main 에서는 영영 안 걸리고,
                #   사라진 카드의 since 가 남아 있다가 그 카드가 다시 뜨는 순간
                #   '몇 시간째 낮음' 으로 ★즉시 오알람★ 이 된다. (자기 리뷰에서 잡음)
                for k in [k for k in _EFF if split_ns(k)[0] == tenant and k not in alive]:
                    _EFF.pop(k, None)
        except Exception as e:
            print(f'[효율] 감시 예외(무시): {e}')
        await asyncio.sleep(EFF_TICK)



# ═════════════════════════════════════════════════════════════════════════════
# ★★사고 177 (2026-08-24 PC-19) — "오래 걸린다" 와 "멈췄다" 는 다르다★★
#
# ★무엇이 있었나★ PC-19 에 ⛔ "회랑 이 90분째 안 끝났습니다. 화면 확인 필요" 가 떴다.
#   그런데 그 순간에도 로그가 계속 흐르고 있었다(02:21~02:22 실측):
#     [회랑] middle 진입 ✓ / 세력 현황 — 우리 3 : 적 0 /
#     [회랑] 아티팩트 3: 우리 진영 + 이용 가능 = 진행 대상 / middle 아티팩트 1 — 시도 1/3
#   PC-19 는 ★캐릭이 9개(함대 최다)★ 라 회랑이 오래 걸릴 뿐이었다.
#   주인님: "19번은 캐릭터가많아서 회랑이 오래걸리는것뿐이네 잘하고잇네"
#
# ★왜 나쁜가★ 잘 도는 PC 를 순환에서 빼버린다. 그리고 이런 알람이 몇 번 반복되면
#   주인님이 ⛔ 를 무시하게 된다 — 그러면 ★진짜 멈춘 PC 를 놓친다.★
#   (2026-08-23~24 알람 다이어트를 두 번 한 이유가 정확히 그것이다)
#
# ★고치는 법 — 시간이 아니라 ★진행★ 을 본다★
#   서버는 30초마다 각 PC 의 상태를 받는다. 거기서 "이 PC 가 앞으로 가고 있나" 를
#   말해주는 값들을 모아 지문을 만든다:
#     · status        (사냥/던전/회랑… 무엇을 하는 중인가)
#     · current_slot  (몇 번째 캐릭인가 — 캐릭이 넘어가면 확실히 진행)
#     · 완료 칸 수    (daily_progress 에서 completed 인 칸)
#     · 회랑 남은 수  (CORRIDOR_PROG, 회랑 작업일 때 가장 직접적인 신호)
#   지문이 바뀌면 ★시계를 0 으로 되돌린다.★ 그러면 상한은
#   "총 소요시간" 이 아니라 ★"아무 진전 없이 흐른 시간"★ 을 재게 된다.
#   캐릭이 9개든 20개든 앞으로 가고 있으면 안 끊고, 진짜로 굳으면 90분에 끊는다.
#
# ★캐릭 수로 상한을 늘리지 않은 이유★
#   그건 "몇 분이면 충분한가" 라는 ★또 다른 추측★ 을 낳는다(캐릭당 12분? 15분?).
#   진행 지문은 추측이 필요 없다 — 게임이 느려지든 캐릭이 늘든 그대로 맞는다.
# ═════════════════════════════════════════════════════════════════════════════
# ★★진행 지문에 ★악몽★ 이 빠져 있었다 (2026-08-24 주인님 지적, 사고 177-b)★★
#
#   주인님: "악몽은 계정단위가 아니라 캐릭단위인건 알고있지?"
#
# ★무엇이 틀렸나★ 초판 지문은 status | current_slot | 사냥완료칸 | 회랑남은수 였다.
#   그런데 악몽이 도는 동안 이 넷이 ★하나도 안 바뀐다★:
#     · status        = "nightmare" 로 고정
#     · current_slot  = ★None★ (실측 PC-17: `PC-17 | nightmare | slot None`)
#     · 사냥 완료 칸  = 악몽은 daily_progress 를 안 건드린다
#     · 회랑 남은 수  = 악몽과 무관
#   → 악몽은 잘 돌아도 90분이면 ★무조건★ ⛔ 오탐이 난다. 사고 177 을 고치면서
#     같은 부류의 구멍을 하나 남긴 것이다.
#
# ★고치는 법 — 악몽의 진짜 진행 신호는 캐릭별 보스 클리어 수다★
#   매크로가 캐릭(slot)×탭마다 /nightmare/progress 를 올린다
#   (nightmare.py:384 `key = (char_slot, tab_idx)` · :218 캐릭별로 즉시 전송).
#   서버도 (pc_id, slot) 로 저장한다 — ★계정 단위 완료 도장은 어디에도 없다.★
#   그 클리어 총합을 지문에 넣으면 "3번 캐릭이 한 보스를 깼다" 가 바로 진행으로 잡힌다.
#
# ★DB 를 PC 마다 읽지 않는다★ — 틱(30초)당 한 번만 읽어 캐시한다. 순환이 무장된
#   PC 가 20대여도 조회는 1회다.
_NM_FP_CACHE: dict = {}          # {"at": ts, "map": {ns키 → 클리어 총합}}


async def _rot_nm_clears(tenant: str) -> dict:
    """{ns(pc_id) → 그 PC 의 전 캐릭 보스 클리어 총합}. 틱당 1회만 DB 를 읽는다."""
    now = _rot_now()
    if now - float(_NM_FP_CACHE.get("at") or 0) < ROT_TICK - 1:
        return _NM_FP_CACHE.get("map") or {}
    out: dict = {}
    try:
        for n in await get_all_nightmare_progress():
            k = str(n.get("pc_id") or "")
            bosses = n.get("bosses") or {}
            out[k] = out.get(k, 0) + sum(1 for b in bosses.values()
                                         if (b or {}).get("cleared"))
    except Exception as e:
        print(f"[순환] 악몽 진행 조회 실패(무시): {e}")
        return _NM_FP_CACHE.get("map") or {}
    _NM_FP_CACHE["at"] = now
    _NM_FP_CACHE["map"] = out
    return out


async def _rot_progress_fp(tenant: str, active: dict) -> str:
    """이 PC 가 "앞으로 가고 있나" 를 한 줄로. 값이 바뀌면 진행한 것이다."""
    try:
        pid = str((active or {}).get("pc_id") or "")
        dp = (active or {}).get("daily_progress") or []
        done = sum(1 for c in dp if (c or {}).get("completed"))
        cor = ""
        try:
            v = CORRIDOR_PROG.get(ns(tenant, pid)) or {}
            cor = str(v.get("remaining"))
        except Exception:
            cor = ""
        nm = ""
        try:
            # ★악몽은 캐릭 단위★ — 전 캐릭 보스 클리어 총합이 늘면 앞으로 간 것이다
            nm = str((await _rot_nm_clears(tenant)).get(ns(tenant, pid)))
        except Exception:
            nm = ""
        return "%s|%s|%d|%s|%s" % (active.get("status"),
                                   active.get("current_slot"), done, cor, nm)
    except Exception:
        return ""

async def _rot_engine() -> None:
    """계정 자동순환 엔진 — 무장된 PC 만 본다. 무장이 없으면 아무 일도 안 한다."""
    await _rot_load()
    await asyncio.sleep(ROT_BOOT_GRACE_S)   # 부팅 직후 상태가 채워질 여유 (상수로 — 시험이 0 으로 놓는다)
    print("[순환] 엔진 시작")
    while True:
        try:
            # ★★소실 감시는 `if _ROT:` ★밖★ 에서 돈다 (2026-08-21 적대검증이 잡음)★★
            #   초판은 _rot_save() 안에서만 불렀는데, _rot_save 는 아래 `if _ROT:` 블록
            #   안에서만 호출된다. 그래서 ★마지막 한 대가 사유 없이 사라지면★ 다음 틱에
            #   _ROT 가 비어 블록을 통째로 건너뛰고 → 감시기가 영영 안 돌아 ★침묵★ 한다.
            #   하필 그게 이 장치를 만든 이유(PC-17, 무장 1대 상태에서 사라짐)와 같은 상황이다.
            #   같은 파일 N2 주석이 이미 경고한 함정인데(_rot_note_boot 만 force 우회를 넣었다)
            #   감시기에는 그 우회를 안 넣었다.
            _rot_watch_vanish()
            if _ROT:
                by_tenant: dict[str, list[str]] = {}
                for k in list(_ROT):
                    t, raw = split_ns(k)
                    by_tenant.setdefault(t, []).append(raw)
                for tenant, bases in by_tenant.items():
                    # ★테넌트 하나가 터져도 나머지는 돈다 [S13]★
                    try:
                        pcs = await _build_full_state(tenant)
                    except Exception as e:
                        print(f"[순환] {tenant} 상태 조회 실패(이번 틱 건너뜀): {e}")
                        continue
                    for base in bases:
                        st = _ROT.get(ns(tenant, base))
                        if not st:
                            continue
                        _ROT_STEP_CUR.update(key=ns(tenant, base), st=st)
                        try:
                            await _rot_step_pc(tenant, base, st, pcs)
                            st["err_n"] = 0
                        except Exception as e:
                            # ★삼키되 세고, 계속 터지면 알린다 (2026-09-12 전수조사 F2)★
                            #   상한 알람(14시간·무진전)이 ★_rot_step_pc 안에★ 살아서,
                            #   단계가 매 틱 예외로 죽으면 알람도 같이 죽고 카드엔 🔁 만 남았다.
                            st["err_n"] = int(st.get("err_n") or 0) + 1
                            st["err_last"] = f"{e.__class__.__name__}: {str(e)[:120]}"
                            print(f"[순환] {base} 단계 예외({st['err_n']}회 연속): {st['err_last']}")
                            if st["err_n"] == ROT_ERR_ALARM_N:
                                try:
                                    await _rot_say(tenant, base,
                                                   f"🚨 순환 엔진이 이 PC 단계에서 {ROT_ERR_ALARM_N}틱 연속 "
                                                   f"터집니다 — 상한 알람도 같이 멈춰 있습니다: {st['err_last']}")
                                except Exception:
                                    pass
                        finally:
                            _ROT_STEP_CUR.update(key=None, st=None)
                await _rot_save()
        except Exception as e:
            print(f"[순환] 엔진 예외(무시): {e}")
        await asyncio.sleep(ROT_TICK)


# ── 조회 / 수동 조작 ─────────────────────────────────────────────────────────
@app.get("/rotate")
async def rotate_list(request: Request):
    tenant = _require_session(request)
    out = {}
    for k, st in list(_ROT.items()):
        t, raw = split_ns(k)
        if t == tenant:
            out[raw] = {"stage": st.get("stage"), "target": st.get("target"),
                        "hops": st.get("hops"), "visits": st.get("visits"),
                        "age_s": int(_rot_now() - float(st.get("since") or 0))}
    return JSONResponse({"rotating": out, "allow": sorted(await _rot_allow(tenant)),
                         "banned": _banned_list(tenant)})      # #276 순환이 절대 안 고르는 슬롯


@app.post("/rotate/allow")
async def rotate_allow(request: Request):
    """카나리아 게이트 설정 — body {"pcs": "PC-10,PC-20"} 또는 {"pcs": "*"}."""
    tenant = _require_session(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="객체가 필요합니다")
    pcs = str(body.get("pcs") or "").strip()
    await set_setting(ns(tenant, ROT_ALLOW_KEY), pcs)
    return JSONResponse({"ok": True, "allow": pcs})


@app.post("/rotate/{pc_id}")
async def rotate_set(pc_id: str, request: Request):
    """순환 수동 on/off — body {"on": true|false}."""
    tenant = _require_session(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="객체가 필요합니다")
    pc_id = clean_pc_id(pc_id)
    if body.get("on"):
        ok, why = await _rot_arm(tenant, pc_id, need_card=True)   # ★B-ROT8★ 카드 없는 id 는 좀비
        await _rot_save(force=True)
        return JSONResponse({"ok": ok, "on": ok, "pc": _base_pc(pc_id), "why": why})
    _rot_disarm(tenant, pc_id, "수동 해제")
    await _rot_save(force=True)
    return JSONResponse({"ok": True, "on": False, "pc": _base_pc(pc_id)})

# redeploy trigger 2026-08-21 00:55 (Railway 502 — 새 배포 시도)


# ═════════════════════════════════════════════════════════════════════════════
# ★★FarmView 연동 API (2026-09-08 신설) — /api/fv/*★★
#
#   주인님 지시: 로컬 관제 프로그램 FarmView(aiohttp)가 이 대시보드 데이터를 가져다 쓴다.
#     · 인증은 ★헤더 X-FV-Token 하나★ — 세션/쿠키/429 락아웃을 전부 우회한다.
#       (FarmView 는 주기적으로 폴링하므로 락아웃에 걸리면 안 된다)
#     · ★FV_TOKEN 이 없으면 이 API 전체가 404★ 로 숨는다.
#     · 에러는 {"error": "...", "code": ...} 로 통일.
#
#   ★기존 것을 안 건드린다★ — 라우트도 화면도 DB 스키마도 그대로다.
#   데이터는 ★대시보드가 쓰는 바로 그 함수★ 로 뽑는다:
#     _build_full_state()  = /status 와 WS state 가 쓰는 것 (= 화면에 뜨는 전부)
#     _list_bug_files()    = 버그 스샷 목록
#     get_logs/get_logs_since/get_commands_since = 로그·명령 이력
#     _dispatch_macro_command() = ★명령 주입의 몸통 하나★ (대시보드와 같은 코드)
#   ★복붙하지 않는다★ — 규칙이 둘로 갈리면 한쪽만 고쳐지고 다른 쪽으로 샌다(§A12·§A8-5).
#
#   ★이 API 는 A7 브로드캐스트 키를 안 쓴다★ — pc:"all" 은 서버가 ★실제 PC 목록으로
#   펼쳐서★ 한 대씩 보낸다. 그래서 `_BROADCAST_IDS` 가드는 그대로 살아 있다.
#   다만 ★"all" 은 함대 전체를 움직인다★ — FarmView 쪽에서 확인 절차를 두는 게 좋다.
# ═════════════════════════════════════════════════════════════════════════════
import gzip as _fv_gzip
from collections import deque as _fv_deque

from database import get_logs_since as _fv_logs_since
from database import get_commands_since as _fv_cmds_since

FV_TOKEN    = (os.getenv("FV_TOKEN", "") or "").strip()
FV_TENANT   = (os.getenv("FV_TENANT", "main") or "main").strip()
FV_FLEET_N  = 8     # 통합 2026-09-12 (CONTRACTS_대시보드 #3) — 이 대수 이상은 confirm_fleet:true 없이 안 보낸다(A7)
FV_IP_MAX_FAILS = 300        # v2 반증 1부 — 팜뷰 토큰: 한 IP 에서 서로 다른 틀린 토큰 합이 이만큼이면 IP 전체 429(창 KEY_WINDOW)
FV_FLEET_WINDOW_S = 15 * 60   # v2 반증 1부 — 이 시간 안에 명령 받은 PC 를 합쳐 센다(7+7 로 가드를 지나지 않게)
_FV_FLEET_SEEN: dict = {}     # 물리 PC → 확인 없이 명령을 ★처음★ 받은 시각(monotonic) — 창(15분)이 지나면 빠진다
_FV_FLEET_OK: dict = {}       # 물리 PC → 마지막으로 confirm_fleet 로 명령 받은 시각 — 창 안에선 이 PC 들은 안 센다
# 창에 세지도 막지도 않는 명령 — 정지 쪽(멈추는 손은 막지 않는다)과 보기 전용
FV_FLEET_WINDOW_FREE = frozenset({"stop", "stop_tour", "stop_nightmare", "stop_corridor", "stop_surface",
                                  "chrome_view", "live_on", "live_off", "get_logs", "request_logs", "netprobe"})
FV_CMD_DEADLINE_S = 8.0   # /api/fv/command 한 번의 시간 상한 — 팜뷰 12초 타임아웃보다 짧게(2026-09-23)
_FV_PC_LOCKS: dict = {}   # nspc → asyncio.Lock — 시간초과로 뒤에서 도는 명령보다 다음 명령이 먼저 들어가지 않게(반증 B6)


async def _fv_dispatch_in_order(pid: str, cmd: str, args: dict) -> dict:
    """같은 PC 로 가는 팜뷰 명령은 들어온 순서대로 — 시간초과로 뒤에서 도는 stop 을 뒤에 온 start 가 앞지르면
    stop 의 순환 해제가 start 의 무장을 지웠다(반증 B6)."""
    k = ns(FV_TENANT, pid)
    lk = _FV_PC_LOCKS.get(k)
    if lk is None:
        lk = _FV_PC_LOCKS[k] = asyncio.Lock()
        while len(_FV_PC_LOCKS) > 2000:
            _old = next(iter(_FV_PC_LOCKS))
            if _FV_PC_LOCKS[_old].locked():
                break
            _FV_PC_LOCKS.pop(_old, None)
    async with lk:
        return await _dispatch_macro_command(FV_TENANT, pid, cmd, args)
FV_SNAP_TTL = 3.0                      # 스냅샷 서버 캐시(초) — 주인님 지시
FV_SNAP_STALE_MAX = 120.0              # 조립이 실패하면 이 나이까지는 마지막 성공본을 cached:true 로 준다(#201 부류, 2026-09-24)
FV_ALERT_KEEP = 200                    # global.alerts 링버퍼 길이
FV_AGE_UNKNOWN_S = 10 ** 9             # progress.kina_age_s 「모름」 — 팜뷰 계약(CONTRACTS_팜뷰 2026-09-13): 정수, 모르면 10^9
FV_KINA_DELTA_MAX = 10 ** 12           # kina_adjust 한 번에 옮길 수 있는 상한(오타·단위 사고 방어: 1조)

_fv_snap: dict = {"ts": 0.0, "body": None, "gen": -1}   # gen = 조립 ★전★ database.char_info_gen() (다르면 캐시·폴백 둘 다 안 준다)
_FV_ALERTS = _fv_deque(maxlen=FV_ALERT_KEEP)
_FV_TS_FMT = "%Y-%m-%dT%H:%M:%S"       # DB 가 쓰는 형식(UTC naive) — 문자열 비교가 곧 시간 비교
# ★B-FV2 (2026-09-23) 아직 안 닫힌 초는 내주지 않는다★ — 커서가 초 단위 `> since` 라, 폴링이
#   next_since=T 를 내준 뒤 ★같은 초 T 로 찍힌 행★ 이 커밋되면 영영 안 왔다(계약 FV_API 「2026-09-12 통합」
#   #4 「같은 초 유실 없음」 위반). 이벤트는 `at < 지금-FV_EVENT_SETTLE_S`(초 절삭) 인 것만 준다 —
#   _now() 를 찍고 커밋하기까지의 틈까지 덮으려고 한 초가 아니라 2초. 지연은 그만큼 늘 뿐 모양은 같다.
FV_EVENT_SETTLE_S = 2
# ★B-FV3 (2026-09-23)★ 지금까지 어느 폴링이든 내준 위 끝(미만)의 최댓값. 업데이터 로그처럼
#   ★클라 시각★ 으로 찍히는 행은 이보다 옛날이면 커서가 이미 지나갔으므로 이 값으로 올려 적는다
#   (receive_updater_logs). 재배포 직후엔 팜뷰 커서가 옛 프로세스 값(< 지금)일 수 있어 기동 시각으로 시작.
_FV_HORIZON_HI = [datetime.now(timezone.utc).strftime(_FV_TS_FMT)]
# ★B-FV3 보강 (2026-09-23 병합 반증)★ 시각은 정했지만 아직 커밋 안 된 업데이터 로그 줄의 시각들
#   (receive_updater_logs 가 insert_log 를 기다리는 동안만). fv_events 는 위 끝을 이 중 최솟값으로 누른다 —
#   안 누르면 폴링이 그 줄을 못 본 채 커서를 그 너머로 내주고, 뒤늦게 커밋된 줄이 영영 안 온다.
_FV_INFLIGHT: list = []

# ─── 업데이트/재시작 큐 (2026-09-22, 팜뷰 설계 승인분) ───────────────────────────
#   「대시보드 업데이트·재시작은 잘 안 된다, 팜뷰에서 업데이트하는 방식으로」.
#   ★PC당 최신 1건만★(기존 명령 큐와 같은 오버라이드 규칙) — in-memory, 비영속(RETIRED_SEEN
#   과 같은 급). ★기존 /updater/command 큐도 같이 넣어 둔다(폴백)★ — 팜뷰가 못 받아가도
#   기존 길이 그대로 살아 있다. 여기 것은 팜뷰 쪽 창구일 뿐, 실제 배달은 여전히
#   /updater/command 큐(매크로 폴링/WS)가 한다 — insert_updater_command 호출은 그대로 둔다.
FV_UPDCMD_SEQ = [0]
FV_UPDCMD_QUEUE: dict = {}   # nspc → {"id","pc","act","at"}
# act ↔ updater 큐 command 매핑. update_only 는 사람이 이 경로로 안 눌러 대상 밖(범위 그대로).
FV_UPDCMD_ACT = {"update": "updater", "restart": "restart"}
_FV_UPDCMD_OUT = ("id", "pc", "act", "at")     # 계약 모양(FV_API §4-3) — 안쪽 칸(ucmd·claimed)은 안 내보낸다


# ★한 명령은 한 길로만 (2026-09-23 팜뷰 반증 #1)★ — 같은 명령이 업데이터 큐(10초 폴링)와 이 큐(팜뷰)에
#   둘 다 있어서, 업데이터가 갱신을 시작한 뒤 팜뷰가 에이전트로 또 kill+restart 할 수 있었다(사고 499 모양).
#   업데이터 행 id(ucmd) 마다 «누가 집었나» 를 적는다. 먼저 집은 쪽만 실행한다:
#     · 업데이터 폴링이 주면 → 이 큐에서 뺀다(팜뷰 목록에 안 나온다)
#     · 팜뷰 목록이 주면 → 업데이터 행을 fv_claimed 로(업데이터 폴링에 안 나온다, 재배포 뒤에도)
#   판정+표시는 await 없는 한 함수(_updcmd_take)라 두 폴링이 동시에 와도 한쪽만 이긴다.
_UPDCMD_OWNER: dict = {}      # ucmd_id → "updater" | "fv"
_UPDCMD_OWNER_MAX = 2000
_UPDCMD_FV_PC: dict = {}      # (업데이터 큐 키 nspc, 명령) → 팜뷰가 집은 가장 새 ucmd_id (반증 B1 — 두 번 누름, 같은 종류만)
_FV_ACT_CMD = {v: k for k, v in FV_UPDCMD_ACT.items()}     # 팜뷰 act → 업데이터 큐 command
# ★업데이터가 방금 같은 종류를 받아 갔다 (배포 반증 3차 #3·s5)★ — (nspc, 명령) → (ucmd_id, 받은 monotonic).
#   업데이터가 옛 restart 를 들고 도는 중에 사람이 다시 누른 새 restart 를 팜뷰가 에이전트로 또 돌리면 두 길이 겹쳐
#   돈다(사고 499 모양). 이 시간 안의 같은 종류 새 명령은 팜뷰에 안 주고 업데이터 큐에 남긴다 — 업데이터가 차례로
#   받는다(다음 폴링 10초). 이 시간이 지나 다시 누른 것은 «업데이터가 멈춰서 다시 누름» 일 수 있어 팜뷰가 받는다.
_UPDCMD_UP_PC: dict = {}
UPDCMD_UP_BUSY_SEC = 90
_FV_REBUILT = [False]         # 부팅 뒤 팜뷰 목록을 DB 에서 다시 세웠나(배포 반증 3차 #2)
_FV_ACKED_RECENT = _fv_deque(maxlen=500)   # 최근 ack 받은 팜뷰 id(복구가 되살리지 않게, H4)


async def _fv_rebuild_from_db() -> None:
    """재배포로 비워진 팜뷰 목록을 DB 의 «팜뷰가 집었는데 안 끝난» 명령으로 다시 세운다 — 같은 팜뷰 id 그대로라
    팜뷰는 UPD_DONE 으로 다시 실행하지 않고 기억한 결과로 ack 만 다시 보낸다. 같은 PC 칸이 이미 새 명령으로
    차 있으면 옆 칸(nspc#id)에 둔다(ack 는 id 로 찾는다)."""
    try:
        rows = await open_fv_claims()
    except Exception as e:
        print(f"[FV] updcmd 목록 복구 실패(다음 목록 요청에 다시): {e}")     # ★H3★ 한 번 실패로 복구를 영영 끄지 않는다
        return
    if _FV_REBUILT[0]:
        return              # 겹친 목록 요청이 먼저 세웠다
    _FV_REBUILT[0] = True
    # ★H4★ open_fv_claims 를 기다리는 사이 ack 로 끝난 명령은 다시 세우지 않는다
    known = {v.get("id") for v in FV_UPDCMD_QUEUE.values()} | set(_FV_ACKED_RECENT)
    for r in rows:
        act = FV_UPDCMD_ACT.get(str(r["command"]))
        if not act or r["fv_id"] in known:
            continue
        nspc = str(r["pc_id"])
        key = nspc if nspc not in FV_UPDCMD_QUEUE else f"{nspc}#{r['fv_id']}"
        FV_UPDCMD_QUEUE[key] = {"id": r["fv_id"], "pc": split_ns(nspc)[1], "act": act, "at": r["at"],
                                "ucmd": r["ucmd_id"], "claimed": True, "nspc": nspc}
        _UPDCMD_OWNER[r["ucmd_id"]] = "fv"
        _mk = (nspc, str(r["command"]))
        if (_UPDCMD_FV_PC.get(_mk) or 0) < r["ucmd_id"]:
            _UPDCMD_FV_PC[_mk] = r["ucmd_id"]
        FV_UPDCMD_SEQ[0] = max(FV_UPDCMD_SEQ[0], int(r["fv_id"]))
# ★팜뷰가 살아 있나 (배포 반증 2차 F4)★ — 목록·ack 를 부를 때마다 적는다. 이만큼 조용할 때만 팜뷰가 집은 명령을
#   업데이터에 되돌린다(살아서 차례로 돌리는 중인 팜뷰의 명령을 뺏으면 두 번 실행). 부팅 직후도 «조용함» 이 아니다 —
#   재배포 뒤 팜뷰가 다시 붙을 시간을 준다.
FV_QUIET_SEC = 60
_FV_LAST_SEEN = [time.monotonic()]


# ★팜뷰 실패 중 «PC 에 아예 안 갔다» 가 확실한 것 (배포 반증 2차 F5)★ — 팜뷰 macro_act 가 돌려주는 실패 문구(farmview
#   server.py macro_act): 설정에 없는 PC · nobulk · 에이전트 없음 · act 거부 · 연결 거부. 이것만 업데이터로 되돌린다.
#   읽기 시간초과(«Timeout on reading…»)·빈 예외(«실패»)·결과 기록 없음은 ★에이전트가 이미 받았을 수 있다★ — 되돌리면
#   재시작이 두 번 난다 → fv_failed 로 남겨 대시보드 «업데이터 명령» 내역에 보인다(조용히 사라지지 않는다).
#   팜뷰가 `reached` 를 명시하면 그게 이긴다(false=되돌림, true=안 되돌림).
_FV_NOT_REACHED = ("없는 PC", "이 PC 는 매크로 대상이 아닙니다", "에이전트 없음", "act 는",
                   "Cannot connect to host", "Connect call failed", "Connection refused")


def _fv_not_reached(body: dict) -> bool:
    r = body.get("reached")
    if r is True:
        return False
    if r is False:
        return True
    why = str(body.get("why") or "")
    return any(m in why for m in _FV_NOT_REACHED)


def _updcmd_fv_newer(pc_key: str, command: str, ucmd_id) -> bool:
    """팜뷰가 이 PC 에서 ★같은 종류★ 의 더 새 업데이터 명령을 집었나(screenshot 은 늘 False)."""
    if command in ("screenshot",) or ucmd_id is None:
        return False
    _fvn = _UPDCMD_FV_PC.get((pc_key, command))
    return _fvn is not None and _fvn > ucmd_id


def _fv_q_drop(entry) -> None:
    """팜뷰 목록에서 그 항목(객체 그대로)을 뺀다 — 칸 이름(nspc 또는 옆 칸 nspc#id)과 무관하게."""
    for k in [k for k, v in FV_UPDCMD_QUEUE.items() if v is entry]:
        FV_UPDCMD_QUEUE.pop(k, None)


def _fv_q_drop_ucmd(ucmd_id) -> None:
    """★fv_unknown 이 된 명령은 팜뷰 목록에서 뺀다 (반증 v2 #2)★ — 소유(_UPDCMD_OWNER=fv)는 그대로(업데이터엔 안 준다).
    남겨 두면 팜뷰가 재시작(UPD_DONE 빈 채)해 옛 X 와 사람이 다시 누른 Y 를 둘 다 실행했다(재시작 두 번) — PC 로그의
    «다시 보내지 않았습니다» 약속과도 어긋났다. 늦게라도 팜뷰가 ack 하면 id 로 DB 짝 행을 찾아 닫는다."""
    for k in [k for k, v in FV_UPDCMD_QUEUE.items() if v.get("ucmd") == ucmd_id]:
        FV_UPDCMD_QUEUE.pop(k, None)


def _updcmd_release_fv(ucmd_id) -> None:
    """팜뷰가 가져갔던 ucmd 를 업데이터 몫으로 되돌린다(DB 행이 pending 으로 돌아간 뒤 부른다) — 소유·표식·팜뷰 항목을 지운다."""
    _UPDCMD_OWNER.pop(ucmd_id, None)
    for mk in [mk for mk, v in _UPDCMD_FV_PC.items() if v == ucmd_id]:
        _UPDCMD_FV_PC.pop(mk, None)
    for k in [k for k, v in FV_UPDCMD_QUEUE.items() if v.get("ucmd") == ucmd_id]:
        FV_UPDCMD_QUEUE.pop(k, None)


def _updcmd_up_busy(pc_key: str, command: str, ucmd_id) -> bool:
    """업데이터가 이 PC 의 같은 종류 옛 명령을 UPDCMD_UP_BUSY_SEC 안에 받아 갔나(반증 3차 s5) — 그러면 새 것도
    업데이터가 차례로 받는다. 팜뷰 목록은 이걸로 ★빼지 않고★ 이번만 건너뛴다(H1 — 업데이터가 그 뒤 멈추면
    90초 뒤 팜뷰가 받는다). 재배포로 이 표식이 비면 DB 쪽(claim 의 busy_out, H5)이 같은 판정을 한다."""
    if ucmd_id is None or command in ("", "screenshot") or _UPDCMD_OWNER.get(ucmd_id) is not None:
        return False
    _up = _UPDCMD_UP_PC.get((pc_key, command))
    return bool(_up and _up[0] < ucmd_id and time.monotonic() - _up[1] < UPDCMD_UP_BUSY_SEC)


def _updcmd_take(ucmd_id, who: str, pc_key: "str | None" = None, command: str = "") -> bool:
    """ucmd_id 를 who 가 가져간다. 이미 다른 쪽이 가져갔으면 False. 연결 없는 명령(ucmd_id None)은 늘 True.
    ★두 번 누름 (반증 B1)★ — 업데이터가 옛 행(1)을, 팜뷰가 새 행(2)을 집는 틈: 업데이터 폴링의 get_pending await 가
    이미 1 을 들고 있을 때 팜뷰가 2 를 집는다. 팜뷰가 이 PC 에서 더 새 명령을 집었으면 업데이터는 옛 상태변경 명령을
    받지 않는다 — ★같은 종류일 때만★(배포 반증 #2: update 뒤 restart 는 둘 다 나간다)."""
    if ucmd_id is None:
        return True
    if who == "updater" and pc_key is not None and _updcmd_fv_newer(pc_key, command, ucmd_id):
        return False
    cur = _UPDCMD_OWNER.get(ucmd_id)
    if cur and cur != who:
        return False
    if cur is None:
        _UPDCMD_OWNER[ucmd_id] = who
        while len(_UPDCMD_OWNER) > _UPDCMD_OWNER_MAX:
            _UPDCMD_OWNER.pop(next(iter(_UPDCMD_OWNER)), None)
    if who == "updater":
        for k in [k for k, v in FV_UPDCMD_QUEUE.items() if v.get("ucmd") == ucmd_id]:
            FV_UPDCMD_QUEUE.pop(k, None)
        if pc_key is not None and command:
            _UPDCMD_UP_PC[(pc_key, command)] = (ucmd_id, time.monotonic())
            while len(_UPDCMD_UP_PC) > _UPDCMD_OWNER_MAX:
                _UPDCMD_UP_PC.pop(next(iter(_UPDCMD_UP_PC)), None)
    elif who == "fv" and pc_key is not None:
        _mk = (pc_key, command)
        if (_UPDCMD_FV_PC.get(_mk) or 0) < ucmd_id:
            _UPDCMD_FV_PC[_mk] = ucmd_id
            while len(_UPDCMD_FV_PC) > _UPDCMD_OWNER_MAX:
                _UPDCMD_FV_PC.pop(next(iter(_UPDCMD_FV_PC)), None)
    return True


def _fv_updcmd_push(tenant: str, pc_id: str, act: str, ucmd_id: "int | None" = None) -> None:
    nspc = ns(tenant, pc_id)
    # ★B-FV4 (2026-09-23)★ id 를 벽시계(ms)에서 시작한다 — 예전엔 [0] 에서 시작해 Railway
    #   재배포마다 1 로 되돌아갔고, 팜뷰 커서(since=7 등, 받은 가장 큰 id)보다 작아 ★새 명령이
    #   영영 안 보였다★. max(+1, 지금 ms) 라 재배포 뒤에도 항상 커지고 같은 ms 연타도 겹치지 않는다
    #   (정수 그대로 — FV_API §4-3 「정수」, 팜뷰 fvdash 는 int() 로 받는다, 2^53 한참 아래).
    FV_UPDCMD_SEQ[0] = max(FV_UPDCMD_SEQ[0] + 1, int(time.time() * 1000))
    # ★집힌 항목은 덮지 않는다 (배포 반증 3차 H2)★ — 팜뷰가 집은(claimed) 명령의 목록 응답이나 ack 가 한 번 사라진 뒤
    #   같은 PC 에 다른 명령을 누르면 칸이 덮여 팜뷰가 그 명령을 다시 못 보고(실행도 ack 도 못 함) «모름» 으로 끝났다.
    #   옆 칸(nspc#id)으로 옮긴다 — ack 는 id 로 찾는다(부팅 복구 항목과 같은 모양).
    #   ★집는 중(claiming)도 같다, 그리고 ★같은 객체★ 를 옮긴다 (반증 v2 #3)★ — 목록 요청이 DB 집기를 기다리는 사이
    #   눌린 새 명령이 칸을 덮으면 집힌 표식이 칸 밖 사본에 찍혀 한 번만 나가고, 그 응답이 사라지면 영영 안 돌았다.
    _old = FV_UPDCMD_QUEUE.get(nspc)
    if _old and (_old.get("claimed") or _old.get("claiming")):
        _old["nspc"] = nspc
        FV_UPDCMD_QUEUE[f"{nspc}#{_old['id']}"] = _old
    FV_UPDCMD_QUEUE[nspc] = {"id": FV_UPDCMD_SEQ[0], "pc": pc_id, "act": act,
                             "at": datetime.now(timezone.utc).strftime(_FV_TS_FMT),
                             "ucmd": ucmd_id}     # 짝 업데이터 행 id — 밖으로는 안 나간다(_FV_UPDCMD_OUT)


def _fv_err(code: int, msg: str) -> JSONResponse:
    """에러 모양을 하나로 — {"ok": false, "error": "...", "err": "...", "code": ...}.
    ★ok:false·err 는 (v3 델타 반증 #1)★ — 배포된 팜뷰(5.54 ui dashCmd)는 `j.ok===false` 일 때만 실패로 그리고 문구는 `j.err` 에서
    읽는다. {error, code} 만 주면 함대 가드 400 이 «보냈습니다» + 성공음이었다. 더하기만(error·code 는 그대로)."""
    return JSONResponse({"ok": False, "error": msg, "err": msg, "code": code}, status_code=code)


def _fv_guard(request: Request):
    """통과하면 None, 아니면 JSONResponse. ★세션·쿠키·429 를 일절 안 본다.★"""
    if not FV_TOKEN:
        return _fv_err(404, "Not Found")          # 토큰 미설정 = API 전체를 숨긴다
    # ★추측 카운터를 API 키와 공유한다 (2026-09-12)★ — 이 토큰 하나로 함대 명령이
    #   나가는데 락아웃이 0 이었다. 성공하면 카운터를 안 건드리므로 정상 폴링은 무관하다.
    #   ★칸은 따로 (배포 반증 D)★ — 같은 칸이면 API 키 30번 틀린 것만으로 올바른 팜뷰 토큰이 5분 429 였다
    #   (관제컴·함대가 같은 공인 IP 면 반대로 팜뷰 토큰 오타가 매크로를 잠근다). 팜뷰는 «fv:<ip>» 칸.
    #   ★칸 = IP + 보낸 토큰의 해시 머리 (v2 반증 1부)★ — IP 만이면 같은 공인 IP(관제컴·함대·집) 에서 틀린 토큰 30번이
    #   올바른 팜뷰 토큰을 5분 잠갔다(낡은 토큰을 든 팜뷰 하나가 계속 두드리면 진짜 팜뷰가 멈춘다). 틀린 토큰은 제 칸만
    #   30번에 잠근다(잠긴 뒤엔 세지 않으니 IP 칸에 30 까지만 보탠다). 토큰을 바꿔 가며 찍는 추측은 칸이 흩어지므로
    #   IP 전체 칸(«fv:<ip>:*»)을 FV_IP_MAX_FAILS 에 잠근다 — 그땐 올바른 토큰도 막는다(추측을 아예 평가하지 않게).
    _ipb = "fv:" + _ip_from_xff(request.headers.get("x-forwarded-for", ""),
                                request.client.host if request.client else "")
    supplied = (request.headers.get("X-FV-Token") or "").encode("utf-8", "replace")
    _ip = _ipb + ":" + hashlib.sha256(supplied).hexdigest()[:4]
    _all = _KEY_FAILS.get(_ipb + ":*")
    if _key_probe_blocked(_ip) or (_all and time.time() - _all["since"] <= KEY_WINDOW and _all["n"] >= FV_IP_MAX_FAILS):
        return _fv_err(429, "too many attempts")
    if not supplied:
        # 빈 토큰은 추측이 아니다(반증 v2 #5) — 30번이면 같은 IP 의 올바른 토큰이 5분 429 였다(check_api_key 와 같게)
        return _fv_err(401, "X-FV-Token 이 올바르지 않습니다")
    if not hmac.compare_digest(supplied, FV_TOKEN.encode("utf-8", "replace")):
        _key_probe_failed(_ip)
        _key_probe_failed(_ipb + ":*")
        return _fv_err(401, "X-FV-Token 이 올바르지 않습니다")
    return None


def _fv_json(request: Request, payload, status: int = 200) -> Response:
    """gzip 허용(Accept-Encoding 이 있고 1KB 초과일 때만). ★FV 경로에서만★ 쓴다."""
    raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    if len(raw) > 1024 and "gzip" in (request.headers.get("accept-encoding") or "").lower():
        return Response(_fv_gzip.compress(raw, 6), status_code=status,
                        media_type="application/json",
                        headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
    return Response(raw, status_code=status, media_type="application/json")


def _fv_now() -> str:
    return datetime.now(timezone.utc).strftime(_FV_TS_FMT)


def _fv_iso(s: str, default: str = "") -> str:
    """들어온 ISO8601 을 DB 형식으로 정규화. 'Z'·오프셋·마이크로초를 받아준다."""
    s = (s or "").strip()
    if not s:
        return default
    t = s.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(t)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt.strftime(_FV_TS_FMT)
    except Exception:
        return default


def _fv_note_alert(pc_id: str, kind: str, message: str, say: str = "") -> None:
    """push_alert 가 부른다 — 화면 상단 배너로 나간 알림을 FarmView 도 보게 링버퍼에 남긴다."""
    try:
        _FV_ALERTS.append({"at": _fv_now(), "pc": pc_id, "kind": kind,
                           "message": message, "say": say})
    except Exception:
        pass


# ── 지원 명령 목록 — ★대시보드의 CMD_TRACK 을 그대로 읽는다★ (표를 두 벌 두지 않는다) ──
def _fv_parse_cmd_table() -> dict:
    """HTML_DASHBOARD 안의 CMD_TRACK/CMD_SILENT 를 파싱해 {cmd: {label, ttl_ms, expect}}.
    ★정본은 화면 코드 한 곳★ — 여기서 목록을 새로 적으면 둘이 어긋난다."""
    out: dict = {}
    try:
        blk = re.search(r"const CMD_TRACK = \{(.*?)\n\};", HTML_DASHBOARD, re.S)
        if blk:
            # ★줄 끝 `// 주석` 을 허용한다 (#208, 2026-09-25)★ — 예전 식은 `},` 뒤 공백만 받아 주석 달린 줄(surface, 사고 574)이
            #   명령표에서 ★통째로 빠졌다★(팜뷰 명령 목록에 표층 없음). 이제 CMD_TRACK 키 수 == 명령표 키 수를 시험이 본다.
            for m in re.finditer(
                    r"^\s*([a-z_][a-z0-9_]*)\s*:\s*\{(.*?)\},\s*(?://[^\n]*)?$", blk.group(1), re.M):
                name, rest = m.group(1), m.group(2)
                lab = re.search(r"t\s*:\s*'([^']*)'", rest)
                ttl = re.search(r"ttl\s*:\s*(\d+)", rest)
                exp = re.search(r"exp\s*:\s*\[([^\]]*)\]", rest)
                out[name] = {
                    "label": (lab.group(1) if lab else name),
                    "ttl_ms": int(ttl.group(1)) if ttl else None,
                    "expect_status": ([x.strip().strip("'\"") for x in exp.group(1).split(",")]
                                      if exp else []),
                    "rotatable": name in ROT_TASKS,
                    "silent": False,
                }
        sil = re.search(r"const CMD_SILENT = \[(.*?)\];", HTML_DASHBOARD, re.S)
        if sil:
            for name in re.findall(r"'([a-z_][a-z0-9_]*)'", sil.group(1)):
                out.setdefault(name, {"label": name, "ttl_ms": None,
                                      "expect_status": [], "rotatable": False})
                out[name]["silent"] = True
    except Exception as e:
        print(f"[FV] 명령표 파싱 실패(무시): {e}")
    for name in _FV_EXCLUDED_CMDS:
        out.pop(name, None)
    return out


_FV_CMDS: dict = {}
# ★팜뷰 명령표에서 빼는 명령★ — 명령표는 CMD_TRACK/CMD_SILENT 를 파싱해 만들므로 화면에 넣는 순간 팜뷰에도 열린다.
#   pin_reset(2026-09-26 PIN 3차)은 ★한 PC 명령★ 이라(아이온2 지시 «no fleet or bulk variant») 팜뷰 다중 PC 로는 안 연다
#   (반증 1 — /api/fv/command 는 7대까지 확인 없이, confirm_fleet 이면 함대 전체). 대시보드 카드 메뉴에서만.
_FV_EXCLUDED_CMDS = frozenset({"pin_reset"})


def _fv_cmds() -> dict:
    global _FV_CMDS
    if not _FV_CMDS:
        _FV_CMDS = _fv_parse_cmd_table()
    return _FV_CMDS


# ── 스냅샷 조립 ──────────────────────────────────────────────────────────────
_FV_ODD_RE = re.compile(r"^\s*([\d,]+)(?:\(\+?([\d,]+)\))?")
# ★구독 판정은 화면의 subState 와 ★같은 규칙★ 이어야 한다 — 탭마다 다른 답이 나오면 안 된다(main.js subState/aiParseOdd).
#   aiParseOdd 와 같은 앵커·같은 자리(3번째 무리 = 분모), 같은 문턱 SUB_DEN_MIN=700, 그 계정 캐릭터들의 최대값.
_FV_ODD_FULL_RE = re.compile(r"^\s*([\d,]+)\s*(?:\(\+?([\d,]+)\))?\s*/\s*([\d,]+)")
_FV_SUB_DEN_MIN = 700

def _fv_odd_num(s) -> int:
    """대시보드 parseOddEnergy 와 같은 규칙 — "300(+1,195)/840" → 300+1195. 못 읽으면 0."""
    m = _FV_ODD_RE.match(str(s or ""))
    if not m:
        return 0
    a = int(m.group(1).replace(",", "") or 0)
    b = int((m.group(2) or "0").replace(",", "") or 0)
    return a + b


# ─── 전광판 숫자 — 대시보드·팜뷰 공용 규칙 (2026-09-23) ─────────────────────────
#   주인님: 「팜뷰 전광판은 대시보드 전광판이 반영 안 되냐, 숫자가 왜 이렇게 다르냐」.
#   오늘 넣은 보정(은퇴·계정없음 제외 · 각성전 주간 리셋 보정)이 대시보드 화면 JS 에만
#   있고 /api/fv/snapshot 은 옛 계산 그대로였다 — ★서버 한 곳★ 으로 모은다(§A12).
#   대시보드 JS 의 isExcludedPc·resetAwareTicket 과 ★같은 규칙★, Python 쪽 구현.
_KST_TZ = timezone(timedelta(hours=9))
_FV_AWAKEN_MAX = 9   # 각성전 티켓 = 계정 공용 9 (2026-11-16 게임 업데이트, 예전 캐릭당 3) — JS AWAKEN_MAX 와 같은 값


def _fv_last_weekly_reset_utc() -> datetime:
    """가장 최근 수요일 05:00(KST) 을 UTC 로 — JS lastWeeklyReset() 과 같은 규칙."""
    now_kst = datetime.now(_KST_TZ)
    d = now_kst
    if d.hour < 5:
        d = d - timedelta(days=1)
    d = d.replace(hour=5, minute=0, second=0, microsecond=0)
    while d.weekday() != 2:   # 0=월 … 2=수
        d = d - timedelta(days=1)
    return d.astimezone(timezone.utc)


def _fv_ticket_reset_aware(collected_at, raw, full: int):
    """JS resetAwareTicket 과 같은 규칙 — 리셋 전 수집한 낮은 값은 가득 찬 값으로."""
    try:
        n = int(raw)
    except Exception:
        return raw
    if n >= full or not collected_at:
        return n
    try:
        dt = datetime.fromisoformat(str(collected_at).replace("Z", "+00:00"))
        # ★오프셋이 붙어 오면 버리지 말고 UTC 로 바꾼다 (2026-09-23 B2)★ — .replace 는 +09:00 을
        #   지워 9시간 어긋났다(리셋 직전 수집이 「리셋 뒤」로 읽혀 0). 붙은 게 없으면 UTC(_age_s 와 같다).
        dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except Exception:
        return n
    return full if dt < _fv_last_weekly_reset_utc() else n


def _fv_pc_excluded(tenant: str, pid: str) -> bool:
    """전광판 합계에서 뺄 PC(카드 자체는 스냅샷 pcs 에 남는다).
    ① 은퇴·계정없음 — JS isExcludedPc 와 같은 규칙.
    ② ★검증용 가짜 PC-TEST·PC-DEMO(2026-09-23 반증 #1)★ — 화면 dkSubCount 는 둘을 빼는데
       서버 합계는 안 빼서 「구독 모름」이 +1 이었다. 화면은 카드로도 안 그리므로 합계 전부에서 뺀다."""
    pid = split_ns(str(pid or ""))[1]
    nspc = ns(tenant, pid)
    if nspc in RETIRED_PCS or nspc in NO_ACCOUNT_PCS or nspc in BANNED_ACCTS:   # #276 정지 슬롯
        return True
    return _is_fake_pc(pid)


# ─── ★어비스 수익 전광판 (2026-09-23, 주인님 장부 #104)★ ─────────────────────────────
#   「어비스 수익(오늘)」 + 「시간당」 — 대시보드 /summary 와 팜뷰 스냅샷이 ★같은 함수★(§A12).
#   재료: 매크로 1.1.1004 가 /report 에 싣는 숫자 칸 abyss_kina_state/gain/rate/since/mins
#   (lc/loot.py _kina_fields). 옛 매크로는 글자 칸 abyss_kina 뿐 — 아래 _abyss_parse_legacy 가 읽는다.
#   ★오늘 합계는 서버가 PC 마다 쌓는다★ — 매크로는 「이번 구간(since 부터) 번 것」 만 준다.
#     · 구간 = since(시작 epoch). since 가 ★커지면★ 앞 구간의 마지막 gain 을 은행에 넣는다(banked).
#     · 같은 since 에 더 작은 gain(늦게 도착한 재전송) → 줄이지 않는다(max). 더 작은 since → 통째로 무시.
#     · KST 00:00 이 지나면 banked=0, 진행 중 구간은 그 순간의 gain 을 base 로 — 자정 전 몫은 어제 것.
#       (선택: 구간을 「마지막 보고의 KST 날짜」에 넣되, 자정을 넘는 구간은 자정 시점 gain 으로 쪼갠다.)
#     · 처음 보는 구간이 오늘 00:00 KST 전에 시작했으면 base=gain — 어제 번 몫을 오늘로 세지 않는다
#       (배포 첫날·서버가 못 본 구간). ★과소 집계는 있어도 과대 집계는 없다★.
#   ★키는 물리 PC(_base_pc)★ — 정산 세션은 매크로 프로세스 하나에 하나라, 계정 전환으로 PC-03 →
#     PC-03b 로 같은 since 가 넘어와도 두 번 세지 않는다.
#   ★시간당은 「지금 재는 중」 인 PC 만★ — 숫자 칸은 Delete OFF 뒤에도 다음 세션까지 남는다(매크로가
#     안 지운다). 값이 ABYSS_LIVE_S 동안 안 바뀐 구간은 끝난 것으로 보고 시간당·대수에서 뺀다.
#   ★적대 검증 R1~R9 (2026-09-23 refute_abyss) — 고친 규칙★
#     R1 옛 끝 글자(「· M분 (HH:MM부터)」)는 날짜가 없다 → 실시간으로 못 본 구간은 오늘로 안 센다(base=gain).
#     R2 since > 서버 시각+ABYSS_FUTURE_S 는 버린다. 이미 저장된 미래 since 는 복원·보고(날짜 넘김 포함) 때 비운다.
#     R3 gain·시간당 상한 넘는 보고는 버리고 mins 는 자른다.  R4 옛 실시간 글자는 ★도착만으로★ 살아 있다
#       (0 수익이면 글자가 안 바뀐다) · status=abyss 로 오는 보고도 살아 있다.
#     R5 매크로는 10분까지 state=waiting(lc/loot.py ABYSS_KINA_OK_MINS) — mins≥abyss_min_mins 면 gain/mins 로 잰다.
#     R6 옛 글자 HH:MM 이 어제→오늘로 뒤집히면(매크로 시계가 빠름) 같은 세션 — 날짜만 고친다(이중 집계 없음).
#     R8 자정 뒤 버려진 보고만 오면 「측정 대기」 그대로(seen).  R9 옛 글자 gain 감소(수리비)는 표시·생존엔 반영,
#       은행은 max 그대로.  기타: 가짜 PC 는 안 쌓는다(상한을 안 먹고 진짜를 안 밀어낸다).
ABYSS_RED_RATE_DEFAULT = 1_000_000   # 설정 abyss_red_rate — 시간당 이보다 낮으면 빨강(주인님 2026-09-23)
ABYSS_MIN_MINS_DEFAULT = 5           # 설정 abyss_min_mins — 이만큼 재기 전엔 시간당을 안 믿는다(튄다)
ABYSS_LIVE_S = 300                   # 매크로 판독 주기 60초 × 5 — 이만큼 값이 안 바뀌면 끝난 구간
ABYSS_FUTURE_S = 60                  # R2 — since 가 서버 시각보다 이만큼 넘게 미래면 버린다(시계 틀림·쓰레기)
ABYSS_GAIN_MAX = 10 ** 12            # R3 — 구간당 gain 상한(1조 키나). 넘으면 그 보고를 버린다
ABYSS_RATE_MAX = 10 ** 12            # R3 — 시간당 상한. 넘으면 그 보고를 버린다
ABYSS_MINS_MAX = 7 * 24 * 60         # R3 — mins 상한(일주일). 넘으면 자른다
ABYSS_ACC_KEY = "abyss_acc_all"      # 설정 KV(볼륨 DB /data) — CORRIDOR_KEY 와 같은 영속 방식
ABYSS_TENANT_MAX = 300               # 테넌트별 상한(_tenant_cap) — 가짜 id 폭주 방지
ABYSS_SAVE_EVERY_S = 30              # gain 만 바뀐 것은 이 주기로 모아 저장(구간 은행은 즉시)
ABYSS_ACC: dict = {}                 # {ns(tenant, 물리PC): {card, day, banked, since, gain, base, ...}}
_abyss_dirty = [False]
_ABYSS_LIVE_RE = re.compile(r"^\+([\d,]+) 키나 · 시간당 ([\d,]+) \((\d{1,2}):(\d{2})(?:부터|~)")
_ABYSS_END_RE = re.compile(r"^([+-]?[\d,]+) 키나 · (\d+)분(?: \((\d{1,2}):(\d{2})부터\))?")
_ABYSS_WAIT_RE = re.compile(r"^정산 (?:중|대기)(?: \((\d{1,2}):(\d{2})(?:부터| 시작))?")
_ABYSS_NEG_RE = re.compile(r"(^|[^\d,])-\s*\d")   # 옛 글자에 음수(「+-6,349,199 · 시간당 -12,622,269」) — 카드 JS 와 같은 식


def _abyss_kst_day(now: float) -> str:
    return datetime.fromtimestamp(now, _KST_TZ).strftime("%Y-%m-%d")


def _abyss_day_start(now: float) -> float:
    d = datetime.fromtimestamp(now, _KST_TZ)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _abyss_int(v):
    """정수 칸만 받는다 — bool·문자열 숫자 아님·음수는 None."""
    if isinstance(v, bool):
        return None
    try:
        n = int(v)
    except Exception:
        return None
    return n if n >= 0 else None


def _abyss_hhmm_epoch(h: str, m: str, now: float):
    """옛 글자 칸의 「HH:MM부터」 → epoch. 매크로 PC 는 KST 로 찍는다. 미래면 어제 것."""
    try:
        d = datetime.fromtimestamp(now, _KST_TZ).replace(hour=int(h), minute=int(m), second=0, microsecond=0)
    except Exception:
        return None
    t = d.timestamp()
    return int(t - 86400 if t > now + 60 else t)


def _abyss_parse_legacy(text, now: float):
    """옛 매크로(글자 칸만) — 쓸 수 있는 것만. 「정산 생략」·「측정 실패」 등은 None(측정 대기)."""
    s = str(text or "").strip()
    m = _ABYSS_LIVE_RE.match(s)
    # live = 이 글자 모양 자체가 「지금 세션 중」 인가(R1·R4). 끝 글자(「· M분」)는 다음 세션까지 남는 결과표라 아니다.
    if m:
        since = _abyss_hhmm_epoch(m.group(3), m.group(4), now)
        mins = int(max(0, now - since) // 60) if since else 0
        return {"state": "ok", "gain": int(m.group(1).replace(",", "")),
                "rate": int(m.group(2).replace(",", "")), "since": since, "mins": mins, "legacy": True,
                "live": True, "num": True}
    m = _ABYSS_END_RE.match(s)
    if m:
        gain, mins = max(0, int(m.group(1).replace(",", "").replace("+", ""))), int(m.group(2))
        since = _abyss_hhmm_epoch(m.group(3), m.group(4), now) if m.group(3) else None
        return {"state": "ok", "gain": gain, "rate": (gain * 60 // mins) if mins > 0 else 0,
                "since": since, "mins": mins, "legacy": True, "live": False, "num": True}
    m = _ABYSS_WAIT_RE.match(s)
    if m:
        since = _abyss_hhmm_epoch(m.group(1), m.group(2), now) if m.group(1) else None
        return {"state": "waiting", "gain": 0, "rate": 0, "since": since, "mins": 0, "legacy": True,
                "live": True, "num": False}
    return None


def _abyss_parse(data: dict, now: float):
    """보고 한 건 → {state, gain, rate, since, mins, legacy} 또는 None(쓸 것 없음)."""
    st = data.get("abyss_kina_state")
    if st in ("ok", "waiting"):
        since = _abyss_int(data.get("abyss_kina_since"))
        g, mi = _abyss_int(data.get("abyss_kina_gain")), _abyss_int(data.get("abyss_kina_mins"))
        # num = gain·mins 가 실제로 실려 왔나(R5 — waiting 이어도 문턱 넘으면 gain/mins 로 잰다). 생존은 값 변화로(live=None)
        return {"state": st, "gain": g or 0,
                "rate": _abyss_int(data.get("abyss_kina_rate")) or 0,
                "since": since if since else None,
                "mins": mi or 0, "legacy": False, "live": None, "num": g is not None and bool(mi)}
    if data.get("abyss_kina"):
        return _abyss_parse_legacy(data.get("abyss_kina"), now)
    return None


def _abyss_sane(rec: dict, now: float) -> None:
    """R2·R3 — 믿을 수 없는 구간 상태(미래 since · 상한 넘는 gain)를 비운다. 옛 판이 저장한 독도 여기서 빠진다.
    비우면 다음 보고가 새 구간으로 들어온다(그 PC 가 영영 「stale」 로 얼지 않는다)."""
    def _bad(v, cap):
        return not isinstance(v, (int, float)) or isinstance(v, bool) or not (0 <= v <= cap)
    since = rec.get("since")
    if since is not None and (_bad(since, now + ABYSS_FUTURE_S)
                              or any(_bad(rec.get(k) or 0, ABYSS_GAIN_MAX) for k in ("gain", "base", "cur"))):
        rec.update(since=None, gain=0, base=0, cur=0, sig=None, sig_at=0, lv=False)
    if _bad(rec.get("banked") or 0, ABYSS_GAIN_MAX * 100):
        rec["banked"] = 0


def _abyss_roll(rec: dict, day: str, now: float = None) -> None:
    """KST 날짜가 바뀌었으면 오늘 은행을 비우고, 진행 중 구간의 지금까지 몫은 어제 것으로(base).
    ★R2 — 날짜 넘김(과 매 보고) 때 믿을 수 없는 구간 상태를 먼저 비운다★ — 미래 since 가 자정·재시작을 못 넘긴다."""
    if now is not None:
        _abyss_sane(rec, now)
    if rec.get("day") != day:
        rec["day"], rec["banked"], rec["base"] = day, 0, int(rec.get("gain") or 0)


def _abyss_apply(rec: dict, f: dict, now: float) -> str:
    """구간 규칙 한 번. 반환: 'bank'(구간 바뀜·은행 입금) / 'same' / 'stale'(옛 since — 무시)."""
    since, gain = f["since"], int(f["gain"])
    cur = rec.get("since")
    # ★R6 — 옛 글자 HH:MM 이 어제→오늘로 뒤집힘★ 매크로 시계가 60초 넘게 빠르면 「(13:10부터)」 가 13:10 전엔
    #   어제 13:10, 뒤엔 오늘 13:10 으로 읽힌다. 방금까지 실시간 글자로 보던 구간이면 ★같은 세션★ — 날짜만 고친다.
    #   (새 구간으로 치면 앞 구간 몫을 입금하고 새 구간을 0 부터 또 세어 시계 틀림 구간을 두 번 센다.)
    if (cur is not None and f["legacy"] and since == cur + 86400 and rec.get("lv")
            and now - _num_or0(rec.get("ts")) <= ABYSS_LIVE_S):
        rec["since"] = cur = since
    if cur is not None and since < cur:
        return "stale"
    if cur is not None and since == cur:
        rec["gain"] = max(int(rec.get("gain") or 0), gain)     # 은행은 max — 줄었다 다시 올라도 두 번 안 센다(R9)
        return "same"
    if cur is not None:
        rec["banked"] = int(rec.get("banked") or 0) + max(0, int(rec.get("gain") or 0) - int(rec.get("base") or 0))
    rec["since"], rec["gain"] = since, gain
    # ★R1 — 오늘 통째로 세는 구간 = since 가 오늘(KST) 이고, 숫자 칸(since 가 진짜 epoch)이거나 옛 글자를 실시간으로
    #   본 것★. 옛 끝 글자는 날짜가 없어 어제 세션을 오늘 HH:MM 으로 읽을 수 있다 → 처음 본 뒤 늘어난 몫만(base=gain).
    counted = since >= _abyss_day_start(now) and (not f["legacy"] or bool(f.get("live")))
    rec["base"] = 0 if counted else gain
    return "bank"


def _abyss_cap_age(key: str):
    """상한 넘칠 때 버리는 순서 — 은퇴·계정없음(합계에서 빠지는 PC) 먼저, 그다음 오래 안 온 것."""
    rec = ABYSS_ACC.get(key) or {}
    tenant, pid = split_ns(key)
    if _fv_pc_excluded(tenant, str(rec.get("card") or pid)):
        return float("-inf")
    return _num_or0(rec.get("ts"))


def _abyss_ingest(nspc: str, data: dict, now: float = None) -> str:
    """매크로 보고 한 건을 쌓는다(동기·메모리). 반환: ''(쓸 것 없음·버림) / 'bank' / 'same' / 'stale'."""
    now = time.time() if now is None else now
    data = data if isinstance(data, dict) else {}
    f = _abyss_parse(data, now)
    if not f and not data.get("abyss_kina_state") and _ABYSS_NEG_RE.search(str(data.get("abyss_kina") or "")):
        # ★주인님 #159 운영 대조(2026-09-24)★ 옛 글자가 음수(판독 오류)면 버리기만 하면 기록이 그대로라 전광판이
        #   ★마지막 좋은 시간당★ 을 ABYSS_LIVE_S 동안 합·대수에 넣는다(좋은 판·음수 판이 번갈면 계속). 표시만 해 둔다.
        _t, _p = split_ns(nspc)
        _r = ABYSS_ACC.get(ns(_t, _base_pc(_p)))
        if isinstance(_r, dict):
            _r["unread_at"] = now
            _abyss_dirty[0] = True
        return ""
    if not f or f.get("since") is None:
        return ""
    if f["since"] > now + ABYSS_FUTURE_S:
        return ""           # ★R2 — 미래 since(시계 틀림·1e30) 는 받지 않는다(받으면 뒤의 진짜 구간이 전부 stale)★
    if int(f["gain"]) > ABYSS_GAIN_MAX or int(f["rate"]) > ABYSS_RATE_MAX:
        return ""           # ★R3 — 말이 안 되는 값 한 번이 오늘 합계로 굳지 않게 보고째 버린다★
    f["mins"] = min(int(f["mins"]), ABYSS_MINS_MAX)
    tenant, pid = split_ns(nspc)
    if _is_fake_pc(pid):
        return ""           # ★가짜 PC(PC-TEST·PC-DEMO) 는 안 쌓는다 — 상한 300 을 먹고 진짜를 밀어내던 것★
    key = ns(tenant, _base_pc(pid))
    rec = ABYSS_ACC.get(key)
    if rec is None:
        rec = ABYSS_ACC[key] = {"day": _abyss_kst_day(now), "banked": 0, "since": None, "gain": 0, "base": 0}
        _tenant_cap(ABYSS_ACC, tenant, ABYSS_TENANT_MAX,
                    lambda k: _abyss_cap_age(k) if k != key else float("inf"))
    day = _abyss_kst_day(now)
    _abyss_roll(rec, day, now)
    prev_cur, prev_mins = int(rec.get("cur", rec.get("gain")) or 0), int(rec.get("mins") or 0)
    how = _abyss_apply(rec, f, now)
    if how == "stale":
        return how          # 옛 구간 — 표시·생존·「오늘 본 것(seen)」 전부 안 바꾼다(R8)
    if how == "same" and not f["legacy"] and (int(f["gain"]) < prev_cur or int(f["mins"]) < prev_mins):
        return how          # 숫자 칸은 gain·mins 가 줄지 않는다 — 줄었으면 늦게 도착한 재전송, 표시도 안 되돌린다
    # ★R9 — 옛 글자 칸은 같은 구간 안에서 gain 이 준다(수리비 등, 1.1.1003 은 「지금-시작」)★ → 표시·시간당·생존은
    #   새 값을 따르고, 은행(rec.gain)만 max 로 남긴다.
    # ★R4 — 생존: 값(글자·mins)이 바뀌었거나, 글자 모양이 「세션 중」 이거나, status=abyss 로 온 보고★
    #   0 수익 옛 PC 는 글자가 안 바뀌어도 매 분 도착한다 — 도착이 곧 생존. 끝 글자는 재전송돼도 생존이 아니다.
    sig = [f["state"], f["since"], int(f["gain"]), f["rate"], f["mins"]]
    if rec.get("sig") != sig or f.get("live") or data.get("status") == "abyss":
        rec["sig"], rec["sig_at"] = sig, now
    rec.update(card=pid, state=f["state"], rate=int(f["rate"]), mins=int(f["mins"]), cur=int(f["gain"]),
               num=bool(f.get("num")), legacy=bool(f["legacy"]), lv=bool(f["legacy"] and f.get("live")),
               seen=day, ts=now)
    _abyss_dirty[0] = True
    return how


_ABYSS_BG: set = set()


async def _abyss_note(nspc: str, data: dict) -> None:
    """/report·WS status 두 입구에서 부른다. 구간이 바뀐(은행 입금) 때만 바로 저장, 나머지는 모아서."""
    try:
        if _abyss_ingest(nspc, data) == "bank":
            _t = asyncio.ensure_future(_abyss_persist())      # ★#433★ 상태 처리가 설정 저장(DB 쓰기)을 기다리지 않는다
            _ABYSS_BG.add(_t)
            _t.add_done_callback(_ABYSS_BG.discard)
    except Exception as e:
        print(f"[어비스] 수익 집계 실패(보고는 저장됨): {nspc} {e}")


async def _abyss_persist() -> None:
    try:
        _abyss_dirty[0] = False
        await set_setting(ABYSS_ACC_KEY, json.dumps(ABYSS_ACC, ensure_ascii=False))
    except Exception as e:
        _abyss_dirty[0] = True
        print(f"[어비스] 영속 저장 실패(다음 바퀴에 다시): {e}")


async def _abyss_restore() -> None:
    """재배포 뒤 오늘 합계를 되살린다 — 없으면 새로 쌓는다(옛 값 추정 안 함)."""
    try:
        raw = await get_setting(ABYSS_ACC_KEY)
        d = json.loads(raw) if raw else None
        if isinstance(d, dict):
            _now = time.time()
            for k, v in d.items():
                if isinstance(v, dict) and not _is_fake_pc(split_ns(str(k))[1]):
                    _abyss_sane(v, _now)      # ★R2 — 옛 판이 저장한 미래 since·터무니없는 gain 은 재시작을 못 넘긴다★
                    ABYSS_ACC[str(k)] = v
            print(f"[어비스] 수익 집계 복원: {len(ABYSS_ACC)}대")
    except Exception as e:
        print(f"[어비스] 복원 실패(오늘 합계는 지금부터 다시 쌓인다): {e}")


async def _abyss_saver() -> None:
    while True:
        try:
            await asyncio.sleep(ABYSS_SAVE_EVERY_S)
        except asyncio.CancelledError:
            return
        if _abyss_dirty[0]:
            await _abyss_persist()


async def _abyss_thresholds(tenant: str) -> tuple:
    """설정 abyss_red_rate·abyss_min_mins(테넌트별 /setting/*). 숫자가 아니면 기본값."""
    out = []
    for key, dflt in (("abyss_red_rate", ABYSS_RED_RATE_DEFAULT), ("abyss_min_mins", ABYSS_MIN_MINS_DEFAULT)):
        try:
            v = _abyss_int(str(await get_setting(ns(tenant, key)) or "").replace(",", "").strip())
        except Exception:
            v = None
        out.append(dflt if v is None else v)
    return out[0], out[1]


def _abyss_i(v) -> int:
    """저장본 숫자 칸 → 정수. 문자열 숫자·NaN·inf·글자·목록이면 0 (v4 반증 3차 — 깨진 abyss_acc_all 한 칸이 전광판 전체를 500 으로)."""
    try:
        f = float(v or 0)
        return int(f) if f - f == 0 else 0          # NaN·inf 는 f-f 가 0 이 아니다(math 를 안 들인다)
    except Exception:
        return 0


def _abyss_billboard(tenant: str, now: float, red_rate: int, min_mins: int) -> dict:
    """전광판 두 칸. today/rate_sum 이 None = 「측정 대기」(★0 이 아니다★ — 0 은 재서 0 일 때만)."""
    day = _abyss_kst_day(now)
    today, today_n, rate_sum, rate_n, wait_n = 0, 0, 0, 0, 0
    for key, rec in list(ABYSS_ACC.items()):
        if not isinstance(rec, dict):
            continue                                  # 깨진 저장본 한 줄은 건너뛴다(전광판 전체를 죽이지 않는다)
        if ns_of(key) != tenant or _fv_pc_excluded(tenant, str(rec.get("card") or split_ns(key)[1])):
            continue
        # ★R8 — 오늘 쓸 만한 보고(seen)가 온 PC 만 오늘 칸에★ — 자정 뒤 버려진(stale) 보고는 날짜만 넘기고 seen 은
        #   안 바꾼다. 「측정 대기」(null) 가 가짜 0 이 되지 않는다. seen 이 없는 옛 저장본은 day 로 본다.
        if rec.get("day") == day and rec.get("seen", rec.get("day")) == day:
            today_n += 1
            today += _abyss_i(rec.get("banked")) + max(0, _abyss_i(rec.get("gain")) - _abyss_i(rec.get("base")))
        if now - _num_or0(rec.get("sig_at")) > ABYSS_LIVE_S:
            continue
        if _num_or0(rec.get("unread_at")) > _num_or0(rec.get("sig_at")):
            wait_n += 1                               # ★#159★ 마지막 보고가 판독 오류(음수) — 낡은 시간당을 합·대수에 안 넣는다
            continue
        st, mins = rec.get("state"), _abyss_i(rec.get("mins"))
        if st == "ok" and mins >= min_mins:
            rate_sum += _abyss_i(rec.get("rate"))
            rate_n += 1
        elif st == "waiting" and rec.get("num") and mins > 0 and mins >= min_mins:
            # ★R5 — 매크로는 10분까지 waiting(lc/loot.py ABYSS_KINA_OK_MINS=10), 주인님 문턱은 abyss_min_mins(5)★
            #   문턱을 넘었으면 gain/mins 로 시간당을 잰다(카드 JS abyssCardLine 과 같은 식).
            rate_sum += _abyss_i(rec.get("cur", rec.get("gain"))) * 60 // mins
            rate_n += 1
        else:
            wait_n += 1
    avg = (rate_sum // rate_n) if rate_n else None
    return {"day": day, "today": today if today_n else None, "today_pcs": today_n,
            "rate_sum": rate_sum if rate_n else None, "rate_avg": avg, "rate_n": rate_n, "wait_n": wait_n,
            "red": bool(avg is not None and avg < red_rate), "red_rate": red_rate, "min_mins": min_mins}


async def _fv_char_agg(tenant: str) -> dict:
    """char_info(캐릭터 단위) → pc_id(계정 카드) 단위 합.  FarmView 전광판이 못 받던 4개
    (거래키나·각인키나·오드에너지·각성전, docs/거래키나_프롬프트.txt 2026-09-09).
    ★캐릭터 합★ 이다 — total_kina(창고)는 계정 값이 캐릭마다 중복 저장돼 있어 여기서 다루지 않는다.
    한 번에 전부 읽어 파이썬에서 묶는다(카드마다 쿼리 금지). 없으면 그 pc 는 표에 안 올라 0 이 된다."""
    out: dict = {}
    try:
        infos = await get_all_char_info()
    except Exception:
        return out
    for info in infos:
        pid_full = str(info.get("pc_id") or "")
        if not pid_full or ns_of(pid_full) != tenant:
            continue
        pid = split_ns(pid_full)[1]
        # ★은퇴·계정없음은 전광판 합계에서 뺀다(2026-09-23)★ — JS isExcludedPc 와 같은 규칙.
        #   agg 자체를 안 만든다 — char_agg.get(pid) 가 None 이 되어 _fv_pc_view 의
        #   trade_kina/odd_energy/awakening_ticket/subscribed 가 전부 0/None 으로 나간다.
        if _fv_pc_excluded(tenant, pid):
            continue
        agg = out.setdefault(pid, {"trade_kina": 0, "gakin_kina": 0, "odd_energy": 0,
                                   "awakening_ticket": 0, "chars_n": 0, "odd_den": 0,
                                   "_seen": set()})
        _collected_at = info.get("collected_at")
        _aw_best = None
        for ch in info.get("chars") or []:
            # ★「수집됨」 표식(2026-09-23 반증 #2)★ — 합이 0 인 것과 한 번도 못 읽은 것을 가른다.
            #   화면 refreshSummary 의 awakenSeen·tradeSeen 과 같은 뜻(값이 null 이 아니면 읽은 것).
            #   전광판 합계는 아무 카드도 안 읽었으면 null 로 나간다(화면 「–」·「거래키나 수집 전」).
            for _k in ("trade_kina", "gakin_kina", "odd_energy", "awakening_ticket"):
                if ch.get(_k) not in (None, ""):
                    agg["_seen"].add(_k)
            # ★칸마다 따로 감싼다★ — 한 try 로 묶으면 trade_kina 하나가 이상할 때
            #   그 캐릭의 각성전 티켓까지 통째로 빠진다(값이 조용히 낮아진다).
            for _k in ("trade_kina", "gakin_kina"):
                try:
                    agg[_k] += int(ch.get(_k) or 0)
                except Exception:
                    pass
            # ★각성전(계정 공용 9, 2026-11-16)★ 은 주간 리셋 보정을 거친다 — JS resetAwareTicket 과 같은 규칙.
            #   슬롯마다 같은 값이 오므로 합산하지 않고 이 카드의 ★가장 늦게 읽은 캐릭 값★ 한 번(_aw_best) — JS awakenByPc 와 같은 뜻.
            try:
                _aw_ts = str(ch.get("collected_at") or _collected_at or "")
                _aw_v = int(
                    # ★B-JS1 (2026-09-23)★ 캐릭 자기 수집 시각(단일수집 merge) 우선 — /characters 와 같은 규칙.
                    _fv_ticket_reset_aware(ch.get("collected_at") or _collected_at,
                                           ch.get("awakening_ticket"), _FV_AWAKEN_MAX) or 0)
                if _aw_best is None or (_aw_ts, _aw_v) > _aw_best:
                    _aw_best = (_aw_ts, _aw_v)
            except Exception:
                pass
            agg["odd_energy"] += _fv_odd_num(ch.get("odd_energy"))
            # ★구독 판정용 분모★ — 840(·800)=구독 / 560=해제. 계정 단위 속성이라 그 계정 캐릭터 중 최대값을 쓴다.
            m = _FV_ODD_FULL_RE.match(str(ch.get("odd_energy") or ""))
            if m:
                try:
                    agg["odd_den"] = max(agg["odd_den"], int(m.group(3).replace(",", "")))
                except Exception:
                    pass
            agg["chars_n"] += 1
        if _aw_best is not None:
            agg["awakening_ticket"] = max(agg["awakening_ticket"], _aw_best[1])
    # ★모름을 «미구독» 으로 읽지 않는다★ (사고 219) — 분모를 못 읽었으면 None 으로 둔다.
    #   문턱 700 은 화면 subState 의 SUB_DEN_MIN·lc/info_collector._subscribed 와 같은 값(분모 840·800 = 구독).
    for a in out.values():
        d = a.pop("odd_den", 0)
        a["subscribed"] = True if d >= _FV_SUB_DEN_MIN else (False if d else None)
    return out


FV_UNKNOWN_S = 10 ** 9   # 통합 2026-09-12 (CONTRACTS_팜뷰) — silent_s·updater.age_s 는 ★항상 정수★, 모르면 큰 수.
#   예전엔 silent_s=-1 / age_s=None 이 나갔다. 팜뷰 fvdash.group() 은 silent_s 가 ★가장 작은★ 카드를
#   대표로 고르므로 -1(모름)이 대표가 됐다. 「모름」은 「아주 오래 조용함」으로 보내야 맞다.


def _fv_int(v) -> int:
    try:
        n = int(v)
    except Exception:
        return FV_UNKNOWN_S
    return n if n >= 0 else FV_UNKNOWN_S


def _fv_maybe_raw(request: Request, body):
    """통합 2026-09-12 (CONTRACTS_대시보드 #4) — `raw`(카드 59필드·PII·응답의 절반)는 ?raw=1 일 때만.
    캐시된 본문을 고치지 않고 새 dict 를 만든다."""
    try:
        if request.query_params.get("raw") == "1":
            return body
    except Exception:
        return body
    if isinstance(body, dict):
        pcs = body.get("pcs")
        if isinstance(pcs, dict):
            return {**body, "pcs": {k: ({kk: vv for kk, vv in v.items() if kk != "raw"} if isinstance(v, dict) else v)
                                    for k, v in pcs.items()}}
        if "raw" in body:
            return {k: v for k, v in body.items() if k != "raw"}
    return body


_FV_ARG_SECRET_KEYS = ("비번", "PIN", "이메일", "휴대폰")


def _fv_public_args(command, a):
    """★B-FV6 (2026-09-23)★ FV 로 나가는 명령 args — `_public_args`(`_by`·`_note` 걷기) 뒤에
    set_info 의 kv 에서 비번·PIN·이메일·휴대폰 칸 값을 "***" 로 가린다(빈 값은 빈 값 그대로).
    ★DB 는 안 건드린다★ — set_info 재배달이 DB 행의 이메일·휴대폰 원문을 쓴다. 모양(문자열/dict)은 그대로."""
    a = _public_args(a)
    if command != "set_info":
        return a
    was_str = isinstance(a, str)
    try:
        d = json.loads(a) if was_str else a
    except Exception:
        return a
    kv = d.get("kv") if isinstance(d, dict) else None
    if not isinstance(kv, dict):
        return a
    d = {**d, "kv": {k: (("***" if v not in (None, "") else v)
                         if any(s in str(k) for s in _FV_ARG_SECRET_KEYS) else v)
                     for k, v in kv.items()}}
    return json.dumps(d, ensure_ascii=False) if was_str else d


def _fv_age_int(ts_str) -> int:
    """_age_s 를 팜뷰 계약 모양으로: 정수 초, 못 읽으면 FV_AGE_UNKNOWN_S. 음수(시계 앞섬)는 0."""
    a = _age_s(ts_str)
    if a is None:
        return FV_AGE_UNKNOWN_S
    return max(0, int(a))


def _fv_pc_view(row: dict, agg: dict = None) -> dict:
    """_build_full_state 한 줄 → FarmView 가 쓰기 좋은 모양.
    ★raw 에 원본을 통째로 실어 둔다★ — 화면에 뜨는데 여기 안 담긴 필드가 있어도
    FarmView 가 못 보는 일이 없게."""
    st = str(row.get("status") or "offline")
    dp = row.get("daily_progress") or []
    # ★대시보드와 같은 완료 규칙 (2026-09-12 전수조사 H2)★ — completed 플래그는 늙지 않아
    #   서버가 today 를 얹는다(_build_full_state). 화면 dpDone 은 `completed && today!==false`
    #   인데 여기만 completed 만 봐서 ★어제 완주가 오늘 완주로★ 읽혔다.
    if not isinstance(dp, list):
        dp = []
    done = sum(1 for d in dp if isinstance(d, dict) and d.get("completed") and d.get("today") is not False)
    return {
        "pc_id":       row.get("pc_id"),
        "online":      st != "offline",
        "status":      st,
        "last_report": row.get("_updated_at"),
        "silent_s":    _fv_int(row.get("_macro_silent_s")),   # 항상 정수(통합 2026-09-12)
        "ws_live":     row.get("_ws_live"),
        "macro_version": row.get("macro_version"),
        # ★#276 정지 슬롯 (2026-09-27, 팜뷰 합의 CONTRACTS_대시보드 §12-b)★ — 모든 카드에 ★항상★ 싣는다.
        #   banned 는 bool true 만 정지(그 카드 = 정지 슬롯) · banned_slots 는 같은 물리 PC 의 정지 계정 번호(1=본계정), 없으면 [].
        "banned":       row.get("banned") is True,
        "banned_slots": sorted({int(n) for n in (row.get("banned_slots") or [])
                                if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= MAX_ACCT}),
        "doing": {
            "status":       st,
            "switch_step":  row.get("switch_step"),
            "switch_mark":  row.get("switch_mark"),
            "map":          row.get("map"),
            "map_name":     row.get("map_name"),
            "slot":         row.get("slot"),
            "wait_slot":    row.get("wait_slot"),
            "stopped_by":   row.get("stopped_by"),
            "stopped_why":  row.get("stopped_why"),
        },
        "account": {
            "num":       row.get("acct_num"),
            "id":        row.get("acct_id"),
            "total":     row.get("acct_total"),
            "server":    row.get("acct_server"),
            "ids":       row.get("acct_ids"),
            "platforms": row.get("acct_platforms"),
            "servers":   row.get("acct_servers"),
            "names":     row.get("acct_names"),
        },
        "character": {
            "name":  row.get("character"),
            "class": row.get("class"),
            "chars": row.get("chars"),
        },
        "progress": {
            "hunt_progress": row.get("hunt_progress"),
            "efficiency":    row.get("efficiency"),
            "kina":          row.get("kina"),
            "kina_rate":     row.get("kina_rate"),
            "total_kina":    row.get("_total_kina"),
            # 창고 키나를 잰 지 몇 초인가(정수, 모름 10^9) — 팜뷰가 낡은 계정을 안 고르게(2026-09-13)
            "kina_age_s":    _fv_age_int(row.get("_char_collected_at")),
            # ★창고를 실제로 읽은 지 몇 초 (2026-09-24 팜뷰 #201 r3d)★ — 정수, 모르면 10^9. 기준은 서버가 ★새 판독으로 받아들인★
            #   마지막 kina_read_at(서버 시계로 옮긴 값, database kina_read.read_srv). kina_age_s(전체수집 시각)와 달리 merge 판독
            #   (사냥 끝 창고 읽기, 사고 569 — collected_at 을 안 바꾼다)에도 바뀐다. 재전송·옛 판독(버려진 것)·판독 시각 없는 옛 매크로
            #   보고는 안 바꾼다 — 재전송된 옛 값을 «방금 읽음» 으로 보이면 팜뷰가 반영 안 된 판매를 건너뛴다.
            "kina_read_age_s": _fv_age_int(row.get("_kina_read_at")),
            "uptime_hours":  row.get("uptime_hours"),
            "deaths_30m":    row.get("deaths_30m"),
            "abyss_kina":    row.get("abyss_kina"),
            # ★어비스 수익 숫자 칸(매크로 1.1.1004, 장부 #104)★ — 더하기만(기존 키 그대로). 옛 매크로·이상값은 null.
            #   state ok|waiting · gain 키나 · rate 시간당 키나 · since 구간 시작 epoch(바뀌면 새 측정) · mins 잰 분
            "abyss_kina_state": row.get("abyss_kina_state") if row.get("abyss_kina_state") in ("ok", "waiting") else None,
            **{f"abyss_kina_{_ak}": _abyss_int(row.get(f"abyss_kina_{_ak}")) for _ak in ("gain", "rate", "since", "mins")},
            # 캐릭터 합(char_info) — 없으면 0. 이름은 FarmView fvdash._pick 이 아는 그대로(문서 규격)
            "trade_kina":       int((agg or {}).get("trade_kina") or 0),
            "gakin_kina":       int((agg or {}).get("gakin_kina") or 0),
            "odd_energy":       int((agg or {}).get("odd_energy") or 0),
            "awakening_ticket": int((agg or {}).get("awakening_ticket") or 0),
            # 구독 여부(계정 단위) — True 구독 / False 해제 / null 모름. 오드에너지 분모로 판정
            "subscribed":       (agg or {}).get("subscribed"),
        },
        "today": {
            "slots_done":  done,
            "slots_total": len(dp),
            "slots_left":  max(0, len(dp) - done),
            "daily_progress": dp,
            "dungeon_done_at": row.get("dungeon_done_at"),
        },
        "errors": row.get("errors") or [],
        "bugs":   row.get("_bug_count"),
        "updater": {
            "state":     row.get("_updater_state"),
            "version":   row.get("_updater_version"),
            "age_s":     _fv_int(row.get("_updater_age_s")),   # 항상 정수(통합 2026-09-12)
            "view_url":  row.get("_view_url"),
        },
        "links": {"lan_url": row.get("lan_url"), "view_url": row.get("_view_url")},
        "cdp":   {"ok": row.get("cdp"), "at": row.get("cdp_at"), "tabs": row.get("cdp_tabs")},
        "wifi":  row.get("wifi"),
        "raw":   row,
    }


def _dp_done(c) -> bool:
    """화면 JS dpDone 과 같은 규칙 — 슬롯 하나가 오늘 완료인가(`completed` 이고 `today` 가 false 가 아님)."""
    return isinstance(c, dict) and bool(c.get("completed")) and c.get("today") is not False


def _dungeon_done(row, cut=None) -> bool:
    """화면 JS isDungeonDone 과 같은 규칙 — dungeon_done_at(KST 문자열)이 가장 최근 수요일 05:00 KST 이후인가."""
    t = str((row or {}).get("dungeon_done_at") or "").replace("T", " ")
    if cut is None:
        cut = _fv_last_weekly_reset_utc().astimezone(_KST_TZ).strftime("%Y-%m-%d %H:%M:%S")
    return bool(t) and t >= cut


def _fv_acct_num(r: dict) -> int:
    """화면 JS acctNumOf 와 같은 규칙 — 카드 id 접미사(b→2…) 우선, 없으면 매크로가 보고한 acct_num(양수), 아니면 1."""
    raw = split_ns(str(r.get("pc_id") or ""))[1]
    if len(raw) > 1 and raw[-1] in ACCT_SUFFIX and raw[-2].isdigit():
        return ACCT_SUFFIX.index(raw[-1]) + 2
    try:
        n = int(r.get("acct_num"))
    except Exception:
        n = 0
    return n if n > 0 else 1


def _fv_card_fresh(p: dict) -> str:
    """카드의 «이름 지도가 얼마나 새것인가» 키 — 캐릭 수집 시각, 없으면 갱신 시각(ISO 문자열 비교)."""
    return str(p.get("_char_collected_at") or p.get("_updated_at") or "")


def _fv_amap(cards: list) -> dict:
    """★2026-11-22★ 묶음의 «전 계정 지도» — ★가장 최근에 갱신된 카드의 값이 이긴다★(옛 카드 순서로 덮어쓰지 않는다).
    예전엔 카드 순서대로 update 해서, 9~10월에 멈춘 no_account 뒷카드(PC-04b·17b·20b/c·23b/c)의 낡은 acct_names 가
    활성 카드의 새 명단을 덮어썼다(PC-04 계정1 5명→4명, PC-23 5명→2명 → 분모가 6명 모자랐다)."""
    amap: dict = {}
    for p in sorted(cards, key=_fv_card_fresh):
        an = p.get("acct_names")
        if isinstance(an, dict):
            amap.update(an)
    return amap


def _fv_group_chars(cards: list) -> dict:
    """★#454 / #451 (§A12)★ 한 물리 PC(묶음)의 캐릭 수 — 화면 JS groupChars 와 ★같은 규칙★(tests/test_summary_stable.py 가 둘을 같은 입력으로 맞춘다).
    묶음 카드들의 acct_names 를 합친 «전 계정 지도»의 이름 있는 칸 수에서 정지(OUT) 슬롯(banned_slots 합집합) 계정을 뺀다.
    지도가 없을 때만 카드 daily_progress(없으면 chars) 길이를 계정번호별 최대로 더한다 — 모자랄 수 있다. → {n, accts, from_map, out, out_accts}"""
    amap = _fv_amap(cards)
    banned: set = set()
    for p in cards:
        for x in (p.get("banned_slots") or []):
            banned.add(str(x))
    n = accts = out = out_accts = 0
    for k, v in amap.items():
        cnt = sum(1 for x in (v.values() if isinstance(v, dict) else []) if str(x or "").strip())
        if cnt <= 0:
            continue
        if str(k) in banned:
            out += cnt
            out_accts += 1
            continue
        n += cnt
        accts += 1
    if n + out > 0:
        return {"n": n, "accts": accts, "from_map": True, "out": out, "out_accts": out_accts}
    seen: dict = {}
    for p in cards:
        c = len(p.get("daily_progress") or []) or len(p.get("chars") or [])
        k = _fv_acct_num(p)
        if str(k) in banned:
            out += c
            continue
        seen[k] = max(seen.get(k, 0), c)
    return {"n": sum(seen.values()), "accts": sum(1 for v in seen.values() if v > 0), "from_map": False, "out": out, "out_accts": 0}


def _fv_group_done(cards: list) -> int:
    """★2026-11-22 주인님 «완료 69 인데 세어보니 13 남았다»★ 한 물리 PC(묶음)의 «오늘 끝낸 캐릭» 수 — 분모(_fv_group_chars)와 ★같은 모집단★만 센다.
    예전엔 카드 daily_progress 의 완료 슬롯을 전부 더해서, 이름 지도(acct_names)에 없는 슬롯·정지(OUT) 계정 슬롯이 분자에만 들어가 분모를 넘었다
    (실측 PC-04 5/4 · PC-17 5/4 · PC-20 3/2 · PC-23 5/2 → 6명 과다). 지도가 있으면 «이름 있는 칸 ∧ 정지 아님» 슬롯만, 지도가 없으면(폴백) 정지만 뺀다."""
    amap = _fv_amap(cards)
    banned: set = set()
    for p in cards:
        for x in (p.get("banned_slots") or []):
            banned.add(str(x))
    from_map = _fv_group_chars(cards)["from_map"]
    done = 0
    for p in cards:
        k = str(_fv_acct_num(p))
        if k in banned:
            continue
        names = amap.get(k) if isinstance(amap.get(k), dict) else {}
        for c in (p.get("daily_progress") or []):
            if not _dp_done(c):
                continue
            if from_map and not str(names.get(str(c.get("slot"))) or "").strip():
                continue
            done += 1
    return done


async def _fv_build_snapshot(tenant: str = FV_TENANT) -> dict:
    """★대시보드가 쓰는 그 함수들★ 로만 만든다. ★tenant 매개변수화(2026-09-23)★ —
    세션 대시보드(/summary)도 이 함수로 같은 전광판 숫자를 받는다(§A12, FV_TENANT 는
    기본값일 뿐 — 다른 테넌트 세션이 자기 걸 보게)."""
    rows = await _build_full_state(tenant)
    char_agg = await _fv_char_agg(tenant)      # 캐릭터 합 4종 — 스냅샷마다 한 번
    pcs = {}
    by_status: dict = {}
    vers: dict = {}
    total_kina = 0
    total_bugs = 0
    _bug_seen: set = set()     # ★PC 단위로 한 번만★ — _bug_count 는 물리 PC 값을 계정 카드마다 복사한 것
    online = 0
    tot4 = {"trade_kina": 0, "gakin_kina": 0, "odd_energy": 0, "awakening_ticket": 0}
    sub_counts = {"sub": 0, "nosub": 0, "unknown": 0}   # ★구독 O/X 집계(2026-09-23)★ — 대시보드 dkSubCount 와 같은 값
    seen4: set = set()     # 캐릭 합 4종 중 한 카드라도 「읽은」 칸 — 없으면 합계 null(모름, 반증 #2)
    for r in rows:
        pid = str(r.get("pc_id") or "")
        if not pid:
            continue
        _agg = char_agg.get(split_ns(pid)[1])
        v = _fv_pc_view(r, _agg)
        pcs[pid] = v                                  # ★카드 자체는 은퇴·계정없음도 그대로 남는다★
        by_status[v["status"]] = by_status.get(v["status"], 0) + 1
        if v["online"]:
            online += 1
        ver = r.get("macro_version") or "?"
        vers[ver] = vers.get(ver, 0) + 1
        # ★은퇴·계정없음은 여기서부터 「합계」에서만 뺀다(2026-09-23)★ — JS isExcludedPc.
        if not _fv_pc_excluded(tenant, pid):
            for k4 in tot4:
                tot4[k4] += int(v["progress"].get(k4) or 0)
            seen4 |= (_agg or {}).get("_seen") or set()
            try:
                total_kina += int(r.get("_total_kina") or 0)
            except Exception:
                pass
            sub = v["progress"].get("subscribed")
            if sub is True:
                sub_counts["sub"] += 1
            elif sub is False:
                sub_counts["nosub"] += 1
            else:
                sub_counts["unknown"] += 1
        try:
            _bb = _base_pc(str(r.get("pc_id") or ""))
            if _bb not in _bug_seen:          # (2026-09-12 H4) 카드 72장 합산이 실제 장수의 ~3배였다
                _bug_seen.add(_bb)
                total_bugs += int(r.get("_bug_count") or 0)
        except Exception:
            pass

    # ★#454 캐릭터·완료 칸도 서버 한 곳에서(§A12)★ — 예전엔 화면이 카드 상태로 따로 세서 /summary 가 늦으면 두 계산 사이를 오갔다.
    #   모집단 = 가짜 PC 만 뺀 모든 카드(화면 summaryPcs 와 같다 — 은퇴·정지 카드도 daily_progress 가 비면 0 으로 들어간다).
    _grp: dict = {}
    chars_done = pcs_done = 0
    _dg_cut = _fv_last_weekly_reset_utc().astimezone(_KST_TZ).strftime("%Y-%m-%d %H:%M:%S")
    _dg_left: set = set()      # 일일던전 남은 «카드(계정)» — 화면 refreshSummary dungeonLeft 와 같은 규칙(no_account 제외)
    for r in rows:
        _raw = split_ns(str(r.get("pc_id") or ""))[1]
        if not _raw or _is_fake_pc(_raw):
            continue
        if (r.get("status") or "offline") != "no_account" and not _dungeon_done(r, _dg_cut):
            _dg_left.add(_raw)
        _grp.setdefault(_base_pc(_raw), []).append(r)
        _dp = r.get("daily_progress") or []
        if _dp and all(_dp_done(c) for c in _dp):
            pcs_done += 1
    char_total = chars_out = chars_map_pcs = chars_fb_pcs = 0
    for _cards in _grp.values():
        _g = _fv_group_chars(_cards)
        chars_done += _fv_group_done(_cards)
        char_total += _g["n"]
        chars_out += _g["out"]
        if _g["from_map"]:
            chars_map_pcs += 1
        elif _g["n"] > 0:
            chars_fb_pcs += 1

    # 순환 무장 — 대시보드 /rotate 와 같은 저장소를 본다
    armed = []
    try:
        for key in list(_ROT.keys()):
            t, pid = split_ns(key)
            if t == tenant:
                armed.append(pid)
    except Exception:
        pass

    # 회랑 — 대시보드 전광판이 쓰는 그 스냅샷.
    # ★낡은 판(리셋 전 스냅샷)은 remaining 을 믿으면 안 된다★ — 화면 updateCorridorTile 은
    #   stale 이면 total 을 센다(2026-08-05 사고: 리셋이 지났는데 «완료» 로 남아 29 vs 참값 102).
    #   FV 는 그 표시를 안 붙여 보내서 팜뷰가 같은 사고를 되풀이했다(2026-09-10 주인님이 잡음).
    # ★은퇴·계정없음 잔재도 뺀다(2026-09-23, 사고 「회랑 남음 31」)★ — 다시는 안 돌 PC 의
    #   옛 스냅샷이 stale·total 로 계속 쌓이던 것과 같은 자리.
    corridor = {}
    _cor_cut = _corridor_cutoff()
    try:
        for key, val in CORRIDOR_PROG.items():
            t, pid = split_ns(key)
            if t == tenant and not _fv_pc_excluded(tenant, pid):
                v = dict(val)
                v["stale"] = bool((v.get("ts") or 0) < _cor_cut)
                corridor[pid] = v
    except Exception:
        pass

    def _cor_left(c: dict) -> int:
        """화면 타일과 같은 규칙 — 낡았으면 total(아직 한 판도 안 돈 것), 신선하면 remaining."""
        try:
            if c.get("stale"):
                return int(c.get("total") or 0)
            return int(c.get("remaining") or 0)
        except Exception:
            return 0

    # ★타일 툴팁 내역도 서버가 준다(2026-09-23 반증 #4)★ — 숫자는 서버, 툴팁은 화면 계산이면
    #   둘이 다른 모집단(화면 캐시 corridorRemaining)을 세서 「남음 5 = 신선 3 + 미착수 4」 가 났다.
    corridor_detail = {"fresh_n": 0, "fresh_left": 0, "stale_n": 0, "stale_left": 0}
    for c in corridor.values():
        _side = "stale" if c.get("stale") else "fresh"
        corridor_detail[_side + "_n"] += 1
        corridor_detail[_side + "_left"] += _cor_left(c)

    notice = None
    try:
        notice = await get_setting(ns(tenant, "notice"))
    except Exception:
        pass
    # ★어비스 수익 전광판(2026-09-23 장부 #104)★ — 별도 키 totals.abyss 하나로만(기존 키는 그대로).
    _red, _minm = await _abyss_thresholds(tenant)
    try:
        abyss = _abyss_billboard(tenant, time.time(), _red, _minm)
    except Exception as e:                           # ★전광판 한 칸 때문에 스냅샷 전체(전 PC)가 500 이 되지 않게★
        print(f"[어비스] 전광판 계산 실패({e.__class__.__name__}: {e}) — today:null 로 내보낸다")
        abyss = {"day": None, "today": None, "today_pcs": 0, "rate_sum": None, "rate_avg": None, "rate_n": 0,
                 "wait_n": 0, "red": False, "red_rate": _red, "min_mins": _minm, "error": True}

    return {
        "ts": _fv_now(),
        "pcs": pcs,
        "global": {
            "tenant": tenant,
            "counts": {"total": len(pcs), "online": online,
                       "offline": len(pcs) - online, "by_status": by_status},
            "totals": {"total_kina": total_kina, "bugs": total_bugs,
                       # #454 전광판 캐릭터·완료 — 화면 groupChars/dpDone 과 같은 규칙(정지 OUT 계정 캐릭 제외)
                       "char_total": char_total, "chars_out": chars_out, "chars_map_pcs": chars_map_pcs,
                       "chars_fb_pcs": chars_fb_pcs, "chars_done": chars_done, "pcs_done": pcs_done,
                       "dungeon_left": len(_dg_left),
                       # 회랑 스냅샷이 하나도 없으면 null(모름) — 화면 폴백 「–」 와 같은 뜻(2026-09-23 전수 #8)
                       "corridor_remaining": ((corridor_detail["fresh_left"] + corridor_detail["stale_left"])
                                              if corridor else None),
                       "corridor_detail": corridor_detail,
                       # 구독 O/X/모름 (2026-09-23) — 대시보드 dkSubCount 와 같은 값(은퇴·계정없음·가짜 PC 제외)
                       "subscribed": sub_counts,
                       # 캐릭터 합 4종 (2026-09-09) — total_kina 는 위 그대로(계정 창고값).
                       # ★한 카드도 못 읽은 칸은 null(2026-09-23 반증 #2)★ — 0 은 「읽었는데 0」 만.
                       **{k4: (tot4[k4] if k4 in seen4 else None) for k4 in tot4},
                       # 어비스 수익 — {today, rate_sum, rate_avg, rate_n, wait_n, red, red_rate, min_mins, …}
                       #   today·rate_sum 이 null = 「측정 대기」(0 과 다르다)
                       "abyss": abyss},
            "versions": vers,
            "rotate_armed": sorted(armed),
            "corridor": corridor,
            "alerts": list(_FV_ALERTS)[-30:],
            "notice": notice,
            "server": {
                "boot": SERVER_BOOT_ID[:8],
                "code": SERVER_CODE_ID,
                "uptime_s": int(time.time() - SERVER_BOOT_TS),
                "disk_persisted": VOLUME_PERSISTED,
                "serving_exe": (((_version_cache.get("data") or {}).get("exe") or {}).get("version")
                                if isinstance(_version_cache.get("data"), dict) else None),
            },
        },
    }


@app.get("/api/fv/snapshot")
async def fv_snapshot(request: Request):
    bad = _fv_guard(request)
    if bad:
        return bad
    now = time.time()
    _gen = char_info_gen()               # ★조립 전★ 세대 — 조립 중에 창고키나가 바뀌면 적힌 세대가 낡아 다음 요청이 다시 만든다
    if _fv_snap["body"] is not None and _fv_snap.get("gen") == _gen and (now - _fv_snap["ts"]) < FV_SNAP_TTL:
        body = _fv_snap["body"]
        body = {**body, "cached": True,
                "cache_age_s": round(now - _fv_snap["ts"], 2)}
        return _fv_json(request, _fv_maybe_raw(request, body))
    try:
        body = await _fv_build_snapshot()
    except Exception as e:
        # ★#201 부류 (2026-09-24 아이온2 승인)★ 조립이 한 번 실패했다고 팜뷰 화면을 500 으로 비우지 않는다 — 마지막 성공본이
        #   FV_SNAP_STALE_MAX(120초) 안이면 그것을 cached:true + 진짜 나이(cache_age_s)로 준다. 넘으면 예전대로 500.
        #   ★char_info·장부가 그 사이 한 번이라도 쓰였으면(세대가 다르면) 절대 안 준다★ — 판매 차감·새 판독·장부 재적용을 건너
        #   옛 창고키나를 내지 않는다(아이온2 반증 #2). 세대는 database 가 커밋 직후 올린다(쓰기 자리 넷, 자원 쪽).
        # 나이는 ★실패한 지금★ 부터 잰다(아이온2 반증 #3) — 조립이 몇 초 걸리다 죽으면 요청 시작 시각으론 그만큼 젊게 나왔다.
        _last, _age = _fv_snap["body"], time.time() - float(_fv_snap["ts"] or 0.0)
        if _last is not None and _fv_snap.get("gen") == char_info_gen() and _age <= FV_SNAP_STALE_MAX:
            print(f"[fv] 스냅샷 조립 실패 — 마지막 성공본({_age:.0f}초 전)을 준다: {type(e).__name__}: {e}", flush=True)
            return _fv_json(request, _fv_maybe_raw(request, {**_last, "cached": True, "cache_age_s": round(_age, 2)}))
        return _fv_err(500, f"스냅샷 조립 실패: {e}")
    _fv_snap["ts"], _fv_snap["body"], _fv_snap["gen"] = now, body, _gen
    # ★B-FV1 (2026-09-23)★ 캐시 미스 갈래도 raw 를 거른다 — 예전엔 캐시 적중 갈래만
    #   _fv_maybe_raw 를 불러서 ★3초마다 한 번은★ ?raw=1 없이도 카드 59필드·PII 가 나갔다.
    return _fv_json(request, _fv_maybe_raw(request, {**body, "cached": False, "cache_age_s": 0}))


@app.get("/api/fv/events")
async def fv_events(request: Request, since: str = "", limit: str = "500"):
    """since 이후의 로그·명령·버그를 ★시간순 한 배열★ 로. next_since 를 같이 준다."""
    # ★B-FV9 (2026-09-23)★ limit 을 str 로 받는다 — int 로 선언하면 FastAPI 가 ★가드보다 먼저★
    #   422 {"detail":…} 를 내서 토큰 없이도 답하고, FV_TOKEN 미설정(404 로 숨김)이어도 API 가
    #   있다는 걸 드러냈다. 가드 뒤에서 직접 읽고 계약 모양(400)으로 답한다.
    bad = _fv_guard(request)
    if bad:
        return bad
    try:
        limit = max(1, min(int(str(limit).strip() or 500), 2000))
    except Exception:
        return _fv_err(400, "limit 이 숫자가 아닙니다")
    default_since = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime(_FV_TS_FMT)
    s_since = _fv_iso(since, default_since)
    if since and s_since == default_since and _fv_iso(since) == "":
        return _fv_err(400, "since 가 ISO8601 이 아닙니다 (예: 2026-09-08T05:00:00Z)")
    # ★B-FV2★ 위 끝(미만) — 아직 안 닫힌 초는 다음 폴링으로. ★읽기 전에★ 올려 둔다:
    #   읽는 동안 들어온 업데이터 로그가 옛 위 끝으로 판정돼 커서 뒤에 떨어지지 않게(B-FV3).
    until = (datetime.now(timezone.utc) - timedelta(seconds=FV_EVENT_SETTLE_S)).strftime(_FV_TS_FMT)
    # ★B-FV3 보강★ 커밋 중인 업데이터 줄이 있으면 그 시각 ★미만★ 까지만 — 그 줄은 다음 폴링이 준다(next_since < 그 시각).
    #   위 끝도 거기서 멈춘다: 그 사이 새로 찍히는 줄은 ≥ 위 끝 ≥ until 이라 이번 판에 안 섞인다. await 없이 한 틱에.
    if _FV_INFLIGHT:
        until = min(until, min(_FV_INFLIGHT))
    _lp = _database_mod.log_pending_min()         # ★#434★ 버퍼에 있거나 저장 중인 WS 로그 줄 — 그 시각 미만까지만
    if _lp:
        until = min(until, _lp)
    if until > _FV_HORIZON_HI[0]:
        _FV_HORIZON_HI[0] = until
    _nsp = "" if FV_TENANT == "main" else FV_TENANT   # 남의 테넌트 행이 LIMIT 을 먹지 않게 SQL 에서 거른다
    # ★B-FV5★ 출처마다 limit+1 개를 읽는다 — limit 을 ★넘는지★ 알아야 잘렸는지 말할 수 있다.
    #   예전엔 합친 길이로만 truncated 를 셌다: 로그만 딱 limit 줄이 오면 false 로 나가
    #   그 초의 나머지가 영영 안 왔다. 넘친 출처는 「마지막으로 읽은 시각」 부터 뒤가 불완전하다.
    cuts: list = []

    events: list = []
    try:
        _lrows = await _fv_logs_since(s_since, limit + 1, until=until, ns_prefix=_nsp)
        if len(_lrows) > limit:
            cuts.append(str(_lrows[-1].get("created_at") or ""))
        for r in _lrows:
            t, pid = split_ns(str(r.get("pc_id") or ""))
            if t != FV_TENANT:
                continue
            kind = "updater_log" if pid.endswith(".upd") else "log"
            events.append({"type": kind, "at": r.get("created_at"),
                           "pc": pid[:-4] if pid.endswith(".upd") else pid,
                           "level": r.get("level"), "message": r.get("message"),
                           "id": r.get("id")})
    except Exception as e:
        return _fv_err(500, f"로그 조회 실패: {e}")

    try:
        _crows = await _fv_cmds_since(s_since, limit + 1, until=until, ns_prefix=_nsp)
        if len(_crows) > limit:
            cuts.append(str(_crows[-1].get("updated_at") or _crows[-1].get("created_at") or ""))
        for c in _crows:
            t, pid = split_ns(str(c.get("pc_id") or ""))
            if t != FV_TENANT:
                continue
            events.append({"type": "command", "at": (c.get("updated_at") or c.get("created_at")),
                           "pc": pid, "command": c.get("command"),
                           "status": c.get("status"), "id": c.get("id"),
                           "args": _fv_public_args(c.get("command"), c.get("args"))})   # ★B-FV6★
    except Exception as e:
        return _fv_err(500, f"명령 이력 조회 실패: {e}")

    try:
        # ★시각은 ★파일명★ 에서 읽는다★ — _list_bug_files 는 {filename,size} 만 준다.
        #   이름이 `{pc}_{YYYYMMDD}_{HHMMSS}_...` 라 ★이름 정렬 = 시간 정렬★ 이고,
        #   mtime 은 볼륨 이전·파일 복사 때 전부 같은 시각이 되어 순서가 무너진다
        #   (_prune_bugs 가 같은 이유로 이름을 쓴다 — ★그 규칙을 그대로 따른다★).
        for b in _list_bug_files(FV_TENANT):
            fn = str(b.get("filename") or "")
            m = re.match(r"^(.+?)_(\d{8})_(\d{6})_", fn)
            if not m:
                continue
            at = f"{m.group(2)[:4]}-{m.group(2)[4:6]}-{m.group(2)[6:]}T"                  f"{m.group(3)[:2]}:{m.group(3)[2:4]}:{m.group(3)[4:]}"
            if s_since < at < until:   # ★B-FV2★ 위 끝도 로그·명령과 같게
                events.append({"type": "bug", "at": at, "pc": m.group(1),
                               "filename": fn, "size": b.get("size"),
                               "url": f"/bugs/image/{fn}"})
    except Exception as e:
        print(f"[FV] 버그 목록 실패(무시): {e}")

    events.sort(key=lambda e: (str(e.get("at") or ""), str(e.get("type"))))
    if len(events) > limit:
        cuts.append(str(events[limit - 1].get("at") or ""))
    truncated = bool(cuts)
    if truncated:
        # ★같은 초의 이벤트를 반으로 자르지 않는다 (2026-09-12 전수조사 H5)★
        #   next_since 는 초 단위이고 다음 조회는 `created_at > since` 라, 잘려나간 쪽은
        #   다음 판에도 ★영영★ 안 온다. 경계 초에 걸린 것은 통째로 다음 장으로 미룬다.
        #   ★B-FV5★ 경계 = 합친 목록의 limit 번째 · limit 을 넘긴 출처의 마지막 시각 중 ★가장 이른 것★.
        #   전부 그 한 초면(미룰 수 없으면) 그 초만 limit 개까지 준다 — 한 초에 limit 개를 넘는
        #   행은 초 단위 커서로는 못 나눈다(fix_fvdb/CONTRACT_PROPOSALS.md P1).
        _cut_at = min(cuts)
        _keep = [e for e in events if str(e.get("at") or "") < _cut_at]
        events = (_keep[:limit] if _keep
                  else [e for e in events if str(e.get("at") or "") == _cut_at][:limit])
    next_since = events[-1]["at"] if events else s_since
    return _fv_json(request, {"since": s_since, "next_since": next_since,
                              "count": len(events), "truncated": truncated,
                              "events": events})


@app.get("/api/fv/pc/{pc_id}")
async def fv_pc_detail(pc_id: str, request: Request, logs: str = "300"):
    # ★B-FV9 (2026-09-23)★ logs 는 str — int 선언이면 가드 전에 422 가 나간다(fv_events 와 같은 이유)
    bad = _fv_guard(request)
    if bad:
        return bad
    pc_id = clean_pc_id(pc_id)
    try:
        logs = max(1, min(int(str(logs).strip() or 300), 2000))
    except Exception:
        logs = 300
    rows = await _build_full_state(FV_TENANT)
    row = next((r for r in rows if str(r.get("pc_id")) == pc_id), None)
    if row is None:
        return _fv_err(404, f"카드 '{pc_id}' 가 없습니다")
    nspc = ns(FV_TENANT, pc_id)
    out = _fv_pc_view(row, (await _fv_char_agg(FV_TENANT)).get(split_ns(pc_id)[1]))   # 4종 합도 같이
    out["ts"] = _fv_now()
    try:
        out["logs"] = await get_logs(nspc, limit=logs)
    except Exception as e:
        out["logs"], out["logs_error"] = [], str(e)
    try:
        out["updater_logs"] = await get_logs(nspc + ".upd", limit=min(logs, 300))
    except Exception:
        out["updater_logs"] = []
    try:
        raw = await get_recent_commands(120, ns_prefix=("" if FV_TENANT == "main" else FV_TENANT))
        out["commands"] = [{**c, "pc_id": split_ns(c.get("pc_id") or "")[1],
                            "args": _fv_public_args(c.get("command"), c.get("args"))}   # ★B-FV6★
                           for c in raw if split_ns(c.get("pc_id") or "") == (FV_TENANT, pc_id)]
    except Exception:
        out["commands"] = []
    try:
        out["bugs"] = _list_bug_files(FV_TENANT, pc_id)
    except Exception:
        out["bugs"] = []
    try:
        out["char_info"] = await get_char_info(nspc)
    except Exception:
        out["char_info"] = None
    try:
        out["nightmare"] = await get_nightmare_progress(nspc)
    except Exception:
        out["nightmare"] = None
    try:
        out["corridor"] = CORRIDOR_PROG.get(nspc)
    except Exception:
        out["corridor"] = None
    return _fv_json(request, _fv_maybe_raw(request, out))


@app.get("/api/fv/command")
async def fv_command_list(request: Request):
    """지원 명령 목록 — ★대시보드 CMD_TRACK 을 그대로 읽어서★ 돌려준다."""
    bad = _fv_guard(request)
    if bad:
        return bad
    cmds = _fv_cmds()
    return _fv_json(request, {
        "count": len(cmds),
        "source": "대시보드 CMD_TRACK/CMD_SILENT (server/main.py 내 HTML_DASHBOARD)",
        "rotatable": list(ROT_TASKS),
        "commands": cmds,
        "note": ("pc 는 'PC-01' · ['PC-01','PC-02'] · 'all' 셋 중 하나. "
                 "'all' 은 서버가 실제 카드 목록으로 펼쳐 한 대씩 보낸다."),
    })


def _fv_kina_body(body) -> tuple:
    """kina_adjust 본문 검사 → (pc_id, delta, why, tid) 또는 (None, 오류문, None, None). bool 은 int 로 안 친다."""
    if not isinstance(body, dict):
        return None, "본문은 객체여야 합니다", None, None
    pc_id = clean_pc_id(str(body.get("pc_id") or "").strip())
    if not pc_id or pc_id in _BROADCAST_IDS:
        return None, "pc_id 필드가 필요합니다(카드 하나)", None, None
    delta = body.get("delta_kina")
    if isinstance(delta, bool) or not isinstance(delta, int):
        return None, "delta_kina 는 정수여야 합니다", None, None
    if abs(delta) > FV_KINA_DELTA_MAX:
        return None, f"delta_kina 가 너무 큽니다(상한 ±{FV_KINA_DELTA_MAX:,})", None, None
    why = body.get("why") or {}
    if not isinstance(why, dict):
        return None, "why 는 객체여야 합니다", None, None
    tid = str(why.get("tid") or "").strip()
    if not tid:
        return None, "why.tid 가 필요합니다(거래 id — 같은 tid 는 두 번 빼지 않습니다)", None, None
    # ★why.hand_at (2026-09-24 팜뷰 #201 r3e p6)★ — 게임 안 인계 시각(epoch 초, 선택). 판독이 인계 뒤면 그 판독 값에서 이 판매를
    #   다시 안 뺀다(database._kina_after_read). 모르면 안 보낸다. 모양이 틀리면(글자·bool·밀리초·음수) 400 — 조용히 버리면 두 번 빼기가
    #   조용히 돌아온다.
    if "hand_at" in why and why["hand_at"] is not None:
        _h = why["hand_at"]
        if isinstance(_h, bool) or not isinstance(_h, (int, float)) or not math.isfinite(_h) \
                or not KINA_HAND_MIN <= _h <= time.time() + 86400:
            return None, "why.hand_at 은 인계 시각(epoch 초, 숫자)이어야 합니다 — 모르면 빼고 보내십시오", None, None
    return pc_id, delta, why, tid


# ★엉뚱한 카드에서 뺀 매니아 판매 (2026-09-27 아이온2)★ — 거래 #07963787(15:23 KST, 1억9천)의 글
#   2026092707905532 는 매니아 장부상 PC-21c 계정인데 팜뷰가 PC-02b 카드로 보내 PC-02b 가 215,319,919 → 25,319,919 가 됐다.
#   (from 카드, delta, tid 에 든 거래 번호, 매니아가 적은 카드). 부팅마다 보지만 멱등 — 행이 from 에 없으면 아무것도 안 한다.
#   ★짐작 안 한다★: from 에서 그 번호·그 금액인 행이 정확히 한 줄일 때만 옮긴다.
#   ★되돌림 (아이온2 2026-09-27 GO)★ — PC-02b 는 주인님이 실제로 넘긴 계정이었다 → 같은 길로 반대 방향(PC-21c → PC-02b).
#   앞 방향 줄은 지웠다(둘 다 두면 부팅마다 왔다 갔다 한다).
KINA_MOVES_20260927 = (("PC-21c", -190_000_000, "07963787", "PC-02b"),)


async def _kina_fix_moves() -> None:
    for frm, delta, tail, to in KINA_MOVES_20260927:
        try:
            nf, nt = ns(FV_TENANT, frm), ns(FV_TENANT, to)
            tids = await find_kina_adjust_tids(nf, delta, tail)
            if len(tids) != 1:
                if tids:
                    print(f"[팜뷰] 판매 옮기기 건너뜀 — {frm} tid*{tail} 가 {len(tids)}줄(짐작 안 함): {tids}", flush=True)
                continue
            r = await move_kina_adjust(tids[0], nt, note=f"매니아 장부 계정 {to} (아이온2 2026-09-27)")
            if r.get("from") is None:
                print(f"[팜뷰] 판매 옮기기 안 함 {frm}→{to} tid {tids[0]}: {r}", flush=True)
                continue
            _t = r["tid"]
            print(f"[팜뷰] 판매 옮김 tid {_t} {frm} {r['from_before']}→{r['from_after']} · "
                  f"{to} {r['to_before']:,}→{r['to_after']:,}", flush=True)
            await insert_log(nf, "info", f"[팜뷰] 창고 키나 되돌림 {r['from_before']} → {r['from_after']} "
                                         f"(tid {_t} 는 {to} 의 판매 — 매니아 장부, 잘못 빠졌던 것)")
            await insert_log(nt, "info", f"[팜뷰] 창고 키나 {delta:+,} (tid {_t}, {frm} 에서 옮겨 옴 — 매니아 장부 계정) "
                                         f"{r['to_before']:,} → {r['to_after']:,}")
        except Exception as e:
            print(f"[팜뷰] 판매 옮기기 실패(무시) {frm}→{to}: {type(e).__name__}: {e}", flush=True)


# ★매니아 글 계정과 다른 카드 — 알리기만 한다 (2026-09-27 아이온2)★ — why.booked_pc(선택) = 매니아 장부의 그 글 계정 카드.
#   ★주인님이 팜뷰에서 고른 카드(pc_id)가 넘긴 계정의 진실★이고 글 계정은 계획일 뿐이다(#07963787: 드롭다운 기본값은 PC-10b 였는데
#   주인님이 PC-02 를 세 번 보고 PC-02b 를 골랐다). 그래서 다르면 막지 않고 pc_id 에서 빼며 그 카드 로그에 info 한 줄만.
def _fv_kina_booked(why: dict, pc_id: str) -> "str | None":
    """booked_pc 가 pc_id 와 다르면 알림 문구, 아니면 None. 차감은 막지 않는다."""
    b = why.get("booked_pc")
    if b is None or (isinstance(b, str) and not b.strip()):
        return None
    bc = clean_pc_id(b.strip()) if isinstance(b, str) else ""
    if bc and bc.lower() == pc_id.lower():
        return None
    return f"매니아 글 계정 카드는 {bc or repr(b)[:40]} 인데 주인님이 고른 {pc_id} 에서 뺍니다(고른 카드가 진실)"


@app.post("/api/fv/kina_adjust")
async def fv_kina_adjust(request: Request):
    """팜뷰 «팔린 만큼 줄인다»(주인님 2026-09-13, CONTRACTS_팜뷰): 매니아에서 팔린 만큼 창고 키나를 뺀다.
    같은 why.tid 는 dup:true 로 값 그대로. 다음 /char_info 수집이 오면 진짜 값이 덮는다(그게 «맞춰 나가기»)."""
    bad = _fv_guard(request)
    if bad:
        return bad
    try:
        body = await request.json()
    except Exception:
        return _fv_err(400, "JSON 본문이 필요합니다")
    pc_id, delta, why, tid = _fv_kina_body(body)
    if pc_id is None:
        return _fv_err(400, delta)
    nspc = ns(FV_TENANT, pc_id)
    _bk = _fv_kina_booked(why, pc_id)
    if _bk:
        try:
            await insert_log(nspc, "info", f"[팜뷰] 창고 키나 카드 다름 (tid {tid}, {delta:+,}): {_bk}")
        except Exception as e:
            print(f"[fv] kina_adjust 카드 다름 로그줄 실패 {pc_id} tid {tid}: {e}", flush=True)
    try:
        res = await adjust_char_kina(nspc, tid, delta, why)
    except (sqlite3.Error, OSError, asyncio.TimeoutError) as e:
        # ★DB·OS 오류만 (아이온2 반증 #4)★ — 코드 버그(TypeError 등)까지 503 retry 로 감싸면 팜뷰가 같은 tid 를 영원히 다시 보내며
        #   아무도 버그를 못 본다. 그런 건 예전대로 500 으로 드러나게 둔다.
        # ★#201 부류 (2026-09-24 아이온2 — 일시 실패를 확정 실패로 만들지 않는다)★ DB 가 잠깐 잠기거나(바쁨 5초 초과)
        #   네트워크 디스크가 흔들리면 예전엔 맨 500(«Internal Server Error» 글자)이었고, 팜뷰는 그 답을 «차감 대기 · 기록만
        #   남김» 빨간 칩 + 오류음으로 주인님께 올렸다(자동 재시도 없음). 커밋 뒤 연결 닫기에서 나는 예외도 있을 수 있어
        #   «안 뺐다» 고 단정하지 않는다 — ★같은 tid 로 다시 보내면 두 번 빼지 않는다(dup)★ 는 것만 확실하다.
        print(f"[fv] kina_adjust 일시 실패 {pc_id} tid {tid}: {type(e).__name__}: {e}", flush=True)
        _m = (f"일시 오류({type(e).__name__}) — 뺐는지 확인 못 했습니다. 같은 tid 로 다시 보내면 "
              f"두 번 빼지 않습니다")
        return JSONResponse({"ok": False, "error": _m, "err": _m, "code": 503, "retry": True}, status_code=503)
    if res is None:
        return _fv_err(404, f"카드 '{pc_id}' 의 창고 키나 기록(char_info)이 없습니다")
    if res.get("conflict"):
        _other = split_ns(str(res["conflict"]))[1]
        return _fv_err(409, f"tid '{tid}' 는 이미 다른 카드({_other})에서 뺐습니다 — 이 카드에선 빼지 않았습니다")
    if res.get("too_big"):
        return _fv_err(400, f"창고 키나가 상한({KINA_MAX:,})을 넘습니다 — 빼지 않았습니다")
    res["pc_id"] = pc_id
    _healed = res.pop("healed", None)
    # ★여기부터는 이미 커밋된 뒤다 (2026-09-24 #201 부류)★ — 로그줄 쓰기가 DB 바쁨으로 죽으면 예전엔 ★뺀 판매를 500 으로★
    #   답해 팜뷰가 «차감 대기» 로 주인님을 불렀다. 로그는 증거일 뿐이라 실패해도 답은 성공이다(서버 출력에 남긴다).
    if _healed:
        # ★되돌려진 채였던 카드 — 이 판매 전에 장부를 먼저 다시 적용했다(P0 v3 반증 ①)★
        try:
            await insert_log(nspc, "info",
                             f"[팜뷰] 창고 키나 되돌림 복구 {_healed['stored']:,} → {res['before']:,} "
                             f"(tid {', '.join(_healed['tids'])}) — 새 판매 전에")
        except Exception as e:
            print(f"[fv] kina_adjust 복구 로그줄 실패(차감은 됐다) {pc_id} tid {tid}: {e}", flush=True)
    if not res["dup"]:
        _fv_snap["body"] = None          # 스냅샷 캐시(3초)를 비워 다음 폴링이 새 값을 본다 — 로그줄보다 먼저(실패해도 비운다)
        # 증거는 그 PC 로그줄(A2) — 대시보드·팜뷰 events 양쪽에 보인다
        try:
            await insert_log(nspc, "info",
                             f"[팜뷰] 창고 키나 {delta:+,} ({why.get('server') or '?'} {why.get('man') or '?'}만 → "
                             f"{why.get('won') or '?'}원, tid {tid}) {res['before']:,} → {res['after']:,}")
        except Exception as e:
            print(f"[fv] kina_adjust 로그줄 실패(차감은 됐다) {pc_id} tid {tid} {res['before']:,} → {res['after']:,}: {e}",
                  flush=True)
        try:
            # char_info 프레임은 안 쏜다 — handleCharInfoMsg 가 chars 를 덮고 「정보수집 완료」 토스트를 띄운다.
            await push_state(FV_TENANT)   # 카드 재조립(보는 사람 없으면 안 만든다)
        except Exception as e:
            print(f"[fv] kina_adjust 방송 실패 {pc_id}: {e}")
    else:
        # ★dup 재전송 (2026-09-24 아이온2 반증 #1)★ — 첫 요청이 커밋 뒤 503(연결 닫기 예외)이었으면 로그줄도 캐시 비우기도
        #   안 됐다. 재전송이 dup 로 답하면서 ① 캐시를 비우고 ② 그 tid 의 로그줄이 없으면 장부 줄에서 되살린다(A2 증거).
        _fv_snap["body"] = None
        try:
            # ★판매 줄에만 있는 글자★ «원, tid X) » (아이온2 반증 #4) — 부팅·재전송 복구 줄 «(tid X)» 가 빠진 판매 줄을 가리지 않게
            if not await log_has(nspc, f"원, tid {tid}) "):
                _row = await kina_adjust_row(tid)
                if _row and _row.get("pc_id") == nspc:
                    _w = _row.get("why") or {}
                    await insert_log(nspc, "info",
                                     f"[팜뷰] 창고 키나 {int(_row['delta']):+,} ({_w.get('server') or '?'} "
                                     f"{_w.get('man') or '?'}만 → {_w.get('won') or '?'}원, tid {tid}) "
                                     f"{int(_row['before']):,} → {int(_row['after']):,} — 재전송 때 남김(첫 답이 일시 오류)")
        except Exception as e:
            print(f"[fv] kina_adjust dup 로그줄 되살리기 실패 {pc_id} tid {tid}: {e}", flush=True)
    return JSONResponse({"ok": True, **res})


# ── 팜뷰 → 텔레그램 알림 (2026-09-24 팜뷰 #201 r3d) ─────────────────────────────────────────────────────────
#   팜뷰에는 주인님께 텔레그램 한 통을 보낼 길이 없었다(/telegram/send 는 매크로 API 키 전용). 드문 알림(차감 24시간 실패
#   sold_fail 등)만 이 길로 — 같은 key 는 ★한 번★ 만 보내고(fv_notify 표, 재배포에도), 분·시간 상한을 넘으면 429 retry.
#   감사: fv_notify 표(요청 수·마지막 결과·보낸 시각, GET /api/fv/notify) + pc_id 를 주면 그 카드 로그 한 줄.
FV_NOTIFY_PER_MIN = 3                  # 텔레그램까지 간 시도(실패 포함) — 1분에 이만큼(텔레그램 두드리기 방지)
FV_NOTIFY_PER_HOUR = 20                # ★실제로 보낸★ 알림 — 1시간에 이만큼(실패는 안 센다, 아이온2 58715f9 반증 b)
FV_NOTIFY_RESERVED = 5                 # 그중 이만큼은 sold_fail: key 몫 — 다른 알림이 버그로 쏟아져도 판매 실패 알림은 나간다
FV_NOTIFY_RESERVED_PREFIX = "sold_fail:"
FV_NOTIFY_KEY_MAX = 200
FV_NOTIFY_TEXT_MAX = 1000
FV_NOTIFY_MEMO_MAX = 5000              # 보낸 key 기억 상한(오래된 것부터 잊는다 — 잊어도 장부 표가 dup 을 막는다)
_FV_NOTIFY_TRIES: list = []            # 텔레그램까지 간 시도의 time.time() (1분치)
_FV_NOTIFY_SENT_TS: list = []          # 실제로 보낸 알림의 time.time() (1시간치)
_FV_NOTIFY_INFLIGHT: set = set()       # 지금 보내는 중인 key — 같은 key 동시 요청은 409 busy
_FV_NOTIFY_SENT: dict = {}             # 보낸 것으로 아는 key → sent_at — dup 은 여기서 ★DB 없이★ 답한다(반증 c)
_FV_NOTIFY_UNRECORDED: set = set()     # 보냈는데 장부에 sent 를 못 적은 key — 다음 dup 때 다시 적어 본다(재시작 뒤 재전송 방지)


def _fv_notify_clean(v) -> str:
    """문자열로 · 짝 없는 대리 문자는 ? 로(텔레그램·sqlite 가 못 받는다)."""
    return str(v if isinstance(v, str) else "").encode("utf-8", "replace").decode("utf-8").strip()


def _fv_notify_memo(key: str, sent_at) -> None:
    _FV_NOTIFY_SENT[key] = sent_at
    while len(_FV_NOTIFY_SENT) > FV_NOTIFY_MEMO_MAX:
        _FV_NOTIFY_SENT.pop(next(iter(_FV_NOTIFY_SENT)))


def _fv_notify_limit(now: float, key: str) -> float:
    """상한에 걸리면 기다릴 초(>0), 아니면 0. 지난 시도(1분)·보냄(1시간)은 버린다.
    분 상한 = 시도(실패 포함) · 시간 상한 = 실제로 보낸 것만, sold_fail: 아닌 key 는 FV_NOTIFY_RESERVED 칸을 못 쓴다."""
    _FV_NOTIFY_TRIES[:] = [t for t in _FV_NOTIFY_TRIES if now - t < 60]
    _FV_NOTIFY_SENT_TS[:] = [t for t in _FV_NOTIFY_SENT_TS if now - t < 3600]
    if len(_FV_NOTIFY_TRIES) >= FV_NOTIFY_PER_MIN:
        return round(60 - (now - _FV_NOTIFY_TRIES[0]), 1) or 0.1
    cap = FV_NOTIFY_PER_HOUR if key.startswith(FV_NOTIFY_RESERVED_PREFIX) else FV_NOTIFY_PER_HOUR - FV_NOTIFY_RESERVED
    if len(_FV_NOTIFY_SENT_TS) >= cap:
        return round(3600 - (now - _FV_NOTIFY_SENT_TS[len(_FV_NOTIFY_SENT_TS) - cap]), 1) or 0.1
    return 0.0


async def _fv_notify_audit(key: str, pc_id, text: str, status: str, mid=None) -> bool:
    """장부 한 줄 — 실패해도 답을 막지 않는다(서버 출력에 남긴다). 적었으면 True."""
    try:
        await fv_notify_record(key, pc_id, text, status, mid)
        return True
    except Exception as e:
        print(f"[fv] notify 장부 실패 key {key} status {status}: {type(e).__name__}: {e}", flush=True)
        return False


@app.post("/api/fv/notify")
async def fv_notify(request: Request):
    """팜뷰 → 주인님 텔레그램 한 통. 본문 {key, text, pc_id?}. 같은 key 는 한 번만(dup:true). FV_API «notify»."""
    bad = _fv_guard(request)
    if bad:
        return bad
    try:
        body = await request.json()
    except Exception:
        return _fv_err(400, "JSON 본문이 필요합니다")
    if not isinstance(body, dict):
        return _fv_err(400, "본문은 객체여야 합니다")
    key = _fv_notify_clean(body.get("key"))
    text = _fv_notify_clean(body.get("text"))
    if not key or len(key) > FV_NOTIFY_KEY_MAX:
        return _fv_err(400, f"key 가 필요합니다(1~{FV_NOTIFY_KEY_MAX}자 — 같은 key 는 한 번만 보냅니다)")
    if not text:
        return _fv_err(400, "text 가 필요합니다")
    text = text[:FV_NOTIFY_TEXT_MAX]
    pc_id = clean_pc_id(_fv_notify_clean(body.get("pc_id"))) or None
    if pc_id in _BROADCAST_IDS:
        return _fv_err(400, "pc_id 는 카드 하나여야 합니다(없어도 됩니다)")
    if key in _FV_NOTIFY_SENT:
        # ★보낸 것으로 아는 key — DB 를 안 건드리고 답한다(반증 c: dup 은 상한이 없으니 DB 쓰기도 없어야 한다)★.
        #   단 장부에 sent 를 못 적은 key 면 한 번 더 적어 본다(반증 #3 — 안 적히면 재시작 뒤 다시 보낸다).
        if key in _FV_NOTIFY_UNRECORDED and await _fv_notify_audit(key, pc_id, text, "sent"):
            _FV_NOTIFY_UNRECORDED.discard(key)
        return JSONResponse({"ok": True, "key": key, "dup": True, "sent_at": _FV_NOTIFY_SENT[key]})
    try:
        _row = await fv_notify_get(key)
    except (sqlite3.Error, OSError) as e:
        _m = f"일시 오류({type(e).__name__}) — 보내지 않았습니다. 같은 key 로 다시 보내십시오"
        return JSONResponse({"ok": False, "error": _m, "err": _m, "code": 503, "retry": True}, status_code=503)
    if _row and _row.get("status") == "sent":
        # 재시작 뒤 첫 dup — 장부가 막고, 감사에 한 번 세고, 기억에 올려 다음부터는 DB 없이
        await _fv_notify_audit(key, pc_id, text, "dup")
        _fv_notify_memo(key, _row.get("sent_at"))
        return JSONResponse({"ok": True, "key": key, "dup": True, "sent_at": _row.get("sent_at")})
    if key in _FV_NOTIFY_INFLIGHT:
        _m = "같은 key 를 지금 보내는 중입니다 — 잠시 뒤 같은 key 로 다시(두 번 안 갑니다)"
        return JSONResponse({"ok": False, "error": _m, "err": _m, "code": 409, "busy": True, "retry": True}, status_code=409)
    chat = tenant_chat_id(FV_TENANT)
    if not (tg_enabled() and chat):
        await _fv_notify_audit(key, pc_id, text, "disabled")
        _m = "서버에 텔레그램이 설정돼 있지 않습니다 — 보내지 않았습니다"
        return JSONResponse({"ok": False, "error": _m, "err": _m, "code": 503, "reason": "disabled", "retry": False},
                            status_code=503)
    _now_t = time.time()
    _wait = _fv_notify_limit(_now_t, key)
    if _wait > 0:
        await _fv_notify_audit(key, pc_id, text, "limited")
        _m = (f"알림 상한(시도 1분 {FV_NOTIFY_PER_MIN}·보냄 1시간 {FV_NOTIFY_PER_HOUR}, sold_fail 몫 {FV_NOTIFY_RESERVED}) — "
              f"{_wait:.0f}초 뒤 같은 key 로 다시")
        return JSONResponse({"ok": False, "error": _m, "err": _m, "code": 429, "limited": True, "retry": True,
                             "retry_after_s": _wait}, status_code=429)
    _FV_NOTIFY_INFLIGHT.add(key)          # ★검사와 붙여서(사이에 await 없음)★ — 같은 key 동시 요청은 위 409 로
    try:
        _FV_NOTIFY_TRIES.append(_now_t)
        mid = await tg_send_text(chat, f"[팜뷰] {pc_id} | {text}" if pc_id else f"[팜뷰] {text}")
        if mid is None:
            await _fv_notify_audit(key, pc_id, text, "send_failed")
            _m = "텔레그램 전송 실패 — 같은 key 로 다시 보내십시오"
            return JSONResponse({"ok": False, "error": _m, "err": _m, "code": 502, "reason": "send_failed", "retry": True},
                                status_code=502)
        _FV_NOTIFY_SENT_TS.append(time.time())
        _fv_notify_memo(key, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"))
        if not await _fv_notify_audit(key, pc_id, text, "sent", mid):
            _FV_NOTIFY_UNRECORDED.add(key)
        if pc_id:
            try:
                _one = re.sub(r"[\r\n]+", " ", text)[:300]
                await insert_log(ns(FV_TENANT, pc_id), "info", f"[팜뷰 알림] {_one} (key {key}, 텔레그램 {mid})")
            except Exception as e:
                print(f"[fv] notify 로그줄 실패(보냈다) {pc_id} key {key}: {e}", flush=True)
        return JSONResponse({"ok": True, "key": key, "sent": True, "message_id": mid})
    finally:
        _FV_NOTIFY_INFLIGHT.discard(key)


@app.get("/api/fv/notify")
async def fv_notify_list(request: Request):
    """감사 장부 — 최근 key 들({key, pc_id, text, status, n, first_at, last_at, sent_at, message_id}), 새것부터."""
    bad = _fv_guard(request)
    if bad:
        return bad
    try:
        limit = max(1, min(200, int(request.query_params.get("limit") or 50)))
    except (TypeError, ValueError):
        return _fv_err(400, "limit 는 1~200 정수입니다")
    return JSONResponse({"ok": True, "items": await fv_notify_recent(limit)})


@app.post("/api/fv/command")
async def fv_command_send(request: Request):
    _t0 = time.monotonic()      # ★시간 상한은 요청 첫 줄부터 (반증 B5)★ — 카드 목록을 만드는 시간도 팜뷰 12초에 든다
    bad = _fv_guard(request)
    if bad:
        return bad
    try:
        body = await request.json()
    except Exception:
        return _fv_err(400, "JSON 본문이 필요합니다")
    if not isinstance(body, dict):
        return _fv_err(400, "본문은 객체여야 합니다")
    cmd = str(body.get("cmd") or "").strip()
    if not cmd:
        return _fv_err(400, "cmd 필드가 필요합니다")
    known = _fv_cmds()
    if not known:                   # ★닫힌 채로 실패★ — 명령표 파싱이 비면 전부 통과시키던 구멍(아이온2 LOW)
        return _fv_err(503, "명령표를 읽지 못했습니다 — 서버 로그 «[FV] 명령표 파싱 실패» 를 보십시오")
    if cmd not in known:
        return _fv_err(400, f"모르는 cmd '{cmd}' — GET /api/fv/command 로 목록을 보십시오")
    args = body.get("args") or {}
    if not isinstance(args, dict):
        return _fv_err(400, "args 는 객체여야 합니다")

    target = body.get("pc")
    try:      # 카드 목록 만들기도 시간 상한 안에서(반증 B5) — 넘치면 아무 PC 에도 안 보냈다고 답한다
        rows = await asyncio.wait_for(_build_full_state(FV_TENANT),
                                      timeout=max(0.05, FV_CMD_DEADLINE_S - (time.monotonic() - _t0)))
    except asyncio.TimeoutError:
        return _fv_json(request, {"ok": False, "partial": True, "timeout": True, "cmd": cmd,
                                  "targets": 0, "sent": 0, "results": [],
                                  "err": "시간초과 — 아무 PC 에도 보내지 않았습니다(다시 보내도 됩니다)",
                                  "error": "시간초과 — 아무 PC 에도 보내지 않았습니다(다시 보내도 됩니다)"})
    known_pcs = [str(r.get("pc_id")) for r in rows if r.get("pc_id")]
    confirm_fleet = body.get("confirm_fleet") is True
    if isinstance(target, str) and target.strip().lower() == "all":
        # ★통합 2026-09-12 (CONTRACTS_대시보드 #3)★ 맨몸 "all" 은 거부 — 부르는 쪽이 목록을 펼쳐 보내고
        #   confirm_fleet:true 를 같이 싣는다. A7(함대 전체 명령은 사람 몫)의 판정을 서버 한 곳에 둔다.
        if not confirm_fleet:
            return _fv_err(400, "pc:'all' 은 받지 않습니다 — PC 목록을 펼쳐 보내고 confirm_fleet:true 를 붙이십시오 (A7)")
        targets = list(known_pcs)
    elif isinstance(target, str):
        targets = [clean_pc_id(target)]
    elif isinstance(target, list):
        # ★같은 PC 는 한 번 (배포 반증 D)★ — 같은 id 7개가 함대 가드를 지나 한 PC 에 명령이 7번 갔다
        targets = list(dict.fromkeys(clean_pc_id(str(x)) for x in target if str(x).strip()))
    else:
        return _fv_err(400, "pc 는 문자열·배열·'all' 중 하나여야 합니다")
    if not targets:
        return _fv_err(400, "대상 PC 가 없습니다")
    # 요청 하나의 셈도 ★물리 PC★ (v4 반증 B3 — 창은 물리 PC 로 세는데 여기만 카드로 세면 물리 2대·카드 8장이 400 이었다)
    _phys = {_base_pc(x) for x in targets}
    if len(_phys) >= FV_FLEET_N and not confirm_fleet:
        return _fv_err(400, f"PC {len(_phys)}대는 함대 규모입니다 — confirm_fleet:true 없이는 보내지 않습니다 (A7)")
    # ★굴러가는 창 (v2 반증 1부)★ — 요청마다만 세면 7대+7대로 함대 가드를 지났다. 최근 FV_FLEET_WINDOW_S 안에 확인 없이
    #   명령을 받은 PC 에 ★새 PC 를 더해★ FV_FLEET_N 대 이상이 되면 confirm_fleet 없이는 거부한다(A7 확산).
    #   (반증 에이전트) 창에 이미 있는 PC 에 다시 보내는 것은 막지 않는다 · confirm_fleet 로 보낸 PC 는 창에 안 센다(주인님이
    #   이미 함대로 확인함 — 셌더니 뒤이은 한 대 명령이 15분 전부 400 이었다) · 정지 종류·보기 전용은 세지도 막지도 않는다.
    #   (v3 델타 반증 #1) ★물리 PC 로 센다★ — A7 의 «2대↑» 는 기계 수다. 계정 카드(PC-01b·PC-01c)는 같은 기계라 한 대
    #   (물리 3대·카드 8장이 함대로 걸렸다). ★창에 든 시각은 처음 보낸 시각★ — 다시 보낼 때마다 15분을 새로 켜면 자주 쓰는
    #   7대가 창을 영원히 붙잡아 8번째 PC 가 사실상 잠겼다.
    _nowm = time.monotonic()
    for _k in [k for k, t in _FV_FLEET_SEEN.items() if _nowm - t > FV_FLEET_WINDOW_S]:
        _FV_FLEET_SEEN.pop(_k, None)
    _known_t = {_base_pc(x) for x in targets if x in known_pcs}      # 물리 PC
    for _k in [k for k, t in _FV_FLEET_OK.items() if _nowm - t > FV_FLEET_WINDOW_S]:
        _FV_FLEET_OK.pop(_k, None)
    if confirm_fleet and cmd not in FV_FLEET_WINDOW_FREE:
        # ★확인은 그 명령에만 (v4 반증 B2)★ — 보기 전용·정지(창 면제)에 붙은 confirm_fleet 까지 «확인한 PC» 로 적으면
        #   팜뷰가 8대↑ get_logs 에 자동으로 붙인 확인 하나로 그 PC 들의 start 가 15분 동안 창을 빠져나갔다.
        for _x in _known_t:
            _FV_FLEET_OK[_x] = _nowm
    elif cmd not in FV_FLEET_WINDOW_FREE:
        _unc = _known_t - set(_FV_FLEET_OK)               # 이번 요청 중 확인 안 된 물리 PC
        _new = _unc - set(_FV_FLEET_SEEN)
        _spread = set(_FV_FLEET_SEEN) | _unc
        if _new and len(_spread) >= FV_FLEET_N:
            return _fv_err(400, f"최근 {FV_FLEET_WINDOW_S // 60}분 동안 PC {len(_spread)}대에 명령 — 함대 규모입니다, "
                                f"confirm_fleet:true 없이는 보내지 않습니다 (A7)")
        for _x in _unc:
            _FV_FLEET_SEEN.setdefault(_x, _nowm)

    results = []
    # ★시간 상한 (2026-09-23 팜뷰 반증)★ — 팜뷰는 12초에 끊는다(fvdash C["timeout"]). 여러 대를 차례로
    #   넣다 그 안에 못 끝내면 팜뷰는 본문을 못 받아 «실패» 로 보고 사람이 다시 눌렀다(이미 나간 PC 에 두 번).
    #   FV_CMD_DEADLINE_S 안에 끝난 만큼 results[] 로 돌려준다: 시작 못 한 PC = sent:false(다시 보내도 됨),
    #   시작했는데 안 끝난 PC = ok:null·unknown:true(뒤에서 끝까지 돈다 — 닿았는지 모름, 다시 누르지 말 것).
    timed_out = False
    for pid in targets:
        if pid not in known_pcs:
            results.append({"pc": pid, "ok": False, "error": "그런 카드가 없습니다"})
            continue
        left = FV_CMD_DEADLINE_S - (time.monotonic() - _t0)
        # 앞 PC 가 상한에 걸렸으면 뒤는 시작하지 않는다 — 타이머가 몇 ms 일찍 깨면 left 가 0.00x 로 남아 다음 PC 를
        #   시작했다가 곧바로 «닿았는지 모름» 이 됐다(윈도 시계 15ms 단위, test_fv_found T-4 흔들림 2026-09-23 밤)
        if left <= 0 or timed_out:
            timed_out = True
            results.append({"pc": pid, "ok": False, "sent": False,
                            "error": "시간초과 — 보내지 않았습니다(다시 보내도 됩니다)"})
            continue
        task = asyncio.ensure_future(_fv_dispatch_in_order(pid, cmd, args))
        try:
            r = await asyncio.wait_for(asyncio.shield(task), timeout=left)
            results.append({"pc": pid, **r})
        except asyncio.TimeoutError:
            timed_out = True
            task.add_done_callback(lambda t: t.cancelled() or t.exception())   # 뒤에서 끝난 예외를 삼키지 않게 회수
            results.append({"pc": pid, "ok": None, "unknown": True,
                            "error": "시간초과 — 닿았는지 모름(뒤에서 계속 넣는 중, 다시 누르지 마십시오)"})
        except Exception as e:
            results.append({"pc": pid, "ok": False, "error": str(e)})
    # ★부분 성공을 성공이라 하지 않는다 (2026-09-11 전수조사)★
    #   초판은 `ok: sent > 0` 이라 24대 중 1대만 되어도 참이었다. `ok` 만 보는
    #   호출부(운영 스크립트·자동화)는 「전 함대에 나갔다」로 읽는다.
    sent = sum(1 for r in results if r.get("ok"))
    _ok_all = sent == len(targets) and not timed_out
    # ★옛 팜뷰는 실패 토스트에 j.err 만 쓴다 (2026-09-23 배포 반증 a)★ — 없으면 «실패 —» 뒤가 비었다
    _unk = sum(1 for r in results if r.get("unknown"))
    _uns = sum(1 for r in results if r.get("sent") is False)
    if _ok_all:
        _err = ""
    elif _unk:
        _err = f"{int(FV_CMD_DEADLINE_S)}초 초과 — {_unk}대는 닿았는지 모름, 다시 누르지 마십시오 ({sent}/{len(targets)}대 확인)"
    elif _uns:
        _err = f"{int(FV_CMD_DEADLINE_S)}초 초과 — {_uns}대는 보내지 않았습니다(그 PC 만 다시 보내도 됩니다)"
    else:
        _err = f"{len(targets)}대 중 {len(targets) - sent}대 실패"
    return _fv_json(request, {"ok": _ok_all,
                              **({"err": _err} if _err else {}),
                              "partial": (0 < sent < len(targets)) or timed_out,
                              "timeout": timed_out,
                              "cmd": cmd,
                              "targets": len(targets), "sent": sent,
                              "results": results})


@app.get("/api/fv/updcmd")
async def fv_updcmd_list(request: Request, since: str = "0"):
    """업데이트/재시작 큐(2026-09-22, 팜뷰 설계 승인분) — PC당 최신 1건만 들고 있다가
    id > since 인 것만 준다. ack 전까지는 매 폴링에 계속 나온다(재전송 안전)."""
    # ★B-FV9 (2026-09-23)★ since 는 str — int 선언이면 가드 전에 422 가 나간다
    bad = _fv_guard(request)
    if bad:
        return bad
    try:
        since = int(str(since).strip() or 0)
    except Exception:
        return _fv_err(400, "since 가 숫자가 아닙니다")
    _FV_LAST_SEEN[0] = time.monotonic()
    if not _FV_REBUILT[0]:
        await _fv_rebuild_from_db()
    # ★집힌(ack 전) 항목은 since 와 무관하게 준다 (배포 반증 3차 H6)★ — 팜뷰 커서는 «ack 한 가장 큰 id» 라, 더 작은 id 의
    #   ack 가 (재배포 중) 사라지면 그 명령은 커서 아래로 숨어 영영 안 닫혔다. §4-3 «ack 전까지 매 폴링에 나온다» 그대로 —
    #   팜뷰는 같은 id 를 UPD_DONE 으로 알아보고 기억한 결과로 ack 만 다시 보낸다(다시 실행하지 않는다).
    cand = [(k, v) for k, v in FV_UPDCMD_QUEUE.items()
            if (v["id"] > since or v.get("claimed")) and split_ns(k)[0] == FV_TENANT]
    cmds = []
    _stale_at = (datetime.now(timezone.utc) - timedelta(seconds=UPDATER_COMMAND_MAX_AGE_SEC + 60)).strftime(_FV_TS_FMT)
    for k, v in cand:
        u = v.get("ucmd")
        k = v.get("nspc") or k          # 옆 칸(nspc#id)에 둔 복구 항목도 PC 키로 판정
        _was = bool(v.get("claimed"))   # 이미 한 번 준 것(다시 주는 것) — redeliver 표식
        if _was and str(v.get("at") or "") < _stale_at:
            _fv_q_drop(v)            # 안전망(반증 v2 #2) — 청소(30초)가 못 돌았어도 11분 넘은 집힘은 다시 안 준다
            continue
        if v.get("claiming"):
            continue                 # ★겹친 목록 요청 (반증 B2)★ — 다른 요청이 집는 중: 빼지도 주지도 않는다(다음 폴링에 나온다)
        if not v.get("claimed") and _updcmd_up_busy(k, _FV_ACT_CMD.get(v.get("act"), ""), u):
            continue                 # 업데이터가 같은 종류를 도는 중 — 빼지 않고 이번만 건너뛴다(H1)
        # ★한 명령은 한 길로만 (팜뷰 반증 #1)★ — 업데이터가 먼저 집었으면 팜뷰에 안 준다
        if not _updcmd_take(u, "fv", pc_key=k, command=_FV_ACT_CMD.get(v.get("act"), "")):
            _fv_q_drop(v)
            continue
        if u is not None and not v.get("claimed"):
            v["claiming"] = True
            _busy: list = []
            try:
                _claimed = await claim_updater_command_for_fv(
                    u, fv_id=v["id"], busy_ids=[x for x, o in _UPDCMD_OWNER.items() if o == "updater"], busy_out=_busy)
            except Exception as e:
                # ★반증 B4★ — 예전엔 «집은 것» 으로 두어 업데이터 큐가 10분 막혔다. 소유를 풀고 이번엔 안 준다.
                print(f"[FV] updcmd claim 실패 ucmd={u}: {e}")
                _UPDCMD_OWNER.pop(u, None)
                for mk in [mk for mk, x in _UPDCMD_FV_PC.items() if x == u]:
                    _UPDCMD_FV_PC.pop(mk, None)
                v.pop("claiming", None)
                continue
            v.pop("claiming", None)
            if _busy:
                # 업데이터가 같은 종류를 방금 받아 ack 했다(DB — 재배포 뒤에도, H5) → 집지 않고 빼지도 않는다
                if _UPDCMD_OWNER.get(u) == "fv":
                    _UPDCMD_OWNER.pop(u, None)
                for mk in [mk for mk, x in _UPDCMD_FV_PC.items() if x == u]:
                    _UPDCMD_FV_PC.pop(mk, None)
                continue
            if not _claimed:
                # 업데이터 행이 이미 acked(업데이터가 가져감)·만료·덮임·더 새 명령 대기·업데이터에 내줌 → 팜뷰도 실행하지 않는다.
                #   ★소유도 푼다 (v3 델타 반증 #4)★ — «fv» 로 남으면 그 행을 업데이터 폴링이 _updcmd_take 로 못 집어 그 PC 의
                #   업데이터 큐 머리가 만료(10분)까지 막혔다(재배포로 두 인스턴스가 겹칠 때 — 내준 행을 팜뷰가 거절하는 길).
                if _UPDCMD_OWNER.get(u) == "fv":
                    _UPDCMD_OWNER.pop(u, None)
                for mk in [mk for mk, x in _UPDCMD_FV_PC.items() if x == u]:
                    _UPDCMD_FV_PC.pop(mk, None)
                _fv_q_drop(v)
                continue
            v["claimed"] = True
        _out = {f: v[f] for f in _FV_UPDCMD_OUT}
        if not _was and not v.get("t1_logged"):
            v["t1_logged"] = True
            await _updq_log(k, "[업데이트큐] 팜뷰가 가져감 id=%s act=%s (누른 뒤 %s)"
                            % (v.get("id"), v.get("act"), _updq_age(v.get("at"))))
        if _was:
            # ★다시 주는 것 (반증 v2 #2, 더하기만)★ — 팜뷰가 이 id 를 기억(UPD_DONE)하면 결과로 ack 만, ★기억이 없으면
            #   실행하지 말 것★(재시작한 팜뷰가 이미 돈 명령을 또 돌린다) — ack {ok:false, reached:true} 로 «모름» 을 닫는다.
            _out["redeliver"] = True
        cmds.append(_out)
    cmds.sort(key=lambda c: c["id"])
    return _fv_json(request, {"cmds": cmds})


@app.post("/api/fv/updcmd/ack")
async def fv_updcmd_ack(request: Request):
    """팜뷰가 처리를 끝내면(성공이든 실패든) 큐에서 지운다. ★id 가 일치할 때만★ 지운다 —
    ack 이 오는 사이 사람이 다시 눌러 더 새 건이 들어왔으면(id 가 다름) 그건 안 건드린다."""
    bad = _fv_guard(request)
    if bad:
        return bad
    try:
        body = await request.json()
    except Exception:
        return _fv_err(400, "JSON 본문이 필요합니다")
    if not isinstance(body, dict):   # ★B-NEW2 (2026-09-23)★ [1] 같은 본문이 .get 에서 500 이었다
        return _fv_err(400, "JSON 본문이 필요합니다")
    pc = body.get("pc")
    if not pc:
        return _fv_err(400, "pc 필드가 필요합니다")
    # ★B-FV10 (2026-09-23)★ id 는 필수 · 정수로 비교 — 예전엔 id 가 없으면 ★무엇이든★ 지웠고
    #   (사람이 방금 다시 누른 새 명령까지), "7" 처럼 문자열이면 영영 안 맞았다. 계약 §4-3 은
    #   「id 가 일치할 때만」 지운다고 약속한다.
    cid = body.get("id")
    try:
        if cid is None or isinstance(cid, bool):
            raise ValueError
        cid = int(str(cid).strip())
    except Exception:
        return _fv_err(400, "id 필드(정수)가 필요합니다")
    _FV_LAST_SEEN[0] = time.monotonic()
    _FV_ACKED_RECENT.append(cid)
    nspc = ns(FV_TENANT, clean_pc_id(str(pc)))
    cur = None
    removed = False
    for _k, _v in list(FV_UPDCMD_QUEUE.items()):     # id 로 찾는다 — 옆 칸(nspc#id, 부팅 복구)도
        if _v.get("id") == cid and (_v.get("nspc") or _k) == nspc:
            cur = _v
            FV_UPDCMD_QUEUE.pop(_k, None)
            removed = True
            break
    # ★짝 업데이터 행은 팜뷰 id 로 DB 에서 찾는다 (배포 반증 2차 F1·F2)★ — 칸이 새 누름에 덮였거나 재배포로 비어도
    #   이 ack 는 제 행에 닿는다(예전엔 버려져 90초 뒤 업데이터가 한 번 더 돌렸다). 다른 테넌트 행은 안 건드린다.
    _row = None
    try:
        _row = await updater_command_for_fv_id(cid)
    except Exception as e:
        print(f"[FV] updcmd ack 짝 찾기 실패 id={cid}: {e}")
    if _row and split_ns(str(_row.get("pc_id") or ""))[0] != FV_TENANT:
        _row = None
    if _row is None and removed and cur.get("ucmd") is not None and cur.get("claimed"):
        _row = {"id": cur["ucmd"]}
    if _row is not None and _UPDCMD_OWNER.get(_row["id"]) == "updater":
        # 회수돼 업데이터가 이미 받아 간 행 — 팜뷰가 늦게 «했다» 해도 되돌릴 수 없다(두 번 실행됐을 수 있음, 로그로 남긴다)
        print(f"[FV] updcmd 늦은 ack — 업데이터가 이미 받은 명령 ucmd={_row['id']} ok={body.get('ok')} (두 번 실행됐을 수 있음)")
        removed = True
        _row = None
    if _row is not None:
        removed = True
        _u = _row["id"]
        try:
            # ★팜뷰 실패 → 업데이터 큐로 되돌린다 (2026-09-23 배포 반증 #1)★ — 팜뷰는 설정에 없는 PC·nobulk·
            #   에이전트 없는 PC 에서 늘 실패한다(ack {ok:false, why}). 예전엔 fv_failed 로 끝나 업데이트가 사라졌다.
            #   팜뷰가 `reached: true`(에이전트에 닿았다 — 다시 보내면 두 번 실행)라고 명시한 실패만 fv_failed 로 둔다.
            #   같은 종류의 더 새 명령이 이미 가는 중이면 되살리지 않고 superseded(2차 F3).
            if not body.get("ok") and _fv_not_reached(body) and await release_updater_command_from_fv(_u):
                _updcmd_release_fv(_u)
            else:     # 업데이터 행에 결과를 남긴다(/updater/commands/recent 에서 fv_done·fv_failed 로 보인다)
                await finish_updater_command_fv(_u, bool(body.get("ok")))
        except Exception as e:
            print(f"[FV] updcmd 결과 기록 실패 ucmd={_u}: {e}")
    print(f"[FV] updcmd ack pc={pc} id={cid} ok={body.get('ok')} why={body.get('why', '')}"
          f"{'' if removed else ' (이미 없음·id 불일치)'}")
    await _updq_log(nspc, "[업데이트큐] 팜뷰 ack id=%s ok=%s why=%s (누른 뒤 %s)%s"
                    % (cid, bool(body.get("ok")), str(body.get("why") or "")[:80],
                       _updq_age((cur or {}).get("at")), "" if removed else " (이미 없음·id 불일치)"))
    return _fv_json(request, {"ok": True, "removed": removed})


def _updq_age(at) -> str:
    """큐 칸 `at`(UTC «%Y-%m-%dT%H:%M:%S», 누른 시각) → «12초». 모르면 «?»."""
    try:
        t = datetime.strptime(str(at), _FV_TS_FMT).replace(tzinfo=timezone.utc)
        return "%d초" % max(0, int((datetime.now(timezone.utc) - t).total_seconds()))
    except Exception:
        return "?"


async def _updq_log(nspc: str, msg: str) -> None:
    """★#64 팜뷰 큐 왕복 실측 (2026-09-24 아이온2 결정)★ — T1(팜뷰가 가져감)·T2(팜뷰 ack) 시각은 예전엔 Railway 콘솔에만
    있었고(T2 는 행 updated_at 이 덮어 T1 이 사라짐) 사후에 못 쟀다. 그 PC 로그에 한 줄씩 — 로그 실패가 큐를 막지 않는다.
    T0 = updater_commands.created_at · T3 = 카드 updater.version 변화 · T4 = 매크로 보고 재개 는 이미 남는다."""
    try:
        await insert_log(nspc, "info", msg)
    except Exception as e:
        print(f"[FV] updcmd 로그 실패(무시) {nspc}: {e}", flush=True)


# ★OCR 라벨링 (2026-09-23 장부 #108)★ — 라우터·표·화면은 전부 ocr_label.py(머리 주석). 여기는 연결만.
import ocr_label as _ocr_label   # noqa: E402
_ocr_label.init(app, __name__)

# ★라야 라벨 (2026-10-11 주인님 «라야 학습 객관식·주관식»)★ — 라우터·표는 전부 laya_label.py(머리 주석). 계약 = FV_API.md «E. 라야 라벨».
import laya_label as _laya_label   # noqa: E402
_laya_label.init(app, __name__)

# 패킷 기록기 중계 (2026-12-02 주인님) — pkt_relay.py, 계약 CONTRACTS_대시보드.md 19.
import pkt_relay as _pkt_relay   # noqa: E402
_pkt_relay.init(app, __name__)
