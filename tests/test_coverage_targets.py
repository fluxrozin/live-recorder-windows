"""未実行の分岐を、外部通信なしの専用領域で通す。"""

from __future__ import annotations

import json
import sys
import time
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from live_recorder_windows import cli, health, streamlink_child
from live_recorder_windows.capture import Broadcast, BroadcastIdentityConflict
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, open_database, segments, sessions
from live_recorder_windows.external import Budget, ExternalHeld
from live_recorder_windows.files import file_identity
from live_recorder_windows.maintenance import (
    RESTORE_MARKER,
    archive_delete_status,
    delete_archive,
    record_retention_approval,
    run_retention_sweep,
)
from live_recorder_windows.models import ModelManager
from live_recorder_windows.monitor import EndingTrack, MonitorScheduler, ProbeResult
from live_recorder_windows.recorder import Active, Events, Recorder
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.secrets_env import Secrets
from live_recorder_windows.server import Service
from live_recorder_windows.streamers import create_streamer
from live_recorder_windows.subtitles import SubtitlePipeline
from live_recorder_windows.tiktok import (
    TikTokCommentBuffer,
    _comment_from_event,
    explicit_age_restriction,
    parse_room_response,
    probe_room,
    record_tiktok_live,
)
from live_recorder_windows.twitcasting import record_live
from live_recorder_windows.web import monitor_badge, monitor_resolved


def _settings() -> dict:
    return read_toml(Path("config.toml"))[1]


def _dedicated(tmp_path: Path, port: int) -> tuple[Target, dict, Path]:
    root = tmp_path.resolve() / f"dedicated-{port}"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    recording.mkdir(parents=True, exist_ok=True)
    return target, settings, recording


class _Recorder:
    def __init__(self):
        self.active_item = None
        self.started: list = []
        self.stopped: list = []
        self.closed: list = []

    def find_active_for_account(self, _platform, _account):
        return self.active_item

    def open_session_id(self, _platform, _account, _external_id=None):
        return None

    def stop_internal(self, session_id, reason):
        self.stopped.append((session_id, reason))

    def close_open_session(self, session_id, reason, unconfirmed=False):
        self.closed.append((session_id, reason, unconfirmed))

    def start_auto(self, broadcast, streamer_id):
        self.started.append((broadcast.external_id, streamer_id))
        return {"session_id": "started", "state": "accepted"}


def test_cli_reads_and_writes_a_stopped_dedicated_root(tmp_path, capsys):
    root = tmp_path.resolve() / "cli"
    prepare_dedicated(Path.cwd(), root, 18181)
    args = ["--project-root", str(root)]
    assert cli.main([*args, "status", "--json"]) == 0
    assert '"state": "stopped"' in capsys.readouterr().out
    assert cli.main([*args, "url"]) == 1
    assert cli.main([*args, "backup", str(tmp_path / "backup.sqlite3")]) == 1
    assert cli.main([*args, "config", "validate"]) == 0
    assert cli.main([*args, "config", "list"]) == 0
    assert "server.web_port" in capsys.readouterr().out
    assert cli.main([*args, "config", "get", "logging.log_level"]) == 0
    assert cli.main([*args, "config", "set", "logging.log_level", "INFO"]) == 0
    assert cli.main([*args, "config", "show", "--effective", "--json"]) == 0
    assert cli.main([*args, "recovery", "inspect", "--json"]) == 0
    assert cli.main([*args, "recovery", "restore", "--confirm"]) == 1  # 復元要求が無い
    assert cli.main([*args, "config", "set", "logging.log_level", "NOPE"]) == 1
    assert cli.main([*args, "diagnose", "--json"]) in {0, 1, 2}


def test_room_parser_rejects_malformed_payloads_and_reads_start_time():
    assert parse_room_response("alice", 404, "text/html", b"").reason == "http_404"
    assert parse_room_response("alice", 200, "text/plain", b"{}").reason == "invalid_content_type_or_empty"
    assert parse_room_response("alice", 200, "application/json", b"").reason == "invalid_content_type_or_empty"
    assert parse_room_response("alice", 200, "application/json", b"[").reason == "invalid_json"
    assert parse_room_response("alice", 200, "application/json", b"[]").reason == "unexpected_payload_type"
    assert parse_room_response("alice", 200, "application/json", b"{}").reason == "missing_data_object"
    absent = parse_room_response(
        "alice", 200, "application/json",
        b'{"data":null,"extra":{},"message":"user_not_found","statusCode":19881007}',
    )
    assert absent.state == "UNKNOWN" and absent.reason == "user_not_found" and absent.backoff is True
    assert parse_room_response("alice", 200, "application/json", b'{"data":null,"message":"user_not_found","statusCode":1}').reason == "missing_data_object"
    assert parse_room_response("alice", 200, "application/json", b'{"data":null,"message":"nope","statusCode":19881007}').reason == "missing_data_object"
    assert parse_room_response("alice", 200, "application/json", b'{"data":{}}').reason == "missing_live_room"
    assert parse_room_response("alice", 200, "application/json", b'{"data":{"liveRoom":{"status":"2"}}}').reason == "invalid_room_status"
    started = int(datetime(2026, 11, 1, tzinfo=UTC).timestamp())
    body = json.dumps({"data": {"liveRoom": {
        "status": 2, "streamId": "stream-7", "roomId": "77", "title": "live", "startTime": started,
        "streamData": {"pull_data": {}},
    }}}).encode()
    live = parse_room_response("alice", 200, "application/json", body)
    assert live.state == "LIVE" and live.started_at is not None
    assert parse_room_response("alice", 200, "application/json", b'{"data":{"liveRoom":{"status":9}}}').reason == "unknown_status_9"
    nested = json.dumps({"data": {"liveRoom": {"status": 2, "streamData": {"pull_data": {"stream_data": "{"}}}}}).encode()
    assert parse_room_response("alice", 200, "application/json", nested).state == "UNKNOWN"
    assert monitor_badge("UNKNOWN", "user_not_found") == ("idle", "配信不可")
    assert monitor_badge("UNKNOWN", "missing_data_object") == ("warn", "状態不明")
    assert monitor_badge("OFFLINE", None) == ("idle", "オフライン")
    assert monitor_badge("LIVE", None) == ("live", "配信中")
    assert monitor_resolved("UNKNOWN", "user_not_found") is True
    assert monitor_resolved("UNKNOWN", "missing_data_object") is False
    assert monitor_resolved("ERROR", "user_not_found") is False


def test_probe_and_record_stop_before_opening_a_stream(tmp_path):
    target, settings, recording = _dedicated(tmp_path, 18182)
    settings["monitoring"]["tiktok_min_gap_seconds"] = 0
    calls = {"n": 0}

    class Response:
        def __init__(self, status, body=b""):
            self.status_code = status
            self.headers = {"Content-Type": "application/json", "Retry-After": "nope"}
            self.content = body

    class Client:
        def __init__(self, statuses):
            self.statuses = list(statuses)
            self.cookies = SimpleNamespace(clear=lambda: None)

        def get(self, *_args, **_kwargs):
            calls["n"] += 1
            status = self.statuses.pop(0)
            body = b'{"data":{"user":{"roomId":"0"}}}' if status == 200 else b""
            return Response(status, body)

        def close(self):
            return None

    budget = Budget(target.control / "external-budget.sqlite3", lock_path=target.control / "external.lock")
    probed = probe_room(Client([403, 429, 200]), budget, "alice", settings, expires=time.time() + 60)
    assert probed.state == "UNKNOWN" and probed.reason == "http_403_unconfirmed"
    engine = open_database(tmp_path / "tiktok.sqlite3", 5000)
    try:
        with pytest.raises(ExternalHeld):
            record_tiktok_live(
                target, settings, engine, recording, "alice", __import__("threading").Event(),
                "instant-1", "instant", None, 30, http_client=Client([403, 200]),
            )
        other = Broadcast("twitcasting", "alice", "movie", "live")
        with pytest.raises(ExternalHeld):
            record_tiktok_live(
                target, settings, engine, recording, "alice", __import__("threading").Event(),
                "instant-2", "instant", None, 30, initial_broadcast=other, http_client=Client([200]),
            )
    finally:
        engine.dispose()


