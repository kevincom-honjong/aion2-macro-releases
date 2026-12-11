# -*- coding: utf-8 -*-
"""패킷 기록기 중계(store-and-forward) — 2026-12-02 주인님 «본컴은 내부망 연결 안 돼 있어, 외부망으로».

본컴의 기록기가 청크·스샷을 Railway 로 올리고(POST /pkt/up, 매크로 X-Api-Key), 개발컴이 끌어간 뒤(GET /pkt/list·get)
지운다(POST /pkt/del). 계약: updater/CONTRACTS_대시보드.md §19. 대시보드 화면·내보내기·백업에는 안 나온다.

★본문(게임 세션 자료)은 절대 로그에 안 남긴다★ — 로그는 sid·크기만.
★경로는 전부 화이트리스트 글자(A-Za-z0-9_.-)이고 점만으로 된 이름은 거절 + realpath 가 PKT_DIR 바로 아래 한 단계가 아니면 거절★
"""
import asyncio
import os
import re
import copy
import json
import sys
import threading
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

PKT_DIR = os.getenv("PKT_DIR", "/data/pkt")
BODY_MAX = 4 * 1024 * 1024
TOTAL_MAX = 500 * 1024 * 1024
KINDS = ("pcap", "mark", "shot", "log")
_SID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
SEQ_MAX = 10 ** 8 - 1
_LOCK = threading.Lock()
_MAIN_NAME = "main"
router = APIRouter()


def init(app, main_module_name: str = "main") -> None:
    global _MAIN_NAME
    _MAIN_NAME = main_module_name
    app.include_router(router)
    _load_state()
    threading.Thread(target=_flush_loop, daemon=True, name="pkt-state-flush").start()


def _m():
    return sys.modules.get(_MAIN_NAME) or __import__(_MAIN_NAME)


def _bad(msg: str, code: int = 400):
    return HTTPException(status_code=code, detail=msg)


def _sid_ok(sid) -> bool:
    return isinstance(sid, str) and bool(_SID_RE.match(sid)) and set(sid) != {"."}


def _name_ok(name) -> bool:
    return isinstance(name, str) and bool(_NAME_RE.match(name)) and set(name) != {"."}


def _seq(v) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise _bad("seq 는 정수")
    if n < 0 or n > SEQ_MAX:
        raise _bad("seq 범위 밖")
    return n


def _sid_dir(sid: str) -> str:
    if not _sid_ok(sid):
        raise _bad("sid 형식 오류")
    root = os.path.realpath(PKT_DIR)
    d = os.path.realpath(os.path.join(root, sid))
    if os.path.dirname(d) != root:                  # 루트의 바로 아래 한 단계만
        raise _bad("sid 형식 오류")
    return d


def _auth_key(request: Request):
    if not _m().check_api_key(request):
        raise HTTPException(status_code=403)


def _auth_any(request: Request):
    mm = _m()
    tenant = mm.check_api_key(request) or mm.check_session(request)
    if not tenant:
        raise HTTPException(status_code=401)
    return tenant


def _parse(fn: str):
    m = re.match(r"^(\d{8})_(pcap|mark|shot|log)_(.+)$", fn)
    return (int(m.group(1)), m.group(2), m.group(3)) if m else None


def _items(d: str):
    out = []
    try:
        names = os.listdir(d)
    except FileNotFoundError:
        return out
    for fn in names:
        p = _parse(fn)
        if not p or fn.endswith(".tmp"):
            continue
        try:
            st = os.stat(os.path.join(d, fn))
        except OSError:
            continue
        out.append({"seq": p[0], "kind": p[1], "name": p[2], "size": st.st_size, "t": int(st.st_mtime), "_fn": fn})
    out.sort(key=lambda x: x["seq"])
    return out


def _sessions():
    root = os.path.realpath(PKT_DIR)
    res = []
    try:
        subs = os.listdir(root)
    except FileNotFoundError:
        return res
    for sid in subs:
        d = os.path.join(root, sid)
        if not (_sid_ok(sid) and os.path.isdir(d)):
            continue
        its = _items(d)
        last = max([i["t"] for i in its] + [int(os.stat(d).st_mtime)])
        res.append({"sid": sid, "count": len(its), "size": sum(i["size"] for i in its), "last_t": last})
    res.sort(key=lambda s: s["last_t"])
    return res


