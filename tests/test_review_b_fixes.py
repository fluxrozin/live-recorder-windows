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
        # RB-3：サイドバーのメーターは画面の描画・部分更新ごとに容量を集計し直さない。
        for path in ("/", "/streamers", "/partials/shell/side", "/partials/shell/side", "/recordings"):
            assert client.get(path).status_code == 200
        assert len(calls) == 1
        # 保存先の条件（最低空き容量）が変われば読み直す。
        service.settings["storage"]["min_free_gib"] += 1
        assert client.get("/partials/shell/side").status_code == 200
        assert len(calls) == 2

        # RB-4：録画中のセッションは録画一覧に載らないため、ナビの件数にも数えない。
        with engine.begin() as connection:
            connection.execute(sessions.update().where(sessions.c.id == ui_fixture.STRESS_SESSION).values(
                ended_at=None, recording_state="active",
            ))
        listed = int(re.search(r'<span class="muted head-meta"[^>]*>([\d,]+)件</span>', client.get("/recordings").text).group(1).replace(",", ""))
        side = client.get("/partials/shell/side").text
        assert int(re.search(r'data-nav-film="(\d+)"', side).group(1)) == listed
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
        assert "data-elapsed-from=" in page and '<span class="k">経過 <span class="live-mark">LIVE</span></span>' in page
        for key, value in (("received", "7"), ("duplicates", "1"), ("saved", "6")):
            assert f'data-live-{key}="{sid}">{value}<' in page
        assert page.count(f'data-live-comments="{sid}"') == 1  # 数値の帯のコメント（右の列は受信・重複除外・保存）
        assert "範囲外" not in page
        metrics = client.get("/partials/live-metrics").json()["sessions"]
        row = next(r for r in metrics if r["id"] == sid)
        assert (row["received"], row["duplicates"], row["saved"]) == ("7", "1", "6")
        assert row["last_received"].endswith(":11:27") and f'data-live-last-received="{sid}"' in page

        # 停止の受付中は、「詳細」のコメント収集も帯と同じく終了中と出す。
        recorder.active[sid].stopping = True
        page = client.get(f"/recordings/{sid}").text
        assert "<small>終了中</small>" in page  # 数値の帯のコメント（2026-12-15 AB 共通）
        recorder.active[sid].stopping = False

        # 確定後（稼働中でなくなったら）は、従来どおり確定区間の長さと割当ての結果を出す。
        recorder.active.pop(sid)
        page = client.get(f"/recordings/{sid}").text
        text = " ".join(re.sub(r"<[^>]+>", " ", page).split())
        assert '<span class="k">長さ</span>' in page and "受信 7 → 重複除外 1" in text and "保存 6" in text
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
    from playwright.sync_api import sync_playwright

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

                # RB-1：削除の成功応答のあと、一覧（開いたときの絞り込み付き）へ戻る。媒体は消さないよう応答だけ差し替える。
                page.route(f"**/api/v1/sessions/{sid}", lambda route: route.fulfill(json={"deleted": True})
                           if route.request.method == "DELETE" else route.continue_())
                page.goto(f"{base}/recordings/{sid}?page=1&q=mizuki", wait_until="networkidle")
                page.evaluate("() => document.querySelector('#archive-del-dialog').showModal()")
                page.locator("#ad-submit").click()
                page.wait_for_url(re.compile(r"/recordings\?.*q=mizuki"), timeout=5000)
                assert errors == []

                # RB-2：補正のプレビューは、絞り込みフォームの送信（検索の自動送信）でも保たれる。
                page.goto(f"{base}/recordings/{sid}/timeline?seg={sid}", wait_until="networkidle")
                page.get_by_role("button", name="作業する").click()
                page.locator('details[data-tool="sync"] > summary').click()
                page.locator(f'[data-sync-offset="{sid}"]').fill("1200")
                with page.expect_response(lambda r: "sync_offset_ms=1200" in r.url):
                    page.locator(f'[data-preview-offset="{sid}"]').click()
                assert page.locator("form.viewer-filter input[name='sync_offset_ms']").input_value() == "1200"
                page.locator("#cue-q").fill("x")
                page.wait_for_url(re.compile(r"sync_offset_ms=1200"), timeout=5000)
                assert "未保存の補正" in page.locator("[data-region='subtitle-cues']").inner_text()
                assert errors == []

                # 任意改善：タイムライン・ログのタブでも、最後に開いた録画一覧（条件付き）へ戻れる。
                page.goto(f"{base}/recordings?q=mizuki", wait_until="networkidle")
                for tab in ("timeline", "logs"):
                    page.goto(f"{base}/recordings/{sid}/{tab}", wait_until="networkidle")
                    back = page.locator(f'[data-recordings-back="{sid}"]')
                    assert back.is_visible() and back.get_attribute("href") == f"/recordings?q=mizuki#recording-{sid}"
                # 一覧を経ずに開いた新しいタブ（セッションが空）では出さない。
                fresh = browser.new_page()
                fresh.goto(f"{base}/recordings/{sid}/timeline", wait_until="networkidle")
                assert fresh.locator(f'[data-recordings-back="{sid}"]').is_hidden()
                fresh.close()

                # 任意改善：配信者パネルの読込中に Esc で閉じたら、読込が終わっても開き直さない。
                held = []
                page.goto(f"{base}/streamers", wait_until="networkidle")
                page.route("**/partials/streamers/*/panel", lambda route: held.append(route))  # 応答を保留する
                page.locator("#streamers-tbody [data-panel-open]").first.click()
                for _ in range(100):
                    if held:
                        break
                    page.wait_for_timeout(50)
                assert held, "panel request was not issued"
                page.keyboard.press("Escape")
                with page.expect_response("**/partials/streamers/*/panel"):
                    held[0].continue_()
                page.wait_for_timeout(300)
                assert page.locator("#streamer-panel").is_hidden() and "/streamers/" not in page.url
                assert errors == []
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        engine.dispose()