def test_comment_identity_and_age_restriction_edges():
    buf = TikTokCommentBuffer("stream-1", "10")
    assert buf.verify("stream-1", "99") is False
    assert buf.rejected is True
    event = SimpleNamespace(
        common=SimpleNamespace(msg_id=0, create_time=1_730_000_000_000_000),
        user=SimpleNamespace(display_id="", nick_name=None, id=0),
        content="",
    )
    comment = _comment_from_event(event)
    assert comment.event_id.startswith("tt_") and comment.posted_at is not None

    class Age(Exception):
        pass

    Age.__name__ = "AgeRestrictedError"
    denied = Age("request params error")
    denied.response = {"prompts": "Request params error"}
    assert explicit_age_restriction(denied) is False
    allowed = Age("viewer is age restricted")
    allowed.response = {"age_restricted": True}
    assert explicit_age_restriction(allowed) is True


def test_twitcasting_record_rejects_before_the_api(tmp_path):
    target, settings, recording = _dedicated(tmp_path, 18183)
    engine = open_database(tmp_path / "tc.sqlite3", 5000)
    try:
        with pytest.raises(ExternalHeld):
            record_live(target, settings, engine, recording, "bad id", __import__("threading").Event(), "s", "instant", ("id", "secret"), 10)
        with pytest.raises(ExternalHeld):
            record_live(target, settings, engine, recording, "caster", __import__("threading").Event(), "s", "instant", ("", ""), 10)
    finally:
        engine.dispose()


def test_streamlink_child_rejects_urls_outside_the_allowed_hosts():
    with pytest.raises(ValueError):
        streamlink_child.copy_local_fixture("https://example.com/a.m3u8", 1)
    with pytest.raises(ValueError):
        streamlink_child.copy_twitcasting("http://example.com/user", "1", "best", 1)
    with pytest.raises(ValueError):
        streamlink_child.copy_tiktok("https://example.com/@alice/live", "best", 1)
    request = SimpleNamespace(url="https://127.0.0.1:9/playlist.m3u8")
    with pytest.raises(ValueError):
        streamlink_child.LoopbackAdapter(9).send(request)
    request.url = "http://127.0.0.1:8/playlist.m3u8"
    with pytest.raises(ValueError):
        streamlink_child.LoopbackAdapter(9).send(request)


def test_retention_sweep_holds_unapproved_and_deletes_an_expired_archive(tmp_path):
    control = tmp_path / "control"
    control.mkdir()
    settings = _settings()
    settings["storage"]["auto_delete_enabled"] = False
    engine = open_database(tmp_path / "sweep.sqlite3", 5000)
    try:
        assert run_retention_sweep(engine, control, settings, active_session_ids=set())["state"] == "disabled"
        settings["storage"]["auto_delete_enabled"] = True
        settings["storage"]["archive_retention_days"] = 7
        settings["storage"]["min_free_gib"] = 0
        (control / RESTORE_MARKER).write_text("{}", encoding="utf-8")
        assert run_retention_sweep(engine, control, settings, active_session_ids=set())["state"] == "held"
        (control / RESTORE_MARKER).unlink()
        assert run_retention_sweep(engine, control, settings, active_session_ids=set())["state"] == "held"

        record_retention_approval(control, True, 7, max_gib=0, min_gib=0)
        mp4 = tmp_path / "old.mp4"
        mp4.write_bytes(b"not-a-real-media")
        volume, file_id = file_identity(mp4)
        sid = "a" * 32
        ended = (datetime.now(UTC) - timedelta(days=40)).isoformat()
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:old", account="old", title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=ended, ended_at=ended,
                recording_state="valid", comment_state="complete", mode="auto", ended_unconfirmed=False,
            ))
            conn.execute(segments.insert().values(
                id=sid, session_id=sid, segment_no=1, state="valid",
                temporary_path=str(tmp_path / "missing.part"), path=str(mp4),
                volume_id=str(volume), file_id=str(file_id), size_bytes=mp4.stat().st_size,
                srt_state="none", speech_state="none", ass_state="none",
            ))
        result = run_retention_sweep(engine, control, settings, active_session_ids=set())
        assert result["state"] == "completed" and result["deleted"] == 1
        assert not mp4.exists()
        assert archive_delete_status(control, {"id": sid, "segments": []})["state"] == "deleted"
        with pytest.raises(LookupError):
            delete_archive(engine, control, sid, active_session_ids=set())
    finally:
        engine.dispose()


def test_monitor_starts_auto_recording_and_stops_a_different_live(tmp_path):
    engine = open_database(tmp_path / "monitor.sqlite3", 5000)
    try:
        created = create_streamer(engine, platform="tiktok", identifier="@alice_cov", display_name="A")
        recorder = _Recorder()
        monitor = MonitorScheduler(_settings(), engine, recorder, Events())
        row = {
            "platform": "tiktok", "normalized_id": created["normalized_id"], "id": created["id"],
            "monitoring_enabled": True, "recording_enabled": True,
        }
        live = ProbeResult("LIVE", Broadcast(
            "tiktok", created["normalized_id"], "stream-1", "live", room_id="77", id_kind="stream",
        ))
        monitor._handle_state(row, live, time.monotonic())
        assert recorder.started == [("stream-1", created["id"])]

        active = Active("b" * 32, "tiktok", created["normalized_id"], "auto", datetime.now(UTC), __import__("threading").Event())
        active.external_id = "stream-1"
        active.room_id = "77"
        active.initial_broadcast = live.broadcast
        recorder.active_item = active
        other = ProbeResult("LIVE", Broadcast(
            "tiktok", created["normalized_id"], "stream-2", "live", room_id="88", id_kind="stream",
        ))
        monitor._handle_state(row, other, time.monotonic())
        assert recorder.stopped[-1] == (active.id, "broadcast_ended")

        restricted = ProbeResult("RESTRICTED", live.broadcast)
        active.initial_broadcast = other.broadcast
        with pytest.raises(BroadcastIdentityConflict):
            monitor._handle_state(row, restricted, time.monotonic())
        active.initial_broadcast = None
        monitor._handle_state(row, restricted, time.monotonic())
        assert recorder.stopped[-1] == (active.id, "restricted")

        grace = monitor.settings["monitoring"]["end_grace_seconds"]
        now = time.monotonic()
        monitor._handle_state(row, ProbeResult("OFFLINE"), now)
        assert active.id in monitor._ending
        monitor._handle_state(row, ProbeResult("OFFLINE"), now + grace + 1)
        assert recorder.stopped[-1] == (active.id, "broadcast_ended")
        assert isinstance(monitor._ending.get(active.id), EndingTrack) or active.id not in monitor._ending
    finally:
        engine.dispose()


def test_recorder_skips_auto_start_and_recovers_an_open_session(tmp_path):
    target, settings, recording = _dedicated(tmp_path, 18184)
    settings["recording"]["max_concurrent_recordings"] = 1
    engine = open_database(tmp_path / "recorder.sqlite3", 5000)
    try:
        settings["runtime"]["disable_scheduler"] = False
        recorder = Recorder(target, settings, engine, recording, Secrets(target.root), Events())
        sid = "c" * 32
        streamer = create_streamer(engine, platform="tiktok", identifier="held", monitoring_enabled=True, recording_enabled=True)
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:held", account="held", title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=datetime.now(UTC).isoformat(),
                recording_state="active", comment_state="active", mode="auto",
            ))
        assert recorder.recover_interrupted() == 1
        broadcast = Broadcast("tiktok", "held", "stream-held", "live", room_id="5", id_kind="stream")
        settings["runtime"]["disable_scheduler"] = True
        assert recorder.start_auto(broadcast, 1) is None
        settings["runtime"]["disable_scheduler"] = False
        recorder.recording = tmp_path / "missing-media"
        assert recorder.start_auto(broadcast, 1) is None
        recorder.recording = recording
        recorder.active["busy"] = Active("d" * 32, "tiktok", "other", "auto", datetime.now(UTC), __import__("threading").Event())
        assert recorder.start_auto(broadcast, 1) is None
        recorder.active.clear()
        recorder.active["same"] = Active("e" * 32, "tiktok", "held", "auto", datetime.now(UTC), __import__("threading").Event())
        assert recorder.start_auto(broadcast, 1) is None
        recorder.active.clear()
        assert recorder.start_auto(Broadcast("twitcasting", "caster", "movie", "live"), 1) is None
        assert recorder.start_auto(Broadcast("fixture", "loop", "x", "live"), 1) is None
        started = recorder.start_auto(broadcast, streamer["id"])
        assert started["state"] == "accepted"
        for _ in range(50):
            if started["session_id"] not in recorder.active:
                break
            time.sleep(0.05)
        assert recorder.failures
        events = Events()
        queue = events.subscribe()
        events._publish(("sessions",))
        assert queue.get_nowait() == ("sessions",)
        for _ in range(32):
            queue.put_nowait(("full",))
        events._publish(("dashboard",))
        assert queue.get_nowait() == ("*",)
        with pytest.raises(Exception):
            for _ in range(Events.MAX_SUBSCRIBERS):
                events.subscribe()
    finally:
        engine.dispose()


