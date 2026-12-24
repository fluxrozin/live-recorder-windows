"""画面再設計の独立横断レビュー（再設計B・beta.4）の回帰。"""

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
        listed = int(re.search(r'id="rec-head"><span data-head-total>([\d,]+)件<', client.get("/recordings").text).group(1).replace(",", ""))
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

    # ブラウザーの強制切断と重なると asyncio（Windows）が接続数を戻さず、終了待ちが終わらない。製品と同じく期限を付ける。
    config = uvicorn.Config(service.app, host="127.0.0.1", port=service.settings["server"]["web_port"],
                            lifespan="off", access_log=False, timeout_graceful_shutdown=3)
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


@pytest.fixture
def review_page(tmp_path, browser_port):
    from playwright.sync_api import Error, sync_playwright

    service, engine = _service(tmp_path, browser_port)
    server, thread = _serve(service)
    try:
        with sync_playwright() as pw:
            for channel in ("chrome", "msedge", None):
                try:
                    browser = pw.chromium.launch(channel=channel)
                    break
                except Error:
                    continue
            else:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                context = browser.new_context(base_url=f"http://127.0.0.1:{browser_port}")
                page = context.new_page()
                page.set_default_timeout(6000)
                yield page
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        engine.dispose()


def test_speech_retry_reports_actual_counts(review_page):
    from playwright.sync_api import expect

    page = review_page
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/system", wait_until="domcontentloaded")
    expect(page.locator("body[data-ready]")).to_have_count(1)
    results = iter([
        {"queued": 0, "skipped": 2, "reason": "拡張ASSの待機中・生成中"},
        {"queued": 1, "skipped": 1, "reason": "停止処理中"},
    ])
    # 3回目は専用DBの失敗2件を実際に受け付ける（推論ワーカーは起動しない）。
    expect(page.locator("#retry-failed-speech")).to_contain_text("2 件")
    page.route("**/api/v1/speech/retry-failed", lambda route: route.fulfill(status=202, json=next(results)), times=2)
    for expected in (
        "再試行を受け付けた区間はありません。2件を見送りました（拡張ASSの待機中・生成中）",
        "再試行を1件受け付けました。1件を見送りました（停止処理中）",
        "再試行を2件受け付けました",
    ):
        page.locator("#retry-failed-speech").click()
        page.locator("#sr-submit").click()
        notice = page.locator("#toasts .toast").last
        expect(notice).to_have_text(expected)
        assert notice.evaluate("el => el.scrollWidth <= el.clientWidth")
        notice.click()
    expect(page.locator("#retry-failed-speech")).to_have_count(0)
    assert not errors


def test_pack_choice_survives_settings_refresh(review_page, monkeypatch):
    from playwright.sync_api import expect

    from live_recorder_windows.webui.presenters import settings

    # 更新時に別のパックが選択可能・既定ONになっても、未送信の選択に加えない。
    original = settings.models
    eligible = False

    def models(web):
        view = original(web)
        alignment = next(p for p in view["packs"] if p["id"] == "alignment")
        alignment.update(eligible=eligible, checked=eligible)
        return view

    monkeypatch.setattr(settings, "models", models)
    page = review_page
    page.goto("/settings", wait_until="networkidle")
    pack = page.locator('[data-pack="speech_core"]')
    alignment = page.locator('[data-pack="alignment"]')
    expect(alignment).to_be_disabled()
    pack.uncheck()
    eligible = True
    font = page.locator('[data-key="web.display_font"]')
    font.select_option("noto-sans-jp" if font.input_value() == "windows" else "windows")
    with page.expect_response("**/partials/settings/models"):
        page.locator("#save").click()
    expect(alignment).to_be_enabled()
    expect(alignment).not_to_be_checked()
    expect(pack).not_to_be_checked()


def test_search_waits_for_ime_commit(review_page):
    page = review_page
    page.goto("/recordings", wait_until="networkidle")
    field = page.locator("#rf-q")
    field.focus()
    cdp = page.context.new_cdp_session(page)
    cdp.send("Input.imeSetComposition", {"text": "てすと", "selectionStart": 3, "selectionEnd": 3})
    page.wait_for_timeout(750)  # 自動送信の待ち時間を超えても変換中なら移動しない
    assert page.url.endswith("/recordings")
    cdp.send("Input.insertText", {"text": "テスト"})
    page.wait_for_url("**/recordings?q=*")
    assert field.input_value() == "テスト"


