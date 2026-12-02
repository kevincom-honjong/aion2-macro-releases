# -*- coding: utf-8 -*-
"""[대시보드] 2026-12-02 패킷 기록기 중계 /pkt/up·list·get·del — 왕복·멱등·413·형식 거절·인증·총량 퇴출.

    cd updater/server && python -X utf8 tests/test_pkt_relay_1202.py
"""
import os
import tempfile

from fastapi.testclient import TestClient

from _harness import main as M, ok, run_all, finish   # noqa: E402
import pkt_relay as P

MIN_CHECKS = 22
C = TestClient(M.app, raise_server_exceptions=False)
KEY = {"X-Api-Key": "testkey"}


def _sess(method, path, **kw):
    C.cookies.set("session", M.new_session("main"))
    try:
        return C.request(method, path, **kw)
    finally:
        C.cookies.clear()


async def t_pkt():
    P.PKT_DIR = tempfile.mkdtemp(prefix="pkt_")
    body = b"\x1f\x8b" + os.urandom(1000)
    r = C.post("/pkt/up?sid=s1&seq=1&kind=pcap&name=a.pcap.gz", content=body, headers=KEY)
    ok("PK-1 up 200", r.status_code == 200 and r.json()["ok"] and not r.json()["dup"], r.text)
    r = C.post("/pkt/up?sid=s1&seq=1&kind=pcap&name=a.pcap.gz", content=b"DIFFERENT", headers=KEY)
    ok("PK-2 같은 (sid,seq) 재업로드는 200 dup · 내용 안 덮음", r.status_code == 200 and r.json()["dup"], r.text)
    C.post("/pkt/up?sid=s1&seq=2&kind=shot&name=x.png", content=b"PNG", headers=KEY)
    r = C.get("/pkt/list?sid=s1&after=-1", headers=KEY)
    its = r.json().get("items", [])
    ok("PK-3 list(키): 2건·seq 순·필드", [(i["seq"], i["kind"], i["name"], i["size"]) for i in its] == [(1, "pcap", "a.pcap.gz", 1002), (2, "shot", "x.png", 3)] and all("t" in i and "_fn" not in i for i in its), r.text)
    ok("PK-4 after 이후만", [i["seq"] for i in C.get("/pkt/list?sid=s1&after=1", headers=KEY).json()["items"]] == [2], "")
    r = _sess("GET", "/pkt/list")
    ok("PK-5 sid 없으면 sessions(세션 인증) · 세션도 통과", r.status_code == 200 and r.json()["sessions"][0]["sid"] == "s1" and r.json()["sessions"][0]["count"] == 2, r.text)
    r = C.get("/pkt/get?sid=s1&seq=1", headers=KEY)
    ok("PK-6 get = 올린 바이트 그대로(gzip 도 그대로)", r.status_code == 200 and r.content == body, str(r.status_code))
    ok("PK-7 없는 seq 404", C.get("/pkt/get?sid=s1&seq=9", headers=KEY).status_code == 404, "")
    r = C.post("/pkt/del?sid=s1&upto=1", headers=KEY)
    ok("PK-8 del upto=1 → 1건 삭제·나머지 유지", r.json().get("deleted") == 1 and [i["seq"] for i in C.get("/pkt/list?sid=s1", headers=KEY).json()["items"]] == [2], r.text)
    C.post("/pkt/del?sid=s1&upto=99999", headers=KEY)
    ok("PK-9 전부 지우면 세션도 사라진다", C.get("/pkt/list", headers=KEY).json()["sessions"] == [], "")
    big = b"x" * (P.BODY_MAX + 1)
    ok("PK-10 4MB 초과 413(Content-Length)", C.post("/pkt/up?sid=s1&seq=3&kind=log&name=b", content=big, headers=KEY).status_code == 413, "")
    ok("PK-11 정확히 4MB 는 통과", C.post("/pkt/up?sid=s1&seq=4&kind=log&name=b", content=b"x" * P.BODY_MAX, headers=KEY).status_code == 200, "")

    bad = [("sid=..", "seq=1&kind=log&name=a"), ("sid=a%2Fb", "seq=1&kind=log&name=a"), ("sid=" + "a" * 65, "seq=1&kind=log&name=a"),
           ("sid=s2", "seq=1&kind=log&name=.."), ("sid=s2", "seq=1&kind=log&name=a%2F..%2Fb"), ("sid=s2", "seq=1&kind=log&name=" + "a" * 81),
           ("sid=s2", "seq=1&kind=exe&name=a"), ("sid=s2", "seq=x&kind=log&name=a"), ("sid=s2", "seq=-1&kind=log&name=a"), ("sid=s2", "seq=1&kind=log&name=%EA%B0%80")]
    codes = [C.post("/pkt/up?%s&%s" % (a, b), content=b"z", headers=KEY).status_code for a, b in bad]
    ok("PK-12 잘못된 sid·name·kind·seq 전부 400", codes == [400] * len(bad), str(codes))
    ok("PK-13 나쁜 요청은 아무 파일도 안 만든다", not any(d != "s1" for d in os.listdir(P.PKT_DIR)), str(os.listdir(P.PKT_DIR)))
    ok("PK-14 get/list/del 의 sid 도 거절", [C.get("/pkt/get?sid=..&seq=1", headers=KEY).status_code, C.get("/pkt/list?sid=a%2Fb", headers=KEY).status_code,
                                           C.post("/pkt/del?sid=..&upto=1", headers=KEY).status_code] == [400, 400, 400], "")
    ok("PK-15 up 은 키 없으면 403(세션만으론 못 올린다)", [C.post("/pkt/up?sid=s1&seq=7&kind=log&name=a", content=b"z").status_code,
                                                 _sess("POST", "/pkt/up?sid=s1&seq=7&kind=log&name=a", content=b"z").status_code] == [403, 403], "")
    ok("PK-16 list/get/del 은 인증 없으면 401", [C.get("/pkt/list").status_code, C.get("/pkt/get?sid=s1&seq=4").status_code, C.post("/pkt/del?sid=s1&upto=4").status_code] == [401, 401, 401], "")
    ok("PK-17 틀린 키는 거절", C.post("/pkt/up?sid=s1&seq=8&kind=log&name=a", content=b"z", headers={"X-Api-Key": "nope"}).status_code == 403, "")
    ok("PK-18 openapi 에 안 나온다", not any("/pkt" in p for p in M.app.openapi().get("paths", {})), "")

    # 총량 퇴출 — 상한을 작게
    P.PKT_DIR = tempfile.mkdtemp(prefix="pkt_ev_")
    P.TOTAL_MAX = 10 * 1024
    import time
    for n, sid in enumerate(("old", "mid", "new")):
        C.post("/pkt/up?sid=%s&seq=1&kind=log&name=a" % sid, content=b"q" * 4096, headers=KEY)
        os.utime(os.path.join(P.PKT_DIR, sid), (time.time() + n, time.time() + n))
        for fn in os.listdir(os.path.join(P.PKT_DIR, sid)):
            os.utime(os.path.join(P.PKT_DIR, sid, fn), (time.time() + n, time.time() + n))
    left = sorted(os.listdir(P.PKT_DIR))
    ok("PK-19 상한 초과 → 가장 오래된 세션부터 통째로 퇴출·최신 보존", "old" not in left and "new" in left, str(left))
    P.TOTAL_MAX = 1024
    r = C.post("/pkt/up?sid=new&seq=2&kind=log&name=b", content=b"q" * 4096, headers=KEY)
    ok("PK-20 최신 세션 하나만으로 상한 초과면 507 + 방금 파일은 안 남김(최신은 안 지움)", r.status_code == 507 and sorted(os.listdir(P.PKT_DIR)) == ["new"] and
       [i["seq"] for i in C.get("/pkt/list?sid=new", headers=KEY).json()["items"]] == [1], r.text + str(os.listdir(P.PKT_DIR)))
    P.TOTAL_MAX = 500 * 1024 * 1024
    src = open(os.path.join(os.path.dirname(__file__), "..", "pkt_relay.py"), encoding="utf-8").read()
    ok("PK-21 본문을 로그에 안 찍는다(print 는 퇴출·상태 저장 실패·flush 예외 세 줄뿐·본문 미출력)", src.count("print(") == 3 and all("body" not in x.split(")")[0] and "raw" not in x.split(")")[0] for x in src.split("print(")[1:]), "")
    ok("PK-22 대시보드 HTML 에 /pkt 없음 · 백업/내보내기 코드에 PKT 없음", "/pkt" not in M.HTML_DASHBOARD and "PKT_DIR" not in open(os.path.join(os.path.dirname(__file__), "..", "main.py"), encoding="utf-8").read(), "")


def test_all():
    run_all([t_pkt])
    finish("test_pkt_relay_1202", MIN_CHECKS)


if __name__ == "__main__":
    test_all()