def test_model_download_promotes_files_and_keeps_the_previous_directory(tmp_path, monkeypatch):
    import hashlib

    from live_recorder_windows.models import ALLOWED_MODELS

    settings = _settings()
    events = Events()
    manager = ModelManager(tmp_path / "data", settings, Secrets(tmp_path), events, allow_download=False)
    monkeypatch.setitem(
        ALLOWED_MODELS["large-v3"],
        "sha256",
        {
            "model.bin": hashlib.sha256(b"model").hexdigest(),
            "config.json": hashlib.sha256(b"{}").hexdigest(),
        },
    )

    with pytest.raises(ValueError):
        manager.model_path("nope")
    with pytest.raises(PermissionError):
        manager.request_download("large-v3")
    assert manager.list_models()[0]["state"] == "failed"

    def download(repo_id, staging, _token):
        assert repo_id
        if download.missing:
            return "rev-missing"
        (staging / "model.bin").write_bytes(b"model")
        (staging / "config.json").write_text("{}", encoding="utf-8")
        return "rev-ok"

    download.missing = True
    manager.allow_download = True
    manager.download_fn = download
    accepted = manager.request_download("large-v3")
    assert accepted["state"] == "downloading"
    manager._threads["large-v3"].join(10)
    assert manager.list_models()[0]["state"] == "failed"

    download.missing = False
    manager.request_download("large-v3")
    manager._threads["large-v3"].join(10)
    assert manager.is_ready("large-v3")
    manager._run_download("large-v3")
    assert manager.read_manifest("large-v3")["revision"] == "rev-ok"
    assert manager.request_download("large-v3")["state"] == "ready"


def test_failed_speech_is_queued_again_without_starting_inference(tmp_path):
    engine = open_database(tmp_path / "speech.sqlite3", 5000)
    try:
        sid = "f" * 32
        now = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:speech", account="speech", title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=now, ended_at=now,
                recording_state="valid", comment_state="complete", mode="auto",
            ))
            conn.execute(segments.insert().values(
                id="seg-failed", session_id=sid, segment_no=1, state="valid",
                temporary_path=str(tmp_path / "missing.part"), path=str(tmp_path / "missing.mp4"),
                speech_state="failed", ass_state="none", srt_state="none",
            ))
        pipe = SubtitlePipeline(engine, _settings(), SimpleNamespace(is_ready=lambda _name: False), Events())
        assert pipe.retry_failed_speech()["queued"] == 1
        assert pipe.retry_failed_speech()["queued"] == 0
    finally:
        engine.dispose()


