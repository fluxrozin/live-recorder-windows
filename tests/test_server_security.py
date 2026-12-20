"""サーバー境界：接続元・Host・CSRF・本文上限・停止処理中の拒否、健全性応答、停止要求の判定。"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from live_recorder_windows import server
from live_recorder_windows.database import open_database
from live_recorder_windows.runtime import Target, json_bytes, prepare_dedicated
from live_recorder_windows.server import Service


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def svc(tmp_path):
    port = _free_port()
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    for d in (data, state, recording):
        d.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state, allow_external=False)
    client = TestClient(service.app, base_url=f"http://127.0.0.1:{port}")
    service.test_port = port
    service.test_client = client
    yield service
    engine.dispose()


def _headers(svc, **extra):
    return {"X-CSRF-Token": svc.csrf, "Origin": f"http://127.0.0.1:{svc.test_port}", **extra}


@pytest.mark.parametrize("versioned", [True, False])
def test_managed_static_assets(svc, versioned):
    client = svc.test_client
    base = f"/static/v-{svc.web.asset_v}" if versioned else "/static"
    path = base + "/icons/favicon-monitoring.svg"
    response = client.get(path)
    assert response.status_code == 200 and response.content
    assert "immutable" in response.headers["cache-control"]
    assert client.head(path).headers["content-length"] == str(len(response.content))
    assert client.get(path, headers={"If-None-Match": response.headers["etag"]}).status_code == 304
    portion = client.get(path, headers={"Range": "bytes=2-6"})
    assert portion.status_code == 206 and portion.content == response.content[2:7]
    assert client.get(path, headers={"Range": "bytes=99999999-"}).status_code == 416
    assert client.get(base + "/%2e%2e/templates/app/layout/app.html").status_code == 404


def test_responses_carry_hardening_headers(svc):
    response = svc.test_client.get("/api/v1/health")
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cross-Origin-Resource-Policy"] == "same-origin"
    csp = response.headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp and "object-src 'none'" in csp


@pytest.mark.parametrize(
    "host",
    ["evil.example", "127.0.0.1:1", "localhost", "127.0.0.1", "127.0.0.1.evil.example"],
)
def test_unexpected_host_headers_are_rejected(svc, host):
    response = svc.test_client.get("/api/v1/health", headers={"Host": host})
    assert response.status_code == 403 and response.json()["error"]["code"] == "FORBIDDEN"


def test_localhost_alias_with_the_configured_port_is_accepted(svc):
    response = svc.test_client.get("/api/v1/health", headers={"Host": f"localhost:{svc.test_port}"})
    assert response.status_code in (200, 503)


def test_foreign_origin_is_rejected_for_reads_and_writes(svc):
    assert svc.test_client.get("/api/v1/health", headers={"Origin": "https://evil.example"}).status_code == 403
    assert svc.test_client.post(
        "/api/v1/streamers", json={"platform": "tiktok", "identifier": "alice"},
        headers=_headers(svc, Origin="https://evil.example")).status_code == 403


def test_cross_site_requests_are_rejected_even_with_a_valid_token(svc):
    cross = {"Sec-Fetch-Site": "cross-site"}
    assert svc.test_client.post("/api/v1/streamers", json={}, headers=_headers(svc, **cross)).status_code == 403
    assert svc.test_client.get("/api/v1/events", headers=cross).status_code == 403
    assert svc.test_client.get("/api/v1/segments/abcdefgh/preview", headers=cross).status_code == 403


def test_unlisted_mutations_are_not_exposed(svc):
    for method, path in (("POST", "/api/v1/health"), ("DELETE", "/api/v1/sessions/abc"),
                         ("PUT", "/api/v1/streamers/not-a-number"), ("PATCH", "/api/v1/settings")):
        response = svc.test_client.request(method, path, headers=_headers(svc), json={})
        assert response.status_code == 405 and response.json()["error"]["code"] == "METHOD_NOT_ALLOWED"


def test_writes_without_a_valid_csrf_token_are_refused(svc):
    body = {"platform": "tiktok", "identifier": "alice"}
    no_token = svc.test_client.post("/api/v1/streamers", json=body, headers={"Origin": f"http://127.0.0.1:{svc.test_port}"})
    wrong = svc.test_client.post("/api/v1/streamers", json=body, headers=_headers(svc, **{"X-CSRF-Token": "x" * 40}))
    assert no_token.status_code in (403, 422) and wrong.status_code in (403, 422)
    from live_recorder_windows.streamers import list_streamers

    assert list_streamers(svc.engine)[0] == []  # どちらも登録されない


@pytest.mark.parametrize("length", ["abc", "-1", str(server.MAX_BODY + 1), "9" * 30])
def test_bad_or_oversized_content_length_is_rejected_before_handling(svc, length):
    response = svc.test_client.post(
        "/api/v1/streamers", content=b"{}", headers=_headers(svc, **{"Content-Length": length, "Content-Type": "application/json"}))
    assert response.status_code in (400, 413)


def test_query_string_size_limit(svc):
    assert svc.test_client.get("/recordings?q=" + "x" * 9000).status_code == 413
    assert svc.test_client.get("/api/v1/health?x=" + "y" * 100).status_code in (200, 503)


def test_mutations_are_refused_while_stopping_but_reads_continue(svc):
    svc.stopping = True
    response = svc.test_client.post("/api/v1/streamers", json={"platform": "tiktok", "identifier": "alice"}, headers=_headers(svc))
    assert response.status_code == 503 and "停止処理中" in response.json()["error"]["message"]
    health = svc.test_client.get("/api/v1/health")
    assert health.status_code == 503 and health.json()["ready"] is False and health.json()["recording_count"] is None
    assert health.json()["stopping"] is True
    assert health.json()["recording_active"] is None and health.json()["processing_active"] is None


def test_rejected_api_errors_are_json_and_html_errors_are_pages(svc):
    api = svc.test_client.get("/api/v1/sessions/" + "0" * 32)
    assert api.headers["content-type"].startswith("application/json") and api.json()["error"]["code"] == "NOT_FOUND"
    page = svc.test_client.get("/recordings/" + "0" * 32)
    assert page.status_code == 404 and "text/html" in page.headers["content-type"]


# ---------------------------------------------------------------- health


def test_health_heartbeat_states_follow_the_configured_thresholds(svc):
    rt = svc.settings["runtime"]
    assert svc.test_client.get("/api/v1/health").json()["heartbeat_state"] == "ok"
    svc.last_heartbeat = time.monotonic() - float(rt["heartbeat_stale_seconds"]) - 1
    assert svc.test_client.get("/api/v1/health").json()["heartbeat_state"] == "stale"
    svc.last_heartbeat = time.monotonic() - float(rt["heartbeat_unhealthy_seconds"]) - 1
    body = svc.test_client.get("/api/v1/health").json()
    assert body["heartbeat_state"] == "unhealthy" and body["alive"] is True


def test_health_reports_unready_when_the_database_is_unavailable(svc):
    svc.engine.dispose()
    original = svc.engine.connect

    def broken(*_a, **_k):
        raise RuntimeError("db gone")

    svc.engine.connect = broken
    try:
        response = svc.test_client.get("/api/v1/health")
    finally:
        svc.engine.connect = original
    assert response.status_code == 503 and response.json()["ready"] is False


def test_health_exposes_pending_maintenance_and_media_readiness(svc):
    body = svc.test_client.get("/api/v1/health").json()
    assert body["ready"] is True and body["maintenance_pending"] is False and body["features"]["media_root_ready"] is True
    assert body["instance_id"] == svc.instance_id and body["recording_active"] is False
    svc.target.maint_request_file.parent.mkdir(parents=True, exist_ok=True)
    svc.target.maint_request_file.write_bytes(json_bytes({"kind": "restart", "project_root": str(svc.target.root)}))
    body = svc.test_client.get("/api/v1/health").json()
    assert body["maintenance_pending"] is True and body["maintenance_kind"] == "restart"


# ---------------------------------------------------------------- 停止要求


def test_stop_file_only_counts_when_addressed_to_this_instance(svc):
    stop = svc.target.stop_file
    assert svc._stop_file_requested() is False
    stop.write_bytes(b"")  # 書きかけ
    assert svc._stop_file_requested() is False
    stop.write_bytes(b"{not json")
    assert svc._stop_file_requested() is False
    stop.write_bytes(json_bytes({"instance_id": "someone-else"}))
    assert svc._stop_file_requested() is False
    stop.write_bytes(json_bytes([svc.instance_id]))
    assert svc._stop_file_requested() is False
    stop.write_bytes(json_bytes({"instance_id": svc.instance_id}))
    assert svc._stop_file_requested() is True


def test_session_stop_requires_the_matching_intent(svc):
    intent = svc.target.stop_intent_file
    assert svc._session_budget() is False
    intent.write_bytes(json_bytes({"intent": "recovery_stop", "instance_id": svc.instance_id}))
    assert svc._session_budget() is False  # 復旧停止は即時停止ではない
    intent.write_bytes(json_bytes({"intent": "session_stop", "instance_id": "other"}))
    assert svc._session_budget() is False
    intent.write_bytes(b"{broken")
    assert svc._session_budget() is False
    intent.write_bytes(json_bytes({"intent": "session_stop", "instance_id": svc.instance_id}))
    assert svc._session_budget() is True
    intent.unlink()
    svc._session_stop.set()
    assert svc._session_budget() is True


def test_console_close_signals_set_the_session_flag_only_for_session_events():
    flag = threading.Event()
    assert server.session_control_handler(0, flag) is False and not flag.is_set()  # Ctrl+C は通常動作
    results = [server.session_control_handler(code, flag) for code in (2, 5, 6)]
    assert any(results) and flag.is_set()


# ---------------------------------------------------------------- 停止処理と保守


async def _post_storage_start(svc, kind):
    import httpx

    operation = "migrations" if kind == "migration" else "reconcile"
    transport = httpx.ASGITransport(app=svc.app)
    async with httpx.AsyncClient(transport=transport, base_url=f"http://127.0.0.1:{svc.test_port}") as client:
        return await client.post(f"/api/v1/storage/{operation}", headers=_headers(svc))


@pytest.mark.parametrize("kind", ["reconcile", "migration"])
def test_storage_start_rejected_when_stop_follows_authorization(svc, monkeypatch, kind):
    """認可済みの要求が保守の回収後に実行されても、新たな処理を起動しない。"""
    import asyncio

    from live_recorder_windows.runtime import _request_stop

    collected = asyncio.Event()
    stop_workers = svc._stop_workers
    dispatch = svc.app.router.middleware_stack

    def collect(**kwargs):
        stop_workers(**kwargs)
        svc.events.loop.call_soon_threadsafe(collected.set)

    async def after_authorization(scope, receive, send):
        assert not svc.stopping
        _request_stop(svc.target, svc.instance_id)
        await asyncio.wait_for(collected.wait(), timeout=5)
        assert svc.stopping and not svc._shutdown_incomplete
        await dispatch(scope, receive, send)

    async def serve(web, sockets):
        response = await _post_storage_start(svc, kind)
        assert collected.is_set()
        assert response.status_code == 503 and response.json()["error"]["code"] == "UNAVAILABLE"

    monkeypatch.setattr(svc.app.router, "middleware_stack", after_authorization)
    monkeypatch.setattr(svc, "_stop_workers", collect)
    monkeypatch.setattr(server.uvicorn.Server, "serve", serve)
    monkeypatch.setattr(server, "install_session_stop_handler", lambda _: None)
    monkeypatch.setattr(svc.models, "trigger_eager_on_startup", lambda: None)
    asyncio.run(svc.serve(None))
    assert svc.reconciler.latest() is None and svc.migrator.latest() is None
    assert not svc._shutdown_incomplete


@pytest.mark.parametrize(("kind", "order"), [
    (kind, order) for kind in ("download", "prepare", "voice-overlap", "voice-candidates")
    for order in ("stop", "start")
] + [("download", "fallback"), ("voice-overlap", "fallback")])
def test_stop_during_background_admission(svc, monkeypatch, kind, order):
    """同期Web処理の途中で回収が完了した場合と、先に背景処理を開始した場合を区別する。"""
    import asyncio
    from copy import deepcopy

    import httpx

    from live_recorder_windows.runtime import _request_stop

    collected = threading.Event()
    started = threading.Event()
    release = threading.Event()
    stop_workers = svc._stop_workers

    def collect(**kwargs):
        stop_workers(**kwargs)
        collected.set()

    def before_start():
        if order == "stop" and not collected.is_set():
            _request_stop(svc.target, svc.instance_id)
            assert collected.wait(5)

    stopped = []

    def background(cancel):
        started.set()
        if order == "fallback":
            assert release.wait(5)
        stopped.append(cancel.wait(5))

    if order == "fallback":
        # 受付済みだがスレッド登録が完了する前に、回収担当と個別停止担当が共に起動失敗。
        start = threading.Thread.start
        check_admission = svc.models._check_admission

        def hold_admission():
            check_admission()
            _request_stop(svc.target, svc.instance_id)
            assert collected.wait(5)

        def inject(thread):
            if thread.name in ("service-stop", "stop-voices", "stop-models"):
                raise RuntimeError("can't start new thread")
            if thread.name == "voice-overlap":
                _request_stop(svc.target, svc.instance_id)
                assert collected.wait(5)
            start(thread)

        monkeypatch.setattr(svc.models, "_check_admission", hold_admission)
        monkeypatch.setattr(threading.Thread, "start", inject)

    if kind in ("download", "prepare"):
        def diagnose():
            before_start()
            return {"data_free_bytes": None, "metered_connection": False}

        monkeypatch.setattr(svc.models, "environment_diagnosis", diagnose)
        monkeypatch.setattr(svc.models, "_run_download", lambda name, cancel: background(cancel))
        monkeypatch.setattr(svc.models, "allow_download", True)
        path = "models/large-v3/download" if kind == "download" else "setup/prepare"
        body = {"components": ["large-v3"]} if kind == "prepare" else None
    else:
        from test_extended_ass_stage2 import _seed_segment
        from test_voice_profiles import MIN_SAMPLES, SEGMENT, SRT, _add_streamer, _Tools, _Worker

        _, generation, _ = _seed_segment(svc.engine, svc.recorder.recording, srt_text=SRT)
        voices = svc.voices
        voices.tools_fn = _Tools
        voices.worker_fn = _Worker()
        monkeypatch.setattr(svc.models, "is_ready", lambda name: True)
        profile = voices.create(None, _add_streamer(svc.engine))
        if kind == "voice-candidates":
            voices.register(SEGMENT, generation, list(range(1, MIN_SAMPLES + 1)), profile)
        deleted = voices._deletion_recorded

        def check(session_id):
            result = deleted(session_id)
            before_start()
            return result

        def worker(request):
            background(voices._stop)
            return "ok", {}, ""

        monkeypatch.setattr(voices, "_deletion_recorded", check)
        voices.worker_fn = worker
        path, body = f"segments/{SEGMENT}/{kind}", {"speech_generation": generation}

    prior_overlaps = deepcopy(svc.voices._overlaps)

    async def serve(web, sockets):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=svc.app),
                                     base_url=f"http://127.0.0.1:{svc.test_port}") as client:
            response = await client.post(f"/api/v1/{path}", headers=_headers(svc), json=body)
            if order == "stop":
                assert collected.is_set()
                assert response.status_code == 503
            elif order == "fallback":
                assert response.status_code == 202 and collected.is_set()
                asyncio.get_running_loop().call_later(0.2, release.set)
            else:
                assert response.status_code == 202
                async with asyncio.timeout(4):
                    while not started.is_set():
                        await asyncio.sleep(0.01)
                _request_stop(svc.target, svc.instance_id)
                async with asyncio.timeout(4):
                    while not collected.is_set():
                        await asyncio.sleep(0.01)

    monkeypatch.setattr(svc, "_stop_workers", collect)
    monkeypatch.setattr(server.uvicorn.Server, "serve", serve)
    monkeypatch.setattr(server, "install_session_stop_handler", lambda _: None)
    monkeypatch.setattr(svc.models, "trigger_eager_on_startup", lambda: None)
    try:
        asyncio.run(svc.serve(None), loop_factory=server.ServiceSelectorLoop)
        assert svc._shutdown_incomplete == (order == "fallback")
        assert stopped == ([] if order == "stop" else [True])
        assert not svc.models._queue and not svc.models._queue_set
        assert not svc.voices._job.locked() and svc.voices.active_job() is None
        if order == "stop":
            assert not svc.models._threads and not svc.models._queue_thread and not svc.models._jobs
            assert not svc.voices._thread and not svc.voices._candidates
            assert svc.voices._overlaps == prior_overlaps
    finally:
        release.set()
        svc.models.shutdown()
        svc.voices.stop()


def test_stop_workers_runs_once_and_survives_worker_failures(svc, monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(svc.monitor, "stop", lambda: calls.append("monitor"))

    def failing(_timeout):
        calls.append("recorder")
        raise RuntimeError("child would not exit")

    monkeypatch.setattr(svc.recorder, "shutdown", failing)
    monkeypatch.setattr(svc.subtitles, "stop", lambda _t: calls.append("subtitles") or 2)
    with caplog.at_level("ERROR"):
        svc._stop_workers()
    assert calls.count("monitor") == 1 and "recorder" in calls and "subtitles" in calls
    assert "worker stop failed" in caplog.text or "shutdown budget exhausted" in caplog.text
    svc._stop_workers()  # 2回目は何もしない
    assert calls.count("monitor") == 1


@pytest.mark.parametrize("fault", ["none", "service-stop", "stop-subtitles", "all", "flv", "interrupted", "model-timeout"])
def test_stop_thread_failure_keeps_manual_recovery(tmp_path, fault):
    """専用管理プロセスで停止通知・回収と、次回起動を保留する同一世代の実行情報を確認する。"""
    import subprocess
    import sys

    from live_recorder_windows.runtime import _release_dead_runtime_locked, exclusive

    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, _free_port())
    target = Target.resolve(root)
    child = """
