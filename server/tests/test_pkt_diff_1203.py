# -*- coding: utf-8 -*-
"""[대시보드] 2026-12-03 /pkt/state v2(패킷 방 정본) · 디스크 보존 · /pkt/unknowns · /pkt/reader/version · pkt_info_pcs.

    cd updater/server && python -X utf8 tests/test_pkt_diff_1203.py
"""
import json
import os
import random
import shutil
import sys
import tempfile
import time

from fastapi.testclient import TestClient

from _harness import main as M, ok, run_all, finish   # noqa: E402
import pkt_relay as P

MIN_CHECKS = 71
C = TestClient(M.app, raise_server_exceptions=False)
KEY = {"X-Api-Key": "testkey"}


def _post(pc, d, raw=None):
    return C.post("/pkt/state/" + pc, content=raw if raw is not None else json.dumps(d, ensure_ascii=False).encode("utf-8"), headers=KEY)


def _full(seq, st, **kw):
    return {"v": 2, "pc": "X", "seq": seq, "t": 1.5, "pkt_age": 0.1, "hb_age": 0.05, "full": True, "state": st, **kw}


def _diff(seq, base, sets=(), dels=(), **kw):
    return {"v": 2, "pc": "X", "seq": seq, "base": base, "t": 2.5, "pkt_age": 0.2, "hb_age": 0.06, "set": [list(x) for x in sets], "del": [list(x) for x in dels], **kw}


