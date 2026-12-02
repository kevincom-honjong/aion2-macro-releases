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

MIN_CHECKS = 36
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
       all(k in j for k in ("pc", "seq", "received_at", "t", "pkt_age", "hb_age", "state", "sum", "sum_at", "events"))
       and j["state"] == a and j["pc"] == "PC-01" and j["seq"] == 1 and j["t"] == 1.5 and j["sum"] is None and j["events"] == [], str(j))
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
    j = C.get("/pkt/state/PC-01", headers=KEY).json()
    ok("V2-9 사건은 뒤에 붙고 received_at 이 더해진다", [e["e"] for e in j["events"]] == ["death", "revive"] and all("received_at" in e for e in j["events"]), str(j["events"]))
    seq = 5
    for k in range(3):
        seq += 1
        _post("PC-01", _diff(seq, seq - 1, ev=[{"e": "phase", "t": float(k), "n": n} for n in range(100)]))
    j = C.get("/pkt/state/PC-01", headers=KEY).json()
    ok("V2-10 사건은 PC 마다 최근 200개(앞에서 버림)", len(j["events"]) == 200 and j["events"][-1]["n"] == 99, str(len(j["events"])))
    seq += 1
    _post("PC-01", _diff(seq, seq - 1, ev=[{"e": "captcha_shown", "png": "A"}]))
    seq += 1
    _post("PC-01", _diff(seq, seq - 1, ev=[{"e": "captcha_shown", "png": "B"}]))
    pngs = [e.get("png") for e in C.get("/pkt/state/PC-01", headers=KEY).json()["events"] if e["e"] == "captcha_shown"]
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
        before = C.get("/pkt/state/PC-07", headers=KEY).json()
        P._STATE.clear()                                    # 재배포 = 메모리가 빈다
        ok("PE-2 재기동 가정: 비었다가 _load_state 로 복원", C.get("/pkt/state/PC-07", headers=KEY).status_code == 404 and P._load_state() == 1, "")
        after = C.get("/pkt/state/PC-07", headers=KEY).json()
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
    run_all([t_v2, t_equiv, t_persist, t_reader_and_setting, t_unknowns])
    finish("test_pkt_diff_1203", MIN_CHECKS)


if __name__ == "__main__":
    test_all()