def test_speech_worker_rejects_arguments_and_empty_audio(tmp_path, monkeypatch):
    import live_recorder_windows.speech_worker as worker

    monkeypatch.setattr(sys, "argv", ["speech_worker"])
    assert worker.main() == 2

    wav = tmp_path / "empty.wav"
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=lambda *a, **k: object()))
    # main() は HF の環境変数を設定・削除する。後続の試験へ漏らさないよう、元の値へ戻す対象に登録する。
    for key in ("HF_HUB_OFFLINE", "HF_HOME", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "LIVE_RECORDER_HF_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(sys, "argv", ["speech_worker", str(wav), str(tmp_path), "ja", "cpu", "int8", "{}"])
    assert worker.main() == 0


def test_streamer_api_rejects_incomplete_changes(tmp_path):
    target, settings, recording = _dedicated(tmp_path, 18185)
    data, state, _recording = target.directories(settings)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{settings['server']['web_port']}")
        headers = {"X-CSRF-Token": service.csrf, "Origin": f"http://127.0.0.1:{settings['server']['web_port']}"}
        assert client.post("/api/v1/streamers", json={}, headers=headers).status_code == 422
        assert client.patch("/api/v1/streamers/1", json={}, headers=headers).status_code == 422
        assert client.patch("/api/v1/streamers/999999", json={"display_name": "なし"}, headers=headers).status_code == 404
    finally:
        engine.dispose()


def test_health_endpoint_reports_recording_warnings_and_withholds_them_during_shutdown(tmp_path):
    target, settings, recording = _dedicated(tmp_path, 18185)
    data, state, _ = target.directories(settings)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        client = TestClient(service.app, base_url="http://127.0.0.1:18185")
        for _ in range(3):
            health.record(engine, "tiktok", "recording", False, "fixture failure")
            health.record(engine, "twitcasting", "comment", False, "fixture failure")

        service.last_heartbeat -= settings["runtime"]["heartbeat_unhealthy_seconds"]
        response = client.get("/api/v1/health")
        assert response.status_code == 200
        assert response.json()["streamlink_warning_services"] == ["tiktok"]
        assert response.json()["heartbeat_state"] == "unhealthy"

        service.stopping = True
        response = client.get("/api/v1/health")
        assert response.status_code == 503
        assert response.json()["streamlink_warning_services"] is None
        assert response.json()["recording_count"] is None
    finally:
        engine.dispose()


def test_live_metrics_keep_activity_badges_in_place():
    class Note:
        def __init__(self):
            self.sent = []

        def notify(self, *regions):
            self.sent.append(regions)

    events = Note()
    recorder = Recorder(None, None, None, Path("."), None, events)

    def row(**updates):
        base = {
            "id": "s1", "registered": True, "recording": True, "comment_state": "active",
            "stopping": False, "broadcast_id": 1, "broadcast_ended": False, "title": "live",
            "size_bytes": 10, "comments": 1,
        }
        base.update(updates)
        return base

    recorder._notify_live_changes([row()])
    assert events.sent == [("sessions", "streamers")]
    recorder._notify_live_changes([row(size_bytes=99)])
    assert events.sent[-1] == ("metrics",)
    recorder._notify_live_changes([row(size_bytes=99, comments=4)])
    assert events.sent[-1] == ("metrics", "comments")
    recorder._notify_live_changes([row(size_bytes=120, comments=4, title="next")])
    assert events.sent[-1] == ("sessions",)
    recorder._notify_live_changes([row(size_bytes=120, comments=4, title="next", stopping=True)])
    assert events.sent[-1] == ("sessions", "streamers")
    recorder._notify_live_changes([row(size_bytes=120, comments=4, title="next", stopping=True)])
    assert len(events.sent) == 5
    # 重複だけを受けたとき：サイズ・保存件数は変わらず、内訳（受信・重複除外・最終受信）だけが変わる。
    dup = {"comment_received": 7, "comment_duplicates": 3, "comment_last_received_at": "2026-12-06T03:12:35+00:00"}
    recorder._notify_live_changes([row(size_bytes=120, comments=4, title="next", stopping=True, **dup)])
    assert events.sent[-1] == ("metrics",)
    recorder._notify_live_changes([row(size_bytes=120, comments=4, title="next", stopping=True, **dup)])
    assert len(events.sent) == 6
    recorder._notify_live_changes([row(recording=False, recording_phase="saving")])
    recorder._notify_live_changes([row(recording=False, recording_phase="reconnecting")])
    assert events.sent[6:] == [("sessions", "streamers")] * 2

    root = Path(__file__).parents[1] / "src" / "live_recorder_windows" / "webui" / "templates" / "app"
    live = (root / "partials" / "home_live.html").read_text(encoding="utf-8")
    # 録画とコメントは独立の列。サイズ・件数は数値の更新（metrics）で入れ替え、行は作り直さない
    assert "l.recording.label" in live and "l.comment.label" in live
    assert 'data-live-size="{{ l.id }}"' in live and 'data-live-comments="{{ l.id }}"' in live
    home = (root / "pages" / "home.html").read_text(encoding="utf-8")
    assert 'data-region="live-metrics" data-src="/partials/live-metrics" data-on="metrics" data-json' in home
    assert 'data-region="live" data-src="/partials/dashboard/live" data-on="sessions dashboard"' in home
    # ホームの数値更新（metrics）は録画中の行を作り直さない。注意の区画は録画中の変化でも読み直す
    assert 'data-region="kpi"' not in home and 'data-region="side"' not in home
    assert 'data-on="system dashboard speech settings streamers history sessions"' in home
    assert "metrics" not in home.split('data-region="live"', 1)[1].split(">", 1)[0]
    # 録画詳細・字幕も数値更新では区画を読み直さず、サイズ・件数の文字だけを書き換える
    detail = (root / "pages" / "recording.html").read_text(encoding="utf-8")
    assert 'data-region="recording" data-src=' in detail and "data-live-comments" not in detail
    assert all("metrics" not in part.split(">", 1)[0] for part in detail.split('data-region="')[2:])
    overview = (root / "partials" / "recording_overview.html").read_text(encoding="utf-8")
    assert 'data-live-comments="{{ s.id }}"' in overview and "session_badges" not in overview
    timeline = (root / "pages" / "timeline.html").read_text(encoding="utf-8")
    assert "data-on=\"speech history comments{{ ' sessions' if not seg_mode }}\"" in timeline
    assert "metrics" not in timeline

def test_recovery_preserves_monitored_instant_mode_and_closes_unmonitored(tmp_path, monkeypatch):
    target, settings, recording = _dedicated(tmp_path, 18186)
    settings["runtime"]["disable_scheduler"] = False
    engine = open_database(tmp_path / "resume-instant.sqlite3", 5000)
    try:
        recorder = Recorder(target, settings, engine, recording, Secrets(target.root), Events())
        recorder.ready_media = True
        registered = create_streamer(engine, platform="tiktok", identifier="watched", recording_enabled=False)
        now = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            for account, streamer_id in (("watched", registered["id"]), ("unwatched", None)):
                bid = conn.execute(broadcasts.insert().values(
                    platform="tiktok", external_id=f"stream:{account}", account=account, streamer_id=streamer_id,
                )).inserted_primary_key[0]
                conn.execute(sessions.insert().values(id=account, broadcast_id=bid, mode="instant", started_at=now,
                                                    recording_state="active", comment_state="active"))
        assert recorder.recover_interrupted() == 2
        with engine.connect() as conn:
            modes = {row.id: row for row in conn.execute(sessions.select())}
        assert modes["watched"].ended_at is None
        assert modes["unwatched"].ended_at is not None and modes["unwatched"].ended_unconfirmed
        resumed = []
        monkeypatch.setattr(recorder, "_run_tiktok", lambda item, _url: resumed.append((item.id, item.mode)))
        accepted = recorder.start_auto(
            Broadcast("tiktok", "watched", "watched", "", id_kind="stream"), registered["id"], resume_instant=True,
        )
        assert accepted["session_id"] == "watched" and accepted["mode"] == "instant"
        deadline = time.monotonic() + 2
        while recorder.active and time.monotonic() < deadline:
            time.sleep(0.01)
        assert resumed == [("watched", "instant")] and not recorder.active
        recorder.close_unmonitored_instant("tiktok", "watched")
        with engine.connect() as conn:
            closed = conn.execute(sessions.select().where(sessions.c.id == "watched")).one()
            assert closed.ended_at is not None and closed.ended_unconfirmed
    finally:
        engine.dispose()


def test_instant_retarget_holds_admission_until_active_id_is_updated(tmp_path, monkeypatch):
    import threading

    from live_recorder_windows.capture import run_capture

    target, settings, recording = _dedicated(tmp_path, 18186)
    engine = open_database(tmp_path / "instant-admission.sqlite3", 5000)
    recorder = Recorder(target, settings, engine, recording, Secrets(target.root), Events())
    stamp = datetime.now(UTC)
    item = Active("request", "fixture", "loopback", "instant", stamp, threading.Event())
    recorder.active[item.id] = item
    attempted = threading.Event()
    closed = threading.Event()
    while_retargeting = []
    still_open = []
    worker = None

    def converge():
        attempted.set()
        recorder.close_unmonitored_instant("fixture", "loopback")
        closed.set()

    def retarget(session_id):
        nonlocal worker
        worker = threading.Thread(target=converge)
        worker.start()
        assert attempted.wait(1)
        while_retargeting.append(closed.wait(0.05))
        recorder._retarget(item, session_id)

    def empty_record(*_args, **_kwargs):
        assert closed.wait(2)
        with engine.connect() as conn:
            still_open.append(conn.execute(sessions.select().where(sessions.c.id == "parked")).one().ended_at is None)
        return None

    try:
        with engine.begin() as conn:
            bid = conn.execute(broadcasts.insert().values(
                platform="fixture", external_id="same", account="loopback",
            )).inserted_primary_key[0]
            conn.execute(sessions.insert().values(id="parked", broadcast_id=bid, mode="instant", started_at=stamp.isoformat(),
                                                recording_state="held", comment_state="failed"))
        monkeypatch.setattr("live_recorder_windows.capture.record", empty_record)
        recorder._guard(item, lambda current, url: run_capture(
            engine, settings, recording, Broadcast("fixture", "loopback", "same", ""),
            url, "best", 5, lambda *_: "complete", current.stop, identifier=current.id, on_session_id=retarget,
        ), "hls://127.0.0.1/unused.m3u8")
        assert while_retargeting == [False] and still_open == [True]
    finally:
        if worker is not None:
            worker.join(2)
        engine.dispose()


def test_manual_stop_is_durable_while_worker_is_still_reserved(tmp_path):
    import threading

    target, settings, recording = _dedicated(tmp_path, 18186)
    engine = open_database(tmp_path / "manual-stop.sqlite3", 5000)
    try:
        recorder = Recorder(target, settings, engine, recording, Secrets(target.root), Events())
        now = datetime.now(UTC)
        item = Active("s", "tiktok", "close", "auto", now, threading.Event())
        with engine.begin() as conn:
            bid = conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:close", account="close", title="",
            )).inserted_primary_key[0]
            conn.execute(sessions.insert().values(id=item.id, broadcast_id=bid, started_at=now.isoformat(),
                                                recording_state="active", comment_state="active", mode="auto"))
        recorder.active[item.id] = item
        assert recorder.stop(item.id)["state"] == "stopping"
        assert recorder.active[item.id] is item
        with engine.connect() as conn:
            assert conn.execute(sessions.select()).one().manual_stop is True
            assert conn.execute(broadcasts.select()).one().auto_suppressed_reason == "manual_stop"
    finally:
        engine.dispose()


def test_open_sessions_close_and_the_metrics_ticker_stops(tmp_path):
    import os
    import threading

    from live_recorder_windows.runtime import _request_stop, is_owned_process_alive

    target, settings, recording = _dedicated(tmp_path, 18186)
    engine = open_database(tmp_path / "close.sqlite3", 5000)
    try:
        recorder = Recorder(target, settings, engine, recording, Secrets(target.root), Events())
        now = datetime.now(UTC).isoformat()
        open_id, saved_id, pending = "a" * 32, "b" * 32, "c" * 32
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:close", account="close", title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=open_id, broadcast_id=bid, started_at=now, recording_state="active",
                comment_state="active", mode="auto", comment_saved=0,
            ))
            conn.execute(sessions.insert().values(
                id=saved_id, broadcast_id=bid, started_at=now, recording_state="active",
                comment_state="active", mode="auto", comment_saved=3,
            ))
            conn.execute(segments.insert().values(
                id=pending, session_id=open_id, segment_no=1, state="pending",
                temporary_path=str(tmp_path / "pending.part"),
            ))
        assert recorder.close_open_session("missing-session", reason="broadcast_ended") is False
        assert recorder.close_open_session(open_id, reason="broadcast_ended", unconfirmed=True) is True
        assert recorder.close_open_session(saved_id, reason="restricted") is True
        with engine.connect() as conn:
            closed = conn.execute(sessions.select().where(sessions.c.id == open_id)).one()
            kept = conn.execute(sessions.select().where(sessions.c.id == saved_id)).one()
            part = conn.execute(segments.select().where(segments.c.id == pending)).one()
        assert closed.comment_state == "failed" and closed.ended_unconfirmed is True
        assert kept.comment_state == "partial" and kept.end_reason == "restricted"
        assert part.state == "held"
        assert recorder.close_open_session(open_id, reason="broadcast_ended") is False

        assert is_owned_process_alive({"pid": 0}) == (False, None)
        assert is_owned_process_alive({"pid": os.getpid(), "pid_created_at": 1}) == (False, None)
        _request_stop(target, "instance-1")
        _request_stop(target, "instance-1")
        with pytest.raises(ValueError):
            _request_stop(target, "instance-2")

        recorder.start_ticker()
        time.sleep(0.6)
        part_path = tmp_path / "live.part"
        part_path.write_bytes(b"x" * 10)
        item = Active(open_id, "tiktok", "close", "auto", datetime.now(UTC), threading.Event())
        recorder.active[item.id] = item
        with engine.begin() as conn:
            conn.execute(segments.insert().values(
                id="live-part", session_id=saved_id, segment_no=1, state="pending",
                temporary_path=str(part_path),
            ))
        time.sleep(0.6)
        part_path.write_bytes(b"x" * 20)
        time.sleep(0.6)
        assert recorder.active_rows()

        def _linger():
            time.sleep(0.2)

        worker = threading.Thread(target=_linger)
        worker.start()
        item.thread = worker
        recorder.shutdown(timeout=2)
        worker.join(2)
        assert not worker.is_alive()
    finally:
        engine.dispose()


