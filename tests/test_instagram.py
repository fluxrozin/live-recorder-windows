import asyncio
import json
import subprocess
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_recorder_windows.capture import Comment
from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions, streamers
from live_recorder_windows.instagram import LOCAL_NAME, HybridWatch, Live, LocalViewer, Page, ViewerError
from live_recorder_windows.media import MediaTools
from live_recorder_windows.recorder import Rejected
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.secrets_env import Secrets
from live_recorder_windows.server import Service
from live_recorder_windows.streamers import (
    StreamerError,
    create_streamer,
    parse_instant_url,
    parse_streamer_input,
    update_streamer,
)

URL = "https://instagram.com/Host.A_b/live/"


def wait_for(check, seconds=25):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "timeout"
        time.sleep(0.1)


@pytest.mark.parametrize("value", ["@Host.A_b", "host.a_B", URL, "https://www.instagram.com/HOST.A_B/"])
def test_account(value):
    assert parse_streamer_input("instagram", value) == ("instagram", "host.a_b")


@pytest.mark.parametrize("value", [
    "https://instagram.com/host/", "https://evil.invalid/host/live/", "https://instagram.com@evil.invalid/host/live/",
    "https://user:pw@instagram.com/host/live/", "https://@instagram.com/host/live/", URL + "#token",
    "http://instagram.com/host/live", "https://instagram.com/live.mpd", "https://instagram.com/../live/",
    "https://instagram.com:443/host/live/", "https://www.instagram.com/reel/live/",
])
def test_bad_url(value):
    with pytest.raises(StreamerError):
        parse_instant_url(value, dedicated=True)


@pytest.fixture(autouse=True)
def sdk_delay(monkeypatch):
    """架空応答だけの間は、aiograpi が連続要求の前に入れる0.75〜3.75秒の無作為な待機を省く。

    合成DASHを実時間で流している間は、ログイン後の要求だけ実際の間隔のままにする。
    """
    from aiograpi import Client

    state = SimpleNamespace(streaming=False)
    original = Client.small_delay

    async def delay(self):
        await (original(self) if state.streaming and self.user_id else asyncio.sleep(0))

    monkeypatch.setattr(Client, "small_delay", delay)
    return state


@cache
def login_public_key():
    # SDKのパスワード暗号化に使う、その場で生成した公開鍵。生成に最大数秒かかるためプロセス内で共有する。
    from Cryptodome.PublicKey import RSA

    return RSA.generate(2048).publickey().export_key()