def test_recording_filters_stay_open_while_choosing(review_page):
    from playwright.sync_api import expect

    page = review_page
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto("/recordings", wait_until="networkidle")
    pop = page.locator('details[data-view-id="rec-more"]')
    summary = pop.locator("summary")
    expect(pop).not_to_have_attribute("open", "")
    summary.click()
    # 続けて選べる：開き直したあとも開いたままで、選んだ欄にフォーカスが戻る
    for name, value in (("mode", "auto"), ("origin", "recording")):
        with page.expect_navigation():
            pop.locator(f'[name="{name}"]').select_option(value)
        expect(pop).to_have_attribute("open", "")
        expect(pop.locator(f'[name="{name}"]')).to_be_focused()
    assert "mode=auto" in page.url and "origin=recording" in page.url
    # Esc で閉じてボタンへ戻り、外側のクリックでも閉じる
    page.keyboard.press("Escape")
    expect(pop).not_to_have_attribute("open", "")
    expect(summary).to_be_focused()
    summary.click()
    expect(pop).to_have_attribute("open", "")
    page.locator("h1").click()
    expect(pop).not_to_have_attribute("open", "")
    # 外の条件を変えたとき・普通に開き直したときは開かない
    with page.expect_navigation():
        page.locator('form.rec-filters > select[name="platform"]').select_option("tiktok")
    page.wait_for_load_state("networkidle")
    expect(pop).not_to_have_attribute("open", "")
    page.reload(wait_until="networkidle")
    expect(pop).not_to_have_attribute("open", "")
    assert not errors


def test_log_detail_survives_refresh(review_page):
    from playwright.sync_api import expect

    page = review_page
    page.goto("/system/logs", wait_until="networkidle")
    copy = page.locator("#log-detail [data-log-copy]")
    copy.focus()
    row = page.locator("[data-log-pick]").first
    row.evaluate("el => el.dataset.beforeRefresh = '1'")
    with page.expect_response("**/partials/logs?*"):
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    expect(row).not_to_have_attribute("data-before-refresh", "1")
    expect(copy).to_be_focused()


def test_instant_check_keeps_url_private_and_reuses_unknown_request(review_page, monkeypatch):
    from playwright.sync_api import expect

    from live_recorder_windows.recorder import Recorder

    # 専用環境では監視を停止したまま、開始可否の表示だけを切り替える。録画要求はブラウザー内で遮断する。
    monkeypatch.setattr(Recorder, "availability", lambda self: (True, ""))
    page = review_page
    page.goto("/", wait_until="networkidle")
    page.locator('[data-open-dialog="url-dialog"]').click()
    url = "https://www.tiktok.com/@demo/live?token=synthetic-test"
    with page.expect_response("**/partials/url-check*") as preview:
        page.locator("#url-input").fill(url)
    response = preview.value
    assert response.ok and response.request.method == "POST"
    assert response.url.endswith("/partials/url-check") and "synthetic-test" not in response.text()
    assert page.request.get("/partials/url-check").status == 405
    assert page.request.post("/partials/url-check", data={"url": url}).status == 403

    starts, checks = [], []

    def start(route):
        body = route.request.post_data_json
        starts.append(body["request_id"])
        if "@other/" in body["url"]:
            route.fulfill(status=202, json={"state": "accepted", "session_id": "b" * 32})
        else:
            route.abort()

    def check(route):
        checks.append(route.request.url.split("/")[-1])
        if len(checks) <= 2:
            route.fulfill(status=404, json={})
        else:
            route.fulfill(json={"state": "accepted", "session_id": "a" * 32})

    page.route("**/api/v1/sessions/instant", start)
    page.route("**/api/v1/sessions/instant/*", check)
    submit = page.locator("#url-submit")
    submit.click()
    expect(submit).to_have_text("受付を確認する")
    expect(page.locator("#url-input")).to_be_editable()
    page.keyboard.press("Escape")
    # 別の欄、大小文字・クエリの違いがあっても、同じ対象には新しい要求を送らない。
    home = page.locator("#instant-url")
    home.fill("https://www.tiktok.com/@DEMO/live")
    page.locator("#instant-submit").click()
    expect(page.locator("#instant-err")).to_contain_text("未確認")
    assert len(starts) == 1 and checks == starts * 2
    home.fill("https://www.tiktok.com/@other/live")
    page.locator("#instant-submit").click()
    expect(home).to_have_value("")
    assert len(starts) == 2 and starts[0] != starts[1]
    page.locator('[data-open-dialog="url-dialog"]').click()
    expect(submit).to_have_text("受付を確認する")
    submit.click()
    expect(page.locator("#url-dialog")).not_to_be_visible()
    expect(page.locator("#toasts")).to_contain_text("録画の開始を受け付けました")
    expect(page.locator("#instant-submit")).to_be_enabled()
    assert len(starts) == 2 and checks == [starts[0]] * 3


