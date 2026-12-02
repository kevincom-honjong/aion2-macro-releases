# -*- coding: utf-8 -*-
"""[대시보드] 2026-12-02 /pkt/state — PC 별 마지막 값 하나(메모리)·서버 시계·본문 그대로·64KB·인증.

    cd updater/server && python -X utf8 tests/test_pkt_state_1202.py
"""
import json
import time

from fastapi.testclient import TestClient

from _harness import main as M, ok, run_all, finish   # noqa: E402
import pkt_relay as P

MIN_CHECKS = 12
C = TestClient(M.app, raise_server_exceptions=False)
KEY = {"X-Api-Key": "testkey"}


async def t_state():
    P._STATE.clear()
    st = {"v": 1, "pc": "PC-01", "t": 1.5, "phase": "world", "char": {"name": "월화", "level": 60}, "kina": {"bag": 5, "daily": None},
          "tickets": {"60000001": [840, 0, 0]}, "extra_new_field": [1, 2, {"z": "한글"}]}
    t0 = time.time()
    r = C.post("/pkt/state?pc=PC-01", content=json.dumps(st, ensure_ascii=False).encode("utf-8"), headers=KEY)
    ok("ST-1 POST 200 {ok:true}", r.status_code == 200 and r.json() == {"ok": True}, r.text)
    r = C.get("/pkt/state/PC-01", headers=KEY)
    j = r.json()
    ok("ST-2 GET: 올린 state 그대로(새 필드·null·한글 포함) + pc", r.status_code == 200 and j["state"] == st and j["pc"] == "PC-01", r.text)
    ok("ST-3 received_at = 서버 시계(본문 t=1.5 가 아님)", t0 - 1 <= j["received_at"] <= time.time() + 1, str(j["received_at"]))
    C.post("/pkt/state?pc=PC-01", content=json.dumps({"phase": "closed"}).encode(), headers=KEY)
    ok("ST-4 덮어쓰기 — 마지막 값 하나만(이력 없음)", C.get("/pkt/state/PC-01", headers=KEY).json()["state"] == {"phase": "closed"} and len(P._STATE) == 1, "")
    C.post("/pkt/state?pc=PC-02", content=json.dumps(st).encode(), headers=KEY)
    rows = C.get("/pkt/state", headers=KEY).json()["pcs"]
    ok("ST-5 목록: PC·received_at·phase·char", [r["pc"] for r in rows] == ["PC-01", "PC-02"] and rows[1]["phase"] == "world" and rows[1]["char"]["name"] == "월화" and "received_at" in rows[0], str(rows))
    ok("ST-6 없는 PC 404", C.get("/pkt/state/PC-99", headers=KEY).status_code == 404, "")
    ok("ST-7 POST 키 없음·틀림 403", [C.post("/pkt/state?pc=PC-01", content=b"{}").status_code, C.post("/pkt/state?pc=PC-01", content=b"{}", headers={"X-Api-Key": "no"}).status_code] == [403, 403], "")
    ok("ST-8 GET 키 없음 401", [C.get("/pkt/state").status_code, C.get("/pkt/state/PC-01").status_code] == [401, 401], "")
    big = json.dumps({"a": "x" * P.STATE_MAX}).encode()
    ok("ST-9 64KB 초과 413 · 직전 값 유지", C.post("/pkt/state?pc=PC-01", content=big, headers=KEY).status_code == 413 and C.get("/pkt/state/PC-01", headers=KEY).json()["state"] == {"phase": "closed"}, "")
    ok("ST-10 정확히 64KB 이하는 통과", C.post("/pkt/state?pc=PC-03", content=json.dumps({"a": "x" * 60000}).encode(), headers=KEY).status_code == 200, "")
    codes = [C.post("/pkt/state?pc=..", content=b"{}", headers=KEY).status_code, C.post("/pkt/state?pc=a%2Fb", content=b"{}", headers=KEY).status_code,
             C.post("/pkt/state", content=b"{}", headers=KEY).status_code, C.post("/pkt/state?pc=" + "a" * 65, content=b"{}", headers=KEY).status_code,
             C.post("/pkt/state?pc=PC-01", content=b"not json", headers=KEY).status_code, C.post("/pkt/state?pc=PC-01", content=b"[1,2]", headers=KEY).status_code,
             C.post("/pkt/state?pc=PC-01", content=b"\xff\xfe", headers=KEY).status_code]
    ok("ST-11 pc 형식 오류·JSON 아님·객체 아님 = 400", codes == [400] * 7, str(codes))
    ok("ST-12 openapi 에 안 나옴", not any("/pkt" in p for p in M.app.openapi().get("paths", {})), "")


def test_all():
    run_all([t_state])
    finish("test_pkt_state_1202", MIN_CHECKS)


if __name__ == "__main__":
    test_all()
