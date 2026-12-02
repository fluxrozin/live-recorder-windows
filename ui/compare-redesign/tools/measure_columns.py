"""比較見本の行をまたいだ列位置を測る（開発用）。

各行の n 番目の子要素（数値は右端、その他は左端）の x 座標を行ごとに出し、ばらつき（最大−最小）を表示する。

    uv run --locked python ui/compare-redesign/tools/measure_columns.py ui/compare-redesign/stage2/index.html --cid A-2 --screen rec --rows ".rg" --w 1440
"""

import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright

JS = """([rowSel]) => {
  const frame = document.querySelector('.cand.on .frame.on');
  const rows = [...frame.querySelectorAll(rowSel)].filter(r => r.offsetParent);
  const out = [];
  rows.forEach(r => {
    const cells = [];
    const walk = el => [...el.children].forEach(c => {
      if (c.classList.contains('nm3')) { [...c.children].forEach(s => cells.push(['num:' + (s.querySelector('small') || {}).textContent, Math.round(s.getBoundingClientRect().right)])); return; }
      const rc = c.getBoundingClientRect();
      cells.push([c.className || c.tagName, Math.round(rc.left)]);
    });
    walk(r);
    out.push(cells);
  });
  return out;
}"""


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("html", type=Path)
    p.add_argument("--cid", default="A-2")
    p.add_argument("--screen", default="rec")
    p.add_argument("--rows", default=".rg")
    p.add_argument("--w", default="1440")
    a = p.parse_args()
    with sync_playwright() as pw:
        b = pw.chromium.launch(channel="msedge")
        pg = b.new_page(viewport={"width": 1560, "height": 1000})
        pg.goto(a.html.resolve().as_uri())
        for g, attr, v in (("t-w", "data-w", a.w), ("t-cid", "data-cid", a.cid), ("t-scr", "data-screen", a.screen)):
            pg.click(f'#{g} button[{attr}="{v}"]')
        rows = pg.evaluate(JS, [a.rows])
        b.close()
    if not rows:
        print("no rows")
        return
    n = min(len(r) for r in rows)
    for i in range(n):
        xs = [r[i][1] for r in rows]
        print(f"col{i} {rows[0][i][0][:28]:28} x={xs} spread={max(xs) - min(xs)}px")


if __name__ == "__main__":
    main()