async def t_v2():
    P._STATE.clear()
    a = {"x": 1, "y": {}, "z": {"p": [1, 2], "q": {"r": "s"}}, "k.dot": {"a/b": 1}, "cur": "콩란", "phase": "world"}
    r = _post("PC-01", _full(1, a))
    ok("V2-1 full → 200 {ok:true}", r.status_code == 200 and r.json() == {"ok": True}, r.text)
    j = C.get("/pkt/state/PC-01", headers=KEY).json()
    ok("V2-2 GET: 정본 칸 {pc,seq,received_at,t,pkt_age,hb_age,state,sum,sum_at,events} · state 같음 · pc 는 경로",
       all(k in j for k in ("pc", "seq", "received_at", "t", "pkt_age", "hb_age", "state", "sum", "sum_at"))
       and j["state"] == a and j["pc"] == "PC-01" and j["seq"] == 1 and j["t"] == 1.5 and j["sum"] is None and "events" not in j and j["events_n"] == 0, str(j))
    ok("V2-3 received_at = 서버 시계 + age_s 정수(덧붙임)", abs(j["received_at"] - time.time()) < 5 and isinstance(j["age_s"], int) and 0 <= j["age_s"] <= 3, str(j))
    b = {"x": 2, "y": {"n": 1}, "z": {"p": [1, 3]}, "k.dot": {}, "new": None, "cur": "콩란", "phase": "world"}
    r = _post("PC-01", _diff(2, 1, sets=[(["x"], 2), (["y", "n"], 1), (["z", "p"], [1, 3]), (["k.dot"], {}), (["new"], None)], dels=[["z", "q"], ["k.dot", "a/b"]]))
    j = C.get("/pkt/state/PC-01", headers=KEY).json()
    ok("V2-4 diff(base 맞음) → 합쳐짐(키에 . / 있어도 안전 · del 먼저 set 다음)", r.status_code == 200 and j["state"] == b and j["seq"] == 2, str(j["state"]))
    r = _post("PC-01", _diff(3, 1, sets=[(["x"], 9)]))
    ok("V2-5 base 틀림 → 409 {seq:서버 seq} · 값 안 바뀜", r.status_code == 409 and r.json() == {"seq": 2} and C.get("/pkt/state/PC-01", headers=KEY).json()["state"]["x"] == 2, r.text)
    r = _post("PC-77", _diff(1, 0, sets=[(["x"], 1)]))
    ok("V2-6 처음 보는 PC 에 diff → 409 {seq:null} (리더가 full 을 보낸다)", r.status_code == 409 and r.json() == {"seq": None}, r.text)
    r = _post("PC-01", _diff(3, 2, sum={"hp": 5, "hp_max": 9, "enemy": "unknown"}))
    j = C.get("/pkt/state/PC-01", headers=KEY).json()
    ok("V2-7 sum 은 통째로 바뀌고 sum_at = 서버 시계 · 표는 그대로", j["sum"] == {"hp": 5, "hp_max": 9, "enemy": "unknown"} and abs(j["sum_at"] - j["received_at"]) < 0.01 and j["state"] == b, str(j))
    _post("PC-01", _diff(4, 3))                                 # 신호(공통 칸만)
    j = C.get("/pkt/state/PC-01", headers=KEY).json()
    ok("V2-8 신호(공통 칸만)도 seq 가 오르고 sum 은 유지", j["seq"] == 4 and j["sum"]["hp"] == 5, str(j["seq"]))
    ev = [{"e": "death", "t": 1.0, "deaths": 1}, {"e": "revive", "t": 2.0}]
    _post("PC-01", _diff(5, 4, ev=ev))
    j = C.get("/pkt/state/PC-01?events=1", headers=KEY).json()
    ok("V2-9 사건은 뒤에 붙고 received_at 이 더해진다", [e["e"] for e in j["events"]] == ["death", "revive"] and all("received_at" in e for e in j["events"]), str(j["events"]))
    seq = 5
    for k in range(3):
        seq += 1
        _post("PC-01", _diff(seq, seq - 1, ev=[{"e": "phase", "t": float(k), "n": n} for n in range(100)]))
    j = C.get("/pkt/state/PC-01?events=1", headers=KEY).json()
    ok("V2-10 사건은 PC 마다 최근 200개(앞에서 버림)", len(j["events"]) == 200 and j["events"][-1]["n"] == 99, str(len(j["events"])))
    seq += 1
    _post("PC-01", _diff(seq, seq - 1, ev=[{"e": "captcha_shown", "png": "A"}]))
    seq += 1
    _post("PC-01", _diff(seq, seq - 1, ev=[{"e": "captcha_shown", "png": "B"}]))
    pngs = [e.get("png") for e in C.get("/pkt/state/PC-01?events=1", headers=KEY).json()["events"] if e["e"] == "captcha_shown"]
    ok("V2-11 png 는 마지막 captcha_shown 하나에만 남는다", pngs == [None, "B"], str(pngs))
    ok("V2-12 키 없음·틀림 403 · GET 키/세션 없음 401",
       [C.post("/pkt/state/PC-01", content=b"{}").status_code, C.post("/pkt/state/PC-01", content=b"{}", headers={"X-Api-Key": "no"}).status_code,
        C.get("/pkt/state/PC-01").status_code, C.get("/pkt/state").status_code] == [403, 403, 401, 401], "")
    ok("V2-13 64KB 초과 413 · 없는 PC GET 404 · 정확히 64KB 이하 통과",
       _post("PC-01", None, raw=json.dumps({"a": "x" * P.STATE_MAX}).encode()).status_code == 413
       and C.get("/pkt/state/PC-99", headers=KEY).status_code == 404
       and _post("PC-03", _full(1, {"a": "x" * 60000})).status_code == 200, "")
    codes = [_post("%2E%2E", {}).status_code, _post("PC-01", None, raw=b"zz").status_code, _post("PC-01", None, raw=b"[1]").status_code,
             _post("PC-01", {"v": 1, "seq": 1, "full": True, "state": {}}).status_code, _post("PC-01", {"v": 2, "full": True, "state": {}}).status_code,
             _post("PC-01", {"v": 2, "seq": 1, "full": True}).status_code, _post("PC-01", {"v": 2, "seq": 9, "base": 5, "set": [["a"]]}).status_code]
    ok("V2-14 pc 형식·JSON 아님·객체 아님·v 틀림·seq/state 빠짐·set 꼴 틀림 = 400 (409 인 base 불일치는 제외)", codes[:6] == [400] * 6 and codes[6] in (400, 409), str(codes))
    old = P.STATE_MERGED_MAX
    P.STATE_MERGED_MAX = 300
    try:
        c1 = _post("PC-04", _full(1, {"a": "x" * 100})).status_code
        c2 = _post("PC-04", _diff(2, 1, sets=[(["b"], "y" * 400)])).status_code
    finally:
        P.STATE_MERGED_MAX = old
    ok("V2-15 합친 표 크기 상한 초과 413 · 직전 값 유지", (c1, c2) == (200, 413) and C.get("/pkt/state/PC-04", headers=KEY).json()["seq"] == 1, f"{c1} {c2}")
    rows = C.get("/pkt/state", headers=KEY).json()["pcs"]
    r1 = [r for r in rows if r["pc"] == "PC-01"][0]
    ok("V2-16 목록: {pc,received_at,phase,cur} + age_s", r1["phase"] == "world" and r1["cur"] == "콩란" and isinstance(r1["age_s"], int) and "received_at" in r1, str(r1))
    ok("V2-17 age_s 모름 = 10^9", P._age(None) == 10 ** 9 and P._age("x") == 10 ** 9, "")
    ok("V2-18 openapi 에 /pkt 없음", not any("/pkt" in p for p in M.app.openapi().get("paths", {})), "")