def _evict(keep_sid: str):
    """총량 상한 — 가장 오래된 세션부터 통째로 지운다. 방금 올린(=가장 새) 세션은 절대 안 지운다. 못 줄이면 False."""
    ses = _sessions()
    total = sum(s["size"] for s in ses)
    for s in ses:                                   # last_t 오름차순
        if total <= TOTAL_MAX:
            return True
        if s["sid"] == keep_sid or s is ses[-1]:
            continue
        d = os.path.join(os.path.realpath(PKT_DIR), s["sid"])
        for fn in os.listdir(d):
            try:
                os.remove(os.path.join(d, fn))
            except OSError:
                pass
        try:
            os.rmdir(d)
        except OSError:
            pass
        total -= s["size"]
        print("[pkt] 총량 상한 — 오래된 세션 삭제 sid=%s %dB %d개" % (s["sid"], s["size"], s["count"]))
    return total <= TOTAL_MAX


def _store(sid: str, seq: int, kind: str, name: str, body: bytes):
    d = _sid_dir(sid)
    with _LOCK:
        os.makedirs(d, exist_ok=True)
        pre = "%08d_" % seq
        for fn in os.listdir(d):
            if fn.startswith(pre) and not fn.endswith(".tmp"):
                return "dup"
        fn = "%08d_%s_%s" % (seq, kind, name)
        tmp = os.path.join(d, fn + ".tmp")
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, os.path.join(d, fn))
        if not _evict(sid):
            try:
                os.remove(os.path.join(d, fn))
            except OSError:
                pass
            return "full"
    return "ok"


async def _read_capped(request: Request, cap: int = BODY_MAX) -> bytes:
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > cap:
        raise _bad("body too large", 413)
    buf, n = [], 0
    async for chunk in request.stream():
        n += len(chunk)
        if n > cap:
            raise _bad("body too large", 413)
        buf.append(chunk)
    return b"".join(buf)


@router.post("/pkt/up", include_in_schema=False)
async def pkt_up(request: Request, sid: str = "", seq: str = "", kind: str = "", name: str = ""):
    _auth_key(request)
    if not _sid_ok(sid):
        raise _bad("sid 형식 오류")
    if not _name_ok(name):
        raise _bad("name 형식 오류")
    if kind not in KINDS:
        raise _bad("kind 는 pcap|mark|shot|log")
    n = _seq(seq)
    body = await _read_capped(request)
    r = await asyncio.to_thread(_store, sid, n, kind, name, body)
    if r == "full":
        raise _bad("저장 공간 상한 — 끌어간 뒤 /pkt/del", 507)
    return JSONResponse({"ok": True, "dup": r == "dup", "sid": sid, "seq": n})


@router.get("/pkt/list", include_in_schema=False)
async def pkt_list(request: Request, sid: str = "", after: str = "-1"):
    _auth_any(request)
    if not sid:
        return JSONResponse({"items": [], "sessions": await asyncio.to_thread(_sessions)})
    d = _sid_dir(sid)
    try:
        a = int(after)
    except ValueError:
        raise _bad("after 는 정수")
    its = [{k: v for k, v in i.items() if k != "_fn"} for i in await asyncio.to_thread(_items, d) if i["seq"] > a]
    return JSONResponse({"items": its})


@router.get("/pkt/get", include_in_schema=False)
async def pkt_get(request: Request, sid: str = "", seq: str = ""):
    _auth_any(request)
    d = _sid_dir(sid)
    n = _seq(seq)
    for i in await asyncio.to_thread(_items, d):
        if i["seq"] == n:
            def _rd():
                with open(os.path.join(d, i["_fn"]), "rb") as f:
                    return f.read()
            data = await asyncio.to_thread(_rd)
            return Response(content=data, media_type="application/octet-stream",
                            headers={"Cache-Control": "no-store"})
    raise HTTPException(status_code=404)


