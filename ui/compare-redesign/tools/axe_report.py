"""架空データの専用サーバーで、各画面の axe-core 結果を参考として記録する（開発用。合否条件にしない）。

    uv run --locked python ui/compare-redesign/tools/axe_report.py http://127.0.0.1:8093
"""

import argparse
from pathlib import Path

from capture import PAGES
from playwright.sync_api import sync_playwright

AXE = Path(__file__).resolve().parents[3] / "tests" / "assets" / "axe-core" / "axe.min.js"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("base")
    a = p.parse_args()
    with sync_playwright() as pw:
        b = pw.chromium.launch(channel="msedge")
        page = b.new_page(viewport={"width": 1440, "height": 900})
        for name, path in PAGES:
            page.goto(a.base + path, wait_until="load")
            page.wait_for_timeout(800)
            page.evaluate(AXE.read_text(encoding="utf-8"))
            ids = page.evaluate("""async () => (await axe.run({runOnly: {type: 'tag',
                values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']}})).violations
                .map(v => v.id + '(' + v.nodes.length + ')')""")
            print(f"{name}: {', '.join(ids) if ids else '違反なし'}")
        b.close()


if __name__ == "__main__":
    main()
