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


def test_stop_budget_never_exceeds_the_configured_boundary(svc, monkeypatch):
    seen = {}
    monkeypatch.setattr(svc.monitor, "stop", lambda: None)
    monkeypatch.setattr(svc.recorder, "shutdown", lambda timeout: seen.setdefault("recorder", timeout) and 0)
    monkeypatch.setattr(svc.subtitles, "stop", lambda timeout: 0)
    svc._stop_workers(budget=1.5)
    assert 0 < seen["recorder"] <= 1.5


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
