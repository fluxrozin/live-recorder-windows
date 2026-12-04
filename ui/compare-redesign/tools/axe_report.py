"""架空データの専用サーバーで、各画面の axe-core 結果を参考として記録する（開発用。合否条件にしない）。

    uv run --locked python ui/compare-redesign/tools/axe_report.py http://127.0.0.1:8093
"""

import argparse
import sys
from pathlib import Path

from capture import PAGES
from playwright.sync_api import sync_playwright

AXE = Path(__file__).resolve().parents[3] / "tests" / "assets" / "axe-core" / "axe.min.js"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("base")
    p.add_argument("--scenario", choices=("empty", "stress", "error"))
    a = p.parse_args()
    pages = PAGES
    if a.scenario:
        sys.path.insert(0, str(AXE.parents[3] / "scripts"))
        from ui_fixture import scenario_pages

        pages = [(path, path) for path in scenario_pages(a.scenario)]
    with sync_playwright() as pw:
        b = pw.chromium.launch(channel="msedge")
        page = b.new_page(viewport={"width": 1440, "height": 900})
        for name, path in pages:
            response = page.goto(a.base + path, wait_until="load")
            if response is None or not response.ok:
                raise RuntimeError(f"{path}: {response.status if response else 'no response'}")
            page.evaluate(AXE.read_text(encoding="utf-8"))
            ids = page.evaluate("""async () => (await axe.run({runOnly: {type: 'tag',
                values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']}})).violations
                .map(v => v.id + '(' + v.nodes.length + ')')""")
            print(f"{name}: {', '.join(ids) if ids else '違反なし'}")
        b.close()


if __name__ == "__main__":
    main()
