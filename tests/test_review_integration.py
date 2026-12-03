"""クロスレビュー統合修正の局所確認。実配信・実ブラウザ・実トレイは対象外。"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from live_recorder_windows import capture as capture_mod
from live_recorder_windows.capture import Broadcast, _LinkedStop
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.maintenance import diagnose
from live_recorder_windows.recorder import Active, Events, Recorder
from live_recorder_windows.retry_budget import list_gaps
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.secrets_env import Secrets
from live_recorder_windows.server import Service
from live_recorder_windows.subtitles import _owned_subtitle


def _dedicated(tmp_path: Path, port: int):
    root = tmp_path.resolve() / f"dedicated-{port}"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    recording.mkdir(parents=True, exist_ok=True)
    return target, settings, data, state, recording


def test_comment_stop_waits_for_broadcast_end_but_not_shutdown():
    outer = threading.Event()
    local = threading.Event()
    link = _LinkedStop(outer, local)
    outer.end_reason = "broadcast_ended"
    outer.set()
    assert link.is_set() is False
    outer.shutdown_deadline = time_marker()
    assert link.is_set() is True
    outer.shutdown_deadline = None
    outer.end_reason = "manual_stop"
    assert link.is_set() is True
    local.set()
    outer.clear()
    assert link.is_set() is True


def time_marker() -> float:
    return 1.0


def test_owned_subtitle_requires_the_recorded_generation(tmp_path):
    target = tmp_path / "cue.srt"
    target.write_text("1\n00:00:00,000 --> 00:00:01,000\nhello\n", encoding="utf-8")
    volume, file_id = file_identity(target)
    assert _owned_subtitle(str(target), volume, file_id) is True
    assert _owned_subtitle(str(target), volume, file_id + 1) is False
    assert _owned_subtitle(str(target), None, file_id) is False


def test_auto_hold_names_the_concurrency_skip(tmp_path):
    target, settings, _data, _state, recording = _dedicated(tmp_path, 18231)
    settings["recording"]["max_concurrent_recordings"] = 1
    settings["runtime"]["disable_scheduler"] = False
    engine = open_database(tmp_path / "holds.sqlite3", 5000)
    try:
        recorder = Recorder(target, settings, engine, recording, Secrets(target.root), Events())
        recorder.active["busy"] = Active("d" * 32, "tiktok", "other", "auto", datetime.now(UTC), threading.Event())
        broadcast = Broadcast("tiktok", "held", "stream:held", "live")
        assert recorder.start_auto(broadcast, 1) is None
        assert recorder.auto_hold("tiktok", "held") == "max_concurrent_recordings"
        recorder.clear_auto_hold("tiktok", "held")
        assert recorder.auto_hold("tiktok", "held") is None
    finally:
        engine.dispose()


def test_diagnose_unreadable_database_is_unavailable(tmp_path):
    target, _settings, data, _state, _recording = _dedicated(tmp_path, 18232)
    db_file = data / "live-recorder.sqlite3"
    open_database(db_file, 5000).dispose()
    db_file.write_bytes(b"this is not a sqlite database")
    payload, code = diagnose(target)
    assert code == 2
    assert payload["status"] == "unavailable"
    assert any(item["code"] == "DB_UNREADABLE" for item in payload["errors"])


def test_diagnose_quick_check_failure_is_not_ok(tmp_path, monkeypatch):
    target, _settings, data, _state, _recording = _dedicated(tmp_path, 18233)
    open_database(data / "live-recorder.sqlite3", 5000).dispose()

    class Conn:
        def execute(self, sql):
            self.sql = sql
            return self

        def fetchall(self):
            if "quick_check" in self.sql:
                return [("page 1 is missing",)]
            return [("0001",)]

        def close(self):
            return None

    monkeypatch.setattr(
        "live_recorder_windows.maintenance.sqlite3.connect", lambda *_args, **_kwargs: Conn(),
    )
    payload, code = diagnose(target)
    assert code == 1
    assert payload["status"] == "partial"
    assert any(item["code"] == "DB_QUICK_CHECK" for item in payload["errors"])


def test_speech_api_hides_paths_and_rejects_mismatched_broadcaster(tmp_path):
    target, settings, data, state, recording = _dedicated(tmp_path, 18234)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{settings['server']['web_port']}")
        headers = {"X-CSRF-Token": service.csrf, "Origin": f"http://127.0.0.1:{settings['server']['web_port']}"}
        sid = "a" * 32
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="movie:1", account="same", title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=datetime.now(UTC).isoformat(),
                ended_at=datetime.now(UTC).isoformat(), recording_state="valid", comment_state="complete", mode="auto",
            ))
            conn.execute(segments.insert().values(
                id=sid + "_seg", session_id=sid, state="valid", segment_no=1,
                temporary_path=str(tmp_path / "hidden.part"), path=str(tmp_path / "hidden.mp4"),
                srt_path=str(tmp_path / "hidden_comment.srt"),
            ))
        listed = client.get("/api/v1/speech", headers=headers)
        assert listed.status_code == 200
        body = listed.json()
        assert body["total"] == 1
        assert "path" not in body["items"][0]
        assert "srt_path" not in body["items"][0]
        blocked = client.get("/api/v1/speech?platform=tiktok&account=twitcasting/same", headers=headers)
        assert blocked.status_code == 200
        assert blocked.json()["total"] == 0
        assert blocked.json()["items"] == []
    finally:
        engine.dispose()


def test_empty_recording_is_kept_only_when_later_video_never_arrives(tmp_path):
    """0バイトの空振りは、後続で映像が確定したら捨て、戻らない終了のときだけ1件にする。"""
    _, settings = read_toml(Path("config.toml"))
    settings["comments"]["collection"]["late_receive_wait_seconds"] = 0
    settings["recording"]["streamlink"]["retry_initial_delay_seconds"] = 0.01
    settings["recording"]["reconnect_max_attempts"] = 5
    engine = open_database(tmp_path / "rec.sqlite3", 5000)
    root = tmp_path / "media"
    root.mkdir()
    broadcast = Broadcast("tiktok", "loop_user", "stream-empty", "title")

    def fake_capture(url, quality, raw, sl_cfg, deadline, stop, movie_id, check_cap, **kwargs):
        diagnostics = kwargs.get("diagnostics_out")
        if diagnostics is not None:
            diagnostics.update({
                "return_code": 0, "bytes_written": 0, "timed_out": None,
                "stderr": "Unable to open URL: https://example.invalid/media.m3u8",
            })
        fake_capture.calls += 1
        if fake_capture.mode == "recover" and fake_capture.calls >= 2:
            raw.write_bytes(b"media")
            return time.time(), time.time()
        return None

    fake_capture.calls = 0
    fake_capture.mode = "recover"
    seen = {"n": 0}

    def recheck_once_more():
        seen["n"] += 1
        return seen["n"] == 1

    try:
        with (
            patch.object(capture_mod, "capture_stream", side_effect=fake_capture),
            patch.object(capture_mod, "finalize_segment_media", return_value=root / "saved.mp4"),
            patch.object(capture_mod, "generate_session_comment_srts"),
        ):
            capture_mod.run_capture(
                engine, settings, root, broadcast, "https://www.tiktok.com/@loop_user/live",
                "best", 30.0, lambda save, deadline, stop: "complete", threading.Event(),
                identifier="c" * 32, mode="instant", recheck_live=recheck_once_more,
            )
        assert list_gaps(engine, "c" * 32) == []

        fake_capture.calls = 0
        fake_capture.mode = "drop"
        with (
            patch.object(capture_mod, "capture_stream", side_effect=fake_capture),
            pytest.raises(ValueError, match="書込済み映像データがありません"),
        ):
            capture_mod.run_capture(
                engine, settings, root, broadcast, "https://www.tiktok.com/@loop_user/live",
                "best", 30.0, lambda save, deadline, stop: "failed", threading.Event(),
                identifier="d" * 32, mode="instant", recheck_live=lambda: False,
            )
        gaps = list_gaps(engine, "d" * 32)
        assert len(gaps) == 1
        assert gaps[0]["gap_kind"] == "confirmed"
        assert gaps[0]["reason"].startswith("empty_recording_attempt")

        stop = threading.Event()

        def stop_manually():
            stop.end_reason = "manual_stop"
            stop.set()
            return False

        fake_capture.calls = 0
        with (
            patch.object(capture_mod, "capture_stream", side_effect=fake_capture),
            pytest.raises(ValueError, match="書込済み映像データがありません"),
        ):
            capture_mod.run_capture(
                engine, settings, root, broadcast, "https://www.tiktok.com/@loop_user/live",
                "best", 30.0, lambda save, deadline, stop: "failed", stop,
                identifier="e" * 32, mode="instant", recheck_live=stop_manually,
            )
        assert list_gaps(engine, "e" * 32) == []
    finally:
        engine.dispose()
