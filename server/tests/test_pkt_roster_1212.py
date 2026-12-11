# -*- coding: utf-8 -*-
"""[대시보드] 2026-12-12 패킷 로스터 — 매크로 pkt_publish 가 캐릭마다 싣는 pkt_roster {odd,odd_bonus,kina,at} 를 /characters 로 통과시키고 캐릭터 표에 «패킷 로스터» 열.

    cd updater/server && python -X utf8 tests/test_pkt_roster_1212.py
"""
import json
import os
import shutil
import subprocess
import tempfile

from _harness import main as M, ok, run_all, finish   # noqa: E402

MIN_CHECKS = 7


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
    d = tempfile.mkdtemp(prefix="pkrost_")
    p = os.path.join(d, "t.js")
    open(p, "w", encoding="utf-8").write(js)
    r = subprocess.run([shutil.which("node"), p], capture_output=True, text=True, encoding="utf-8", timeout=60)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1]), r.stderr[-300:]
    except Exception:
        return None, (r.stderr or r.stdout)[-300:]


async def t_roster():
    py = open(os.path.join(os.path.dirname(__file__), "..", "main.py"), encoding="utf-8").read()
    src = M.HTML_DASHBOARD
    ok("PR-1 서버 /characters 가 pkt_roster 를 내보낸다(dict 아니면 None)", '"pkt_roster": ch.get("pkt_roster") if isinstance(ch.get("pkt_roster"), dict) else None' in py, "")
    ok("PR-2 표에 «패킷 로스터» 열 · 셀 · colspan 25", "패킷 로스터</th>" in src and "${pktRosterHtml(r)}" in src and 'colspan="25"' in src and 'colspan="24"' not in src, "")
    js = _fn(src, "pktRosterAge") + "\n" + _fn(src, "pktRosterHtml") + "\n"
    now = "Date.now()/1000"
    js += ("const R=(p)=>pktRosterHtml({pkt_roster:p});const strip=s=>s.replace(/<[^>]*>/g,'');"
           "const out={none:R(null),nokey:pktRosterHtml({}),"
           "fresh:strip(R({odd:105,odd_bonus:2000,kina:1734,at:%s-30})),"
           "nul:strip(R({odd:null,odd_bonus:null,kina:5,at:%s-30})),"
           "zero:strip(R({odd:0,odd_bonus:0,kina:0,at:%s-30})),"
           "old:R({odd:1,kina:2,at:%s-7200}),"
           "day:strip(R({odd:1,kina:2,at:%s-200000})),"
           "noat:strip(R({odd:1,kina:2}))};"
           "console.log(JSON.stringify(out));") % ((now,) * 5)
    g, err = _node(js)
    ok("PR-3 node 실행", g is not None, err)
    g = g or {}
    ok("PR-4 없음 = «—»(0 이 아니다) · 값이 null 이면 «?» · 0 은 그대로 0",
       "—" in g.get("none", "") and "—" in g.get("nokey", "") and "오드 ? · 키나 5" in g.get("nul", "") and "오드 0 · 키나 0" in g.get("zero", ""), str(g))
    ok("PR-5 값 + 보너스 + 나이(초/시간/일)", "오드 105(+2,000) · 키나 1,734 30초" in g.get("fresh", "") and "2시간" in g.get("old", "") and "2일" in g.get("day", ""), str(g))
    ok("PR-6 10분 넘으면 흐리게(opacity) · 신선하면 안 흐림", "opacity:.6" in g.get("old", "") and "opacity" not in g.get("fresh", ""), "")
    ok("PR-7 시각(at) 모르면 나이 없이 값만", "오드 1 · 키나 2" in g.get("noat", "") and "전" not in g.get("noat", ""), str(g.get("noat")))


def test_all():
    run_all([t_roster])
    finish("test_pkt_roster_1212", MIN_CHECKS)


if __name__ == "__main__":
    test_all()