@router.post("/pkt/del", include_in_schema=False)
async def pkt_del(request: Request, sid: str = "", upto: str = ""):
    _auth_any(request)
    d = _sid_dir(sid)
    u = _seq(upto)

    def _do():
        n = 0
        with _LOCK:
            for i in _items(d):
                if i["seq"] <= u:
                    try:
                        os.remove(os.path.join(d, i["_fn"]))
                        n += 1
                    except OSError:
                        pass
            try:
                os.rmdir(d)                         # 비면 세션 폴더도 정리(안 비었으면 그대로 실패)
            except OSError:
                pass
        return n
    return JSONResponse({"ok": True, "deleted": await asyncio.to_thread(_do)})


# ─── /pkt/state — v2 (2026-12-03 패킷 방 정본: src/pktrec/PROPOSAL_pkt_state.md 맨 위 + statev2.py) ─────────────────
#   PC 마다 «마지막 하나»(cur): {pc, seq, received_at, t, pkt_age, hb_age, state, sum, sum_at, events[…]}.
#   합치는 법 = statev2.apply 를 ★그대로★ 옮겼다(아래 Conflict·_set·_del·apply) — 바꾸려면 패킷 방 쪽 정본부터.
#   본문 `full:true` = 표 통째 교체 · `base/set/del` = base 가 서버 seq 와 같을 때만(del 먼저→set) 아니면 409 {"seq"} · `sum` = 통째 + sum_at ·
#   `ev` = 사건 뒤에 붙임(PC 마다 200개, png 는 마지막 하나만). received_at 은 서버 시계. 디스크 보존은 아래 _flush/_load_state.
STATE_MAX = 64 * 1024
STATE_PCS_MAX = 500
STATE_MERGED_MAX = 256 * 1024          # 합친 표 크기 상한(set 이 계속 얹혀 불어나는 것 방지) — 넘으면 413, 직전 값 유지
STATE_EVENTS_MAX = 200
VERSION = 2
UNK_MAX = 5 * 1024 * 1024
UNK_KEEP = 5                           # PC 마다 최근 5묶음만
UNK_PCS_MAX = 500
UNK_PREFIX = "unk_"
_STATE = {}                                           # pc → cur (위 꼴)
_READER_PC_RE = re.compile(r"^PC-\d{2}$")             # 감독 호출 기록은 실제 PC 이름만(2026-12-04 — 시험·오타 이름이 판정 목록에 남지 않게)
_READERS = {}                                         # pc → {"call_at": 마지막 GET /pkt/reader/version 서버 시각, "ver": 그때 리더가 말한 자기 버전}
_STATE_LOCK = threading.Lock()


# ── statev2.apply 이식(정본 그대로) ──────────────────────────────────────────────────────────────────────────────
class Conflict(Exception):
    """base 가 서버의 seq 와 다름 → HTTP 409."""


def _set(d, path, v):
    for k in path[:-1]:
        nxt = d.get(k)
        if not isinstance(nxt, dict):
            nxt = d[k] = {}
        d = nxt
    d[path[-1]] = v


def _del(d, path):
    chain = [d]
    for k in path[:-1]:
        d = d.get(k)
        if not isinstance(d, dict):
            return
        chain.append(d)
    d.pop(path[-1], None)
    for i in range(len(path) - 1, 0, -1):       # 비게 된 부모는 지운다(리더 쪽에서 {} 칸이 남아야 하면 set 이 뒤에 다시 만든다)
        if chain[i]:
            break
        chain[i - 1].pop(path[i - 1], None)


def apply(cur, msg, received_at, keep_events=200):
    """cur = 서버가 그 PC 에 들고 있는 것(None 이면 처음). 새 cur 를 돌려준다. base 가 안 맞으면 Conflict."""
    if msg.get("v") != VERSION:
        raise ValueError("v")
    if msg.get("full"):
        st = copy.deepcopy(msg["state"])
    else:
        if cur is None or msg.get("base") != cur.get("seq"):
            raise Conflict()
        st = copy.deepcopy(cur["state"])
        for path in msg.get("del", []):           # 지우기 먼저(빈 칸 {} 이 하위 칸으로 바뀔 때 새 값을 지우지 않게)
            _del(st, path)
        for path, v in msg.get("set", []):
            _set(st, path, v)
    out = {"pc": msg.get("pc"), "seq": msg["seq"], "received_at": received_at, "t": msg.get("t"),
           "pkt_age": msg.get("pkt_age"), "hb_age": msg.get("hb_age"), "state": st,
           "sum": (cur or {}).get("sum"), "sum_at": (cur or {}).get("sum_at"),
           "events": list((cur or {}).get("events", []))}
    if "sum" in msg:
        out["sum"], out["sum_at"] = msg["sum"], received_at
    for e in msg.get("ev", []):
        e = dict(e)
        if e.get("png"):                          # 캡차 그림은 마지막 것 하나만 들고 있는다(메모리)
            out["events"] = [{k: v for k, v in x.items() if k != "png"} for x in out["events"]]
        e["received_at"] = received_at
        out["events"].append(e)
    out["events"] = out["events"][-keep_events:]
    return out