def test_retention_capacity_pressure_defers_comment_only_archives(tmp_path, monkeypatch):
    import copy

    from live_recorder_windows import maintenance
    from live_recorder_windows.files import session_work_lock
    from live_recorder_windows.maintenance import _capacity_pressure, _check_archive_media, record_deleted_archive

    control = tmp_path / "control"
    control.mkdir()
    settings = copy.deepcopy(_settings())
    settings["storage"]["auto_delete_enabled"] = True
    settings["storage"]["archive_retention_days"] = 0
    settings["storage"]["min_free_gib"] = 1_000_000
    settings["paths"]["recording_root"] = str(tmp_path)
    engine = open_database(tmp_path / "capacity.sqlite3", 5000)
    try:
        assert _capacity_pressure(engine, settings) == ("free", tmp_path.stat().st_dev)
        loose = copy.deepcopy(settings)
        loose["storage"]["min_free_gib"] = 0
        assert _capacity_pressure(engine, loose) == (None, None)
        missing = copy.deepcopy(loose)
        missing["paths"]["recording_root"] = str(tmp_path / "missing-root")
        assert _capacity_pressure(engine, missing) == (None, None)

        record_retention_approval(control, True, 0, max_gib=0, min_gib=1_000_000)
        ended = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        older = (datetime.now(UTC) - timedelta(days=5)).isoformat()
        active_id, comment_id, video_id = "d" * 32, "e" * 32, "f" * 32
        mp4 = tmp_path / "kept.mp4"
        mp4.write_bytes(b"capacity-media")
        volume, file_id = file_identity(mp4)
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:capacity", account="capacity", title="",
            )).inserted_primary_key[0])
            for sid, when in ((active_id, older), (comment_id, ended), (video_id, datetime.now(UTC).isoformat())):
                conn.execute(sessions.insert().values(
                    id=sid, broadcast_id=bid, started_at=when, ended_at=when,
                    recording_state="valid", comment_state="complete", mode="auto", ended_unconfirmed=False,
                ))
            conn.execute(segments.insert().values(
                id=video_id, session_id=video_id, segment_no=1, state="valid",
                temporary_path=str(tmp_path / "capacity.part"), path=str(mp4),
                volume_id=str(volume), file_id=str(file_id), size_bytes=mp4.stat().st_size,
                srt_state="none", speech_state="none", ass_state="none",
            ))
        with monkeypatch.context() as isolated:
            isolated.setattr(maintenance, "_capacity_pressure", lambda *_: ("free", volume + 1))
            result = run_retention_sweep(engine, control, settings, active_session_ids={active_id})
            assert result["deleted"] == 0 and mp4.exists()
        result = run_retention_sweep(engine, control, settings, active_session_ids={active_id})
        assert result["state"] == "held" and result["deleted"] == 1 and result["deferred"] >= 2
        assert not mp4.exists()

        assert _check_archive_media({"path": ""}) == "none"
        assert _check_archive_media({"path": str(tmp_path / "absent.mp4")}) == "absent"
        assert _check_archive_media({"path": r"\\server\share\a.mp4"}) == "unknown"
        media_id = "2" * 32
        record_deleted_archive(control, media_id, "tiktok", "capacity", phase="started")
        present = tmp_path / "present.mp4"
        present.write_bytes(b"present")
        present_volume, present_file = file_identity(present)
        parts = [
            {"path": "", "state": "valid"},
            {"path": str(tmp_path / "gone.mp4"), "state": "valid"},
            {"path": str(present), "volume_id": str(present_volume), "file_id": str(present_file), "state": "valid"},
            {"path": str(present), "volume_id": "1", "file_id": "1", "state": "valid"},
        ]
        status = archive_delete_status(control, {
            "id": media_id, "active": False, "ended_at": ended, "segments": parts,
        })
        assert status["state"] == "incomplete"
        assert [part["deletion_media"] for part in parts] == ["none", "absent", "verified", "unknown"]

        import threading
        held = threading.Event()
        release = threading.Event()

        def _hold():
            lock = session_work_lock(media_id)
            lock.acquire()
            held.set()
            release.wait(5)
            lock.release()

        thread = threading.Thread(target=_hold)
        thread.start()
        assert held.wait(2)
        running = archive_delete_status(control, {
            "id": media_id, "active": False, "ended_at": ended, "segments": [],
        })
        release.set()
        thread.join(2)
        assert running["state"] == "running"
    finally:
        engine.dispose()


def test_parked_live_resumes_or_closes_when_auto_recording_is_blocked(tmp_path):
    import sqlalchemy as sa

    from live_recorder_windows.database import retry_budgets

    engine = open_database(tmp_path / "parked.sqlite3", 5000)
    try:
        created = create_streamer(engine, platform="tiktok", identifier="@parked_cov", display_name="P")
        recorder = _Recorder()
        same, other = "a" * 32, "b" * 32
        recorder.parked_same = same
        recorder.parked_any = other

        def open_session_id(_platform, _account, external_id=None):
            return recorder.parked_same if external_id is not None else recorder.parked_any

        recorder.open_session_id = open_session_id
        monitor = MonitorScheduler(_settings(), engine, recorder, Events())
        row = {
            "platform": "tiktok", "normalized_id": created["normalized_id"], "id": created["id"],
            "monitoring_enabled": False, "recording_enabled": True,
        }
        live = ProbeResult("LIVE", Broadcast(
            "tiktok", created["normalized_id"], "stream-parked", "live", room_id="77", id_kind="stream",
        ))
        monitor._handle_state(row, live, time.monotonic())
        assert recorder.closed[-1][:2] == (other, "broadcast_ended")
        assert recorder.started == []

        row["monitoring_enabled"] = True
        recorder.parked_any = same
        monitor._handle_state(row, live, time.monotonic())
        assert recorder.started == [("stream-parked", created["id"])]
        with engine.connect() as conn:
            bid = conn.scalar(sa.select(broadcasts.c.id))
        with engine.begin() as conn:
            conn.execute(broadcasts.update().where(broadcasts.c.id == bid).values(
                auto_suppressed_at=datetime.now(UTC).isoformat(), auto_suppressed_reason="manual_stop",
            ))
        monitor._handle_state(row, live, time.monotonic())
        assert recorder.closed[-1][:2] == (same, "manual_stop")

        now = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            conn.execute(broadcasts.update().where(broadcasts.c.id == bid).values(
                auto_suppressed_at=None, auto_suppressed_reason=None,
            ))
            conn.execute(retry_budgets.insert().values(
                owner_key=f"auto:{bid}:recording", job_kind="recording", max_attempts=3,
                initial_used=True, consumed=3, suppression_reason="retry_exhausted", updated_at=now,
            ))
        monitor._handle_state(row, live, time.monotonic())
        assert recorder.closed[-1][:2] == (same, "interrupted")

        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        with engine.begin() as conn:
            conn.execute(retry_budgets.update().where(retry_budgets.c.owner_key == f"auto:{bid}:recording").values(
                suppression_reason=None, next_allowed_at=future, updated_at=datetime.now(UTC).isoformat(),
            ))
        closed_before = len(recorder.closed)
        monitor._handle_state(row, live, time.monotonic())
        assert len(recorder.closed) == closed_before and len(recorder.started) == 1

        recorder.parked_any = same
        recorder.active_item = None
        monitor._handle_state(row, ProbeResult("RESTRICTED", live.broadcast), time.monotonic())
        assert recorder.closed[-1][:2] == (same, "restricted")
    finally:
        engine.dispose()


