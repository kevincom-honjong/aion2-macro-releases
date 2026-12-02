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
    if not (mm.check_api_key(request) or mm.check_session(request)):
        raise HTTPException(status_code=401)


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


# ─── /pkt/state — PC 마다 «마지막 값 하나» (2026-12-02, pktrec/PROPOSAL_pkt_state.md) ───────────────────────────
#   본컴 리더가 풀어 올린 «값 JSON 한 장». 메모리에만(재배포로 사라져도 10초 안에 다시 온다) · 이력 없음 · 본문은 뜯지 않고 그대로 돌려준다.
#   received_at = ★서버 시계★(본컴 시계는 못 믿는다). 읽는 쪽이 `서버 지금 − received_at` 으로 낡음을 본다.
STATE_MAX = 64 * 1024
STATE_PCS_MAX = 500
_STATE = {}                                           # pc → {"received_at": float, "state": obj}
_STATE_LOCK = threading.Lock()


@router.post("/pkt/state", include_in_schema=False)
async def pkt_state_up(request: Request, pc: str = ""):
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
        _STATE[pc] = {"received_at": time.time(), "state": obj}
    return JSONResponse({"ok": True})


@router.get("/pkt/state", include_in_schema=False)
async def pkt_state_list(request: Request):
    _auth_any(request)
    with _STATE_LOCK:
        rows = [{"pc": k, "received_at": v["received_at"], "phase": v["state"].get("phase"), "char": v["state"].get("char")}
                for k, v in sorted(_STATE.items())]
    return JSONResponse({"pcs": rows})


@router.get("/pkt/state/{pc}", include_in_schema=False)
async def pkt_state_get(request: Request, pc: str):
    _auth_any(request)
    if not _sid_ok(pc):
        raise _bad("pc 형식 오류")
    with _STATE_LOCK:
        v = _STATE.get(pc)
    if not v:
        raise HTTPException(status_code=404)
    return JSONResponse({"pc": pc, "received_at": v["received_at"], "state": v["state"]})