import sys, threading
from pathlib import Path
from live_recorder_windows import server
from live_recorder_windows.runtime import Target, _request_stop

target, fault = Target.resolve(Path(sys.argv[1])), sys.argv[2]
release = threading.Event()
start = threading.Thread.start
def inject(thread):
    if thread.name == fault or (fault == "all" and (thread.name == "service-stop" or thread.name.startswith("stop-"))):
        raise RuntimeError("can't start new thread")
    start(thread)
threading.Thread.start = inject
init = server.Service.__init__
def setup(self, *args, **kwargs):
    global svc
    init(self, *args, **kwargs)
    svc = self
    assert not self.allow_external
    self.models.trigger_eager_on_startup = lambda: None
    self.settings["runtime"]["force_stop_boundary_seconds"] = 2
    if fault == "flv":
        def failed_cancel():
            raise RuntimeError("stop interrupted")
        self.recorder.cancel_flv_probes = failed_cancel
    if fault == "interrupted":
        stop_workers = self._stop_workers
        def interrupted(**kwargs):
            stop_workers(**kwargs)
            raise RuntimeError("stop interrupted")
        self._stop_workers = interrupted
server.Service.__init__ = setup
startup = server.uvicorn.Server.startup
async def ready(self, sockets=None):
    await startup(self, sockets=sockets)
    assert self.started and svc.subtitles._thread.is_alive()
    if fault == "all":
        from live_recorder_windows import maintenance
        snapshot = maintenance._storage_snapshot
        def scan(engine):
            assert svc.reconciler._cancel.wait(3)
            return snapshot(engine)
        maintenance._storage_snapshot = scan
        svc.reconciler.start()
        assert svc.reconciler._running
    if fault == "model-timeout":
        svc.settings["runtime"]["force_stop_boundary_seconds"] = 0.5
        svc.models.environment_diagnosis = lambda: {"data_free_bytes": None}
        svc.models._run_download = lambda name, cancel: release.wait(8)
        svc.models.allow_download = True
        svc.models.request_download("large-v3")
    _request_stop(target, svc.instance_id)