def test_instant_lost_rejection_finds_active_recording_without_claiming_acceptance(review_page, monkeypatch):
    from playwright.sync_api import expect

    from live_recorder_windows.recorder import Active, Recorder, Rejected

    sid = "a" * 32
    calls = []

    def conflict(self, url, request_id):
        # 事前判定と開始の間に同じ対象の自動録画が予約された場合。
        calls.append(request_id)
        with self.lock:
            active = Active(sid, "tiktok", "demo", "auto", datetime.now(UTC), threading.Event())
            monkeypatch.setitem(self.active, sid, active)
        raise Rejected(409, "すでに録画中です", session_id=sid)

    def lose_rejection(route):
        assert route.fetch().status == 409
        route.abort()

    monkeypatch.setattr(Recorder, "availability", lambda self: (True, ""))
    monkeypatch.setattr(Recorder, "start_instant", conflict)
    page = review_page
    page.route("**/api/v1/sessions/instant", lose_rejection)
    page.goto("/", wait_until="networkidle")
    page.locator("#instant-url").fill("https://www.tiktok.com/@demo/live")
    for _ in range(2):
        with page.expect_response("**/api/v1/sessions/instant/*") as receipt:
            page.locator("#instant-submit").click()
        assert receipt.value.status == 404
        expect(page.locator("#instant-existing")).to_be_visible()
        expect(page.locator("#instant-existing")).to_have_attribute("href", f"/recordings/{sid}")
        expect(page.locator("#instant-err")).to_contain_text("未確認")
        expect(page.locator("#toasts")).not_to_contain_text("受け付けました")
    assert len(calls) == 1


def test_secret_response_belongs_to_original_card(review_page):
    from playwright.sync_api import expect

    page = review_page
    page.goto("/settings", wait_until="networkidle")
    cards = page.locator("[data-secret]:has([data-secret-set])")
    first, second = cards.nth(0), cards.nth(1)
    pending = []
    page.route("**/api/v1/credentials/*", lambda route: pending.append(route))
    first.locator("[data-secret-set]").click()
    page.locator("#sc-value").fill("dummy-first")
    with page.expect_request("**/api/v1/credentials/*"):
        page.locator("#sc-submit").click()
    page.keyboard.press("Escape")
    second.locator("[data-secret-set]").click()
    page.locator("#sc-value").fill("dummy-second")
    pending.pop().fulfill(json={"state": "stored"})
    expect(first.locator("[data-secret-set]")).to_have_text("置き換える…")
    expect(page.locator("#sc-value")).to_have_value("dummy-second")
    expect(second.locator("[data-secret-set]")).to_have_text("登録…")
    page.keyboard.press("Escape")
    delete = first.locator("[data-secret-delete]")
    page.route("**/api/v1/credentials/*", lambda route: route.fulfill(json={"state": "unset"}), times=1)
    delete.click()
    with page.expect_request("**/api/v1/credentials/*"):
        page.locator("#cf-ok").click()
    expect(delete).to_be_hidden()
    expect(first.locator("[data-secret-set]")).to_have_text("登録…")


