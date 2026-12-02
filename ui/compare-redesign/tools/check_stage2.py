"""第2段階の比較ページの軽量確認（開発用）：案×画面×幅（字幕は一覧／ビューワー）を切り替えて撮影し、横あふれ・JS例外を調べる。

    uv run --locked python ui/compare-redesign/tools/check_stage2.py ui/compare-redesign/stage2/index.html <撮影先> [--cid A-1] [--screen sub] [--w 1440]
"""

import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright

CIDS = ["A-1", "A-2", "A-3", "A-4", "A-5"]
SCREENS = ["dash", "stm", "set", "rec", "sub"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("html", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--cid", nargs="*", default=CIDS)
    parser.add_argument("--screen", nargs="*", default=SCREENS)
    parser.add_argument("--w", nargs="*", default=["1440", "1024"])
    parser.add_argument("--extra", action="store_true", help="5案並列・BASELINE・部品見本も撮る")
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
        page = browser.new_page(viewport={"width": 1560, "height": 1000})
        errors, external = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("request", lambda r: external.append(r.url) if not r.url.startswith(("file:", "data:")) else None)
        page.goto(args.html.resolve().as_uri(), wait_until="load")
        page.add_style_tag(content=".ctl{position:static!important}")
        page.emulate_media(reduced_motion="reduce")
        bad = page.evaluate("""[...document.querySelectorAll('a[href^="#"]')].map(a=>a.getAttribute('href')).filter(h=>h.length>1&&!document.getElementById(h.slice(1)))""")
        print("broken anchors:", bad)

        def click(group, attr, value):
            page.click(f'#{group} button[{attr}="{value}"]')

        for w in args.w:
            click("t-w", "data-w", w)
            for cid in args.cid:
                click("t-cid", "data-cid", cid)
                for scr in args.screen:
                    click("t-scr", "data-screen", scr)
                    modes = ["list", "viewer"] if scr == "sub" else [None]
                    for mode in modes:
                        if mode:
                            click("t-vs", "data-vs", mode)
                        page.wait_for_timeout(120)
                        frame = page.locator(".cand.on .frame.on")
                        over = frame.evaluate("f => { const w = f.querySelector('.w1440'); return [w.scrollWidth - w.clientWidth, document.documentElement.scrollWidth - document.documentElement.clientWidth]; }")
                        name = f"{cid}-{scr}{'-' + mode if mode else ''}-{w}"
                        frame.screenshot(path=args.out / f"{name}.png")
                        print(f"{name}: inner-overflow={over[0]}px page-overflow={over[1]}px")
        if args.extra:
            click("t-w", "data-w", "1440")
            click("t-scr", "data-screen", "dash")
            click("t-cid", "data-cid", "all")
            page.wait_for_timeout(400)
            page.locator("#parallel").screenshot(path=args.out / "parallel-dash.png")
            click("t-cid", "data-cid", "BASELINE")
            page.locator("#baseline").screenshot(path=args.out / "baseline-dash.png")
        print("js errors:", errors)
        print("non-file requests:", external)
        browser.close()


if __name__ == "__main__":
    main()