def test_record_live_rechecks_without_opening_a_stream(tmp_path, monkeypatch):
    import threading

    import live_recorder_windows.twitcasting as twitcasting
    from live_recorder_windows.capture import Comment
    from live_recorder_windows.twitcasting import ExternalHeld as Held
    from live_recorder_windows.twitcasting import LiveGrant, Restricted, probe_live, wait_twitcasting_api_gap

    target, settings, recording = _dedicated(tmp_path, 18187)
    now = time.time()
    valid = LiveGrant("caster", now + 120, 1, 5, True)
    with pytest.raises(Held):
        probe_live(SimpleNamespace(dedicated=False), valid)
    with pytest.raises(Held):
        probe_live(target, SimpleNamespace())
    for grant in (
        LiveGrant("caster", now + 120, 1, 5, False),
        LiveGrant("caster", float("inf"), 1, 5, True),
        LiveGrant("caster", now + 120, 0, 5, True),
        LiveGrant("caster", now + 120, 1, 4, True),
        LiveGrant("caster", now + 1, 1, 5, True),
        LiveGrant("..", now + 120, 1, 5, True),
    ):
        with pytest.raises(Held):
            probe_live(target, grant)
    target.endpoint.write_text("{}", encoding="utf-8")
    with pytest.raises(Held):
        probe_live(target, valid)
    target.endpoint.unlink()

    wait_twitcasting_api_gap(0)
    stop_gap = threading.Event()
    stop_gap.set()
    wait_twitcasting_api_gap(5, stop_gap)

    class _Adapter:
        mode = "ok"

        def current(self, _expiry):
            return Broadcast("twitcasting", "caster", "100", "title", platform_started_at=datetime.now(UTC).isoformat())

        def same_live(self, _movie, _expiry):
            if self.mode == "restricted":
                raise Restricted("restricted")
            if self.mode == "boom":
                raise RuntimeError("offline")
            return True

        def collect(self, _movie, save, _started, _deadline, _stop, engine=None, session_id=None):
            save([Comment("c1", "hello", "guest", datetime.now(UTC), is_anonymous=True)])
            return "complete"

    adapter = _Adapter()

    class _ImmediateThread:
        def __init__(self, target, args=(), kwargs=None, **_kwargs):
            self._target, self._args, self._kwargs = target, args, kwargs or {}

        def start(self):
            self._target(*self._args, **self._kwargs)

        def join(self, timeout=None):
            return None

    monkeypatch.setattr(twitcasting, "TwitCasting", lambda *_args, **_kwargs: adapter)
    monkeypatch.setattr(twitcasting.threading, "Thread", _ImmediateThread)
    monkeypatch.setattr(twitcasting, "run_anonymous_ws_helper", lambda *_args, **kwargs: kwargs["pending_numbers"].__setitem__("c1", 7))

    class _Stop(threading.Event):
        def __init__(self):
            super().__init__()
            self.reasons: list[str] = []

        def stop_session(self, reason):
            self.reasons.append(reason)
            self.set()

    stop = _Stop()
    saved: dict = {}

    def _run_capture(*args, **kwargs):
        recheck = kwargs["recheck_live"]
        assert recheck() is True
        adapter.mode = "boom"
        assert recheck() is None
        adapter.mode = "restricted"
        assert recheck() is False
        assert stop.reasons == ["restricted"]

        def _save(events):
            saved["number"] = events[0].anonymous_number
            return 1

        assert args[7](_save, time.monotonic() + 1, threading.Event()) == "complete"
        return "session", None

    monkeypatch.setattr(twitcasting, "run_capture", _run_capture)
    engine = open_database(tmp_path / "twitcasting.sqlite3", 5000)
    try:
        result = twitcasting.record_live(
            target, settings, engine, recording, "caster", stop, "c" * 32, "auto", ("client", "secret"), 30,
            http_client=object(), ws_url="ws://127.0.0.1/unused",
        )
    finally:
        engine.dispose()
    assert result == ("session", None)
    assert saved["number"] == 7


def test_capture_stops_when_the_recording_budget_is_already_full(tmp_path):
    import copy

    from live_recorder_windows.capture import check_capacity, run_capture

    settings = copy.deepcopy(_settings())
    settings["storage"]["min_free_gib"] = 0
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    engine = open_database(tmp_path / "capture.sqlite3", 5000)
    try:
        tight = copy.deepcopy(settings)
        tight["storage"]["min_free_gib"] = 1_000_000
        with pytest.raises(ValueError, match="空き容量"):
            check_capacity(engine, tight, recordings, 0)
        video = recordings / "budget.mp4"
        video.write_bytes(bytes(2048))
        volume, file_id = file_identity(video)
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="fixture", external_id="loop", account="loopback", title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id="9" * 32, broadcast_id=bid, started_at=datetime.now(UTC).isoformat(),
                ended_at=datetime.now(UTC).isoformat(), recording_state="valid", comment_state="complete", mode="instant",
            ))
            conn.execute(segments.insert().values(
                id="budget-full", session_id="9" * 32, segment_no=1, state="valid",
                temporary_path=str(tmp_path / "budget.part"), path=str(video), volume_id=str(volume), file_id=str(file_id),
                size_bytes=video.stat().st_size, srt_state="none", speech_state="none", ass_state="none",
            ))
        with pytest.raises(ValueError, match="書込済み映像データがありません"):
            run_capture(
                engine, settings, recordings, Broadcast("fixture", "loopback", "1", "短時間"),
                "hls://http://127.0.0.1/unused.m3u8", "best", 5, lambda _save, _deadline, _stop: "complete",
                __import__("threading").Event(),
            )
    finally:
        engine.dispose()