def test_secret_lost_responses_reconcile_only_the_affected_card(review_page):
    from playwright.sync_api import expect

    page = review_page
    page.goto("/settings", wait_until="networkidle")
    cards = page.locator("[data-secret]:has([data-secret-set])")
    card, other = cards.nth(0), cards.nth(1)
    ref = card.get_attribute("data-secret")
    endpoint = f"/api/v1/credentials/{ref}"
    set_button = card.locator("[data-secret-set]")
    delete = card.locator("[data-secret-delete]")
    retry = card.locator("[data-secret-check]")
    message = card.locator("[data-secret-err]")
    writes = []

    def lose_response(route):
        assert route.fetch().ok  # 専用環境で実際に保存・削除を済ませ、応答だけを失う
        writes.append(route.request.method)
        route.abort()

    page.route("**" + endpoint, lose_response)
    for operation, state in (("register", "stored"), ("replace", "stored"), ("delete", "unset")):
        page.route("**" + endpoint + "/state", lambda route: route.fulfill(status=503), times=1)
        if operation == "delete":
            delete.click()
            page.locator("#cf-ok").click()
        else:
            set_button.click()
            page.locator("#sc-value").fill(f"dummy-{operation}")
            page.locator("#sc-submit").click()
        expect(retry).to_be_visible()
        expect(page.locator("#secret-dialog")).not_to_be_visible()
        expect(message).to_contain_text("未確認")
        expect(set_button).to_be_disabled()
        expect(delete).to_be_disabled()
        other.locator("[data-secret-set]").click()
        expect(page.locator("#sc-value")).to_have_value("")
        page.keyboard.press("Escape")
        with page.expect_response("**" + endpoint + "/state") as check:
            retry.click()
        assert check.value.json() == {"ref": ref, "state": state}
        expect(retry).to_be_hidden()
        expect(set_button).to_be_enabled()
        expect(set_button).to_have_text("登録…" if state == "unset" else "置き換える…")
        expect(message).to_contain_text("未確認")  # 設定の有無だけでは直前の置換の成否は分からない
        if state == "stored":
            expect(delete).to_be_visible()
            expect(delete).to_be_enabled()
        else:
            expect(delete).to_be_hidden()
    assert writes == ["PUT", "PUT", "DELETE"]


def test_closed_panel_does_not_block_freshness(review_page):
    from playwright.sync_api import expect

    page = review_page
    page.goto("/streamers/1", wait_until="networkidle")
    page.route("**/partials/streamers/1/panel", lambda route: route.fulfill(status=503))
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator("html")).to_have_attribute("data-stale", "true")
    page.keyboard.press("Escape")
    expect(page.locator("#pane")).to_be_hidden()
    expect(page.locator("html")).to_have_attribute("data-stale", "false")


def test_cancel_distinguishes_finished_and_different_run(review_page, monkeypatch):
    from playwright.sync_api import expect

    from live_recorder_windows.maintenance import StorageReconciler
    from live_recorder_windows.migration import StorageMigrator

    active = {"state": "running", "run_id": "a" * 32, "target_count": None, "started_at": None, "finished_at": None}
    monkeypatch.setattr(StorageReconciler, "latest", lambda self: active)
    monkeypatch.setattr(StorageMigrator, "latest", lambda self: active)
    page = review_page
    page.goto("/system")
    page.locator("body[data-ready]").wait_for()
    page.route("**/storage/reconcile/cancel?*", lambda route: route.fulfill(json={"cancelling": False, "result": None}))
    page.route("**/storage/migrations/cancel?*", lambda route: route.fulfill(json={
        "cancelling": False, "result": {"run_id": "b" * 32, "state": "running"},
    }))
    page.locator("#reconcile-cancel").click()
    expect(page.locator("#toasts")).to_contain_text("対象のストレージ照合はすでに終了")
    page.locator("#migration-cancel").click()
    expect(page.locator("#toasts")).to_contain_text("別の移行が実行中")
    expect(page.locator("#toasts")).not_to_contain_text("受け付けました")


def test_streamer_add_distinguishes_reactivation(review_page):
    from playwright.sync_api import expect

    page = review_page
    page.goto("/streamers", wait_until="networkidle")
    for restored, message in ((False, "配信者を追加しました"), (True, "配信者を再有効化しました")):
        page.locator('[data-open-dialog="add-dialog"]').first.click()
        page.locator("#sa-id").fill("demo_restore")
        expect(page.locator("#sa-rec")).to_be_enabled()
        page.locator("label").filter(has=page.locator("#sa-mon")).click()
        expect(page.locator("#sa-mon")).not_to_be_checked()
        with page.expect_response(lambda r: r.url.endswith("/api/v1/streamers") and r.request.method == "POST") as added:
            page.locator("#sa-submit").click()
        assert added.value.ok and added.value.json()["reactivated"] is restored
        expect(page.locator("#toasts")).to_contain_text(message)
        if not restored:
            sid = added.value.json()["id"]
            headers = {"Origin": page.evaluate("location.origin"),
                       "X-CSRF-Token": page.locator('meta[name="csrf-token"]').get_attribute("content")}
            assert page.request.delete(f"/api/v1/streamers/{sid}", headers=headers).ok