async def t_slim():
    """2026-12-12 Railway 나가는 바이트 — 기본 응답에서 사건을 뺀다 · ?events= · ?since= · seq 표."""
    P._STATE.clear()
    _post("PC-30", _full(1, {"cur": "a", "chars": {"a": {"kina": {"bag": 1}}}}, ev=[{"e": "death", "t": 1.0}]))
    _post("PC-30", _diff(2, 1, ev=[{"e": "revive", "t": 2.0}, {"e": "phase", "t": 3.0}]))
    _post("PC-30", _diff(3, 2))
    d = C.get("/pkt/state/PC-30", headers=KEY).json()
    ok("SL-1 기본 응답: events 없음 · events_n 만 · state/sum 은 그대로", "events" not in d and d["events_n"] == 3 and d["state"]["cur"] == "a" and d["seq"] == 3, str(list(d)))
    full = C.get("/pkt/state/PC-30?events=1", headers=KEY).json()
    ok("SL-2 ?events=1 = 사건 전부 · 사건마다 seq(붙은 요청의 seq)", [(e["e"], e["seq"]) for e in full["events"]] == [("death", 1), ("revive", 2), ("phase", 2)], str(full["events"]))
    ok("SL-3 ?events=1&since=1 = seq>1 인 새 사건만 · since=2 는 없음", [e["e"] for e in C.get("/pkt/state/PC-30?events=1&since=1", headers=KEY).json()["events"]] == ["revive", "phase"]
       and C.get("/pkt/state/PC-30?events=1&since=2", headers=KEY).json()["events"] == [], "")
    ok("SL-4 ?events=last = 마지막 하나", [e["e"] for e in C.get("/pkt/state/PC-30?events=last", headers=KEY).json()["events"]] == ["phase"], "")
    u = C.get("/pkt/state/PC-30?since=3", headers=KEY).json()
    ok("SL-5 ?since=<서버 seq> = 바뀐 게 없으면 슬림(state·sum 없음, unchanged, received_at·age_s·reader 는 있음)",
       u.get("unchanged") is True and "state" not in u and "sum" not in u and u["seq"] == 3 and "received_at" in u and isinstance(u["age_s"], int) and "reader" in u, str(u))
    ok("SL-6 since 가 서버 seq 와 다르면 전부(state 포함) · since 가 정수가 아니면 400",
       "state" in C.get("/pkt/state/PC-30?since=2", headers=KEY).json() and C.get("/pkt/state/PC-30?since=zz", headers=KEY).status_code == 400, "")
    big = C.get("/pkt/state/PC-30?events=1", headers=KEY).content
    base = C.get("/pkt/state/PC-30", headers=KEY).content
    for k in range(4):
        _post("PC-30", _diff(4 + k, 3 + k, ev=[{"e": "phase", "t": float(i), "pad": "x" * 200} for i in range(50)]))
    a = len(C.get("/pkt/state/PC-30", headers=KEY).content)
    b = len(C.get("/pkt/state/PC-30?events=1", headers=KEY).content)
    ok("SL-7 사건 200개일 때 기본 %dB vs ?events=1 %dB (≥ 5배 차이)" % (a, b), b > a * 5, "")
    ok("SL-8 v1(옛 리더)로 올린 PC 도 기본 응답이 깨지지 않는다", _v1("PC-31") and C.get("/pkt/state/PC-31", headers=KEY).status_code == 200 and C.get("/pkt/state/PC-31?since=0", headers=KEY).json().get("unchanged") is True, "")


