# -*- coding: utf-8 -*-
"""[대시보드] 2026-12-02 새 매크로 원격명령 forget_char_info — 명령 라벨·TTL(CMD_TRACK)·팜뷰 명령표 · 서버 큐로 통과.

    cd updater/server && python -X utf8 tests/test_forget_char_info_1202.py
"""
from fastapi.testclient import TestClient

from _harness import main as M, db, ok, run_all, finish   # noqa: E402

MIN_CHECKS = 5
C = TestClient(M.app, raise_server_exceptions=False)


def _sess(method, path, **kw):
    C.cookies.set("session", M.new_session("main"))
    try:
        return C.request(method, path, **kw)
    finally:
        C.cookies.clear()


async def t_fci():
    tbl = M._fv_parse_cmd_table()
    e = tbl.get("forget_char_info") or {}
    ok("FC-1 CMD_TRACK 에 라벨·TTL 60초", e.get("label") == "🧹 캐릭 캐시 잊기" and e.get("ttl_ms") == 60000, str(e))
    ok("FC-2 기대 status 없음(상태가 안 바뀌는 명령) · 순환 작업 아님", e.get("expect_status") == [] and e.get("rotatable") is False, str(e))
    ok("FC-3 팜뷰 명령표에도 실림(정본 한 곳)", "forget_char_info" in M._fv_cmd_table(), "") if hasattr(M, "_fv_cmd_table") else ok("FC-3 팜뷰 명령표 파서가 읽음", "forget_char_info" in tbl, "")
    await db.upsert_status("PC-95", {"pc_id": "PC-95", "status": "idle"})
    r = _sess("POST", "/command/PC-95", json={"command": "forget_char_info", "args": {}})
    ok("FC-4 서버가 명령을 받아 큐에 넣는다(200)", r.status_code == 200, r.text)
    cmd = await db.get_pending_command("PC-95")
    ok("FC-5 큐에서 그대로 꺼내진다(이름·빈 args 보존 — 서버가 _by 만 붙임)", bool(cmd) and cmd.get("command") == "forget_char_info" and {k: v for k, v in (cmd.get("args") or {}).items() if k != "_by"} == {}, str(cmd))


def test_all():
    run_all([t_fci])
    finish("test_forget_char_info_1202", MIN_CHECKS)


if __name__ == "__main__":
    test_all()