server.uvicorn.Server.startup = ready
try:
    server.start(target)
except RuntimeError as exc:
    assert fault != "none" and "Web" in str(exc)
else:
    assert fault == "none"
assert svc._shutdown_incomplete == (fault != "none")
assert svc.voices._stop.is_set() and svc.models._shutdown.is_set() and svc.recorder.admission_closed
assert svc.subtitles._stop.is_set() and not svc.subtitles._thread.is_alive()
if fault == "model-timeout":
    thread = svc.models._threads["large-v3"]
    assert thread.is_alive() and svc.models._cancel_events["large-v3"].is_set()
    release.set()
    thread.join(2)
    assert not thread.is_alive()
if fault == "all":
    assert svc.reconciler._cancel.is_set() and svc.migrator._cancel.is_set()
    assert svc.reconciler.latest()["state"] == "cancelled"
"""
    result = subprocess.run([sys.executable, "-c", child, str(root), fault], capture_output=True,
                            text=True, errors="replace", timeout=20)
    intent = json.loads(target.stop_intent_file.read_bytes())
    assert intent["intent"] == "manual_stop"
    if fault == "none":
        assert not target.endpoint.exists() and not target.stop_file.exists()
    else:
        assert target.endpoint.exists() and target.stop_file.exists(), result.stderr[-900:]
        assert json.loads(target.endpoint.read_bytes())["instance_id"] == intent["instance_id"]
        assert json.loads(target.stop_file.read_bytes()) == {"instance_id": intent["instance_id"]}
        with exclusive(target.run_lock):
            assert _release_dead_runtime_locked(target)["reason"] == "stop_intent"
    assert result.returncode == 0, result.stderr[-900:]


@pytest.mark.parametrize(("kind", "mode"), [
    ("migration", "finish"), ("reconcile", "finish"), ("migration", "timeout"), ("reconcile", "shorten"),
])
def test_stop_fallback_waits_for_active_storage(svc, tmp_path, monkeypatch, kind, mode):
    """回収担当と保守の停止担当が両方起動できなくても、共通期限までは実処理の終了を待つ。"""
    import asyncio

    from live_recorder_windows import maintenance, migration
    from live_recorder_windows.runtime import _request_stop
    from test_storage_migration import _row, _session

    entered, release = threading.Event(), threading.Event()
    if kind == "migration":
        worker = svc.migrator
        day = _session(svc.engine, tmp_path / "old")
        source = day / "aaaa_seg001.mp4"
        identity = migration.file_identity(source)
        journal = svc.target.control / migration.MIGRATION_JOURNAL
        module, operation = migration, "_move"
    else:
        worker = svc.reconciler
        module, operation = maintenance, "_storage_snapshot"
    original = getattr(module, operation)

    def hold(*args, **kwargs):
        entered.set()
        assert release.wait(6)
        return original(*args, **kwargs)

    start = threading.Thread.start
    storage_threads = []
    initial_deadline = None

    def inject(thread):
        if thread.name in ("service-stop", f"stop-{kind}"):
            raise RuntimeError("can't start new thread")
        if thread.name == f"storage-{kind}":
            storage_threads.append(thread)
        start(thread)

    async def serve(web, sockets):
        nonlocal initial_deadline
        response = await _post_storage_start(svc, kind)
        assert response.status_code == 202
        async with asyncio.timeout(4):
            while not entered.is_set():
                await asyncio.sleep(0.01)
            _request_stop(svc.target, svc.instance_id)
            while not web.should_exit:
                await asyncio.sleep(0.01)
        assert worker._cancel.is_set() and worker._running
        initial_deadline = svc._worker_deadline
        # このコールバックはサービスが終了待ち中もループを動かしている場合だけ実行される。
        if mode == "finish":
            asyncio.get_running_loop().call_later(0.15, release.set)
        elif mode == "shorten":
            asyncio.get_running_loop().call_later(0.15, svc._session_stop.set)

    monkeypatch.setattr(module, operation, hold)
    monkeypatch.setattr(threading.Thread, "start", inject)
    monkeypatch.setattr(server.uvicorn.Server, "serve", serve)
    monkeypatch.setattr(server, "install_session_stop_handler", lambda _: None)
    monkeypatch.setattr(server, "SESSION_STOP_BUDGET_SECONDS", 0.25)
    monkeypatch.setattr(svc.models, "trigger_eager_on_startup", lambda: None)
    svc.settings["runtime"]["force_stop_boundary_seconds"] = 0.4 if mode == "timeout" else 3
    try:
        asyncio.run(svc.serve(None))
        end = time.monotonic()
        assert svc._shutdown_incomplete
        if mode == "finish":
            assert release.is_set() and not worker._running
            assert end < svc._worker_deadline
            if kind == "migration":
                assert worker.latest()["migrated"] == 1
                moved = Path(_row(svc.engine)[0].path)
                assert moved.is_relative_to(svc.recorder.recording) and moved.read_bytes() == b"video-bytes" * 100
                assert migration.file_identity(moved) == identity and not journal.exists()
            else:
                assert worker.latest()["state"] == "cancelled"
        else:
            assert worker._running and svc._worker_deadline <= end < svc._worker_deadline + 0.5
            if mode == "shorten":
                assert svc._session_stop.is_set() and end < initial_deadline
            if kind == "migration":
                assert source.read_bytes() == b"video-bytes" * 100 and migration.file_identity(source) == identity
                assert any(f["src"] == str(source) and f["src_id"] == list(identity)
                           for f in json.loads(journal.read_bytes())["files"])
    finally:
        release.set()
        for thread in storage_threads:
            thread.join(3)
            assert not thread.is_alive()


def test_stop_reports_remaining_monitor(svc, monkeypatch, caplog):
    from unittest.mock import Mock

    monitor = Mock()
    monitor.is_alive.return_value = True
    monkeypatch.setattr(svc.monitor, "_threads", [monitor])
    with caplog.at_level("ERROR"):
        svc._stop_workers()
    assert svc.monitor.stop_event.is_set()
    monitor.join.assert_called_once()
    assert "unreclaimed_monitor=1" in caplog.text


def test_shorter_stop_reaches_recording_and_reports_background_workers(svc, caplog):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime

    from live_recorder_windows.recorder import Active

    resume = threading.Event()
    item = Active("c" * 32, "tiktok", "fixture", "instant", datetime.now(UTC), threading.Event())
    svc.recorder.active[item.id] = item
    item.thread, svc._maint_thread, svc.recorder.ticker_thread = threads = [
        threading.Thread(target=resume.wait, args=(5,), name=name, daemon=True)
        for name in ("capture", "maintenance", "metrics")
    ]
    for thread in threads:
        thread.start()
    try:
        with ThreadPoolExecutor(1) as pool, caplog.at_level("ERROR"):
            task = pool.submit(svc._stop_workers, 3)
            assert item.stop.wait(1)
            assert svc._maint_stop.is_set() and svc.recorder.ticker_stop.is_set()
            deadline = time.monotonic() + 0.15
            assert item.stop.shutdown_deadline > deadline
            svc._worker_deadline = deadline
            svc.recorder.begin_shutdown(deadline)
            assert item.stop.shutdown_deadline == deadline
            assert item.stop.comment_shutdown_deadline == deadline
            task.result(1)
            assert svc._shutdown_incomplete and "maintenance" in caplog.text and "metrics" in caplog.text
    finally:
        resume.set()
        for thread in threads:
            thread.join(1)


def test_web_loop_cancels_queued_work_and_reports_running(monkeypatch):
    import asyncio

    monkeypatch.setattr(server.os, "cpu_count", lambda: 1)
    release = threading.Event()
    entered = [threading.Event() for _ in range(5)]
    late = threading.Event()

    async def busy():
        loop = asyncio.get_running_loop()
        tasks = [asyncio.create_task(asyncio.to_thread(lambda e: (e.set(), release.wait(3)), event)) for event in entered]
        try:
            async with asyncio.timeout(1):
                while not all(e.is_set() for e in entered):
                    await asyncio.sleep(0.01)
            queued = asyncio.create_task(asyncio.to_thread(late.set))
            await asyncio.sleep(0)
            loop.workers.shutdown(wait=False, cancel_futures=True)
            with pytest.raises(asyncio.CancelledError):
                await queued
            assert loop.workers.remaining() == 5 and not late.is_set()
        finally:
            release.set()
            await asyncio.gather(*tasks)
        loop.workers.shutdown()
        assert not loop.workers.remaining() and not late.is_set()

    asyncio.run(busy(), loop_factory=server.ServiceSelectorLoop)


def test_stop_budget_never_exceeds_the_configured_boundary(svc, monkeypatch):
    seen = {}
    monkeypatch.setattr(svc.monitor, "stop", lambda: None)
    monkeypatch.setattr(svc.recorder, "shutdown", lambda timeout: seen.setdefault("recorder", timeout) and 0)
    monkeypatch.setattr(svc.subtitles, "stop", lambda timeout: 0)
    svc._stop_workers(budget=1.5)
    assert 0 < seen["recorder"] <= 1.5


def test_shutdown_signals_recordings_while_manual_stop_waits_for_db(svc, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    import sqlalchemy as sa

    from live_recorder_windows.capture import Broadcast
    from live_recorder_windows.database import broadcasts
    from live_recorder_windows.streamers import create_streamer

    manager = svc.recorder
    waiting = threading.Event()
    entered = {name: threading.Event() for name in ("tiktok", "twitcasting")}

    def receive(item, url):
        entered[item.platform].set()
        item.stop.wait(10)

    def observe(conn, cursor, statement, parameters, context, many):
        if statement == "BEGIN IMMEDIATE":
            waiting.set()

    monkeypatch.setattr(manager, "availability", lambda: (True, ""))
    monkeypatch.setattr(manager, "_require_twitcasting", lambda: None)
    monkeypatch.setattr(manager, "_run_tiktok", receive)
    monkeypatch.setattr(manager, "_run_twitcasting", receive)
    row = create_streamer(svc.engine, platform="twitcasting", identifier="loop_user")
    first = Broadcast("tiktok", "loop_user", "123", "fixture")
    workers = []
    try:
        instant = manager._reserve_instant("tiktok", first.account, "fixture", "instant", initial=first)
        workers.append(manager.active[instant["session_id"]])
        auto = manager.start_auto(Broadcast("twitcasting", "loop_user", "777", "fixture"), row["id"])
        workers.append(manager.active[auto["session_id"]])
        assert all(event.wait(3) for event in entered.values())
        with ThreadPoolExecutor(2) as pool:
            with svc.engine.connect() as writer:
                writer.exec_driver_sql("BEGIN IMMEDIATE")
                # 手動停止が録画ロックを取ってから、別接続の書込待ちに入る。
                sa.event.listen(svc.engine, "before_cursor_execute", observe, once=True)
                manual = pool.submit(manager.stop, workers[0].id)
                assert waiting.wait(2)
                shutdown = pool.submit(svc._stop_workers, 4)
                assert workers[1].stop.wait(1) and workers[0].stop.wait(1)
                assert not manual.done()
            assert manual.result(3)["state"] == "stopping"
            shutdown.result(5)
        assert not svc._shutdown_incomplete
        assert [item.stop.end_reason for item in workers] == ["manual_stop", "shutdown"]
        with svc.engine.connect() as db:
            assert db.scalar(sa.select(broadcasts.c.auto_suppressed_reason)) == "manual_stop"
        assert all(not item.thread.is_alive() for item in workers)
    finally:
        for item in workers:
            item.stop.set()
            item.thread.join(3)


def test_shutdown_counts_each_released_worker_once(svc, monkeypatch):
    from live_recorder_windows.capture import Broadcast
    from live_recorder_windows.streamers import create_streamer

    manager = svc.recorder
    release = threading.Event()
    entered = {platform: threading.Event() for platform in ("tiktok", "twitcasting")}
    workers = {}

    def hold(item, error):
        workers[item.platform] = item
        entered[item.platform].set()
        release.wait(10)

    monkeypatch.setattr(manager, "availability", lambda: (True, ""))
    monkeypatch.setattr(manager, "_require_twitcasting", lambda: None)
    monkeypatch.setattr(manager, "_run_twitcasting", lambda *_: None)
    monkeypatch.setattr(manager, "_run_tiktok", lambda *_: None)
    monkeypatch.setattr(manager, "_record_health", hold)
    row = create_streamer(svc.engine, platform="twitcasting", identifier="loop_user")
    try:
        manager._reserve_instant("tiktok", "loop_user", "fixture", "instant")
        assert entered["tiktok"].wait(3)
        assert manager.start_auto(Broadcast("twitcasting", "loop_user", "777", "fixture"), row["id"])
        assert entered["twitcasting"].wait(3)
        assert not manager.active
        assert manager.shutdown(0) == 2
        assert all(not item.stop.is_set() for item in workers.values())
    finally:
        release.set()
        for item in list(workers.values()):
            item.thread.join(3)
    assert manager.shutdown(0) == 0


@pytest.mark.parametrize("fail_start", [False, True])
def test_shutdown_cancels_parallel_flv_probes_and_closes_admission(svc, monkeypatch, fail_start):
    manager = svc.recorder
    cancels = [threading.Event(), threading.Event()]
    probes = [threading.Thread(target=cancel.wait, args=(5,), daemon=True) for cancel in cancels]
    try:
        for probe, cancel in zip(probes, cancels, strict=True):
            assert manager._start_flv_probe(probe, cancel)
        if fail_start:
            start = threading.Thread.start

            def fail_recorder(thread):
                if thread.name == "stop-recorder":
                    raise RuntimeError("can't start new thread")
                start(thread)

            monkeypatch.setattr(threading.Thread, "start", fail_recorder)
        svc._stop_workers(2)
        assert svc._shutdown_incomplete is fail_start
        assert all(cancel.is_set() for cancel in cancels)
        assert not any(probe.is_alive() for probe in probes)
        late = threading.Thread(target=lambda: None)
        assert not manager._start_flv_probe(late, threading.Event())
        assert late.ident is None
    finally:
        for cancel in cancels:
            cancel.set()
        for probe in probes:
            if probe.ident is not None:
                probe.join(2)


@pytest.mark.serial
@pytest.mark.parametrize(("mode", "worker"), [
    ("short", "web"), ("session", "web"), ("shorten", "web"),
    ("short", "settings"), ("normal", "settings"), ("short", "health"), ("short", "recording"),
    ("shorten", "comments"), ("session", "fbns"),
    ("short", "metrics"), ("short", "nav"), ("short", "dashboard"), ("short", "sessions"), ("short", "error"),
    ("short", "anon_resolve"), ("short", "anon_save"),
    ("short", "voice_detail"), ("normal", "static_lookup"), ("short", "static_read"),
    ("shorten", "tiktok_dns"), ("short", "after_release"), ("short", "flv"),
])
def test_backend_exit_with_stalled_web_request(tmp_path, mode, worker):
    """実際の管理プロセスで同期HTTP処理が戻らなくても、停止と未回収を区別する。"""
    import subprocess
    import sys

    import httpx

    from live_recorder_windows.media import Job

    root = tmp_path / "web"
    port = _free_port()
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    child = """
import asyncio, sys, threading, time
from pathlib import Path
from live_recorder_windows import server
from live_recorder_windows.runtime import Target