@pytest.fixture
def local(tmp_path, browser_port, request, monkeypatch):
    root = tmp_path / "ig"
    auth_modes = {"auth", "sample", "diagnose", "fresh", "reuse", "detail", "visibility", "public", "manual"}
    with_grant = getattr(request, "param", None) in auth_modes
    if with_grant:
        root = tmp_path / "build" / "ig-live"
        root.parent.mkdir()
    prepare_dedicated(Path.cwd(), root, browser_port)
    target = Target.resolve(root)
    target.check_owner()
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir()
    state.mkdir()
    settings["runtime"]["disable_scheduler"] = False
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    viewer = LocalViewer(hosts={"host.a_b": "100", "guest": "200"}, expires=time.time() + 120, maximum=300,
                         lookup=lambda name: None, read_page=lambda bid, cursor: Page(bid, ()), poll_seconds=0.5)
    viewer.read_profile = lambda name: {"username": name, "id": viewer.hosts[name], "followed_by_viewer": True}
    if with_grant:
        from live_recorder_windows import instagram_connection, instagram_trial

        monkeypatch.setattr(instagram_trial, "__file__", str(tmp_path / "src" / "package" / "instagram_trial.py"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        shared = tmp_path / "live-recorder-windows" / "control"
        shared.mkdir(parents=True)
        (shared / "owner.json").write_text(json.dumps({"project_root": str(tmp_path)}), encoding="utf-8")
        settings["runtime"]["disable_scheduler"] = True
        detail = request.param in {"detail", "visibility", "public"}
        grant = instagram_trial.AuthGrant("host.a_b", time.time() + 600, 20, True, True,
                                          record_once=detail or request.param in {"sample", "reuse"},
                                          diagnose=request.param in {"diagnose", "fresh"},
                                          fresh=request.param == "fresh", reuse=detail or request.param == "reuse",
                                          detail_once=detail, visibility_once=request.param in {"visibility", "public"},
                                          public_once=request.param == "public")
        if request.param == "manual":
            grant = instagram_trial.AuthGrant.manual_sample("host.a_b", signing_confirmed=True, reviewed=True)
        viewer = instagram_connection.InstagramViewer(hosts={"host.a_b": None}, expires=grant.expires, grant=grant)
    elif getattr(request, "param", None) == "login":
        import os

        from live_recorder_windows import instagram_trial, web
        from live_recorder_windows.runtime import process_creation_time

        # 録画・監視の外部通信は無効のまま、Webだけに一時領域の通常起動世代を与える。
        viewer = None
        settings["runtime"]["disable_scheduler"] = True
        install = web.install

        def install_login(service):
            service.target = replace(target, dedicated=False)
            service.allow_external = True
            service.target.endpoint.write_text(json.dumps({
                "project_root": str(root), "instance_id": service.instance_id, "pid": os.getpid(),
                "pid_created_at": process_creation_time(os.getpid()),
            }), encoding="utf-8")
            return install(service)

        monkeypatch.setattr(instagram_trial, "LOGIN_ENABLED", True)
        monkeypatch.setattr(web, "install", install_login)
    elif getattr(request, "param", None) == "web":
        import httpx

        from live_recorder_windows.instagram_connection import InstagramViewer

        def reply(request):
            path = request.url.path
            if path.endswith("/get_comment/"):
                result = {"comments": [{"pk": int(time.time()), "user": {"username": "viewer", "pk": 345},
                                        "text": "字幕のテスト", "created_at": int(time.time())}]}
            elif path.endswith("/heartbeat_and_get_viewer_count/"):
                result = {"broadcast_status": "live"}
            elif path.endswith(("/live/web_info/", "/live/700/info/")):
                result = {"id": 700, "broadcast_status": "live", "visibility": "public",
                          "broadcast_owner": {"pk": 100, "username": "host.a_b", "is_private": False},
                          "dash_abr_playback_url": "https://media.invalid/live.mpd"}
            else:
                pytest.fail("試験対象外の要求")
            return httpx.Response(200, json={"status": "ok", **result})

        viewer = InstagramViewer(hosts={"host.a_b": "100"}, expires=time.time() + 900, http=httpx.MockTransport(reply))
    else:
        Secrets(root).write(LOCAL_NAME, "synthetic-only")
    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state,
                      allow_external=False, instagram=viewer)
    try:
        yield service, viewer
    finally:
        if service.web.instagram_login:
            assert service.web.instagram_login.shutdown(time.monotonic() + 5)
        service.monitor.stop()
        service.recorder.shutdown()
        engine.dispose()


@pytest.fixture
def dash(tmp_path, local_file_server, sdk_delay):
    sdk_delay.streaming = True
    tools = MediaTools.resolve()
    folder = tmp_path / "dash"
    folder.mkdir()
    server = local_file_server(folder)
    process = subprocess.Popen([
        str(tools.ffmpeg), "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc2=size=180x320:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "55",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "15", "-c:a", "aac", "-f", "dash",
        "-seg_duration", "1", "-window_size", "8", "live.mpd",
    ], cwd=folder, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        wait_for(lambda: (folder / "live.mpd").exists())
        yield Live("host.a_b", "100", "700", True, server.port, "架空配信")
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)


@pytest.mark.serial  # 実時間での書込・停止と Windows Job の子回収を同時に確認する。
def test_capture(local, dash, monkeypatch):
    from live_recorder_windows.media import Job

    exits = []
    attach, close = Job.attach, Job.close

    def observe(job, process):
        attach(job, process)
        if "copy_instagram" in str(process.args):
            job.initial = job._member_handles()

    def verify(job, *args, **kwargs):
        handles = getattr(job, "initial", []) + job._member_handles()
        try:
            close(job, *args, **kwargs)
            exits.extend(job.api.WaitForSingleObject(h, 0) for h in handles)
        finally:
            for h in handles:
                job.api.CloseHandle(h)

    monkeypatch.setattr(Job, "attach", observe)
    monkeypatch.setattr(Job, "close", verify)
    service, viewer = local
    rec = service.recorder
    engine = service.engine
    create_streamer(engine, platform="instagram", identifier="@Guest")
    create_streamer(engine, platform="instagram", identifier=URL)
    with pytest.raises(Rejected, match="配信していません"):
        rec.start_instant(URL, "offline-test")
    assert not rec.active
    viewer.lookup = lambda name: dash
    sent = []

    def page(bid, cursor):
        assert bid == "700"
        if not sent and any(getattr(a.stop, "media_progress", None) for a in list(rec.active.values())):
            now = datetime.now(UTC)
            sent.append(Comment("1", "架空コメント", "ゲスト", now, now - timedelta(milliseconds=100), author_id="200"))
        return Page(bid, tuple(sent), "cursor")

    viewer.read_page = page
    result = rec.start_instant("https://instagram.com/guest/live/", "capture-test")
    item = rec.active[result["session_id"]]
    assert item.account == "host.a_b"
    service.monitor.instagram_event("connected")
    with pytest.raises(Rejected, match="録画中"):
        rec.start_instant(URL, "duplicate-test")
    wait_for(lambda: sent or not item.thread.is_alive())
    assert sent, rec.failures
    time.sleep(5)
    rec.stop(item.id)
    item.thread.join(20)
    assert not item.thread.is_alive() and not rec.active
    assert exits and not any(exits)
    with engine.connect() as c:
        row = c.execute(segments.select()).one()
        assert row.state == "valid", rec.failures
        session = c.execute(sessions.select()).one()
        assert session.comment_state == "complete"
        assert c.execute(comments.select()).one().body == "架空コメント"
        assert c.execute(broadcasts.select()).one().auto_suppressed_at
        assert c.execute(streamers.select().where(streamers.c.normalized_id == "host.a_b")).one().monitoring_enabled
    path = Path(row.path)
    assert path.suffix == ".mp4"
    assert row.sync_method.startswith("dash_segment_time")
    probe = json.loads(subprocess.check_output([
        str(MediaTools.resolve().ffprobe), "-v", "error", "-show_streams", "-of", "json", str(path),
    ], cwd=path.parent, timeout=10))
    assert {s["codec_name"] for s in probe["streams"]} == {"aac", "h264"}
    assert all(float(s["duration"]) > 2 for s in probe["streams"])
    subprocess.run([str(MediaTools.resolve().ffmpeg), "-nostdin", "-v", "error", "-xerror", "-i", str(path),
                    "-map", "0:v", "-map", "0:a", "-f", "null", "-"], cwd=path.parent, timeout=15, check=True)
    print([(s["codec_name"], s["duration"]) for s in probe["streams"]])
    service.subtitles.regenerate_comment_srt(row.id)
    srt = next(path.parent.glob("*.srt")).read_text(encoding="utf-8-sig")
    expected_ms = round((sent[0].posted_at - datetime.fromisoformat(row.started_at)).total_seconds() * 1000)
    actual_ms = int(srt.splitlines()[1][6:8]) * 1000 + int(srt.splitlines()[1][9:12])
    print("posted_ms", expected_ms, "srt_ms", actual_ms)
    assert abs(actual_ms - expected_ms) <= 2
    assert "架空コメント" in srt
    check_subtitles(service, row.id)
    from live_recorder_windows.monitor import MonitorScheduler

    monitor = MonitorScheduler(service.settings, engine, rec, service.events)
    monitor.instagram_event("connected")
    assert not rec.active


def check_subtitles(service, sid):
    from test_extended_ass_layout import _ok_worker
    from test_extended_ass_stage3 import _install_fake_ready_models

    pipe = service.subtitles
    pipe.transcribe_fn = lambda *args: ("completed", [
        {"start_ms": 200, "end_ms": 1200, "text": "テスト発話1"},
        {"start_ms": 1300, "end_ms": 1900, "text": "テスト発話2"},
    ], "")
    assert pipe.run_speech_for_segment(sid)["speech_state"] == "completed"
    assert pipe.export_speech_srt(sid)["export_state"] == "valid"
    assert pipe.run_ass_for_segment(sid)["ass_state"] == "completed"
    with service.engine.connect() as c:
        row = c.execute(segments.select().where(segments.c.id == sid)).one()
    assert "架空コメント" in Path(row.ass_path).read_text(encoding="utf-8-sig")
    _install_fake_ready_models(service.models)
    service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
    pipe.extended_ass_worker_fn = _ok_worker
    pipe.request_extended_ass(sid, speech_generation_id=row.transcript_generation, cue_ids=[1])
    assert pipe._run_extended_ass_for_segment(sid)["ass_state"] == "completed"


@pytest.fixture
def ui(local, browser_port):
    from playwright.sync_api import sync_playwright

    from test_review_b_fixes import _serve

    service, _ = local
    origin = f"http://127.0.0.1:{browser_port}"
    server, worker = _serve(service)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", args=["--disable-background-networking"])
            try:
                page = browser.new_page(base_url=origin, viewport={"width": 1200, "height": 850})
                page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
                page.set_default_timeout(20000)
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                yield page
                assert not errors
            finally:
                browser.close()
    finally:
        server.should_exit = True
        worker.join(10)
        assert not worker.is_alive()


@pytest.mark.serial  # 実時間のDASH録画。並列の負荷では親子間の台帳ロック（上限2秒）を取れず録画が止まる。
def test_browser(local, ui, dash, tmp_path):
    from playwright.sync_api import expect

    service, viewer = local
    viewer.lookup = lambda name: dash
    viewer.read_page = lambda bid, cursor: Page(bid, (Comment(str(cursor), "字幕のテスト", "視聴者", datetime.now(UTC)),),
                                                str(int(cursor or 0) + 1))
    ui.goto("/settings#credentials")
    ui.wait_for_selector("body[data-ready=\"1\"]")
    expect(ui.locator('[data-secret="instagram_local"]')).to_be_visible()
    assert "synthetic-only" not in ui.content()
    ui.click("[data-secret-set=instagram_local]")
    ui.fill("#sc-value", "replacement-test-value")
    with ui.expect_response("**/credentials/instagram_local") as response:
        ui.click("#sc-submit")
    assert response.value.ok and "replacement-test-value" not in response.value.text()
    assert "replacement-test-value" not in (service.target.root / ".env").read_text(encoding="utf8")
    ui.goto("/streamers")
    ui.wait_for_selector("body[data-ready=\"1\"]")
    ui.click("[data-open-dialog=add-dialog]")
    ui.press("#sa-rec", "Space")
    ui.select_option("#sa-platform", "instagram")
    ui.select_option("#sa-platform", "tiktok")
    expect(ui.locator("#sa-mon")).to_be_checked()
    expect(ui.locator("#sa-rec")).not_to_be_checked()
    ui.press("#sa-mon", "Space")
    ui.fill("#sa-id", URL)
    ui.fill("#sa-id", "https://twitcasting.tv/example")
    expect(ui.locator("#sa-platform")).to_have_value("twitcasting")
    expect(ui.locator("#sa-mon")).not_to_be_checked()
    expect(ui.locator("#sa-rec")).to_be_disabled()
    ui.fill("#sa-id", URL)
    expect(ui.locator("#sa-platform")).to_have_value("instagram")
    expect(ui.locator("#sa-mon")).not_to_be_checked()
    ui.set_viewport_size({"width": 390, "height": 780})
    expect(ui.locator("#sa-instagram")).to_be_visible()
    assert ui.evaluate("document.documentElement.scrollWidth <= innerWidth")
    cdp = ui.context.new_cdp_session(ui)
    cdp.send("DOM.enable")
    cdp.send("CSS.enable")
    root = cdp.send("DOM.getDocument")["root"]["nodeId"]
    hint = cdp.send("DOM.querySelector", {"nodeId": root, "selector": "#sa-instagram"})["nodeId"]
    fonts = cdp.send("CSS.getPlatformFontsForNode", {"nodeId": hint})["fonts"]
    print("rendered", [font["familyName"] for font in fonts if font["glyphCount"]])
    assert fonts
    ui.screenshot(path=tmp_path / "add.png")
    ui.locator("#sa-submit").press("Enter")
    expect(ui.locator(".lrows")).to_contain_text("host.a_b")
    ui.set_viewport_size({"width": 1200, "height": 850})
    ui.goto("/system")
    expect(ui.get_by_text("フォロー済みは開始通知、未フォローは個別確認（実接続無効）")).to_be_visible()
    ui.goto("/streamers")
    ui.wait_for_selector('body[data-ready="1"]')
    ui.select_option("#sf-platform", "instagram")
    browser_recording(ui, service, tmp_path)
    ui.goto("/settings#credentials")
    ui.wait_for_selector("body[data-ready=\"1\"]")
    ui.click("[data-secret-delete=instagram_local]")
    with ui.expect_response("**/credentials/instagram_local") as response:
        ui.click("#cf-ok")
    assert response.value.ok and response.value.json()["state"] == "unset"
    assert viewer.resolve("host.a_b")[0].reason == "instagram_unset"


def browser_recording(ui, service, tmp_path, *, revoke=False):
    from playwright.sync_api import expect

    ui.goto("/")
    ui.wait_for_selector("body[data-ready=\"1\"]")
    ui.click("[data-open-dialog=url-dialog]")
    ui.fill("#url-input", URL)
    expect(ui.locator("#url-check")).to_contain_text("Instagram Live")
    with ui.expect_response("**/sessions/instant") as response:
        ui.click("#url-submit")
    assert response.value.ok, response.value.text()
    sid = response.value.json()["session_id"]
    item = service.recorder.active[sid]
    wait_for(lambda: getattr(item.stop, "media_progress", None))
    time.sleep(5)
    if revoke:
        ui.goto("/settings#instagram-trial")
        ui.wait_for_selector('body[data-ready="1"]')
        ui.click("[data-ig=revoke]")
        expect(ui.locator("#ig-status")).to_contain_text("取消済み")
    else:
        ui.goto("/")
        ui.wait_for_selector('body[data-ready="1"]')
        ui.click("[data-stop]")
        ui.click("#stop-submit")
    item.thread.join(20)
    assert not item.thread.is_alive()
    if revoke:
        with service.engine.connect() as db:
            session = db.execute(sessions.select()).one()
            assert session.end_reason == "restricted" and session.recording_state == "valid"
            assert db.execute(comments.select()).first()
    ui.goto("/recordings?platform=instagram")
    expect(ui.locator("body")).to_contain_text("host.a_b")
    ui.goto(f"/recordings/{sid}")
    expect(ui.locator("body")).to_contain_text("Instagram Live のホスト")
    ui.screenshot(path=tmp_path / "history.png")
    with service.engine.connect() as c:
        seg = c.execute(segments.select()).one()
    ui.goto(f"/recordings/{sid}/timeline?seg={seg.id}&mode=finish&step=out")
    ui.wait_for_selector("body[data-ready=\"1\"]")
    expect(ui.locator("body")).to_contain_text("字幕のテスト")
    with ui.expect_response("**/comment-srt") as response:
        ui.click("[data-export-srt=comment]")
    assert response.value.ok and response.value.json()["srt_state"] == "valid"
    ui.goto("/search?platform=instagram&q=字幕のテスト")
    ui.wait_for_selector("body[data-ready=\"1\"]")
    expect(ui.locator("body")).to_contain_text("字幕のテスト")
    ui.goto("/system")
    expect(ui.locator("body")).to_contain_text("Instagram Live")
    expect(ui.locator('[data-preserve-scroll="health"]')).to_contain_text(
        "フォロー済みは開始通知、未フォローは個別確認（実接続無効）")
    assert "synthetic-only" not in ui.content()


def test_permissions_and_restarts(local):
    service, viewer = local
    calls = []
    viewer.lookup = lambda account: calls.append(account)
    viewer.maximum = 1
    assert viewer.resolve("unlisted")[0].state == "RESTRICTED"
    assert viewer.resolve("guest")[0].state == "OFFLINE"
    viewer.bind(service.target, service.secrets, service.recorder._instagram_denied)
    assert viewer.resolve("host.a_b")[0].budget_wait
    viewer.expires = time.time() - 1
    assert viewer.resolve("host.a_b")[0].reason == "instagram_revoked"
    assert calls == ["guest"]


def test_unapproved_and_incomplete_identity(local):
    service, viewer = local
    rec = service.recorder
    live = Live("host.a_b", "100", "701", True, 1)
    for invalid in [replace(live, broadcast_id=""), replace(live, public=False), replace(live, host_id="300"),
                    replace(live, host="other")]:
        viewer.denied.clear()
        viewer.lookup = lambda account: invalid
        with pytest.raises(Rejected):
            rec.start_instant(URL, "bad-host")
        assert not rec.active
    viewer.denied.clear()
    viewer.lookup = lambda account: live
    service.secrets.stored.clear()
    assert viewer.resolve("host.a_b")[0].reason == "instagram_unset"


@pytest.mark.parametrize("interval", [False, 0, -1, float("nan"), float("inf"), "10", 86401])
def test_invalid_poll_interval(interval):
    with pytest.raises(ValueError):
        HybridWatch({}, interval)


def test_hybrid_follow_evidence_and_push():
    watch = HybridWatch({"host.a_b": "100", "guest": "200"}, None)
    host = {"username": "Host.A_b", "id": "100", "followed_by_viewer": True}
    watch.profile("host.a_b", host)
    watch.profile("guest", {"username": "guest", "pk": 200, "friendship_status": {"following": False}})
    assert watch.following == {"host.a_b": True, "guest": False}
    assert watch.notifications.get_nowait() == ("relationship", "host.a_b")
    assert watch.notifications.get_nowait() == ("relationship", "guest")
    push = {"collapse_key": "live_broadcast", "ig": "instagram://live?id=700&reel_id=100"}
    watch.push(push)
    assert watch.notifications.get_nowait() == ("push", "host.a_b")
    watch.push({**push, "collapse_key": "other"})
    for ig in ("?id=700&reel_id=200", "?id=700&reel_id=500", "?reel_id=100", "?id=700&id=701&reel_id=100", "https://["):
        watch.push({**push, "ig": ig})
    assert watch.notifications.empty()
    for invalid in ({"id": "101"}, {"username": "other"}, {"followed_by_viewer": "false"},
                    {"friendship_status": {"following": False}}, {"followed_by_viewer": None}):
        watch.profile("host.a_b", host)
        watch.profile("host.a_b", {**host, **invalid})
        assert "host.a_b" not in watch.following


def test_hybrid_requires_login_follow_evidence_and_budget(local):
    service, viewer = local
    host = create_streamer(service.engine, platform="instagram", identifier=URL)
    check = service.monitor.check_streamer
    calls = []
    viewer.lookup = lambda account: calls.append(account)
    viewer.read_profile = lambda name: {}
    assert check(host).reason == "instagram_follow_unknown"
    viewer.watch = HybridWatch(viewer.hosts, None)
    viewer.watch.following["host.a_b"] = False
    assert check(host).reason == "instagram_poll_unset"
    assert not calls
    # 未フォローの単発操作も同じ個別確認の枠を使う。
    assert viewer.resolve("host.a_b")[0].reason == "instagram_poll_unset"
    viewer.watch = HybridWatch(viewer.hosts, 60)
    viewer.watch.following["host.a_b"] = False
    assert check(host).state == "OFFLINE"
    assert viewer.resolve("host.a_b")[0].budget_wait
    viewer.bind(service.target, service.secrets, service.recorder._instagram_denied)
    assert check(host).budget_wait
    service.secrets.stored.clear()
    assert check(host).reason == "instagram_unset"
    assert calls == ["host.a_b"]


def test_hybrid_relationship_change_and_disabled_recording(local):
    service, viewer = local
    host = create_streamer(service.engine, platform="instagram", identifier=URL, recording_enabled=False)
    monitor = service.monitor
    account = host["normalized_id"]
    profile = {"pk": 100, "username": account}
    calls = []

    def lookup(name):
        calls.append(name)
        return Live(name, "100", "700", True, 1)

    viewer.lookup = lookup
    monitor.instagram_event("connected")
    assert calls == [account] and account not in monitor._instagram_due
    viewer.watch.profile(account, {**profile, "friendship_status": {"following": False}})
    monitor.instagram_event(*viewer.notifications.get_nowait())
    due = monitor._instagram_due[account]
    for event in ("disconnected", "connected", "push", "changed"):
        monitor.instagram_event(event, account)
    assert calls == [account] * 2 and monitor._instagram_due[account] == due
    viewer.watch.profile(account, {**profile, "followed_by_viewer": True})
    monitor.instagram_event(*viewer.notifications.get_nowait())
    assert account not in monitor._instagram_due
    monitor.instagram_event("timer", account)
    assert calls == [account] * 3
    with service.engine.connect() as c:
        assert c.execute(streamers.select()).one().monitor_state == "LIVE"
        assert not c.execute(sessions.select()).first()
    update_streamer(service.engine, host["id"], monitoring_enabled=False)
    viewer.watch.profile(account, {**profile, "followed_by_viewer": False})
    monitor.instagram_event(*viewer.notifications.get_nowait())
    monitor.instagram_event("connected")
    assert calls == [account] * 3 and not service.recorder.active


def test_hybrid_profile_consumes_shared_budget(local):
    service, viewer = local
    viewer.maximum = 1
    host = create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.read_profile = lambda name: {"pk": 100, "username": name, "followed_by_viewer": False}
    viewer.lookup = lambda name: pytest.fail("プロフィール照合後に共有枠を超過")
    assert service.monitor.check_streamer(host).budget_wait
    assert viewer.resolve("guest")[0].budget_wait
    assert viewer.watch.following == {"host.a_b": False}


@pytest.mark.serial
def test_unfollowed_auto_during_push_outage(local, dash):
    service, viewer = local
    monitor = service.monitor
    rec = service.recorder
    create_streamer(service.engine, platform="instagram", identifier=URL)
    create_streamer(service.engine, platform="instagram", identifier="guest")
    viewer.read_profile = lambda name: {"id": viewer.hosts[name], "username": name, "followed_by_viewer": name == "guest"}
    calls = []
    current = None

    def lookup(account):
        calls.append(account)
        return current if account == "host.a_b" else None

    viewer.lookup = lookup
    monitor.start()
    wait_for(lambda: "guest" in calls and "host.a_b" in calls)
    viewer.notifications.put(("disconnected", None))
    wait_for(lambda: viewer.watch.disconnected)
    current = dash
    wait_for(lambda: bool(rec.active))
    item = next(iter(rec.active.values()))
    assert item.account == "host.a_b" and item.mode == "auto"
    wait_for(lambda: getattr(item.stop, "media_progress", None))
    assert calls.count("guest") == 1
    viewer.notifications.put(("connected", None))
    wait_for(lambda: calls.count("guest") == 2)
    viewer.watch.push({"c": "live_broadcast", "ig": "?id=701", "s": "200"})
    wait_for(lambda: calls.count("guest") == 3)
    time.sleep(2)
    assert list(rec.active) == [item.id]
    rec.stop(item.id)
    item.thread.join(20)
    before = len(calls)
    wait_for(lambda: len(calls) > before)
    monitor.stop()
    assert not rec.active
    with service.engine.connect() as c:
        assert c.execute(sessions.select()).one().recording_state == "valid"
        assert c.execute(broadcasts.select()).one().auto_suppressed_at


@pytest.mark.serial  # 実時間のDASH録画。並列の負荷では親子間の台帳ロック（上限2秒）を取れず録画が止まる。
def test_notifications_and_auto(local, dash):
    service, viewer = local
    rec = service.recorder
    monitor = service.monitor
    engine = service.engine
    host = create_streamer(engine, platform="instagram", identifier=URL)
    create_streamer(engine, platform="instagram", identifier="guest")
    monitor.start()
    try:
        def status():
            with engine.connect() as c:
                return c.execute(streamers.select().where(streamers.c.id == host["id"])).one()

        wait_for(lambda: status().monitor_state == "OFFLINE")
        checked = status().last_checked_at
        viewer.notifications.put(("disconnected", None))
        wait_for(lambda: status().last_error == "instagram_disconnected")
        assert status().monitor_state == "UNKNOWN" and status().last_checked_at == checked
        viewer.lookup = lambda account: dash
        viewer.notifications.put(("connected", None))
        wait_for(lambda: bool(rec.active))
        item = next(iter(rec.active.values()))
        assert item.account == "host.a_b" and item.mode == "auto"
        monitor.instagram_event("changed", "guest")
        monitor.instagram_event("changed", "host.a_b")
        assert list(rec.active) == [item.id]
        wait_for(lambda: getattr(item.stop, "media_progress", None))
        service.settings["recording"]["max_concurrent_recordings"] = 1
        viewer.lookup = lambda account: replace(dash, host="guest", host_id="200", broadcast_id="702") if account == "guest" else dash
        monitor.instagram_event("changed", "guest")
        assert len(rec.active) == 1 and rec.auto_hold("instagram", "guest") == "max_concurrent_recordings"
        time.sleep(2)
        viewer.lookup = lambda account: replace(dash, public=False)
        monitor.instagram_event("changed", "host.a_b")
        item.thread.join(20)
        assert not rec.active
        with engine.connect() as c:
            row = c.execute(sessions.select()).one()
            assert row.end_reason == "restricted"
            assert row.recording_state == "valid" and row.comment_state == "complete"
        assert status().last_error == "instagram_restricted"
    finally:
        monitor.stop()


@pytest.mark.serial  # 実時間のDASH録画。並列の負荷では親子間の台帳ロック（上限2秒）を取れず録画が止まる。
def test_comment_failure_preserves_video(local, dash):
    service, viewer = local
    viewer.lookup = lambda account: dash

    def broken(bid, cursor):
        if cursor:
            raise OSError("synthetic-only")
        return Page(bid, (Comment("42", "コメント", "架空", datetime.now(UTC)),), "42")

    viewer.read_page = broken
    service.settings["recording"]["reconnect_max_attempts"] = 1
    service.settings["recording"]["streamlink"]["retry_initial_delay_seconds"] = 1
    service.recorder.start_instant(URL, "comments-partial")
    item = next(iter(service.recorder.active.values()))
    wait_for(lambda: getattr(item.stop, "comment_progress", "") == "partial")
    wait_for(lambda: getattr(item.stop, "media_progress", None))
    time.sleep(2)
    service.recorder.stop(item.id)
    item.thread.join(20)
    assert not item.thread.is_alive()
    with service.engine.connect() as c:
        row = c.execute(sessions.select()).one()
        assert row.recording_state == "valid" and row.comment_state == "partial"
    detail = service.recorder.detail(item.id)
    assert any(g["reason"].startswith("instagram_comment") for g in detail["gaps"])


def test_rate_limit_and_expired_auth(local):
    service, viewer = local
    host = create_streamer(service.engine, platform="instagram", identifier=URL)
    calls = []

    def fail(account):
        calls.append(account)
        raise ViewerError("rate_limited_429", retry_after=1)

    viewer.lookup = fail
    assert service.monitor.check_streamer(host).reason == "rate_limited_429"
    assert viewer.resolve("guest")[0].budget_wait
    time.sleep(1.1)

    def expired(account):
        calls.append(account)
        raise ViewerError("instagram_expired")

    viewer.lookup = expired
    assert service.monitor.check_streamer(host).state == "RESTRICTED"
    assert viewer.resolve("guest")[0].reason == "instagram_expired"
    assert calls == ["host.a_b", "host.a_b"]


@pytest.fixture
def protocol(local, monkeypatch):
    import socket

    import httpx
    from aiograpi import Client

    from live_recorder_windows.instagram_connection import PASSWORD, USER, InstagramViewer

    service, _ = local
    for name, value in ((USER, "fixture-viewer"), (PASSWORD, "fixture-password")):
        service.secrets.write(name, value)
    service.secrets.stored.update(Secrets(service.target.root).stored)
    calls = []
    profile = {"pk": 100, "username": "Host.A_b", "is_private": False, "friendship_status": {"following": True}}
    manifest = "https://media.invalid/live.mpd?signature=private-fixture"
    responses = {
        "users/100/info/": {"user": profile},
        "live/web_info/": {"broadcast_status": "offline"},
        "feed/user/100/story/": {"broadcast": None},
        "live/700/info/": {"id": 700, "broadcast_owner": profile, "broadcast_status": "live",
                           "visibility": "public", "dash_abr_playback_url": manifest},
        "push/register/": {},
        "feed/reels_tray/": {"broadcasts": []},
        "live/700/get_comment/": {"comments": [{"pk": 345, "user": {"username": "viewer", "pk": 235},
                                                "text": "テスト", "created_at": int(time.time())}]},
        "live/700/heartbeat_and_get_viewer_count/": {"broadcast_status": "live"},
    }

    def reply(request):
        path = request.url.path.removeprefix("/api/v1/")
        calls.append((request.method, path))
        if request.url.host == "www.instagram.com":
            assert request.headers["X-CSRFToken"] == "fixture-csrf"
            assert "fixture-session" in request.headers["cookie"]
            assert "authorization" not in request.headers
            if request.method == "GET":
                assert request.url.params["last_comment_ts"].isdecimal()
        if path == "live/web_info/":
            assert request.url.params["target_user_id"] == "100"
        result = responses[path]
        if isinstance(result, Exception):
            raise result
        if callable(result):
            result = result()
        return result if isinstance(result, httpx.Response) else httpx.Response(200, json={"status": "ok", **result})

    async def login(client, **kwargs):
        assert client.username == "fixture-viewer" and client.password == "fixture-password"
        assert not kwargs["verification_code"]
        client.private.set_cookies({"ds_user_id": "123", "sessionid": "fixture-session", "csrftoken": "fixture-csrf"})
        return {"logged_in": True}

    original = Client.bloks_caa_login
    monkeypatch.setattr(Client, "bloks_caa_login", login)
    original_connect = socket.socket.connect

    def local_only(sock, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1"):
            pytest.fail("外部ソケット接続")
        return original_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    viewer = InstagramViewer(hosts={"host.a_b": "100"}, expires=time.time() + 120, maximum=300,
                             web_required=False, poll_seconds=1, comment_seconds=1, heartbeat_seconds=5,
                             http=httpx.MockTransport(reply), manifests={("700", manifest): 1})
    viewer.bind(service.target, service.secrets, service.recorder._instagram_denied, engine=service.engine)
    service.recorder.instagram = service.monitor.instagram = viewer
    return service, viewer, calls, responses, original


def prepare_login(protocol, monkeypatch):
    import base64

    import httpx
    from aiograpi import Client

    service, viewer, calls, responses, original = protocol
    monkeypatch.setattr(Client, "bloks_caa_login", original)
    public_key = login_public_key()
    prefix = "bloks/async_action/com.bloks.www."
    responses.update({
        "/graphql_www": {"data": {"usdid_registration": {"success": True}}},
        prefix + "bloks.caa.login.process_client_data_and_redirect/": {
            "layout": {"bloks_payload": {"data": [{"data": {"key": "CAA_ACCOUNT_ACCESS_CONTEXT:aac",
                                                            "initial": "synthetic"}}]}}},
        "attestation/create_android_keystore/": {"challenge_nonce": "synthetic-nonce"},
        prefix + "caa.login.oauth.token.fetch.async/": {},
        "launcher/sync/": httpx.Response(200, json={"status": "ok"}, headers={
            "ig-set-password-encryption-key-id": "1",
            "ig-set-password-encryption-pub-key": base64.b64encode(public_key).decode(),
        }),
        prefix + "bloks.caa.login.async.send_login_request/": {
            "cookies": {"ds_user_id": "123", "sessionid": "fixture-session", "csrftoken": "fixture-csrf"}},
    })


def test_sdk_login_and_session_reuse(protocol, monkeypatch, caplog):
    prepare_login(protocol, monkeypatch)
    service, viewer, calls, responses, _ = protocol
    caplog.set_level("DEBUG")
    probe, _ = viewer.resolve("host.a_b", monitoring=True)
    assert probe.state == "OFFLINE", (probe.reason, calls)
    assert viewer.resolve("host.a_b")[0].state == "OFFLINE"
    assert calls.count(("POST", "/graphql_www")) == 1
    assert calls.count(("POST", "launcher/sync/")) == 1
    assert viewer._client.user_id == 123
    assert "fixture-password" not in caplog.text and "fixture-session" not in caplog.text


@pytest.fixture
def auth_transport(local, monkeypatch):
    import httpx
    from aiograpi import Client
    from httpcore._backends.mock import AsyncMockBackend

    service, viewer = local
    calls, responses = [], {}
    prepare_login((service, viewer, calls, responses, Client.bloks_caa_login), monkeypatch)

    handle = httpx.AsyncHTTPTransport.handle_async_request

    async def reply(self, request):
        path = request.url.path.removeprefix("/api/v1/")
        if request.method == "GET" and viewer and viewer.record_once:
            assert request.url.host == "i.instagram.com"
            if viewer.reuse:
                assert "fixture-session" in request.headers["cookie"]
            if path == "live/700/info/":
                assert viewer.detail_once
            else:
                assert path in {"users/host.a_b/usernameinfo/", "live/web_info/"}
        else:
            assert request.method == "POST" and request.url.host in {"i.instagram.com", "b.i.instagram.com"}
        calls.append(path)
        value = responses[path]
        if not isinstance(value, httpx.Response):
            value = httpx.Response(200, json={"status": "ok", **value})
        head = f"HTTP/1.1 {value.status_code} Test\r\nConnection: close\r\n".encode()
        head += b"".join(key + b": " + val + b"\r\n" for key, val in value.headers.raw)
        self._pool._network_backend = AsyncMockBackend([head + b"\r\n" + value.content])
        return await handle(self, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reply)
    return calls, responses


@pytest.mark.parametrize("local", ["auth"], indirect=True)
@pytest.mark.parametrize("case", ["ok", "missing", "wrong_id", "missing_id", "invalid_id", "wrong_name",
                                  "nested", "authorization", "authorization_conflict", "cookie_match",
                                  "cookie_conflict", "429", "cancel", "replaced"])
def test_auth_only(local, auth_transport, case, caplog):
    import base64

    import httpx

    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_preparation import AUTH_CREDENTIALS, CREDENTIALS

    service, viewer = local
    calls, responses = auth_transport
    web = service.web
    prep = web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    create_streamer(service.engine, platform="instagram", identifier="other")
    assert prep.targets() == ["host.a_b"] and not web.instagram_enabled and service.monitor.instagram is None
    for changed in (dict(shared_per_minute=None), dict(shared_per_minute=21), dict(signing_confirmed=False),
                    dict(reviewed=False), dict(expires=time.time() - 1)):
        with pytest.raises(ExternalHeld):
            replace(viewer.grant, **changed).check(service.target)
    with pytest.raises(ExternalHeld):
        viewer.grant.check(replace(service.target, dedicated=False))
    with pytest.raises(Rejected):
        service.recorder.start_instant(URL, "a" * 32)
    for key, _ in CREDENTIALS.values():
        service.secrets.write(key, "synthetic")
    issue = dict(action="issue", account="host.a_b", confirmed=True, revision=prep.revision)
    with pytest.raises(Rejected):
        prep.act(issue)
    service.secrets.write_many({AUTH_CREDENTIALS["instagram_user"][0]: "fixture.viewer",
                                AUTH_CREDENTIALS["instagram_password"][0]: "fixture-password"})
    with pytest.raises(Rejected):
        prep.act({**issue, "viewer_id": "123"})
    with pytest.raises(Rejected):
        prep.act({**issue, "account": "other"})
    status = prep.act(issue)
    assert status["auth_only"] and not calls
    start = dict(action="start", revision=status["revision"])
    if case in {"cancel", "replaced"}:
        if case == "cancel":
            prep.cancel()
        else:
            web._write_secret("instagram_user", web.secret_name("instagram_user"), "changed")
        with pytest.raises(Rejected):
            prep.act(start)
        assert not calls
        return
    login = "bloks/async_action/com.bloks.www.bloks.caa.login.async.send_login_request/"
    if case == "missing":
        del responses[login]["cookies"]["csrftoken"]
    if case == "wrong_id":
        responses[login]["login_response"] = {"logged_in_user": {"pk": "124"}}
    if case == "missing_id":
        del responses[login]["cookies"]["ds_user_id"]
    if case == "invalid_id":
        responses[login]["cookies"]["ds_user_id"] = "0"
    if case in {"cookie_match", "cookie_conflict"}:
        cookie_id = "123" if case == "cookie_match" else "124"
        responses[login] = httpx.Response(200, json={"status": "ok", **responses[login]},
                                          headers={"Set-Cookie": f"ds_user_id={cookie_id}; Path=/"})
    if case == "wrong_name":
        responses[login]["login_response"] = {"logged_in_user": {"pk": "123", "username": "other"}}
    if case == "nested":
        raw = {"login_response": json.dumps({"logged_in_user": {"username": "Fixture.Viewer", "pk": 123}}),
               "cookies": "Set-Cookie: sessionid=fixture-session"}
        responses[login] = {"layout": {"bloks_payload": {"action": json.dumps(json.dumps(raw))}}}
    if case in {"authorization", "authorization_conflict"}:
        value = base64.b64encode(json.dumps({"ds_user_id": "456", "sessionid": "fixture-session"}).encode()).decode()
        responses[login]["headers"] = {"IG-Set-Authorization": f"Bearer IGT:2:{value}"}
        if case == "authorization":
            del responses[login]["cookies"]
    if case == "429":
        responses["/graphql_www"] = httpx.Response(429, json={"status": "fail"})
    result = prep.act(start)
    assert "diagnostic" not in result and service.secrets.instagram_session(trial=True) is None
    assert result["state"] == {"ok": "authenticated", "cookie_match": "authenticated", "missing": "cookies_missing",
                               "nested": "cookies_missing", "authorization": "cookies_missing"}.get(case, "stopped"), calls
    assert viewer.viewer_id is None and "viewer_id" not in result
    assert not result["can_issue"] and viewer._client is None and viewer.trial is None and viewer.blocked
    assert calls.count("/graphql_www") == 1 and calls.count(login) == int(case != "429")
    assert "fixture-password" not in caplog.text and "fixture-session" not in str(result)
    for action in ("start", "reauth", "issue"):
        with pytest.raises(Rejected):
            prep.act({"action": action, "revision": prep.revision})
    with pytest.raises(ExternalHeld):
        viewer.activate_login("host.a_b")


@pytest.mark.parametrize("local", ["diagnose"], indirect=True)
@pytest.mark.parametrize("case", ["ok", "missing", "matching", "approval", "code", "malformed", "existing", "duplicate"])
def test_auth_diagnostic(local, auth_transport, case, caplog, monkeypatch):
    import httpx

    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_login import validate_session
    from live_recorder_windows.secrets_env import TRIAL_SESSION

    service, viewer = local
    calls, responses = auth_transport
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    with pytest.raises(ExternalHeld):
        replace(viewer.grant, record_once=True).check(service.target)
    monkeypatch.setenv(TRIAL_SESSION, "ignored")
    if case in {"existing", "duplicate"}:
        service.secrets.save_instagram_session("previous", trial=True)
    issue = dict(action="issue", revision=prep.revision, confirmed=True, account="host.a_b",
                 username="fixture.viewer", password="fixture-password")
    with pytest.raises(Rejected):
        prep.act(issue)
    status = prep.act(dict(**issue, diagnose=True))
    if case == "duplicate":
        original = f'{TRIAL_SESSION}=""\n'.encode() + service.secrets.path.read_bytes()
        service.secrets.path.write_bytes(original)
    assert not calls and status["auth_only"] and not status["record_once"]
    login = "bloks/async_action/com.bloks.www.bloks.caa.login.async.send_login_request/"
    if case == "ok":
        responses[login].update(approval_pending=False, two_factor_required=False, number_matching_code=None)
    if case == "matching":
        action = json.dumps(json.dumps({"number_to_match": "864", "title": "ログインを承認してください"}))
        responses[login] = httpx.Response(403, json={"message": "challenge_required",
                                                    "layout": {"bloks_payload": {"action": action}}})
    if case == "approval":
        responses[login] = {"message": "challenge_required", "title": "Check your notifications",
                            "user_id": 54, "verification_code": 123456}
    if case == "missing":
        del responses[login]["cookies"]["csrftoken"]
    if case == "code":
        auth_code_response(responses)
    if case == "malformed":
        responses[login] = httpx.Response(403, text="unparsed")
    result = prep.act(dict(action="start", revision=status["revision"]))
    signals = result["diagnostic"]
    assert signals == dict(stage="code" if case == "code" else "login", parsed=case != "malformed",
                           number=case == "matching", matching=case == "matching", approval=case in {"matching", "approval"},
                           two_step=case == "code", code=case == "code")
    assert result["session_saved"] == (case == "ok")
    assert calls.count(login) == 1 and not any("live/" in path for path in calls)
    assert "864" not in result["message"] and "number_to_match" not in caplog.text
    assert "fixture-session" not in str(result) + caplog.text
    assert b"fixture-session" not in service.secrets.path.read_bytes()
    fresh = Secrets(service.target.root)
    assert fresh.get(TRIAL_SESSION) is None and fresh.instagram_session() is None
    stored = fresh.instagram_session(trial=True)
    if case == "ok":
        assert validate_session(json.loads(stored))["cookies"]["ds_user_id"] == "123"
        assert "fixture-password" not in stored
    elif case in {"existing", "duplicate"}:
        assert stored == "previous"
        assert "保存を確認できません" in result["message"]
        if case == "duplicate":
            assert service.secrets.path.read_bytes() == original
    else:
        assert stored is None
    if case == "code":
        prep.cancel()
    assert viewer._client is None and viewer.trial is None and not prep.status()["can_issue"]


@pytest.mark.parametrize("local", ["fresh"], indirect=True)
@pytest.mark.parametrize("case", ["ok", "profile", "cancel", "notification", "denied"])
def test_fresh_auth(local, auth_transport, case, caplog):
    import httpx
    from aiograpi.mixins.bloks import AP_2SV_ENTRYPOINT

    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_preparation import AUTH_CREDENTIALS

    service, viewer = local
    prep = service.web.preparation
    calls, responses = auth_transport
    create_streamer(service.engine, platform="instagram", identifier=URL)
    prior = {k: "old.viewer" if ref == "instagram_user" else "old-password" for ref, (k, _) in AUTH_CREDENTIALS.items()}
    service.secrets.write_many(prior)
    assert not service.web.instagram_credentials
    with pytest.raises(ExternalHeld):
        replace(viewer.grant, diagnose=False).check(service.target)
    issue = dict(action="issue", revision=prep.revision, confirmed=True, account="host.a_b", diagnose=True)
    pair = dict(username="new.viewer", password="synthetic-pass")
    for invalid in (issue, dict(**issue, fresh=True, **pair), dict(**issue, fresh=True, record_once=True)):
        with pytest.raises(Rejected):
            prep.act(invalid)
    status = prep.act(dict(**issue, fresh=True))
    assert status["fresh"] and not calls
    start = dict(action="start", revision=status["revision"])
    for invalid in (start, dict(**start, username="new.viewer"), dict(**start, **pair, fresh=True)):
        with pytest.raises(Rejected):
            prep.act(invalid)
    assert not calls
    if case == "cancel":
        prep.cancel()
        with pytest.raises(Rejected):
            prep.act(dict(**start, **pair))
        assert not calls
        return
    login = "bloks/async_action/com.bloks.www.bloks.caa.login.async.send_login_request/"
    if case == "profile":
        auth_code_response(responses)
        responses["bloks/async_action/" + AP_2SV_ENTRYPOINT + "/"] = {
            "layout": {"bloks_payload": {"action": '("com.bloks.www.two_step_verification.has_been_allowed.async")'}},
            "view": {"text": "841"}}
    elif case == "denied":
        responses[login] = httpx.Response(403, json={"status": "fail", "title": "ログインを承認"})
    else:
        responses[login]["login_response"] = {"logged_in_user": {"username": "new.viewer", "pk": "123"}}
        suffix = "" if case == "notification" else ".unrelated"
        responses[login]["action"] = "com.bloks.www.caa.notif_status.async" + suffix
    result = prep.act(dict(**start, **pair))
    flags = result["diagnostic"]
    assert flags["approval_check"] == flags["profile_entry"] == flags["numeric_label"] == (case == "profile")
    assert flags["notification_status"] == (case == "notification")
    assert flags["approval"] == (case == "denied") and not flags["number"]
    assert result["session_saved"] == (case in {"ok", "notification"})
    assert calls.count(login) == 1 and not any("has_been_allowed" in p or "notif_status" in p for p in calls)
    assert viewer._username is viewer._password is viewer._client is viewer.trial is None
    assert "841" not in result["message"]
    fresh = Secrets(service.target.root)
    assert all(fresh.stored[key] == value for key, value in prior.items())
    for value in pair.values():
        assert value not in str(result) + caplog.text + (fresh.instagram_session(trial=True) or "")
    with pytest.raises(Rejected):
        prep.act(dict(**start, **pair))


def test_trial_session_duplicate_key(tmp_path):
    from live_recorder_windows.secrets_env import TRIAL_SESSION, SecretUnavailable

    secrets = Secrets(tmp_path)
    secrets.save_instagram_session("existing", trial=True)
    original = f'{TRIAL_SESSION}=""\n'.encode() + secrets.path.read_bytes()
    secrets.path.write_bytes(original)
    with pytest.raises(SecretUnavailable):
        secrets.save_instagram_session("replacement", trial=True)
    assert secrets.path.read_bytes() == original
    assert Secrets(tmp_path).instagram_session(trial=True) == "existing"


def auth_code_response(responses):
    from aiograpi.mixins.bloks import AP_2SV_CODE_ENTRY, AP_2SV_CODE_ENTRY_ASYNC, AP_2SV_ENTRYPOINT

    prefix = "bloks/async_action/"
    login = prefix + "com.bloks.www.bloks.caa.login.async.send_login_request/"
    submit = prefix + AP_2SV_CODE_ENTRY_ASYNC + "/"
    responses[submit] = responses[login]
    for path, app in ((login, AP_2SV_ENTRYPOINT), (prefix + AP_2SV_ENTRYPOINT + "/", AP_2SV_CODE_ENTRY),
                      ("bloks/apps/" + AP_2SV_CODE_ENTRY + "/", AP_2SV_CODE_ENTRY_ASYNC)):
        responses[path] = {"action": f'"{app}" (f4i (dkc "context_data") (dkc "web-context"))'}
    return login, submit


@pytest.mark.parametrize("local", ["auth"], indirect=True)
@pytest.mark.parametrize("case", ["timeout", "cancel", "busy_revoke"])
def test_auth_termination(local, auth_transport, case, monkeypatch):
    import asyncio
    import sqlite3
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    from httpcore._backends.mock import AsyncMockStream

    from live_recorder_windows.instagram_preparation import AUTH_CREDENTIALS
    from live_recorder_windows.runtime import exclusive

    service, viewer = local
    prep = service.web.preparation
    calls, responses = auth_transport
    create_streamer(service.engine, platform="instagram", identifier=URL)
    for key, _ in AUTH_CREDENTIALS.values():
        service.secrets.write(key, "synthetic")
    prep.act(dict(action="issue", account="host.a_b", confirmed=True, revision=prep.revision))
    start = dict(action="start", revision=prep.revision)
    if case == "busy_revoke":
        auth_code_response(responses)
        assert prep.act(start)["state"] == "two_factor"
        trial = viewer.trial
        revoke = dict(action="revoke", revision=prep.revision)
        with closing(sqlite3.connect(trial.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            with pytest.raises(Rejected) as error:
                prep.act(revoke)
            assert error.value.status == 503 and prep.status()["state"] == "revoke_failed"
        before = calls.copy()
        with pytest.raises(Rejected):
            prep.act(revoke)
        assert prep.act(dict(action="revoke", revision=prep.revision))["state"] == "revoked"
        with closing(sqlite3.connect(trial.path)) as db:
            assert db.execute("SELECT generation FROM instagram_trial").fetchone() == (None,)
        assert calls == before and not prep.status()["can_issue"]
    else:
        reading = threading.Event()
        stopped = threading.Event()

        async def trickle(stream, *args, **kwargs):
            if not reading.is_set():
                reading.set()
                return b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n"
            try:
                await asyncio.sleep(0.05)
                return b" "
            except asyncio.CancelledError:
                stopped.set()
                raise

        monkeypatch.setattr(AsyncMockStream, "read", trickle)
        if case == "timeout":
            prep.mono = time.monotonic() + 3
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(prep.act, start)
            assert reading.wait(5)
            trial = viewer.trial
            if case == "cancel":
                assert prep.act(dict(action="revoke", revision=prep.revision))["state"] == "revoked"
            with pytest.raises(Rejected):
                pending.result(timeout=6)
        assert stopped.is_set() and calls == ["/graphql_www"]
    assert not viewer._client and not viewer.trial and viewer.cancelled.is_set()
    with exclusive(trial.path.parent / "runtime.lock"), exclusive(trial.path.parent / "external.lock"):
        pass


def sample_response(service, responses):
    create_streamer(service.engine, platform="instagram", identifier=URL)
    owner = {"pk": 100, "username": "host.a_b", "is_private": False}
    responses["users/host.a_b/usernameinfo/"] = {"user": owner}
    responses["live/web_info/"] = {"id": 700, "broadcast_status": "live", "visibility": "public",
                                   "broadcast_owner": owner, "dash_abr_playback_url": "https://test.cdninstagram.com/live.mpd"}


@pytest.mark.parametrize("local", ["sample"], indirect=True)
@pytest.mark.parametrize("case", ["offline", "wrong", "cdn", "private", "cancel"])
def test_sample_guard(local, auth_transport, case):
    service, viewer = local
    calls, responses = auth_transport
    sample_response(service, responses)
    live = responses["live/web_info/"]
    if case == "offline":
        live["broadcast_status"] = "offline"
    elif case == "wrong":
        live["broadcast_owner"] = {**live["broadcast_owner"], "pk": 101}
    elif case == "cdn":
        live["dash_abr_playback_url"] = "https://test.cdninstagram.com.invalid/live.mpd"
    elif case == "private":
        live["visibility"] = "private"
    prep = service.web.preparation
    issue = dict(action="issue", account="host.a_b", confirmed=True, username="viewer", password="synthetic",
                 revision=prep.revision)
    with pytest.raises(Rejected):
        prep.act(issue)
    prep.act(dict(**issue, record_once=True))
    start = dict(action="start", revision=prep.revision)
    if case == "cancel":
        prep.cancel()
        with pytest.raises(Rejected):
            prep.act(start)
        assert not calls
        return
    result = prep.act(start)
    assert result["state"] == ("sample_offline" if case == "offline" else "stopped"), calls
    assert calls[-2:] == ["users/host.a_b/usernameinfo/", "live/web_info/"]
    assert not viewer.trial and not list(service.recorder.recording.glob("instagram-*"))


def prepare_sample_session(service, monkeypatch, case="ok"):
    import asyncio

    from aiograpi import Client

    async def settings():
        client = Client(private_transport="requests", public_transport="requests")
        try:
            return client.get_settings()
        finally:
            for transport in (client.private, client.public, client.graphql):
                await transport._client.aclose()

    raw = asyncio.run(settings())
    values = {k: raw[k] for k in ("uuids", "mid", "device_settings", "user_agent", "usdid") if k in raw}
    values["cookies"] = {"ds_user_id": "123", "sessionid": "fixture-session", "csrftoken": "fixture-csrf"}
    values["authorization_data"] = {"ds_user_id": "456" if case == "mismatch" else "123"}
    service.secrets.save_instagram_session(json.dumps(values), trial=case != "normal_only")
    for method in ("login", "login_by_sessionid", "bloks_caa_login"):
        monkeypatch.setattr(Client, method, lambda *_a, **_kw: pytest.fail("再ログイン"))


@pytest.mark.parametrize("local", ["reuse"], indirect=True)
@pytest.mark.parametrize("case", ["offline", "denied", "private", "wrong", "normal_only", "mismatch", "cancel", "429"])
def test_reuse_sample(local, auth_transport, monkeypatch, case, caplog):
    import httpx

    from live_recorder_windows.external import ExternalHeld

    service, viewer = local
    prep = service.web.preparation
    calls, responses = auth_transport
    sample_response(service, responses)
    prepare_sample_session(service, monkeypatch, case)
    before = service.secrets.path.read_bytes()
    with pytest.raises(ExternalHeld):
        replace(viewer.grant, record_once=False).check(service.target)
    profile, live = "users/host.a_b/usernameinfo/", "live/web_info/"
    if case == "denied":
        responses[live] = httpx.Response(401, json={"message": "login_required"})
    elif case == "429":
        responses[profile] = httpx.Response(429, json={"status": "fail"})
    elif case == "wrong":
        responses[live]["broadcast_owner"] = dict(responses[live]["broadcast_owner"], pk=101)
    elif case == "private":
        responses[profile]["user"]["is_private"] = True
    else:
        responses[live]["broadcast_status"] = "offline"
    issue = dict(action="issue", account="host.a_b", confirmed=True, record_once=True, revision=prep.revision)
    for invalid in (issue, dict(**issue, reuse=True, username="viewer", password="synthetic")):
        with pytest.raises(Rejected):
            prep.act(invalid)
    assert prep.act(dict(**issue, reuse=True))["reuse"] and not calls
    start = dict(action="start", revision=prep.revision)
    if case == "cancel":
        prep.cancel()
    else:
        result = prep.act(start)
        assert result["state"] == ("sample_offline" if case == "offline" else "stopped"), calls
        assert "fixture-session" not in str(result) + caplog.text
    with pytest.raises(Rejected):
        prep.act(start)
    count = 0 if case in {"normal_only", "mismatch", "cancel"} else 1 if case in {"private", "429"} else 2
    assert calls == [profile, live][:count]
    assert service.secrets.path.read_bytes() == before
    assert viewer._client is None and viewer.trial is None and not list(service.recorder.recording.glob("instagram-*"))


@pytest.mark.parametrize("local", ["detail"], indirect=True)
@pytest.mark.parametrize("case", ["active", "missing", "wrong_id", "denied", "private", "offline", "wrong_owner",
                                  "not_found", "malformed", "restricted", "conflict", "invalid_cdn"])
def test_sample_detail(local, auth_transport, monkeypatch, case):
    import httpx

    from live_recorder_windows.external import ExternalHeld

    service, viewer = local
    calls, responses = auth_transport
    sample_response(service, responses)
    prepare_sample_session(service, monkeypatch)
    with pytest.raises(ExternalHeld):
        replace(viewer.grant, reuse=False).check(service.target)
    profile, live, detail = "users/host.a_b/usernameinfo/", "live/web_info/", "live/700/info/"
    info = responses[live]
    info["broadcast_status"] = "active"
    responses[detail] = dict(info)
    if case == "active":
        responses[live] = {"broadcast": info}
    elif case == "wrong_owner":
        info["broadcast_owner"] = dict(info["broadcast_owner"], pk=101)
        del info["visibility"]
    elif case == "private":
        info["visibility"] = "private"
    elif case == "offline":
        info["broadcast_status"] = "hard_stop"
    elif case == "not_found":
        responses[live] = httpx.Response(404, json={"message": "fixture-private"})
    elif case == "malformed":
        responses[live] = httpx.Response(200, text="fixture-private")
    elif case == "conflict":
        info["internal_only"] = True
    elif case == "invalid_cdn":
        info["dash_abr_playback_url"] = "https://other.invalid/fixture-private"
    else:
        del info["visibility"]
        if case == "missing":
            del responses[detail]["visibility"]
        elif case == "denied":
            responses[detail] = httpx.Response(403, json={"message": "fixture-private"})
        elif case == "restricted":
            responses[detail]["is_close_friends_only"] = True
        elif case == "wrong_id":
            responses[detail]["id"] = 701
    prep = service.web.preparation
    attempts = []
    viewer.save_sample = lambda bid, url: attempts.append(bid) or "sample_saved"
    prep.act(dict(action="issue", account="host.a_b", confirmed=True, record_once=True, reuse=True, revision=prep.revision))
    result = prep.act(dict(action="start", revision=prep.revision))
    expected = {"active": "sample_saved", "offline": "sample_offline"}.get(case, "stopped")
    assert result["state"] == expected, result["sample_checks"]
    assert attempts == (["700"] if case == "active" else [])
    assert calls == [profile, live] + ([detail] if case in {"missing", "wrong_id", "denied", "restricted"} else [])
    last = result["sample_checks"]["detail" if len(calls) == 3 else "broadcast"]
    assert last["http"] == {"not_found": 404, "denied": 403}.get(case, 200)
    if case == "missing":
        assert last["missing"] == ["public"] and last["live"] == "active"
    assert "fixture-private" not in str(result) and "cdninstagram" not in str(result)
    assert viewer.trial is None and not result["can_issue"]


@pytest.mark.parametrize("local", ["visibility"], indirect=True)
@pytest.mark.parametrize(("fields", "ok"), [
    ({"is_public": True}, True), ({"broadcast_visibility": "public"}, True),
    ({}, False), ({"is_public": False}, False), ({"is_public": 1}, False),
    ({"is_public": True, "is_close_friends_only": True}, False),
    ({"is_public": True, "internal_only": True}, False),
    ({"is_public": True, "visibility": False}, False),
    ({"is_public": True, "visibility": "0"}, False),
    ({"is_public": True, "visibility": 0.0}, False),
    ({"is_public": True, "visibility": 1}, False),
])
def test_sample_numeric_visibility(local, fields, ok):
    from live_recorder_windows.instagram_connection import ViewerError

    _, viewer = local
    viewer.sample_stage = "broadcast"
    info = {"id": 700, "broadcast_status": "active", "visibility": 0, "internal_only": False,
            "broadcast_owner": {"pk": 100, "username": "host.a_b", "is_private": False},
            "dash_abr_playback_url": "https://test.cdninstagram.com/live.mpd", **fields}
    if ok:
        assert viewer._sample_info(info, "100") == ("700", info["dash_abr_playback_url"])
    else:
        with pytest.raises(ViewerError):
            viewer._sample_info(info, "100")


@pytest.mark.parametrize("local", ["visibility"], indirect=True)
@pytest.mark.parametrize(("field", "value", "classification"), [
    ("owner_private", True, "restricted"), ("internal_only", 0, "zero"),
    ("is_close_friends_only", True, "restricted"), ("is_subscriber_only", None, "null"),
    ("is_exclusive", 1, "one"), ("is_private", "false", "text"), ("is_public", False, "restricted"),
    ("visibility", "private", "restricted"), ("visibility", "shown", "shown_unknown"),
    ("audience", {"fixture-private": True}, "other"), ("broadcast_visibility", "fixture-private", "text"),
])
def test_sample_visibility(local, auth_transport, monkeypatch, field, value, classification):
    from live_recorder_windows.external import ExternalHeld

    service, viewer = local
    calls, responses = auth_transport
    sample_response(service, responses)
    prepare_sample_session(service, monkeypatch)
    assert viewer.grant.scope == "instagram-sample-visibility-30s"
    with pytest.raises(ExternalHeld):
        replace(viewer.grant, detail_once=False).check(service.target)
    info = responses["live/web_info/"]
    info.update(broadcast_status="active", internal_only=False, is_public=True)
    if field == "owner_private":
        info["broadcast_owner"] = dict(info["broadcast_owner"], is_private=value)
    else:
        info[field] = value
    prep = service.web.preparation
    viewer.save_sample = lambda *_: pytest.fail("公開未確認で録画")
    prep.act(dict(action="issue", account="host.a_b", confirmed=True, record_once=True, reuse=True, revision=prep.revision))
    result = prep.act(dict(action="start", revision=prep.revision))
    assert result["state"] == "stopped" and not result["can_issue"]
    assert calls == ["users/host.a_b/usernameinfo/", "live/web_info/"]
    check = result["sample_checks"]["broadcast"]
    assert check["result"] == "restricted" and check["access"][field] == classification
    assert all(v in ("clear", "public") for k, v in check["access"].items() if k != field)
    assert "fixture-private" not in str(result) and "cdninstagram" not in str(result)


@pytest.mark.parametrize("local", ["manual"], indirect=True)
def test_manual_sample_repeat(local, auth_transport, monkeypatch):
    from live_recorder_windows import instagram_trial
    from live_recorder_windows.external import ExternalHeld

    service, first = local
    prep = service.web.preparation
    calls, responses = auth_transport
    sample_response(service, responses)
    prepare_sample_session(service, monkeypatch)
    before = service.secrets.path.read_bytes()
    with pytest.raises(ExternalHeld):
        replace(first.grant, reuse=False).check(service.target)
    issue = dict(action="issue", account="host.a_b", confirmed=True, record_once=True, reuse=True)
    for fields in ({}, {"manual": False}, {"manual": True, "password": "fixture"}):
        with pytest.raises(Rejected):
            prep.act(dict(issue, revision=prep.revision, **fields))
    issue["manual"] = True
    stale = dict(issue, revision=prep.revision)
    issued = prep.act(stale)
    assert not calls and issued["manual"]
    responses["live/web_info/"]["broadcast_status"] = "offline"
    start = dict(action="start", revision=issued["revision"])
    result = prep.act(start)
    assert result["state"] == "sample_offline" and not result["can_issue"] and 0 < result["retry_after"] <= 600
    assert first.trial is None and first._client is None and first.shutting_down
    for body in (stale, start, dict(issue, revision=result["revision"])):
        with pytest.raises(Rejected):
            prep.act(body)
    wall, tick = time.time, time.monotonic
    monkeypatch.setattr(time, "time", lambda: wall() + 601)
    assert not prep.status()["can_issue"]
    monkeypatch.setattr(time, "monotonic", lambda: tick() + 601)
    monkeypatch.setattr(instagram_trial, "monotonic", time.monotonic)
    assert prep.status()["can_issue"] and len(calls) == 2
    second = prep.act(dict(issue, revision=prep.revision))
    assert prep.viewer is service.recorder.instagram and prep.viewer is not first
    assert second["sample_stage"] == "idle" and second["sample_checks"] == {}
    with pytest.raises(Rejected):
        prep.act(start)
    result = prep.act(dict(action="start", revision=second["revision"]))
    assert result["state"] == "sample_offline" and not result["can_issue"]
    assert calls == ["users/host.a_b/usernameinfo/", "live/web_info/"] * 2
    assert service.secrets.path.read_bytes() == before


@pytest.mark.parametrize("local", ["manual"], indirect=True)
@pytest.mark.parametrize("case", ["cancel", "missing", "denied", "not_found", "storage", "shutdown"])
def test_manual_sample_stop(local, auth_transport, monkeypatch, case):
    import httpx

    from live_recorder_windows.runtime import Target

    service, viewer = local
    prep = service.web.preparation
    calls, responses = auth_transport
    sample_response(service, responses)
    if case != "missing":
        prepare_sample_session(service, monkeypatch)
    viewer.expires = time.time() - 1  # Webを起動したまま待機しても、次の発行から10分。
    issue = dict(action="issue", account="host.a_b", confirmed=True, record_once=True, reuse=True, manual=True)
    if case == "missing":
        assert not prep.status()["can_issue"] and not prep.status()["session_saved"]
        with pytest.raises(Rejected):
            prep.act(dict(issue, revision=prep.revision))
        assert not calls and not viewer.trial
        return
    assert prep.status()["can_issue"] and prep.status()["session_saved"]
    issued = prep.act(dict(issue, revision=prep.revision))
    assert issued["deadline"] > time.time() + 590
    start = dict(action="start", revision=issued["revision"])
    live = "live/web_info/"
    if case in {"cancel", "storage", "shutdown"}:
        if case == "cancel":
            prep.cancel()
        elif case == "storage":
            monkeypatch.setattr(Target, "media_ready", lambda *_: False)
        else:
            service.recorder.begin_shutdown(time.monotonic() + 5)
        with pytest.raises(Rejected):
            prep.act(start)
        assert not calls and not viewer.trial
        assert prep.status()["can_issue"] == (case != "shutdown")
        return
    responses[live] = httpx.Response(404 if case == "not_found" else 401, json={"status": "fail"})
    result = prep.act(start)
    assert result["state"] == "stopped" and not result["can_issue"]
    assert calls == ["users/host.a_b/usernameinfo/", live]
    assert ("404" if case == "not_found" else "専用セッション") in result["message"]
    assert not viewer.trial and not list(service.recorder.recording.glob("instagram-*"))


@pytest.mark.parametrize("local", ["public"], indirect=True)
@pytest.mark.parametrize("case", ["unknown", "limited", "wrong_id", "private", "denied", "conflict", "wrong_owner"])
def test_sample_public(local, auth_transport, monkeypatch, case):
    import httpx

    from live_recorder_windows.external import ExternalHeld

    service, viewer = local
    calls, responses = auth_transport
    sample_response(service, responses)
    prepare_sample_session(service, monkeypatch)
    assert viewer.grant.scope == "instagram-sample-public-30s"
    with pytest.raises(ExternalHeld):
        replace(viewer.grant, visibility_once=False).check(service.target)
    live, detail = "live/web_info/", "live/700/info/"
    info = responses[live]
    info.update(visibility=0, internal_only=False, broadcast_status="active")
    responses[detail] = dict(info)
    if case == "limited":
        info["is_close_friends_only"] = True
    elif case == "wrong_id":
        responses[detail].update(id=701, is_public=True)
    elif case == "private":
        responses[detail]["visibility"] = "private"
    elif case == "denied":
        responses[detail] = httpx.Response(403, json={"message": "fixture-private"})
    elif case == "conflict":
        responses[detail].update(is_public=True, is_subscriber_only=True)
    elif case == "wrong_owner":
        info["broadcast_owner"] = dict(info["broadcast_owner"], pk=101)
    viewer.save_sample = lambda *_: pytest.fail("公開未確認で録画")
    prep = service.web.preparation
    prep.act(dict(action="issue", account="host.a_b", confirmed=True, record_once=True, reuse=True, revision=prep.revision))
    result = prep.act(dict(action="start", revision=prep.revision))
    assert result["state"] == "stopped" and not result["can_issue"]
    assert calls == ["users/host.a_b/usernameinfo/", live] + ([] if case in {"limited", "wrong_owner"} else [detail])
    if case == "unknown":
        assert result["sample_checks"]["detail"]["missing"] == ["public"]
    assert "fixture-private" not in str(result) and "cdninstagram" not in str(result)


@pytest.mark.serial
@pytest.mark.parametrize("local", ["sample", "reuse", "detail", "visibility", "public", "manual"], indirect=True)
def test_sample_web(local, auth_transport, ui, dash, monkeypatch):
    import os

    from playwright.sync_api import expect

    from live_recorder_windows import media
    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.runtime import process_creation_time

    service, viewer = local
    calls, responses = auth_transport
    sample_response(service, responses)
    if viewer.detail_once:
        info = responses["live/web_info/"]
        info["broadcast_status"] = "active"
        if viewer.grant.visibility_once:
            info.update(visibility=0, internal_only=False, is_public=True)
        responses["live/700/info/"] = dict(info)
        if viewer.grant.public_once:
            del info["is_public"]
        else:
            del info["dash_abr_playback_url"]
    service.target.endpoint.write_text(json.dumps({"project_root": str(service.target.root), "pid": os.getpid(),
                                                    "pid_created_at": process_creation_time(os.getpid())}), encoding="utf8")
    capture = media.capture_stream

    def local_media(source, quality, raw, settings, end, *args, **kwargs):
        viewer.trial.check_sample("700", source.hosts)
        with pytest.raises(ExternalHeld):
            viewer.trial.check_sample("700", ("other.fbcdn.net",))
        assert 0 < end - time.monotonic() <= 30
        source.port, source.manifest = dash.port, None
        return capture(source, quality, raw, settings, min(end, time.monotonic() + 6), *args, **kwargs)

    monkeypatch.setattr(media, "capture_stream", local_media)
    if viewer.reuse:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(prepare_sample_session, service, monkeypatch).result()
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    ui.click("#ig-open")
    if viewer.reuse:
        expect(ui.locator("#ig-user, #ig-password, #ig-saved")).to_have_count(0)
    else:
        ui.fill("#ig-user", "viewer")
        ui.fill("#ig-password", "synthetic")
    ui.check("#ig-confirm")
    ui.get_by_role("button", name="照会して録画" if viewer.reuse else "認証して録画").click()
    expect(ui.locator("#ig-status")).to_contain_text("MP4", timeout=45000)
    paths = ["users/host.a_b/usernameinfo/", "live/web_info/"]
    if viewer.detail_once:
        paths.append("live/700/info/")
    assert (calls if viewer.reuse else calls[-2:]) == paths
    assert viewer.trial is None and len(list(service.recorder.recording.glob("instagram-*/sample.mp4"))) == 1
    if viewer.grant.manual:
        from types import SimpleNamespace

        from live_recorder_windows import instagram_preparation

        expect(ui.locator("#ig-status")).to_contain_text("次回開始")
        expect(ui.locator("#ig-open")).to_be_hidden()
        # 表示時刻だけを進める。次回の確認画面を開くだけでは再送も台帳更新もない。
        clock = SimpleNamespace(time=lambda: time.time() + 601, monotonic=lambda: time.monotonic() + 601)
        monkeypatch.setattr(instagram_preparation, "time", clock)
        ui.click('[data-ig="refresh"]')
        ui.click("#ig-open")
        expect(ui.locator("#ig-confirm")).not_to_be_checked()
        ui.get_by_role("dialog").get_by_role("button", name="キャンセル").click()
        assert calls == paths


@pytest.mark.parametrize("local", ["auth"], indirect=True)
@pytest.mark.parametrize("first,last,verify", [("123", "123", False), ("124", "123", False),
                                                ("123", "124", True), ("124", "123", True), ("bad", "123", False),
                                                ("123,456", "123", False), ("123,456", "123", True)])
def test_embedded_identity_cookies(local, auth_transport, first, last, verify):
    from live_recorder_windows.instagram_preparation import AUTH_CREDENTIALS

    service, _ = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    service.secrets.write_many({name: "synthetic" for name, _ in AUTH_CREDENTIALS.values()})
    _, responses = auth_transport
    target = auth_code_response(responses)[1] if verify else next(k for k in responses if "send_login_request" in k)
    raw = {"login_response": json.dumps({"logged_in_user": {"pk": 123}}),
           "cookies": f"Set-Cookie: ds_user_id={first}; Path=/a\r\nSet-Cookie: ds_user_id={last}; Path=/b\r\n"
                      "Set-Cookie: sessionid=fixture-session\r\nSet-Cookie: csrftoken=fixture-csrf"}
    responses[target] = {"layout": {"bloks_payload": {"action": json.dumps(json.dumps(raw))}}}
    prep.act(dict(action="issue", account="host.a_b", confirmed=True, revision=prep.revision))
    result = prep.act(dict(action="start", revision=prep.revision))
    if verify:
        assert result["state"] == "two_factor"
        result = prep.act(dict(action="verify", revision=prep.revision, code="123456"))
    assert result["state"] == ("authenticated" if first == last else "stopped")


@pytest.mark.parametrize("local", ["auth"], indirect=True)
def test_invalid_saved_login_before_issue(local):
    from live_recorder_windows.instagram_preparation import AUTH_CREDENTIALS

    service, viewer = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    for ref, (key, _) in AUTH_CREDENTIALS.items():
        service.web._write_secret(ref, key, "invalid-name" if ref == "instagram_user" else "synthetic")
    with pytest.raises(Rejected):
        prep.act(dict(action="issue", account="host.a_b", confirmed=True, revision=prep.revision))
    assert prep.state == "unset" and viewer.trial is None and not viewer._attempted


@pytest.mark.parametrize("local", ["auth"], indirect=True)
def test_login_pair_requires_valid_grant_and_atomic_save(local, monkeypatch):
    from live_recorder_windows.instagram_preparation import AUTH_CREDENTIALS

    service, viewer = local
    create_streamer(service.engine, platform="instagram", identifier=URL)
    prep = service.web.preparation
    user, password = (v[0] for v in AUTH_CREDENTIALS.values())
    service.secrets.write(user, "old")
    initial = service.secrets.path.read_bytes()
    issue = dict(action="issue", revision=prep.revision, account="host.a_b", confirmed=True,
                 username="@New.Viewer", password="synthetic-secret")
    for invalid in (dict(revision="obsolete"), dict(account="other"), dict(confirmed=False),
                    dict(username="a b"), dict(password=""), dict(password="a\nb"), dict(viewer_id="1")):
        with pytest.raises(Rejected):
            prep.act({**issue, **invalid})
    with monkeypatch.context() as m:
        m.setenv(password, "external")
        with pytest.raises(Rejected):
            prep.act(issue)
    assert service.secrets.path.read_bytes() == initial and prep.state == "unset"
    result = prep.act(issue)
    assert result["state"] == "issued" and viewer.trial is None
    assert not any(value in str(result) for value in ("new.viewer", "synthetic-secret"))
    assert (service.secrets.stored[user], service.secrets.stored[password]) == ("new.viewer", "synthetic-secret")
    with pytest.raises(Rejected):
        prep.act({**issue, "username": "another"})
    assert Secrets(service.target.root).stored[user] == "new.viewer"


@pytest.mark.parametrize("local,cancel_busy", [("auth", False), ("auth", True), ("diagnose", False),
                                               ("fresh", False)], indirect=["local"])
def test_web_auth_only(local, auth_transport, ui, tmp_path, cancel_busy):
    import sqlite3
    from contextlib import closing

    from playwright.sync_api import expect

    service, viewer = local
    calls, responses = auth_transport
    create_streamer(service.engine, platform="instagram", identifier=URL)
    login, submit = auth_code_response(responses)
    if cancel_busy:
        service.secrets.write_many({name: "synthetic" for name, _ in viewer.credentials.values()})
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    ui.set_viewport_size({"width": 390, "height": 780})
    ui.get_by_role("button", name="ログイン", exact=True).press("Enter")
    dialog = ui.get_by_role("dialog", name="Instagram にログイン")
    expect(dialog).to_be_visible()
    if viewer.fresh:
        expect(ui.locator("#ig-saved")).to_have_count(0)
        expect(dialog).to_contain_text("別の視聴者アカウント")
    expect(ui.locator("#ig-user")).to_be_focused()
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    dialog.screenshot(path=tmp_path / "login.png")
    ui.fill("#ig-user", "synthetic")
    ui.fill("#ig-password", "discarded")
    ui.click('[data-reveal="ig-password"]')
    expect(ui.locator("#ig-password")).to_have_attribute("type", "text")
    ui.keyboard.press("Escape")
    expect(ui.locator("#ig-open")).to_be_focused()
    ui.click("#ig-open")
    for field in ("#ig-user", "#ig-password"):
        expect(ui.locator(field)).to_have_value("")
        expect(ui.locator(field)).to_have_attribute("type", "password")
    ui.fill("#ig-user", "synthetic")
    ui.fill("#ig-password", "synthetic-pass")
    expect(ui.locator("#ig-viewer, #ig-host")).to_have_count(0)
    ui.press("#ig-password", "Enter")
    expect(dialog).to_be_visible()
    assert not calls
    if cancel_busy:
        ui.check("#ig-saved")
        expect(ui.locator("#ig-password")).not_to_be_visible()
        expect(ui.locator("#ig-password")).to_have_value("")
    else:
        expect(ui.locator("#ig-saved")).not_to_be_visible()
    ui.check("#ig-confirm")
    dialog.get_by_role("button", name="実認証を開始").press("Enter")
    expect(dialog).not_to_be_visible()
    expect(ui.locator("#ig-password")).to_have_value("")
    expect(ui.locator("#ig-status")).to_contain_text("二段階", timeout=20000)
    expect(ui.locator("#ig-code")).to_be_focused()
    assert "synthetic-pass" not in ui.content()
    if viewer.fresh:
        assert not service.secrets.path.exists()
    else:
        assert b"synthetic-pass" not in service.secrets.path.read_bytes()
    ui.set_viewport_size({"width": 390, "height": 780})
    assert ui.evaluate("document.documentElement.scrollWidth <= innerWidth")
    ui.locator(".ig-trial").screenshot(path=tmp_path / "auth.png")
    if cancel_busy:
        with closing(sqlite3.connect(viewer.trial.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            with ui.expect_response(lambda r: r.url.endswith("/instagram/trial") and r.request.method == "POST") as result:
                ui.click("[data-ig=revoke]")
            assert result.value.status == 503
            expect(ui.locator("#ig-status")).to_contain_text("もう一度")
        ui.click("[data-ig=revoke]")
        expect(ui.locator("#ig-status")).to_contain_text("取消済み")
        expect(ui.locator("[data-ig=issue]")).not_to_be_visible()
        assert submit not in calls and not viewer.trial
        return
    ui.fill("#ig-code", "123456")
    ui.locator("[data-ig=verify]").press("Enter")
    expect(ui.locator("#ig-status")).to_contain_text("視聴者IDを自動取得しました")
    if viewer.diagnostic is not None:
        expect(ui.locator("#ig-status")).to_contain_text("専用セッションを暗号化して保存しました")
    if viewer.fresh:
        from live_recorder_windows.instagram_preparation import AUTH_CREDENTIALS

        current = Secrets(service.target.root)
        assert all(current.state(key) == "unset" for key, _ in AUTH_CREDENTIALS.values())
        assert current.instagram_session(trial=True) and current.instagram_session() is None
    assert calls.count(login) == calls.count(submit) == 1 and viewer.trial is None
    expect(ui.locator("[data-ig=start]")).not_to_be_visible()


@pytest.mark.parametrize("local", ["auth", "login"], indirect=True)
def test_instagram_partial_success(local, auth_transport, ui):
    from playwright.sync_api import expect

    service, viewer = local
    calls, responses = auth_transport
    login, submit = auth_code_response(responses)
    if viewer:
        create_streamer(service.engine, platform="instagram", identifier=URL)
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    # 実際のローカルPOSTを処理した後、最初の成功本文だけを破損させる。
    ui.evaluate("""() => {
      const request = window.fetch;
      window.posts = [];
      window.fetch = async (url, init) => {
        const response = await request(url, init);
        if (String(url).includes("/instagram/") && init?.method === "POST") {
          window.posts.push(JSON.parse(init.body).action);
          if (response.ok && window.posts.length === 1)
            return new Response(String(url).endsWith("/trial") ? '{"state":"issued"}' : '{');
        }
        return response;
      };
    }""")
    ui.click("#ig-open")
    ui.fill("#ig-user", "viewer")
    ui.fill("#ig-password", "synthetic")
    if viewer:
        ui.check("#ig-confirm")
    ui.press("#ig-password", "Enter")
    status = ui.locator("#ig-status")
    if viewer:
        expect(status).to_contain_text("発行済み", timeout=20000)
        expect(ui.locator('[data-secret^="instagram_"] .bdg.ok')).to_have_count(2)
        assert ui.evaluate("window.posts") == ["issue"] and not calls
        ui.click("[data-ig=revoke]")
        expect(status).to_contain_text("取消済み")
    else:
        expect(status).to_contain_text("二段階", timeout=30000)
        expect(ui.locator("#ig-code")).to_be_visible()
        assert ui.evaluate("window.posts") == ["start"] and calls.count(login) == 1 and submit not in calls
        ui.click("#ig-cancel")
        expect(status).to_contain_text("キャンセルしました")


@pytest.mark.parametrize("local", ["login"], indirect=True)
def test_instagram_cancel_before_start(local, auth_transport, ui):
    from playwright.sync_api import expect

    service, _ = local
    calls, _ = auth_transport
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    held = []

    def hold_start(route):
        if route.request.method == "POST" and route.request.post_data_json["action"] == "start":
            held.append(route)
        else:
            route.continue_()

    ui.route("**/instagram/login", hold_start)
    ui.click("#ig-open")
    ui.fill("#ig-user", "viewer")
    ui.fill("#ig-password", "synthetic")
    with ui.expect_request("**/instagram/login"):
        ui.press("#ig-password", "Enter")
    ui.click("#ig-cancel")
    expect(ui.locator("#ig-status")).to_contain_text("キャンセルしました")
    with ui.expect_response("**/instagram/login") as late:
        held[0].continue_()
    assert late.value.status == 409
    assert not calls and not service.secrets.path.exists() and service.web.instagram_login.viewer is None
    expect(ui.locator("#ig-open")).to_be_visible()


@pytest.mark.parametrize("local", ["login"], indirect=True)
def test_instagram_refresh_race(local, auth_transport, ui):
    import sqlite3
    from contextlib import closing

    from playwright.sync_api import expect

    service, _ = local
    calls, responses = auth_transport
    auth_code_response(responses)
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    ui.click("#ig-open")
    ui.fill("#ig-user", "bad-name")
    ui.fill("#ig-password", "synthetic")
    ui.press("#ig-password", "Enter")
    error = ui.locator("#ig-error")
    expect(ui.locator("#ig-status")).to_have_text("未ログイン")
    expect(error).not_to_be_empty()
    message = error.inner_text()
    with ui.expect_response(lambda r: r.url.endswith("/instagram/login") and r.request.method == "GET"):
        ui.click("#ig-refresh")
    expect(error).to_have_text(message)
    assert not calls
    ui.evaluate("""() => {
      const request = window.fetch;
      window.fetch = async (url, init) => {
        if (!String(url).endsWith("/instagram/login")) return request(url, init);
        if (init?.method !== "POST") return new Response("", {status: 503});
        const response = await request(url, init);
        await new Promise(resolve => {
          window.finishPost = resolve;
          document.body.dataset.postHeld = "1";
        });
        window.fetch = request;
        return response;
      };
    }""")
    ui.click("#ig-open")
    ui.fill("#ig-user", "viewer")
    ui.fill("#ig-password", "synthetic")
    ui.press("#ig-password", "Enter")
    ui.wait_for_selector('body[data-post-held="1"]', timeout=30000)
    ui.click("#ig-refresh")
    expect(error).to_contain_text("再確認")
    ui.evaluate("window.finishPost()")
    expect(ui.locator("#ig-code")).to_be_visible()
    expect(error).to_be_empty()
    before = calls.copy()
    with closing(sqlite3.connect(service.web.instagram_login.viewer.trial.path)) as db:
        db.execute("BEGIN IMMEDIATE")
        ui.click("#ig-cancel")
        expect(ui.locator("#ig-cancel")).to_contain_text("再試行", timeout=10000)
        expect(ui.locator("#ig-open")).to_be_hidden()
    ui.click("#ig-cancel")
    expect(ui.locator("#ig-status")).to_contain_text("キャンセルしました")
    assert calls == before


@pytest.mark.parametrize("local", ["login"], indirect=True)
def test_normal_login_guard_and_cancel(local, auth_transport, monkeypatch):
    from live_recorder_windows import instagram_trial
    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_trial import LoginGrant

    service, _ = local
    calls, responses = auth_transport
    _, submit = auth_code_response(responses)
    control = service.web.instagram_login
    grant = LoginGrant(service.instance_id, time.time() + 30)
    for invalid in (replace(grant, instance_id="old"), replace(grant, expires=0)):
        with pytest.raises(ExternalHeld):
            invalid.check(service.target)
    with pytest.raises(ExternalHeld):
        grant.check(replace(service.target, dedicated=True))
    start = dict(action="start", revision=control.revision, username="test", password="fixture")
    with monkeypatch.context() as m:
        m.setattr(instagram_trial, "LOGIN_ENABLED", False)
        with pytest.raises(ExternalHeld):
            grant.check(service.target)
        with pytest.raises(Rejected):
            control.act(start)
    for extra in ({"username": "https://example.invalid"}, {"password": ""}, {"account": "other"}):
        with pytest.raises(Rejected):
            control.act({**start, **extra})
    assert not calls
    status = control.act(start)
    assert status["state"] == "two_factor"
    assert control.viewer._password is None and control.viewer._client.password is None
    with pytest.raises(Rejected):
        control.act(start)
    control.act(dict(action="cancel", revision=status["revision"]))
    with pytest.raises(Rejected):
        control.act(dict(action="verify", revision=status["revision"], code="123456"))
    assert submit not in calls and not service.secrets.path.exists() and control.viewer is None


@pytest.mark.parametrize("local", ["login"], indirect=True)
def test_normal_login_budget_release_retry(local, auth_transport):
    import sqlite3
    from contextlib import closing

    from live_recorder_windows.external import Budget

    service, _ = local
    calls, responses = auth_transport
    auth_code_response(responses)
    login = service.web.instagram_login
    status = login.act(dict(action="start", revision=login.revision, username="viewer", password="synthetic"))
    assert status["state"] == "two_factor"
    trial = login.viewer.trial
    before = calls.copy()
    other = Budget(trial.path, lock_path=service.target.control / "external.lock")
    other.reserve("twitcasting", maximum=10, seconds=60, expires=time.time() + 30)
    with closing(sqlite3.connect(trial.path)) as db:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(Rejected) as error:
            login.act(dict(action="cancel", revision=status["revision"]))
        assert error.value.status == 503
        assert login.status()["state"] == "revoke_failed" and not trial._permit[0]
        for body in (dict(action="start", username="viewer", password="synthetic"),
                     dict(action="logout"), dict(action="verify", code="123456")):
            with pytest.raises(Rejected):
                login.act(dict(**body, revision=login.revision))
        db.rollback()
        with pytest.raises(Rejected):
            login.act(dict(action="cancel", revision=status["revision"]))
        assert login.act(dict(action="cancel", revision=login.revision))["state"] == "cancelled"
        assert db.execute("SELECT generation FROM instagram_trial").fetchone() == (None,)
        db.execute("UPDATE instagram_trial SET generation='newer'")
        db.commit()
        trial.retry_login_release()
        assert db.execute("SELECT generation FROM instagram_trial").fetchone() == ("newer",)
    assert calls == before


@pytest.mark.parametrize("local", ["login"], indirect=True)
def test_normal_login_storage_recovery(local, monkeypatch, auth_transport):
    from live_recorder_windows.instagram_login import InstagramLogin
    from live_recorder_windows.secrets_env import INSTAGRAM_SESSION

    service, _ = local
    secrets = service.secrets
    secrets.path.write_text(f'{INSTAGRAM_SESSION}="dpapi:v1:invalid"\n', encoding="utf-8")
    secrets.reload()
    assert secrets.state(INSTAGRAM_SESSION) == "unreadable"
    login = InstagramLogin(service)
    assert login.status()["state"] == "unreadable"
    auth_code_response(auth_transport[1])
    login.act(dict(action="start", revision=login.revision, username="viewer", password="synthetic"))
    login.act(dict(action="cancel", revision=login.revision))
    assert login.status()["can_logout"]
    with monkeypatch.context() as m:
        def fail():
            raise OSError
        m.setattr(secrets, "_read_saved", fail)
        with pytest.raises(Rejected) as error:
            login.act(dict(action="logout", revision=login.revision))
        assert error.value.status == 503 and secrets.state(INSTAGRAM_SESSION) == "unverified"
    assert login.status()["state"] == "empty" and secrets.state(INSTAGRAM_SESSION) == "unset"


@pytest.mark.parametrize("local", ["login"], indirect=True)
def test_normal_login_ignores_session_environment(local, monkeypatch, auth_transport):
    from live_recorder_windows.instagram_login import InstagramLogin
    from live_recorder_windows.secrets_env import INSTAGRAM_SESSION

    service, _ = local
    calls, _ = auth_transport
    monkeypatch.setenv(INSTAGRAM_SESSION, "synthetic-environment")
    login = InstagramLogin(service)
    assert login.status()["state"] == "empty" and not login.status()["can_logout"]
    assert service.secrets.get(INSTAGRAM_SESSION) is None and not calls
    status = login.act(dict(action="start", revision=login.revision, username="viewer", password="synthetic"))
    assert status["state"] == "authenticated"
    before = calls.copy()
    service.secrets = Secrets(service.target.root)
    login = InstagramLogin(service)
    assert login.status()["state"] == "saved" and login.session["cookies"]["sessionid"] == "fixture-session"
    assert login.act(dict(action="logout", revision=login.revision))["state"] == "empty"
    assert service.secrets.instagram_session() is None and calls == before


@pytest.mark.parametrize("local", ["login"], indirect=True)
def test_normal_login_uncertain_save(local, monkeypatch, auth_transport):
    from aiograpi import Client

    from live_recorder_windows.secrets_env import INSTAGRAM_SESSION

    service, _ = local
    login = service.web.instagram_login
    calls, _ = auth_transport
    with monkeypatch.context() as m:
        def fail():
            raise OSError
        m.setattr(service.secrets, "_read_saved", fail)
        with pytest.raises(Rejected) as error:
            login.act(dict(action="start", revision=login.revision, username="viewer", password="synthetic"))
        assert error.value.status == 503 and service.secrets.state(INSTAGRAM_SESSION) == "unverified"
        uncertain = login.status()
        assert uncertain["state"] == "storage_error"
        assert login.status() == uncertain
    before = calls.copy()
    monkeypatch.setattr(Client, "_usdid_sign", lambda *_: pytest.fail("復元時に署名"))
    saved = login.status()
    assert saved["state"] == "saved" and saved["can_logout"] and saved["saved"]
    with pytest.raises(Rejected):
        login.act(dict(action="logout", revision=uncertain["revision"]))
    assert login.act(dict(action="logout", revision=saved["revision"]))["state"] == "empty"
    assert calls == before


@pytest.mark.parametrize("local", ["login"], indirect=True)
def test_normal_instagram_login(local, auth_transport, ui, tmp_path, caplog, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from playwright.sync_api import expect

    from live_recorder_windows.instagram_login import InstagramLogin, restore_session
    from live_recorder_windows.secrets_env import INSTAGRAM_SESSION

    service, _ = local
    calls, responses = auth_transport
    login, submit = auth_code_response(responses)
    assert service.recorder.instagram is None and service.web.preparation is None
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    ui.set_viewport_size({"width": 390, "height": 780})
    ui.click("#ig-open")
    expect(ui.locator("#ig-user")).to_be_focused()
    ui.locator("#ig-login").screenshot(path=tmp_path / "normal.png")
    assert not calls and not ui.locator("#ig-confirm, #ig-saved").count()
    ui.fill("#ig-user", "@Synthetic.Viewer")
    ui.fill("#ig-password", "synthetic-private")
    ui.press("#ig-password", "Enter")
    expect(ui.locator("#ig-status")).to_contain_text("二段階", timeout=30000)
    expect(ui.locator("#ig-password")).to_have_value("")
    assert not service.secrets.path.exists()
    ui.fill("#ig-code", "123456")
    ui.press("#ig-code", "Enter")
    expect(ui.locator("#ig-status")).to_contain_text("ログインしました", timeout=30000)
    assert calls.count(login) == calls.count(submit) == 1
    assert service.web.instagram_login.viewer is None
    contents = service.secrets.path.read_text("utf8")
    assert f'{INSTAGRAM_SESSION}="dpapi:v1:' in contents
    secrets = Secrets(service.target.root)
    settings = service.web.instagram_login.session
    assert settings["cookies"]["sessionid"] == "fixture-session" and settings["uuids"]
    for value in ("synthetic.viewer", "synthetic-private", "fixture-session", "fixture-csrf"):
        assert value not in (ui.content() + contents + caplog.text).lower()
    assert "synthetic" not in str(settings).lower()
    before = calls.copy()
    service.secrets = secrets
    from aiograpi import Client

    assert settings["usdid"]["private_key"]
    monkeypatch.setattr(Client, "_usdid_sign", lambda *_: pytest.fail("復元時に署名"))
    # 製品の起動と同様に、Playwrightの実行ループ外で復元する。
    with ThreadPoolExecutor(1) as pool:
        restored = pool.submit(InstagramLogin, service).result(15)
    assert restored.status()["state"] == "saved" and restored.session == settings
    ui.click("#ig-logout")
    ui.get_by_role("alertdialog").get_by_role("button", name="ログアウト", exact=True).click()
    expect(ui.locator("#ig-status")).to_contain_text("未ログイン")
    assert calls == before and restore_session(Secrets(service.target.root)) is None


def test_sdk_login_preflight_rejected(protocol, monkeypatch):
    import httpx
    from aiograpi import Client

    service, viewer, calls, responses, original = protocol
    monkeypatch.setattr(Client, "bloks_caa_login", original)
    responses["/graphql_www"] = httpx.Response(401, json={"message": "login_required"})
    probe, _ = viewer.resolve("host.a_b")
    assert calls == [("POST", "/graphql_www")]
    assert probe.reason == "instagram_expired"
    assert viewer._client.password is None
    assert viewer.resolve("host.a_b")[0].state == "RESTRICTED"
    assert len(calls) == 1


@pytest.mark.parametrize("failure", [None, "timeout", "disconnect", "read", "connect"])
def test_sdk_caa_code_only_via_web(protocol, monkeypatch, capsys, caplog, failure):
    import httpx
    from aiograpi.mixins.bloks import AP_2SV_CODE_ENTRY, AP_2SV_CODE_ENTRY_ASYNC, AP_2SV_ENTRYPOINT

    prepare_login(protocol, monkeypatch)
    _, viewer, calls, responses, _ = protocol
    monkeypatch.setattr("builtins.input", lambda *args: pytest.fail("SDK requested terminal input"))

    def context(app):
        return {"action": f'"{app}" (f4i (dkc "context_data") (dkc "offline-context"))'}

    prefix = "bloks/async_action/"
    login = prefix + "com.bloks.www.bloks.caa.login.async.send_login_request/"
    responses[prefix + AP_2SV_CODE_ENTRY_ASYNC + "/"] = responses[login]
    responses[login] = context(AP_2SV_ENTRYPOINT)
    responses[prefix + AP_2SV_ENTRYPOINT + "/"] = context(AP_2SV_CODE_ENTRY)
    responses["bloks/apps/" + AP_2SV_CODE_ENTRY + "/"] = context(AP_2SV_CODE_ENTRY_ASYNC)
    assert viewer.authenticate("") == "two_factor"
    assert viewer._client.code_context == "offline-context"
    submit = prefix + AP_2SV_CODE_ENTRY_ASYNC + "/"
    if failure:
        async def no_wait(_):
            pass
        monkeypatch.setattr("asyncio.sleep", no_wait)
        responses[submit] = httpx.Response(408, json={}) if failure == "timeout" else httpx.RemoteProtocolError("EOF")
    if failure in {"read", "connect"}:
        responses[submit] = httpx.ReadTimeout("read") if failure == "read" else httpx.ConnectError("connect")
    assert viewer.authenticate("067891") == ("stopped" if failure else "active")
    assert calls.count(("POST", submit)) == 1
    assert viewer._client.code_context is None and not hasattr(viewer, "_code") and not viewer._client.password
    assert viewer._client.last_response is None
    assert calls.count(("POST", login)) == 1
    output = capsys.readouterr()
    for value in ("fixture-viewer", "fixture-password", "067891", "fixture-session"):
        assert value not in output.out + output.err + caplog.text


@pytest.mark.parametrize(("code", "reason"), [(429, "rate_limited_429"), (403, "instagram_restricted"),
                                              (302, "instagram_restricted"), (500, "instagram_unknown")])
def test_sdk_no_retry_or_redirect(protocol, code, reason):
    import httpx

    service, viewer, calls, responses, _ = protocol
    responses["live/web_info/"] = httpx.Response(code, headers={"Location": "https://unknown.invalid/", "Retry-After": "15"})
    assert viewer.resolve("host.a_b")[0].reason == reason
    if code == 429:
        assert viewer.resolve("host.a_b")[0].budget_wait
        from live_recorder_windows.external import ExternalHeld

        with pytest.raises(ExternalHeld):
            viewer.trial.charge("fbns")
    assert calls == [("GET", "live/web_info/")]


@pytest.mark.parametrize("failure", ["timeout", "disconnect"])
def test_detail_no_sdk_resend(protocol, monkeypatch, failure):
    import httpx

    async def no_wait(_):
        pass

    monkeypatch.setattr("asyncio.sleep", no_wait)
    _, viewer, calls, responses, _ = protocol
    responses["live/700/info/"] = httpx.Response(408, json={}) if failure == "timeout" else httpx.RemoteProtocolError("EOF")
    assert viewer.resolve("host.a_b", expected_id="700")[0].reason == "instagram_detail_pending"
    assert calls == [("GET", "live/700/info/")]


@pytest.mark.parametrize(("message", "reason"), [
    ("login_required", "instagram_expired"), ("challenge_required", "instagram_expired"),
    ("checkpoint_required", "instagram_expired"), ("consent_required", "instagram_restricted"),
    ("feedback_required", "instagram_restricted"), (None, "instagram_unknown"),
])
@pytest.mark.parametrize("heartbeat", [False, True])
def test_web_denial_body(protocol, message, reason, heartbeat):
    import httpx

    _, viewer, calls, responses, _ = protocol
    viewer.resolve("host.a_b", expected_id="700")
    key = "live/700/heartbeat_and_get_viewer_count/" if heartbeat else "live/700/get_comment/"
    responses[key] = (httpx.Response(400, json={"message": message}) if message
                      else httpx.Response(400, text="<html>error</html>"))
    with pytest.raises(ViewerError, match=reason) as caught:
        if heartbeat:
            viewer.check_end("700")
        else:
            viewer.read_page("700", None)
    if message:
        from live_recorder_windows.external import ExternalHeld

        with pytest.raises(ExternalHeld):
            viewer.trial.charge("fbns")
    viewer._failure(caught.value, "host.a_b")
    if message:
        assert viewer.resolve("host.a_b", expected_id="700")[0].state == "RESTRICTED"
    assert len(calls) == 2


def test_sdk_detail_retry_once(protocol):
    service, viewer, calls, responses, _ = protocol
    account = "host.a_b"
    viewer.watch.following[account] = True
    viewer.watch.pending[account] = ["700"]
    responses["live/700/info/"].pop("dash_abr_playback_url")
    assert viewer.resolve(account, monitoring=True)[0].reason == "instagram_detail_pending"
    assert 25 < viewer._detail_retry[account][1] - time.monotonic() <= 30
    viewer.watch.pending[account] = ["700"]
    assert viewer.resolve(account, monitoring=True)[0].reason == "instagram_detail_pending"
    assert len(calls) == 1
    viewer._detail_retry[account] = "700", 0
    with viewer.trial._db() as db:
        db.execute("UPDATE instagram_detail SET due=0,due_mono=0")
    assert viewer.resolve(account, monitoring=True)[0].reason == "instagram_detail_unavailable"
    assert calls == [("GET", "live/700/info/")] * 2 and not viewer._detail_retry


def test_sdk_identity_and_comments(protocol, caplog, monkeypatch):
    from types import SimpleNamespace

    from live_recorder_windows import external, instagram_connection, instagram_trial

    service, viewer, calls, responses, _ = protocol
    caplog.set_level("DEBUG")
    responses["live/web_info/"] = responses["live/700/info/"]
    assert viewer.resolve("host.a_b")[0].state == "LIVE"
    # SQLite の同期書込や並列実行の所要時間に左右されず、送信間隔の境界を検証する。
    wall, mono = time.time(), time.monotonic()
    clock = SimpleNamespace(time=lambda: wall, monotonic=lambda: mono)
    monkeypatch.setattr(external, "time", clock)
    monkeypatch.setattr(instagram_trial, "time", clock)
    monkeypatch.setattr(instagram_trial, "monotonic", clock.monotonic)
    monkeypatch.setattr(instagram_connection, "time", clock)
    page = viewer.read_page("700", None)
    assert not viewer.check_end("700")
    assert page.comments[0].event_id == "345" and page.comments[0].author_id == "235"
    assert page.comments[0].posted_at is not None
    from live_recorder_windows.external import ExternalHeld

    with pytest.raises(ExternalHeld):
        viewer.read_page("700", page.cursor)
    wall += viewer.comment_seconds
    mono += viewer.comment_seconds
    assert viewer.read_page("700", page.cursor).cursor == page.cursor
    assert not viewer.check_end("700")
    assert calls.count(("POST", "live/700/heartbeat_and_get_viewer_count/")) == 1
    wall += viewer.comment_seconds
    mono += viewer.comment_seconds
    responses["live/700/get_comment/"]["broadcast_id"] = "701"
    with pytest.raises(ViewerError, match="identity_unconfirmed"):
        viewer.read_page("700", page.cursor)
    responses["live/web_info/"]["dash_abr_playback_url"] = "https://evil.invalid/l.mpd"
    assert viewer.resolve("host.a_b")[0].reason == "identity_unconfirmed"
    responses["live/web_info/"]["visibility"] = "limited"
    wall += viewer.watch.poll_seconds
    mono += viewer.watch.poll_seconds
    assert viewer.resolve("host.a_b")[0].reason == "instagram_restricted"
    assert all(value not in caplog.text for value in ("private-fixture", "fixture-password", "fixture-session", "fixture-csrf"))


def test_sdk_retry_keeps_notification_and_pinned_id(protocol):
    import httpx

    from live_recorder_windows.external import ExternalHeld

    _, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    viewer.watch.following[host] = True
    push = {"c": "live_broadcast", "ig": "instagram://live?id=700&reel_id=100"}
    viewer._push(push)
    detail = responses["live/700/info/"]
    responses["live/700/info/"] = httpx.Response(503)
    assert viewer.resolve(host, monitoring=True)[0].reason == "instagram_detail_pending"
    viewer._push(push)
    assert viewer.resolve(host, monitoring=True)[0].reason == "instagram_detail_pending"
    assert len(calls) == 1
    viewer.trial.release()
    viewer._detail_retry.clear()
    viewer.acquire()
    assert viewer.resolve(host, monitoring=True)[0].reason == "instagram_detail_pending"
    assert len(calls) == 1
    responses["live/700/info/"] = detail
    viewer._detail_retry[host] = "700", 0
    with viewer.trial._db() as db:
        db.execute("UPDATE instagram_detail SET due=0,due_mono=0")
    assert viewer.resolve(host, monitoring=True)[1].broadcast_id == "700"
    viewer.trial.record("700")
    viewer._push({"c": "live_broadcast", "ig": "instagram://live?id=701&reel_id=100"})
    assert viewer.resolve(host, monitoring=True)[0].reason == "identity_unconfirmed"
    with pytest.raises(ExternalHeld):
        viewer.trial.detail("701")
    with pytest.raises(ExternalHeld):
        viewer._run(host, viewer._web, "701", "0")
    assert viewer.resolve(host, monitoring=True)[1].broadcast_id == "700"
    assert calls == [("GET", "live/700/info/")] * 3


def test_sdk_manual_poll_and_profile_share_wait(protocol):
    service, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    viewer.watch.poll_seconds = 300
    responses["users/100/info/"]["user"]["friendship_status"]["following"] = False
    assert viewer.resolve(host, monitoring=True)[0].state == "OFFLINE"
    sent = list(calls)
    with pytest.raises(Rejected):
        service.recorder.start_instant(URL, "repeat-poll")
    viewer._profile_due.clear()
    viewer.watch.following.clear()
    assert viewer.resolve(host, monitoring=True)[0].reason == "instagram_follow_unknown"
    assert viewer._profile_due[host] > time.monotonic() + 280
    assert viewer.resolve(host)[0].budget_wait
    viewer.trial.record("700")
    assert viewer.resolve(host)[0].budget_wait
    assert calls == sent


def test_stale_follow_during_monitor_off(protocol):
    _, viewer, calls, responses, _ = protocol
    account = "host.a_b"
    viewer.watch.poll_seconds = 300
    viewer.resolve(account, monitoring=True)
    viewer.pump([])
    responses["users/100/info/"]["user"]["friendship_status"]["following"] = False
    viewer._profile_due[account] = 0
    with viewer.trial._db() as db:
        db.execute("UPDATE instagram_interval SET next=0,next_mono=0 WHERE name='profile:100'")
    assert viewer.resolve(account)[0].state == "OFFLINE"
    assert viewer.resolve(account)[0].budget_wait
    assert viewer.resolve(account, monitoring=True)[0].budget_wait
    assert viewer.watch.following[account] is False
    assert calls.count(("GET", "live/web_info/")) == 2
    assert calls.count(("GET", "users/100/info/")) == 2


def test_sdk_unfollowed_and_no_budget(protocol):
    service, viewer, calls, responses, _ = protocol
    responses["users/100/info/"]["user"].pop("friendship_status")
    responses["friendships/show/100/"] = {"following": False}
    viewer.maximum = 3
    viewer.resolve("host.a_b", monitoring=True)
    viewer.pump(["host.a_b"])
    assert viewer.watch.following == {"host.a_b": False}
    assert [path for _, path in calls] == ["users/100/info/", "friendships/show/100/", "live/web_info/"]
    assert not viewer._push_account
    assert viewer.resolve("host.a_b")[0].budget_wait and len(calls) == 3


def test_sdk_poll_after_restart_keeps_timer(protocol):
    service, viewer, calls, responses, _ = protocol
    host = create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.watch.poll_seconds = 300
    responses["users/100/info/"]["user"]["friendship_status"] = {"following": False}
    viewer.budget.reserve("instagram-poll:100", maximum=1, seconds=300, expires=viewer.expires)
    result = service.monitor.check_streamer(host)
    assert result.reason == "instagram_poll_wait" and result.budget_wait
    assert calls == [("GET", "users/100/info/")]
    assert 295 < service.monitor._instagram_due["host.a_b"] - time.monotonic() <= 300


def test_sdk_real_http_refused_at_send(protocol):
    import httpx

    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_trial import Grant

    _, viewer, calls, _, _ = protocol
    viewer.grant = Grant("host.a_b", "100", "123", "fixture-viewer", viewer.expires,
                         frozenset({"test.cdninstagram.com"}), True, True)
    viewer._account = "host.a_b"
    request = httpx.Request("POST", "https://i.instagram.com/api/v1/launcher/sync/")
    with pytest.raises(ExternalHeld, match="無効"):
        viewer._runner.run(viewer._send(request))
    assert not calls


@pytest.mark.parametrize("recovering", [False, True])
def test_push_during_registration(protocol, recovering):
    _, viewer, calls, _, _ = protocol
    host = "host.a_b"
    viewer.resolve(host, monitoring=True)
    viewer.watch.disconnected = recovering
    enqueue_fbns(viewer, early_push=True)
    viewer.pump([host])
    assert viewer.watch.pending == {host: ["700"]}
    assert viewer.notifications.get_nowait() == (("connected", None) if recovering else ("push", host))
    viewer.watch.disconnected = False
    assert viewer.resolve(host, monitoring=True)[1].broadcast_id == "700"
    assert calls.count(("GET", "live/700/info/")) == 1


def test_sdk_push_reconnect(protocol):
    service, viewer, calls, responses, _ = protocol
    assert viewer.resolve("host.a_b", monitoring=True)[0].state == "OFFLINE"
    enqueue_fbns(viewer)
    viewer.pump(["host.a_b"])
    assert viewer._push_account == "host.a_b"
    viewer._ping = 0
    viewer.pump(["host.a_b"])
    assert viewer._ping > time.monotonic()
    viewer._received -= 76
    before = time.monotonic()
    viewer.pump(["host.a_b"])
    assert before + 10 <= viewer._next_connect <= time.monotonic() + 10
    service.monitor.instagram_event(*viewer.notifications.get_nowait())
    assert viewer.watch.disconnected and not viewer._push_account
    viewer.pump(["host.a_b"])
    assert calls.count(("POST", "push/register/")) == 1
    viewer.trial.release()
    viewer._next_connect = 0
    viewer.acquire()
    viewer.pump(["host.a_b"])
    assert calls.count(("POST", "push/register/")) == 1 and not viewer._push_account
    responses["feed/reels_tray/"]["broadcasts"] = [responses["live/700/info/"],
                                                {"id": 3, "broadcast_owner": {"username": "other", "pk": 4}}]
    enqueue_fbns(viewer)
    with viewer.trial._db() as db:
        db.execute("UPDATE instagram_interval SET next=0,next_mono=0 WHERE name='fbns'")
    viewer._next_connect = 0
    viewer.pump(["host.a_b"])
    assert viewer.watch.pending == {"host.a_b": ["700"]}
    service.monitor.instagram_event(*viewer.notifications.get_nowait())
    assert not viewer.watch.disconnected and calls.count(("POST", "push/register/")) == 2
    viewer._received -= 76
    before = time.monotonic()
    viewer.pump(["host.a_b"])
    assert before + 20 <= viewer._next_connect <= time.monotonic() + 20
    viewer.trial.release()
    viewer._next_connect = 0
    viewer.acquire()
    viewer.pump(["host.a_b"])
    assert calls.count(("POST", "push/register/")) == 2 and not viewer._push_account
    enqueue_fbns(viewer)
    with viewer.trial._db() as db:
        db.execute("UPDATE instagram_interval SET next=0,next_mono=0 WHERE name='fbns'")
    viewer._next_connect = 0
    viewer.pump(["host.a_b"])
    assert calls.count(("POST", "push/register/")) == 3
    viewer._received -= 76
    viewer.pump(["host.a_b"])
    assert viewer._next_connect == float("inf")
    viewer.trial.release()
    viewer.acquire()
    assert viewer._next_connect == float("inf")
    viewer.trial.check()
    viewer.pump([])
    assert not viewer._push_account and not viewer._client.fbns


def enqueue_fbns(viewer, *, early_push=False):
    from aiograpi.realtime.mqttot import write_publish_packet

    viewer.packets.put(b"\x20\x02\x00\x00")
    if early_push:
        push = {"c": "live_broadcast", "ig": "instagram://live?id=700&reel_id=100"}
        viewer.packets.put(write_publish_packet("76", json.dumps({"fbpushnotif": json.dumps(push)}).encode()))
    viewer.packets.put(write_publish_packet("80", b'{"token":"fixture-token"}'))


@pytest.mark.serial
@pytest.mark.parametrize(("heartbeat_fails", "preflight_fails"), [(False, False), (True, False), (False, True)])
def test_sdk_fbns_auto_and_comment(protocol, dash, monkeypatch, heartbeat_fails, preflight_fails):
    import httpx
    from aiograpi.realtime.mqttot import write_publish_packet

    service, viewer, calls, responses, _ = protocol
    prepare_login(protocol, monkeypatch)
    if preflight_fails:
        monkeypatch.setattr("live_recorder_windows.instagram_trial.DETAIL_DELAY", 0.2)
        detail = responses["live/700/info/"]
        replies = iter([detail, httpx.Response(503), detail])
        responses["live/700/info/"] = lambda: next(replies)
    if heartbeat_fails:
        viewer.heartbeat_seconds = 0.7
        responses["live/700/heartbeat_and_get_viewer_count/"] = httpx.Response(503)
    key = next(iter(viewer._manifests))
    viewer._manifests[key] = dash.port
    create_streamer(service.engine, platform="instagram", identifier=URL)
    enqueue_fbns(viewer)
    service.monitor.start()
    wait_for(lambda: ("POST", "push/register/") in calls)
    # 一覧はオフラインのまま。通知の配信IDを開始時にも使う。
    push = {"c": "live_broadcast", "ig": "instagram://live?id=700&reel_id=100"}
    viewer.packets.put(write_publish_packet("76", json.dumps({"fbpushnotif": json.dumps(push)}).encode()))
    wait_for(lambda: bool(service.recorder.active))
    item = next(iter(service.recorder.active.values()))
    assert ("GET", "live/700/info/") in calls and item.mode == "auto"
    if heartbeat_fails:
        wait_for(lambda: ("POST", "live/700/heartbeat_and_get_viewer_count/") in calls)
        responses["live/700/get_comment/"] = {"comments": []}
        with service.engine.connect() as c:
            assert c.execute(comments.select()).one().body == "テスト"
    wait_for(lambda: getattr(item.stop, "media_progress", None))
    if preflight_fails:
        assert calls.count(("GET", "live/700/info/")) == 3
    time.sleep(2)
    service.recorder.stop(item.id)
    item.thread.join(20)
    service.monitor.stop()
    with service.engine.connect() as c:
        assert c.execute(sessions.select()).one().recording_state == "valid"
        assert c.execute(comments.select()).one().body == "テスト"
    assert calls.count(("GET", "live/700/get_comment/")) >= 2
    if heartbeat_fails:
        from live_recorder_windows.retry_budget import budget_owner_key, get_budget, list_gaps

        assert calls.count(("POST", "live/700/heartbeat_and_get_viewer_count/")) >= 2
        owner = budget_owner_key(item.mode, item.broadcast_id, item.id, "comment")
        assert get_budget(service.engine, owner)["consumed"] == 0
        assert not any(g["reason"].startswith("instagram_comment") for g in list_gaps(service.engine, item.id))
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(viewer.trial.path)) as db:
        api, fbns, dash_count, size = db.execute("SELECT api,fbns,dash,media_bytes FROM instagram_trial").fetchone()
        assert api == len(calls) and 0 < fbns <= 40 and 0 < dash_count <= 1000 and 0 < size <= 256 * 1024**2
    assert not service.recorder.active


@pytest.mark.serial  # 動的MPDの配信・切断とストール判定を他の媒体処理の負荷から分離する。
def test_same_live_reconnect_and_new_id(local, dash, tmp_path, local_file_server):
    service, viewer = local
    source = tmp_path / "dash"
    first = local_file_server(source)
    second = local_file_server(source)
    current = replace(dash, port=first.port)
    service.settings["recording"]["streamlink"].update(stall_timeout_seconds=5, retry_initial_delay_seconds=1)
    viewer.lookup = lambda account: current
    rec = service.recorder
    result = rec.start_instant(URL, "reconnect-test")
    item = rec.active[result["session_id"]]
    wait_for(lambda: getattr(item.stop, "media_progress", None))
    time.sleep(2)
    first.close()
    current = replace(dash, port=second.port)

    def count():
        with service.engine.connect() as c:
            return len(c.execute(segments.select().where(segments.c.state == "valid")).all())

    wait_for(lambda: count() == 1)
    boundary = time.monotonic()
    wait_for(lambda: getattr(item.stop, "media_progress", (0,))[0] > boundary)
    time.sleep(2)
    second.close()
    current = replace(dash, broadcast_id="701")
    item.thread.join(25)
    assert not item.thread.is_alive()
    with service.engine.connect() as c:
        session = c.execute(sessions.select()).one()
        assert session.end_reason == "broadcast_ended" and session.recording_reconnects == 1
        assert c.execute(broadcasts.select()).one().external_id == "700"
        assert count() == 2
    assert any(g["reason"].startswith("recording_reconnect") for g in rec.detail(item.id)["gaps"])


def test_remux_fallback_and_collision(local, monkeypatch):
    from live_recorder_windows.capture import finalize_segment_media
    from test_coverage_capture import _seed_session

    service, _ = local
    folder = service.recorder.recording
    tools = MediaTools.resolve()
    raw, now = _seed_session(service.engine, folder)
    subprocess.run([str(tools.ffmpeg), "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=90x160",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "2", "-c:v", "libx264", "-c:a", "aac",
                    "-f", "mpegts", str(raw)], check=True, timeout=15, cwd=folder)
    existing = folder / "clip_seg001.ts"
    existing.write_bytes(b"existing")
    original = raw.read_bytes()

    def fail(*args, **kwargs):
        raise RuntimeError("remux failed")

    monkeypatch.setattr(MediaTools, "remux", fail)
    path = finalize_segment_media(service.engine, service.settings, "seg1", folder, raw, folder / ".seg1.remux.part",
                                  "clip_seg001.mp4", time.time() - 2, time.time(), tools, "instagram", now)
    assert path.suffix == ".ts" and path.read_bytes() == original and existing.read_bytes() == b"existing"


def test_protocol_credentials_dedicated_only(tmp_path, browser_port):
    import httpx
    from fastapi.testclient import TestClient

    from live_recorder_windows.instagram_connection import PASSWORD, USER, InstagramViewer

    root = tmp_path / "protocol"
    prepare_dedicated(Path.cwd(), root, browser_port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir()
    state.mkdir()
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    origin = f"http://127.0.0.1:{browser_port}"
    options = dict(hosts={"host.a_b": "100"}, expires=time.time() + 120, maximum=5, poll_seconds=None,
                   comment_seconds=3, heartbeat_seconds=12, manifests={})
    with pytest.raises(ValueError, match="実接続は無効"):
        InstagramViewer(http=None, **options)
    viewer = InstagramViewer(http=httpx.MockTransport(lambda _: pytest.fail("認証登録中の通信")), **options)
    try:
        service = Service(target, settings, engine, True, rec, allow_external=False, instagram=viewer)
        with TestClient(service.app, base_url=origin) as client:
            headers = {"X-CSRF-Token": service.csrf, "Origin": origin}
            page = client.get("/settings")
            assert 'data-secret="instagram_user"' in page.text and 'data-secret="instagram_password"' in page.text
            for ref in ("instagram_user", "instagram_password"):
                result = client.put("/api/v1/credentials/" + ref, headers=headers, json={"value": "synthetic-" + ref})
                assert result.is_success and not result.json()["restart_required"] and "synthetic-" not in result.text
            assert "synthetic-" not in client.get("/settings").text
            assert "synthetic-" not in (root / ".env").read_text(encoding="utf-8")
            assert Secrets(root).stored[USER] == "synthetic-instagram_user"
            assert Secrets(root).stored[PASSWORD] == "synthetic-instagram_password"
            assert client.delete("/api/v1/credentials/instagram_password", headers=headers).is_success
            assert viewer.blocked == "instagram_unset" and PASSWORD not in Secrets(root).stored
    finally:
        viewer.close()
        engine.dispose()


@pytest.mark.parametrize("maintenance", [False, True])
def test_disabled_by_default(tmp_path, browser_port, maintenance):
    from fastapi.testclient import TestClient

    root = tmp_path / "disabled"
    prepare_dedicated(Path.cwd(), root, browser_port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir()
    state.mkdir()
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    origin = f"http://127.0.0.1:{browser_port}"
    try:
        settings["runtime"]["disable_scheduler"] = maintenance
        service = Service(target, settings, engine, True, rec, allow_external=False)
        with TestClient(service.app, base_url=origin) as client:
            headers = {"X-CSRF-Token": service.csrf, "Origin": origin}
            body = {"platform": "instagram", "identifier": URL}
            added = client.post("/api/v1/streamers", headers=headers, json=body)
            assert added.is_success and not added.json()["monitoring_enabled"]
            assert "フォロー済みは開始通知、未フォローは個別確認（実接続無効）" in client.get("/system").text
            assert client.post("/api/v1/streamers", headers=headers, json=dict(body, identifier="@HOST.A_b")).status_code == 409
            assert client.post("/api/v1/sessions/instant", headers=headers,
                               json={"url": URL, "request_id": "disabled-test"}).status_code == 409
            assert not service.recorder.active
            assert client.get("/api/v1/credentials/instagram_local/state").status_code == 404
            state = client.get("/api/v1/credentials/instagram_password/state")
            path = "/api/v1/instagram/trial"
            settings_page = client.get("/settings").text
            assert client.get("/api/v1/instagram/login").status_code == 404
            assert 'id="ig-login"' not in settings_page and 'id="ig-password"' not in settings_page
            if maintenance:
                assert 'id="ig-info"' not in settings_page
                assert state.json()["state"] == "unset"
                for ref in ("instagram_user", "instagram_password"):
                    assert client.put("/api/v1/credentials/" + ref, headers=headers, json={"value": "fixture"}).is_success
                trial = client.get(path).json()
                assert not trial["replay"]
                issued = client.post(path, headers=headers, json=dict(action="issue", revision=trial["revision"],
                                     account="host.a_b", viewer_id="123", host_id="100", confirmed=True)).json()
                assert issued["state"] == "issued"
                assert client.post(path, headers=headers, json=dict(action="start", revision=issued["revision"])).status_code == 409
            else:
                assert 'data-open-dialog="ig-info"' in settings_page
                assert state.status_code == 404 and client.get(path).status_code == 404
            assert "実接続は無効" in client.post("/partials/url-check", headers=headers, json={"url": URL}).text
    finally:
        engine.dispose()


@pytest.mark.parametrize("address", [
    "https://example.invalid/700/file", "http://127.0.0.1:9901/700/file",
    "http://user@127.0.0.1:9900/700/file", "http://127.0.0.1:9900/701/file",
    "http://127.0.0.1:9900/700/file?signature=fake", "http://127.0.0.1:9900/700/%2e%2e/file",
])
def test_dash_origin_rejected_before_send(address):
    from requests import Request

    from live_recorder_windows.streamlink_child import DashAdapter

    adapter = DashAdapter(9900, "/700/", None, 0, 0)
    with pytest.raises(ValueError, match="Unapproved DASH origin"):
        adapter.send(Request("GET", address).prepare())


@pytest.mark.serial  # 実時間のDASH録画。並列の負荷では親子間の台帳ロック（上限2秒）を取れず録画が止まる。
def test_auth_loss_stops_both(local, dash):
    service, viewer = local
    create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.lookup = lambda account: dash
    rec = service.recorder
    rec.start_instant(URL, "expired-test")
    item = next(iter(rec.active.values()))
    wait_for(lambda: getattr(item.stop, "media_progress", None))
    time.sleep(2)

    def expired(bid, cursor):
        raise ViewerError("instagram_expired")

    viewer.read_page = expired
    item.thread.join(15)
    assert not item.thread.is_alive() and not rec.active
    with service.engine.connect() as c:
        session = c.execute(sessions.select()).one()
        assert session.end_reason == "restricted" and session.recording_state == "valid"
        assert session.comment_state == "failed"
        assert c.execute(streamers.select()).one().last_error == "instagram_expired"
    assert viewer.resolve("guest")[0].reason == "instagram_expired"


@pytest.mark.serial
@pytest.mark.parametrize("local", ["web"], indirect=True)
def test_web_sdk_trial(local, ui, request, tmp_path, monkeypatch, caplog):
    import httpx
    from aiograpi import Client
    from aiograpi.mixins.bloks import AP_2SV_CODE_ENTRY, AP_2SV_CODE_ENTRY_ASYNC, AP_2SV_ENTRYPOINT
    from playwright.sync_api import expect

    service, viewer = local
    calls, responses = [], {}
    prepare_login((service, viewer, calls, responses, Client.bloks_caa_login), monkeypatch)

    def context(app):
        return {"action": f'"{app}" (f4i (dkc "context_data") (dkc "web-context"))'}

    prefix = "bloks/async_action/"
    login = prefix + "com.bloks.www.bloks.caa.login.async.send_login_request/"
    submit = prefix + AP_2SV_CODE_ENTRY_ASYNC + "/"
    responses[submit] = responses[login]
    responses[login] = context(AP_2SV_ENTRYPOINT)
    responses[prefix + AP_2SV_ENTRYPOINT + "/"] = context(AP_2SV_CODE_ENTRY)
    responses["bloks/apps/" + AP_2SV_CODE_ENTRY + "/"] = context(AP_2SV_CODE_ENTRY_ASYNC)
    original = viewer._http.handler

    def reply(request):
        path = request.url.path.removeprefix("/api/v1/")
        if path not in responses:
            return original(request)
        calls.append(path)
        if path == login and calls.count(login) == 1:
            return httpx.Response(403, json={"message": "challenge_required"})
        if path == prefix + AP_2SV_ENTRYPOINT + "/" and calls.count(login) == 2:
            return httpx.Response(503, json={"status": "fail"})
        if path == submit:
            assert b"123456" in request.content and b"web-context" in request.content
        value = responses[path]
        if isinstance(value, httpx.Response):
            return httpx.Response(value.status_code, headers=value.headers, content=value.content)
        return httpx.Response(200, json={"status": "ok", **value})

    viewer._http = httpx.MockTransport(reply)
    ui.goto("/streamers")
    ui.wait_for_selector('body[data-ready="1"]')
    ui.click("[data-open-dialog=add-dialog]")
    ui.fill("#sa-id", URL)
    ui.click("#sa-submit")
    expect(ui.locator(".lrows")).to_contain_text("host.a_b")
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    for ref, value in (("instagram_user", "fake-viewer"), ("instagram_password", "fake-password")):
        ui.click(f"[data-secret-set={ref}]")
        ui.fill("#sc-value", value)
        with ui.expect_response("**/instagram/trial"):
            ui.click("#sc-submit")
        expect(ui.locator("#secret-dialog")).not_to_be_visible()
    assert not calls and viewer.trial is None
    ui.select_option("#ig-account", "host.a_b")
    ui.fill("#ig-host", "100")
    ui.fill("#ig-viewer", "123")
    ui.check("#ig-confirm")
    ui.locator("[data-ig=issue]").press("Enter")
    status = ui.locator("#ig-status")
    expect(status).to_contain_text("発行済み")
    assert not calls and viewer.trial is None
    ui.click("[data-ig=start]")
    expect(status).to_contain_text("追加認証", timeout=30000)
    with ui.expect_response(lambda r: r.url.endswith("/instagram/trial") and r.request.method == "POST", timeout=30000):
        ui.click("[data-ig=reauth]")
    expect(status).to_contain_text("認証を確認できません。")
    expect(ui.locator("#ig-code")).not_to_be_visible()
    assert calls.count(login) == 2 and submit not in calls
    ui.click("[data-ig=reauth]")
    expect(status).to_contain_text("二段階", timeout=30000)
    ui.set_viewport_size({"width": 390, "height": 780})
    assert ui.evaluate("document.documentElement.scrollWidth <= innerWidth")
    ui.locator(".ig-trial").screenshot(path=tmp_path / "trial.png")
    ui.fill("#ig-code", "123456")
    with ui.expect_response("**/instagram/trial") as result:
        ui.click("[data-ig=verify]")
    expect(status).to_contain_text("試験中", timeout=30000)
    assert calls.count(login) == 3 and calls.count(submit) == 1 and not hasattr(viewer, "_code") and not ui.input_value("#ig-code")
    for value in ("fake-viewer", "fake-password", "fixture-session", "web-context", "123456"):
        assert value not in result.value.text() + ui.content() + caplog.text
        assert value not in (service.target.root / ".env").read_text(encoding="utf8")
    ui.set_viewport_size({"width": 1200, "height": 850})
    # 合成配信の長さを認証操作や鍵生成の所要時間に依存させない。
    viewer._manifests[("700", "https://media.invalid/live.mpd")] = request.getfixturevalue("dash").port
    browser_recording(ui, service, tmp_path, revoke=True)
    assert viewer.resolve("host.a_b")[0].reason == "instagram_revoked"


@pytest.mark.parametrize("local", ["web"], indirect=True)
def test_otp_expiry_clears_input_without_revision_change(local, ui):
    from playwright.sync_api import expect

    service, _ = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    prep.account = "host.a_b"
    prep.deadline = time.time() + 120
    prep.mono = time.monotonic() + 120
    prep._set("two_factor")
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    ui.fill("#ig-code", "012345")
    prep.mono = 0
    ui.click("[data-ig=refresh]")
    expect(ui.locator("#ig-status")).to_contain_text("期限切れ")
    expect(ui.locator("#ig-code")).to_have_value("")


@pytest.mark.parametrize("local", ["web"], indirect=True)
@pytest.mark.parametrize("cancel", ["revoke", "replace", "archive", "delete", "401", "403", "429", "unsent", "db_failed"])
def test_cancel_during_authentication(local, monkeypatch, cancel):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import httpx
    from aiograpi import Client

    service, viewer = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    for ref in viewer.credentials:
        service.web._write_secret(ref, service.web.secret_name(ref), "offline-only")
    issued = prep.act(dict(revision=prep.revision, action="issue", account="host.a_b", viewer_id="123",
                           host_id="100", confirmed=True))
    started, resume = threading.Event(), threading.Event()
    requests = []

    def reply(request):
        requests.append(request.url.path)
        started.set()
        assert resume.wait(10)
        return httpx.Response(int(cancel) if cancel.isdigit() else 200, json={"status": "ok"})

    async def login(client, verification_code):
        await client.private_request("launcher/sync/", data={"id": "fixture"}, login=True)
        if cancel in {"revoke", "db_failed"}:
            await client.private_request("launcher/sync/", data={"id": "fixture"}, login=True)
        client.private.set_cookies({"ds_user_id": "123", "sessionid": "fixture", "csrftoken": "fixture"})
        return {"logged_in": True}

    monkeypatch.setattr(Client, "bloks_caa_login", login)
    viewer._http = httpx.MockTransport(reply)
    if cancel == "unsent":
        charge = viewer._charge

        def hold(*args, **kwargs):
            gate = charge(*args, **kwargs)
            started.set()
            assert resume.wait(10)
            return gate

        monkeypatch.setattr(viewer, "_charge", hold)
    with ThreadPoolExecutor(2) as pool:
        start = dict(action="start", revision=issued["revision"])
        pending = pool.submit(prep.act, start)
        try:
            assert started.wait(10)
            assert prep.status()["state"] == "authenticating"
            with pytest.raises(Rejected):
                prep.act(start)
            if cancel == "db_failed":
                from live_recorder_windows.external import ExternalHeld

                def busy(started):
                    raise ExternalHeld("busy")

                with monkeypatch.context() as m:
                    m.setattr(viewer.trial, "restrict", busy)
                    with pytest.raises(Rejected) as denied:
                        prep.act(dict(action="revoke", revision=issued["revision"]))
                    assert denied.value.status == 503
                    assert prep.status()["state"] == "revoke_failed"
            elif cancel in {"revoke", "unsent"} or cancel.isdigit():
                task = pool.submit(prep.act, dict(action="revoke", revision=issued["revision"]))
            elif cancel in ("replace", "delete"):
                task = pool.submit(service.web._write_secret, "instagram_password",
                                   service.web.secret_name("instagram_password"), "replacement" if cancel == "replace" else None)
            else:
                task = pool.submit(prep.archived, "host.a_b")
            if cancel != "db_failed":
                task.result(timeout=3)
                assert prep.status()["state"] == "revoked"
        finally:
            resume.set()
        with pytest.raises(Rejected):
            pending.result(timeout=5)
        with pytest.raises(Rejected):
            prep.act(start)
    assert requests == ([] if cancel == "unsent" else ["/api/v1/launcher/sync/"])
    if cancel == "db_failed":
        assert prep.status()["state"] == "revoke_failed"
        prep.act(dict(action="revoke", revision=prep.revision))
    assert viewer.blocked and prep.status()["state"] == "revoked"
    assert not viewer._authenticated and viewer.notifications.empty()
    with viewer.trial._db() as db:
        assert db.execute("SELECT api,stopped FROM instagram_trial").fetchone()[:] == (1, 1)
        if cancel == "429":
            assert db.execute("SELECT until FROM cooldown WHERE scope='instagram'").fetchone()[0] > time.time()


@pytest.mark.parametrize("local", ["web"], indirect=True)
def test_otp_failure_and_local_deadline(local, ui):
    from playwright.sync_api import expect

    service, _ = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    prep.account = "host.a_b"
    prep.deadline = time.time() + 120
    prep.mono = time.monotonic() + 120
    prep._set("two_factor")
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    ui.fill("#ig-code", "012345")
    ui.route("**/instagram/trial", lambda r: r.abort())
    ui.click("[data-ig=refresh]")
    expect(ui.locator("#ig-error")).to_contain_text("確認できません")
    expect(ui.locator("#ig-code")).to_have_value("")
    ui.unroute("**/instagram/trial")
    expect(ui.locator("#ig-error")).to_be_empty(timeout=8000)
    ui.route("**/instagram/trial", lambda r: r.abort())
    ui.click("[data-ig=refresh]")
    expect(ui.locator("#ig-error")).to_contain_text("確認できません")
    ui.unroute("**/instagram/trial")
    ui.click("[data-ig=refresh]")
    expect(ui.locator("#ig-error")).to_be_empty()
    expect(ui.locator("#ig-otp")).to_be_visible()
    ui.fill("#ig-code", "12")
    ui.click("[data-ig=verify]")
    expect(ui.locator("#ig-error")).to_contain_text("半角数字")
    with ui.expect_response("**/instagram/trial"):
        ui.click("[data-ig=refresh]")
    expect(ui.locator("#ig-error")).to_contain_text("半角数字")
    ui.fill("#ig-code", "012345")
    ui.route("**/instagram/trial", lambda r: r.abort())
    ui.click("[data-ig=refresh]")
    expect(ui.locator("#ig-error")).to_contain_text("確認できません")
    ui.unroute("**/instagram/trial")
    prep.deadline = time.time() + 2
    ui.click("[data-ig=refresh]")
    expect(ui.locator("#ig-otp")).to_be_visible()
    expect(ui.locator("#ig-error")).to_contain_text("半角数字")
    ui.fill("#ig-code", "012345")
    expect(ui.locator("#ig-otp")).to_be_hidden(timeout=4000)
    expect(ui.locator("#ig-code")).to_have_value("")
    expect(ui.locator("#ig-status")).to_contain_text("期限切れ")
    prep.cancel()
    ui.click("[data-ig=refresh]")
    expect(ui.locator("#ig-status")).to_contain_text("取消済み")
    expect(ui.locator("#ig-error")).to_be_empty()


@pytest.mark.parametrize("local", ["web"], indirect=True)
def test_trial_revision_and_expiry(local):
    from fastapi.testclient import TestClient

    service, viewer = local
    origin = "http://127.0.0.1:" + str(service.settings["server"]["web_port"])
    path = "/api/v1/instagram/trial"
    headers = {"X-CSRF-Token": service.csrf, "Origin": origin}
    with TestClient(service.app, base_url=origin) as client:
        def act(action, state, **kwargs):
            return client.post(path, headers=headers, json=dict(action=action, revision=state["revision"], **kwargs))

        data = dict(account="host.a_b", viewer_id="123", host_id="100", confirmed=True)
        assert client.post(path, json={}).status_code == 403
        for ref in viewer.credentials:
            assert client.put("/api/v1/credentials/" + ref, headers=headers, json={"value": "dummy"}).is_success
        initial = client.get(path).json()
        assert act("issue", initial, **data).status_code == 409
        host = create_streamer(service.engine, platform="instagram", identifier=URL)
        for change in ({"host_id": "101"}, {"confirmed": 1}, {"maximum": 201}, {"account": "other"}):
            assert act("issue", initial, **(data | change)).status_code == 409
        issued = act("issue", initial, **data).json()
        assert act("issue", initial, **data).status_code == 409
        revoked = act("revoke", issued).json()
        assert act("start", issued).status_code == 409
        issued = act("issue", revoked, **data).json()
        service.web.preparation.mono = 0
        assert act("start", issued).status_code == 409
        expired = client.get(path).json()
        assert expired["state"] == "expired"
        issued = act("issue", expired, **data).json()
        assert client.delete(f"/api/v1/streamers/{host['id']}", headers=headers).is_success
        assert act("start", issued).status_code == 409
        assert viewer.trial is None


def test_sdk_refresh_relationship_while_disconnected(protocol):
    service, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    viewer.watch.poll_seconds = 300
    create_streamer(service.engine, platform="instagram", identifier=URL, recording_enabled=False)
    monitor = service.monitor
    monitor.instagram_event("connected")
    monitor.instagram_event("disconnected")
    viewer._next_connect = float("inf")
    profile = responses["users/100/info/"]["user"]
    profile["friendship_status"]["following"] = False
    viewer.pump([host])
    assert viewer.watch.following[host] is True
    viewer._profile_due[host] = 0
    with viewer.trial._db() as db:
        db.execute("UPDATE instagram_interval SET next=0,next_mono=0 WHERE name='profile:100'")
    viewer.pump([host])
    monitor.instagram_event(*viewer.notifications.get_nowait())
    assert viewer.watch.following[host] is False
    assert monitor._instagram_due[host] > time.monotonic() + 295
    assert calls.count(("GET", "live/web_info/")) == 2
    profile["friendship_status"]["following"] = True
    viewer._profile_due[host] = 0
    with viewer.trial._db() as db:
        db.execute("UPDATE instagram_interval SET next=0,next_mono=0 WHERE name='profile:100'")
    viewer.pump([host])
    monitor.instagram_event(*viewer.notifications.get_nowait())
    assert viewer.watch.following[host] and host not in monitor._instagram_due
    assert calls.count(("GET", "live/web_info/")) == 2
    viewer.pump([])
    assert calls.count(("GET", "users/100/info/")) == 3


@pytest.mark.parametrize("local", ["web"], indirect=True)
@pytest.mark.parametrize("source", ["api", "api403", "dash"])
def test_web_expired_session_keeps_limits_and_requires_explicit_reauth(local, monkeypatch, source):
    import httpx
    from aiograpi import Client

    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_trial import Trial

    service, viewer = local
    create_streamer(service.engine, platform="instagram", identifier=URL)
    prep = service.web.preparation
    for ref in viewer.credentials:
        service.web._write_secret(ref, service.web.secret_name(ref), "offline-only")
    calls = []

    async def login(client, verification_code):
        calls.append(1)
        client.private.set_cookies({"ds_user_id": "123", "sessionid": "fixture", "csrftoken": "fixture"})
        return {"logged_in": True}

    monkeypatch.setattr(Client, "bloks_caa_login", login)
    viewer._http = httpx.MockTransport(lambda _: httpx.Response(403, json={"message": "login_required"})
                                       if source == "api403" else httpx.Response(401))
    issued = prep.act(dict(revision=prep.revision, action="issue", account="host.a_b", viewer_id="123",
                           host_id="100", confirmed=True))
    start = dict(action="start", revision=issued["revision"])
    active = prep.act(start)
    assert active["state"] == "active"
    with pytest.raises(Rejected):
        prep.act(start)
    old = Trial(viewer.trial.path, viewer.trial.generation)
    if source == "dash":
        until = viewer.trial.record("700")
        old.charge("dash")
        old.expire_media()
    else:
        assert viewer.resolve("host.a_b")[0].reason == "instagram_expired"
    with pytest.raises(ExternalHeld):
        old.charge("api")
    assert prep.status()["state"] == "reauth" and len(calls) == 1
    new = prep.act(dict(revision=prep.revision, action="reauth"))
    assert new["state"] == "active" and new["deadline"] == active["deadline"] and len(calls) == 2
    with pytest.raises(ExternalHeld):
        old.charge("api")
    if source == "dash":
        assert viewer.trial.record("700") == until
        with pytest.raises(ExternalHeld):
            viewer.trial.record("701")
    with viewer.trial._db() as db:
        assert db.execute("SELECT api+dash FROM instagram_trial").fetchone()[0] == 1
    service.web._write_secret("instagram_password", service.web.secret_name("instagram_password"), "updated")
    with pytest.raises(ExternalHeld):
        viewer.trial.charge("api")
    assert prep.status()["state"] == "revoked"
    # 取消と子からの401通知が競合しても台帳を復活させない。
    assert viewer._failure(ViewerError("instagram_expired"), "host.a_b") == "instagram_expired"
    with pytest.raises(ExternalHeld):
        viewer.trial.charge("api")


@pytest.mark.parametrize("channel", ["comments", "mobile", "heartbeat"])
@pytest.mark.parametrize(("status", "message", "reason"), [
    (503, "login_required", "instagram_expired"), (502, "consent_required", "instagram_restricted"),
    (200, "geoblock_required", "instagram_restricted"), (200, "checkpoint_required", "instagram_expired"),
    (401, "Not authorized to view user 100", "instagram_restricted"),
    (200, "private_account", "instagram_restricted"),
    (400, "account_suspended", "instagram_restricted"),
    (403, "login_required", "instagram_expired"), (401, "feedback_required", "instagram_restricted"),
    (401, "unknown", "instagram_expired"), (403, "unknown", "instagram_restricted"),
])
def test_explicit_denial(protocol, channel, status, message, reason):
    import httpx

    from live_recorder_windows.external import ExternalHeld

    _, viewer, calls, responses, _ = protocol
    viewer.resolve("host.a_b", expected_id="700")
    key = {"comments": "live/700/get_comment/", "heartbeat": "live/700/heartbeat_and_get_viewer_count/",
           "mobile": "users/100/info/"}[channel]
    responses[key] = httpx.Response(status, json={"status": "fail", "message": message})
    if channel != "mobile":
        with pytest.raises(ViewerError, match=reason):
            if channel == "heartbeat":
                viewer.check_end("700")
            else:
                viewer.read_page("700", None)
    else:
        assert viewer.resolve("host.a_b", monitoring=True)[0].reason == reason
    with pytest.raises(ExternalHeld):
        viewer.trial.charge("api")
    assert len(calls) == 2


@pytest.mark.parametrize("before", [True, False])
def test_cancel_after_charge(protocol, monkeypatch, before):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    _, viewer, calls, responses, _ = protocol
    charged, resume = Event(), Event()
    charge = viewer._charge

    def hold(*args, **kwargs):
        result = charge(*args, **kwargs)
        if before or calls:
            charged.set()
            assert resume.wait(10)
        return result

    monkeypatch.setattr(viewer, "_charge", hold)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(viewer.resolve, "host.a_b")
        try:
            assert charged.wait(10)
            viewer.trial.restrict(viewer.trial.started)
        finally:
            resume.set()
        assert pending.result(5)[1] is None
    assert len(calls) == int(not before)
    with viewer.trial._db() as db:
        assert db.execute("SELECT api FROM instagram_trial").fetchone()[0] == len(calls) + 1


def test_preflight_retry_cannot_revive(protocol):
    import httpx

    _, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    viewer.watch.following[host] = True
    viewer._push({"c": "live_broadcast", "ig": "?id=700&reel_id=100"})
    assert viewer.resolve(host, monitoring=True)[1]
    responses["live/700/info/"] = httpx.Response(503)
    assert viewer.resolve(host, expected_id="700")[0].reason == "instagram_detail_pending"
    viewer._detail_retry[host] = "700", 0
    with viewer.trial._db() as db:
        db.execute("UPDATE instagram_detail SET due=0,due_mono=0")
    for _ in range(2):
        assert viewer.resolve(host, expected_id="700")[0].reason == "instagram_detail_unavailable"
    assert calls == [("GET", "live/700/info/")] * 3


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("busy", [None, "check", "observe", "unsaved"])
def test_preflight_wait_returns_before_deadline(protocol, monkeypatch, cancel, busy):
    from threading import Event

    import httpx

    from live_recorder_windows.recorder import Active

    service, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    viewer.watch.following[host] = True
    viewer._push({"c": "live_broadcast", "ig": "?id=700&reel_id=100"})
    probe, _ = viewer.resolve(host, monitoring=True)
    stop = Event()
    item = Active("b" * 32, "instagram", host, "instant", datetime.now(UTC), stop, initial_broadcast=probe.broadcast)
    path = "live/700/info/"
    replies = iter([httpx.Response(503), responses[path]])
    responses[path] = lambda: next(replies)
    monkeypatch.setattr("live_recorder_windows.instagram_trial.DETAIL_DELAY", 0.5)
    waits, captured = [], []
    wait = stop.wait
    if busy:
        from live_recorder_windows.instagram_trial import LedgerUnavailable

        original = viewer.trial.check
        checks = 0
        if busy == "unsaved":
            schedule = viewer.trial.schedule_detail

            def defer(*args, **kwargs):
                if not waits:
                    raise LedgerUnavailable("busy")
                return schedule(*args, **kwargs)

            monkeypatch.setattr(viewer.trial, "schedule_detail", defer)

        def contend(*args, **kwargs):
            nonlocal checks
            if len(waits) == 1:
                checks += 1
                if checks == (2 if busy == "observe" else 1):
                    raise LedgerUnavailable("busy")
            return original(*args, **kwargs)

        monkeypatch.setattr(viewer.trial, "check", contend)

    def wake_early(seconds):
        waits.append(seconds)
        assert calls.count(("GET", path)) == 2
        if len(waits) == 1:
            return False
        if cancel:
            stop.set()
        return wait(seconds)

    monkeypatch.setattr(stop, "wait", wake_early)
    monkeypatch.setattr("live_recorder_windows.instagram.run_capture", lambda *a, **kw: captured.append(kw["identifier"]))
    viewer.record(service.recorder, item, 10)
    assert len(waits) >= 2
    if busy:
        assert waits[1] >= 0.99
    assert captured == ([] if cancel else [item.id])
    assert calls.count(("GET", path)) == (2 if cancel else 3)
    with viewer.trial._db() as db:
        row = db.execute("SELECT used FROM instagram_detail WHERE bid='700'").fetchone()
        if busy == "unsaved" and cancel:
            assert row is None and viewer._unsaved_detail
        else:
            assert row[0] == int(not cancel)


def test_registration_queue_keeps_first(protocol):
    from aiograpi.realtime.mqttot import write_publish_packet

    _, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    viewer.resolve(host, monitoring=True)
    viewer.packets.put(b"\x20\x02\x00\x00")
    for bid in ("700", "701", "700"):
        push = {"c": "live_broadcast", "ig": f"?id={bid}&reel_id=100"}
        viewer.packets.put(write_publish_packet("76", json.dumps({"fbpushnotif": json.dumps(push)}).encode()))
    viewer.packets.put(write_publish_packet("80", b'{"token":"fixture-token"}'))
    responses["live/701/info/"] = {"id": 701, "broadcast_status": "ended"}
    responses["feed/reels_tray/"]["broadcasts"] = [responses["live/700/info/"]]
    viewer.pump([host])
    assert viewer.resolve(host, monitoring=True)[1].broadcast_id == "700"
    viewer.trial.record("700")
    assert viewer.resolve(host, monitoring=True)[0].reason == "identity_unconfirmed"
    assert calls.count(("GET", "live/700/info/")) == 1 and ("GET", "live/701/info/") not in calls


@pytest.mark.parametrize("flow", ["totp", "sms", "ambiguous", "info", "wrong", "missing_sms", "missing_totp", "error_sms"])
def test_caa_continuation(protocol, monkeypatch, flow, caplog):
    import httpx

    prepare_login(protocol, monkeypatch)
    _, viewer, calls, responses, _ = protocol
    monkeypatch.setattr("builtins.input", lambda *args: pytest.fail("端末入力"))
    prefix = "bloks/async_action/com.bloks.www."
    login = prefix + "bloks.caa.login.async.send_login_request/"
    submit = prefix + "two_step_verification.verify_code.async/"
    responses[submit] = {} if flow == "wrong" else responses[login]
    responses[login] = {"two_step_verification_context": "context-fixture",
                        "sms_two_factor_on": flow == "sms", "totp_two_factor_on": flow in ("totp", "wrong")}
    if flow == "error_sms":
        responses[login] = httpx.Response(400, json={"status": "fail", "sms_two_factor_on": True})
    if flow.startswith("missing_"):
        responses[login] = {flow[8:] + "_two_factor_on": True}
    if flow == "info":
        responses[login] = httpx.Response(400, json={"two_factor_info": {"id": "unknown"}})
    for name in ("entrypoint", "method_picker"):
        responses["bloks/apps/com.bloks.www.two_step_verification." + name + "/"] = {}
    responses[prefix + "two_step_verification.method_picker.navigation.async/"] = {}
    sent = []
    handler = viewer._http.handler

    def inspect(request):
        if request.url.path.endswith(submit):
            from urllib.parse import unquote_plus

            body = unquote_plus(request.content.decode())
            sent.append(all(part in body for part in ("01234567", "context-fixture", "sms" if flow == "sms" else "totp")))
        return handler(request)

    viewer._http = httpx.MockTransport(inspect)
    supported = flow in ("sms", "totp", "wrong")
    assert viewer.authenticate("") == ("two_factor" if supported else "reauth")
    assert viewer.authenticate("01234567") == ("active" if flow in ("sms", "totp") else "reauth")
    assert viewer.authenticate("01234567") == "reauth"
    assert sent == ([True] if supported else [])
    assert calls.count(("POST", login)) == 1
    assert "01234567" not in caplog.text and "context-fixture" not in caplog.text


@pytest.mark.parametrize("held", ["users/100/info/", "live/700/info/", "live/web_info/"])
def test_slow_instagram_does_not_lock_shared_operations(protocol, held):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    service, viewer, calls, responses, _ = protocol
    host = create_streamer(service.engine, platform="instagram", identifier=URL)
    account = "host.a_b"
    entered, resume = Event(), Event()
    result = responses[held] if held.startswith("users") else responses["live/700/info/"]

    def hold():
        entered.set()
        assert resume.wait(10)
        return result

    responses[held] = hold
    if held == "live/700/info/":
        viewer.watch.following[account] = True
        viewer._push({"c": "live_broadcast", "ig": "?id=700&reel_id=100"})
    instant = held == "live/web_info/"

    def operations():
        service.monitor.diagnostics()
        assert not service.recorder.has_active_recordings()
        with service.recorder.lock:
            update_streamer(service.engine, host["id"], monitoring_enabled=False)
        if instant:
            viewer.trial.restrict(viewer.trial.started)

    with ThreadPoolExecutor(2) as pool:
        pending = (pool.submit(service.recorder.start_instant, URL, "delayed-start") if instant
                   else pool.submit(service.monitor.check_streamer, host))
        try:
            assert entered.wait(10)
            pool.submit(operations).result(timeout=3)
        finally:
            resume.set()
        if instant:
            with pytest.raises(Rejected):
                pending.result(timeout=5)
        else:
            assert pending.result(timeout=5).state == "UNKNOWN"
            assert calls == [("GET", held)]
    assert not service.recorder.active
    with service.engine.connect() as db:
        assert db.execute(streamers.select()).one().monitor_state == "DISABLED"


@pytest.mark.parametrize("failed", [True, False])
def test_relationship_in_flight(protocol, failed):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import httpx

    _, viewer, calls, responses, _ = protocol
    account = "host.a_b"
    viewer.watch.poll_seconds = 300
    viewer.watch.following[account] = True
    viewer._profile_due[account] = 0
    entered, resume = Event(), Event()
    responses["users/100/info/"]["user"].pop("friendship_status")

    def hold():
        entered.set()
        assert resume.wait(10)
        return httpx.Response(503) if failed else {"following": False}

    responses["friendships/show/100/"] = hold
    responses["live/web_info/"] = responses["live/700/info/"]
    with ThreadPoolExecutor(3) as pool:
        refresh = pool.submit(viewer.refresh_relationship, account)
        try:
            assert entered.wait(10)
            assert account not in viewer.watch.following
            first, second = (pool.submit(viewer.resolve, account) for _ in range(2))
        finally:
            resume.set()
        refresh.result(timeout=5)
        assert sorted(f.result(timeout=15)[0].budget_wait for f in (first, second)) == [False, True]
    assert calls.count(("GET", "live/web_info/")) == 1
    assert viewer.watch.following.get(account) is (None if failed else False)


def test_new_viewer_restores_retry_once(protocol):
    import httpx

    from live_recorder_windows.instagram_connection import InstagramViewer

    service, viewer, calls, responses, _ = protocol
    account = "host.a_b"
    viewer.resolve(account, monitoring=True)
    viewer._push({"c": "live_broadcast", "ig": "?id=700&reel_id=100"})
    detail = responses["live/700/info/"]
    responses["live/700/info/"] = httpx.Response(503)
    assert viewer.resolve(account, monitoring=True)[0].reason == "instagram_detail_pending"
    responses["live/700/info/"] = detail
    for used in (False, True):
        new = InstagramViewer(hosts=viewer.hosts, expires=viewer.expires, web_required=False,
                              http=httpx.MockTransport(viewer._http.handler), manifests=viewer._manifests)
        viewer.close()
        new.bind(service.target, service.secrets, service.recorder._instagram_denied)
        service.recorder.instagram = viewer = new
        if not used:
            assert 0 < viewer._detail_retry[account][1] - time.monotonic() <= 30
            assert viewer.resolve(account, monitoring=True)[0].reason == "instagram_detail_pending"
            with viewer.trial._db() as db:
                db.execute("UPDATE instagram_detail SET due=0,due_mono=0")
            viewer._detail_retry[account] = "700", 0
            probe, live = viewer.resolve(account, monitoring=True)
            assert live and viewer.preflight(probe.broadcast) == live
        else:
            assert not viewer._detail_retry
            assert viewer.resolve(account, expected_id="700")[0].reason == "instagram_detail_unavailable"
    assert calls.count(("GET", "live/700/info/")) == 2 and calls.count(("GET", "users/100/info/")) == 1


@pytest.mark.parametrize("channel", ["fbns", "dash"])
def test_cancel_before_transport(protocol, monkeypatch, channel):
    import requests

    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.streamlink_child import DashAdapter

    _, viewer, _, _, _ = protocol
    trial = viewer.trial
    trial.record("700")
    charge = trial.charge

    def cancel(*args, **kwargs):
        charged = charge(*args, **kwargs)
        trial.stop()
        return charged

    monkeypatch.setattr(trial, "charge", cancel)
    if channel == "fbns":
        from live_recorder_windows.instagram_connection import _Frames

        viewer._account = "host.a_b"
        transport = _Frames(viewer.packets, lambda: viewer._charge("fbns"))
        with pytest.raises(ExternalHeld):
            transport.connect()
        assert not transport.connected
    else:
        adapter = DashAdapter(9900, "/700/", None, 0, trial.expires, trial=trial)
        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", lambda *a, **kw: pytest.fail("取消後の送信"))
        with pytest.raises(ExternalHeld):
            adapter.send(requests.Request("GET", "http://127.0.0.1:9900/700/file").prepare())
    with trial._db() as db:
        assert db.execute("SELECT dash+fbns FROM instagram_trial").fetchone()[0] == 1


@pytest.mark.serial  # 実時間のDASH録画。並列の負荷では親子間の台帳ロック（上限2秒）を取れず録画が止まる。
@pytest.mark.parametrize("status", [200, 401, 403])
def test_heartbeat_outlives_failed_comments(protocol, dash, status):
    import httpx

    from live_recorder_windows.retry_budget import budget_owner_key, get_budget, list_gaps

    service, viewer, calls, responses, _ = protocol
    viewer.comment_seconds = 0.3
    viewer.heartbeat_seconds = 0.4
    viewer._manifests[next(iter(viewer._manifests))] = dash.port
    responses["live/web_info/"] = responses["live/700/info/"]
    comments_key = "live/700/get_comment/"
    status_key = "live/700/heartbeat_and_get_viewer_count/"
    responses[comments_key] = httpx.Response(503)
    service.settings["recording"]["reconnect_max_attempts"] = 1
    service.settings["recording"]["streamlink"]["retry_initial_delay_seconds"] = 1
    service.recorder.start_instant(URL, "comments-down")
    item = next(iter(service.recorder.active.values()))
    wait_for(lambda: getattr(item.stop, "comment_progress", "") == "failed")
    wait_for(lambda: getattr(item.stop, "media_progress", None))
    assert not item.stop.is_set()
    assert calls.count(("GET", comments_key)) == 2 and calls.count(("POST", status_key)) >= 2
    owner = budget_owner_key(item.mode, item.broadcast_id, item.id, "comment")
    assert get_budget(service.engine, owner)["consumed"] == 1
    assert len([g for g in list_gaps(service.engine, item.id) if g["reason"].startswith("instagram_comment:")]) == 2
    responses[status_key] = httpx.Response(status, json={"status": "ok", "broadcast_status": "ended"})
    assert item.stop.wait(10)
    item.thread.join(20)
    assert not item.thread.is_alive()
    assert item.stop.end_reason == ("broadcast_ended" if status == 200 else "restricted")
    with service.engine.connect() as db:
        row = db.execute(sessions.select()).one()
        assert (row.comment_failed, row.comment_reconnects, row.comment_end_reason) == (0, 1, "instagram_unknown")


@pytest.mark.parametrize("local", ["web"], indirect=True)
@pytest.mark.parametrize("busy", [False, True])
def test_browser_cancel_pending_request(local, ui, monkeypatch, busy):
    from threading import Event

    import httpx
    from aiograpi import Client
    from playwright.sync_api import expect

    service, viewer = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    for ref in viewer.credentials:
        service.web._write_secret(ref, service.web.secret_name(ref), "offline-only")
    prep.act(dict(revision=prep.revision, action="issue", account="host.a_b", viewer_id="123",
                  host_id="100", confirmed=True))
    entered, resume = Event(), Event()

    def reply(request):
        entered.set()
        assert resume.wait(20)
        return httpx.Response(200, json={"status": "ok"})

    async def login(client, verification_code):
        await client.private_request("launcher/sync/", data={"id": "fixture"}, login=True)
        return {"logged_in": False}

    viewer._http = httpx.MockTransport(reply)
    monkeypatch.setattr(Client, "bloks_caa_login", login)
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    try:
        ui.locator("[data-ig=start]").press("Enter")
        assert entered.wait(10)
        ui.click("[data-ig=refresh]")
        expect(ui.locator("#ig-status")).to_contain_text("認証中")
        assert ui.evaluate("async () => (await fetch('/api/v1/system')).status") == 200
        assert ui.evaluate("async () => (await fetch('/api/v1/sessions/instant/not-started')).status") == 404
        if busy:
            from live_recorder_windows.external import ExternalHeld

            def unavailable(started):
                raise ExternalHeld("busy")

            with monkeypatch.context() as m:
                m.setattr(viewer.trial, "restrict", unavailable)
                ui.locator("[data-ig=revoke]").press("Enter")
                expect(ui.locator("#ig-status")).to_contain_text("もう一度許可を取り消してください")
                assert viewer.cancelled.is_set()
                expect(ui.locator("[data-ig=revoke]")).to_be_visible()
                expect(ui.locator("[data-ig=start]")).to_be_hidden()
        ui.locator("[data-ig=revoke]").press("Enter")
        expect(ui.locator("#ig-status")).to_contain_text("取消済み")
        expect(ui.locator("#ig-error")).to_have_text("")
    finally:
        resume.set()
    wait_for(lambda: not viewer.authenticating)
    assert prep.status()["state"] == "revoked" and not viewer._authenticated


def test_sdk_exception_types():
    from aiograpi import exceptions as ig

    from live_recorder_windows.instagram_connection import _sdk_reason

    for error in (ig.PrivateAccount, ig.ConsentRequired, ig.GeoBlockRequired, ig.AccountSuspended, ig.SentryBlock):
        assert _sdk_reason(error()) == "instagram_restricted"
    assert _sdk_reason(ig.CheckpointRequired()) == "instagram_expired"
    assert _sdk_reason(ig.ClientStatusFail(message="login_required")) == "instagram_expired"
    assert _sdk_reason(ig.ClientStatusFail(message="unknown")) == "instagram_unknown"
    assert _sdk_reason(ig.RateLimitError()) == "rate_limited_429"


@pytest.mark.parametrize("body", [b"", b"not json", b'{"status":"fail"}'])
def test_heartbeat_unknown_does_not_stop_comments(protocol, body):
    import httpx

    _, viewer, calls, responses, _ = protocol
    viewer.resolve("host.a_b", expected_id="700")
    responses["live/700/heartbeat_and_get_viewer_count/"] = httpx.Response(200, content=body)
    with pytest.raises(ViewerError, match="instagram_unknown"):
        viewer.check_end("700")
    assert viewer.read_page("700", None).comments[0].event_id == "345"
    assert len(calls) == 3


def test_fbns_registration_failure_and_monitor_off(protocol):
    import httpx

    _, viewer, calls, responses, _ = protocol
    account = "host.a_b"
    viewer.resolve(account, monitoring=True)
    enqueue_fbns(viewer, early_push=True)
    responses["push/register/"] = httpx.Response(503)
    viewer.pump([account])
    assert viewer.watch.pending == {account: ["700"]}
    assert 5 < viewer.trial.interval_remaining("fbns") <= 10
    viewer.watch.disconnected = True
    viewer._next_connect = 0
    responses["push/register/"] = {}
    with viewer.trial._db() as db:
        db.execute("UPDATE instagram_interval SET next=0,next_mono=0 WHERE name='fbns'")
    enqueue_fbns(viewer, early_push=True)
    viewer.pump([account])
    assert viewer.watch.pending == {account: ["700"]} and viewer._push_account == account
    viewer.pump([])
    assert not viewer.watch.pending and not viewer._push_account
    assert 15 < viewer.trial.interval_remaining("fbns") <= 20
    viewer.pump([account])
    assert calls.count(("POST", "push/register/")) == 2


@pytest.mark.serial  # 実時間のDASH録画。並列の負荷では親子間の台帳ロック（上限2秒）を取れず録画が止まる。
def test_simultaneous_monitor_and_instant(protocol, dash):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    service, viewer, calls, responses, _ = protocol
    account = "host.a_b"
    viewer._manifests[next(iter(viewer._manifests))] = dash.port
    viewer.watch.following[account] = True
    host = create_streamer(service.engine, platform="instagram", identifier=URL)
    entered, competing, resume = Event(), Event(), Event()

    def hold():
        entered.set()
        assert resume.wait(10)
        return responses["live/700/info/"]

    def monitor():
        competing.set()
        return service.monitor.check_streamer(host)

    responses["live/web_info/"] = hold
    with ThreadPoolExecutor(2) as pool:
        request = pool.submit(service.recorder.start_instant, URL, "manual-first")
        try:
            assert entered.wait(10)
            check = pool.submit(monitor)
            assert competing.wait(3)
            assert not service.recorder.has_active_recordings()
        finally:
            resume.set()
        session = request.result(timeout=10)["session_id"]
        check.result(timeout=15)
    assert list(service.recorder.active) == [session]
    item = service.recorder.active[session]
    wait_for(lambda: getattr(item.stop, "media_progress", None))
    assert item.mode == "instant" and item.external_id == "700"
    assert service.recorder.start_instant(URL, "manual-first")["session_id"] == session
    service.recorder.stop(session)
    item.thread.join(20)
    assert not item.thread.is_alive()
    with service.engine.connect() as db:
        assert db.execute(sessions.select()).one().manual_stop
        assert db.execute(broadcasts.select()).one().auto_suppressed_at
    assert all("701" not in path for _, path in calls)


@pytest.mark.parametrize("status", [200, 400, 503, "fail", "blank", "empty", "number"])
@pytest.mark.parametrize("missing", range(3))
def test_incomplete_ap_requires_explicit_reauth(protocol, monkeypatch, missing, status):
    import httpx
    from aiograpi.mixins.bloks import AP_2SV_CODE_ENTRY, AP_2SV_CODE_ENTRY_ASYNC, AP_2SV_ENTRYPOINT

    prepare_login(protocol, monkeypatch)
    _, viewer, calls, responses, _ = protocol
    prefix = "bloks/async_action/"
    login = prefix + "com.bloks.www.bloks.caa.login.async.send_login_request/"
    paths = (login, prefix + AP_2SV_ENTRYPOINT + "/", "bloks/apps/" + AP_2SV_CODE_ENTRY + "/")
    for index, app in enumerate((AP_2SV_ENTRYPOINT, AP_2SV_CODE_ENTRY, AP_2SV_CODE_ENTRY_ASYNC)):
        context = '' if missing == index else ' (f4i (dkc "context_data") (dkc "fixture"))'
        responses[paths[index]] = {"action": f'"{app}"' + context}
    if status in ("blank", "empty", "number"):
        value = {"blank": '"   "', "empty": '""', "number": "123"}[status]
        responses[paths[missing]]["action"] += f' (f4i (dkc "context_data") (dkc {value}))'
    elif status != 200:
        key = paths[missing]
        responses[key] = httpx.Response(200 if status == "fail" else status, json={"status": "fail", **responses[key]})
    assert viewer.authenticate("") == "reauth"
    assert viewer.authenticate("012345") == "reauth"
    assert calls.count(("POST", login)) == 1 and calls[-1][1] == paths[missing]
    assert viewer.trial.check() is None


@pytest.mark.parametrize("held", ["users/100/info/", "push/register/"])
def test_monitor_off_during_pump(protocol, held):
    service, viewer, calls, responses, _ = protocol
    account = "host.a_b"
    row = create_streamer(service.engine, platform="instagram", identifier=URL)
    if held.startswith("users"):
        viewer._profile_due[account] = 0
    else:
        viewer.watch.following[account] = True
        enqueue_fbns(viewer)

    def switch_off():
        update_streamer(service.engine, row["id"], monitoring_enabled=False)
        return {"user": {"pk": 100, "username": account}} if held.startswith("users") else {}

    responses[held] = switch_off
    responses["friendships/show/100/"] = {"following": True}
    service.monitor._pump_instagram(viewer.pump)
    assert [path for _, path in calls] == [held]
    assert not viewer._push_account


@pytest.mark.parametrize("following", [True, False, None])
def test_notification_queue_at_profile_expiry(protocol, following):
    _, viewer, calls, responses, _ = protocol
    account = "host.a_b"
    viewer.watch.following[account] = True
    for bid in ("700", "701", "700"):
        viewer._push({"c": "live_broadcast", "ig": f"?id={bid}&reel_id=100"})
    viewer._profile_due[account] = 0
    responses["users/100/info/"]["user"]["friendship_status"]["following"] = following
    responses["live/701/info/"] = {"id": 701, "broadcast_status": "ended"}
    viewer.resolve(account, monitoring=True)
    if following is True:
        viewer.resolve(account, monitoring=True)
        assert [p for _, p in calls if p.startswith("live/")] == ["live/700/info/", "live/701/info/"]
    elif following is False:
        assert not viewer.watch.pending and not viewer._notified
    else:
        assert viewer.watch.pending[account] == ["700", "701"]
        assert len(calls) == 1
        with viewer.trial._db() as db:
            db.execute("UPDATE instagram_interval SET next=0, next_mono=0 WHERE name='profile:100'")
        viewer._profile_due[account] = 0
        responses["users/100/info/"]["user"]["friendship_status"]["following"] = True
        for _ in range(2):
            viewer.resolve(account, monitoring=True)
        assert [p for _, p in calls if p.startswith("live/")] == ["live/700/info/", "live/701/info/"]


@pytest.mark.serial  # 実時間のDASH録画。並列の負荷では親子間の台帳ロック（上限2秒）を取れず録画が止まる。
def test_registration_queue_during_preflight(protocol, dash):
    from threading import Event

    service, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer._manifests[next(iter(viewer._manifests))] = dash.port
    viewer.watch.following[host] = True
    entered, release = Event(), Event()
    detail = responses["live/700/info/"]

    def preflight():
        if calls.count(("GET", "live/700/info/")) == 2:
            entered.set()
            assert release.wait(10)
        return detail

    responses["live/700/info/"] = preflight
    responses["live/701/info/"] = {"id": 701, "broadcast_status": "ended"}
    for bid in ("700", "701", "700"):
        viewer._push({"c": "live_broadcast", "ig": f"?id={bid}&reel_id=100"})
    service.monitor.instagram_event(*viewer.notifications.get_nowait())
    item = next(iter(service.recorder.active.values()))
    try:
        assert entered.wait(10)
        service.monitor.instagram_event(*viewer.notifications.get_nowait())
        with pytest.raises(Rejected, match="録画中"):
            service.recorder.start_instant(URL, "competing-request")
        assert calls == [("GET", "live/700/info/")] * 2
        assert list(service.recorder.active) == [item.id]
    finally:
        release.set()
    wait_for(lambda: getattr(item.stop, "media_progress", None))
    assert viewer.trial.check() == "700"
    service.monitor.instagram_event("changed", host)
    assert ("GET", "live/701/info/") not in calls
    service.recorder.stop(item.id)
    item.thread.join(20)
    assert not item.thread.is_alive()


@pytest.mark.parametrize("channel", ["mobile", "comment", "heartbeat"])
@pytest.mark.parametrize("status", [401, 403, 429])
def test_denial_precedes_busy_ledger(protocol, channel, status):
    import sqlite3
    from contextlib import closing

    import httpx

    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_trial import ReauthRequired

    _, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    viewer.resolve(host, expected_id="700")
    viewer.web_required = True
    viewer.trial.record("700")
    path = {"mobile": "users/100/info/", "comment": "live/700/get_comment/",
            "heartbeat": "live/700/heartbeat_and_get_viewer_count/"}[channel]
    with closing(sqlite3.connect(viewer.trial.path)) as lock:
        def deny():
            lock.execute("BEGIN IMMEDIATE")
            return httpx.Response(status, headers={"Retry-After": "900"})

        responses[path] = deny
        if channel == "mobile":
            assert viewer.resolve(host, monitoring=True)[1] is None
        else:
            with pytest.raises(ViewerError) as failure:
                if channel == "comment":
                    viewer.read_page("700", None)
                else:
                    viewer.check_end("700")
            viewer._failure(failure.value, host)
    assert len(calls) == 2 and calls[-1][1] == path
    with pytest.raises(ReauthRequired if status == 401 else ExternalHeld):
        viewer.trial.charge("dash")
    if status != 401:
        with pytest.raises(ExternalHeld):
            viewer.trial.rotate()
    if status == 429:
        with viewer.trial._db() as db:
            assert db.execute("SELECT until FROM cooldown WHERE scope='instagram'").fetchone()[0] > time.time() + 890


@pytest.mark.parametrize("legacy", [False, True])
def test_comment_cursor_recovers_after_interrupted_batch(protocol, legacy):
    from functools import partial
    from threading import Event
    from types import SimpleNamespace

    import httpx
    from sqlalchemy.exc import IntegrityError

    from live_recorder_windows.capture import Broadcast, _LinkedStop, save_comments
    from live_recorder_windows.retry_budget import budget_owner_key, reserve_attempt

    service, viewer, _, responses, _ = protocol
    engine = service.engine
    sid = "a" * 32
    now = datetime.now(UTC)
    stamp = int(now.timestamp()) - 10
    with engine.begin() as db:
        bid = db.execute(broadcasts.insert().values(platform="instagram", account="host.a_b",
                                                     external_id="700", room_id="100")).inserted_primary_key[0]
        db.execute(sessions.insert().values(id=sid, broadcast_id=bid, started_at=datetime.fromtimestamp(stamp - 5, UTC).isoformat(),
                                             recording_state="active", comment_state="active"))
        db.exec_driver_sql("""CREATE TRIGGER fail_boundary BEFORE UPDATE OF comment_cursor ON sessions
                               WHEN NEW.comment_cursor != '0' BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
    save = partial(save_comments, engine, sid, batch_size=1)
    save([], cursor="0")
    events = [Comment(str(i), "同秒", "viewer", now, now) for i in (1, 2)]
    with pytest.raises(IntegrityError):
        save(events, cursor=str(stamp))
    with engine.begin() as db:
        assert db.execute(sessions.select()).one().comment_cursor == "0"
        assert db.execute(comments.select()).one().event_id == "1"
        db.exec_driver_sql("DROP TRIGGER fail_boundary")
    assert save(events, cursor=str(stamp)) == 1
    if legacy:
        with engine.begin() as db:
            db.execute(sessions.update().values(comment_cursor=None))
    owner = budget_owner_key("instant", bid, sid, "comment")
    assert reserve_attempt(engine, owner_key=owner, job_kind="comment", max_attempts=2)[0]
    engine.dispose()
    viewer.resolve("host.a_b", expected_id="700")
    viewer.trial.record("700")
    handler, cursors = viewer._http.handler, []
    stop = _LinkedStop(Event(), Event())

    def inspect(req):
        if req.url.path.endswith("/get_comment/"):
            cursors.append(req.url.params["last_comment_ts"])
            stop.set()
        return handler(req)

    viewer._http = httpx.MockTransport(inspect)
    responses["live/700/get_comment/"]["comments"][0]["created_at"] = stamp + 5
    item = SimpleNamespace(id=sid, broadcast_id=bid, mode="instant",
                           initial_broadcast=Broadcast("instagram", "host.a_b", "700", "", "100"))
    assert viewer.collect(service.recorder, item, save, time.monotonic() + 10, stop) == "complete"
    assert cursors == [str(stamp - 6 if legacy else stamp)]
    with engine.begin() as db:
        row = db.execute(sessions.select()).one()
        assert (row.comment_cursor, row.comment_saved, row.comment_duplicates) == (str(stamp + 4), 3, 1)
        assert row.comment_reconnects == 1
        db.execute(sessions.update().values(ended_at=now.isoformat()))
    save([], cursor=str(stamp + 6))
    with engine.connect() as db:
        assert db.execute(sessions.select()).one().comment_cursor == str(stamp + 4)


def test_stale_monitor_snapshot_keeps_notices(protocol):
    _, viewer, calls, _, _ = protocol
    account = "host.a_b"
    viewer.watch.following[account] = True
    for bid in ("700", "701", "700"):
        viewer._push({"c": "live_broadcast", "ig": f"?id={bid}&reel_id=100"})
    viewer.pump([account], current=lambda: False)
    assert viewer.watch.pending[account] == ["700", "701"]
    assert not calls
    viewer.pump([])
    assert not viewer.watch.pending


def test_shutdown_during_login(protocol, monkeypatch):
    prepare_login(protocol, monkeypatch)
    service, viewer, calls, responses, _ = protocol

    def stop():
        service.recorder.close_admission()
        return {"data": {"usdid_registration": {"success": True}}}

    responses["/graphql_www"] = stop
    assert viewer.authenticate("") != "active"
    assert calls[-1][1] == "/graphql_www"


@pytest.mark.parametrize("local", ["web"], indirect=True)
def test_trial_busy_recovery(local, ui):
    import sqlite3
    from contextlib import closing

    from playwright.sync_api import expect

    service, viewer = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    prep.account = "host.a_b"
    prep.deadline, prep.mono = time.time() + 120, time.monotonic() + 120
    viewer.acquire()
    prep._set("two_factor")
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    ui.fill("#ig-code", "123456")
    with closing(sqlite3.connect(viewer.trial.path)) as db:
        db.execute("BEGIN IMMEDIATE")
        ui.click("[data-ig=refresh]")
        expect(ui.locator("#ig-status")).to_contain_text("確認できません")
        expect(ui.locator("#ig-code")).to_have_value("")
        expect(ui.locator("[data-ig=verify]")).to_be_hidden()
        expect(ui.locator("[data-ig=revoke]")).to_be_visible()
        db.rollback()
        expect(ui.locator("#ig-otp")).to_be_visible(timeout=8500)
        db.execute("BEGIN IMMEDIATE")
        ui.click("[data-ig=revoke]")
        expect(ui.locator("#ig-status")).to_contain_text("もう一度許可を取り消してください")
    stale = prep.status()
    held = []

    def delay(route):
        if route.request.method == "GET" and not held:
            held.append(route)
        else:
            route.continue_()

    ui.route("**/instagram/trial", delay)
    with ui.expect_request("**/instagram/trial"):
        ui.click("[data-ig=refresh]")
    ui.click("[data-ig=revoke]")
    expect(ui.locator("#ig-status")).to_contain_text("取消済み")
    with ui.expect_response("**/instagram/trial"):
        held[0].fulfill(json=stale)
    ui.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    expect(ui.locator("#ig-status")).to_contain_text("取消済み")


@pytest.mark.parametrize("deadline", [False, True])
@pytest.mark.parametrize("saved", [0, 1])
def test_collection_batch_failure(protocol, saved, deadline):
    from functools import partial
    from threading import Event
    from types import SimpleNamespace

    from live_recorder_windows.capture import Broadcast, _LinkedStop, save_comments

    service, viewer, calls, responses, _ = protocol
    engine = service.engine
    sid = "b" * 32
    now = datetime.now(UTC)
    with engine.begin() as db:
        bid = db.execute(broadcasts.insert().values(platform="instagram", account="host.a_b",
                                                     external_id="700", room_id="100")).inserted_primary_key[0]
        db.execute(sessions.insert().values(id=sid, broadcast_id=bid, started_at=now.isoformat(),
                                             recording_state="active", comment_state="active"))
        if not deadline:
            db.exec_driver_sql(f"""CREATE TRIGGER fail_batch BEFORE INSERT ON comments
                                   WHEN NEW.event_id='{saved + 1}' BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
    viewer.resolve("host.a_b", expected_id="700")
    viewer.trial.record("700")
    responses["live/700/get_comment/"]["comments"] = [
        {"pk": pk, "text": "テスト", "user": {"username": "viewer"}, "created_at": int(now.timestamp())}
        for pk in (1, 2, 3)]
    responses["live/700/heartbeat_and_get_viewer_count/"] = {"broadcast_status": "ended"}
    service.settings["recording"]["reconnect_max_attempts"] = 0
    stop = _LinkedStop(Event(), Event())
    item = SimpleNamespace(id=sid, broadcast_id=bid, mode="instant",
                           initial_broadcast=Broadcast("instagram", "host.a_b", "700", "", "100"))
    save = partial(save_comments, engine, sid, batch_size=1)
    if deadline:
        import sqlalchemy as sa

        signal = Event()
        inserts = 0

        @sa.event.listens_for(engine, "after_cursor_execute")
        def expire(conn, cursor, sql, *args):
            nonlocal inserts
            if sql.startswith("INSERT INTO comments"):
                inserts += 1
                if inserts > saved:
                    signal.comment_shutdown_deadline = time.monotonic() - 1

        save = partial(save, stop=signal)
    result = viewer.collect(service.recorder, item, save, time.monotonic() + 5, stop)
    assert result == ("partial" if saved else "failed")
    assert calls[-1][1].endswith("heartbeat_and_get_viewer_count/")
    with engine.connect() as db:
        row = db.execute(sessions.select()).one()
        assert (row.comment_saved, row.comment_failed, row.comment_reconnects) == (saved, 3 - saved, 0)
        assert row.comment_received == 3 and row.comment_last_received_at
        assert row.comment_end_reason == "comment_save_failed"
        assert row.comment_cursor == str(int(now.timestamp()) - 1)


@pytest.mark.parametrize("late", [False, True, "during_recording"])
def test_separate_comment_shutdown_budget(local, monkeypatch, late):
    from threading import Event

    from live_recorder_windows import capture, recorder

    service, _ = local
    manager = service.recorder
    manager.recording.mkdir(exist_ok=True)
    manager.settings["runtime"]["comment_shutdown_timeout_seconds"] = 0.25
    entered, recording, release = Event(), Event(), Event()

    def collect(root, save, deadline, stop):
        entered.set()
        assert stop.wait(3)
        if late == "during_recording":
            time.sleep(0.4)
            return "complete"
        release.wait(3)
        return "complete"

    def record(*args, **kwargs):
        recording.set()
        args[6].wait(3)
        if late == "during_recording":
            time.sleep(0.6)

    monkeypatch.setattr(manager, "availability", lambda: (True, ""))
    monkeypatch.setattr(capture, "record", record)
    monkeypatch.setattr(recorder, "_fixture_comments", collect)
    result = manager._reserve_instant("fixture", "loopback", "fixture", "shutdown")
    assert entered.wait(3) and recording.wait(3)
    item = manager.active[result["session_id"]]
    if not late:
        release.set()
    start = time.monotonic()
    try:
        assert manager.shutdown(2) == int(bool(late))
        if late == "during_recording":
            assert not item.thread.is_alive()
        elif late:
            assert 0.2 <= time.monotonic() - start < 1.2
            assert item.id in manager.active and item.thread.is_alive()
    finally:
        release.set()
        item.thread.join(4)
    assert not item.thread.is_alive() and item.id not in manager.active
    with service.engine.connect() as db:
        assert db.execute(sessions.select()).one().comment_state == ("failed" if late else "complete")


def test_cursor_only_save_expires_inside_transaction(local):
    from threading import Event

    import sqlalchemy as sa

    from live_recorder_windows.capture import save_comments

    engine = local[0].engine
    with engine.begin() as db:
        bid = db.execute(broadcasts.insert().values(platform="instagram", account="host.a_b",
                                                   external_id="700", room_id="100")).inserted_primary_key[0]
        db.execute(sessions.insert().values(id="s", broadcast_id=bid, started_at=datetime.now(UTC).isoformat(),
                                            recording_state="active", comment_state="active", comment_cursor="12"))
    signal = Event()

    @sa.event.listens_for(engine, "after_cursor_execute")
    def expire(conn, cursor, sql, *args):
        if sql.startswith("UPDATE sessions"):
            signal.comment_shutdown_deadline = time.monotonic() - 1

    with pytest.raises(TimeoutError):
        save_comments(engine, "s", [], cursor="13", stop=signal)
    with engine.connect() as db:
        assert db.scalar(sa.select(sessions.c.comment_cursor)) == "12"


@pytest.mark.parametrize("change", [{"display_name": "変更"}, {"recording_enabled": False}])
def test_notice_during_setting_change(protocol, change):
    service, viewer, calls, responses, _ = protocol
    account = "host.a_b"
    row = create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.watch.following[account] = True
    for bid in ["700", "701", "700", *map(str, range(702, 718))]:
        viewer._push({"c": "live_broadcast", "ig": f"?id={bid}&reel_id=100"})

    def changed():
        update_streamer(service.engine, row["id"], **change)
        return {"id": 700, "broadcast_status": "ended"}

    responses["live/700/info/"] = changed
    service.monitor.check_streamer(row)
    assert viewer.watch.pending[account] == list(map(str, range(700, 716)))
    responses["live/700/info/"] = {"id": 700, "broadcast_status": "ended"}
    service.monitor.instagram_event("changed", account)
    assert calls == [("GET", "live/700/info/")] * 2
    assert viewer.watch.pending[account][0] == "701"


@pytest.mark.parametrize("status", [401, 403, 429])
def test_denial_before_http_response_construction(protocol, monkeypatch, status):
    from contextlib import ExitStack

    import httpx
    from httpcore._async import http11
    from httpcore._backends.mock import AsyncMockBackend

    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_connection import _http_trace
    from live_recorder_windows.instagram_trial import DenialPending, Trial

    _, viewer, *_ = protocol
    trial = viewer.trial
    trial.record("700")
    child = Trial(trial.path, viewer.generation)
    viewer.authenticating = True
    constructed = []
    original = http11.Response

    def build(*args, **kwargs):
        constructed.append(kwargs["status"])
        expected = ExternalHeld if status == 429 else DenialPending
        with pytest.raises(expected):
            child.charge("dash", bid="700")
        with pytest.raises(expected), child.sending(child.generation, "700"):
            pytest.fail("ヘッダー確認後の送信")
        with pytest.raises(expected):
            trial.rotate()
        return original(*args, **kwargs)

    monkeypatch.setattr(http11, "Response", build)

    async def post():
        transport = httpx.AsyncHTTPTransport(trust_env=False)
        head = f"HTTP/1.1 {status} Denied\r\nContent-Length: 0\r\nRetry-After: 900\r\n\r\n"
        transport._pool._network_backend = AsyncMockBackend([head.encode()])
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            with trial.response_headers(trial.started) as received, ExitStack() as sending:
                trace = _http_trace(sending, ExitStack.enter_context, viewer._charge(),
                                    viewer._sending(viewer.generation, None, None), received)
                response = await client.post("https://fixture.invalid/", content=b"fixture", extensions={"trace": trace})
                assert received(response.status_code).reason == {
                    401: "instagram_expired", 403: "instagram_restricted", 429: "rate_limited_429",
                }[status]

    try:
        viewer._runner.run(post())
        assert constructed == [status]
        if status == 401:
            trial.rotate()
        else:
            with pytest.raises(ExternalHeld):
                trial.rotate()
            if status == 429:
                with trial._db() as db:
                    assert db.execute("SELECT until FROM cooldown WHERE scope='instagram'").fetchone()[0] > time.time() + 880
    finally:
        viewer.authenticating = False


def test_http_auth_cancel_between_headers_and_body(protocol):
    from contextlib import ExitStack

    import httpx
    from httpcore._backends.mock import AsyncMockBackend, AsyncMockStream

    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_connection import _http_trace

    _, viewer, _, _, _ = protocol
    sent = []
    viewer.authenticating = True

    class Stream(AsyncMockStream):
        async def write(self, buffer, timeout=None):
            sent.append(buffer)
            viewer.suspend()

    class Backend(AsyncMockBackend):
        async def connect_tcp(self, *args, **kwargs):
            return Stream([])

    async def post():
        transport = httpx.AsyncHTTPTransport(trust_env=False)
        transport._pool._network_backend = Backend([])
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            with ExitStack() as sending:
                trace = _http_trace(sending, ExitStack.enter_context, viewer._charge(),
                                    viewer._sending(viewer.generation, None, None))
                await client.post("https://fixture.invalid/", content=b"fixture-code", extensions={"trace": trace})

    try:
        with pytest.raises(ExternalHeld):
            viewer._runner.run(post())
        assert len(sent) == 1 and sent[0].startswith(b"POST ") and b"fixture-code" not in sent[0]
    finally:
        viewer.authenticating = False


@pytest.mark.parametrize("stage", ["headers", "body", "fbns"])
def test_shutdown_during_admitted_write(protocol, stage):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    from threading import Event

    import httpx
    from httpcore._backends.mock import AsyncMockBackend, AsyncMockStream

    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_connection import _http_trace

    service, viewer, _, _, _ = protocol
    started = Event()
    order = []

    def stop():
        started.set()
        service.recorder.close_admission()
        order.append("closed")

    def write():
        task = pool.submit(stop)
        assert started.wait(3)
        with pytest.raises(TimeoutError):
            task.result(0.15)
        order.append("write")

    class Stream(AsyncMockStream):
        async def write(self, buffer, timeout=None):
            if buffer and stage == ("headers" if buffer.startswith(b"POST ") else "body"):
                write()

    class Backend(AsyncMockBackend):
        async def connect_tcp(self, *args, **kwargs):
            return Stream([b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"])

    async def post():
        transport = httpx.AsyncHTTPTransport(trust_env=False)
        transport._pool._network_backend = Backend([])
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            with ExitStack() as sending:
                trace = _http_trace(sending, ExitStack.enter_context, viewer._charge(),
                                    viewer._sending(viewer.generation, None, None))
                await client.post("https://fixture.invalid/", content=b"fixture-code", extensions={"trace": trace})

    viewer.authenticating = True
    try:
        with ThreadPoolExecutor(1) as pool:
            if stage == "fbns":
                with viewer._charge("fbns"):
                    write()
            elif stage == "headers":
                with pytest.raises((ExternalHeld, ViewerError)):
                    viewer._runner.run(post())
            else:
                viewer._runner.run(post())
        assert order == ["write", "closed"]
        with pytest.raises((ExternalHeld, ViewerError)):
            viewer._charge()
    finally:
        viewer.authenticating = False


@pytest.mark.parametrize("stage", ["code", "registration"])
def test_stop_before_followup(protocol, monkeypatch, stage):
    service, viewer, calls, responses, _ = protocol

    def stop():
        service.recorder.close_admission()
        return {}

    if stage == "code":
        prepare_login(protocol, monkeypatch)
        login = "bloks/async_action/com.bloks.www.bloks.caa.login.async.send_login_request/"
        responses[login] = {"two_step_verification_context": "fixture", "totp_two_factor_on": True}
        assert viewer.authenticate("") == "two_factor"
        last = "bloks/apps/com.bloks.www.two_step_verification.entrypoint/"
        responses[last] = stop
        assert viewer.authenticate("012345") != "active"
        assert viewer._challenge_generation is None and viewer._client.last_response is None
    else:
        viewer.watch.following["host.a_b"] = True
        enqueue_fbns(viewer)
        last = "push/register/"
        responses[last] = stop
        viewer.pump(["host.a_b"])
        assert not viewer._push_account
    assert calls[-1] == ("POST", last)


def test_private_login_denial(protocol, monkeypatch):
    import httpx

    from live_recorder_windows.external import ExternalHeld

    prepare_login(protocol, monkeypatch)
    _, viewer, calls, responses, _ = protocol
    responses["/graphql_www"] = httpx.Response(401, json={"message": "Not authorized to view user"})
    assert viewer.authenticate("") == "stopped"
    with pytest.raises(ExternalHeld):
        viewer.trial.rotate()
    assert calls == [("POST", "/graphql_www")]


@pytest.mark.parametrize("change", ["shutdown", "monitor", "record"])
def test_auto_disabled_during_final_detail(protocol, change):
    from threading import Event
    from types import SimpleNamespace

    service, viewer, calls, responses, _ = protocol
    row = create_streamer(service.engine, platform="instagram", identifier=URL)
    probe, _ = viewer.resolve("host.a_b", expected_id="700")
    detail = responses["live/700/info/"]

    def cancel():
        if change == "shutdown":
            service.recorder.close_admission()
        elif change == "monitor":
            update_streamer(service.engine, row["id"], monitoring_enabled=False)
        else:
            update_streamer(service.engine, row["id"], recording_enabled=False)
        return detail

    responses["live/700/info/"] = cancel
    item = SimpleNamespace(mode="auto", streamer_id=row["id"], account="host.a_b",
                           initial_broadcast=probe.broadcast, stop=Event())
    viewer.record(service.recorder, item, 10)
    assert calls == [("GET", "live/700/info/")] * 2
    with viewer.trial._db() as db:
        assert db.execute("SELECT bid,dash FROM instagram_trial").fetchone()[:] == (None, 0)


@pytest.mark.parametrize("local", ["web"], indirect=True)
def test_service_stopping_while_authenticating(local, monkeypatch):
    import httpx
    from aiograpi import Client

    service, viewer = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    for ref in viewer.credentials:
        service.web._write_secret(ref, service.web.secret_name(ref), "offline-only")
    prep.act(dict(revision=prep.revision, action="issue", account="host.a_b", viewer_id="123",
                  host_id="100", confirmed=True))
    sent = []

    def reply(request):
        sent.append(request.url.path)
        service.stopping = True
        return httpx.Response(200, json={"status": "ok"})

    async def login(client, verification_code):
        for _ in range(2):
            await client.private_request("launcher/sync/", data={"id": "fixture"}, login=True)
        return {"logged_in": True}

    monkeypatch.setattr(Client, "bloks_caa_login", login)
    viewer._http = httpx.MockTransport(reply)
    assert prep.act(dict(revision=prep.revision, action="start"))["state"] == "stopped"
    assert sent == ["/api/v1/launcher/sync/"]
    assert not viewer._authenticated and viewer.notifications.empty()


@pytest.mark.parametrize("local", ["web"], indirect=True)
def test_auth_ledger_busy_after_validation(local, monkeypatch):
    from live_recorder_windows.instagram_trial import LedgerUnavailable

    service, viewer = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    prep.account = "host.a_b"
    prep.deadline, prep.mono = time.time() + 120, time.monotonic() + 120
    viewer.acquire()
    prep._set("two_factor")
    check = viewer.trial.check
    checked = False

    def busy():
        nonlocal checked
        if checked:
            raise LedgerUnavailable()
        checked = True
        return check()

    with monkeypatch.context() as m:
        m.setattr(viewer.trial, "check", busy)
        result = prep.act(dict(revision=prep.revision, action="verify", code="123456"))
        assert result["state"] == "unavailable"
    assert prep.status()["state"] == "reauth"
    assert prep.act(dict(revision=prep.revision, action="revoke"))["state"] == "revoked"


@pytest.mark.parametrize("local", ["web"], indirect=True)
def test_same_revision_error_after_get(local, ui):
    from playwright.sync_api import expect

    service, _ = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    prep.account = "host.a_b"
    prep.deadline, prep.mono = time.time() + 120, time.monotonic() + 120
    prep._set("two_factor")
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    held = []
    ui.route("**/instagram/trial", lambda r: held.append(r) if r.request.method == "POST" else r.continue_())
    ui.fill("#ig-code", "12")
    with ui.expect_request("**/instagram/trial"):
        ui.click("[data-ig=verify]")
    with ui.expect_response("**/instagram/trial"):
        ui.click("[data-ig=refresh]")
    held[0].continue_()
    expect(ui.locator("#ig-error")).to_contain_text("半角数字")
    prep.cancel()
    ui.click("[data-ig=refresh]")
    expect(ui.locator("#ig-error")).to_be_empty()


@pytest.mark.parametrize("off", [True, False, "toggle", "busy"])
def test_pending_retry_setting_change(protocol, monkeypatch, off):
    import httpx

    service, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    row = create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.watch.following[host] = True
    viewer._push({"c": "live_broadcast", "ig": "?id=700&reel_id=100"})
    responses["live/700/info/"] = httpx.Response(503)
    assert viewer.resolve(host, monitoring=True)[0].reason == "instagram_detail_pending"
    with viewer.trial._db() as db:
        db.execute("UPDATE instagram_detail SET due=0,due_mono=0")
    viewer._detail_retry[host] = "700", 0
    if off:
        if off == "busy":
            from live_recorder_windows.instagram_trial import LedgerUnavailable

            viewer.notifications.get_nowait()
            viewer.monitor_disabled(host)
            viewer.watch_changed(host, started=True)
            monitor = service.monitor

            def busy():
                raise LedgerUnavailable("busy")

            with monkeypatch.context() as m:
                m.setattr(viewer.trial, "discard_detail", busy)
                monitor.instagram_event(*viewer.notifications.get_nowait())
            assert host in monitor._instagram_due and len(calls) == 1
            monitor._instagram_due[host] = 0
            monitor.instagram_event("timer", host)
            assert calls[1:] == [("GET", "live/web_info/"), ("GET", "feed/user/100/story/")]
        elif off == "toggle":
            viewer.monitor_disabled(host)
            viewer.resolve(host, monitoring=True)
            assert calls.count(("GET", "live/700/info/")) == 1
        else:
            viewer.pump([])
        assert not viewer._detail_retry
        with viewer.trial._db() as db:
            assert not db.execute("SELECT 1 FROM instagram_detail WHERE used=0").fetchone()
    else:
        charge = viewer._charge

        def change(*args, **kwargs):
            gate = charge(*args, **kwargs)
            update_streamer(service.engine, row["id"], display_name="変更")
            return gate

        with monkeypatch.context() as m:
            m.setattr(viewer, "_charge", change)
            service.monitor.check_streamer(row)
        assert calls == [("GET", "live/700/info/")]
        responses["live/700/info/"] = {"id": 700, "broadcast_status": "ended"}
        service.monitor.instagram_event("changed", host)
        assert calls == [("GET", "live/700/info/")] * 2


@pytest.mark.parametrize("status", [401, 403])
def test_denial_before_http_body(protocol, status):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import httpx

    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_trial import Trial

    _, viewer, _, responses, _ = protocol
    host = "host.a_b"
    viewer.resolve(host, expected_id="700")
    viewer.web_required = True
    viewer.trial.record("700")
    child = Trial(viewer.trial.path, viewer.generation)
    entered, resume = Event(), Event()

    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            assert resume.wait(10)
            yield b'{"message":"login_required"}'

    responses["live/700/get_comment/"] = httpx.Response(status, stream=Slow())
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(viewer.read_page, "700", None)
        try:
            assert entered.wait(5)
            with pytest.raises(ExternalHeld):
                child.charge("dash")
            with pytest.raises(ExternalHeld), child.sending(child.generation, "700"):
                pytest.fail("判定中の送信")
            with pytest.raises(ExternalHeld):
                viewer.trial.rotate()
        finally:
            resume.set()
        with pytest.raises(ViewerError, match="instagram_expired"):
            task.result()
    viewer.trial.rotate()
    viewer.trial.check("700")


def test_expired_fbns_disconnect_does_not_send(protocol):
    _, viewer, _, _, _ = protocol
    host = "host.a_b"
    viewer.resolve(host, monitoring=True)
    enqueue_fbns(viewer)
    viewer.pump([host])
    transport = viewer._transport
    assert transport.connected
    generation = viewer.generation
    viewer.trial.expire_media()
    with viewer.trial._db() as db:
        before = db.execute("SELECT fbns FROM instagram_trial").fetchone()[0]
    assert viewer.authenticate("") == "active"
    assert viewer.generation != generation and not transport.connected
    assert 0 < viewer.trial.interval_remaining("fbns") <= 10
    with viewer.trial._db() as db:
        assert db.execute("SELECT fbns FROM instagram_trial").fetchone()[0] == before


@pytest.mark.parametrize("status", [400, 503, "fail", "empty", "invalid"])
@pytest.mark.parametrize("stage", [1, 2])
def test_ap_without_action(protocol, monkeypatch, stage, status):
    import httpx
    from aiograpi.mixins.bloks import AP_2SV_CODE_ENTRY, AP_2SV_ENTRYPOINT

    prepare_login(protocol, monkeypatch)
    _, viewer, calls, responses, _ = protocol
    prefix = "bloks/async_action/"
    paths = (prefix + "com.bloks.www.bloks.caa.login.async.send_login_request/",
             prefix + AP_2SV_ENTRYPOINT + "/", "bloks/apps/" + AP_2SV_CODE_ENTRY + "/")
    for path, app in zip(paths, (AP_2SV_ENTRYPOINT, AP_2SV_CODE_ENTRY), strict=False):
        responses[path] = {"action": f'"{app}" (f4i (dkc "context_data") (dkc "fixture"))'}
    responses[paths[stage]] = (httpx.Response(200, content=b"" if status == "empty" else b"invalid")
                               if status in {"empty", "invalid"} else
                               httpx.Response(200 if status == "fail" else status, json={"status": "fail"}))
    assert viewer.authenticate("") == "reauth"
    assert viewer.authenticate("123456") == "reauth"
    assert calls[-1][1] == paths[stage] and calls.count(("POST", paths[0])) == 1
    viewer.trial.check()


@pytest.mark.parametrize("notify", [True, False])
def test_monitor_off_before_restart(protocol, notify):
    import httpx

    service, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    row = create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.resolve(host, monitoring=True)
    viewer._push({"c": "live_broadcast", "ig": "?id=700&reel_id=100"})
    responses["live/700/info/"] = httpx.Response(503)
    assert viewer.resolve(host, monitoring=True)[0].reason == "instagram_detail_pending"
    update_streamer(service.engine, row["id"], monitoring_enabled=False, instagram_enabled=True)
    if notify:  # DB確定とプロセス内通知の間で落ちても無効
        viewer.monitor_disabled(host)
    update_streamer(service.engine, row["id"], monitoring_enabled=True, instagram_enabled=True)
    viewer.close()
    from live_recorder_windows.instagram_connection import InstagramViewer

    new = InstagramViewer(hosts=viewer.hosts, expires=viewer.expires, web_required=False,
                          http=httpx.MockTransport(viewer._http.handler))
    service.recorder.instagram = new
    new.bind(service.target, service.secrets, service.recorder._instagram_denied, engine=service.engine)
    assert not new._detail_retry
    assert calls.count(("GET", "live/700/info/")) == 1


@pytest.mark.serial
def test_dash_shutdown_preserves_trial(protocol, dash):
    from live_recorder_windows.instagram_trial import Trial

    service, viewer, _, responses, _ = protocol
    viewer._manifests[next(iter(viewer._manifests))] = dash.port
    responses["live/web_info/"] = responses["live/700/info/"]
    service.recorder.start_instant(URL, "shutdown-dash")
    item = next(iter(service.recorder.active.values()))
    wait_for(lambda: getattr(item.stop, "media_progress", None))
    trial = viewer.trial
    service.recorder.close_admission()
    assert service.recorder.shutdown() == 0
    assert not item.thread.is_alive() and item.stop.end_reason == "shutdown"
    with service.engine.connect() as db:
        assert db.execute(sessions.select()).one().end_reason == "shutdown"
    resumed = Trial.acquire(trial.path.parent, viewer.expires, scope="offline/None/100")
    try:
        assert resumed.check() == "700"
        with resumed._db() as db:
            assert db.execute("SELECT dash FROM instagram_trial").fetchone()[0] > 0
    finally:
        resumed.release()


@pytest.mark.serial
@pytest.mark.parametrize("track,index", [("video", 0), ("audio", 1)])
def test_dash_lost_segment_warning(protocol, dash, monkeypatch, caplog, track, index):
    from live_recorder_windows import capture

    service, viewer, _, responses, _ = protocol
    viewer._manifests[next(iter(viewer._manifests))] = dash.port
    responses["live/web_info/"] = responses["live/700/info/"]
    exists = Path.is_file
    lost = []
    warnings = []
    report = capture._log_stream_warnings

    def observe(diag, session, segment):
        warnings.extend((session, segment, w) for w in diag["warnings"])
        report(diag, session, segment)

    def missing(path):
        # Streamlink 8.6.3 は attempts=1 で同じ要求を1回再試行する。
        if (path.name.startswith(f"chunk-stream{index}-") and path.suffix == ".m4s" and (not lost or path.name == lost[0])
                and getattr(item.stop, "media_progress", None)):
            lost.append(path.name)
            return False
        return exists(path)

    monkeypatch.setattr(capture, "_log_stream_warnings", observe)
    service.recorder.start_instant(URL, "lost-dash")
    item = next(iter(service.recorder.active.values()))
    monkeypatch.setattr(Path, "is_file", missing)
    wait_for(lambda: len(lost) >= 2)
    before = item.stop.media_progress[0]
    wait_for(lambda: item.stop.media_progress[0] > before + 4)
    service.recorder.stop(item.id)
    item.thread.join(20)
    assert not item.thread.is_alive()
    with service.engine.connect() as db:
        row = db.execute(segments.select()).one()
        assert row.state == "valid"
    assert len(lost) == 2
    assert any(sid == item.id and segment == row.id and w["source"] == f"dash.{track}" and w["message"] == "segment_failed"
               for sid, segment, w in warnings)
    assert any(g["reason"].startswith("media_gap:") and f"track={track}" in g["reason"]
               for g in service.recorder.detail(item.id)["gaps"])
    assert all(token not in caplog.text for token in (lost[0], "private-fixture", "fixture-session", "fixture-csrf"))


@pytest.mark.parametrize("local", ["web"], indirect=True)
@pytest.mark.parametrize("status,key,message", [(200, "error_type", "checkpoint_required"),
                                                (400, "message", "challenge_required"),
                                                (401, "message", "challenge_required"),
                                                (403, "message", "checkpoint_required"),
                                                (404, None, "Not Found"),
                                                (403, "error_type", "challenge_required")])
def test_challenge_survives_status(local, monkeypatch, status, key, message):
    import httpx
    from aiograpi import Client

    from live_recorder_windows.instagram_trial import ReauthRequired

    service, viewer = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    for ref in viewer.credentials:
        service.web._write_secret(ref, service.web.secret_name(ref), "offline-only")
    prep.act(dict(revision=prep.revision, action="issue", account="host.a_b", viewer_id="123",
                  host_id="100", confirmed=True))
    calls = []

    async def login(client, verification_code):
        calls.append(verification_code)
        if len(calls) == 1:
            await client.private_request("launcher/sync/", data={"id": "fixture"}, login=True)
        client.private.set_cookies({"ds_user_id": "123", "sessionid": "fixture"})
        return {"logged_in": True}

    monkeypatch.setattr(Client, "bloks_caa_login", login)
    viewer._http = httpx.MockTransport(lambda _: httpx.Response(status, json={key: message}) if key
                                       else httpx.Response(status, content=message.encode()))
    result = prep.act(dict(revision=prep.revision, action="start"))
    assert result["state"] == prep.status()["state"] == "challenge"
    assert calls == [""]
    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_trial import Trial

    old = Trial(viewer.trial.path, viewer.generation)
    with pytest.raises(ReauthRequired):
        old.charge("api")
    with pytest.raises(ReauthRequired), old.sending(old.generation):
        pytest.fail("追加承認待ちの旧世代で送信")
    assert prep.act(dict(revision=result["revision"], action="reauth"))["state"] == "active"
    assert calls == ["", ""]
    assert viewer.generation != old.generation and prep.status()["deadline"] == result["deadline"]
    with pytest.raises(ExternalHeld):
        old.charge("fbns")
    with viewer.trial._db() as db:
        assert db.execute("SELECT api FROM instagram_trial").fetchone()[0] == 1


def test_shutdown_during_recheck(protocol, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    service, viewer, _, responses, _ = protocol
    responses["live/web_info/"] = responses["live/700/info/"]
    entered, resume, resolving, finished = Event(), Event(), Event(), Event()
    resolve = viewer.resolve

    def pending(*args, **kwargs):
        resolving.set()
        return resolve(*args, **kwargs)

    def capture(*args, recheck_live, **kwargs):
        entered.set()
        assert resume.wait(10)
        recheck_live()
        finished.set()

    monkeypatch.setattr("live_recorder_windows.instagram.run_capture", capture)
    service.recorder.start_instant(URL, "race-stop")
    assert entered.wait(10)
    item = next(iter(service.recorder.active.values()))
    with ThreadPoolExecutor(1) as pool:
        with viewer._lock:
            monkeypatch.setattr(viewer, "resolve", pending)
            resume.set()
            assert resolving.wait(5)
            task = pool.submit(service.recorder.shutdown)
            wait_for(lambda: viewer.blocked == "instagram_revoked", 5)
        assert task.result() == 0
    assert finished.is_set() and item.stop.end_reason == "shutdown"


@pytest.mark.parametrize("persistent", [True, False])
def test_shutdown_wire_failure(protocol, monkeypatch, persistent):
    from threading import Event

    from live_recorder_windows.instagram_trial import LedgerUnavailable
    from live_recorder_windows.recorder import Active
    from live_recorder_windows.runtime import exclusive

    service, viewer, *_ = protocol
    trial = viewer.trial
    calls = []
    other = Active("a" * 32, "tiktok", "fixture", "instant", datetime.now(UTC), Event())
    service.recorder.active[other.id] = other

    def unavailable():
        trial._permit[0] = 0
        raise LedgerUnavailable()

    with monkeypatch.context() as m:
        m.setattr(trial, "_wire" if persistent else "suspend", unavailable)
        m.setattr(service.monitor, "stop", lambda: calls.append("monitor"))
        m.setattr(service.subtitles, "stop", lambda timeout: calls.append("subtitles"))
        m.setattr(service.voices, "stop", lambda: calls.append("voices"))
        m.setattr(service.models, "shutdown", lambda: calls.append("models"))
        service._stop_workers()
    assert service.recorder.admission_closed and viewer.trial is None
    assert other.stop.is_set() and other.stop.end_reason == "shutdown"
    assert sorted(calls) == ["models", "monitor", "subtitles", "voices"]
    assert trial._permit[0] == 0
    with exclusive(trial.path.parent / "external.lock", create=True):
        pass


@pytest.mark.parametrize("budget", [None, 0.5, 5.0])
def test_shutdown_budget_includes_wire_wait(protocol, monkeypatch, budget):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from live_recorder_windows.instagram_trial import Trial
    from live_recorder_windows.recorder import Active
    from live_recorder_windows.runtime import exclusive

    service, viewer, *_ = protocol
    trial = viewer.trial
    child = Trial(trial.path, viewer.generation)
    other = Active("b" * 32, "twitcasting", "fixture", "instant", datetime.now(UTC), Event())
    service.recorder.active[other.id] = other
    signals = [Event() for _ in range(4)]
    monkeypatch.setattr(service.monitor, "stop", signals[0].set)
    monkeypatch.setattr(service.subtitles, "stop", lambda _: signals[1].set())
    monkeypatch.setattr(service.voices, "stop", signals[2].set)
    monkeypatch.setattr(service.models, "shutdown", signals[3].set)
    with ThreadPoolExecutor(1) as pool:
        with child._wire():
            start = time.monotonic()
            task = pool.submit(service._stop_workers, budget)
            # 送信排他の待機（最大5秒、短い予算ではその期限）より先に届くことを確かめる。
            limit = 0.35 if budget == 0.5 else 3
            assert other.stop.wait(limit) and other.stop.end_reason == "shutdown"
            assert service.recorder.admission_closed and not trial._permit[0]
            assert all(signal.wait(limit) for signal in signals)
            if budget:
                task.result(budget + 0.4)
                assert time.monotonic() - start < budget + 0.3
                assert viewer.trial is None
        task.result(3)
    assert viewer.trial is None
    with exclusive(trial.path.parent / "external.lock", create=True):
        pass


@pytest.mark.parametrize("kind", ["api", "fbns", "retry"])
def test_denial_during_parent_gate(protocol, monkeypatch, kind):
    from live_recorder_windows.external import ExternalHeld
    from live_recorder_windows.instagram_connection import _Frames
    from live_recorder_windows.instagram_trial import Trial

    _, viewer, calls, *_ = protocol
    viewer._account = "host.a_b"
    viewer.authenticating = True
    trial = viewer.trial
    child = Trial(trial.path, trial.generation)
    if kind == "retry":
        trial.detail("700", schedule=True)
        with trial._db() as db:
            db.execute("UPDATE instagram_detail SET due=0,due_mono=0")
        viewer._detail_retry[viewer._account] = "700", 0
        gate = viewer._charge(bid="700")
    else:
        gate = viewer._charge(kind)
    channel = _Frames(viewer.packets, lambda: gate)
    with monkeypatch.context() as m:
        m.setattr(viewer, "_check_operation", lambda: child.rate_limited(900))
        with pytest.raises(ExternalHeld):
            if kind == "fbns":
                channel.connect()
            else:
                import httpx

                req = httpx.Request("POST", "https://fixture.invalid/api/v1/push/register/")
                viewer._runner.run(viewer._dispatch(req, gate, False, None))
    assert not channel.connected and not calls
    with pytest.raises(ExternalHeld):
        trial.rotate()
    if kind == "retry":
        with trial._db() as db:
            assert db.execute("SELECT used FROM instagram_detail").fetchone()[0] == 0
        assert viewer._detail_retry[viewer._account] == ("700", 0)


@pytest.mark.parametrize("mode", ["instant", "monitor", "record"])
@pytest.mark.parametrize("resource", ["wire", "ledger"])
def test_stop_while_reservation_waits_for_wire(protocol, monkeypatch, mode, resource):
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing, contextmanager
    from threading import Event

    from live_recorder_windows.instagram_trial import Trial
    from live_recorder_windows.recorder import Active

    service, viewer, _, responses, _ = protocol
    trial = viewer.trial
    other = Active("b" * 32, "twitcasting", "fixture", "instant", datetime.now(UTC), Event())
    service.recorder.active[other.id] = other
    responses["live/web_info/"] = responses["live/700/info/"]
    host = create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.watch.following["host.a_b"] = True
    probe, live = viewer.resolve("host.a_b", expected_id="700")
    item = Active("a" * 32, "instagram", "host.a_b", "instant", datetime.now(UTC), Event(),
                  initial_broadcast=probe.broadcast)
    monkeypatch.setattr(viewer, "resolve", lambda *a, **kw: (probe, live))
    monkeypatch.setattr(viewer, "preflight", lambda *a: live)
    waiting = Event()
    wire = trial._wire

    @contextmanager
    def marked():
        waiting.set()
        with wire():
            yield

    def reserve():
        if mode == "instant":
            with pytest.raises(Rejected):
                service.recorder.start_instant(URL, "waiting-wire")
        elif mode == "monitor":
            service.monitor.check_streamer(host)
        else:
            viewer.record(service.recorder, item, 10)

    @contextmanager
    def busy():
        if resource == "wire":
            monkeypatch.setattr(trial, "_wire", marked)
            with Trial(trial.path, trial.generation)._wire():
                yield
            return
        connect = sqlite3.connect

        def traced(path, *args, **kwargs):
            db = connect(path, *args, **kwargs)
            if path == trial.path:
                db.set_trace_callback(lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None)
            return db

        with closing(connect(trial.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            monkeypatch.setattr(sqlite3, "connect", traced)
            yield

    with ThreadPoolExecutor(2) as pool:
        with busy():
            pending = pool.submit(reserve)
            assert waiting.wait(3)
            stopping = pool.submit(service._stop_workers, 0.5)
            assert other.stop.wait(0.3) and other.stop.end_reason == "shutdown"
        pending.result(3)
        stopping.result(3)
    assert list(service.recorder.active) == [other.id]
    assert not trial._permit[0] and viewer.trial is None
    with closing(sqlite3.connect(trial.path)) as db:
        assert db.execute("SELECT bid,dash FROM instagram_trial").fetchone() == (None, 0)


@pytest.mark.parametrize("outcome", ["finished", "deadline", "persist_failed"])
def test_shutdown_during_released_recording_health_write(protocol, monkeypatch, outcome):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import sqlalchemy as sa

    from live_recorder_windows.capture import ensure_broadcast
    from live_recorder_windows.database import app_state
    from live_recorder_windows.runtime import Busy, exclusive

    service, viewer, _, responses, _ = protocol
    manager, trial = service.recorder, viewer.trial
    responses["live/web_info/"] = responses["live/700/info/"]
    entered, release, joining = Event(), Event(), Event()
    workers = []

    def recorded(recorder, item, seconds):
        workers.append(item)
        now = item.started.isoformat()
        with service.engine.begin() as db:
            bid = ensure_broadcast(db, item.initial_broadcast).id
            db.execute(sessions.insert().values(id=item.id, broadcast_id=bid, started_at=now, ended_at=now,
                                                recording_state="held", comment_state="complete"))

    def failed(**kwargs):
        raise OSError("synthetic end persistence error")

    def hold_write(conn, cursor, statement, parameters, context, many):
        if context.isinsert and context.compiled.statement.table is app_state:
            entered.set()
            release.wait(10)

    monkeypatch.setattr(viewer, "record", recorded)
    if outcome == "persist_failed":
        monkeypatch.setattr(manager, "_write_end_locked", failed)
    sa.event.listen(service.engine, "before_cursor_execute", hold_write)
    try:
        manager.start_instant(URL, "health-write")
        assert entered.wait(5)
        item, = workers
        assert not manager.active and item.thread.is_alive()
        assert bool(manager._uncertain) == (outcome == "persist_failed")
        join = item.thread.join

        def observe(timeout=None):
            joining.set()
            join(timeout)

        monkeypatch.setattr(item.thread, "join", observe)
        with ThreadPoolExecutor(1) as pool:
            task = pool.submit(manager.shutdown, 3)
            try:
                assert joining.wait(1)
                assert not trial._permit[0] and not task.done()
                if outcome == "finished":
                    release.set()
                    assert task.result(2) == 0 and not item.thread.is_alive()
                else:
                    manager.begin_shutdown(time.monotonic() + 0.15)
                    assert task.result(1) == 1 and item.thread.is_alive()
                    with pytest.raises(Busy), exclusive(trial.path.parent / "external.lock", create=True):
                        pytest.fail("録画処理の回収前に試験排他を解放")
            finally:
                release.set()
    finally:
        release.set()
        for worker in workers:
            worker.thread.join(5)
        sa.event.remove(service.engine, "before_cursor_execute", hold_write)
    assert not item.thread.is_alive() and viewer.trial is None
    assert not item.stop.is_set() and not item.stopping
    with service.engine.connect() as db:
        assert db.scalar(sa.select(app_state.c.key).where(app_state.c.key.like("%instagram:comment")))


@pytest.mark.parametrize("shorten", [False, True])
def test_shutdown_releases_trial_while_waiting_for_flv_probe(protocol, tmp_path, monkeypatch, caplog, shorten):
    import io
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import httpx

    from live_recorder_windows.external import Budget, ExternalHeld
    from live_recorder_windows.flv_progress import FlvMonitor
    from live_recorder_windows.runtime import exclusive
    from live_recorder_windows.tiktok import MONITOR_SCOPE, probe_room
    from test_flv_progress import AAC, AVC, baseline, feed, tag

    service, viewer, *_ = protocol
    manager, trial = service.recorder, viewer.trial
    entered, release = threading.Event(), threading.Event()
    budget = Budget(tmp_path / "fixture.sqlite3")
    workers, probes = [], []

    def delayed(request):
        probes.append(threading.current_thread())
        entered.set()
        release.wait(10)
        return httpx.Response(429, headers={"Retry-After": "60"})

    def record(item, url):
        def check(cancel):
            with httpx.Client(transport=httpx.MockTransport(delayed)) as client:
                probe_room(client, budget, item.account, service.settings, expires=time.time() + 60,
                           stop=item.stop, cancel=cancel)
            return True

        monitor = FlvMonitor(io.BytesIO(), item.id, "attempt", 60, check)
        workers.append((item, monitor))
        feed(monitor, item.stop, 0, baseline())
        feed(monitor, item.stop, 20, b"".join(tag(500 + i * 1000, AAC) for i in range(1, 21)))
        if entered.wait(4):
            # 映像復帰で照合は不要になる。通信は応答待ちのまま録画本体を終了する。
            feed(monitor, item.stop, 21, tag(21500, AVC))

    monkeypatch.setattr(manager, "availability", lambda: (True, ""))
    monkeypatch.setattr(manager, "_run_tiktok", record)
    service.settings["monitoring"]["tiktok_min_gap_seconds"] = 0
    service.settings["runtime"]["recording_shutdown_timeout_seconds"] = 0.5
    with ThreadPoolExecutor(1) as pool:
        try:
            manager._reserve_instant("tiktok", "loop_user", "fixture", "flv")
            assert entered.wait(5)
            item, monitor = workers[0]
            item.thread.join(3)
            assert not item.thread.is_alive() and not manager.active
            assert monitor.cancel.is_set() and monitor.probe is None
            shutdown = pool.submit(service._stop_workers, 5)
            wait_for(lambda: viewer.trial is None, 3)
            assert not trial._permit[0]
            with exclusive(trial.path.parent / "external.lock", create=True):
                pass
            assert not shutdown.done()
            if shorten:
                service._worker_deadline = time.monotonic() + 0.15
                manager.begin_shutdown(service._worker_deadline)
            else:
                # 録画の猶予が過ぎても、管理期限までに戻れば正常終了できる。
                with pytest.raises(TimeoutError):
                    shutdown.result(0.6)
                release.set()
            shutdown.result(2)
            assert service._shutdown_incomplete is shorten
            assert ("flv-check" in caplog.text) is shorten
        finally:
            release.set()
            for item, monitor in workers:
                item.thread.join(3)
            for probe in probes:
                probe.join(3)
    assert len(probes) == 1 and not probes[0].is_alive()
    assert monitor.confirmed is None
    with pytest.raises(ExternalHeld) as held:
        budget.reserve(MONITOR_SCOPE, maximum=10, seconds=60, expires=time.time() + 60)
    assert held.value.budget_reason == "cooldown"


@pytest.mark.parametrize("platform", ["tiktok", "instagram"])
def test_unrelated_unreclaimed_worker_does_not_keep_trial(protocol, platform):
    from threading import Event
    from unittest.mock import Mock

    from live_recorder_windows.recorder import Active
    from live_recorder_windows.runtime import Busy, exclusive

    service, viewer, *_ = protocol
    trial = viewer.trial
    worker = Mock()
    worker.is_alive.return_value = True
    other = Active("b" * 32, platform, "fixture", "instant", datetime.now(UTC), Event(), thread=worker)
    service.recorder.active[other.id] = other
    assert service.recorder.shutdown(1) == 1
    assert not trial._permit[0]
    if platform == "instagram":
        assert viewer.trial is trial
        with pytest.raises(Busy), exclusive(trial.path.parent / "external.lock", create=True):
            pytest.fail("Instagram未回収のまま試験排他を解放")
        worker.is_alive.return_value = False
        assert service.recorder.shutdown(1) == 0
    assert other.stop.is_set() and viewer.trial is None
    with exclusive(trial.path.parent / "external.lock", create=True):
        pass


@pytest.mark.parametrize("local", ["web"], indirect=True)
@pytest.mark.parametrize("stage", ["before", "acquiring", "initializing", "publish", "interval", "login", "sdk"])
def test_shutdown_during_trial_acquire(local, monkeypatch, stage):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from live_recorder_windows.instagram_trial import Trial
    from live_recorder_windows.runtime import exclusive

    service, viewer = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    for ref in viewer.credentials:
        service.web._write_secret(ref, service.web.secret_name(ref), "offline-only")
    prep.act(dict(revision=prep.revision, action="issue", account="host.a_b", viewer_id="123",
                  host_id="100", confirmed=True))
    entered, resume = Event(), Event()
    acquired, logins, closed = [], [], []
    acquire, authenticate = Trial.acquire, viewer.authenticate
    active = Trial._active
    interval, close_http, close_runner = Trial.interval_remaining, viewer._http.aclose, viewer._runner.close

    def pause():
        entered.set()
        assert resume.wait(4)

    def paused(*args, **kwargs):
        if stage == "acquiring":
            pause()
        trial = acquire(*args, **kwargs)
        acquired.append(trial)
        if stage == "publish":
            pause()
        return trial

    def initializing(trial, *args, **kwargs):
        if stage == "initializing":
            acquired.append(trial)
            pause()
        return active(trial, *args, **kwargs)

    def auth(code):
        if stage == "login":
            pause()
        return authenticate(code)

    def remaining_time(trial, name):
        if stage == "interval":
            pause()
        return interval(trial, name)

    async def http():
        await close_http()
        closed.append("http")

    def runner():
        close_runner()
        closed.append("runner")

    async def login():
        logins.append(True)

    async def sdk(client, **kwargs):
        pause()
        return {"logged_in": False}

    monkeypatch.setattr(Trial, "acquire", paused)
    monkeypatch.setattr(Trial, "_active", initializing)
    monkeypatch.setattr(Trial, "interval_remaining", remaining_time)
    monkeypatch.setattr(viewer._http, "aclose", http)
    monkeypatch.setattr(viewer._runner, "close", runner)
    monkeypatch.setattr(viewer, "authenticate", auth)
    if stage == "sdk":
        from aiograpi import Client

        monkeypatch.setattr(Client, "bloks_caa_login", sdk)
    else:
        monkeypatch.setattr(viewer, "_login", login)
    if stage == "before":
        service.stopping = True
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(prep.act, dict(revision=prep.revision, action="start"))
        try:
            if stage != "before":
                assert entered.wait(3)
            remaining = service.recorder.shutdown(0.2)
            assert all(not lease._permit[0] for lease in acquired)
            if stage != "sdk":
                assert viewer.trial is None
        finally:
            resume.set()
        try:
            assert task.result(4)["state"] == "stopped"
        except Rejected as exc:
            assert exc.status in (409, 503)
    assert not logins and viewer.notifications.empty() and viewer._client is None
    assert closed == ["http", "runner"] and viewer._acquiring is None
    assert viewer.trial is None and all(not lease._permit[0] for lease in acquired)
    if stage == "before":
        assert not acquired
    if stage in ("acquiring", "initializing", "publish", "interval", "sdk"):
        assert remaining == 1
    else:
        assert remaining == 0
    for lease in acquired:
        for name in ("runtime.lock", "external.lock"):
            with exclusive(lease.path.parent / name, create=True):
                pass


@pytest.mark.parametrize("failed_thread", [None, "service-stop", "stop-recorder"])
def test_session_stop_keeps_event_loop_responsive(protocol, monkeypatch, failed_thread):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Thread

    from live_recorder_windows import server

    service, viewer, *_ = protocol
    trial = viewer.trial
    locked, release = Event(), Event()
    start = Thread.start

    def inject(thread):
        if thread.name == failed_thread:
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(Thread, "start", inject)
    service.settings["runtime"]["disable_scheduler"] = True
    monkeypatch.setattr(server, "install_session_stop_handler", lambda _: None)
    monkeypatch.setattr(service.models, "trigger_eager_on_startup", lambda: None)
    monkeypatch.setattr(service.subtitles, "start", lambda: None)
    monkeypatch.setattr(service.recorder, "start_ticker", lambda: None)

    def holding():
        with trial._wire():
            locked.set()
            assert release.wait(3)

    async def serve(uvicorn, sockets):
        service._session_stop.set()
        async with asyncio.timeout(6):
            while not service.monitor.stop_event.is_set():
                await asyncio.sleep(0.01)
            assert service.recorder.admission_closed and not trial._permit[0]
            assert not uvicorn.should_exit
            release.set()
            while not uvicorn.should_exit:
                await asyncio.sleep(0.01)
            assert uvicorn.force_exit and viewer.trial is None

    monkeypatch.setattr(server.uvicorn.Server, "serve", serve)
    with ThreadPoolExecutor(1) as pool:
        held = pool.submit(holding)
        try:
            assert locked.wait(3)
            asyncio.run(service.serve(None))
            assert service._shutdown_incomplete is (failed_thread is not None)
        finally:
            release.set()
        held.result()


@pytest.mark.parametrize("monitoring", [False, True])
@pytest.mark.parametrize("path", ["live/web_info/", "feed/user/100/story/"])
@pytest.mark.parametrize("remaining", [-1, 0, 30])
def test_follow_expires_in_send_gate(protocol, monkeypatch, monitoring, path, remaining):
    from contextlib import contextmanager

    _, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    viewer.watch.poll_seconds = 300
    viewer.watch.following[host] = True
    viewer._profile_due[host] = time.monotonic() + 30
    if path == "live/web_info/":
        responses[path] = responses["live/700/info/"]
    wire = viewer.trial._wire
    charge = viewer.trial.charge
    charged = False

    def mark(*args, **kwargs):
        nonlocal charged
        result = charge(*args, **kwargs)
        charged = len(calls) == int(path.startswith("feed/"))
        return result

    @contextmanager
    def delayed():
        with wire():
            # 計上済みで、該当要求の送信排他を取得した瞬間。
            if charged:
                viewer._profile_due[host] = time.monotonic() + remaining
            yield

    with monkeypatch.context() as m:
        m.setattr(viewer.trial, "charge", mark)
        m.setattr(viewer.trial, "_wire", delayed)
        probe, _ = viewer.resolve(host, monitoring=monitoring)
    if remaining > 0:
        assert ("GET", path) in calls
        return
    assert probe.reason == "instagram_follow_unknown"
    assert ("GET", path) not in calls and host not in viewer.watch.following
    assert not viewer.trial.interval_remaining("poll:100")
    viewer.resolve(host)
    assert viewer.trial.interval_remaining("poll:100") > 290
    assert viewer.resolve(host)[0].budget_wait


@pytest.mark.parametrize("source", ["socket", "uvicorn", "requested"])
def test_stop_source_closes_permit_before_web_drain(protocol, monkeypatch, source):
    import asyncio
    from types import SimpleNamespace

    from live_recorder_windows import server

    service, viewer, *_ = protocol
    trial = viewer.trial
    service.settings["runtime"].update(disable_scheduler=True, shutdown_timeout_seconds=2,
                                       force_stop_boundary_seconds=1)
    monkeypatch.setattr(server, "install_session_stop_handler", lambda _: None)
    monkeypatch.setattr(service.models, "trigger_eager_on_startup", lambda: None)
    monkeypatch.setattr(service.subtitles, "start", lambda: None)
    monkeypatch.setattr(service.recorder, "start_ticker", lambda: None)
    monkeypatch.setattr(service, "_stop_file_requested", lambda: source == "requested")

    async def serve(uvicorn, sockets):
        uvicorn.started = True
        if source == "uvicorn":
            uvicorn.should_exit = True
        async with asyncio.timeout(3):
            while not uvicorn.should_exit:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.15)
            assert service.recorder.admission_closed and not trial._permit[0]
            assert service.monitor.stop_event.is_set()
            assert uvicorn.config.timeout_graceful_shutdown < 2

    monkeypatch.setattr(server.uvicorn.Server, "serve", serve)
    asyncio.run(service.serve(SimpleNamespace(fileno=lambda: -1 if source == "socket" else 3)))
    assert viewer.trial is None


@pytest.mark.parametrize("fault", ["query", "terminate", "timeout", "failed", "query_running"])
def test_pending_capture_keeps_trial_until_tree_reaped(protocol, monkeypatch, fault, tmp_path):
    from threading import Event

    from live_recorder_windows.instagram_preparation import Preparation
    from live_recorder_windows.media import Job, capture_stream
    from live_recorder_windows.runtime import Busy, exclusive

    service, viewer, _, responses, _ = protocol
    trial = viewer.trial
    running = fault == "query_running"
    if running:
        fault = "query"
        prep = Preparation(service, viewer)
        prep._set("active")
        before = prep.revision
    responses["live/web_info/"] = responses["live/700/info/"]
    viewer.watch.following["host.a_b"] = True
    failed, resume = Event(), Event()
    checked_original = Event()
    target = tmp_path / "owned.part"
    attach = Job.attach

    def inject(job, process):
        attach(job, process)
        # 直接の子は先に終了。Jobの照会・終了・待機の失敗を回収完了と誤認させない。
        process.stdin.close()
        process.wait(timeout=5)
        api = job.api
        if fault in ("timeout", "failed"):
            # 列挙の直後に終了したメンバーの待機用ハンドルを再現する。
            monkeypatch.setattr(job, "_member_handles", lambda: [] if resume.is_set() else [int(process._handle)])
            close = api.CloseHandle
            monkeypatch.setattr(api, "CloseHandle", lambda h: 1 if h == int(process._handle) else close(h))
        method = {"query": "QueryInformationJobObject", "terminate": "TerminateJobObject"}.get(
            fault, "WaitForSingleObject")
        original = getattr(api, method)

        def unreliable(*args):
            if resume.is_set():
                if method == "WaitForSingleObject" and args[0] == int(process._handle):
                    checked_original.set()
                return original(*args)
            failed.set()
            return {"timeout": 258, "failed": 0xffffffff}.get(fault, 0)

        monkeypatch.setattr(api, method, unreliable)

    def capture(engine, settings, rec, expected, source, quality, duration, collect, stop, **kwargs):
        capture_stream(source, quality, target, settings["recording"]["streamlink"],
                       time.monotonic() - 1, stop, None, lambda _: None, platform="instagram")

    monkeypatch.setattr(Job, "attach", inject)
    monkeypatch.setattr("live_recorder_windows.instagram.run_capture", capture)
    try:
        service.recorder.start_instant(URL, "owned-tree")
        assert failed.wait(8)
        if running:
            wait_for(lambda: prep.status()["state"] == "reclaiming")
            assert not prep.status()["can_issue"] and prep.status()["revision"] != before
        else:
            service._stop_workers(0.4)
        assert not trial._permit[0]
        assert viewer.trial is trial and target.exists()
        for name in ("external.lock", "runtime.lock"):
            with pytest.raises(Busy), exclusive(trial.path.parent / name):
                pytest.fail("子の回収未確認で試験排他を解放")
    finally:
        resume.set()
    wait_for(lambda: viewer.trial is None, 5)
    if running:
        assert not service.stopping and not service.recorder.admission_closed
        assert prep.status()["state"] == "stopped" and not prep.status()["can_issue"]
    if fault in ("timeout", "failed"):
        assert checked_original.is_set()
    for name in ("external.lock", "runtime.lock"):
        with exclusive(trial.path.parent / name):
            pass


def test_late_monitor_return_closes_viewer_once(protocol, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    service, viewer, _, responses, _ = protocol
    viewer.watch.following["host.a_b"] = True
    entered, resume = Event(), Event()
    closed = []
    close = viewer._runner.close

    def reply():
        entered.set()
        assert resume.wait(5)
        return {"broadcast_status": "offline"}

    responses["live/web_info/"] = reply
    monkeypatch.setattr(viewer._runner, "close", lambda: (closed.append(1), close()))
    with ThreadPoolExecutor(1) as pool:
        monitor = pool.submit(viewer.resolve, "host.a_b", monitoring=True)
        try:
            assert entered.wait(8)
            service._stop_workers(0.3)
            assert viewer.trial and not viewer.trial._permit[0]
        finally:
            resume.set()
        monitor.result(5)
    wait_for(lambda: viewer.trial is None, 3)
    assert closed == [1] and viewer._client is None


def test_uvicorn_drain_uses_remaining_deadline(protocol, monkeypatch):
    import asyncio

    from live_recorder_windows import server

    service, viewer, *_ = protocol
    trial = viewer.trial
    service.settings["runtime"].update(disable_scheduler=True, shutdown_timeout_seconds=10,
                                       force_stop_boundary_seconds=0.5)
    monkeypatch.setattr(server, "install_session_stop_handler", lambda _: None)
    monkeypatch.setattr(service.models, "trigger_eager_on_startup", lambda: None)
    monkeypatch.setattr(service.subtitles, "start", lambda: None)
    monkeypatch.setattr(service.recorder, "start_ticker", lambda: None)

    async def serve(uvicorn, sockets):
        # Uvicorn自身が終了を開始。固定版の接続排出処理に完了しない要求を残す。
        uvicorn.servers = []
        uvicorn.config.load()
        uvicorn.lifespan = uvicorn.config.lifespan_class(uvicorn.config)
        task = asyncio.create_task(asyncio.Event().wait())
        uvicorn.server_state.tasks.add(task)
        start = time.monotonic()
        try:
            async with asyncio.timeout(2):
                await uvicorn.shutdown()
            await asyncio.sleep(0)
            assert service.recorder.admission_closed and not trial._permit[0]
            assert task.cancelled() and time.monotonic() - start < 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    monkeypatch.setattr(server.uvicorn.Server, "serve", serve)
    asyncio.run(service.serve(None))
    assert viewer.trial is None


@pytest.mark.parametrize("after", [1, 2])
def test_notice_post_response_contention(protocol, monkeypatch, after):
    from live_recorder_windows.instagram_trial import LedgerUnavailable

    _, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    viewer.watch.following[host] = True
    for bid in ("700", "701"):
        viewer._push({"c": "live_broadcast", "ig": f"?id={bid}&reel_id=100"})
    viewer.notifications.get_nowait()
    path = "live/700/info/"
    responses[path].pop("dash_abr_playback_url")
    check = viewer.trial.check
    checks = 0

    def busy(*args, **kwargs):
        nonlocal checks
        if calls:
            checks += 1
            if checks == after:
                raise LedgerUnavailable("busy")
        return check(*args, **kwargs)

    monkeypatch.setattr(viewer.trial, "check", busy)
    monkeypatch.setattr("live_recorder_windows.instagram_trial.DETAIL_DELAY", 0.25)
    assert viewer.resolve(host, monitoring=True)[0].reason == "instagram_detail_pending"
    assert checks >= after and viewer.notifications.empty()
    assert viewer.watch.pending[host][0] == "701" and viewer._detail_retry[host][0] == "700"
    wait_for(lambda: time.monotonic() >= viewer._detail_retry[host][1], 2)
    responses[path] = {"id": 700, "broadcast_status": "ended"}
    assert viewer.resolve(host, monitoring=True)[0].state == "OFFLINE"
    assert viewer.notifications.get_nowait() == ("push", host)
    assert calls == [("GET", path)] * 2 and viewer.trial.detail("700", consume=False) == "finished"


@pytest.fixture(scope="module")
def checked_tools():
    # 通知の引き継ぎだけを計時する。実行ファイル3回の検査はあらかじめ済ませる。
    return MediaTools.resolve()


@pytest.fixture
def admission_tools(checked_tools):
    return checked_tools


@pytest.mark.parametrize("change", [
    pytest.param("ledger", marks=pytest.mark.serial), "late", "empty", "recovery",
    "recording", "monitor", "enable_auto", "unfollowed", "off", "cancel", "expired", "generation", "denied",
    "shutdown", "halt", "host",
])
def test_watch_during_unconfirmed_stop(protocol, monkeypatch, admission_tools, change):
    """録画開始後の終了未確認。コメント回収中に監視開始を処理し、追加の通知なしで照合する。"""
    import sqlite3
    from contextlib import closing
    from threading import Event

    from fastapi.testclient import TestClient

    from live_recorder_windows import capture
    from live_recorder_windows.media import _DASH_EXITS

    service, viewer, calls, responses, _ = protocol
    recorder, monitor = service.recorder, service.monitor
    host, path = "host.a_b", "live/700/info/"
    auto = change in {"recovery", "recording", "monitor"}
    if change == "unfollowed":
        # 関係不明時に単発が消費する個別確認枠を監視でも守る。
        viewer.watch.poll_seconds = 300
        responses["users/100/info/"]["user"]["friendship_status"]["following"] = False
    row = create_streamer(service.engine, platform="instagram", identifier=URL,
                          monitoring_enabled=auto, recording_enabled=auto)
    responses["live/web_info/"] = responses[path]
    stopped, release = Event(), Event()
    record = capture.record
    codes = []

    def interrupt(engine, settings, source, *args, **kwargs):
        if change == "ledger":
            # 専用台帳だけを競合させ、実際のDASH子の初回照合で送信前に停止させる。
            with closing(sqlite3.connect(viewer.trial.path)) as lock:
                lock.execute("BEGIN IMMEDIATE")
                record(engine, settings, source, *args, **kwargs)
            codes.append(kwargs["diagnostics_out"]["return_code"])
        else:
            codes.append(47)
            source.deny(_DASH_EXITS[47])
        stopped.set()

    def collect(*args):
        release.wait(20)
        return "complete"

    monkeypatch.setattr(MediaTools, "resolve", lambda _: admission_tools)
    monkeypatch.setattr(capture, "record", interrupt)
    monkeypatch.setattr(viewer, "collect", collect)
    origin = "http://127.0.0.1:" + str(service.settings["server"]["web_port"])
    headers = {"X-CSRF-Token": service.csrf, "Origin": origin}
    url = f"/api/v1/streamers/{row['id']}"
    with TestClient(service.app, base_url=origin, headers=headers) as client:
        try:
            if auto:
                viewer.watch.following[host] = True
                monitor.instagram_event("connected")
            else:
                recorder.start_instant(URL, "ledger-stop")
            assert stopped.wait(15), (calls, list(recorder.failures))
            old = next(iter(recorder.active.values()))
            assert codes == [47] and old.stopping and old.broadcast_id is not None
            assert old.end_reason == "ended_unconfirmed" and viewer.trial.check() == "700"
            assert host not in monitor._instagram_due
            calls.clear()
            if change == "recovery":
                viewer.watch.disconnected = True
                viewer.notifications.put(("connected", None))
            elif auto:
                key = "recording_enabled" if change == "recording" else "monitoring_enabled"
                for enabled in (False, True):
                    assert client.patch(url, json={key: enabled}).is_success
            elif change != "empty":
                body = {"monitoring_enabled": True, "recording_enabled": change == "enable_auto"}
                assert client.patch(url, json=body).is_success
            if change not in {"late", "empty"}:
                for _ in range(viewer.notifications.qsize()):
                    monitor.instagram_event(*viewer.notifications.get_nowait())
                assert viewer.current_change(host).deferred
                if change == "ledger":
                    monitor._pump_instagram(viewer.pump)
            assert not calls
        finally:
            release.set()
        old.thread.join(5)
        assert not old.thread.is_alive() and not recorder.active
        with service.engine.connect() as db:
            session = db.execute(sessions.select()).one()
            assert session.ended_at and session.ended_unconfirmed and session.end_reason == "ended_unconfirmed"
            assert db.execute(broadcasts.select()).one().auto_suppressed_reason == "ended_unconfirmed"
        if change == "empty":
            assert viewer.notifications.empty()
            return
        if change == "off":
            assert client.patch(url, json={"monitoring_enabled": False}).is_success
        elif change == "cancel":
            viewer.suspend()
        elif change == "expired":
            viewer.expires = time.time() - 1
        elif change == "generation":
            viewer.trial.rotate()
        elif change == "denied":
            viewer.denied.add(host)
        elif change == "shutdown":
            recorder.close_admission()
        elif change == "halt":
            viewer.trial.stop()
        elif change == "host":
            viewer.hosts[host] = "200"
        received_at = time.monotonic()
        monitor.instagram_event(*viewer.notifications.get_nowait())
        expected = []
        if change in {"ledger", "late", "enable_auto", "unfollowed"}:
            expected.append(("GET", "users/100/info/"))
        if (expected and change != "unfollowed") or auto:
            expected.append(("GET", path))
        assert calls == expected and viewer.notifications.empty() and not recorder.active
        if change == "ledger":
            enqueue_fbns(viewer)
            monitor._pump_instagram(viewer.pump)
            assert viewer._push_account == host and calls.count(("GET", path)) == 1
        if change == "unfollowed":
            assert viewer.trial.interval_remaining("poll:100") > 0
            assert monitor._instagram_due[host] >= received_at + viewer.watch.poll_seconds


@pytest.mark.parametrize("change", [
    "monitor", "recording", "monitor_only", "late", "recording_late", "rename", "failure", "recovery", "reactivate",
    "profile", "profile_generation",
    "off", "archive", "cancel", "expired", "denied", "generation", "shutdown", "host", "manual", "instant",
])
def test_watch_restart_during_preflight(protocol, monkeypatch, admission_tools, change):
    """FBNS接続を保ったまま旧録画の停止と新しい監視開始を重ねる。"""
    from threading import Event

    from fastapi.testclient import TestClient

    service, viewer, calls, responses, _ = protocol
    monitor = service.monitor
    host, path = "host.a_b", "live/700/info/"
    row = create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.watch.following[host] = True
    enqueue_fbns(viewer, early_push=True)
    monitor._pump_instagram(viewer.pump)
    assert viewer._push_account == host
    calls.clear()
    waiting, release, finish = Event(), Event(), Event()
    captured = []

    def tools(_):
        waiting.set()
        release.wait(10)
        if change == "failure" and not captured and len(calls) == 2:
            raise ValueError("synthetic tool error")
        return admission_tools

    def capture(*args, **kwargs):
        captured.append((args[3].external_id, kwargs["mode"]))
        finish.wait(8)

    def drain():
        # 実際に発行された通知だけを、監視ループと同じ順序で処理する。
        deadline = time.monotonic() + 10
        while not viewer.notifications.empty():
            assert time.monotonic() < deadline
            monitor.instagram_event(*viewer.notifications.get_nowait())
            monitor._pump_instagram(viewer.pump)

    monkeypatch.setattr(MediaTools, "resolve", tools)
    monkeypatch.setattr("live_recorder_windows.instagram.run_capture", capture)
    origin = "http://127.0.0.1:" + str(service.settings["server"]["web_port"])
    headers = {"X-CSRF-Token": service.csrf, "Origin": origin}
    url = f"/api/v1/streamers/{row['id']}"
    try:
        monitor.instagram_event(*viewer.notifications.get_nowait())
        assert waiting.wait(6), calls
        old = next(iter(service.recorder.active.values()))
        assert calls == [("GET", path)] * 2 and host not in monitor._instagram_due
        responses["live/web_info/"] = responses[path]
        key = "recording_enabled" if change.startswith("recording") else "monitoring_enabled"
        with TestClient(service.app, base_url=origin, headers=headers) as client:
            if change == "recovery":
                result = client.patch(url, json={"display_name": "通知復旧時"})
                viewer.notifications.put(("connected", None))
            elif change == "reactivate":
                assert client.delete(url).is_success
                result = client.post("/api/v1/streamers", json=dict(
                    platform="instagram", identifier=URL, monitoring_enabled=True, recording_enabled=True))
            else:
                assert client.patch(url, json={key: False}).is_success
                body = {key: True}
                if change == "monitor_only":
                    body["recording_enabled"] = False
                result = client.patch(url, json=body)
            assert result.is_success and "_watch_started" not in result.json()
            if change == "rename":
                assert client.patch(url, json={"display_name": "復帰後"}).is_success
        assert old.stopping == (change != "recovery") and not viewer.notifications.empty()
        if not change.endswith("late"):
            drain()
        assert viewer._push_account == host and len(calls) == 2 and not captured
        if change == "manual":
            service.recorder.stop(old.id)
        if change == "instant":
            with pytest.raises(Rejected):
                service.recorder.start_instant(URL, "competing")
        if change.startswith("profile"):
            viewer._profile_due[host] = 0
        release.set()
        old.thread.join(4)
        assert not old.thread.is_alive()
        # 解放通知がキューに入った直後、監視が受け取る前に状態を変える。
        if change in {"off", "archive"}:
            with TestClient(service.app, base_url=origin, headers=headers) as client:
                if change == "archive":
                    assert client.delete(url).is_success
                else:
                    assert client.patch(url, json={"monitoring_enabled": False}).is_success
        elif change == "cancel":
            viewer.suspend()
        elif change == "expired":
            viewer.expires = time.time() - 1
        elif change == "denied":
            viewer.denied.add(host)
        elif change in {"generation", "profile_generation"}:
            viewer.trial.rotate()
        elif change == "shutdown":
            service.recorder.close_admission()
        elif change == "host":
            viewer.hosts[host] = "200"
        elif change == "instant":
            service.recorder.start_instant(URL, "manual-first")
        if change in {"off", "archive", "cancel", "expired", "denied", "generation", "profile_generation", "shutdown", "host"}:
            monitor.instagram_event(*viewer.notifications.get_nowait())
            assert not captured and not service.recorder.active and len(calls) == 2
            return
        drain()
        expected = [("GET", path)] * 2
        if change == "profile":
            expected.append(("GET", "users/100/info/"))
        expected.append(("GET", "live/web_info/"))
        if change not in {"monitor_only", "manual"}:
            wait_for(lambda: bool(captured), 5)
            assert captured == [("700", "instant" if change == "instant" else "auto")]
            assert old.id not in service.recorder.active
            expected.append(("GET", path))
        else:
            assert not captured and not service.recorder.active
        assert calls == expected
    finally:
        release.set()
        finish.set()


@pytest.mark.parametrize("change", ["rename", "queued", "recording_off", "manual", "late", "unsaved", "failed", "toggle"])
def test_preflight_handoff(protocol, monkeypatch, admission_tools, change):
    """旧予約の待機中に変更・通知を監視が処理し終える。解放後は追加の刺激なしで再開。"""
    from threading import Event

    import httpx
    from fastapi.testclient import TestClient

    from live_recorder_windows.instagram_trial import LedgerUnavailable

    service, viewer, calls, responses, _ = protocol
    host, path = "host.a_b", "live/700/info/"
    row = create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.watch.following[host] = True
    viewer._next_connect = float("inf")
    monitor = service.monitor
    waiting, release, changed, pushed, finish = (Event() for _ in range(5))
    captured, sent = [], []
    live = responses[path]
    dispatch = monitor.instagram_event

    def observe(event, account=None):
        if event == "changed" and change == "late":
            changed.set()
            finish.wait(8)
        dispatch(event, account)
        if event == "changed":
            changed.set()
        if event == "push" and waiting.is_set():
            pushed.set()

    def hold(seconds):
        waiting.set()
        release.wait(10)
        if change == "failed":
            raise ValueError("synthetic preflight failure")
        return False

    def detail():
        sent.append((time.time(), time.monotonic()))
        if len(calls) == 2:
            item = next(iter(service.recorder.active.values()))
            monkeypatch.setattr(item.stop, "wait", hold)
            if change == "queued":
                return httpx.Response(503)
            return {**live, "dash_abr_playback_url": ""}
        if len(calls) == 3 and change == "queued":
            return {"id": 700, "broadcast_status": "ended"}
        return live

    def capture(*args, **kwargs):
        captured.append((args[3].external_id, kwargs["mode"]))
        finish.wait(8)

    def notify(bid):
        viewer._push({"c": "live_broadcast", "ig": f"?id={bid}&reel_id=100"})

    responses[path] = detail
    if change == "unsaved":
        schedule = viewer.trial.schedule_detail

        def contend(*args, **kwargs):
            if not release.is_set():
                raise LedgerUnavailable("busy")
            return schedule(*args, **kwargs)

        monkeypatch.setattr(viewer.trial, "schedule_detail", contend)
    monkeypatch.setattr("live_recorder_windows.instagram_trial.DETAIL_DELAY", 1.5)
    monkeypatch.setattr(monitor, "instagram_event", observe)
    monkeypatch.setattr(MediaTools, "resolve", lambda _: admission_tools)
    monkeypatch.setattr("live_recorder_windows.instagram.run_capture", capture)
    origin = "http://127.0.0.1:" + str(service.settings["server"]["web_port"])
    headers = {"X-CSRF-Token": service.csrf, "Origin": origin}
    try:
        notify(700)
        monitor.start()
        assert waiting.wait(6), calls
        item = next(iter(service.recorder.active.values()))
        if change == "unsaved":
            deadlines = viewer._unsaved_detail
        else:
            with viewer.trial._db() as db:
                deadlines = tuple(db.execute("SELECT due,due_mono FROM instagram_detail WHERE used=0").fetchone())
        if change == "toggle":
            pushed.clear()
            notify(701)
            assert pushed.wait(3)
            responses["live/web_info/"] = responses["live/702/info/"] = {**live, "id": 702}
            viewer._manifests["702", live["dash_abr_playback_url"]] = 1
            with TestClient(service.app, base_url=origin, headers=headers) as client:
                for enabled in (False, True):
                    assert client.patch(f"/api/v1/streamers/{row['id']}", json={"monitoring_enabled": enabled}).is_success
            assert changed.wait(3)
        elif change == "manual":
            service.recorder.stop(item.id)
        elif change != "failed":
            with TestClient(service.app, base_url=origin) as client:
                body = {"recording_enabled": False} if change == "recording_off" else {"display_name": "新しい表示名"}
                assert client.patch(f"/api/v1/streamers/{row['id']}", headers=headers, json=body).is_success
            assert changed.wait(3)
        expected = [("GET", path)] * 3
        if change in {"queued", "manual"}:
            pushed.clear()
            notify(700)
            for bid in (701, 701, 702):
                responses[f"live/{bid}/info/"] = {"id": bid, "broadcast_status": "ended"}
                notify(bid)
            assert pushed.wait(3) and viewer.watch.pending[host] == ["701", "702"]
            expected.extend([("GET", "live/701/info/"), ("GET", "live/702/info/")])
            if change == "queued":
                responses["live/702/info/"] = {**live, "id": 702}
                viewer._manifests["702", live["dash_abr_playback_url"]] = 1
                expected.append(("GET", "live/702/info/"))
            wait_for(lambda: time.monotonic() >= deadlines[1], 3)
        assert len(calls) == 2 and host not in monitor._instagram_due
        release.set()
        if change == "toggle":
            wait_for(lambda: bool(captured), 6)
            assert captured == [("702", "auto")]
            assert calls == [("GET", path)] * 2 + [("GET", "live/web_info/"), ("GET", "live/702/info/")]
            assert not viewer.watch.pending and not viewer._detail_retry
            with viewer.trial._db() as db:
                assert not db.execute("SELECT 1 FROM instagram_detail WHERE bid='700'").fetchone()
            return
        if change == "late":
            item.thread.join(3)
            assert not item.thread.is_alive()
            finish.set()
        if change not in {"recording_off", "manual"}:
            wait_for(lambda: bool(captured), 8)
            recorded = "702" if change == "queued" else "700"
            assert captured == [(recorded, "auto")] and viewer.trial.check() == recorded
        else:
            wait_for(lambda: len(calls) >= len(expected) and not viewer.watch.pending.get(host), 8)
            with viewer.admission:
                assert viewer.trial.check() is None
            assert not captured and not service.recorder.active
        assert calls == expected
        assert sent[2][0] >= deadlines[0] and sent[2][1] >= deadlines[1]
        with viewer.trial._db() as db:
            # 702の固定後は700に対する試験APIの照会自体が拒否される。
            rows = db.execute("SELECT bid,due,due_mono,used FROM instagram_detail").fetchall()
            assert [tuple(row) for row in rows] == [("700", *deadlines, 1)]
    finally:
        release.set()
        finish.set()


@pytest.mark.parametrize("change", [
    "initial", "used", "empty", "cancel", "generation", "expired", "denied", "shutdown", "host",
    "off", "toggle", "archive", "unknown", "unfollow",
])
def test_released_notice(protocol, monkeypatch, admission_tools, change):
    """配信固定直前まで進んだ旧予約は再利用しない。解放通知を受け取る時点でも再判定する。"""
    from threading import Event

    from fastapi.testclient import TestClient

    service, viewer, calls, responses, _ = protocol
    host, path = "host.a_b", "live/700/info/"
    monitor, trial = service.monitor, viewer.trial
    row = create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.watch.following[host] = True
    viewer._next_connect = float("inf")
    viewer._push({"c": "live_broadcast", "ig": "?id=700&reel_id=100"})
    event = viewer.notifications.get_nowait()
    if change == "used":
        monkeypatch.setattr("live_recorder_windows.instagram_trial.DETAIL_DELAY", 0.05)
        live = responses[path]
        responses[path] = {**live, "dash_abr_playback_url": ""}
        monitor.instagram_event(*event)
        responses[path] = live
        wait_for(lambda: time.monotonic() >= monitor._instagram_due[host], 2)
        event = ("timer", host)

    entered, release = Event(), Event()
    record = trial.record

    def pause(*args, **kwargs):
        entered.set()
        release.wait(6)
        return record(*args, **kwargs)

    monkeypatch.setattr(trial, "record", pause)
    monkeypatch.setattr(MediaTools, "resolve", lambda _: admission_tools)
    monitor.instagram_event(*event)
    try:
        assert entered.wait(5)
        item = next(iter(service.recorder.active.values()))
        update_streamer(service.engine, row["id"], display_name="変更")
        monitor.instagram_event("changed", host)
        if change != "empty":
            responses["live/701/info/"] = {"id": 701, "broadcast_status": "ended"}
            viewer._push({"c": "live_broadcast", "ig": "?id=701&reel_id=100"})
            monitor.instagram_event(*viewer.notifications.get_nowait())
    finally:
        release.set()
    item.thread.join(4)
    assert not item.thread.is_alive() and not service.recorder.active and trial.check() is None
    assert calls == [("GET", path)] * 2
    assert trial.detail("700", consume=False) == ("finished" if change == "used" else "initial")
    if change == "empty":
        assert viewer.notifications.empty()
        return
    event = viewer.notifications.get_nowait()
    assert event[0] == "released"
    if change in {"off", "toggle", "archive"}:
        origin = "http://127.0.0.1:" + str(service.settings["server"]["web_port"])
        headers = {"X-CSRF-Token": service.csrf, "Origin": origin}
        url = f"/api/v1/streamers/{row['id']}"
        with TestClient(service.app, base_url=origin, headers=headers) as client:
            if change == "archive":
                assert client.delete(url).is_success
                assert create_streamer(service.engine, platform="instagram", identifier=URL)["reactivated"]
            else:
                assert client.patch(url, json={"monitoring_enabled": False}).is_success
                if change == "toggle":
                    assert client.patch(url, json={"monitoring_enabled": True}).is_success
    elif change == "generation":
        trial.rotate()
    elif change == "expired":
        viewer.expires = time.time() - 1
    elif change == "denied":
        viewer.denied.add(host)
    elif change == "shutdown":
        service.recorder.close_admission()
    elif change == "cancel":
        viewer.suspend()
    elif change == "host":
        viewer.hosts[host] = "200"
    elif change == "unknown":
        viewer.watch.following.pop(host)
        viewer._profile_due[host] = time.monotonic() + 30
    elif change == "unfollow":
        responses["users/100/info/"]["user"]["friendship_status"]["following"] = False
        viewer.refresh_relationship(host)
    monitor.instagram_event(*event)
    if change == "unknown":
        assert viewer.watch.pending[host] == ["701"] and len(calls) == 2
        viewer._profile_due[host] = 0
        monitor._pump_instagram(viewer.pump)
        monitor.instagram_event(*viewer.notifications.get_nowait())
    if change in {"off", "toggle", "archive"}:
        monitor._pump_instagram(viewer.pump)
        assert not viewer.watch.pending
    if change in {"initial", "used", "unknown"}:
        assert not viewer.watch.pending and calls.count(("GET", "live/701/info/")) == 1
        monitor.instagram_event(*event)
    assert not service.recorder.active
    expected = [("GET", path)] * 2
    if change in {"unknown", "unfollow"}:
        expected.append(("GET", "users/100/info/"))
    if change in {"initial", "used", "unknown"}:
        expected.append(("GET", "live/701/info/"))
    assert calls == expected


@pytest.mark.parametrize(("stage", "retry"), [
    ("admit", False), ("preflight", False), ("observe", False), ("record", False),
    ("response", True), ("result", True), ("admit", True), ("preflight", True), ("record", True),
])
@pytest.mark.parametrize("following", [False, True])
def test_live_notice_until_record(protocol, monkeypatch, stage, retry, following, admission_tools):
    from threading import Event

    from live_recorder_windows.instagram_trial import LedgerUnavailable

    service, viewer, calls, responses, _ = protocol
    host, path = "host.a_b", "live/700/info/"
    create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.watch.following[host] = True
    for bid in (("700", "701") if following else ("700",)):
        viewer._push({"c": "live_broadcast", "ig": f"?id={bid}&reel_id=100"})
    monitor, trial = service.monitor, viewer.trial
    if retry:
        monkeypatch.setattr("live_recorder_windows.instagram_trial.DETAIL_DELAY", 0.05)
        live = responses[path]
        responses[path] = {**live, "dash_abr_playback_url": ""}
        monitor.instagram_event(*viewer.notifications.get_nowait())
        responses[path] = live
        wait_for(lambda: time.monotonic() >= monitor._instagram_due[host], 2)

    entered, release = Event(), Event()
    captured = []

    def capture(*args, **kwargs):
        captured.append((args[3].external_id, kwargs["mode"]))
        entered.set()
        release.wait(5)

    monkeypatch.setattr(MediaTools, "resolve", lambda _: admission_tools)
    monkeypatch.setattr("live_recorder_windows.instagram.run_capture", capture)
    busy = []
    target = "record" if stage == "record" else "check"
    original = getattr(trial, target)
    checks = 0

    def contend(*args, **kwargs):
        nonlocal checks
        if stage in {"response", "result"}:
            ready = len(calls) == 2
        elif stage == "admit":
            ready = viewer._depth == 0
        else:
            ready = bool(service.recorder.active)
        if ready:
            checks += 1
            if checks == (2 if stage in {"observe", "result"} else 1):
                busy.append(len(calls))
                raise LedgerUnavailable("busy")
        return original(*args, **kwargs)

    monkeypatch.setattr(trial, target, contend)
    try:
        monitor.instagram_event(*(("timer", host) if retry else viewer.notifications.get_nowait()))
        if stage == "admit":
            assert not service.recorder.active and host in monitor._instagram_due
            if following:
                viewer.watch.following.pop(host)
                monitor.instagram_event("relationship", host)
                assert not service.recorder.active and len(calls) == (2 if retry else 1)
                viewer.watch.following[host] = True
            wait_for(lambda: time.monotonic() >= monitor._instagram_due[host], 2)
            monitor.instagram_event("timer", host)
        assert entered.wait(4), (busy, calls, service.recorder.auto_hold("instagram", host), list(service.recorder.failures))
        if following:
            monitor.instagram_event(*viewer.notifications.get_nowait())
            assert viewer.watch.pending[host] == ["701"]
        assert busy and captured == [("700", "auto")]
        assert calls == [("GET", path)] * 2
        assert trial.check() == "700"
        assert trial.detail("700", consume=False) == ("finished" if retry else "initial")
    finally:
        release.set()


@pytest.mark.parametrize("stage, retry, queued, change", [
    (stage, retry, queued, change)
    for stage in ("admit", "preflight", "record")
    for retry, queued, change in ((True, True, None), (True, False, None), (False, True, None),
                                  (True, True, "unfollow"), (True, False, "rename"), (True, False, "cancel"))
] + [("send", False, True, None), ("commit", True, True, None)])
def test_live_profile_boundary(protocol, monkeypatch, admission_tools, stage, retry, queued, change):
    """予約の前後で台帳待ちが関係の期限をまたぐ。再照合成功後は詳細を再送できない。"""
    from threading import Event

    from live_recorder_windows.instagram_trial import LedgerUnavailable

    service, viewer, calls, responses, _ = protocol
    monitor, trial = service.monitor, viewer.trial
    host, path = "host.a_b", "live/700/info/"
    row = create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.watch.following[host] = True
    viewer._profile_due[host] = time.monotonic() + 30
    viewer._next_connect = float("inf")  # ここでは通知登録を行わず、関係の更新だけを進める。
    for bid in (("700", "701", "700") if queued else ("700",)):
        viewer._push({"c": "live_broadcast", "ig": f"?id={bid}&reel_id=100"})
    event = viewer.notifications.get_nowait()
    if retry:
        monkeypatch.setattr("live_recorder_windows.instagram_trial.DETAIL_DELAY", 0.05)
        live = responses[path]
        responses[path] = {**live, "dash_abr_playback_url": ""}
        monitor.instagram_event(*event)
        responses[path] = live
        wait_for(lambda: time.monotonic() >= monitor._instagram_due[host], 2)
        event = ("timer", host)

    expired, entered, release = Event(), Event(), Event()
    captured = []
    method = {"record": "record", "send": "confirm_admission", "commit": "confirm_admission"}.get(stage, "check")
    original = getattr(trial, method)

    def cross_deadline(*args, **kwargs):
        ready = viewer._depth == 0 if stage == "admit" else bool(service.recorder.active)
        if ready and not expired.is_set():
            viewer._profile_due[host] = time.monotonic()
            expired.set()
            if stage == "admit":
                raise LedgerUnavailable("busy")
        return original(*args, **kwargs)

    def capture(*args, **kwargs):
        captured.append((args[3].external_id, kwargs["mode"]))
        entered.set()
        release.wait(8)

    monkeypatch.setattr(MediaTools, "resolve", lambda _: admission_tools)
    monkeypatch.setattr("live_recorder_windows.instagram.run_capture", capture)
    monkeypatch.setattr(trial, method, cross_deadline)
    try:
        monitor.instagram_event(*event)
        assert expired.wait(4)
        with monkeypatch.context() as busy:
            def unavailable(name):
                raise LedgerUnavailable("busy")

            busy.setattr(trial, "interval_remaining", unavailable)
            monitor._pump_instagram(viewer.pump)
        assert host not in viewer.watch.following
        monitor.instagram_event("relationship", host)
        with pytest.raises(Rejected):
            service.recorder.start_instant(URL, "competing-notice")
        assert not entered.wait(0.15) and trial.check() is None
        assert calls == [("GET", path)] * (2 if retry or stage == "record" else 1)
        assert bool(service.recorder.active) == (stage != "admit")
        if change:
            if change == "unfollow":
                responses["users/100/info/"]["user"]["friendship_status"]["following"] = False
                monitor._pump_instagram(viewer.pump)
                assert viewer.watch.following[host] is False and not viewer.watch.pending
            elif change == "rename":
                update_streamer(service.engine, row["id"], display_name="変更")
            else:
                viewer.suspend()
            monitor.instagram_event("relationship", host)
            wait_for(lambda: not service.recorder.active, 4)
            assert not captured and viewer._retry_live is None
            assert not viewer.pending_starts
            if change == "unfollow":
                # 古い予約の終了と関係変更通知が重なっても、未フォローの監視へ移る。
                if host in monitor._instagram_due:
                    monitor._instagram_due[host] = 0
                    monitor.instagram_event("timer", host)
                while not viewer.notifications.empty():
                    monitor.instagram_event(*viewer.notifications.get_nowait())
                assert calls.count(("GET", "live/web_info/")) == 1 and host in monitor._instagram_due
            assert calls.count(("GET", path)) == 2
            with trial._db() as db:
                assert db.execute("SELECT bid FROM instagram_trial").fetchone()[0] is None
                assert db.execute("SELECT used FROM instagram_detail WHERE bid='700'").fetchone()[0] == 1
            return
        monitor._pump_instagram(viewer.pump)
        assert viewer.watch.following[host] is True
        monitor.instagram_event("relationship", host)
        assert entered.wait(4), (calls, list(service.recorder.failures))
        with pytest.raises(Rejected):
            service.recorder.start_instant(URL, "same-notice")
        assert captured == [("700", "auto")] and trial.check() == "700"
        assert calls.count(("GET", "users/100/info/")) == 1
        assert calls.count(("GET", path)) == 2 and len(calls) == 3
        assert trial.detail("700", consume=False) == ("finished" if retry else "initial")
        assert viewer.watch.pending.get(host, []) == (["701"] if queued else [])
    finally:
        release.set()


@pytest.mark.parametrize("stage", ["admit", "record"])
@pytest.mark.parametrize("change", ["cancel", "monitor", "recording", "generation", "expired", "shutdown", "host"])
def test_live_admission_invalidated(protocol, monkeypatch, stage, change, admission_tools):
    from threading import Event

    from live_recorder_windows.instagram_trial import LedgerUnavailable

    service, viewer, calls, _, _ = protocol
    host = "host.a_b"
    row = create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.watch.following[host] = True
    viewer._push({"c": "live_broadcast", "ig": "?id=700&reel_id=100"})
    monitor, trial = service.monitor, viewer.trial
    busy = Event()
    monkeypatch.setattr(MediaTools, "resolve", lambda _: admission_tools)
    recorded = []
    monkeypatch.setattr("live_recorder_windows.instagram.run_capture", lambda *a, **kw: recorded.append(True))
    target = "check" if stage == "admit" else "record"
    original = getattr(trial, target)

    def contend(*args, **kwargs):
        if (stage == "record" or not viewer._depth) and not busy.is_set():
            busy.set()
            raise LedgerUnavailable("busy")
        return original(*args, **kwargs)

    monkeypatch.setattr(trial, target, contend)
    monitor.instagram_event(*viewer.notifications.get_nowait())
    assert busy.wait(3), (calls, service.recorder.auto_hold("instagram", host), list(service.recorder.failures))
    if change == "cancel":
        viewer.suspend()
    elif change in {"monitor", "recording"}:
        key = "monitoring_enabled" if change == "monitor" else "recording_enabled"
        update_streamer(service.engine, row["id"], **{key: False})
    elif change == "generation":
        trial.rotate()
    elif change == "expired":
        viewer.expires = time.time() - 1
    elif change == "shutdown":
        service.recorder.begin_shutdown(time.monotonic()+1)
    else:
        viewer.hosts[host] = "200"
    if stage == "admit":
        monitor._instagram_due[host] = 0
        monitor.instagram_event("timer", host)
    wait_for(lambda: not service.recorder.active, 4)
    assert not recorded
    assert calls == [("GET", "live/700/info/")] * (1 if stage == "admit" else 2)


@pytest.mark.parametrize("failure", ["save", "due", "committed", "late"])
@pytest.mark.parametrize("response", ["503", "missing"])
def test_notice_retry_ledger_contention(protocol, monkeypatch, failure, response):
    from types import SimpleNamespace

    import httpx

    from live_recorder_windows import external, instagram_connection, instagram_trial
    from live_recorder_windows import monitor as scheduler
    from live_recorder_windows.instagram_trial import LedgerUnavailable

    service, viewer, calls, responses, _ = protocol
    trial = viewer.trial
    host = "host.a_b"
    create_streamer(service.engine, platform="instagram", identifier=URL)
    viewer.watch.following[host] = True
    for bid in ("700", "701"):
        viewer._push({"c": "live_broadcast", "ig": f"?id={bid}&reel_id=100"})
    path = "live/700/info/"
    if response == "503":
        responses[path] = httpx.Response(503)
    else:
        responses[path].pop("dash_abr_playback_url")
    monitor = service.monitor
    schedule = trial.schedule_detail

    def busy(*args, **kwargs):
        if failure == "committed":
            schedule(*args, **kwargs)
        raise LedgerUnavailable("busy")

    # 保存再試行の1秒と送信解禁の30秒を、並列実行時の実経過に依存せず区別する。
    wall, mono = time.time(), time.monotonic()
    clock = SimpleNamespace(time=lambda: wall, monotonic=lambda: mono)
    for module in (external, instagram_trial, instagram_connection, scheduler):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(instagram_trial, "monotonic", clock.monotonic)
    with monkeypatch.context() as m:
        m.setattr(trial, "_detail_due" if failure in {"due", "late"} else "schedule_detail", busy)
        monitor.instagram_event(*viewer.notifications.get_nowait())
    assert viewer.notifications.empty()
    assert host in monitor._instagram_due and viewer._detail_retry[host][0] == "700"
    viewer._push({"c": "live_broadcast", "ig": "?id=700&reel_id=100"})
    monitor.instagram_event("timer", host)
    assert calls == [("GET", path)]
    assert monitor._instagram_due[host] == mono + 1
    assert viewer._unsaved_detail == (wall + 30, mono + 30)
    if failure == "late":
        # 保存のための初回復帰が既に両期限を過ぎていれば、その場で1回だけ再送できる。
        wall += 31
        mono += 31
    else:
        wall += 1
        mono += 1
        monitor.instagram_event("timer", host)
        assert viewer._unsaved_detail is None and calls == [("GET", path)]
        assert monitor._instagram_due[host] == mono + 29
        wall += 28
        mono += 29
        monitor.instagram_event("timer", host)
        assert calls == [("GET", path)] and monitor._instagram_due[host] == mono + 1
        wall += 1
        mono += 1
    responses[path] = {"id": 700, "broadcast_status": "ended"}
    responses["live/701/info/"] = {"id": 701, "broadcast_status": "ended"}
    monitor.instagram_event("timer", host)
    monitor.instagram_event(*viewer.notifications.get_nowait())
    assert calls == [("GET", path)] * 2 + [("GET", "live/701/info/")]
    assert viewer._unsaved_detail is None
    assert trial.detail("700", consume=False) == "finished"


@pytest.mark.parametrize("local", ["web"], indirect=True)
@pytest.mark.parametrize("complete", [False, True])
def test_trial_closes_during_status_read(local, monkeypatch, complete):
    service, viewer = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    prep.account = "host.a_b"
    prep.deadline = time.time() + 120
    prep.mono = time.monotonic() + 120
    viewer.acquire()
    viewer.blocked = None
    prep._set("active")
    old = prep.revision
    check = viewer.trial.check

    def racing():
        viewer.begin_shutdown(time.monotonic())
        if complete:
            viewer.close(timeout=0)
        check()

    monkeypatch.setattr(viewer.trial, "check", racing)
    result = prep.status()
    assert result == prep.status() and result["revision"] != old
    assert result["state"] == ("stopped" if complete else "reclaiming") and not result["can_issue"]
    for revision in (old, result["revision"]):
        with pytest.raises(Rejected) as rejected:
            prep.act({"revision": revision, "action": "revoke"})
        assert rejected.value.status == 409


@pytest.mark.parametrize("phase", ["notification", "retry", "fbns", "tray"])
def test_notification_follow_expires_after_charge(protocol, monkeypatch, phase):
    _, viewer, calls, _, _ = protocol
    account = "host.a_b"
    viewer.watch.following[account] = True
    viewer._profile_due[account] = time.monotonic() + 30
    trial = viewer.trial
    if phase == "retry":
        trial.detail("700", schedule=True)
        with trial._db() as db:
            db.execute("UPDATE instagram_detail SET due=0,due_mono=0")
        viewer._detail_retry[account] = "700", 0
    elif phase == "notification":
        viewer._push({"c": "live_broadcast", "ig": "?id=700&reel_id=100"})
    else:
        enqueue_fbns(viewer)
    charge = trial.charge

    def expire(kind, **kwargs):
        result = charge(kind, **kwargs)
        if ((phase == "fbns" and kind == "fbns")
                or (phase == "tray" and ("POST", "push/register/") in calls)
                or phase in ("notification", "retry")):
            viewer._profile_due[account] = 0
        return result

    monkeypatch.setattr(trial, "charge", expire)
    if phase in ("fbns", "tray"):
        viewer.pump([account])
        assert ("POST", "feed/reels_tray/") not in calls and not viewer._push_account
        assert (("POST", "push/register/") in calls) == (phase == "tray")
    else:
        assert viewer.resolve(account, monitoring=True)[0].reason == "instagram_follow_unknown"
        assert not calls
        if phase == "notification":
            assert viewer.watch.pending[account] == ["700"]
        else:
            assert trial.detail("700", consume=False) == "retry"
            assert viewer._detail_retry[account] == ("700", 0)


@pytest.mark.parametrize("monitoring", [False, True])
def test_follow_expiry_while_waiting_for_web_info(protocol, monitoring):
    _, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    viewer.watch.following[host] = True
    viewer.watch.poll_seconds = 300

    def offline():
        viewer._profile_due[host] = 0
        return {"broadcast_status": "offline"}

    responses["live/web_info/"] = offline
    assert viewer.resolve(host, monitoring=monitoring)[0].reason == "instagram_follow_unknown"
    assert calls == [("GET", "live/web_info/")]
    assert viewer.resolve(host)[0].state == "OFFLINE"
    assert viewer.trial.interval_remaining("poll:100") > 290
    assert viewer.resolve(host)[0].budget_wait
    assert calls.count(("GET", "feed/user/100/story/")) == 1


@pytest.mark.parametrize("stage", ["profile", "poll", "retry"])
@pytest.mark.parametrize("off", [True, False])
def test_watch_change_during_final_admission(protocol, monkeypatch, stage, off):
    service, viewer, calls, _, _ = protocol
    host = "host.a_b"
    row = create_streamer(service.engine, platform="instagram", identifier=URL)
    trial = viewer.trial
    if stage != "profile":
        viewer.watch.following[host] = stage == "retry"
    if stage == "retry":
        trial.detail("700", schedule=True)
        with trial._db() as db:
            db.execute("UPDATE instagram_detail SET due=0,due_mono=0")
        viewer._detail_retry[host] = "700", 0
    original = trial.confirm_admission
    changed = False

    def change(**kwargs):
        nonlocal changed
        if not kwargs and not changed:
            changed = True
            update_streamer(service.engine, row["id"], monitoring_enabled=False if off else None, display_name="変更")
            if off:
                viewer.monitor_disabled(host)
        original(**kwargs)

    monkeypatch.setattr(trial, "confirm_admission", change)
    service.monitor.check_streamer(row)
    assert changed and not calls
    if stage == "retry":
        assert trial.detail("700", consume=False) == "retry"


def test_pinned_relationship_change_uses_poll(protocol):
    _, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    viewer.watch.poll_seconds = 300
    viewer.watch.following[host] = True
    viewer.trial.record("700")
    responses["users/100/info/"]["user"]["friendship_status"]["following"] = False
    viewer.refresh_relationship(host)
    assert viewer.watch.following[host] is False
    assert viewer.resolve(host, monitoring=True)[0].state == "LIVE"
    assert viewer.trial.interval_remaining("poll:100") > 290
    assert viewer.resolve(host)[0].budget_wait
    assert viewer.resolve(host, monitoring=True)[0].budget_wait
    assert calls == [("GET", "users/100/info/"), ("GET", "live/700/info/")]


@pytest.mark.parametrize("monitoring", [True, False])
def test_pinned_discovery_expires_before_send(protocol, monkeypatch, monitoring):
    _, viewer, calls, _, _ = protocol
    host = "host.a_b"
    viewer.watch.poll_seconds = 300
    viewer.watch.following[host] = True
    viewer.trial.record("700")
    charge = viewer.trial.charge

    def expire(*args, **kwargs):
        charge(*args, **kwargs)
        viewer._profile_due[host] = 0

    with monkeypatch.context() as m:
        m.setattr(viewer.trial, "charge", expire)
        assert viewer.resolve(host, monitoring=monitoring)[0].reason == "instagram_follow_unknown"
    assert not calls
    assert viewer.resolve(host)[0].state == "LIVE"
    assert viewer.trial.interval_remaining("poll:100") > 290
    assert viewer.resolve(host)[0].budget_wait
    assert calls == [("GET", "live/700/info/")]


@pytest.mark.parametrize("stage", ["check", "detail", "charge", "sending"])
def test_unsent_notice_keeps_order(protocol, monkeypatch, stage):
    from live_recorder_windows.instagram_trial import DenialPending, LedgerUnavailable

    _, viewer, calls, responses, _ = protocol
    host = "host.a_b"
    viewer.watch.following[host] = True
    for bid in ("700", "701"):
        viewer._push({"c": "live_broadcast", "ig": f"?id={bid}&reel_id=100"})
    assert viewer.notifications.get_nowait() == ("push", host)

    def busy(*args, **kwargs):
        if stage == "sending":
            raise DenialPending("pending", transient=True)
        raise LedgerUnavailable("busy")

    with monkeypatch.context() as m:
        m.setattr(viewer.trial, stage, busy)
        assert viewer.resolve(host, monitoring=True)[0].state == "UNKNOWN"
    assert not calls and viewer.notifications.empty()
    viewer._push({"c": "live_broadcast", "ig": "?id=700&reel_id=100"})
    assert viewer.watch.pending[host] == ["700", "701"]
    responses["live/701/info/"] = {"id": 701, "broadcast_status": "ended"}
    for _ in range(2):
        viewer.resolve(host, monitoring=True)
    assert calls == [("GET", "live/700/info/"), ("GET", "live/701/info/")]


@pytest.mark.parametrize("local", ["web"], indirect=True)
def test_closed_trial_cannot_issue(local, ui):
    from concurrent.futures import ThreadPoolExecutor

    from playwright.sync_api import expect

    service, viewer = local
    prep = service.web.preparation
    create_streamer(service.engine, platform="instagram", identifier=URL)
    prep.account = "host.a_b"
    prep.deadline = time.time() + 120
    prep.mono = time.monotonic() + 120
    viewer.acquire()
    viewer.blocked = None
    prep._set("active")
    old = prep.revision
    ui.goto("/settings#credentials")
    ui.wait_for_selector('body[data-ready="1"]')
    expect(ui.locator("#ig-status")).to_contain_text("試験中")
    active = prep.status()
    held = {}

    def delay_first(route):
        method = route.request.method
        if method in held:
            route.continue_()
        else:
            held[method] = route

    ui.route("**/instagram/trial", delay_first)
    for action in ("refresh", "revoke"):
        with ui.expect_request("**/instagram/trial"):
            ui.click(f"[data-ig={action}]")
    viewer.begin_shutdown(time.monotonic())
    ui.click("[data-ig=refresh]")
    expect(ui.locator("#ig-status")).to_contain_text("回収を確認")
    expect(ui.locator("[data-ig=issue]")).to_be_hidden()
    held["GET"].fulfill(json=active)
    with ui.expect_response(lambda r: r.url.endswith("/instagram/trial") and r.request.method == "GET"):
        held["POST"].fulfill(json=active)
    expect(ui.locator("[data-ig=revoke]")).to_be_hidden()
    expect(ui.locator("#ig-otp")).to_be_hidden()
    pending = prep.status()
    with ThreadPoolExecutor(1) as pool:
        pool.submit(viewer.close, timeout=0).result(5)
    expect(ui.locator("#ig-status")).to_contain_text("再起動", timeout=9000)
    expect(ui.locator("[data-ig=issue]")).to_be_hidden()
    status = prep.status()
    assert status["state"] == "stopped" and not status["can_issue"] and status["revision"] != old
    assert status["revision"] != pending["revision"]
    with pytest.raises(Rejected):
        prep.act(dict(revision=old, action="revoke"))


@pytest.mark.parametrize("session", [False, True])
def test_saturated_web_pool_stop(protocol, monkeypatch, session):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from live_recorder_windows import server

    service, viewer, *_ = protocol
    entered, resume, signalled = Event(), Event(), Event()
    service.settings["runtime"].update(disable_scheduler=True, force_stop_boundary_seconds=0.6)
    monkeypatch.setattr(server, "install_session_stop_handler", lambda _: None)
    monkeypatch.setattr(service.models, "trigger_eager_on_startup", lambda: None)
    monkeypatch.setattr(service.subtitles, "start", lambda: None)
    monkeypatch.setattr(service.voices, "stop", signalled.set)
    monkeypatch.setattr(service, "_stop_file_requested", lambda: entered.is_set() and not session)

    def slow():
        if session:
            service._session_stop.set()
        entered.set()
        resume.wait(3)

    async def serve(uvicorn, sockets):
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        request = asyncio.create_task(asyncio.to_thread(slow))
        try:
            async with asyncio.timeout(1):
                while not signalled.is_set():
                    await asyncio.sleep(0.01)
            assert service.recorder.admission_closed and entered.is_set()
        finally:
            resume.set()
            await request

    monkeypatch.setattr(server.uvicorn.Server, "serve", serve)
    asyncio.run(service.serve(None))
    assert viewer.trial is None