def test_sync_ignores_status_requested_before_save(review_page):
    from playwright.sync_api import expect

    page = review_page
    sid = ui_fixture.STRESS_SESSION
    page.goto(f"/recordings/{sid}/timeline?seg={sid}&mode=finish&step=sync", wait_until="networkidle")
    status = re.compile(r"/partials/timeline/.*[?&]part=status(&|$)")
    pending = []

    def delay_status(route):
        if pending:
            route.fulfill(status=503)
        else:
            pending.append(route)
            page.evaluate("document.body.dataset.statusHeld = '1'")

    page.route(status, delay_status)
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator("body")).to_have_attribute("data-status-held", "1")
    old = pending[0].fetch()
    assert old.ok and 'data-saved-offset="0"' in old.text()
    offset = page.locator("#sync-offset")
    offset.fill("1200")
    page.locator("[data-save-offset]").click()
    expect(page.locator("#sync-help")).to_contain_text("1,200 ms")
    with page.expect_response(lambda response: response.status == 503 and status.search(response.url)):
        pending[0].fulfill(response=old)
    expect(page.locator("html")).to_have_attribute("data-stale", "true")
    expect(offset).to_have_value("1200")
    expect(offset).to_have_attribute("data-base", "1200")
    expect(page.locator("#sync-help")).to_contain_text("1,200 ms")


@pytest.mark.parametrize("failure", ["lost", "truncated", "unavailable", "conflict"])
def test_sync_reconciles_before_another_save(review_page, failure):
    from playwright.sync_api import expect

    page = review_page
    sid = ui_fixture.STRESS_SESSION
    page.goto(f"/recordings/{sid}/timeline?seg={sid}&mode=finish&step=sync", wait_until="networkidle")
    status = re.compile(r"/partials/timeline/.*[?&]part=status(&|$)")
    writes = []

    def intercept_save(route):
        writes.append(route.request.post_data_json)
        if len(writes) > 1:
            route.continue_()
        elif failure == "unavailable":
            route.fulfill(status=503, json={})
        elif failure == "conflict":
            route.fulfill(status=409, json={"error": {"message": "別の操作で変更されました"}})
        else:
            assert route.fetch().json()["saved"]
            if failure == "lost":
                route.abort()
            else:
                route.fulfill(status=200, content_type="application/json", body='{"saved":')

    page.route("**/comment-sync", intercept_save)
    page.route(status, lambda route: route.fulfill(status=503))
    offset = page.locator("#sync-offset")
    save = page.locator("[data-save-offset]")
    note = page.locator('[data-notice="sync"]')
    shifts = page.locator("[data-use-timeline-shifts]")
    offset.fill("1200")
    shifts.press("Space")
    selected = shifts.is_checked()
    with page.expect_response(lambda r: r.status == 503 and status.search(r.url)):
        save.click()
    if failure == "conflict":
        expect(note).to_contain_text("別の操作")
    else:
        expect(note).to_contain_text("未確認")
    expect(save).to_be_disabled()
    save.evaluate("button => button.click()")
    assert len(writes) == 1
    if failure == "lost":
        offset.fill("2400")  # 再照合を待つ間の編集は残す
    page.unroute(status)
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    expect(save).to_be_enabled()
    saved = failure in ("lost", "truncated")
    expect(offset).to_have_attribute("data-base", "1200" if saved else "0")
    expect(offset).to_have_value("2400" if failure == "lost" else "1200")
    expect(shifts).to_have_attribute("data-base-shifts", str(int(selected if saved else not selected)))
    assert shifts.is_checked() == selected
    expect(page.locator("#sync-help")).to_contain_text("1,200 ms" if saved else "0 ms")
    assert len(writes) == 1
    offset.fill("2600")
    with page.expect_response("**/comment-sync") as result:
        save.click()
    assert result.value.ok and writes[-1]["expected_sync_offset_ms"] == (1200 if saved else 0)
    expect(offset).to_have_attribute("data-base", "2600")