root, mode, worker = sys.argv[1:]
startup = server.uvicorn.Server.startup
async def ready(self, sockets=None):
    await startup(self, sockets=sockets)
    assert self.started
    (Path(root) / "listening").touch(exist_ok=False)
server.uvicorn.Server.startup = ready
init = server.Service.__init__
def setup(self, *args, **kwargs):
    init(self, *args, **kwargs)
    assert not self.allow_external
    if mode == "short":
        self.settings["runtime"]["force_stop_boundary_seconds"] = 0.6
    if mode == "normal":
        self.settings["runtime"]["shutdown_timeout_seconds"] = 1.5
    self.models.trigger_eager_on_startup = lambda: None
    self.subtitles.start = lambda: None
    def notified():
        print("notified", time.monotonic(), flush=True)
        (Path(root) / "notified").touch()
        if mode == "session" and worker == "web":
            time.sleep(14)
    self.voices.stop = notified
    event = threading.Event()
    self._stop_file_requested = event.is_set
    def stalled():
        print("entered", time.monotonic(), flush=True)
        if mode == "session":
            self._session_stop.set()
        else:
            event.set()
        if mode == "shorten":
            time.sleep(0.35)
            self._session_stop.set()
        time.sleep(14)
    if worker == "after_release":
        self.recorder.availability = lambda: (True, "")
        self.recorder._run_fixture = lambda *_: None
        def health(item, error):
            assert item.id not in self.recorder.active
            stalled()
        self.recorder._record_health = health
    if worker == "flv":
        from io import BytesIO
        from live_recorder_windows.flv_progress import FlvMonitor
        self.recorder.availability = lambda: (True, "")
        def record_flv(item, url):
            entered = threading.Event()
            def check(cancel):
                entered.set()
                assert cancel.wait(3)
                item.thread.join(3)
                assert not item.thread.is_alive() and item.id not in self.recorder.active
                stalled()
            monitor = FlvMonitor(BytesIO(), item.id, "attempt", 60, check)
            monitor.video.regular = monitor.audio.regular = 5
            monitor.video.tick, monitor.audio.tick, monitor.audio.elapsed_ms = 100, 120, 20000
            monitor.poll(0, 120, 120, item.stop)
            assert entered.wait(3)
            monitor.cancel_probe()
        self.recorder._run_tiktok = record_flv
    if worker == "settings":
        from live_recorder_windows.instagram_preparation import Preparation
        self.web.preparation = Preparation(self, None)
        self.web.preparation.status = stalled
    if worker in ("health", "metrics", "nav", "dashboard", "sessions", "error"):
        self.recorder.active_rows = stalled
    if worker == "voice_detail":
        from live_recorder_windows.webui.presenters import detail
        self.recorder.detail = lambda _: {"ended_at": "done", "segments": [
            {"state": "valid", "transcript_generation": "known", "id": "part"}]}
        detail.maint_svc.archive_delete_status = lambda *_: {}
        detail._recording_quality = self.web._recording_files = self.web._comment_activity = self.web.retitle_status = lambda _: None
        self.voices.segment_state = lambda _: stalled()
    if worker == "static_lookup":
        from starlette.staticfiles import StaticFiles
        StaticFiles.lookup_path = lambda *_: stalled()
    if worker == "static_read":
        import builtins, io
        original = io.open
        class SlowFile:
            def read(self, *args):
                stalled()
            def close(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
        def open_asset(path, *args, **kwargs):
            if str(path).endswith("favicon-monitoring.svg"):
                return SlowFile()
            return original(path, *args, **kwargs)
        builtins.open = io.open = open_asset
    if worker in ("recording", "comments", "anon_resolve", "anon_save", "tiktok_dns"):
        from live_recorder_windows import capture, recorder
        self.recorder.recording = Path(root) / "recordings"
        self.recorder.recording.mkdir(exist_ok=True)
        self.recorder.availability = lambda: (True, "")
        def record(*args, **kwargs):
            if worker == "recording":
                from live_recorder_windows.files import file_identity
                with args[4].open("xb") as raw:
                    raw.write(b"unfinished")
                kwargs["on_raw_ready"](file_identity(args[4]))
                stalled()
            else:
                args[6].wait(10)
        capture.record = record
        recorder._fixture_comments = lambda *_: stalled() if worker == "comments" else "complete"
        if worker == "tiktok_dns":
            import socket
            from types import SimpleNamespace
            from live_recorder_windows.tiktok import collect_tiktok_comments
            class Client:
                def on(self, event):
                    return lambda fn: fn
                async def start(self, **kwargs):
                    await asyncio.get_running_loop().getaddrinfo("fixture.invalid", 443)
                async def disconnect(self):
                    pass
            def collect(_, save, deadline, stop):
                original = socket.getaddrinfo
                socket.getaddrinfo = lambda host, *a, **kw: stalled() if host == "fixture.invalid" else original(host, *a, **kw)
                collect_tiktok_comments(capture.Broadcast("tiktok", "fixture", "123", ""), save, deadline, stop,
                    budget=SimpleNamespace(reserve=lambda *a, **kw: None), expires=time.time()+60, api_key=None,
                    settings=self.settings, client_factory=lambda *_: Client())
                return "complete"
            recorder._fixture_comments = collect
        if worker.startswith("anon_"):
            from live_recorder_windows import twitcasting as tc
            class Connection:
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *args):
                    pass
                async def recv(self):
                    return {"id":1, "isAnonymous":True, "author":{"name":"匿名コメント#99"}}
            tc.apply_anonymous_number = lambda *_: stalled()
            def collect(*args):
                tc.run_anonymous_ws_helper(self.engine, "s", "123", None, self.settings, args[-1],
                    resolve_fn=lambda _: stalled() if worker == "anon_resolve" else "local",
                    connect_fn=lambda _: Connection(), max_attempts=0)
                return "complete"
            recorder._fixture_comments = collect
    if worker == "fbns":
        import httpx
        from types import SimpleNamespace
        from aiograpi.realtime.fbns import FbnsClient
        from live_recorder_windows.instagram_connection import InstagramViewer
        viewer = InstagramViewer(hosts={"host.a_b":"100"}, expires=time.time()+120,
                                 http=httpx.MockTransport(lambda _: None))
        self.recorder.instagram = viewer
        def send():
            fake = SimpleNamespace(transport=SimpleNamespace(send=lambda packet: stalled()))
            with viewer._operation():
                viewer._runner.run(FbnsClient._send(fake, b"test"))
    @self.app.get("/slow")
    async def slow():
        if worker == "error":
            raise server.Rejected(404, "fixture")
        try:
            if worker == "flv":
                self.recorder._reserve_instant("tiktok", "loop_user", "fixture", "flv")
                return server.JSONResponse({}, status_code=503)
            if worker == "after_release":
                self.recorder._reserve_instant("fixture", "loopback", "fixture", "after-release")
                return server.JSONResponse({}, status_code=503)
            if worker in ("recording", "comments", "anon_resolve", "anon_save", "tiktok_dns"):
                self.recorder._reserve_instant("fixture", "loopback", "fixture", "stalled")
                await asyncio.Event().wait()
            else:
                await asyncio.to_thread(send if worker == "fbns" else stalled)
        finally:
            print("cancelled", time.monotonic(), flush=True)
