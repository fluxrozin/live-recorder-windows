"""a36dc3c レビュー再精査で確認した回帰（デッドロック、字幕尺、秘匿、削除安全、設定境界）。"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from live_recorder_windows.configuration import validate
from live_recorder_windows.database import broadcasts, open_database, segments, sessions
from live_recorder_windows.logs import configure_file_logging, read_logs, redact
from live_recorder_windows.maintenance import delete_archive, is_retention_expansion
from live_recorder_windows.retry_budget import suppress_broadcast_auto
from live_recorder_windows.subtitles import adjust_speech_cues
from live_recorder_windows.web import coerce

ASS = {
    "speech_gap_threshold_seconds": 0.4,
    "speech_seconds_per_character": 0.4,
    "speech_min_duration_seconds": 2.5,
    "speech_max_duration_seconds": 10.0,
}


def test_nested_suppress_uses_the_open_transaction(tmp_path: Path):
    engine = open_database(tmp_path / "nested.sqlite3", 5000)
    try:
        with engine.begin() as connection:
            broadcast_id = int(connection.execute(broadcasts.insert().values(
                platform="fixture", external_id="nested-1", account="demo", title="live",
            )).inserted_primary_key[0])
            suppress_broadcast_auto(engine, broadcast_id, "manual_stop", connection=connection)
        suppressed, reason = __import__(
            "live_recorder_windows.retry_budget", fromlist=["is_broadcast_auto_suppressed"]
        ).is_broadcast_auto_suppressed(engine, broadcast_id)
        assert suppressed and reason == "manual_stop"
    finally:
        engine.dispose()


def test_speech_cue_extends_short_and_shortens_long_gaps():
    short = adjust_speech_cues(
        [{"start_ms": 0, "end_ms": 200, "text": "あ"}], 60_000, ASS,
    )
    assert short[0]["end_ms"] == 2500
    long = adjust_speech_cues(
        [{"start_ms": 0, "end_ms": 20_000, "text": "あ"}], 60_000, ASS,
    )
    assert long[0]["end_ms"] == 2500
    close = adjust_speech_cues(
        [
            {"start_ms": 0, "end_ms": 1000, "text": "あ"},
            {"start_ms": 1200, "end_ms": 2000, "text": "い"},
        ],
        60_000, ASS,
    )
    assert close[0]["end_ms"] == 1000


def test_redact_masks_bearer_and_the_log_file(tmp_path: Path):
    secret = "Bearer super-secret-token"
    masked = redact(f"Authorization: {secret}")
    assert "super-secret-token" not in masked
    settings = {"logging": {"log_level": "INFO", "max_file_mib": 1, "max_files": 2}}
    log_file = configure_file_logging(tmp_path, settings)
    import logging

    logging.getLogger("live_recorder_windows").info("header Authorization: %s", secret)
    for handler in logging.getLogger("live_recorder_windows").handlers:
        handler.flush()
    assert b"super-secret-token" not in log_file.read_bytes()


def test_retention_expansion_includes_capacity():
    assert is_retention_expansion(False, 0, True, 0, old_max=0, new_max=0, old_min=0, new_min=0) is True
    assert is_retention_expansion(True, 30, True, 30, old_max=10, new_max=5) is True
    assert is_retention_expansion(True, 30, True, 30, old_max=5, new_max=10) is False
    assert is_retention_expansion(False, 0, True, 0, old_max=10, new_max=10) is True


def test_log_reader_keeps_lowercase_level_and_continuation(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "app.log").write_text(
        "2026-11-28T18:00:00+0900 error [fixture] operation failed\n  details of failed operation\n",
        encoding="utf-8",
    )
    records, total, _, _ = read_logs(tmp_path, level="ERROR", query="details")
    assert total == 1
    assert records[0]["level"] == "ERROR"
    assert records[0]["summary"] == "operation failed"


def test_int_settings_reject_truncated_floats():
    with pytest.raises(TypeError):
        coerce(1.5, "int", 1)


def test_tiny_capacity_is_rejected():
    import tomllib

    defaults = tomllib.loads(Path("config.toml").read_text(encoding="utf-8"))
    values = dict(defaults)
    storage = dict(values["storage"])
    storage["max_recording_gib"] = 1e-12
    values["storage"] = storage
    with pytest.raises(ValueError):
        validate(values, defaults)


@pytest.mark.skipif(os.name != "nt", reason="Windows volume check")
def test_unmounted_archive_is_not_deleted(tmp_path: Path):
    letter = next((item for item in "ZYXWVUTSRQPONMLKJIHG" if not Path(f"{item}:\\").exists()), None)
    if letter is None:
        pytest.skip("未マウントのドライブレターがない")
    engine = open_database(tmp_path / "delete.sqlite3", 5000)
    control = tmp_path / "control"
    control.mkdir()
    sid = "a" * 32
    missing = Path(f"{letter}:\\missing\\clip.mp4")
    try:
        now = datetime.now(UTC).isoformat()
        with engine.begin() as connection:
            broadcast_id = int(connection.execute(broadcasts.insert().values(
                platform="fixture", external_id="gone", account="demo", title="live",
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id=sid, broadcast_id=broadcast_id, started_at=now, ended_at=now,
                recording_state="valid", comment_state="complete", mode="instant",
            ))
            connection.execute(segments.insert().values(
                id=sid, session_id=sid, state="valid", temporary_path=str(Path(f"{letter}:\\missing\\clip.recording.part")),
                path=str(missing), volume_id="1", file_id="1", duration_ms=1000,
                started_at=now, sync_method="first_write_observed", size_bytes=1,
                raw_retained=False, srt_state="none", speech_state="empty", ass_state="empty", segment_no=1,
            ))
        with pytest.raises(RuntimeError):
            delete_archive(engine, control, sid, active_session_ids=set())
        with engine.connect() as connection:
            assert connection.scalar(sessions.select().where(sessions.c.id == sid).with_only_columns(sessions.c.id)) == sid
    finally:
        engine.dispose()
