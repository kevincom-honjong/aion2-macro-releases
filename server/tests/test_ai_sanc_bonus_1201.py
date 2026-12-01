# -*- coding: utf-8 -*-
"""[대시보드] 2026-12-01 AI 모달 — 성역 안 쓴 티켓(1/1·1(+1)/1) 빨강 + 보너스는 에너지 값 바로 옆.

    cd updater/server && python -X utf8 tests/test_ai_sanc_bonus_1201.py
"""
import json, os, shutil, subprocess, tempfile
from _harness import main as M, ok, run_all, finish   # noqa: E402

MIN_CHECKS = 6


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
    d = tempfile.mkdtemp(prefix="aisanc_")
    p = os.path.join(d, "t.js")
    open(p, "w", encoding="utf-8").write(js)
    r = subprocess.run([shutil.which("node"), p], capture_output=True, text=True, encoding="utf-8", timeout=60)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1]), r.stderr[-400:]
    except Exception:
        return None, (r.stderr or r.stdout)[-400:]


async def t_sanc():
    src = M.HTML_DASHBOARD
    cases = [["1/1", 3000], ["1(+1)/1", 3000], ["2(+1)/1", 3000], ["0/1", 3000], ["0(+1)/1", 3000],
             ["1/1", 2000], ["", 3000], [None, 3000], ["–", 3000], ["1/0", 3000]]
    js = _fn(src, "sancIsFull") + "\nconsole.log(JSON.stringify(%s.map(c=>sancIsFull(c[0],c[1]))));" % json.dumps(cases)
    g, err = _node(js)
    ok("SB-0 node 실행", g is not None, err)
    ok("SB-1 1/1·1(+1)/1·N≥M 은 꽉참(빨강), 0/1·0(+1)/1 은 아님", (g or [])[:5] == [True, True, True, False, False], str(g))
    ok("SB-2 장비 2700 미만·빈값·null·«–»·분모 0 은 꽉참 아님(기존 규칙 유지)", (g or [])[5:] == [False] * 5, str(g))
    ok("SB-3 캐릭터 표·그룹 뱃지가 같은 함수(§A12) — 옛 인라인 판정 사라짐",
       src.count("sancIsFull(sanc, r.gear_power)") == 2 and "sancFirst >= sancMax" not in src and "sFirst >= sMax" not in src, "")
    ok("SB-4 AI 모달 성역 칸이 sancIsFull 로 빨강(#f87171)·장비파워 gp 가 계획에 실린다",
       "sancIsFull(c.sanc, c.gp)" in src and "data-sanc-full" in src and "gp:r.gear_power" in src, "")
    i = src.index("${T.energy} ${aiEnergyFull")
    seg = src[i:src.index("</span>", i)]
    ok("SB-5 보너스는 에너지 칸 안(값 바로 뒤)·행 끝 별도 «보너스» 칸 없음",
       "data-bonus" in seg and "(+${c.bonus.toLocaleString()})" in seg and "${T.bonus} +" not in src, seg[-200:])


def test_all():
    run_all([t_sanc])
    finish("test_ai_sanc_bonus_1201", MIN_CHECKS)


if __name__ == "__main__":
    test_all()