# ─── 디스크 보존 (2026-12-03 아이온2) — 재배포로 상태가 비지 않게 /data 볼륨에 최신 상태를 적는다 ─────────────────
#   PC 마다 cur 한 덩어리를 JSON 한 파일(<PKT_DIR>_state.json = /data/pkt_state.json)에. 바뀌었을 때만 3초 간격으로 쓴다.
_DIRTY = threading.Event()
FLUSH_EVERY_S = 3.0


def _state_file() -> str:
    return PKT_DIR.rstrip("/\\") + "_state.json"


def _flush() -> bool:
    """바뀐 게 있으면 원자적으로(tmp→replace) 쓴다. 실패는 삼키고 다음 판에 다시(DIRTY 유지)."""
    if not _DIRTY.is_set():
        return True
    _DIRTY.clear()
    with _STATE_LOCK:
        snap = {pc: v for pc, v in _STATE.items()}          # cur 는 통째로 바뀌므로(새 dict) 얕은 사본이면 충분
        rdr = {pc: dict(v) for pc, v in _READERS.items()}
    try:
        path = _state_file()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"v": 2, "pcs": snap, "readers": rdr}, f, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError) as e:
        _DIRTY.set()
        print("[pkt] 상태 저장 실패(다음 판에 다시): %s" % e)
        return False


def _flush_loop():
    while True:
        time.sleep(FLUSH_EVERY_S)
        try:
            _flush()
        except Exception as e:                          # 스레드가 죽으면 보존이 조용히 멈춘다 — 삼키고 계속
            print("[pkt] flush 예외: %s" % e)


