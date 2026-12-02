# -*- coding: utf-8 -*-
"""[대시보드] 2026-12-02 /admin/clear_acct_info/{PC} — 계정에 묶인 값만 비운다(PC 행·명령 이력·딴 PC 는 그대로, confirm 필수).

    cd updater/server && python -X utf8 tests/test_clear_acct_info_1202.py
"""
from fastapi.testclient import TestClient

from _harness import main as M, db, ok, run_all, finish   # noqa: E402

MIN_CHECKS = 10
C = TestClient(M.app, raise_server_exceptions=False)


def _sess(method, path, **kw):
    C.cookies.set("session", M.new_session("main"))
    try:
        return C.request(method, path, **kw)
    finally:
        C.cookies.clear()


async def t_clear():
    st = lambda pc: {"pc_id": pc, "status": "hunting", "acct_id": "old@x.com", "acct_ids": ["a@x", "b@x"], "acct_servers": ["s1"], "acct_total": 2,
                     "character": "구캐", "chars": [{"slot": 1}], "class": "궁성", "wifi": "keep-me", "macro_version": "1.1.1116"}
    for pc in ("PC-90", "PC-90b", "PC-91"):
        await db.upsert_status(pc, st(pc))
        await db.upsert_char_info(pc, 123, [{"slot": 1, "name": "구캐", "class": "궁성"}])
        await db.upsert_slot_filters(pc, {"1": False})
        await db.upsert_nightmare_progress(pc, 1, "t", {"b": 1})
    cid = await db.insert_command("PC-90", "noop", {})
    M.ABYSS_ACC["PC-90"] = {"card": "PC-90b"}
    M.CORRIDOR_PROG["PC-90"] = {"our": {}}
    M.CORRIDOR_PROG["PC-91"] = {"our": {}}

    ok("CA-1 세션 없으면 401", C.post("/admin/clear_acct_info/PC-90", json={"confirm": "PC-90"}).status_code == 401, "")
    ok("CA-2 confirm 없음·틀림 400(아무것도 안 지운다)", [_sess("POST", "/admin/clear_acct_info/PC-90", json={}).status_code, _sess("POST", "/admin/clear_acct_info/PC-90", json={"confirm": "PC-91"}).status_code] == [400, 400]
       and await db.get_char_info("PC-90") is not None, "")
    ok("CA-3 물리 PC 모양 아니면 400", _sess("POST", "/admin/clear_acct_info/xx", json={"confirm": "xx"}).status_code == 400, "")
    r = _sess("POST", "/admin/clear_acct_info/PC-90b", json={"confirm": "PC-90"})   # b 로 불러도 물리 PC 로 정규화 → confirm 은 PC-90
    ok("CA-4 b 카드 id 로 불러도 물리 PC(PC-90) 로 처리", r.status_code == 200 and r.json()["pc"] == "PC-90", r.text)
    ok("CA-5 char_info·slot_filters·nightmare_progress 행 삭제(PC-90·90b)", await db.get_char_info("PC-90") is None and await db.get_char_info("PC-90b") is None
       and not await db.get_nightmare_progress("PC-90") and not await db.get_slot_filters("PC-90b"), str(r.json()))
    a = await db.get_status("PC-90")
    ok("CA-6 pc_status 행은 남고 계정 칸만 빔 · 컴퓨터 칸(wifi·버전·status)은 그대로",
       a is not None and a["acct_id"] == "" and a["acct_ids"] == [] and a["chars"] == [] and a["character"] == "" and a["acct_total"] == 0
       and a["wifi"] == "keep-me" and a["macro_version"] == "1.1.1116" and a["status"] == "hunting", str(a))
    ok("CA-7 명령 이력은 그대로", (await db.get_command_pc(cid)) == "PC-90", "")
    ok("CA-8 딴 PC(PC-91)는 그대로 — 행·상태·회랑", await db.get_char_info("PC-91") is not None and (await db.get_status("PC-91"))["acct_id"] == "old@x.com" and "PC-91" in M.CORRIDOR_PROG, "")
    ok("CA-9 어비스·회랑 누적에서 이 PC 만 뺌", "PC-90" not in M.ABYSS_ACC and "PC-90" not in M.CORRIDOR_PROG, "")
    r2 = _sess("POST", "/admin/clear_acct_info/PC-90", json={"confirm": "PC-90"})
    ok("CA-10 두 번 불러도 안전(200, 지울 게 없음)", r2.status_code == 200 and sum(r2.json()["deleted_rows"].values()) == 0, r2.text)


def test_all():
    run_all([t_clear])
    finish("test_clear_acct_info_1202", MIN_CHECKS)


if __name__ == "__main__":
    test_all()