server.Service.__init__ = setup
try:
    server.start(Target.resolve(Path(root)))
except RuntimeError as exc:
    if "Web" not in str(exc):
        raise
    print("unreclaimed", time.monotonic(), flush=True)
"""
    with subprocess.Popen([sys.executable, "-c", child, str(root), mode, worker], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, errors="replace") as proc:
        job = Job()
        try:
            job.attach(proc)
            until = time.monotonic() + 25
            while not (root / "listening").exists():
                if proc.poll() is not None:
                    pytest.fail(proc.stderr.read()[-900:])
                assert time.monotonic() < until
                time.sleep(0.05)
            with httpx.Client(trust_env=False, timeout=10) as client:
                check_stopping = mode == "session" and worker == "web"
                health_checked = False
                try:
                    path = {"settings": "/settings", "health": "/api/v1/health", "metrics": "/partials/live-metrics",
                            "nav": "/partials/shell/nav", "dashboard": "/api/v1/dashboard",
                            "sessions": "/api/v1/sessions", "voice_detail": "/partials/recordings/" + "a"*32,
                            "static_read": "/static/icons/favicon-monitoring.svg",
                            "static_lookup": "/static/icons/favicon-monitoring.svg"}.get(worker, "/slow")
                    base = f"http://127.0.0.1:{port}"
                    if check_stopping:
                        from concurrent.futures import ThreadPoolExecutor

                        with ThreadPoolExecutor(1) as pool:
                            request = pool.submit(client.get, base + path)
                            while not (root / "notified").exists():
                                assert time.monotonic() < until
                                time.sleep(0.02)
                            health = client.get(base + "/api/v1/health", timeout=1)
                            assert health.status_code == 503
                            state = health.json()
                            assert state["stopping"] and not state["ready"] and state["recording_count"] is None
                            assert state["processing_active"] is None
                            health_checked = True
                            assert request.result().status_code >= 500
                    else:
                        assert client.get(base + path).status_code >= 500
                except httpx.RemoteProtocolError:
                    pass
                assert health_checked == check_stopping
            output, error = proc.communicate(timeout=3)
            end = time.monotonic()
            times = {key: float(stamp) for key, stamp in (line.split() for line in output.splitlines())}
            assert proc.returncode == 0 and target.endpoint.exists(), error[-900:]
            assert times["notified"] - times["entered"] < 0.5
            if path == "/slow" and worker != "error":
                assert times["cancelled"] <= times["unreclaimed"]
            if worker == "recording":
                assert [p.read_bytes() for p in root.rglob("*.recording.part")] == [b"unfinished"]
            budget = {"short": 0.6, "normal": 1.5, "session": 5, "shorten": 5.35}[mode]
            assert budget - 0.2 <= times["unreclaimed"] - times["entered"] <= budget + 0.5
            assert end - times["entered"] < budget + 1.5
        finally:
            try:
                job.close()
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=5)


def test_maintenance_loop_notifies_on_deletion_and_survives_errors(svc, monkeypatch):
    svc.settings["maintenance"]["disk_check_interval_seconds"] = 1
    notified = []
    svc.events.notify = lambda *topics: notified.append(topics)
    results = iter([{"state": "completed", "deleted": 2, "deferred": 0}, RuntimeError("sweep failed"),
                    {"state": "held", "reason": "x", "deleted": 0, "deferred": 3}])

    def sweep(*_a, **_k):
        value = next(results, None)
        if value is None:
            svc._maint_stop.set()
            return {"state": "completed", "deleted": 0, "deferred": 0}
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(server, "run_retention_sweep", sweep)
    waits = {"n": 0}
    real_wait = svc._maint_stop.wait

    def fast_wait(_interval):
        waits["n"] += 1
        return real_wait(0)

    monkeypatch.setattr(svc._maint_stop, "wait", fast_wait)
    svc._maintenance_loop()
    assert ("history", "dashboard", "speech", "system") in notified  # 削除時
    assert ("dashboard", "system") in notified  # 保留へ遷移したとき
    assert waits["n"] >= 4 and svc.last_retention["state"] == "completed"


def test_start_refuses_when_pending_recovery_markers_exist(tmp_path):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, _free_port())
    target = Target.resolve(root)
    target.recovery_marker.write_bytes(json_bytes({"x": 1}))
    with pytest.raises(ValueError, match="未完了"):
        server.start(target)


def test_auto_restart_is_suppressed_after_a_deliberate_stop(tmp_path):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, _free_port())
    target = Target.resolve(root)
    target.maint_request_file.parent.mkdir(parents=True, exist_ok=True)
    target.maint_request_file.write_bytes(json_bytes({"kind": "restore", "project_root": str(target.root)}))
    with pytest.raises(ValueError, match="保守要求"):
        server.start(target, auto_restart=True)
    assert json.loads(target.maint_request_file.read_text(encoding="utf-8"))["kind"] == "restore"