def test_speech_worker_reports_load_transcription_and_word_time_failures(tmp_path, monkeypatch):
    import io
    import os

    import live_recorder_windows.speech_worker as worker

    wav = tmp_path / "speech.wav"
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00" * 160)
    # VADは切る。本物の faster-whisper が読み込み済みだと、無音の入力は認識が呼ばれない。
    argv = ["speech_worker", str(wav), str(tmp_path), "ja", "cpu", "int8", '{"vad_filter": false}']
    touched = ("HF_HUB_OFFLINE", "HF_HOME", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "LIVE_RECORDER_HF_TOKEN", "PATH")
    before = {key: os.environ.get(key) for key in touched}
    stdout, stderr = io.BytesIO(), io.StringIO()

    class _Out:
        buffer = stdout

    class _Seg:
        def __init__(self, text, start, end, words=None):
            self.text, self.start, self.end, self.words = text, start, end, words
            self.compression_ratio = self.avg_logprob = self.no_speech_prob = 0.0

    class _Ready:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, _audio, **_options):
            return iter([_Seg("  ", 0.0, 1.0), _Seg("bad", "nope", 1.0), _Seg("hello", 0.0, 1.0)]), None

    def _words_fail(*_args):
        raise RuntimeError("words")

    class _LoadFail:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("load")

    class _TranscribeFail(_Ready):
        def transcribe(self, _audio, **_options):
            raise RuntimeError("transcribe")

    try:
        monkeypatch.setattr(sys, "stdout", _Out())
        monkeypatch.setattr(sys, "stderr", stderr)
        monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=_LoadFail))
        monkeypatch.setattr(sys, "argv", ["speech_worker", str(wav), str(tmp_path), "ja", "cuda", "int8", "{}"])
        assert worker.main() == 3
        monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=_TranscribeFail))
        monkeypatch.setattr(sys, "argv", argv)
        assert worker.main() == 1
        monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=_Ready))
        monkeypatch.setattr(worker, "_align_words", lambda _m, _a, segments, _l, _c: [[] for _ in segments])
        assert worker.main() == 0
        ready = json.loads(stdout.getvalue().decode("utf-8"))
        assert ready["word_timestamps"] == "unavailable" and ready["text_count"] == 2
        stdout.seek(0)
        stdout.truncate(0)
        monkeypatch.setattr(worker, "_align_words", _words_fail)
        assert worker.main() == 0
        skipped = json.loads(stdout.getvalue().decode("utf-8"))
        assert skipped["word_timestamps"] == "skipped"
    finally:
        for key, value in before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_speech_subprocess_stops_and_reads_worker_results(tmp_path, monkeypatch):
    import subprocess

    from live_recorder_windows.media import MediaInterrupted
    from live_recorder_windows.subtitles import SubtitlePipeline

    engine = open_database(tmp_path / "speech-sub.sqlite3", 5000)
    pipe = SubtitlePipeline(engine, _settings(), SimpleNamespace(
        is_ready=lambda _name: True, model_path=lambda _name: tmp_path / "model",
    ), Events())
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"unused")
    calls = {"n": 0}

    def extract(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise MediaInterrupted()

    tools = SimpleNamespace(extract_wav=extract)
    try:
        assert pipe._run_worker_subprocess(tools, video, "small", "ja", "cpu", "seg-1")[0] == "interrupted"
        pipe._stop.set()
        assert pipe._run_worker_subprocess(tools, video, "small", "ja", "cpu", "seg-2")[0] == "interrupted"
        pipe._stop.clear()

        scripts = iter((
            "import time; time.sleep(30)",
            "import json,sys; sys.stdout.buffer.write(json.dumps({'cues':[{'text':'a'}],'raw_cue_count':1,'text_count':1,'audio':'ok','word_timestamps':'unavailable'}).encode())",
            "import sys; sys.stderr.write('BLOCKED'); raise SystemExit(3)",
            "import sys; sys.stderr.write('FAILED'); raise SystemExit(1)",
            "import sys; sys.stdout.buffer.write(b'[]')",
            "import json,sys; sys.stdout.buffer.write(json.dumps({'cues':[],'raw_cue_count':1,'text_count':1,'audio':'ok'}).encode())",
            "import json,sys; sys.stdout.buffer.write(json.dumps({'cues':[],'raw_cue_count':0,'text_count':0,'audio':'empty'}).encode())",
        ))
        procs = []
        real_popen = subprocess.Popen

        class _PollStop:
            def __init__(self, proc):
                self._proc = proc

            def poll(self):
                pipe._stop.set()
                return self._proc.poll()

            def wait(self, timeout=None):
                return self._proc.wait(timeout)

            def kill(self):
                self._proc.kill()

            @property
            def returncode(self):
                return self._proc.returncode

            @property
            def _handle(self):
                return self._proc._handle

        def _popen(_cmd, *_args, **kwargs):
            code = next(scripts)
            proc = real_popen(
                [sys.executable, "-c", code], stdout=kwargs.get("stdout"), stderr=kwargs.get("stderr"),
                creationflags=kwargs.get("creationflags", 0),
            )
            procs.append(proc)
            return _PollStop(proc) if code.startswith("import time") else proc

        monkeypatch.setattr("live_recorder_windows.subtitles.subprocess.Popen", _popen)
        assert pipe._run_worker_subprocess(tools, video, "small", "ja", "cpu", "seg-3")[0] == "interrupted"
        pipe._stop.clear()
        completed = pipe._run_worker_subprocess(tools, video, "small", "ja", "cpu", "seg-4")
        assert completed[0] == "completed" and completed[2] == "word_timestamps_skipped"
        assert pipe._run_worker_subprocess(tools, video, "small", "ja", "cpu", "seg-5")[0] == "blocked"
        assert pipe._run_worker_subprocess(tools, video, "small", "ja", "cpu", "seg-6")[0] == "failed"
        assert pipe._run_worker_subprocess(tools, video, "small", "ja", "cpu", "seg-7")[2] == "音声認識の応答にcueがありません"
        assert pipe._run_worker_subprocess(tools, video, "small", "ja", "cpu", "seg-8")[2] == "raw_cues_dropped"
        assert pipe._run_worker_subprocess(tools, video, "small", "ja", "cpu", "seg-9")[2] == "empty_audio"
    finally:
        for proc in locals().get("procs", []):
            if proc.poll() is None:
                proc.kill()
                proc.wait(5)
        pipe._stop.set()
        engine.dispose()


def test_comment_srt_regeneration_publishes_an_empty_and_a_real_track(tmp_path):
    import subprocess

    import sqlalchemy as sa

    from live_recorder_windows.database import comments
    from live_recorder_windows.media import MediaTools
    from live_recorder_windows.subtitles import SubtitlePipeline

    tools = MediaTools.resolve()
    mp4 = tmp_path / "talk.mp4"
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=10", "-t", "0.4",
        "-c:v", "libx264", str(mp4),
    ], check=True, timeout=20)
    volume, file_id = file_identity(mp4)
    started = datetime.now(UTC).replace(microsecond=0).isoformat()
    engine = open_database(tmp_path / "srt.sqlite3", 5000)
    try:
        held_id, bad_id, good_id, sid = "held-seg", "bad-ident", "good-seg", "a" * 32
        bad_mp4 = tmp_path / "bad.mp4"
        bad_mp4.write_bytes(mp4.read_bytes())
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:srt", account="srt", title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=started, ended_at=started,
                recording_state="valid", comment_state="complete", mode="auto",
            ))
            conn.execute(segments.insert().values(
                id=held_id, session_id=sid, segment_no=3, state="valid",
                temporary_path=str(tmp_path / "held.part"),
                speech_state="empty", srt_state="none", ass_state="none",
            ))
            conn.execute(segments.insert().values(
                id=bad_id, session_id=sid, segment_no=2, state="valid",
                temporary_path=str(tmp_path / "bad.part"), path=str(bad_mp4),
                volume_id="1", file_id="1", started_at=started, duration_ms=4000,
                speech_state="empty", srt_state="none", ass_state="none",
            ))
            conn.execute(segments.insert().values(
                id=good_id, session_id=sid, segment_no=1, state="valid",
                temporary_path=str(tmp_path / "good.part"), path=str(mp4),
                volume_id=str(volume), file_id=str(file_id), started_at=started, duration_ms=4000,
                size_bytes=mp4.stat().st_size, speech_state="empty", srt_state="none", ass_state="none",
            ))
            conn.execute(comments.insert().values(
                session_id=sid, event_id="c1", posted_at=started, received_at=started,
                author="viewer", body="こんにちは",
            ))
        pipe = SubtitlePipeline(engine, _settings(), SimpleNamespace(is_ready=lambda _name: False), Events())
        assert pipe.regenerate_comment_srt(held_id)["srt_state"] == "held"
        assert pipe.regenerate_comment_srt(bad_id)["srt_state"] == "failed"
        result = pipe.regenerate_comment_srt(good_id)
        assert result["srt_state"] == "valid"
        with engine.connect() as conn:
            ass_state = conn.scalar(sa.select(segments.c.ass_state).where(segments.c.id == good_id))
        assert ass_state == "none"
    finally:
        engine.dispose()


def test_owned_files_publish_replace_and_remove(tmp_path):
    from live_recorder_windows.files import (
        checked_local_path,
        overlaps,
        publish_new,
        remove_owned,
        replace_owned,
        require_ntfs,
        volume_mounted,
        write_new,
    )

    folder = tmp_path / "owned"
    folder.mkdir()
    destination = folder / "final.bin"
    write_new(destination, b"one")
    source = folder / "next.bin"
    source.write_bytes(b"two")
    with pytest.raises(ValueError):
        replace_owned(source, destination, (1, 1))
    replace_owned(source, destination, file_identity(destination))
    assert destination.read_bytes() == b"two" and not source.exists()
    identity = file_identity(destination)
    with pytest.raises(ValueError):
        remove_owned(destination, (1, 1))
    remove_owned(destination, identity)
    assert not destination.exists()

    source.write_bytes(b"three")
    with pytest.raises(ValueError):
        publish_new(source, source)
    with pytest.raises(ValueError):
        publish_new(source, folder / "nested" / "other.bin", expected_id=(1, 1))
    require_ntfs(folder)
    assert volume_mounted(folder) is True
    assert volume_mounted(Path(r"\\server\share\clip.mp4")) is False
    assert overlaps(folder, destination) is True
    with pytest.raises(ValueError):
        checked_local_path(Path("relative-file"))


