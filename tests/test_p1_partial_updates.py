"""統合レビュー P1（U-1・U-2・U-3・C-1）の回帰試験。"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from starlette.testclient import TestClient

from live_recorder_windows.capture import Broadcast
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import segments
from live_recorder_windows.external import Budget
from live_recorder_windows.runtime import prepare_dedicated
from live_recorder_windows.twitcasting import TwitCasting
from test_extended_ass_stage2 import SAMPLE_SRT, _make_service, _seed_segment
from test_web import wait_for


# ---------------------------------------------------------------- C-1
def _collect_twitcasting(tmp_path, live_flags, *, grace, end_after=None):
    created = int(datetime.now(UTC).timestamp())
    calls = {"live": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if "current_live" in str(req.url):
            calls["live"] += 1
            index = min(calls["live"], len(live_flags)) - 1
            return httpx.Response(200, json={"movie": {
                "id": "777", "is_live": live_flags[index], "is_protected": False,
                "is_membership": False, "is_premier": False, "title": "tc", "created": created,
            }})
        return httpx.Response(200, json={
            "movie_id": "777", "all_count": 1,
            "comments": [{"id": "1", "message": "m", "created": created, "from_user": {"screen_id": "viewer", "name": "Viewer"}}],
        })

    _, settings = read_toml(Path("config.toml"))
    settings["monitoring"]["twitcasting_min_gap_seconds"] = 0
    settings["monitoring"]["end_grace_seconds"] = grace
    settings["comments"]["twitcasting"]["twitcasting_comment_poll_seconds"] = 0.01
    budget = Budget(tmp_path / "budget.sqlite3")
    grant = SimpleNamespace(account="bob", expires=time.time() + 120, api_requests=1000)

    class Stop(threading.Event):
        """end_after 回の確認で試験側が収集を終える。収集側が set() した回数も数える。"""

        collector_sets = 0

        def set(self):
            self.collector_sets += 1
            super().set()

        def is_set(self):
            return super().is_set() or (end_after is not None and calls["live"] >= end_after)

    stop = Stop()
    movie = Broadcast("twitcasting", "bob", "777", "tc")
    with httpx.Client(base_url="https://apiv2.twitcasting.tv", transport=httpx.MockTransport(handler)) as client:
        adapter = TwitCasting(client, budget, grant, settings)
        adapter.collect(movie, lambda _events: None, datetime.fromtimestamp(created - 5, UTC), time.monotonic() + 60, stop)  # 締切は保険
    return calls["live"], stop.collector_sets


def test_comments_recheck_official_api_every_poll_during_the_end_grace(tmp_path):
    """終了を一度見たあとの猶予中は、毎回確かめ直す。LIVE へ戻れば収集を続け、猶予後も確かめずに打ち切らない。"""
    # 確認の間隔は0.01秒以上あるので、10回目は猶予0.03秒を過ぎている。
    checks, collector_sets = _collect_twitcasting(tmp_path, [False, True], grace=0.03, end_after=10)
    assert checks >= 10
    assert collector_sets == 0  # 収集側からは打ち切らない


def test_comments_still_end_after_the_grace_when_the_broadcast_really_ended(tmp_path):
    checks, collector_sets = _collect_twitcasting(tmp_path, [False], grace=0.03)
    assert collector_sets == 1  # 締切を待たず、猶予後に収集側が終える
    assert checks >= 2  # 猶予中も確かめている


# ---------------------------------------------------------------- U-2・U-3（HTML）
def test_comment_mode_partial_url_pins_seg_all_even_without_a_valid_segment(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18291)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "b" * 32).values(state="held"))
        client = TestClient(service.app, base_url="http://127.0.0.1:18291")
        tl = "/recordings/" + "a" * 32 + "/timeline"
        html = client.get(tl).text
        assert 'data-region="tl-rows"' in html
        data_src = html.split('data-region="tl-rows" data-src="', 1)[1].split('"', 1)[0]
        assert "seg=all" in data_src
        # 区間が確定しても、同じ URL の部分取得はコメント原文のまま（区間の cue 表を返さない）
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "b" * 32).values(state="valid"))
        partial = client.get(data_src.replace("&amp;", "&"))
        assert partial.status_code == 200
        assert "data-speech-preview" not in partial.text and "data-cue=" not in partial.text and "data-sample-toggle" not in partial.text
        # 確定後に開き直した画面は区間の時系列になる（固定は部分更新の URL だけ）
        assert "seg=all" not in client.get(tl).text.split('data-region="tl-rows" data-src="', 1)[1].split('"', 1)[0]
    finally:
        engine.dispose()


def test_list_partials_carry_counts_and_pages_expose_their_targets(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18292)
    try:
        client = TestClient(service.app, base_url="http://127.0.0.1:18292")
        # 配信者：各切替の件数は一覧の部分HTMLから合わせる
        streamers_page = client.get("/streamers").text
        assert 'href="/streamers?view=monitored" data-view="monitored"' in streamers_page
        assert 'data-view-count="monitored"' in streamers_page and 'data-view-count="live"' in streamers_page
        part = client.get("/partials/streamers").text
        assert 'class="lst"' in part and "data-view-counts=" in part
        # 録画：見出しの件数（全体・問題あり・処理中）は、一覧の部分HTMLの data-* から合わせる
        recordings_page = client.get("/recordings").text
        assert 'id="rec-head"' in recordings_page
        assert "data-head-total" in recordings_page
        for key in ("attention", "active"):
            assert f'data-count-key="{key}"' in recordings_page
        rec_part = client.get("/partials/recordings").text
        assert "data-list-counts" in rec_part and "data-head=" in rec_part and "data-counts=" in rec_part
    finally:
        engine.dispose()


# ---------------------------------------------------------------- U-1・U-3（実ブラウザ）
def test_streamer_partial_refresh_keeps_selection_and_updates_header_counts(tmp_path, browser_port):
    import uvicorn
    from playwright.sync_api import expect, sync_playwright

    from live_recorder_windows.database import open_database
    from live_recorder_windows.runtime import Target
    from live_recorder_windows.server import Service
    from live_recorder_windows.streamers import create_streamer, update_streamer

    port = browser_port
    root = tmp_path.resolve() / "ui_p1_streamers"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    s1 = create_streamer(engine, platform="tiktok", identifier="p1_one", display_name="One")
    s2 = create_streamer(engine, platform="tiktok", identifier="p1_two", display_name="Two")
    update_streamer(engine, s1["id"], monitoring_enabled=True)
    update_streamer(engine, s2["id"], monitoring_enabled=True)
    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
    uv_server = uvicorn.Server(uvicorn.Config(service.app, host="127.0.0.1", port=port, lifespan="off", access_log=False, timeout_graceful_shutdown=3))
    uv_server.install_signal_handlers = lambda: None

    def _run_server() -> None:
        async def _serve() -> None:
            service.events.loop = asyncio.get_running_loop()
            await uv_server.serve()

        asyncio.run(_serve())

    thread = threading.Thread(target=_run_server, daemon=True)
    thread.start()
    try:
        wait_for(lambda: uv_server.started, 10, "uvicorn server did not start")
        with sync_playwright() as p:
            browser = None
            for kwargs in ({"channel": "chrome", "args": ["--no-sandbox"]}, {"channel": "msedge", "args": ["--no-sandbox"]}, {}):
                try:
                    browser = p.chromium.launch(**kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                page = browser.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.set_viewport_size({"width": 1440, "height": 900})  # 一覧とパネルを並べる幅
                page.goto(f"http://127.0.0.1:{port}/streamers/{s1['id']}", wait_until="networkidle")
                row = page.locator(f'.lrows .li[data-sid="{s1["id"]}"]')
                expect(row).to_have_attribute("aria-current", "true")
                monitored = page.locator('[data-view-count="monitored"]')
                assert monitored.inner_text() == "2"
                tab = page.locator('a[data-view="monitored"]')
                tab.click()
                expect(tab).to_have_attribute("aria-current", "true")
                rows = page.locator(".lrows > .li")
                expect(rows).to_have_count(2)
                # 通知後の再取得で一覧が書き換わっても、選択行の表示は残る。
                update_streamer(engine, s1["id"], display_name="One renamed")
                service.events.notify("streamers")
                expect(row).to_contain_text("One renamed", timeout=8000)
                assert row.get_attribute("aria-current") == "true"
                assert "cur" in (row.get_attribute("class") or "").split()
                # 監視 OFF：見出し・切替の件数も合わせる
                update_streamer(engine, s2["id"], display_name="Two renamed", monitoring_enabled=False)
                service.events.notify("streamers")
                expect(monitored).to_have_text("1", timeout=8000)
                expect(rows).to_have_count(1)
                assert row.get_attribute("aria-current") == "true"
                assert "cur" in (row.get_attribute("class") or "").split()
                expect(page.locator('[data-view-count="off"]')).to_have_text("1")
                page.locator('a[data-view=""]').press("Enter")
                expect(rows).to_have_count(2)
                page.set_viewport_size({"width": 1024, "height": 768})
                page.goto(f"http://127.0.0.1:{port}/streamers?q=p1_&platform=tiktok")
                tab.press("Enter")
                expect(page).to_have_url(f"http://127.0.0.1:{port}/streamers?q=p1_&platform=tiktok&view=monitored")
                expect(rows).to_have_count(1)
                expect(row).to_be_visible()
                row.locator('[data-toggle="mon"]').press("Space")
                expect(monitored).to_have_text("0", timeout=8000)
                expect(page.get_by_text("条件に合う配信者はいません")).to_be_visible()
                page.set_viewport_size({"width": 390, "height": 844})
                expect(tab).to_be_in_viewport()
                page.locator('a[data-view="off"]').click()
                expect(rows).to_have_count(2)
                tab.click()
                expect(tab).to_have_attribute("aria-current", "true")
                expect(rows).to_have_count(0)
                # 未紐付けのプロファイルも同名の別人と区別して開ける。
                first = service.voices.create("同名", s1["id"])
                service.voices.unlink(s1["id"])
                service.voices.create("同名", s2["id"])
                page.goto(f"http://127.0.0.1:{port}/streamers")
                page.locator('a[data-view="profiles"]').click()
                profiles = page.locator(".profile-row")
                expect(profiles).to_have_count(2)
                unlinked = profiles.filter(has_text="アカウント未紐付け")
                expect(unlinked).to_have_count(1)
                expect(profiles.filter(has_text="@p1_two")).to_have_count(1)
                unlinked.press("Enter")
                expect(page.locator(".pn")).to_have_attribute("data-profile", first)
                expect(page.locator("#pn-add-account")).to_be_visible()
                page.keyboard.press("Escape")
                expect(unlinked).to_be_focused()
                page.set_viewport_size({"width": 1440, "height": 900})
                unlinked.click()
                expect(unlinked).to_have_attribute("aria-current", "true")
                expect(page.locator("#sel-hidden")).to_be_hidden()
                page.locator("#pn-add-account").select_option(str(s1["id"]))
                page.locator("[data-profile-add]").click()
                expect(profiles.filter(has_text="@p1_one")).to_have_count(1)
                expect(unlinked).to_have_count(0)
                assert not errors
            finally:
                browser.close()
    finally:
        uv_server.should_exit = True
        thread.join(timeout=10)
        engine.dispose()
