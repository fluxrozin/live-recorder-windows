"""架空データの専用サーバーから、画面を全ページで撮影する（開発専用）。

    uv run --locked python ui/compare-redesign/tools/capture.py http://127.0.0.1:8093 <出力先> --widths 1440 1024
"""

import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright

PAGES = [
    ("dashboard", "/"),
    ("streamers", "/streamers"),
    ("recordings", "/recordings"),
    ("recording-detail", "/recordings/04040404040404040404040404040404"),
    ("recording-timeline", "/recordings/04040404040404040404040404040404/timeline"),
    ("recording-comments", "/recordings/04040404040404040404040404040404/timeline?seg=all"),
    ("recording-logs", "/recordings/04040404040404040404040404040404/logs"),
    ("search", "/search?q=%E3%81%93%E3%82%93"),
    ("system", "/system"),
    ("logs", "/system/logs"),
    ("settings", "/settings"),
]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("out", type=Path)
    parser.add_argument("--widths", type=int, nargs="+", default=[1440])
    parser.add_argument("--only", nargs="*")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = None
        for kwargs in ({"channel": "msedge"}, {"channel": "chrome"}, {}):
            try:
                browser = p.chromium.launch(**kwargs)
                break
            except Exception:
                continue
        if browser is None:
            raise SystemExit("no browser")
        for width in args.widths:
            page = browser.new_page(viewport={"width": width, "height": 900})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            for name, path in PAGES:
                if args.only and name not in args.only:
                    continue
                # システム状態とログは通知外でも定期追従するため networkidle にならない。
                page.goto(args.base + path, wait_until="load")
                page.wait_for_timeout(1200)
                overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
                page.screenshot(path=args.out / f"{name}-{width}.png", full_page=True)
                print(f"{name}-{width}: overflow={overflow}px errors={len(errors)}")
            page.close()
        browser.close()


if __name__ == "__main__":
    main()