def test_sync_reconciled_notice_tracks_other_tab(review_page):
    from playwright.sync_api import expect

    page = review_page
    sid = ui_fixture.STRESS_SESSION
    path = f"/recordings/{sid}/timeline?seg={sid}&mode=finish&step=sync"
    page.goto(path, wait_until="networkidle")
    offset = page.locator("#sync-offset")
    shifts = page.locator("[data-use-timeline-shifts]")
    note = page.locator('[data-notice="sync"]')

    def lose_response(route):
        assert route.fetch().json()["saved"]
        route.abort()

    page.route("**/comment-sync", lose_response, times=1)
    offset.fill("1200")
    page.locator("[data-save-offset]").click()
    expect(note).to_contain_text("1200 ms")
    expect(note).to_contain_text("未確認")
    expect(page.locator("[data-sync-dirty]")).to_be_hidden()

    second = page.context.new_page()
    second.goto(path, wait_until="networkidle")
    second.locator("#sync-offset").fill("2400")
    second.locator("[data-save-offset]").click()
    expect(offset).to_have_value("2400")
    expect(page.locator("#sync-help")).to_contain_text("2,400 ms")
    expect(note).to_contain_text("2400 ms")
    expect(note).not_to_contain_text("1200 ms")

    # 数値が変わらず、時間の飛びの補正だけが変わる場合も追従する。
    second_shifts = second.locator("[data-use-timeline-shifts]")
    second_shifts.press("Space")
    selected = second_shifts.is_checked()
    second.locator("[data-save-offset]").click()
    expect(shifts).to_be_checked(checked=selected)
    expect(note).to_contain_text("有効" if selected else "無効")
    expect(note).to_contain_text("未確認")
    expect(page.locator("[data-sync-dirty]")).to_be_hidden()

    offset.fill("2600")
    with page.expect_response("**/comment-sync") as result:
        page.locator("[data-save-offset]").click()
    assert result.value.ok and result.value.json()["saved"]
    payload = result.value.request.post_data_json
    assert payload["expected_sync_offset_ms"] == 2400
    assert payload["expected_use_timeline_shifts"] is selected
    expect(note).to_be_empty()


def test_sync_status_waits_for_save_after_browser_disconnect(review_page, monkeypatch):
    from playwright.sync_api import expect

    from live_recorder_windows.subtitles import SubtitlePipeline

    started, release = threading.Event(), threading.Event()
    original = SubtitlePipeline.save_comment_sync

    def delayed_save(self, *args, **kwargs):
        started.set()
        assert release.wait(10)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(SubtitlePipeline, "save_comment_sync", delayed_save)
    page = review_page
    sid = ui_fixture.STRESS_SESSION
    page.goto(f"/recordings/{sid}/timeline?seg={sid}&mode=finish&step=sync", wait_until="networkidle")
    page.evaluate("""() => {
        const send = window.fetch.bind(window);
        window.syncAbort = new AbortController();
        window.fetch = (url, options) => send(url, String(url).endsWith('/comment-sync')
            ? {...options, signal: window.syncAbort.signal} : options);
    }""")
    status = re.compile(r"/partials/timeline/.*[?&]part=status(&|$)")
    timer = threading.Timer(1.0, release.set)
    try:
        page.locator("#sync-offset").fill("1200")
        page.locator("[data-save-offset]").click()
        assert started.wait(3)
        with page.expect_response(status) as check:
            with page.expect_request(status):
                page.evaluate("window.syncAbort.abort()")
            timer.start()
        assert 'data-saved-offset="1200"' in check.value.text()
        expect(page.locator("#sync-offset")).to_have_attribute("data-base", "1200")
        expect(page.locator("[data-save-offset]")).to_be_enabled()
    finally:
        release.set()
        timer.cancel()


def test_sync_help_tracks_save_and_other_tab(review_page):
    from playwright.sync_api import expect

    page = review_page
    sid = ui_fixture.STRESS_SESSION  # 専用媒体の所有IDを登録した区間で、実際に補正値を保存する
    path = f"/recordings/{sid}/timeline?seg={sid}&mode=finish&step=sync"
    page.goto(path, wait_until="networkidle")
    second = page.context.new_page()
    second.goto(path, wait_until="networkidle")
    for tab, value in ((page, "1200"), (second, "2400")):
        tab.locator("#sync-offset").fill(value)
        with tab.expect_response("**/comment-sync") as save:
            tab.locator("[data-save-offset]").click()
        assert save.value.ok and save.value.json()["saved"], save.value.text()
        expect(tab.locator("#sync-help")).to_contain_text(f"{int(value):,} ms")
        other = second if tab == page else page
        expect(other.locator("#sync-help")).to_contain_text(f"{int(value):,} ms")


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
