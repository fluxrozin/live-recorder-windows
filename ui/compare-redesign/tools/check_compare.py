"""比較ページの軽量確認（開発用）：各見本の枠を撮影し、枠内の横あふれ・JS例外・アンカーを調べる。

    uv run --locked python ui/compare-redesign/tools/check_compare.py ui/compare-redesign/stage1/index.html <撮影先> [--only A1 B2]
"""

import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("html", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--width", type=int, default=1560)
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
        page = browser.new_page(viewport={"width": args.width, "height": 1000})
        errors, external = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("request", lambda r: external.append(r.url) if not r.url.startswith("file:") else None)
        page.goto(args.html.resolve().as_uri(), wait_until="load")
        # 撮影の重なりを避けるため、目次の固定表示を外し、画像の読込を待つ。
        page.add_style_tag(content=".cn2{position:static!important}")
        page.wait_for_function("[...document.images].every(i => i.complete)")
        page.wait_for_timeout(500)
        page.emulate_media(reduced_motion="reduce")
        print("page overflow:", page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth"))
        bad = page.evaluate("""[...document.querySelectorAll('a[href^="#"]')].map(a=>a.getAttribute('href')).filter(h=>h.length>1&&!document.getElementById(h.slice(1)))""")
        print("broken anchors:", bad)
        for sid in page.evaluate("[...document.querySelectorAll('.smp')].map(s=>s.id)"):
            if args.only and sid not in args.only:
                continue
            frames = page.locator(f"#{sid} > .frame")
            for i in range(frames.count()):
                frame = frames.nth(i)
                over = frame.evaluate("f => { const w = f.querySelector('.w1440'); return [w.scrollWidth - 1440, [...w.querySelectorAll('*')].filter(e => e.scrollWidth > e.clientWidth + 1 && getComputedStyle(e).overflowX === 'visible' && e.clientWidth > 0).length]; }")
                frame.screenshot(path=args.out / f"{sid}-{i}.png")
                print(f"{sid}-{i}: frame-overflow={over[0]}px clipped-children={over[1]}")
        for name in ("overview", "type-A", "baseline", "icons"):
            page.locator(f"#{name}").screenshot(path=args.out / f"page-{name}.png")
        print("js errors:", errors)
        print("non-file requests:", external)
        browser.close()


if __name__ == "__main__":
    main()
