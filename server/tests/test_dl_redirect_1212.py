# -*- coding: utf-8 -*-
"""[대시보드] 2026-12-12 Railway 나가는 바이트 — /dl/<서명>/macro-*.exe 를 흘려보내지 않고 GitHub 서명 주소로 302.

    cd updater/server && python -X utf8 tests/test_dl_redirect_1212.py
"""
import hashlib
import time

import httpx
from fastapi.testclient import TestClient

from _harness import main, ok, run_all, finish   # noqa: E402
import gh_relay as GHR                              # noqa: E402

MIN_CHECKS = 14
C = TestClient(main.app, raise_server_exceptions=False, follow_redirects=False)
EXE = b"MZ-x" * 100
SHA = hashlib.sha256(EXE).hexdigest()
ASSET = "macro-1.1.1013.exe"
SIGNED = "https://release-assets.githubusercontent.com/github-production-release-asset/1?sig=abc"
LOG = []
PUB_STATUS = 404


def _transport(api_status=302, loc=SIGNED):
    def h(req: httpx.Request):
        LOG.append((req.url.host, req.headers.get("authorization")))
        if req.url.path.endswith("/download/v1.1.1013/" + ASSET):      # 공개 길(익명)
            return httpx.Response(PUB_STATUS, headers={"location": SIGNED} if PUB_STATUS == 302 else {})
        if req.url.path.endswith("/releases/tags/v1.1.1013"):
            return httpx.Response(200, json={"assets": [{"name": ASSET, "url": "https://api.github.com/repos/x/y/releases/assets/9"}]})
        if req.url.path.endswith("/releases/assets/9"):
            return httpx.Response(api_status, headers={"location": loc} if loc else {})
        return httpx.Response(404)
    return httpx.MockTransport(h)


def t_redirect():
    keep = (GHR.GH_READ_TOKEN, main.DL_REDIRECT, GHR.httpx.Client)
    real = httpx.Client
    GHR.GH_READ_TOKEN = "ghp_TEST_do_not_leak"
    main.DL_REDIRECT = True
    main._version_cache["data"] = {"exe": {"version": "1.1.1013", "sha256": SHA}, "rental": {"version": "1.1.1013", "sha256": SHA}, "images": {}}
    main._version_cache["ts"] = time.time()
    path = "/dl/%s/%s" % (GHR.sign(main.DL_SIGN_SECRET, ASSET), ASSET)
    try:
        GHR.httpx.Client = lambda **kw: real(transport=_transport(), **kw)
        ok("DR-1 redirect_location: 에셋 API 302 의 서명 주소(githubusercontent)를 돌려준다", GHR.redirect_location(ASSET) == SIGNED, "")
        ok("DR-2 토큰은 api.github.com 에만 · 서명 주소 쪽엔 안 간다", all(a for h, a in LOG if h == "api.github.com") and not any(a for h, a in LOG if h != "api.github.com"), str(LOG))
        GHR.httpx.Client = lambda **kw: real(transport=_transport(loc="https://evil.example/x"), **kw)
        ok("DR-3 Location 이 githubusercontent 가 아니면 안 따른다(None)", GHR.redirect_location(ASSET) is None, "")
        GHR.httpx.Client = lambda **kw: real(transport=_transport(api_status=200, loc=None), **kw)
        ok("DR-4 302 가 아니면 None", GHR.redirect_location(ASSET) is None, "")
        ok("DR-5 updater.exe = None(흘려보냄 유지)", GHR.redirect_location("updater.exe") is None, "")
        global PUB_STATUS
        PUB_STATUS = 302; GHR.GH_READ_TOKEN = ""; LOG.clear()
        GHR.httpx.Client = lambda **kw: real(transport=_transport(api_status=500, loc=None), **kw)
        ok("DR-5b 토큰 없어도 공개 저장소면 익명 302 의 서명 주소(Authorization 없음)", GHR.redirect_location(ASSET) == SIGNED and not any(a for h, a in LOG), str(LOG))
        PUB_STATUS = 404
        ok("DR-5c 공개 길도 404(비공개로 바뀜)면 None → 흘려보냄", GHR.redirect_location(ASSET) is None, "")
        GHR.GH_READ_TOKEN = "ghp_TEST_do_not_leak"
        GHR.httpx.Client = lambda **kw: real(transport=_transport(), **kw)
        main._DL_LOC.clear(); main._EGRESS["dl"].clear()
        r = C.get(path, headers={"user-agent": "python-requests/2.31"})
        ok("DR-6 GET /dl = 302 + Location(서명 주소) + no-store · 본문 없음", r.status_code == 302 and r.headers["location"] == SIGNED and r.headers["cache-control"] == "no-store" and not r.content, str(r.status_code))
        n0 = len(LOG)
        C.get(path); C.get(path)
        ok("DR-7 90초 안엔 GitHub API 를 다시 안 부른다(24대가 와도 한 번)", len(LOG) == n0, "")
        ok("DR-8 /diag 계수: redirect 3건 · 키에 에셋·IP·UA", sum(v["n"] for k, v in main._EGRESS["dl"].items() if k.startswith("redirect " + ASSET)) == 3, str(main._EGRESS["dl"]))
        ok("DR-9 HEAD 는 흘려보내기 경로(302 아님)", C.head(path).status_code != 302, "")
        main._DL_LOC.clear()
        GHR.httpx.Client = lambda **kw: real(transport=_transport(api_status=500, loc=None), **kw)
        r = C.get(path)
        ok("DR-10 서명 주소를 못 구하면 302 가 아니라 예전 경로(스트림/502) — 15초 동안 재시도 안 함", r.status_code != 302 and main._DL_LOC[ASSET][0] is None, str(r.status_code))
    finally:
        GHR.GH_READ_TOKEN, main.DL_REDIRECT, GHR.httpx.Client = keep
        main._DL_LOC.clear()


def t_pktcount():
    main._EGRESS["pkt"].clear()
    C.get("/pkt/state/PC-20", headers={"X-Api-Key": "testkey", "user-agent": "lc-test/1", "x-forwarded-for": "9.9.9.9, 1.1.1.1"})
    ok("DR-11 /pkt 계수: 메서드·종류·IP(첫 XFF)·UA 로 센다", any(k.startswith("GET /pkt/state 9.9.9.9 lc-test/1") for k in main._EGRESS["pkt"]), str(main._EGRESS["pkt"]))
    ok("DR-12 egress 키가 /pkt/state·/pkt/reader 로 갈린다", main._egress_key("/pkt/state/PC-20") == "/pkt/state" and main._egress_key("/pkt/reader/version") == "/pkt/reader", "")


def test_all():
    run_all([lambda: t_redirect(), t_pktcount])
    finish("test_dl_redirect_1212", MIN_CHECKS)


if __name__ == "__main__":
    test_all()
