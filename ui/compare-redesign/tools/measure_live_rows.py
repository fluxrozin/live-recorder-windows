"""稼働中セッションの行を、実テンプレート（`_dash_sessions.html`）と実CSSで描いて幅ごとに測る（開発用）。

架空データでは録画処理を起動しないため稼働中の行が出ない。製品の Jinja 環境で架空の稼働中行を描き、
実ダッシュボードの sessions 領域へ差し込んで、名前列の幅・数値列の段・横あふれを測る。

    uv run --locked python ui/compare-redesign/tools/measure_live_rows.py <未作成または既存の専用ルート> [--shots <撮影先>]
"""

import argparse
import asyncio
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from live_recorder_windows.database import open_database
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service

REPO = Path(__file__).resolve().parents[3]
WIDTHS = (1440, 1366, 1280, 1250, 1180, 1101, 1024, 853, 683, 512, 390, 320)


def fake_rows():
    now = datetime.now(UTC)
    names = [("sora_hinata", "tiktok", "auto", 47, 1_363_000_000, 1284),
             ("very_long_streamer_identifier_for_layout_check", "tiktok", "instant", 118, 3_414_000_000, 2031),
             ("kaede_mori", "twitcasting", "auto", 12, 354_000_000, 312)]
    rows = []
    for i, (acc, plat, mode, mins, size, cmts) in enumerate(names):
        started = now - timedelta(minutes=mins)
        rows.append({
            "id": f"{i + 1:02x}" * 16, "account": acc, "platform": plat, "mode": mode, "registered": True,
            "title": "架空の配信タイトル（長い題名の折返しも確認する）" if i == 1 else "", "started": started,
            "elapsed": timedelta(minutes=mins).total_seconds(), "recording": True, "stopping": False,
            "comment_state": "active", "broadcast_id": i + 1, "broadcast_ended": False,
            "size_bytes": size, "comments": cmts,
        })
    return rows


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("root", type=Path)
    p.add_argument("--shots", type=Path)
    a = p.parse_args()
    root = a.root.resolve()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    if not root.exists():
        prepare_dedicated(REPO, root, port)
    target = Target.resolve(root)
    _, settings = target.load()
    port = int(settings["server"]["web_port"])  # 既存ルートは作成時のポートで Host 検査される
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
    server = uvicorn.Server(uvicorn.Config(service.app, host="127.0.0.1", port=port, lifespan="off", access_log=False))
    server.install_signal_handlers = lambda: None

    def run() -> None:
        async def serve() -> None:
            service.events.loop = asyncio.get_running_loop()
            await server.serve()
        asyncio.run(serve())

    threading.Thread(target=run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    html = service.web.env.get_template("_dash_sessions.html").render(
        rows=fake_rows(), failures=[], system={"media_ready": True, "twitcasting": True, "models": []})
    try:
        with sync_playwright() as pw:
            b = pw.chromium.launch(channel="msedge")
            page = b.new_page(viewport={"width": 1440, "height": 900})
            page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
            page.wait_for_timeout(600)
            # 自動更新で差し込みが置き換わらないよう、測定中は sessions 領域の取得元を外す。
            page.evaluate("""(html) => { const r = document.querySelector('[data-region=sessions]');
                r.removeAttribute('data-on'); r.innerHTML = html; }""", html)
            for w in WIDTHS:
                page.set_viewport_size({"width": w, "height": 900})
                page.wait_for_timeout(150)
                m = page.evaluate("""() => {
                  const rows = [...document.querySelectorAll('[data-region=sessions] .rich-row')];
                  const r = rows[0], main = r.querySelector('.rich-main'), trio = r.querySelector('.trio');
                  const list = r.parentElement.getBoundingClientRect().width;
                  return {list: Math.round(list), name: Math.round(main.getBoundingClientRect().width),
                          trioBelow: trio.getBoundingClientRect().top >= main.getBoundingClientRect().bottom - 1,
                          trioLeft: Math.round(trio.getBoundingClientRect().left - main.getBoundingClientRect().left),
                          over: document.documentElement.scrollWidth - document.documentElement.clientWidth};
                }""")
                print(f"{w}px: 一覧 {m['list']}px 名前列 {m['name']}px 数値列{'2段目' if m['trioBelow'] else '同じ段'}"
                      f"（名前からの左ずれ {m['trioLeft']}px） 横あふれ {m['over']}px")
                if a.shots and w in (1440, 1250, 1101, 1024, 390):
                    a.shots.mkdir(parents=True, exist_ok=True)
                    page.locator("[data-region=sessions]").screenshot(path=a.shots / f"live-rows-{w}.png")
            b.close()
    finally:
        server.should_exit = True
        engine.dispose()


if __name__ == "__main__":
    main()
