import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import tomlkit

from live_recorder_windows.media import MediaTools
from live_recorder_windows.runtime import prepare_dedicated


def wait_for(check, timeout, message):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.2)
    pytest.fail(message)


def test_system_diagnosis_runs_off_event_loop_and_reuses_snapshot(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from fastapi import FastAPI

    from live_recorder_windows import web

    calls = []
    main_thread = threading.get_ident()

    def diagnose(_target):
        calls.append(1)
        assert threading.get_ident() != main_thread
        return {"status": "ok", "observed_at": "2026-01-01T00:00:00+00:00"}, 0

    monkeypatch.setattr(web.maint_svc, "diagnose", diagnose)
    service = SimpleNamespace(target=object(), app=FastAPI(), settings={"maintenance": {"disk_check_interval_seconds": 60}})
    ui = web.Web(service)

    async def check():
        first, second = await asyncio.gather(ui.diagnostic_snapshot(), ui.diagnostic_snapshot())
        assert first == second
        assert first["status"] == "ok"
        assert len(calls) == 1

    asyncio.run(check())


def test_live_rows_link_to_service_watch_page_only_for_supported_platforms():
    """録画中の行から視聴ページを新しいタブで開ける（未対応サービスでは出さない）。録画詳細・配信者パネルは test_ui_scenarios で確かめる。"""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from fastapi import FastAPI

    from live_recorder_windows import web
    from live_recorder_windows.webui.presenters import home

    env = web.Web(SimpleNamespace(app=FastAPI(), settings={"web": {"display_timezone": "Asia/Tokyo"}})).env
    assert web.watch_url("tiktok", "user_a") == "https://www.tiktok.com/@user_a/live"
    assert web.watch_url("twitcasting", "user_b") == "https://twitcasting.tv/user_b"
    assert web.watch_url("fixture", "user_c") == ""
    now = datetime.now(UTC)

    def live_row(platform, account, stopping=False):
        return {
            "id": "a" * 32, "registered": True, "platform": platform, "account": account, "mode": "auto", "title": "",
            "broadcast_ended": False, "stopping": stopping, "recording": True, "comment_state": "active", "started": now,
            "elapsed": 65, "size_bytes": 0, "comments": 0,
        }

    names = {("tiktok", "user_a"): "配信者A"}
    rows = [home.live_session(live_row(p, a), names) for p, a in (("tiktok", "user_a"), ("twitcasting", "user_b"), ("fixture", "user_c"))]
    html = env.get_template("app/partials/home_live.html").render(live=rows)
    assert 'href="https://www.tiktok.com/@user_a/live" target="_blank" rel="noopener noreferrer"' in html
    assert 'href="https://twitcasting.tv/user_b" target="_blank" rel="noopener noreferrer"' in html
    assert html.count(">配信ページ <span aria-hidden=\"true\">↗</span></a>") == 2 and "user_c/live" not in html
    assert 'aria-label="配信者A @user_aの配信ページをTikTokで開く（新しいタブ）"' in html
    # 行から該当録画の詳細へ直接移動でき、停止は確認ダイアログを開くボタン（停止処理中は出さない）
    assert html.count('href="/recordings/' + "a" * 32 + '"') == 3
    assert html.count('data-stop="' + "a" * 32 + '"') == 3 and 'aria-label="配信者A @user_aの録画を停止"' in html
    stopping = env.get_template("app/partials/home_live.html").render(live=[home.live_session(live_row("tiktok", "user_a", True), names)])
    assert "data-stop=" not in stopping and "停止処理中" in stopping and "停止を受付中" in stopping
    # 0件なら区画ごと隠す
    assert 'data-count="0" hidden' in env.get_template("app/partials/home_live.html").render(live=[])


def test_existing_revision_0001_database_is_upgraded_once(tmp_path):
    import sqlalchemy as sa

    from live_recorder_windows.database import SCHEMA_REVISION, open_database

    path = tmp_path / "old.sqlite3"
    open_database(path, 1000).dispose()
    engine = sa.create_engine(sa.URL.create("sqlite", database=str(path)))
    with engine.begin() as connection:  # 0001時点のスキーマ（mode列なし）を再現する
        connection.exec_driver_sql("ALTER TABLE sessions DROP COLUMN mode")
        connection.exec_driver_sql("UPDATE alembic_version SET version_num = '0001'")
    engine.dispose()
    upgraded = open_database(path, 1000)
    try:
        with upgraded.connect() as connection:
            assert "mode" in {column["name"] for column in sa.inspect(connection).get_columns("sessions")}
            assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() == [SCHEMA_REVISION]
    finally:
        upgraded.dispose()
    open_database(path, 1000).dispose()  # 2回目は何も変更せず開ける


def test_0004_upgrade_preserves_duplicate_rows_and_holds_migration(tmp_path):
    from contextlib import closing

    from live_recorder_windows.database import SCHEMA_REVISION, open_database

    path = tmp_path / "old-0004.sqlite3"
    open_database(path, 1000).dispose()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP INDEX uq_segments_session_no")
        db.execute("UPDATE alembic_version SET version_num = '0004'")
        db.execute("INSERT INTO broadcasts(id, platform, external_id, account, title) VALUES (1, 'fixture', '1', 'loopback', '')")
        db.execute("""INSERT INTO sessions(id, broadcast_id, started_at, recording_state, comment_state)
                   VALUES ('session', 1, '2026-11-01T00:00:00+00:00', 'held', 'failed')""")
        db.execute("UPDATE sessions SET manual_stop = 1 WHERE id = 'session'")
        db.executemany("INSERT INTO segments(id, session_id, state, temporary_path) VALUES (?, 'session', 'held', ?)",
                       [("a", "a.part"), ("b", "b.part")])
    with pytest.raises(ValueError, match="重複した区間番号"):
        open_database(path, 1000)
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0004",)
        assert db.execute("SELECT id FROM segments ORDER BY id").fetchall() == [("a",), ("b",)]
        db.execute("UPDATE segments SET segment_no = 2 WHERE id = 'b'")
    open_database(path, 1000).dispose()
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (SCHEMA_REVISION,)
        assert db.execute("SELECT auto_suppressed_reason, auto_suppressed_at FROM broadcasts").fetchone() == (
            "manual_stop", "2026-11-01T00:00:00+00:00",
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE segments SET segment_no = 1 WHERE id = 'b'")


@pytest.mark.parametrize("revision", ["0002", "0003", "0007", "0012"])
def test_upgrade_recreates_missing_schema_and_preserves_recording_rows(tmp_path, revision):
    from contextlib import closing

    from live_recorder_windows.database import SCHEMA_REVISION, open_database

    path = tmp_path / "prior.sqlite3"
    open_database(path, 1000).dispose()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO broadcasts(id, platform, external_id, account, title) VALUES (1, 'fixture', '1', 'loopback', '')")
        db.execute("""INSERT INTO sessions(id, broadcast_id, started_at, recording_state, comment_state)
                      VALUES ('session', 1, '2026-11-01T00:00:00+00:00', 'held', 'failed')""")
        db.execute("INSERT INTO segments(id, session_id, state, temporary_path) VALUES ('part', 'session', 'held', 'keep.part')")
        if revision == "0012":
            db.execute("ALTER TABLE segments DROP COLUMN video_saved_at")
            db.execute("ALTER TABLE segments DROP COLUMN srt_saved_at")
            db.execute("ALTER TABLE segments DROP COLUMN speech_srt_saved_at")
        elif revision == "0007":
            db.execute("ALTER TABLE segments DROP COLUMN head_lead_ms")
        else:
            db.execute("DROP TABLE collection_gaps")
            db.execute("ALTER TABLE segments DROP COLUMN last_write_at")
            if revision == "0002":
                db.execute("DROP INDEX ix_comments_session_time")
        db.execute("UPDATE alembic_version SET version_num = ?", (revision,))

    open_database(path, 1000).dispose()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (SCHEMA_REVISION,)
        assert db.execute("SELECT temporary_path, last_write_at, head_lead_ms FROM segments").fetchall() == [
            ("keep.part", None, None),
        ]
        assert db.execute("SELECT video_saved_at, srt_saved_at, speech_srt_saved_at FROM segments").fetchone() == (None, None, None)
        assert db.execute("SELECT count(*) FROM collection_gaps").fetchone() == (0,)
        assert "ix_comments_session_time" in {row[1] for row in db.execute("PRAGMA index_list(comments)")}


@pytest.mark.serial  # 専用バックエンドが固定ポートを1つ所有する。
def test_instant_recording_vertical_path_through_http(tmp_path, local_file_server):
    if sys.platform != "win32":
        pytest.skip("Windows CLI and owned filesystem paths")
    tools = MediaTools.resolve()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "dedicated"
    prepare_dedicated(Path.cwd(), root, port)
    config = root / ".local-checks/config.toml"
    document = tomlkit.parse(config.read_text(encoding="utf-8"))
    document["runtime"]["disable_scheduler"] = False  # 専用試験でインスタント開始を許可する
    config.write_text(tomlkit.dumps(document), encoding="utf-8")
    command = [sys.executable, "-m", "live_recorder_windows.cli", "--project-root", str(root)]

    hls = tmp_path / "hls"
    hls.mkdir()
    producer = subprocess.Popen([
        str(tools.ffmpeg), "-v", "error", "-re", "-f", "lavfi", "-i", "color=black:s=160x90:r=25", "-t", "300",
        # 25fpsで毎秒キーフレームを打ち、実時間で1秒ずつ配信する。
        "-c:v", "libx264", "-tune", "zerolatency", "-g", "25", "-sc_threshold", "0", "-flags", "+cgop",
        "-f", "hls", "-hls_time", "1", "-hls_list_size", "6", "-hls_flags", "delete_segments",
        str(hls / "index.m3u8"),
    ])
    server = local_file_server(hls)
    backend = None
    try:
        wait_for(lambda: (hls / "index.m3u8").exists() and any(hls.glob("*.ts")), 30, "HLS fixture was not produced")
        with (tmp_path / "backend.log").open("wb") as log:
            backend = subprocess.Popen([*command, "start"], stdout=log, stderr=log)
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=base, trust_env=False, timeout=15) as client:
            def ready():
                if backend.poll() is not None:
                    pytest.fail((tmp_path / "backend.log").read_text(encoding="utf-8", errors="replace"))
                try:
                    return client.get("/api/v1/health").status_code == 200
                except httpx.HTTPError:
                    return False

            wait_for(ready, 90, "backend never became ready")

            # 画面の基本・HTTP防御
            page = client.get("/")
            assert page.status_code == 200 and "<h1>ホーム</h1>" in page.text
            assert "default-src 'self'" in page.headers["content-security-policy"] and page.headers["cache-control"] == "no-store"
            token = re.search(r'name="csrf-token" content="([^"]+)"', page.text).group(1)
            stylesheet = re.search(r'<link rel="stylesheet" href="(/static/v-[^"]+\.css)"', page.text).group(1)
            assert client.get(stylesheet).headers["cache-control"].startswith("public")
            for path in ("/streamers", "/recordings", "/search", "/system", "/system/logs", "/settings"):
                assert client.get(path).status_code == 200, path
            assert client.post("/api/v1/health").status_code == 405
            url = f"hls://http://127.0.0.1:{server.port}/index.m3u8"
            body = {"url": url, "request_id": "a" * 16}
            assert client.post("/api/v1/sessions/instant", json=body).status_code == 403  # CSRFなし
            assert client.post("/api/v1/sessions/instant", json=body, headers={"X-CSRF-Token": token, "Origin": "http://evil.invalid"}).status_code == 403
            headers = {"X-CSRF-Token": token}
            assert client.post("/api/v1/sessions/instant", json={"url": "https://example.com/x", "request_id": "b" * 16}, headers=headers).status_code == 422
            if not os.environ.get("LIVE_RECORDER_TWITCASTING_CLIENT_ID"):
                held = client.post("/api/v1/sessions/instant", json={"url": "https://twitcasting.tv/example_user", "request_id": "c" * 16}, headers=headers)
                assert held.status_code == 409 and "認証情報" in held.json()["error"]["message"]  # 資格情報なしでは外部通信しない

            # インスタント録画の開始（同じ要求IDの再送は同じ結果）
            started = client.post("/api/v1/sessions/instant", json=body, headers=headers)
            assert started.status_code == 202
            assert client.get(f"/api/v1/sessions/instant/{body['request_id']}").json() == started.json()
            assert client.get("/api/v1/sessions/instant/unknown_request").status_code == 404
            assert client.post("/api/v1/sessions/instant", json=body, headers=headers).json() == started.json()
            session = started.json()["session_id"]

            def active():
                data = client.get("/api/v1/sessions").json()
                return next((row for row in data["active"] if row["id"] == session and row["size_bytes"] and row["comments"]), None)

            wait_for(active, 90, "capture never produced media and comments")
            sessions_html = client.get("/partials/dashboard/live").text
            assert '<h2 id="live-title">録画中<span class="n num">1</span></h2>' in sessions_html
            assert "・手動" in sessions_html and "インスタント" not in sessions_html
            assert "配信を開く" not in sessions_html  # 視聴ページの無い取得元にはリンクを出さない
            assert client.get("/api/v1/health").json()["recording_count"] == 1

            # 共通手動停止 → 確定 → 必要な区間のSRTを手動出力 → 履歴
            assert client.post(f"/api/v1/sessions/{session}/stop", headers=headers).status_code == 202
            detail = wait_for(
                # セグメントとSRTの確定は、セッション全体の状態確定より先になり得るため、揃うまで待つ。
                lambda: (lambda d: d if d["segments"] and d["segments"][0]["state"] == "valid" and d["segments"][0]["srt_state"] == "unexported"
                         and d["recording_state"] == "valid" else None)(
                    client.get(f"/api/v1/sessions/{session}").json()),
                120, "recording was not finalized",
            )
            assert detail["recording_state"] == "valid" and detail["mode"] == "instant" and detail["comments"] >= 1
            assert "path" not in detail["segments"][0]
            media = next((root / "recordings").rglob("*.mp4"))
            target = media.with_name(media.stem + "_comment.srt")
            assert not target.exists() and not media.with_name(media.stem + "_speech.srt").exists()
            segment_id = detail["segments"][0]["id"]
            export = client.post(f"/api/v1/segments/{segment_id}/comment-srt", headers=headers, json={})
            assert export.status_code == 200 and export.json()["srt_state"] == "valid"
            assert target.read_text(encoding="utf-8").count("ローカル試験コメント") >= 1
            assert not list((root / "recordings").rglob("*.part")) or detail["segments"][0]["raw_retained"] is False
            history = client.get("/recordings")
            assert history.status_code == 200 and session in history.text
            assert '<select class="sel" name="mode"><option value="" selected>すべて</option><option value="auto">自動</option><option value="instant">手動</option></select>' in history.text
            assert session in client.get("/recordings?mode=instant").text and session not in client.get("/recordings?mode=auto").text
            assert "・手動</small>" in history.text and "インスタント" not in history.text
            detail_html = client.get(f"/recordings/{session}").text
            assert "・手動" in detail_html and "インスタント" not in detail_html
            assert "ローカル試験コメント" in client.get(f"/recordings/{session}/timeline?seg=all").text
            assert client.get("/comments").status_code == 404
            assert client.get("/speech").status_code == 404
            assert client.get("/api/v1/health").json()["recording_count"] == 0

            # 設定の保存（版照合・検証・秘密の非返却）
            current = client.get("/api/v1/settings").json()
            saved = client.put("/api/v1/settings", headers=headers, json={"revision": current["revision"], "values": {"storage.min_free_gib": 6}})
            assert saved.status_code == 200 and saved.json()["revision"] != current["revision"]
            assert client.put("/api/v1/settings", headers=headers, json={"revision": current["revision"], "values": {"storage.min_free_gib": 7}}).status_code == 409
            blocked = client.put("/api/v1/settings", headers=headers, json={"revision": saved.json()["revision"], "values": {"recording.max_concurrent_recordings": 2}})
            assert blocked.status_code == 422 and blocked.json()["error"]["fields"]["recording.max_concurrent_recordings"] == "編集できません"
            bad = client.put("/api/v1/settings", headers=headers, json={"revision": saved.json()["revision"], "values": {"server.web_port": 1}})
            assert bad.status_code == 422 and "server.web_port" in bad.json()["error"]["fields"]
            secret = client.put("/api/v1/credentials/twitcasting_client_id_env", headers=headers, json={"value": "dummy-id-value"})
            assert secret.status_code == 200 and "dummy-id-value" not in secret.text
            assert "dummy-id-value" not in client.get("/settings").text
            assert (root / ".env").is_file()
    finally:
        try:
            if backend and backend.poll() is None:
                subprocess.run([*command, "stop"], capture_output=True, timeout=60)
                backend.wait(30)
        finally:
            if backend and backend.poll() is None:
                backend.kill()
            producer.kill()
            server.close()
    assert json.loads(subprocess.run([*command, "status", "--json"], capture_output=True, timeout=20).stdout)["state"] == "stopped"


def test_settings_model_download_keeps_speech_tab_and_updates_in_place(tmp_path, browser_port, monkeypatch):
    """設定の「音声字幕」の節でモデル取得を押しても再読込せず、その場で状態更新される（入力中の値も残る）。"""
    import asyncio
    import hashlib

    import uvicorn
    from playwright.sync_api import sync_playwright

    from live_recorder_windows.database import open_database
    from live_recorder_windows.gpu_idle import GpuCapabilities
    from live_recorder_windows.models import ALLOWED_MODELS
    from live_recorder_windows.runtime import Target
    from live_recorder_windows.server import Service

    monkeypatch.setitem(
        ALLOWED_MODELS["large-v3"],
        "sha256",
        {
            "model.bin": hashlib.sha256(b"bin").hexdigest(),
            "config.json": hashlib.sha256(b"{}").hexdigest(),
        },
    )

    port = browser_port

    root = tmp_path.resolve() / "ui_models"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)

    download_gate = threading.Event()

    def _fake_download(_repo_id: str, staging_dir: Path, _token: str | None) -> str:
        download_gate.wait(timeout=15.0)
        (staging_dir / "model.bin").write_bytes(b"bin")
        (staging_dir / "config.json").write_text("{}", encoding="utf-8")
        return "rev-ui-test"

    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
    service.models.allow_download = True
    service.models.download_fn = _fake_download

    uv_config = uvicorn.Config(service.app, host="127.0.0.1", port=port, lifespan="off", access_log=False)
    uv_server = uvicorn.Server(uv_config)
    uv_server.install_signal_handlers = lambda: None

    def _run_server() -> None:
        async def _serve() -> None:
            service.events.loop = asyncio.get_running_loop()
            await uv_server.serve()

        asyncio.run(_serve())

    server_thread = threading.Thread(target=_run_server, daemon=True)
    server_thread.start()

    base = f"http://127.0.0.1:{port}"
    try:
        wait_for(lambda: uv_server.started, 10, "uvicorn server did not start")
        with sync_playwright() as p:
            browser = None
            for launch_kwargs in (
                {"channel": "chrome", "args": ["--no-sandbox"]},
                {"channel": "msedge", "args": ["--no-sandbox"]},
                {},
            ):
                try:
                    browser = p.chromium.launch(**launch_kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                page = browser.new_page()
                page.goto(f"{base}/settings", wait_until="networkidle")
                # カテゴリは1ページに縦に並べ、目次から各節へ移る。監視のカテゴリは置かない
                cats = page.locator(".cats a[data-cat]")
                assert [cats.nth(i).inner_text().strip() for i in range(cats.count())] == ["録画・保存", "音声字幕", "表示", "通知", "認証情報", "詳細設定"]
                assert [cats.nth(i).get_attribute("href") for i in range(cats.count())] == [f"#cat-{i}" for i in range(6)]
                for hidden in (
                    "recording.max_concurrent_recordings",
                    "recording.reconnect_max_attempts",
                    "comments.twitcasting.twitcasting_comment_poll_seconds",
                    "subtitles.comments.comment_srt_duration_seconds",
                ):
                    assert page.locator(f'[data-key="{hidden}"]').count() == 0
                assert page.locator("#pause-toggle").count() == 0
                # 保存バーは未保存の変更がないとき休止の表示（保存・元に戻すは押せない）
                assert page.locator("#savebar").get_attribute("data-idle") is not None
                assert page.locator("#save").is_disabled() and page.locator("#discard").is_disabled()
                assert page.locator("#credentials").count() == 1
                assert page.locator("#cat-4 [data-secret='twitcasting_client_id_env']").count() == 1
                assert page.locator("#cat-4 [data-secret='hf_token_env']").count() == 1
                assert page.locator("#cat-1 [data-secret]").count() == 0
                assert page.locator("#cat-5 [data-secret]").count() == 0
                assert page.locator("#toml-path").count() == 0
                assert "高度設定（運用TOMLの直接編集）" not in page.locator("#cat-5").inner_text()
                # 「通知」（cat-3）に4種類のON/OFFがある
                assert page.locator("#cat-3 [data-kind='bool']").count() == 4

                # 表示フォントは選んだ時点で画面全体に当たり、2書体の見本は置かない。元に戻すで保存済みの書体へ戻る
                html = page.locator("html")
                font_sel = page.locator('[data-key="web.display_font"]')
                assert page.locator(".font-pv").count() == 0
                assert html.get_attribute("data-font") == "windows" and page.locator("#font-avail").is_hidden()
                font_sel.select_option("noto-sans-jp")
                assert html.get_attribute("data-font") == "noto-sans-jp"
                assert page.locator("#font-avail").is_visible() and "Noto Sans JP" in page.locator("#font-avail").text_content()
                assert page.locator("#save-text").text_content() == "未保存の変更 1件"
                page.locator("#discard").click()
                assert font_sel.input_value() == "windows" and html.get_attribute("data-font") == "windows"
                assert page.locator("#font-avail").is_hidden()

                # 目次の「音声字幕」へ移っても再読込しない（同じページ内の移動）
                page.evaluate("window.notReloaded = true")
                page.locator('.cats a[href="#cat-1"]').click()
                assert page.url.endswith("#cat-1") and page.evaluate("window.notReloaded") is True

                # 未保存入力を作ってリロードが起きないことも検証
                lang_input = page.locator('[data-key="subtitles.speech.speech_language"]')
                lang_input.fill("en")
                assert page.locator("#save").is_enabled()
                assert page.locator("#savebar").get_attribute("data-idle") is None
                assert page.locator("#save-text").text_content() == "未保存の変更 1件"
                assert page.locator('[data-cat-count="1"]').text_content() == "1"

                # モデルの取得は「音声字幕」の節の中に置く（リポジトリ名は出さない）
                assert page.locator("#cat-1 [data-model]").count() == 4
                assert page.locator("#cat-1 #models").count() == 1
                assert "Systran/" not in page.locator("#cat-1").inner_text()
                dl_btn = page.locator('[data-model-download="large-v3"]')
                dl_btn.click()

                # その場で「取得中」に変わり、入力中の値もそのまま
                page.locator('[data-model="large-v3"] .bdg').get_by_text("取得中").wait_for(timeout=5000)
                assert page.evaluate("window.notReloaded") is True
                assert dl_btn.is_disabled()
                assert lang_input.input_value() == "en"
                assert page.locator("#toasts .toast").count() >= 1

                # ダウンロード完了後、完了状態がその場で反映されること
                download_gate.set()
                wait_for(lambda: any(m["state"] == "ready" for m in service.models.list_models()), 5, "model did not finish")
                page.locator('[data-model="large-v3"] .bdg').get_by_text("取得済み").wait_for(timeout=5000)
                meta_text = page.locator('[data-model="large-v3"] .s-t').text_content()
                assert "rev " not in meta_text and "rev-ui-test" not in meta_text
                assert "精度を優先" in meta_text
                assert service.models.read_manifest("large-v3")["revision"] == "rev-ui-test"
                assert page.evaluate("window.notReloaded") is True
                assert lang_input.input_value() == "en"

                # 非表示タブでは自動取得を延期し、復帰時に同期する
                auto_requests = []
                page.on("request", lambda req: auto_requests.append(req.url) if "/partials/settings/models" in req.url or req.url.endswith("/api/v1/health") else None)
                page.evaluate("""() => {
                    window.testTabHidden = true;
                    Object.defineProperty(document, "hidden", {get: () => window.testTabHidden});
                    document.dispatchEvent(new Event("visibilitychange"));
                }""")
                auto_requests.clear()
                service.events.notify("speech", "system")
                page.wait_for_timeout(250)
                assert not auto_requests
                with page.expect_response("**/partials/settings/models"):  # 復帰時に領域を同期し直す
                    page.evaluate("""() => {
                        window.testTabHidden = false;
                        document.dispatchEvent(new Event("visibilitychange"));
                    }""")
                assert lang_input.input_value() == "en"

                # ホーム等からの /settings#models でモデル欄を開き、GPU 用の機能パックは CPU 設定で選べなくなる
                service.settings["subtitles"]["speech"]["speech_device"] = "cuda"
                service.models.gpu_caps_fn = lambda: GpuCapabilities(True, driver_major=999)
                service.models.uv_bin_fn = lambda: Path("uv.exe")
                page3 = browser.new_page()
                page3.goto(f"{base}/settings#models", wait_until="networkidle")
                assert page3.url.endswith("#models") and page3.locator("#models").is_visible()
                assert page3.locator("[data-model]").first.is_visible()
                alignment = page3.locator('[data-pack="alignment"]')
                assert alignment.is_enabled() and alignment.is_checked()
                service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
                service.events.notify("settings")
                page3.locator('[data-pack="alignment"]:disabled').wait_for()
                assert "CPU" in page3.locator('label.pack:has([data-pack="alignment"])').inner_text()
                # N2: SSE の版確認が応答より先に警告を出していても、保持版＝投入前の版なら新しい版へ追従して警告を消す
                server_rev = page3.locator("#settings-root").get_attribute("data-revision")
                prepare_reply = {"previous_config_revision": "before-consent", "config_revision": server_rev}
                page3.route("**/api/v1/setup/prepare", lambda route: route.fulfill(status=202, json=prepare_reply))
                page3.evaluate("""() => {
                    document.querySelector('#settings-root').dataset.revision = 'before-consent';
                    document.querySelector('#settings-version').hidden = false;
                }""")
                with page3.expect_response("**/api/v1/setup/prepare") as prepare:
                    page3.locator("[data-setup-prepare-selected]").click()
                assert prepare.value.request.post_data_json == {"packs": ["speech_core"], "record_consent": True}
                for _ in range(50):
                    if page3.locator("#settings-root").get_attribute("data-revision") == server_rev:
                        break
                    page3.wait_for_timeout(100)
                assert page3.locator("#settings-root").get_attribute("data-revision") == server_rev
                assert page3.locator("#settings-version").is_hidden()
                # 投入前に別タブで保存されていた（保持版≠投入前の版）なら採用せず、警告も残す
                page3.locator("[data-setup-prepare-selected]:enabled").wait_for()
                prepare_reply.update(previous_config_revision="other-tab", config_revision="after-other")
                page3.evaluate("document.querySelector('#settings-version').hidden = false")
                with page3.expect_response("**/api/v1/setup/prepare"):
                    page3.locator("[data-setup-prepare-selected]").click()
                page3.locator("[data-setup-prepare-selected]:enabled").wait_for()
                assert page3.locator("#settings-root").get_attribute("data-revision") == server_rev
                assert page3.locator("#settings-version").is_visible()
                page3.close()

                logs_page = browser.new_page()
                logs_page.add_init_script("""window.EventSource = class extends EventSource {
                    constructor(url) { super(url); window.liveEvents = this; }
                }""")
                logs_page.goto(f"{base}/system/logs", wait_until="networkidle")
                service.settings["web"]["refresh_slow_ms"] = 100
                with logs_page.expect_response("**/partials/logs?*"):  # 接続直後に全領域を同期する
                    logs_page.evaluate("window.liveEvents.dispatchEvent(new Event('ready'))")
                # 2件目は初回同期の残りと区別し、通知なしでも新周期で取得することを確認する。
                log_refreshes = []
                logs_page.on("request", lambda req: log_refreshes.append(req.url) if "/partials/logs?" in req.url else None)
                logs_page.wait_for_timeout(650)
                assert len(log_refreshes) >= 2
                with logs_page.expect_response("**/partials/logs?*"):
                    logs_page.evaluate("window.liveEvents.dispatchEvent(new Event('error'))")
                logs_page.wait_for_timeout(150)
                assert logs_page.locator("html").get_attribute("data-stale") == "true"  # 鮮度は「未確認」
                logs_page.evaluate("window.liveEvents.dispatchEvent(new Event('ready'))")
                logs_page.locator('html[data-stale="false"]').wait_for(state="attached")
                logs_page.close()
            finally:
                browser.close()
    finally:
        download_gate.set()
        uv_server.should_exit = True
        server_thread.join(timeout=10)
        engine.dispose()


def test_resting_focus_does_not_stall_region_refresh(tmp_path, browser_port):
    """操作対象と本文選択を保護し、独立領域と静止フォーカスでは更新を継続する。"""
    import asyncio

    import uvicorn
    from playwright.sync_api import expect, sync_playwright

    from live_recorder_windows.database import open_database
    from live_recorder_windows.runtime import Target
    from live_recorder_windows.server import Service

    port = browser_port

    root = tmp_path.resolve() / "ui_refresh"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
    uv_config = uvicorn.Config(service.app, host="127.0.0.1", port=port, lifespan="off", access_log=False)
    uv_server = uvicorn.Server(uv_config)
    uv_server.install_signal_handlers = lambda: None

    def _run_server() -> None:
        async def _serve() -> None:
            service.events.loop = asyncio.get_running_loop()
            await uv_server.serve()

        asyncio.run(_serve())

    server_thread = threading.Thread(target=_run_server, daemon=True)
    server_thread.start()
    base = f"http://127.0.0.1:{port}"
    change = "window.liveEvents.dispatchEvent(new MessageEvent('change', {data: JSON.stringify({regions: ['sessions']})}))"
    try:
        wait_for(lambda: uv_server.started, 10, "uvicorn server did not start")
        with sync_playwright() as p:
            browser = None
            for launch_kwargs in (
                {"channel": "chrome", "args": ["--no-sandbox"]},
                {"channel": "msedge", "args": ["--no-sandbox"]},
                {},
            ):
                try:
                    browser = p.chromium.launch(**launch_kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                page = browser.new_page()
                page.add_init_script("""window.EventSource = class extends EventSource {
                    constructor(url) { super(url); window.liveEvents = this; }
                }""")
                with page.expect_response("**/partials/dashboard/live"):
                    page.goto(f"{base}/", wait_until="domcontentloaded")
                live_hits = []
                page.on("request", lambda req: live_hits.append(req.url) if "/partials/dashboard/live" in req.url else None)
                # 初回は「はじめに」の配信者追加リンク。録画の変更でも要対応の領域は追従し、フォーカスを保つ。
                guide = page.locator("#attention-title")
                link = page.locator("[data-region=attention] a[href='/streamers']").first
                page.evaluate("() => { document.querySelector('#attention-title').firstChild.textContent = 'STALE'; }")
                link.focus()
                with page.expect_response("**/partials/dashboard/attention"):
                    page.evaluate(change)
                expect(guide).to_contain_text("はじめに")
                expect(link).to_be_focused()

                # 入力中の領域は延期し、同じ通知の独立した領域（要対応）は更新する。離れたら追い付く。
                page.evaluate("""() => {
                    const input = document.createElement('input');
                    input.id = 'region-hold';
                    document.querySelector('[data-region=live]').append(input);
                    input.focus();
                    document.querySelector('[data-region=live]').dataset.stale = '1';
                }""")
                live_hits.clear()
                with page.expect_response("**/partials/dashboard/attention"):
                    page.evaluate(change)
                page.wait_for_timeout(200)
                assert live_hits == [] and page.locator("#region-hold").count() == 1
                with page.expect_response("**/partials/dashboard/live"):
                    page.locator("#region-hold").blur()
                expect(page.locator("#region-hold")).to_have_count(0)

                # 領域の外で開いたダイアログは更新を止めない
                page.evaluate("""() => {
                    document.querySelector('#stop-dialog').showModal();
                    document.querySelector('#live-title').firstChild.textContent = 'STALE';
                }""")
                with page.expect_response("**/partials/dashboard/live"):
                    page.evaluate(change)
                expect(page.locator("#live-title")).to_contain_text("録画中")
                page.locator("#stop-dialog [data-close]").click()

                page.evaluate("""() => {
                    const button = document.createElement('button');
                    button.type = 'button';
                    button.dataset.stop = 'a'.repeat(32);
                    button.id = 'temp-stop';
                    button.textContent = '停止';
                    document.querySelector('[data-region=live]').append(button);
                    button.focus();
                }""")
                with page.expect_response("**/partials/dashboard/live"):
                    page.evaluate(change)
                expect(page.locator("#temp-stop")).to_have_count(0)
                # 0件の録画中は区画ごと隠れるため、消えたボタンにフォーカスを残さない。
                assert page.evaluate("() => document.activeElement?.id") != "temp-stop"
                assert page.locator("[data-region=live] .sect").is_hidden()

                session_row = """() => {
                  const started = new Date(Date.now() - 65000).toISOString();
                  document.querySelector('[data-region=live]').innerHTML = `
                    <div class="sect" data-count="1">
                      <h2 id="live-title">録画中<span class="n num">1</span></h2>
                      <ul class="stack" aria-labelledby="live-title">
                        <li class="sc g-live" data-session="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa">
                          <div class="who"><div class="who-t"><a class="nm" href="/recordings/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa">配信者A</a><small>ローカル試験入力・自動</small></div></div>
                          <span>録画中</span><span>コメント収集中</span>
                          <span class="num r strong"><span data-elapsed-from="${started}">00:01:05</span></span>
                          <span class="num r">0 B</span><span class="num r">0</span>
                          <span class="acts"><button type="button" class="btn sm dng" data-stop="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" data-name="配信者A" aria-label="配信者Aの録画を停止">停止…</button></span>
                        </li>
                      </ul>
                    </div>`;
                }"""
                wide = """() => window.liveEvents.dispatchEvent(new MessageEvent('change', {data: JSON.stringify({regions: ['sessions','dashboard','history']})}))"""
                stop_hits = []
                page.route(
                    "**/api/v1/sessions/*/stop",
                    lambda route: (
                        stop_hits.append(route.request.url),
                        route.fulfill(status=202, content_type="application/json", body='{"state":"stopping"}'),
                    ),
                )
                # 押下中の領域は更新しない。離すと停止の確認ダイアログを開き、開いている間も延期する。
                page.evaluate(session_row)
                button = page.locator("[data-region=live] [data-stop]")
                button.scroll_into_view_if_needed()
                box = button.bounding_box()
                page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                page.mouse.down()
                live_hits.clear()
                page.evaluate(change)
                page.wait_for_timeout(200)
                assert live_hits == []
                page.mouse.up()
                expect(page.locator("#stop-dialog")).to_be_visible()
                expect(page.locator("#stop-dialog")).to_contain_text("配信者A")
                live_hits.clear()
                page.evaluate(wide)
                page.wait_for_timeout(400)
                assert live_hits == []
                assert page.locator("[data-elapsed-from]").count() == 1
                with page.expect_response("**/partials/dashboard/live"):
                    page.locator("#stop-submit").click()
                expect(page.locator("[data-elapsed-from]")).to_have_count(0)
                assert len(stop_hits) == 1

                # ボタンの中だけの選択は本文の選択として扱わない（更新する）
                page.evaluate(session_row)
                page.evaluate("""() => {
                  const button = document.querySelector('[data-region=live] [data-stop]');
                  const range = document.createRange();
                  range.setStart(button, 0);
                  range.setEnd(button, button.childNodes.length);
                  const selection = getSelection();
                  selection.removeAllRanges();
                  selection.addRange(range);
                  button.focus();
                }""")
                assert page.evaluate("() => getSelection().toString().includes('停止') && !getSelection().isCollapsed")
                with page.expect_response("**/partials/dashboard/live"):
                    page.evaluate(change)
                expect(page.locator("[data-elapsed-from]")).to_have_count(0)
                page.evaluate((Path(__file__).parent / "assets/axe-core/axe.min.js").read_text(encoding="utf-8"))
                for width in (320, 390, 853, 1440):
                    page.set_viewport_size({"width": width, "height": 900})
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), width
                violations = page.evaluate("""async () => (await axe.run({
                  runOnly: {type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']}
                })).violations.map(({id}) => id)""")
                # WCAG 2.2 は参考扱い（UI§14.5、2026-12-02 利用者決定）。違反は記録だけし、合否にしない。
                if violations:
                    print("axe-core（参考）:", violations)

                # 本文の選択中は延期し、選択を外すと更新する
                page.evaluate(session_row)
                page.evaluate("""() => {
                  const link = document.querySelector('[data-region=live] a');
                  const range = document.createRange();
                  range.selectNodeContents(link);
                  const selection = getSelection();
                  selection.removeAllRanges();
                  selection.addRange(range);
                }""")
                live_hits.clear()
                page.evaluate(change)
                page.wait_for_timeout(500)
                assert live_hits == []
                assert page.locator("[data-elapsed-from]").count() == 1
                with page.expect_response("**/partials/dashboard/live"):
                    page.evaluate("() => getSelection().removeAllRanges()")
                expect(page.locator("[data-elapsed-from]")).to_have_count(0)

                from datetime import UTC, datetime

                from live_recorder_windows.database import broadcasts, comments, segments, sessions
                from live_recorder_windows.files import file_identity

                sid, part = "a" * 32, "b" * 32
                rec.mkdir(parents=True, exist_ok=True)
                video = rec / "fixture.mp4"
                video.write_bytes(b"dedicated fixture")
                volume_id, file_id = file_identity(video)
                stamp = datetime.now(UTC).isoformat()
                with engine.begin() as conn:
                    bid = conn.execute(broadcasts.insert().values(
                        platform="fixture", external_id="draft", account="loopback",
                    )).inserted_primary_key[0]
                    conn.execute(sessions.insert().values(
                        id=sid, broadcast_id=bid, started_at=stamp, ended_at=stamp,
                        recording_state="valid", comment_state="complete",
                    ))
                    conn.execute(segments.insert().values(
                        id=part, session_id=sid, state="valid", path=str(video),
                        temporary_path=str(rec / ".fixture.part"), started_at=stamp, duration_ms=1000,
                        volume_id=str(volume_id), file_id=str(file_id), srt_state="unexported", speech_state="completed", ass_state="completed",
                        transcript_generation="1-1", speech_cue_count=1,
                        transcript_json='[{"index":1,"start_ms":100,"end_ms":900,"text":"発話"}]',
                    ))
                tl = f"{base}/recordings/{sid}/timeline?seg={part}&mode=finish"
                page.goto(f"{tl}&step=out", wait_until="networkidle")
                assert not list(rec.glob("fixture_*.srt"))
                # 状態の印は区間の切替と同じ行の右。SRTの出力・削除は仕上げるの「出力」の手順
                chips = page.locator("ul.chipl")
                output = page.locator("[data-srt-actions] .bdg")
                expect(chips).to_contain_text("コメント0")
                expect(chips).to_contain_text("発話1")
                expect(output).to_have_text(["未出力", "未出力"])
                with page.expect_response("**/api/v1/segments/*/speech-srt") as exported:
                    page.get_by_role("button", name="音声SRTを出力").click()
                assert exported.value.json()["export_state"] == "valid"
                assert "発話" in (rec / "fixture_speech.srt").read_text(encoding="utf-8")
                expect(output.nth(1)).to_have_text("完了")
                with page.expect_response("**/api/v1/segments/*/comment-srt") as no_comments:
                    page.get_by_role("button", name="コメントSRTを出力").click()
                assert no_comments.value.json()["srt_state"] == "none"
                assert not (rec / "fixture_comment.srt").exists()
                expect(output.first).to_have_text("対象なし")
                expect(chips).to_contain_text("発話1")
                # 補正は「同期」の手順だけに出る
                expect(page.locator("#sync-offset")).to_have_count(0)
                page.goto(f"{tl}&step=sync", wait_until="networkidle")
                offset = page.locator("#sync-offset")
                offset.fill("2500")
                offset.blur()
                expect(page.locator("[data-sync-dirty]")).to_be_visible()
                with page.expect_response("**/partials/timeline/**"):
                    page.evaluate("""window.liveEvents.dispatchEvent(new MessageEvent("change",
                        {data: JSON.stringify({regions: ["history"]})}))""")
                expect(offset).to_have_value("2500")
                payloads = []

                def regenerate(route):
                    payloads.append(route.request.post_data_json)
                    route.fulfill(status=409, json={"error": {"message": "別操作で更新されました"}})

                page.route("**/api/v1/segments/*/comment-sync", regenerate)
                with page.expect_response("**/api/v1/segments/*/comment-sync"):
                    page.locator("[data-save-offset]").click()
                assert payloads == [{"sync_offset_ms": 2500, "expected_sync_offset_ms": 0}]
                expect(offset).to_have_value("2500")
                expect(page.locator('[data-notice="sync"]')).to_contain_text("別操作で更新されました")

                # 出力済みファイルが無い場合、補正の成功と再出力の必要を別々に示す。
                page.unroute("**/api/v1/segments/*/comment-sync", regenerate)
                with engine.begin() as conn:
                    conn.execute(comments.insert().values(
                        session_id=sid, event_id="first", author="viewer", body="本文", posted_at=stamp, received_at=stamp,
                    ))
                assert service.subtitles.regenerate_comment_srt(part)["srt_state"] == "valid"
                comment_file = rec / "fixture_comment.srt"
                comment_file.unlink()
                offset.fill("250")
                with page.expect_response("**/api/v1/segments/*/comment-sync") as saved:
                    page.locator("[data-save-offset]").click()
                assert saved.value.json()["saved"] and not comment_file.exists()
                expect(page.locator("#toasts")).to_contain_text("コメントSRTの再出力が必要です")
                page.goto(f"{tl}&step=out", wait_until="networkidle")
                expect(output.first).to_contain_text("再出力が必要")
                page.get_by_role("button", name="コメントSRTを再出力").click()
                expect(output.first).to_have_text("完了")
                assert b"00:00:00,250" in comment_file.read_bytes()

                # 削除の既定はキャンセル。元データを残して種別ごとに未出力へ戻す。
                dialog = page.locator("#confirm-dialog")
                original_size = page.viewport_size
                page.set_viewport_size({"width": 390, "height": 844})
                for item in page.locator("[data-srt-actions] button:visible, [data-srt-actions] summary").all():
                    item.scroll_into_view_if_needed()
                    box = item.bounding_box()
                    assert box and box["x"] >= 0 and box["x"] + box["width"] <= 390
                for index, label, file in [(0, "コメントSRT", comment_file), (1, "音声SRT", rec / "fixture_speech.srt")]:
                    # 削除は各ファイルの「…」の中
                    more = page.locator(f'summary[aria-label="{label}のその他の操作"]')
                    delete = page.locator(f'[data-srt-actions]:has(summary[aria-label="{label}のその他の操作"]) [data-delete-srt]')
                    more.click()
                    delete.click()
                    expect(dialog).to_contain_text(file.name)
                    expect(dialog.get_by_role("button", name="キャンセル")).to_be_focused()
                    page.keyboard.press("Escape")
                    expect(dialog).to_be_hidden()
                    assert file.exists()
                    more.click()
                    delete.click()
                    with page.expect_response("**/api/v1/segments/*/*-srt") as deleted:
                        dialog.get_by_role("button", name="削除する").click()
                    assert deleted.value.status == 200 and deleted.value.json()["removed"]
                    expect(output.nth(index)).to_have_text("未出力")
                    expect(more).to_have_count(0)
                    expect(page.get_by_role("button", name=f"{label}を出力")).to_be_enabled()
                    assert not file.exists()
                expect(chips).to_contain_text("発話1")
                page.set_viewport_size(original_size)

                with page.expect_response("**/partials/settings/models"):
                    page.goto(f"{base}/settings")
                page.route("**/api/v1/settings", lambda route: route.fulfill(status=503, json={}))
                capacity = page.locator('[data-key="storage.min_free_gib"]')
                capacity.fill("40")
                page.locator("#save").click()
                expect(page.locator("#save-text")).to_contain_text("保存結果は未確認")
                expect(capacity).to_have_value("40")
                expect(page.locator("#save")).to_be_enabled()
                expect(page.locator("#discard")).to_be_enabled()
            finally:
                browser.close()
    finally:
        uv_server.should_exit = True
        server_thread.join(timeout=10)
        engine.dispose()


def test_custom_order_mode_succeeds_on_legacy_config_toml(tmp_path):
    """新設の高度設定4キーが未記載の既存 config.toml でも、カスタム順切替が 200 で成功し安全に保存される。"""
    from fastapi.testclient import TestClient

    from live_recorder_windows.configuration import read_toml
    from live_recorder_windows.database import open_database
    from live_recorder_windows.runtime import Target
    from live_recorder_windows.server import Service

    root = tmp_path.resolve() / "legacy_order_mode"
    prepare_dedicated(Path.cwd(), root, 18197)
    target = Target.resolve(root)
    # 既存運用 config.toml を模して新設4キーを削除する
    raw = target.config.read_text(encoding="utf-8")
    legacy = "\n".join(
        line for line in raw.splitlines()
        if not line.startswith((
            "tiktok_min_gap_seconds",
            "tiktok_per_streamer_interval_seconds",
            "twitcasting_min_gap_seconds",
            "twitcasting_per_streamer_interval_seconds",
            "refresh_fast_ms",
            "refresh_normal_ms",
        ))
    ) + "\n"
    legacy = legacy.replace("[web]\n", "[web]\nrefresh_fast_ms = 350\nrefresh_normal_ms = 1250\n")
    legacy = legacy.replace(
        "[paths]\n",
        "[paths]\nexisting_recording_roots = []\nexisting_roots_confirmed = false\n",
        1,
    )
    target.config.write_text(legacy, encoding="utf-8")

    _, settings = target.load()
    assert {"refresh_fast_ms", "refresh_normal_ms"}.isdisjoint(settings["web"])
    assert {"existing_recording_roots", "existing_roots_confirmed"}.isdisjoint(settings["paths"])
    assert target.config.read_text(encoding="utf-8") == legacy
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
        client = TestClient(service.app, base_url="http://127.0.0.1:18197")
        headers = {"X-CSRF-Token": service.csrf, "Origin": "http://127.0.0.1:18197"}

        mode_rev = client.get("/api/v1/streamers").json()["order_revision"]
        config_rev = client.get("/api/v1/settings").json()["revision"]
        resp = client.put("/api/v1/streamers/order-mode", json={"mode": "custom", "revision": mode_rev, "config_revision": config_rev}, headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"mode": "custom"}

        _, saved = read_toml(target.config)
        assert saved["web"]["streamer_order_mode"] == "custom"
        assert {"refresh_fast_ms", "refresh_normal_ms"}.isdisjoint(saved["web"])
        assert {"existing_recording_roots", "existing_roots_confirmed"}.isdisjoint(saved["paths"])
        saved_text = target.config.read_text(encoding="utf-8")
        assert "existing_recording_roots" not in saved_text
        assert "existing_roots_confirmed" not in saved_text
        assert saved["monitoring"]["tiktok_min_gap_seconds"] == 3.0
        assert saved["monitoring"]["twitcasting_per_streamer_interval_seconds"] == 3

        # カスタム順の配信者2名以上で標準6点SVGグリップ（#i-grip）が描画され、⋮⋮テキストは使われない
        assert client.post("/api/v1/streamers", json={"platform": "tiktok", "identifier": "u_one", "display_name": "One"}, headers=headers).status_code == 201
        assert client.post("/api/v1/streamers", json={"platform": "tiktok", "identifier": "u_two", "display_name": "Two"}, headers=headers).status_code == 201
        html = client.get("/streamers").text
        assert 'href="#i-grip"' in html
        assert "⋮⋮" not in html
    finally:
        engine.dispose()


@pytest.mark.parametrize("explicit_save", [False, True], ids=["handle", "save-button"])
def test_streamers_click_then_multiple_arrow_keys_reorder(tmp_path, browser_port, explicit_save):
    """ハンドルをクリック選択した後も矢印キーを複数回連続入力して Enter で確定できる。"""
    import asyncio

    import uvicorn
    from playwright.sync_api import sync_playwright

    from live_recorder_windows.database import open_database
    from live_recorder_windows.runtime import Target
    from live_recorder_windows.server import Service
    from live_recorder_windows.streamers import create_streamer

    port = browser_port

    root = tmp_path.resolve() / "ui_reorder_kb"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    _, settings = target.load()
    settings["web"]["streamer_order_mode"] = "custom"
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    s1 = create_streamer(engine, platform="tiktok", identifier="kb_one", display_name="One")
    s2 = create_streamer(engine, platform="tiktok", identifier="kb_two", display_name="Two")
    s3 = create_streamer(engine, platform="tiktok", identifier="kb_three", display_name="Three")

    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
    uv_config = uvicorn.Config(service.app, host="127.0.0.1", port=port, lifespan="off", access_log=False)
    uv_server = uvicorn.Server(uv_config)
    uv_server.install_signal_handlers = lambda: None

    def _run_server() -> None:
        async def _serve() -> None:
            service.events.loop = asyncio.get_running_loop()
            await uv_server.serve()

        asyncio.run(_serve())

    server_thread = threading.Thread(target=_run_server, daemon=True)
    server_thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        wait_for(lambda: uv_server.started, 10, "uvicorn server did not start")
        with sync_playwright() as p:
            browser = None
            for launch_kwargs in (
                {"channel": "chrome", "args": ["--no-sandbox"]},
                {"channel": "msedge", "args": ["--no-sandbox"]},
                {},
            ):
                try:
                    browser = p.chromium.launch(**launch_kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                page = browser.new_page()
                page.goto(f"{base}/streamers", wait_until="networkidle")
                # 1行目のハンドルをクリックで選択（pointerモード）し、ArrowDownを2回連続押下 → Enterで確定
                first_handle = page.locator(f'[data-handle="{s1["id"]}"]')
                first_handle.click()
                page.keyboard.press("ArrowDown")
                page.keyboard.press("ArrowDown")
                page.keyboard.press("Enter")
                page.locator("#toasts .toast").get_by_text("配信者の並び順を保存しました").wait_for(timeout=5000)
                ids = page.locator("ul.lrows li.li[data-sid]").evaluate_all(
                    "els => els.map(e => Number(e.dataset.sid))"
                )
                assert ids == [s2["id"], s3["id"], s1["id"]]

                # サーバーは保存したが応答を失い、一覧の再照会にも失敗する。
                # 確認できるまで次の編集を拒否し、復帰時に最新順と版を同時に取得する。
                from playwright.sync_api import expect

                page.wait_for_load_state("networkidle")
                table = page.locator(".lst[data-order-rev]")
                rev = int(table.get_attribute("data-order-rev"))
                writes = []

                def lose_response(route):
                    writes.append(route.request.post_data_json)
                    assert route.fetch().ok
                    route.abort()

                page.route("**/api/v1/streamers/order", lose_response)
                page.route("**/partials/streamers*", lambda route: route.fulfill(status=503))
                first_handle.press("Space")
                first_handle.press("ArrowUp")
                if explicit_save:
                    page.locator("#reorder-save").focus()
                page.keyboard.press("Enter")
                expect(page.locator("#reorder-hint")).to_contain_text("未確認")
                expect(page.locator("html")).to_have_attribute("data-stale", "true")
                expect(first_handle).to_be_focused()
                page.keyboard.press("Space")
                page.keyboard.press("ArrowUp")
                page.keyboard.press("Enter")
                assert len(writes) == 1
                expect(page.locator("#reorder-save")).to_be_disabled()
                page.unroute("**/partials/streamers*")
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                expect(table).to_have_attribute("data-order-rev", str(rev + 1))
                assert page.locator("ul.lrows li.li[data-sid]").evaluate_all(
                    "els => els.map(e => Number(e.dataset.sid))"
                ) == writes[0]["ordered_ids"]
                expect(first_handle).to_be_focused()
                page.keyboard.press("Space")
                expect(page.locator("#reorder-save")).to_be_enabled()
                first_handle.press("Escape")

                # 版競合でも明示保存からハンドルへ戻す。待機中に検索へ移ったら奪わない。
                search = page.locator("#sf-q")

                def conflict(route):
                    if not explicit_save:
                        search.focus()
                    route.fulfill(status=409, json={"error": {"message": "別の画面で順序が変更されました"}})

                page.unroute("**/api/v1/streamers/order")
                page.route("**/api/v1/streamers/order", conflict)
                first_handle.press("Space")
                page.keyboard.press("ArrowUp")
                if explicit_save:
                    page.locator("#reorder-save").focus()
                with page.expect_response("**/api/v1/streamers/order") as rejected:
                    page.keyboard.press("Enter")
                assert rejected.value.status == 409
                expect(page.locator("#reorder-save")).to_be_hidden()
                expect(first_handle if explicit_save else search).to_be_focused()

                if explicit_save:
                    # 照合前に対象が消えた場合、別の配信者の操作へは移さない。
                    from live_recorder_windows.streamers import archive_streamer

                    def removed(route):
                        archive_streamer(engine, s1["id"])
                        route.fulfill(status=409, json={"error": {"message": "一覧が変更されました"}})

                    page.route("**/api/v1/streamers/order", removed, times=1)
                    first_handle.press("Space")
                    page.keyboard.press("ArrowUp")
                    page.locator("#reorder-save").press("Enter")
                    expect(first_handle).to_have_count(0)
                    expect(page.locator("#main h1")).to_be_focused()
            finally:
                browser.close()
    finally:
        uv_server.should_exit = True
        server_thread.join(timeout=10)
        engine.dispose()


def test_sidebar_navigation_keeps_confirmed_shell(tmp_path, browser_port):
    """画面遷移と変更通知の再取得中も、確認済みの録画バッジと表示時点を未確認に落とさない。"""
    import asyncio

    import uvicorn
    from playwright.sync_api import sync_playwright

    from live_recorder_windows.database import open_database
    from live_recorder_windows.runtime import Target
    from live_recorder_windows.server import Service

    port = browser_port
    root = tmp_path.resolve() / "ui_nav_fresh"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
    uv_config = uvicorn.Config(service.app, host="127.0.0.1", port=port, lifespan="off", access_log=False)
    uv_server = uvicorn.Server(uv_config)
    uv_server.install_signal_handlers = lambda: None

    def _run_server() -> None:
        async def _serve() -> None:
            service.events.loop = asyncio.get_running_loop()
            await uv_server.serve()

        asyncio.run(_serve())

    server_thread = threading.Thread(target=_run_server, daemon=True)
    server_thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        wait_for(lambda: uv_server.started, 10, "uvicorn server did not start")
        with sync_playwright() as p:
            browser = None
            for launch_kwargs in (
                {"channel": "chrome", "args": ["--no-sandbox"]},
                {"channel": "msedge", "args": ["--no-sandbox"]},
                {},
            ):
                try:
                    browser = p.chromium.launch(**launch_kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            held = []
            paused = [True]

            def hold(route):
                if paused[0]:
                    held.append(route)
                    return
                route.continue_()

            def release():
                paused[0] = False
                while held:
                    pending = held.pop(0)
                    try:
                        pending.continue_()
                    except Exception:
                        pass

            try:
                page = browser.new_page()
                # 鮮度は html[data-stale]、録画状態はステータスドック（.dock-in[data-rec]）と favicon が示す。
                page.add_init_script("""
                    window.__staleFlash = [];
                    const NativeEventSource = window.EventSource;
                    window.EventSource = class extends NativeEventSource {
                      constructor(url) { super(url); window.liveEvents = this; }
                    };
                    const note = () => {
                      const fresh = document.querySelector("#freshness");
                      const icon = document.querySelector("#favicon");
                      if (!fresh || !icon) return;
                      if (document.documentElement.dataset.stale === "true" || icon.href.includes("favicon-error"))
                        window.__staleFlash.push((fresh.textContent || "") + " / " + icon.href);
                    };
                    new MutationObserver(note).observe(document.documentElement, {
                      subtree: true, childList: true, characterData: true, attributes: true
                    });
                """)
                stale = "() => document.documentElement.dataset.stale === 'true'"
                not_recording = "() => document.querySelector('.dock-in').dataset.rec === '0' && document.querySelector('#favicon').href.includes('favicon-monitoring')"
                page.route("**/partials/**", hold)
                page.route("**/api/v1/models", hold)
                page.route("**/api/v1/settings", hold)
                hrefs = ["/", "/streamers", "/recordings", "/search", "/system", "/settings"]
                for href in hrefs:
                    paused[0] = True
                    # SSE の ready で全領域を取り直す（取得は1件ずつで、その取得は保留中）
                    with page.expect_request(lambda req: "/partials/" in req.url):
                        if href == "/":
                            page.goto(base + href, wait_until="domcontentloaded")
                        else:
                            page.locator(f'a.nav-a[href="{href}"]').click()
                    page.wait_for_timeout(250)
                    flash = page.evaluate("() => window.__staleFlash.slice()")
                    assert flash == [], (href, flash)
                    assert not page.evaluate(stale), href
                    assert "表示時点" in page.locator("#freshness").inner_text()
                    assert page.evaluate(not_recording), href
                    release()
                page.wait_for_timeout(400)
                assert page.evaluate("() => window.__staleFlash.slice()") == []
                # 監視などの変更通知で領域を再取得している間も、確認済みの状態を未確認に落とさない。
                paused[0] = True
                page.evaluate("""() => {
                    window.__staleFlash = [];
                    window.liveEvents.dispatchEvent(new MessageEvent("change", {
                        data: JSON.stringify({ regions: ["dashboard", "system", "sessions", "speech"] })
                    }));
                }""")
                page.wait_for_timeout(400)
                assert held, "変更通知で領域を取り直していない"
                assert page.evaluate("() => window.__staleFlash.slice()") == []
                assert not page.evaluate(stale)
                assert "表示時点" in page.locator("#freshness").inner_text()
                assert page.evaluate(not_recording)
                release()
                page.wait_for_timeout(300)
                assert not page.evaluate(stale)
                assert page.evaluate("() => window.__staleFlash.slice()") == []
                # 非表示タブでは、SSEの切断と未反映を不明faviconにしない。
                page.evaluate("""() => {
                    window.testTabHidden = true;
                    Object.defineProperty(document, "hidden", { configurable: true, get: () => window.testTabHidden });
                    document.dispatchEvent(new Event("visibilitychange"));
                    window.liveEvents.dispatchEvent(new Event("error"));
                    window.liveEvents.dispatchEvent(new MessageEvent("change", {
                        data: JSON.stringify({ regions: ["system", "dashboard"] })
                    }));
                }""")
                assert page.evaluate(not_recording)
                assert not page.evaluate(stale)
                assert page.evaluate("() => window.__staleFlash.slice()") == []
                with page.expect_response("**/partials/shell/dock"):
                    page.evaluate("""() => {
                        window.testTabHidden = false;
                        document.dispatchEvent(new Event("visibilitychange"));
                    }""")
                page.wait_for_timeout(200)
                assert not page.evaluate(stale)
                assert page.evaluate(not_recording)
                # 表示中の切断は未確認にする。表示時点の時刻は残し、印は「・未確認」を足すだけ。
                page.evaluate("() => window.liveEvents.dispatchEvent(new Event('error'))")
                assert page.evaluate(stale)
                stale_fresh_text = page.locator("#freshness").inner_text()
                assert stale_fresh_text.startswith("表示時点 ")
                assert "古い情報" not in stale_fresh_text
                assert page.locator("#freshness").evaluate("el => getComputedStyle(el, '::after').content") == '"・未確認"'
                assert "favicon-error" in page.locator("#favicon").get_attribute("href")
                with page.expect_response("**/partials/shell/dock"):
                    page.evaluate("() => window.liveEvents.dispatchEvent(new Event('ready'))")
                page.wait_for_timeout(200)
                assert not page.evaluate(stale)
                assert page.evaluate(not_recording)
            finally:
                release()
                browser.close()
    finally:
        uv_server.should_exit = True
        server_thread.join(timeout=10)
        engine.dispose()
