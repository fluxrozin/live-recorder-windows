"""再設計Bの独立横断レビュー（対象 75b223b）の指摘 RB-1〜RB-5 の回帰。"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows.database import open_database, sessions
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service
from live_recorder_windows.web import SPEECH_LABEL, SRT_LABEL, subtitle_cell

REPO = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("ui_fixture", REPO / "scripts" / "ui_fixture.py")
ui_fixture = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(ui_fixture)


def _service(tmp_path: Path, port: int):
    root = tmp_path.resolve() / f"rb-{port}"
    prepare_dedicated(REPO, root, port)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    ui_fixture.seed(engine, rec, "stress")
    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
    return service, engine


def test_rb5_comment_srt_without_comments_counts_as_done():
    """コメントSRTの「対象なし」は生成待ちではない。完了と混ざっても「一部未生成」と出さない。"""
    assert subtitle_cell(["valid", "none"], SRT_LABEL) == {"cls": "ok", "text": "完了 2/2"}
    assert subtitle_cell(["none", "none"], SRT_LABEL)["text"] == SRT_LABEL["none"]
    # 「対象なし」と未生成が混ざるときは、全体を「対象なし」にせず未生成の区間があると示す。
    assert subtitle_cell(["none", None], SRT_LABEL) == {"cls": "none", "text": "一部未生成 1/2"}
    assert subtitle_cell([None, None], SRT_LABEL)["text"] == "未生成"
    # 録画詳細のファイル表は区間1つのコメントSRTの状態を出す。未生成を「対象なし」に見せない。
    from live_recorder_windows.web import subtitle_kind_cell, subtitle_matrix
    assert subtitle_kind_cell(None, "srt_list")["text"] == "未生成"
    assert subtitle_kind_cell("none", "srt_list") == {"cls": "none", "text": "対象なし"}
    # 録画一覧の「コメ」はコメントSRTの出力状態を見ない（2026-12-13 利用者決定）。
    assert subtitle_matrix({"srt_list": "valid", "speech_list": "", "ass_list": ""})[0]["text"] == "対象の動画なし"
    # 音声SRTの none は従来どおり未生成として数える。
    assert subtitle_cell(["valid", "none"], SPEECH_LABEL) == {"cls": "none", "text": "一部未生成 1/2"}


def test_rb3_rb4_shell_capacity_is_reused_and_nav_count_matches_list(tmp_path, monkeypatch):
    port = 18141
    service, engine = _service(tmp_path, port)
    try:
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{port}")
        web = service.web
        calls = []
        original = web.capacity
        monkeypatch.setattr(web, "capacity", lambda: calls.append(1) or original())
        # RB-3：ステータスドックの空き容量は画面の描画・部分更新ごとに集計し直さない。
        for path in ("/", "/streamers", "/partials/shell/dock", "/partials/shell/dock", "/recordings"):
            assert client.get(path).status_code == 200
        assert len(calls) == 1
        # 保存先の条件（最低空き容量）が変われば読み直す。
        service.settings["storage"]["min_free_gib"] += 1
        assert client.get("/partials/shell/dock").status_code == 200
        assert len(calls) == 2

        # RB-4：録画中のセッションは録画一覧に載らないため、ナビの件数にも数えない。
        with engine.begin() as connection:
            connection.execute(sessions.update().where(sessions.c.id == ui_fixture.STRESS_SESSION).values(
                ended_at=None, recording_state="active",
            ))
        listed = int(re.search(r'<p class="sub num" id="rec-head">([\d,]+)件</p>', client.get("/recordings").text).group(1).replace(",", ""))
        nav = client.get("/partials/shell/nav?active=recordings").text
        film = re.search(r'<a class="nav-a" href="/recordings"[^>]*>.*?<span class="nav-c num" aria-label="([\d,]+)件">', nav).group(1)
        assert int(film.replace(",", "")) == listed
        with engine.connect() as connection:
            assert connection.scalar(sa.select(sa.func.count()).select_from(sessions)) == listed + 1
    finally:
        engine.dispose()


def test_recording_detail_shows_live_progress_while_capturing(tmp_path):
    """実配信の確認で見つかった録画詳細の3点：取得中も経過・サイズをライブで出し、コメントの内訳を
    ライブ更新の対象にし、区間が未確定の間は「範囲外」を出さない。"""
    from live_recorder_windows.database import segments
    from live_recorder_windows.recorder import Active

    port = 18142
    service, engine = _service(tmp_path, port)
    sid = ui_fixture.STRESS_SESSION
    try:
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{port}")
        part = tmp_path / "capturing.ts"
        part.write_bytes(b"x" * 4096)
        with engine.begin() as connection:
            connection.execute(sessions.update().where(sessions.c.id == sid).values(
                ended_at=None, recording_state="active", comment_received=7, comment_duplicates=1, comment_saved=6,
                comment_last_received_at="2026-12-05T16:11:27+00:00",
            ))
            first = connection.scalar(sa.select(sa.func.min(segments.c.id)).where(segments.c.session_id == sid))
            connection.execute(segments.delete().where(segments.c.session_id == sid, segments.c.id != first))
            connection.execute(segments.update().where(segments.c.id == first).values(state="pending", temporary_path=str(part)))
            platform, account = connection.execute(sa.text(
                "select b.platform, b.account from sessions s join broadcasts b on b.id = s.broadcast_id where s.id = :sid"
            ), {"sid": sid}).one()
        recorder = service.recorder
        recorder.active[sid] = Active(sid, platform, account, "auto", datetime.now(UTC), threading.Event())

        page = client.get(f"/recordings/{sid}").text
        assert f'data-live-size="{sid}">4 KiB<' in page or f'data-live-size="{sid}">4.0 KiB<' in page
        # 見出しの経過は開始時刻から毎秒進める（data-elapsed-from）。ライブの値は live-metrics の JSON で書き換える。
        assert re.search(r'経過 <span data-elapsed-from="[^"]+">', page)
        assert 'data-region="live-metrics" data-src="/partials/live-metrics" data-on="metrics" data-json' in page
        for key, value in (("received", "7"), ("duplicates", "1")):
            assert f'data-live-{key}="{sid}">{value}<' in page
        assert f'data-live-saved="{sid}">6<' in page
        assert page.count(f'data-live-comments="{sid}"') == 1  # 取得中の帯のコメント件数
        assert "範囲外" not in page
        metrics = client.get("/partials/live-metrics").json()["sessions"]
        row = next(r for r in metrics if r["id"] == sid)
        assert (row["received"], row["duplicates"], row["saved"]) == ("7", "1", "6")
        assert row["last_received"].endswith(":11:27") and f'data-live-last-received="{sid}"' in page
        # ページ側の JSON の当てはめ：キーと data-live-* の対応
        # （onJson は名前ごとに1つ。登録は main.js の1か所だけ）
        sse = (REPO / "src/live_recorder_windows/webui/static/app/js/main.js").read_text(encoding="utf-8")
        assert 'regions.onJson("live-metrics",' in sse and "onJson" not in (REPO / "src/live_recorder_windows/webui/static/app/js/core/sse.js").read_text(encoding="utf-8")
        for attr, key in (("size", "size"), ("comments", "comments"), ("received", "received"), ("duplicates", "duplicates"),
                          ("saved", "saved"), ("last-received", "last_received")):
            assert f'["{attr}", "{key}"]' in sse

        # 停止の受付中は、見出しの停止ボタンを外す（二重に停止を送らない）。
        assert f'data-stop="{sid}"' in page
        recorder.active[sid].stopping = True
        head = client.get(f"/partials/recordings/{sid}/head").text
        assert f'data-stop="{sid}"' not in head
        recorder.active[sid].stopping = False

        # 確定後（稼働中でなくなったら）は、従来どおり確定区間の長さと割当ての結果を出す。
        recorder.active.pop(sid)
        page = client.get(f"/recordings/{sid}").text
        text = " ".join(re.sub(r"<[^>]+>", " ", page).split())
        assert "data-live-received" not in page, "live"
        assert "受信 → 重複を除外 → 保存" in text, "dt"
        assert "保存 7 → 1 → 破棄 12 → 6" in text  # 架空データの破棄12件も同じ行に出す
        assert "範囲外" in page
    finally:
        service.recorder.active.pop(sid, None)
        engine.dispose()


def test_manual_stop_suppression_ends_when_a_newer_broadcast_starts(tmp_path):
    """手動停止した配信は終了時刻が無いまま残る。同じ配信者の新しい配信が記録されたら、前の抑止は出さない。"""
    from live_recorder_windows.database import broadcasts
    from live_recorder_windows.web import suppressed_reasons

    engine = open_database(tmp_path / "suppress.sqlite3", 5000)
    try:
        now = datetime.now(UTC).isoformat()
        with engine.begin() as connection:
            connection.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="old", account="caster", title="",
                auto_suppressed_at=now, auto_suppressed_reason="manual_stop",
            ))
            assert suppressed_reasons(connection) == {("twitcasting", "caster"): "manual_stop"}
            connection.execute(broadcasts.insert().values(platform="twitcasting", external_id="new", account="caster", title=""))
            # 別の配信者の新しい配信は関係しない。
            connection.execute(broadcasts.insert().values(
                platform="tiktok", external_id="t1", account="other", title="",
                auto_suppressed_at=now, auto_suppressed_reason="ended_unconfirmed",
            ))
            assert suppressed_reasons(connection) == {("tiktok", "other"): "ended_unconfirmed"}
    finally:
        engine.dispose()


def _serve(service):
    import uvicorn

    config = uvicorn.Config(service.app, host="127.0.0.1", port=service.settings["server"]["web_port"], lifespan="off", access_log=False)
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None

    def run() -> None:
        async def serve() -> None:
            service.events.loop = asyncio.get_running_loop()
            await server.serve()

        asyncio.run(serve())

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise AssertionError("uvicorn server did not start")
        time.sleep(0.05)
    return server, thread


def test_rb1_rb2_archive_delete_returns_to_list_and_preview_offset_survives_filters(tmp_path, browser_port):
    from playwright.sync_api import expect, sync_playwright

    port = browser_port
    service, engine = _service(tmp_path, port)
    server, thread = _serve(service)
    base = f"http://127.0.0.1:{port}"
    sid = ui_fixture.DETAIL_SESSION
    try:
        with sync_playwright() as p:
            browser = None
            for launch_kwargs in ({"channel": "chrome", "args": ["--no-sandbox"]}, {"channel": "msedge", "args": ["--no-sandbox"]}, {}):
                try:
                    browser = p.chromium.launch(**launch_kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                page = browser.new_page()
                errors: list[str] = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))

                # RB-1：削除の成功応答のあと、このタブで最後に開いた録画一覧（絞り込み付き）へ戻る。媒体は消さないよう応答だけ差し替える。
                page.route(f"**/api/v1/sessions/{sid}", lambda route: route.fulfill(json={"deleted": True})
                           if route.request.method == "DELETE" else route.continue_())
                page.goto(f"{base}/recordings?q=mizuki", wait_until="networkidle")
                page.goto(f"{base}/recordings/{sid}", wait_until="networkidle")
                page.evaluate("() => document.querySelector('#archive-del-dialog').showModal()")
                page.locator("#ad-submit").click()
                page.wait_for_url(re.compile(r"/recordings\?.*q=mizuki"), timeout=5000)
                assert errors == []

                # RB-2：補正のプレビューは、絞り込みフォームの送信（検索の自動送信）でも保たれる。
                page.goto(f"{base}/recordings/{sid}/timeline?seg={sid}&mode=finish&step=sync", wait_until="networkidle")
                page.locator("#sync-offset").fill("1200")
                with page.expect_response(lambda r: "sync_offset_ms=1200" in r.url):
                    page.locator("[data-preview-offset]").click()
                assert page.locator("form.cmd input[name='sync_offset_ms']").input_value() == "1200"
                page.locator("form.cmd input[name='q']").fill("x")
                page.wait_for_url(re.compile(r"[?&]q=x"), timeout=5000)
                assert "sync_offset_ms=1200" in page.url
                expect(page.locator("#sync-offset")).to_have_value("1200")
                expect(page.locator("[data-sync-dirty]")).to_be_visible()  # 「未保存」の印
                assert errors == []

                # 任意改善：概要・字幕・ログのどのタブからも、最後に開いた録画一覧（条件付き）へ戻れる。
                page.goto(f"{base}/recordings?q=mizuki", wait_until="networkidle")
                for tab in ("", "/timeline", "/logs"):
                    page.goto(f"{base}/recordings/{sid}{tab}", wait_until="networkidle")
                    back = page.locator(f'[data-recordings-back="{sid}"]')
                    expect(back).to_have_attribute("href", f"/recordings?q=mizuki#recording-{sid}")
                # 一覧を経ずに開いた新しいタブ（セッションが空）では、条件なしの録画一覧へ戻る。
                fresh = browser.new_page()
                fresh.goto(f"{base}/recordings/{sid}/timeline", wait_until="networkidle")
                assert fresh.locator(f'[data-recordings-back="{sid}"]').get_attribute("href") == "/recordings"
                fresh.close()

                # 任意改善：配信者パネルの読込中に Esc で閉じたら、読込が終わっても開き直さない。
                held = []
                page.goto(f"{base}/streamers", wait_until="networkidle")
                page.route("**/partials/streamers/*/panel", lambda route: held.append(route))  # 応答を保留する
                page.locator(".lrows a[data-open-panel]").first.click()
                for _ in range(100):
                    if held:
                        break
                    page.wait_for_timeout(50)
                assert held, "panel request was not issued"
                page.keyboard.press("Escape")
                with page.expect_response("**/partials/streamers/*/panel"):
                    held[0].continue_()
                page.wait_for_timeout(300)
                assert page.locator("#wv.open").count() == 0 and "/streamers/" not in page.url
                assert errors == []
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        engine.dispose()

def test_long_streamer_name_stays_inside_the_panel(tmp_path, browser_port):
    """長い表示名の配信者でもパネルの中身がパネルの幅を押し広げず、ページが横にスクロールしない。
    見出しは2行まで折り返し、アカウント行の名前は1行で省略して、状態の印とボタンはパネルの中に残る。"""
    from playwright.sync_api import expect, sync_playwright

    port = browser_port
    service, engine = _service(tmp_path, port)
    server, thread = _serve(service)
    base = f"http://127.0.0.1:{port}"
    probe = """() => { const pane = document.querySelector('main aside.pane'); const r = pane.getBoundingClientRect();
      const inside = [...pane.querySelectorAll('.acc2 .bdg, .acc2 button, .pn-h button')]
        .every(el => { const b = el.getBoundingClientRect(); return b.width === 0 || (b.left >= r.left - 1 && b.right <= r.right + 1); });
      const h = pane.querySelector('#panel-title');
      return {page: document.documentElement.scrollWidth - innerWidth, pane: pane.scrollWidth - pane.clientWidth, inside,
              lines: Math.round(h.getBoundingClientRect().height / parseFloat(getComputedStyle(h).lineHeight)), title: h.title}; }"""
    try:
        with sync_playwright() as p:
            browser = None
            for launch_kwargs in ({"channel": "chrome", "args": ["--no-sandbox"]}, {"channel": "msedge", "args": ["--no-sandbox"]}, {}):
                try:
                    browser = p.chromium.launch(**launch_kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                page = browser.new_page()
                errors: list[str] = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                for width in (1440, 1280, 1110):
                    page.set_viewport_size({"width": width, "height": 900})
                    page.goto(f"{base}/streamers/14")
                    expect(page.locator("body[data-ready]")).to_have_count(1)
                    expect(page.locator("#panel-title")).to_contain_text("とても長い表示名")
                    got = page.evaluate(probe)
                    assert got["page"] <= 0 and got["pane"] <= 0, (width, got)
                    assert got["inside"], (width, got)
                    assert 1 <= got["lines"] <= 2 and "とても長い表示名" in got["title"], (width, got)
                    assert "とても長い表示名" in (page.locator(".acc2 .acc-t b").first.get_attribute("title") or "")
                assert errors == []
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        engine.dispose()

def test_secret_dialog_reveals_only_the_typed_value_and_masks_again_on_close(tmp_path, browser_port, caplog):
    """認証情報の入力欄は既定でマスク。目のボタンで入力中の値だけを表示でき、取消・Esc・保存で閉じると
    マスクに戻って空になる。架空の値は応答・ログ・URL・Storage に出ない（2026-12-18 利用者判断）。"""
    import logging

    from playwright.sync_api import expect, sync_playwright

    caplog.set_level(logging.DEBUG)
    fake = "fake-secret-for-test-7f3a"
    port = browser_port
    service, engine = _service(tmp_path, port)
    server, thread = _serve(service)
    base = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as p:
            browser = None
            for launch_kwargs in ({"channel": "chrome", "args": ["--no-sandbox"]}, {"channel": "msedge", "args": ["--no-sandbox"]}, {}):
                try:
                    browser = p.chromium.launch(**launch_kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                page = browser.new_page()
                errors: list[str] = []
                bodies: list[str] = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.on("response", lambda r: bodies.append(r.url) if r.ok and "json" in (r.headers.get("content-type") or "") and fake in r.text() else None)
                page.goto(f"{base}/settings")
                expect(page.locator("body[data-ready]")).to_have_count(1)
                opener, dialog = page.locator("[data-secret-set]").first, page.locator("#secret-dialog")
                value, reveal = page.locator("#sc-value"), page.locator("#sc-reveal")

                def masked_and_empty():
                    expect(value).to_have_attribute("type", "password")
                    expect(value).to_have_value("")
                    expect(reveal).to_have_attribute("aria-pressed", "false")
                    expect(reveal).to_have_attribute("aria-label", "入力した値を表示")  # 閉じたダイアログの中は名前の計算から外れる

                opener.click()
                masked_and_empty()
                expect(reveal).to_have_accessible_name("入力した値を表示")
                value.fill(fake)
                reveal.click()
                expect(value).to_have_attribute("type", "text")
                expect(reveal).to_have_attribute("aria-pressed", "true")
                expect(reveal).to_have_accessible_name("入力した値を隠す")
                expect(value).to_be_focused()  # ポインターで押したら入力欄へ戻る
                # キーボード：Tab でボタンへ、Space で隠し、Enter で再表示（フォーカスはボタンに残る）
                page.keyboard.press("Tab")
                expect(reveal).to_be_focused()
                page.keyboard.press("Space")
                expect(value).to_have_attribute("type", "password")
                page.keyboard.press("Enter")
                expect(value).to_have_attribute("type", "text")
                # 取消で閉じると、マスクに戻って空になる
                dialog.locator("[data-close]").click()
                expect(dialog).not_to_be_visible()
                masked_and_empty()
                opener.click()
                masked_and_empty()
                # Esc で閉じても同じ
                value.fill(fake)
                reveal.click()
                page.keyboard.press("Escape")
                expect(dialog).not_to_be_visible()
                masked_and_empty()
                # 表示したまま保存しても、閉じたらマスクに戻って空になる
                opener.click()
                value.fill(fake)
                reveal.click()
                with page.expect_response("**/api/v1/credentials/**") as saved:
                    page.locator("#sc-submit").click()
                assert saved.value.ok and fake not in saved.value.text()
                expect(dialog).not_to_be_visible()
                masked_and_empty()
                assert fake not in page.evaluate("() => location.href + JSON.stringify(localStorage) + JSON.stringify(sessionStorage)")
                assert fake not in page.goto(f"{base}/settings").text()
                assert bodies == [] and errors == []
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        engine.dispose()
    assert fake not in caplog.text