def _v1(pc):
    return C.post("/pkt/state?pc=" + pc, content=json.dumps({"phase": "world"}).encode(), headers=KEY).status_code == 200


async def t_chars_cur():
    """2026-12-12 ?chars=cur — 현재 캐릭 항목만 · 슬림 본문 기준 unchanged."""
    P._STATE.clear(); P._SLIM.clear()
    _post("PC-32", _full(1, {"cur": "a", "chars": {"a": {"kina": {"bag": 1}}, "b": {"kina": {"bag": 2}}, "c": {"x": 1}}, "phase": "world"}))
    u = "/pkt/state/PC-32?chars=cur&events=last"
    d = C.get(u, headers=KEY).json()
    ok("CC-1 chars=cur: chars 에 cur 항목만 · 나머지(phase·cur)는 그대로", list(d["state"]["chars"]) == ["a"] and d["state"]["phase"] == "world" and d["state"]["cur"] == "a", str(d["state"]))
    ok("CC-2 chars 없이는 전부 그대로", list(C.get("/pkt/state/PC-32", headers=KEY).json()["state"]["chars"]) == ["a", "b", "c"], "")
    d = C.get(u + "&since=1", headers=KEY).json()
    ok("CC-3 첫 관측 직후 since=seq → unchanged(슬림)", d.get("unchanged") is True and "state" not in d, str(d)[:200])
    _post("PC-32", _diff(2, 1, sets=[(["chars","b","kina","bag"], 99)]))
    d = C.get(u + "&since=1", headers=KEY).json()
    ok("CC-4 다른 캐릭(b)만 바뀌면 seq 는 올랐어도 unchanged", d.get("unchanged") is True and d["seq"] == 2, str(d)[:200])
    _post("PC-32", _diff(3, 2, sets=[(["chars","a","kina","bag"], 7)]))
    d = C.get(u + "&since=2", headers=KEY).json()
    ok("CC-5 현재 캐릭(a)이 바뀌면 전부 + 새 값", "unchanged" not in d and d["state"]["chars"]["a"]["kina"]["bag"] == 7, str(d)[:200])
    d = C.get(u + "&since=3", headers=KEY).json()
    ok("CC-6 그 뒤 다시 since=3 → unchanged", d.get("unchanged") is True, "")
    _post("PC-32", _diff(4, 3, sets=[(["cur"], "zz")]))
    d = C.get(u, headers=KEY).json()
    ok("CC-7 cur 가 chars 에 없으면 chars={}", d["state"]["chars"] == {} and d["state"]["cur"] == "zz", str(d["state"]))
    _post("PC-32", _diff(5, 4, ev=[{"e": "death", "t": 1.0}]))
    d = C.get(u + "&since=4", headers=KEY).json()
    ok("CC-8 events=last 일 때 새 사건이 오면 바뀐 것", "unchanged" not in d and d["events"][-1]["e"] == "death", str(d)[:200])


async def t_equiv():
    """서버 이식본 apply 가 패킷 방 정본 statev2.apply 와 같은 결과를 내는가 — 정본이 보이면 무작위 열 번 대조."""
    d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "pktrec")
    d = os.path.normpath(d)
    if not os.path.isdir(d):
        d = r"C:\Users\USER\Desktop\src\pktrec"
    if not os.path.isfile(os.path.join(d, "statev2.py")):
        ok("EQ-0 정본 statev2.py 가 없어 대조 생략(환경)", True, d)
        ok("EQ-1 (생략)", True, "")
        return
    sys.path.insert(0, d)
    try:
        import statev2 as S
    finally:
        sys.path.remove(d)
    rnd = random.Random(7)

    def rtree(depth=0):
        return {rnd.choice(["a", "b.c", "d/e", "한글", "z"]): (rtree(depth + 1) if depth < 2 and rnd.random() < .5 else rnd.choice([1, "s", None, [1, 2], {}, True]))
                for _ in range(rnd.randint(0, 4))}
    bad = 0
    for _ in range(10):
        a, b = rtree(), rtree()
        c1 = S.apply(None, {"v": 2, "pc": "X", "seq": 1, "full": True, "state": a}, 5.0)
        c2 = P.apply(None, {"v": 2, "pc": "X", "seq": 1, "full": True, "state": a}, 5.0)
        sets, dels = S.diff(S.flatten(a), S.flatten(b))
        m = {"v": 2, "pc": "X", "seq": 2, "base": 1, "set": sets, "del": dels, "sum": {"hp": 1}, "ev": [{"e": "x", "png": "P"}]}
        c1 = S.apply(c1, m, 6.0)
        c2 = P.apply(c2, m, 6.0)
        bad += (c1 != c2) or (c2["state"] != b)
    ok("EQ-1 서버 apply == 패킷 방 statev2.apply (무작위 10회 · 결과가 목표 표와도 같음)", bad == 0, "달랐던 판 %d" % bad)