def _load_state() -> int:
    """기동 때 한 번. 파일이 없거나 깨졌거나 v2 꼴이 아니면 그 PC 는 건너뛴다(리더가 409 를 받고 full 을 보낸다)."""
    try:
        with open(_state_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("v") != 2:
            return 0
        with _STATE_LOCK:
            for pc, v in list((data.get("readers") or {}).items())[:STATE_PCS_MAX]:
                if _READER_PC_RE.match(pc) and isinstance(v, dict) and isinstance(v.get("call_at"), (int, float)) and isinstance(v.get("ver"), str):
                    _READERS[pc] = {"call_at": float(v["call_at"]), "ver": v["ver"][:40]}
        n = 0
        with _STATE_LOCK:
            for pc, v in list(data["pcs"].items())[:STATE_PCS_MAX]:
                if (_sid_ok(pc) and isinstance(v, dict) and isinstance(v.get("state"), dict) and isinstance(v.get("seq"), int)
                        and isinstance(v.get("received_at"), (int, float)) and isinstance(v.get("events"), list)):
                    _STATE[pc] = v
                    n += 1
        return n
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return 0


def _age(received_at) -> int:
    try:
        return max(0, int(time.time() - float(received_at)))
    except (TypeError, ValueError):
        return 10 ** 9                                  # 모름 = 10^9 (FV 관례)


@router.post("/pkt/state/{pc}", include_in_schema=False)
async def pkt_state_v2(request: Request, pc: str):
    _auth_key(request)
    if not _sid_ok(pc):
        raise _bad("pc 형식 오류")
    raw = await _read_capped(request, STATE_MAX)
    try:
        msg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _bad("본문이 JSON 이 아님")
    if not isinstance(msg, dict):
        raise _bad("본문은 JSON 객체")
    with _STATE_LOCK:
        cur = _STATE.get(pc)
        if cur is None and len(_STATE) >= STATE_PCS_MAX:
            raise _bad("PC 수 상한", 507)
        try:
            new = apply(cur, msg, time.time(), STATE_EVENTS_MAX)
        except Conflict:
            return JSONResponse({"seq": (cur or {}).get("seq")}, status_code=409)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            raise _bad("v2 꼴이 아님")
        new["pc"] = pc                                   # 경로가 정본(본문 pc 는 믿지 않는다)
        for e in new["events"][len(new["events"]) - min(len(msg.get("ev") or []), len(new["events"])):]:
            e["seq"] = new["seq"]                        # 이번에 붙은 사건에 seq 표(읽는 쪽이 ?since= 로 새 것만 받는다) — apply 정본은 안 건드린다
        if len(json.dumps(new["state"], ensure_ascii=False)) > STATE_MERGED_MAX:
            raise _bad("합친 표가 너무 큼", 413)
        _STATE[pc] = new
        _DIRTY.set()
    return JSONResponse({"ok": True})


@router.post("/pkt/state", include_in_schema=False)
async def pkt_state_up(request: Request, pc: str = ""):
    """v1(전체 JSON 한 장 덮어쓰기) — 옛 리더용으로만 남긴다. v2 꼴 cur 로 감싸 저장한다(seq=0, 사건 없음)."""
    _auth_key(request)
    if not _sid_ok(pc):
        raise _bad("pc 형식 오류")
    raw = await _read_capped(request, STATE_MAX)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _bad("본문이 JSON 이 아님")
    if not isinstance(obj, dict):
        raise _bad("본문은 JSON 객체")
    with _STATE_LOCK:
        if pc not in _STATE and len(_STATE) >= STATE_PCS_MAX:
            raise _bad("PC 수 상한", 507)
        _STATE[pc] = {"pc": pc, "seq": 0, "received_at": time.time(), "t": obj.get("t"), "pkt_age": obj.get("pkt_age"),
                      "hb_age": obj.get("hb_age"), "state": obj, "sum": None, "sum_at": None, "events": []}
        _DIRTY.set()
    return JSONResponse({"ok": True})


@router.get("/pkt/state", include_in_schema=False)
async def pkt_state_list(request: Request):
    _auth_any(request)
    with _STATE_LOCK:
        rows = [{"pc": k, "received_at": v["received_at"], "age_s": _age(v["received_at"]),
                 "phase": v["state"].get("phase"), "cur": v["state"].get("cur"), "char": v["state"].get("char")}
                for k, v in sorted(_STATE.items())]
    return JSONResponse({"pcs": rows})


_SLIM: dict = {}      # (pc, events모드) → {"h": 슬림 본문 해시, "seq": 그 해시를 처음 본 서버 seq} — 메모리뿐(재부팅이면 한 번 전부 준다)


def _slim_unchanged(pc: str, events: str, since_n, v: dict, st_out) -> bool:
    """슬림 본문(state·sum·마지막 사건)이 since 이후 안 바뀌었나. 해시를 처음 본 seq 가 since 이하면 안 바뀐 것."""
    import hashlib
    last = (v.get("events") or [None])[-1] if events == "last" else None
    h = hashlib.sha1(json.dumps([st_out, v.get("sum"), last], sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
    k = (pc, "last" if events == "last" else "")
    cur = _SLIM.get(k)
    if cur is None or cur["h"] != h:
        _SLIM[k] = {"h": h, "seq": v.get("seq")}
        return False
    return since_n is not None and isinstance(v.get("seq"), int) and since_n >= cur["seq"]


@router.get("/pkt/state/{pc}", include_in_schema=False)
async def pkt_state_get(request: Request, pc: str, events: str = "", since: str = "", chars: str = ""):
    """★Railway 나가는 바이트(2026-12-12)★ 기본 응답에서 사건(events, 200개 ≈ 44KB)을 뺀다.
    ?events=1 = 사건 전부 · ?events=last = 마지막 하나 · ?since=<seq> = 그 seq 보다 새 사건만(events 와 같이 쓸 때) ·
    ?since=<seq> 가 서버의 seq 와 같으면(바뀐 게 없으면) state·sum 도 빼고 {pc,seq,received_at,age_s,unchanged:true,reader} 만 준다.
    ?chars=cur = state.chars 에서 state.cur 의 항목만(cur 모르면 {}) — 이때 «바뀜» 은 슬림 본문(state·sum·마지막 사건) 해시로 가른다
    (다른 캐릭 변화·t/pkt_age/hb_age 는 안 센다 — 신선도는 received_at·age_s 가 준다)."""
    tenant = _auth_any(request)
    if not _sid_ok(pc):
        raise _bad("pc 형식 오류")
    try:
        since_n = int(since) if since != "" else None
    except ValueError:
        raise _bad("since 는 정수")
    with _STATE_LOCK:
        v = _STATE.get(pc)
        if not v:
            raise HTTPException(status_code=404)
        slim = chars == "cur"
        st_out = v.get("state")
        if slim and isinstance(st_out, dict):
            ch = st_out.get("chars")
            cur_n = st_out.get("cur")
            st_out = dict(st_out)
            st_out["chars"] = {cur_n: ch[cur_n]} if isinstance(ch, dict) and isinstance(cur_n, str) and cur_n in ch else {}
        if slim:
            unchanged = _slim_unchanged(pc, events, since_n, v, st_out)
        else:
            unchanged = since_n is not None and since_n == v.get("seq")
        keys = ("pc", "seq", "received_at") if unchanged else ("pc", "seq", "received_at", "t", "pkt_age", "hb_age", "state", "sum", "sum_at")
        out = {k: v.get(k) for k in keys}
        if slim and "state" in out:
            out["state"] = st_out
        evs = v.get("events", [])
        out["events_n"] = len(evs)
        if events in ("1", "true", "all"):
            out["events"] = [] if unchanged else [e for e in evs if since_n is None or (isinstance(e.get("seq"), int) and e["seq"] > since_n)]
        elif events == "last":
            out["events"] = evs[-1:] if not unchanged else []
    if unchanged:
        out["unchanged"] = True
    out["age_s"] = _age(out["received_at"])             # 덧붙임(정본 칸 아님) — 서버 지금 − received_at, 모름 10^9
    out["reader"] = reader_verdict(pc, await _reader_target(_m(), tenant), time.time())   # 덧붙임 — 리더 무소식 판정
    return JSONResponse(out)


# ─── /pkt/reader/version — 본컴 리더 배포 안내(2026-12-03) ──────────────────────────────────────────────────────
#   매크로·리더가 X-Api-Key 로 읽고(없으면 빈 값), 대시보드 세션으로만 바꾼다. 저장은 설정 KV `pkt_reader`(JSON).
_READER_KEY = "pkt_reader"
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")


def _reader_default() -> dict:
    return {"ver": "", "url": "", "sha256": "", "pcs": []}


async def _reader_target(mm, tenant) -> dict:
    """저장된 배포 안내(+ set_at = ver·url·sha256 이 마지막으로 바뀐 서버 시각, 없으면 None)."""
    raw = await mm.get_setting(mm.ns(tenant, _READER_KEY))
    out = _reader_default()
    out["set_at"] = None
    try:
        j = json.loads(raw) if raw else {}
        if isinstance(j, dict):
            out.update({k: j[k] for k in out if k in j})
    except ValueError:
        pass
    return out


# ─── 리더 무소식 감지 (2026-12-04 아이온2: PC-20 이 30분 넘게 조용했는데 아무도 몰랐다) ─────────────────────────────
#   리더 감독이 10분마다 GET /pkt/reader/version?pc=&ver= 를 부른다 → 서버가 «마지막 호출 시각·ver» 를 PC 별로 기억하고,
#   /pkt/state 수신 시각과 합쳐 판정한다. 임계는 아이온2 지시 그대로(상수).
STATE_STALE_S = 120         # state 가 이만큼 없으면 «자식 멈춤» 후보
SUPERVISOR_GONE_S = 300     # version 호출이 이만큼 없으면 «감독도 없음»
SWAP_FAIL_S = 300           # 목표 ver 를 바꾼 지 이만큼 지나도 리더가 그 ver 를 못 말하면 «갈아끼우기 실패»


def reader_verdict(pc: str, target: dict, now: float) -> dict:
    """한 PC 의 판정. 호출 전에 _STATE_LOCK 을 잡을 필요 없다(읽기만, dict 한 번 조회)."""
    st = _STATE.get(pc)
    rd = _READERS.get(pc)
    state_age = _age(st["received_at"]) if st else 10 ** 9
    call_age = max(0, int(now - rd["call_at"])) if rd else 10 ** 9
    alarms = []
    if state_age > STATE_STALE_S:
        alarms.append("supervisor_gone" if call_age > SUPERVISOR_GONE_S else "child_stalled")
    tv, pcs = target.get("ver") or "", target.get("pcs") or []
    swap = "na"
    if tv and (not pcs or pc in pcs):
        if rd and rd["ver"] == tv:
            swap = "ok"
        else:
            set_at = target.get("set_at")
            swap = "failed" if isinstance(set_at, (int, float)) and now - set_at > SWAP_FAIL_S else "pending"
            if swap == "failed":
                alarms.append("swap_failed")
    return {"pc": pc, "ok": not alarms, "alarms": alarms, "state_age_s": state_age, "ver_call_age_s": call_age,
            "reader_ver": rd["ver"] if rd else None, "target_ver": tv or None, "swap": swap}


@router.get("/pkt/reader/version", include_in_schema=False)
async def pkt_reader_get(request: Request, pc: str = "", ver: str = ""):
    mm = _m()
    keyed = mm.check_api_key(request)
    tenant = keyed or mm.check_session(request)
    if not tenant:
        raise HTTPException(status_code=401)
    if keyed and _READER_PC_RE.match(pc or ""):         # 감독 호출만 기록(세션으로 들여다보는 건 아님) · PC-NN 이름만
        with _STATE_LOCK:
            if pc in _READERS or len(_READERS) < STATE_PCS_MAX:
                _READERS[pc] = {"call_at": time.time(), "ver": ver[:40] if isinstance(ver, str) else ""}
                _DIRTY.set()
    t = await _reader_target(mm, tenant)
    t.pop("set_at", None)
    return JSONResponse(t)


@router.get("/pkt/reader/health", include_in_schema=False)
async def pkt_reader_health(request: Request, pc: str = ""):
    """PC 별 리더 판정. pc 를 주면 그 PC 하나, 없으면 «본 적 있는 PC + 목표 pcs» 전부. X-Api-Key 또는 세션."""
    mm = _m()
    tenant = _auth_any(request)
    target = await _reader_target(mm, tenant)
    now = time.time()
    with _STATE_LOCK:
        if pc:
            if not _sid_ok(pc):
                raise _bad("pc 형식 오류")
            names = [pc]
        else:
            names = sorted(set(_STATE) | set(_READERS) | {x for x in (target.get("pcs") or []) if _sid_ok(x)})
        rows = [reader_verdict(n, target, now) for n in names]
    return JSONResponse({"target": {k: target[k] for k in ("ver", "pcs", "set_at")}, "pcs": rows,
                         "thresholds": {"state_stale_s": STATE_STALE_S, "supervisor_gone_s": SUPERVISOR_GONE_S, "swap_fail_s": SWAP_FAIL_S}})


@router.post("/pkt/reader/version", include_in_schema=False)
async def pkt_reader_set(request: Request):
    mm = _m()
    tenant = mm._require_session(request)
    try:
        b = await request.json()
    except Exception:
        raise _bad("JSON 파싱 실패")
    if not isinstance(b, dict):
        raise _bad("본문은 JSON 객체")
    ver, url, sha, pcs = b.get("ver", ""), b.get("url", ""), b.get("sha256", ""), b.get("pcs", [])
    if not (isinstance(ver, str) and len(ver) <= 40):
        raise _bad("ver 는 40자 이하 문자열")
    if not (isinstance(url, str) and len(url) <= 300 and (url == "" or url.startswith("https://"))):
        raise _bad("url 은 https:// 로 시작(300자 이하)")
    if not (isinstance(sha, str) and (sha == "" or _HEX64.match(sha))):
        raise _bad("sha256 은 64자리 16진수")
    if url and not sha:
        raise _bad("url 을 주면 sha256 도 필요")
    if not (isinstance(pcs, list) and len(pcs) <= 100 and all(_sid_ok(x) for x in pcs)):
        raise _bad("pcs 는 PC 이름 목록(100개 이하)")
    val = {"ver": ver, "url": url, "sha256": sha.lower(), "pcs": list(pcs)}
    old = await _reader_target(mm, tenant)
    # set_at = 갈아끼우기 지시(ver·url·sha256)가 바뀐 서버 시각 — pcs 만 바꾸거나 같은 값을 다시 저장하면 그대로 둔다
    changed = any(old.get(k) != val[k] for k in ("ver", "url", "sha256"))
    set_at = time.time() if (changed or not isinstance(old.get("set_at"), (int, float))) else old["set_at"]
    await mm.set_setting(mm.ns(tenant, _READER_KEY), json.dumps({**val, "set_at": set_at}, ensure_ascii=False))
    return JSONResponse({"ok": True, **val})


# ─── /pkt/unknowns — «모르는 패킷» 하루치 묶음 (2026-12-03) ────────────────────────────────────────────────────
#   본컴 리더가 하루 한 번 올리는 묶음. PC 마다 최근 5개만(디스크 /data/pkt_unknowns/<pc>/unk_<ms>_<name>), 5MB 상한.
def _unk_root() -> str:
    return os.path.realpath(PKT_DIR.rstrip("/\\") + "_unknowns")


def _unk_dir(pc: str) -> str:
    if not _sid_ok(pc):
        raise _bad("pc 형식 오류")
    root = _unk_root()
    d = os.path.realpath(os.path.join(root, pc))
    if os.path.dirname(d) != root:
        raise _bad("pc 형식 오류")
    return d


def _unk_items(d: str):
    try:
        names = sorted(f for f in os.listdir(d) if f.startswith(UNK_PREFIX) and not f.endswith(".tmp"))
    except FileNotFoundError:
        return []
    out = []
    for fn in names:
        try:
            st = os.stat(os.path.join(d, fn))
        except OSError:
            continue
        out.append({"name": fn, "size": st.st_size, "t": int(st.st_mtime)})
    return out


def _unk_store(pc: str, name: str, body: bytes) -> str:
    d = _unk_dir(pc)
    with _LOCK:
        if not os.path.isdir(d) and len(os.listdir(_unk_root()) if os.path.isdir(_unk_root()) else []) >= UNK_PCS_MAX:
            return "full"
        os.makedirs(d, exist_ok=True)
        fn = "%s%013d_%s" % (UNK_PREFIX, int(time.time() * 1000), name)
        tmp = os.path.join(d, fn + ".tmp")
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, os.path.join(d, fn))
        for it in _unk_items(d)[:-UNK_KEEP]:
            try:
                os.remove(os.path.join(d, it["name"]))
            except OSError:
                pass
    return "ok"


@router.post("/pkt/unknowns/{pc}", include_in_schema=False)
async def pkt_unknowns_up(request: Request, pc: str, name: str = "bundle.bin"):
    _auth_key(request)
    if not _sid_ok(pc):
        raise _bad("pc 형식 오류")
    if not _name_ok(name):
        raise _bad("name 형식 오류")
    body = await _read_capped(request, UNK_MAX)
    if not body:
        raise _bad("본문 없음")
    r = await asyncio.to_thread(_unk_store, pc, name, body)
    if r == "full":
        raise _bad("PC 수 상한", 507)
    return JSONResponse({"ok": True, "size": len(body)})


@router.get("/pkt/unknowns/{pc}", include_in_schema=False)
async def pkt_unknowns_get(request: Request, pc: str, name: str = ""):
    """name 없으면 목록, 있으면 그 묶음 바이트(404)."""
    _auth_any(request)
    d = _unk_dir(pc)
    its = await asyncio.to_thread(_unk_items, d)
    if not name:
        return JSONResponse({"pc": pc, "items": its})
    if not any(i["name"] == name for i in its):
        raise HTTPException(status_code=404)

    def _rd():
        with open(os.path.join(d, name), "rb") as f:
            return f.read()
    return Response(content=await asyncio.to_thread(_rd), media_type="application/octet-stream",
                    headers={"Cache-Control": "no-store"})
