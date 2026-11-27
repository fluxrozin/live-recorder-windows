"""比較ページの軽量確認（開発用）：横あふれ・JS例外・外部通信・アンカー導線をまとめて計測する。

使い方: python ui/compare/check_compare.py <比較ページURL> [Chromium実行ファイル]
製品の全適用WCAG検査ではない（採用後の正式UIで実施）。
"""

import json
import sys

from playwright.sync_api import sync_playwright

url = sys.argv[1]
exe = sys.argv[2] if len(sys.argv) > 2 else None
IDS = ["A1", "A2", "B1", "B2", "C1", "C2", "D1", "D2", "E1", "E2"]

with sync_playwright() as p:
    browser = p.chromium.launch(executable_path=exe) if exe else p.chromium.launch()
    result = {}
    for width in (1440, 1280):
        page = browser.new_page(viewport={"width": width, "height": 900})
        problems, external = [], []
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
        page.on("request", lambda r: external.append(r.url) if not r.url.startswith(url.rsplit("/", 1)[0]) else None)
        page.goto(url)
        page.wait_for_timeout(500)
        info = page.evaluate(
            """(ids) => {
              const doc = document.documentElement;
              const overflowFrames = [];
              document.querySelectorAll('.frame').forEach((f) => {
                if (f.scrollWidth > f.clientWidth + 1) overflowFrames.push(f.dataset.src || f.className);
                f.querySelectorAll('*').forEach((el) => {
                  const r = el.getBoundingClientRect(), p = f.getBoundingClientRect();
                  if (r.width && r.right > p.right + 2 * (p.width / f.offsetWidth)) overflowFrames.push((f.dataset.src||f.className) + ' > ' + el.className);
                });
              });
              return {
                pageOverflow: doc.scrollWidth > doc.clientWidth + 1,
                frames: document.querySelectorAll('[data-src]').length,
                clones: document.querySelectorAll('[data-clone] .frame').length,
                missingAnchors: ids.flatMap((i) => ['cand-' + i].concat(i.length === 2 ? ['type-' + i[0]] : [])).filter((a) => !document.getElementById(a)),
                overflowFrames: [...new Set(overflowFrames)].slice(0, 10),
                sections: ['overview', 'icons', 'recommend'].filter((a) => !document.getElementById(a)),
              };
            }""",
            IDS,
        )
        info.update(consoleErrors=problems, externalRequests=external)
        result[width] = info
        page.close()
    browser.close()
print(json.dumps(result, ensure_ascii=False, indent=1))