async def t_persist():
    old = P.PKT_DIR
    P.PKT_DIR = tempfile.mkdtemp(prefix="pkt_st_")
    try:
        P._STATE.clear()
        _post("PC-07", _full(1, {"cur": "월화", "chars": {"월화": {"level": 60}}}, ev=[{"e": "death", "t": 1.0}]))
        _post("PC-07", _diff(2, 1, sets=[(["chars", "월화", "level"], 61)], sum={"hp": 3}))
        ok("PE-1 바뀌면 DIRTY → _flush 가 파일을 쓴다", P._DIRTY.is_set() and P._flush() and os.path.isfile(P._state_file()) and not P._DIRTY.is_set(), "")
        before = C.get("/pkt/state/PC-07?events=1", headers=KEY).json()
        P._STATE.clear()                                    # 재배포 = 메모리가 빈다
        ok("PE-2 재기동 가정: 비었다가 _load_state 로 복원", C.get("/pkt/state/PC-07", headers=KEY).status_code == 404 and P._load_state() == 1, "")
        after = C.get("/pkt/state/PC-07?events=1", headers=KEY).json()
        ok("PE-3 seq·state·sum·events·received_at 이 그대로 복원", {k: after[k] for k in before if k != "age_s"} == {k: before[k] for k in before if k != "age_s"}
           and after["state"]["chars"]["월화"]["level"] == 61, str(after))
        r = _post("PC-07", _diff(3, 2, sets=[(["cur"], "별")]))
        ok("PE-4 복원 뒤 base=seq 로 이어 합쳐진다(리더가 409 없이 계속)", r.status_code == 200 and C.get("/pkt/state/PC-07", headers=KEY).json()["state"]["cur"] == "별", r.text)
        open(P._state_file(), "w").write("{깨진")
        P._STATE.clear()
        ok("PE-5 깨진 파일은 빈 채로 시작(예외 없음)", P._load_state() == 0 and not P._STATE, "")
        open(P._state_file(), "w").write(json.dumps({"v": 1, "pcs": {"PC-01": {"state": {}}}}))
        ok("PE-5b 옛 꼴(v!=2) 파일도 무시", P._load_state() == 0 and not P._STATE, "")
        P._DIRTY.set()
        P.PKT_DIR = os.path.join(P.PKT_DIR, "nope", "x")     # 쓸 수 없는 위치
        ok("PE-6 저장 실패는 삼키고 DIRTY 유지(다음 판에 재시도)", P._flush() is False and P._DIRTY.is_set(), "")
    finally:
        P._DIRTY.clear()
        shutil.rmtree(P.PKT_DIR, ignore_errors=True)
        P.PKT_DIR = old


