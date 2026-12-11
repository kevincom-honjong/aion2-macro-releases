# -*- coding: utf-8 -*-
"""[대시보드] 2026-11-30 강화석 — 매크로가 싣는 enh_stone·enh_stone_at 을 /characters 로 통과시키고 캐릭터 표에 «강화석» 열.

    cd updater/server && python -X utf8 tests/test_enh_stone_1130.py
"""
import inspect
import json
import os
import shutil
import subprocess
import tempfile

from _harness import main as M, ok, run_all, finish   # noqa: E402

MIN_CHECKS = 8


def _fn(src, name):
    i = src.index("function " + name + "(")
    d, k = 0, src.index("{", i)
    while True:
        c = src[k]
        d += (c == "{") - (c == "}")
        k += 1
        if d == 0:
            return src[i:k]


def _node(js):
    d = tempfile.mkdtemp(prefix="enh_")
    p = os.path.join(d, "t.js")
    open(p, "w", encoding="utf-8").write(js)
    r = subprocess.run([shutil.which("node"), p], capture_output=True, text=True, encoding="utf-8", timeout=60)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1]), r.stderr[-400:]
    except Exception:
        return None, (r.stderr or r.stdout)[-400:]


async def t_enh():
    src = M.HTML_DASHBOARD
    py = inspect.getsource(M)
    ok("ENH-1 서버 /characters 가 enh_stone·enh_stone_at 을 내보낸다(없으면 None)",
       '"enh_stone": ch.get("enh_stone")' in py and '"enh_stone_at": ch.get("enh_stone_at")' in py, "")
    ok("ENH-2 표 머리글 «강화석» + 정렬 키, 행 셀, 그룹 colspan 25(열 수와 동기)",
       "sortCharTable('enh_stone')" in src and "${enhStoneHtml(r)}" in src and 'colspan="25"' in src and 'colspan="24"' not in src, "")
    ok("ENH-3 열 수 = 머리글 th 수 = 25", src.split('id="char-tbody"')[0].rsplit("<thead", 1)[1].count("<th ") == 25, str(src.split('id="char-tbody"')[0].rsplit("<thead", 1)[1].count("<th ")))
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    f = lambda d: (now - d).strftime("%Y-%m-%dT%H:%M:%S")
    rows = [{"enh_stone": 1070917, "enh_stone_at": f(dt.timedelta(hours=3))},
            {"enh_stone": 1535064, "enh_stone_at": f(dt.timedelta(days=3))},
            {"enh_stone": 0, "enh_stone_at": f(dt.timedelta(hours=1))},
            {}, {"enh_stone": None}, {"enh_stone": "", "enh_stone_at": ""},
            {"enh_stone": 5}]
    js = _fn(src, "enhStoneHtml") + "\nconsole.log(JSON.stringify(%s.map(enhStoneHtml)));" % json.dumps(rows)
    g, err = _node(js)
    ok("ENH-0 node 실행", g is not None, err)
    g = g or [""] * 7
    ok("ENH-4 값이 있으면 쉼표로(1,070,917) · 최근이면 흐리지 않다", "1,070,917" in g[0] and "opacity:.55" not in g[0], g[0])
    ok("ENH-5 2일 넘으면 흐리게 + 나이(·3일)", "opacity:.55" in g[1] and "·3일" in g[1] and "1,535,064" in g[1], g[1])
    ok("ENH-6 진짜 0 은 «0» 으로 보인다(모름이 아니다)", ">0<" in g[2], g[2])
    ok("ENH-7 모름(키 없음·null·빈 문자열)은 «—», 시각 모르면 흐리지 않고 값만", all(">—<" in x for x in g[3:6]) and "5" in g[6] and "opacity" not in g[6], str(g[3:]))


def test_all():
    run_all([t_enh])
    finish("test_enh_stone_1130", MIN_CHECKS)


if __name__ == "__main__":
    test_all()