def test_preroll_keeps_unrecognized_media(tmp_path):
    import subprocess
    import time as time_mod

    from live_recorder_windows.media import MediaTools
    from live_recorder_windows.twitcasting_preroll import analyse_head

    tools = MediaTools.resolve()
    text = tmp_path / "notes.txt"
    text.write_text("not media", encoding="utf-8")
    assert analyse_head(tools, text, time_mod.monotonic() + 10) == 0.0
    video = tmp_path / "head.mp4"
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=16x16:r=5", "-t", "0.4",
        "-c:v", "libx264", str(video),
    ], check=True, timeout=20)
    assert analyse_head(tools, video, time_mod.monotonic() + 15) == 0.0


def test_cli_restart_refuses_unknown_state_without_launching(tmp_path, monkeypatch, capsys):
    root = tmp_path.resolve() / "restart"
    prepare_dedicated(Path.cwd(), root, 18189)
    args = ["--project-root", str(root), "restart"]
    launched: list = []
    monkeypatch.setattr(cli, "status", lambda _target: ({"state": "unknown"}, None))
    assert cli.main(args) == 1
    assert "再起動できない状態です" in capsys.readouterr().err
    monkeypatch.setattr(cli, "status", lambda _target: ({"state": "running"}, None))
    monkeypatch.setattr(cli, "stop", lambda _target: {"state": "running"})
    assert cli.main(args) == 1
    monkeypatch.setattr(cli, "stop", lambda _target: {"state": "stopped"})
    monkeypatch.setattr("live_recorder_windows.server.start", lambda target, auto_restart=False: launched.append(target))
    monkeypatch.setattr(cli, "status", lambda _target: ({"state": "stopped"}, None))
    assert cli.main(args) == 0
    assert launched


def test_read_apis_cover_sessions_models_and_reconcile(tmp_path):
    import threading

    target, settings, recording = _dedicated(tmp_path, 18188)
    data, state, _recording = target.directories(settings)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{settings['server']['web_port']}")
        headers = {"X-CSRF-Token": service.csrf, "Origin": f"http://127.0.0.1:{settings['server']['web_port']}"}
        sid = "a" * 32
        active_id = "b" * 32
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:api", account="api", title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=datetime.now(UTC).isoformat(),
                ended_at=datetime.now(UTC).isoformat(), recording_state="valid", comment_state="complete", mode="auto",
            ))
        service.recorder.active[active_id] = Active(
            active_id, "tiktok", "api", "auto", datetime.now(UTC), threading.Event(),
        )
        assert client.get("/api/v1/health", headers=headers).status_code == 200
        assert client.get("/api/v1/sessions", headers=headers).status_code == 200
        assert client.get("/api/v1/sessions?platform=nope", headers=headers).status_code == 422
        assert client.get(f"/api/v1/sessions/{sid}", headers=headers).status_code == 200
        assert client.get(f"/api/v1/sessions/{active_id}", headers=headers).status_code == 200
        assert client.get("/api/v1/sessions/" + "c" * 32, headers=headers).status_code == 404
        assert client.get("/api/v1/speech", headers=headers).status_code == 200
        assert client.get("/api/v1/models", headers=headers).status_code == 200
        assert client.get("/api/v1/system", headers=headers).status_code == 200
        assert client.get("/api/v1/dashboard", headers=headers).status_code == 200
        assert client.get("/api/v1/diagnose", headers=headers).status_code == 200
        assert client.post("/api/v1/streamers/999999/check", headers=headers).status_code == 404
        assert client.post("/api/v1/segments/short/comment-srt", headers=headers).status_code == 405
        assert client.post(
            "/api/v1/segments/missingsegment/comment-sync", json={"sync_offset_ms": 999999999}, headers=headers,
        ).status_code == 422
        assert client.post("/api/v1/segments/missingsegment/speech", headers=headers).status_code == 404
        assert client.post("/api/v1/segments/missingsegment/ass", headers=headers).status_code == 404
        assert client.post("/api/v1/speech/retry-failed", headers=headers).status_code == 202
        assert client.post("/api/v1/models/not-a-model/download", headers=headers).status_code == 404
        assert client.post("/api/v1/sessions/instant", json={"url": "https://example.invalid"}, headers=headers).status_code == 422
        assert client.get("/api/v1/sessions/instant/not-an-id", headers=headers).status_code == 404
        assert client.post("/api/v1/sessions/not-an-id/stop", headers=headers).status_code == 405
        assert client.post("/api/v1/sessions/" + "d" * 32 + "/stop", headers=headers).status_code == 404
        assert client.post(f"/api/v1/sessions/{sid}/stop", headers=headers).json()["state"] == "finished"
        assert client.post(f"/api/v1/sessions/{active_id}/stop", headers=headers).status_code == 202
        assert client.post("/api/v1/storage/reconcile/cancel?run_id=nope", headers=headers).status_code == 422
        assert client.post("/api/v1/storage/reconcile", headers=headers).status_code == 202
        deadline = time.monotonic() + 15
        finished = None
        while time.monotonic() < deadline:
            result = client.get("/api/v1/storage/reconcile/latest", headers=headers).json()["result"]
            if result and result.get("state") != "running":
                finished = result
                break
            time.sleep(0.05)
        assert finished is not None
    finally:
        engine.dispose()


def test_stopping_service_rejects_mutations_and_secret_store_failure_is_503(tmp_path, monkeypatch):
    from live_recorder_windows.secrets_env import SecretUnavailable

    target, settings, recording = _dedicated(tmp_path, 18186)
    data, state, _ = target.directories(settings)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        port = settings["server"]["web_port"]
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{port}")
        headers = {"X-CSRF-Token": service.csrf, "Origin": f"http://127.0.0.1:{port}"}

        def unavailable(name, value):
            raise SecretUnavailable("DPAPI処理に失敗しました")

        monkeypatch.setattr(service.secrets, "write", unavailable)
        ref = next(iter(__import__("live_recorder_windows.secrets_env", fromlist=["ALL_LABELS"]).ALL_LABELS))
        for method, body in (("put", {"value": "dummy-value"}), ("delete", None)):
            response = getattr(client, method)(f"/api/v1/credentials/{ref}", headers=headers, **({"json": body} if body else {}))
            assert response.status_code == 503 and "dummy-value" not in response.text

        service.stopping = True
        blocked = client.post("/api/v1/sessions/instant", json={"url": "https://www.tiktok.com/@x/live", "request_id": "r" * 16}, headers=headers)
        assert blocked.status_code == 503 and "停止処理中" in blocked.text
        assert service.recorder.active == {}
        stopping = client.put(f"/api/v1/credentials/{ref}", json={"value": "dummy-value"}, headers=headers)
        assert stopping.status_code == 503 and "停止処理中" in stopping.text
    finally:
        engine.dispose()


def test_stop_file_read_tolerates_empty_or_broken_json(tmp_path):
    target, settings, recording = _dedicated(tmp_path, 18187)
    data, state, _ = target.directories(settings)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        stop_file = target.stop_file
        stop_file.parent.mkdir(parents=True, exist_ok=True)
        assert service._stop_file_requested() is False  # ファイル無し
        for content in ("", "{", "[1]", '{"instance_id": "other"}'):
            stop_file.write_text(content, encoding="utf-8")
            assert service._stop_file_requested() is False
        stop_file.write_text(json.dumps({"instance_id": service.instance_id}), encoding="utf-8")
        assert service._stop_file_requested() is True
    finally:
        engine.dispose()


def test_secret_write_environment_failure_is_503_but_invalid_input_stays_422(tmp_path, monkeypatch):
    from live_recorder_windows import secrets_env

    target, settings, recording = _dedicated(tmp_path, 18188)
    data, state, _ = target.directories(settings)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        port = settings["server"]["web_port"]
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{port}")
        headers = {"X-CSRF-Token": service.csrf, "Origin": f"http://127.0.0.1:{port}"}
        ref = next(iter(secrets_env.ALL_LABELS))
        # SIDを取得できない環境（whoami の出力が想定外）。入力ではなく環境の問題なので 503。
        monkeypatch.setattr(secrets_env.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=b"", returncode=0))
        broken = client.put(f"/api/v1/credentials/{ref}", headers=headers, json={"value": "dummy-value"})
        assert broken.status_code == 503 and "dummy-value" not in broken.text
        invalid = client.put(f"/api/v1/credentials/{ref}", headers=headers, json={"value": "bad\nvalue"})
        assert invalid.status_code == 422
    finally:
        engine.dispose()