async def t_health():
    """2026-12-04 리더 무소식 감지 — 감독 호출 기록 · 판정 세 가지 · 갈아끼우기 실패."""
    P._STATE.clear()
    P._READERS.clear()
    c = TestClient(M.app, raise_server_exceptions=False, cookies={"session": M.new_session("main")})
    now = time.time()
    # 판정 함수(시계 주입)
    P._STATE["PC-A"] = {"received_at": now - 60, "state": {}}
    P._READERS["PC-A"] = {"call_at": now - 100, "ver": "2.0"}
    v = P.reader_verdict("PC-A", {"ver": "", "pcs": [], "set_at": None}, now)
    ok("HL-1 state 1분·호출 100초 = 정상(alarms 없음)", v["ok"] and v["alarms"] == [] and v["state_age_s"] == 60 and v["ver_call_age_s"] == 100 and v["swap"] == "na", str(v))
    P._STATE["PC-B"] = {"received_at": now - 121, "state": {}}
    P._READERS["PC-B"] = {"call_at": now - 200, "ver": "2.0"}
    v = P.reader_verdict("PC-B", {"ver": "", "pcs": []}, now)
    ok("HL-2 호출은 오는데 state 2분+ 없음 = child_stalled(감독 살아있고 자식 멈춤)", v["alarms"] == ["child_stalled"] and not v["ok"], str(v))
    P._STATE["PC-C"] = {"received_at": now - 2000, "state": {}}
    P._READERS["PC-C"] = {"call_at": now - 301, "ver": "2.0"}
    v = P.reader_verdict("PC-C", {"ver": "", "pcs": []}, now)
    ok("HL-3 version 호출도 5분+ 없음 = supervisor_gone", v["alarms"] == ["supervisor_gone"], str(v))
    v = P.reader_verdict("PC-NEW", {"ver": "", "pcs": []}, now)
    ok("HL-4 한 번도 못 본 PC = supervisor_gone · 나이는 10^9", v["alarms"] == ["supervisor_gone"] and v["state_age_s"] == 10 ** 9 and v["ver_call_age_s"] == 10 ** 9 and v["reader_ver"] is None, str(v))
    P._STATE["PC-D"] = {"received_at": now - 10, "state": {}}
    P._READERS["PC-D"] = {"call_at": now - 10, "ver": "1.0"}
    t = {"ver": "2.0", "pcs": ["PC-D"], "set_at": now - 299}
    ok("HL-5 갈아끼우기: 5분 안엔 pending(경보 없음) · 5분 지나면 swap_failed",
       P.reader_verdict("PC-D", t, now)["swap"] == "pending" and P.reader_verdict("PC-D", t, now)["ok"]
       and P.reader_verdict("PC-D", {**t, "set_at": now - 301}, now)["alarms"] == ["swap_failed"]
       and P.reader_verdict("PC-D", {**t, "set_at": now - 301}, now)["swap"] == "failed", "")
    P._READERS["PC-D"]["ver"] = "2.0"
    ok("HL-6 리더가 목표 ver 를 말하면 swap ok · 목표 밖 PC 는 na · 목표 pcs 가 비면 모든 PC 대상",
       P.reader_verdict("PC-D", {**t, "set_at": now - 9999}, now)["swap"] == "ok"
       and P.reader_verdict("PC-A", {**t, "set_at": now - 9999}, now)["swap"] == "na"
       and P.reader_verdict("PC-A", {"ver": "9.0", "pcs": [], "set_at": now - 9999}, now)["swap"] == "failed", "")
    v = P.reader_verdict("PC-B", {"ver": "9.0", "pcs": [], "set_at": now - 9999}, now)
    ok("HL-7 경보는 겹칠 수 있다(child_stalled + swap_failed)", v["alarms"] == ["child_stalled", "swap_failed"], str(v))
    # 엔드포인트
    P._STATE.clear()
    P._READERS.clear()
    r = C.get("/pkt/reader/version?pc=PC-20&ver=1.9", headers=KEY)
    ok("HL-8 감독 호출(키+pc+ver)이 기록되고 응답 모양은 그대로", r.status_code == 200 and set(r.json()) == {"ver", "url", "sha256", "pcs"}
       and P._READERS["PC-20"]["ver"] == "1.9" and abs(P._READERS["PC-20"]["call_at"] - time.time()) < 5, r.text)
    C.get("/pkt/reader/version", headers=KEY)
    c.get("/pkt/reader/version?pc=PC-21&ver=9")
    C.get("/pkt/reader/version?pc=..&ver=1", headers=KEY)
    C.get("/pkt/reader/version?pc=ZZ-TEST-NONE&ver=1", headers=KEY)
    C.get("/pkt/reader/version?pc=PC-1&ver=1", headers=KEY)
    C.get("/pkt/reader/version?pc=PC-123&ver=1", headers=KEY)
    ok("HL-9 pc 없음·세션 조회·나쁜 pc 는 기록 안 함", list(P._READERS) == ["PC-20"], str(list(P._READERS)))
    h = C.get("/pkt/reader/health?pc=PC-20", headers=KEY).json()
    ok("HL-10 GET /pkt/reader/health?pc= : state 없음 + 호출 있음 = child_stalled", h["pcs"][0]["alarms"] == ["child_stalled"] and h["pcs"][0]["reader_ver"] == "1.9"
       and h["thresholds"] == {"state_stale_s": 120, "supervisor_gone_s": 300, "swap_fail_s": 300}, str(h))
    _post("PC-20", _full(1, {"phase": "world"}))
    j = C.get("/pkt/state/PC-20", headers=KEY).json()
    ok("HL-11 GET /pkt/state/<PC> 에 reader 판정이 붙는다(state 방금 + 호출 방금 = ok)", j["reader"]["ok"] and j["reader"]["alarms"] == [] and j["reader"]["state_age_s"] <= 2 and j["seq"] == 1, str(j.get("reader")))
    r = c.post("/pkt/reader/version", json={"ver": "3.0", "url": "https://example.com/r.exe", "sha256": "ab" * 32, "pcs": ["PC-20"]})
    h = C.get("/pkt/reader/health", headers=KEY).json()
    row = [x for x in h["pcs"] if x["pc"] == "PC-20"][0]
    ok("HL-12 POST 로 목표 ver 를 바꾸면 set_at 이 서버 시계로 기록 · 전체 목록 · 리더 ver 다르면 pending",
       r.status_code == 200 and abs(h["target"]["set_at"] - time.time()) < 5 and row["swap"] == "pending" and row["target_ver"] == "3.0", str(h))
    s1 = h["target"]["set_at"]
    time.sleep(0.02)
    c.post("/pkt/reader/version", json={"ver": "3.0", "url": "https://example.com/r.exe", "sha256": "ab" * 32, "pcs": ["PC-20", "PC-21"]})
    ok("HL-13 pcs 만 바꾸면 set_at 유지 · 없던 목표 PC(PC-21)도 목록에 나온다(감독 없음)",
       C.get("/pkt/reader/health", headers=KEY).json()["target"]["set_at"] == s1
       and "PC-21" in [x["pc"] for x in C.get("/pkt/reader/health", headers=KEY).json()["pcs"]], "")
    ok("HL-14 health 키·세션 없으면 401 · 나쁜 pc 400", [C.get("/pkt/reader/health").status_code, C.get("/pkt/reader/health?pc=a%2Fb", headers=KEY).status_code] == [401, 400], "")
    old = P.PKT_DIR
    P.PKT_DIR = tempfile.mkdtemp(prefix="pkt_rd_")
    try:
        P._DIRTY.set()
        P._flush()
        P._READERS.clear()
        P._STATE.clear()
        d = json.load(open(P._state_file(), encoding="utf-8"))
        d["readers"]["ZZ-TEST-NONE"] = {"call_at": time.time(), "ver": "x"}     # 옛 서버가 남긴 가짜 이름
        json.dump(d, open(P._state_file(), "w", encoding="utf-8"))
        P._load_state()
        ok("HL-15 감독 호출 기록도 디스크 보존(재기동 뒤 복원) · 옛 파일의 PC-NN 아닌 이름은 복원 때 버린다",
           P._READERS.get("PC-20", {}).get("ver") == "1.9" and "ZZ-TEST-NONE" not in P._READERS, str(P._READERS))
    finally:
        P._DIRTY.clear()
        shutil.rmtree(P.PKT_DIR, ignore_errors=True)
        P.PKT_DIR = old


