# -*- coding: utf-8 -*-
"""[대시보드] 2026-11-30 캐릭터 표 머리줄 — 열 수 일치(머리 24 = 행 24 = 소머리 24 = 그룹 colspan 24), 한 줄 고정 CSS, 검색칸 null.

    cd updater/server && python -X utf8 tests/test_char_table_header_1130.py
"""
import re

from _harness import main as M, ok, run_all, finish   # noqa: E402

MIN_CHECKS = 6


async def t_hdr():
    src = M.HTML_DASHBOARD
    thead = src.split('id="char-tbody"')[0].rsplit("<thead", 1)[1]
    n_head = thead.count("<th ")
    i = src.index('data-pc="${pc}" class="bg-gray-800/60 text-xs text-gray-500 uppercase"')
    sub = src[i:src.index("</tr>`;", i)]
    n_sub = sub.count("<th ")
    j = src.index("function renderRow(")
    row = src[j:src.index("</tr>`;", j)]
    n_row = row.count("<td ")
    m = re.search(r'<td colspan="(\d+)" class="px-3 py-2 font-bold text-gray-100">', src)
    ok("CTH-1 머리줄·그룹별 소머리줄·데이터 행의 열 수가 같다(25)", n_head == n_sub == n_row == 25, f"head={n_head} sub={n_sub} row={n_row}")
    ok("CTH-2 PC 그룹 colspan = 열 수", bool(m) and int(m.group(1)) == n_head, str(m and m.group(1)))
    ok("CTH-3 머리줄 한 줄 고정 CSS(table-row · nowrap · min-width:max-content)",
       "#char-table-wrap thead tr{display:table-row}" in src and "display:table-cell;white-space:nowrap" in src and "min-width:max-content" in src, "")
    ok("CTH-4 thead 가 th 와 이중 sticky 가 아니다", 'bg-gray-800/80 sticky top-0">' not in src and "position:sticky;top:0;z-index:4" in src, "")
    ok("CTH-5 검색칸 autocomplete off + 글자 «null»은 비운다", 'id="char-filter" type="text" autocomplete="off"' in src and "_cf.value === 'null'" in src, "")
    ok("CTH-6 소머리줄 순서: 각인키나 → 강화석 → 거래키나", sub.index("각인키나") < sub.index("강화석") < sub.index("거래키나"), "")


def test_all():
    run_all([t_hdr])
    finish("test_char_table_header_1130", MIN_CHECKS)


if __name__ == "__main__":
    test_all()