async def t_reader_and_setting():
    from urllib.parse import quote  # noqa: F401
    c = TestClient(M.app, raise_server_exceptions=False, cookies={"session": M.new_session("main")})
    g0 = C.get("/pkt/reader/version", headers=KEY)
    ok("RV-1 기본: 매크로 키로 200 · 빈 값 {ver,url,sha256,pcs:[]}", g0.status_code == 200 and g0.json() == {"ver": "", "url": "", "sha256": "", "pcs": []}, g0.text)
    sha = "ab" * 32
    r = c.post("/pkt/reader/version", json={"ver": "2.0.1", "url": "https://example.com/r.exe", "sha256": sha.upper(), "pcs": ["PC-01", "PC-02"]})
    g = C.get("/pkt/reader/version", headers=KEY).json()
    ok("RV-2 세션으로 저장 → 매크로 키로 그대로 읽힘(sha 는 소문자로)", r.status_code == 200 and g == {"ver": "2.0.1", "url": "https://example.com/r.exe", "sha256": sha, "pcs": ["PC-01", "PC-02"]}, str(g))
    ok("RV-3 매크로 키로 저장은 거절(401/403)", C.post("/pkt/reader/version", json={"ver": "x"}, headers=KEY).status_code in (401, 403), "")
    bad = [c.post("/pkt/reader/version", json=b).status_code for b in (
        {"url": "http://x/r.exe", "sha256": sha}, {"url": "https://x/r.exe"}, {"sha256": "zz"}, {"pcs": ["a/b"]}, {"pcs": "PC-01"}, {"ver": "v" * 41}, [1])]
    ok("RV-4 http://·sha 없는 url·나쁜 sha·나쁜 pcs·긴 ver·객체 아님 = 400", bad == [400] * 7, str(bad))
    ok("RV-5 거절된 뒤에도 직전 값 유지 · 키/세션 없이 GET 401",
       C.get("/pkt/reader/version", headers=KEY).json()["ver"] == "2.0.1" and C.get("/pkt/reader/version").status_code == 401, "")
    ok("RV-6 일반 /setting/pkt_reader 로는 못 쓴다(서버 관리 키)", c.post("/setting/pkt_reader", json={"value": "{}"}).status_code == 400, "")
    ok("SH-3 pkt_info_pcs: 매크로 키로 읽기 200 · 세션으로 저장(24대 길이도 안 잘림) · 키로 저장은 거절",
       C.get("/setting/pkt_info_pcs", headers=KEY).status_code == 200
       and c.post("/setting/pkt_info_pcs", json={"value": ",".join("PC-%02d" % i for i in range(1, 25))}).status_code == 200
       and C.get("/setting/pkt_info_pcs", headers=KEY).json()["value"].endswith("PC-24")
       and C.post("/setting/pkt_info_pcs", json={"value": "x"}, headers=KEY).status_code in (401, 403), "")


async def t_unknowns():
    P.PKT_DIR = tempfile.mkdtemp(prefix="pkt_unk_")
    try:
        up = lambda pc, b, n="b.bin": C.post("/pkt/unknowns/%s?name=%s" % (pc, n), content=b, headers=KEY)
        r = up("PC-01", b"abc")
        ok("UN-1 업로드 200 {ok,size}", r.status_code == 200 and r.json() == {"ok": True, "size": 3}, r.text)
        for i in range(7):
            up("PC-01", b"x%d" % i)
            time.sleep(0.003)
        its = C.get("/pkt/unknowns/PC-01", headers=KEY).json()["items"]
        ok("UN-2 PC 마다 최근 5개만", len(its) == 5, str(len(its)))
        newest = its[-1]["name"]
        g = C.get("/pkt/unknowns/PC-01?name=" + newest, headers=KEY)
        ok("UN-3 이름으로 바이트 받기(최신 = x6) · 없는 이름 404", g.content == b"x6" and C.get("/pkt/unknowns/PC-01?name=unk_nope", headers=KEY).status_code == 404, str(g.content))
        ok("UN-4 5MB 초과 413 · 정확히 5MB 통과", up("PC-02", b"0" * (P.UNK_MAX + 1)).status_code == 413 and up("PC-02", b"0" * P.UNK_MAX).status_code == 200, "")
        ok("UN-5 키 403 · 빈 본문·나쁜 pc/name 400",
           [C.post("/pkt/unknowns/PC-01", content=b"a").status_code, up("PC-01", b"").status_code, up("%2E%2E", b"a").status_code, up("PC-01", b"a", "a%2Fb").status_code] == [403, 400, 400, 400], "")
        ok("UN-6 /pkt/list 세션에 안 섞인다(별도 폴더)", not any("unknowns" in s["sid"] for s in C.get("/pkt/list", headers=KEY).json()["sessions"]), "")
        ok("UN-7 GET 키·세션 없으면 401", C.get("/pkt/unknowns/PC-01").status_code == 401, "")
    finally:
        shutil.rmtree(P.PKT_DIR, ignore_errors=True)
        shutil.rmtree(P.PKT_DIR.rstrip("/\\") + "_unknowns", ignore_errors=True)


def test_all():
    run_all([t_v2, t_slim, t_chars_cur, t_equiv, t_persist, t_reader_and_setting, t_health, t_unknowns])
    finish("test_pkt_diff_1203", MIN_CHECKS)


if __name__ == "__main__":
    test_all()
