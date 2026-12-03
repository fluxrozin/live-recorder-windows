"""再評価で残した P1 の回帰。"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

from live_recorder_windows.database import broadcasts, open_database, sessions
from live_recorder_windows.logs import _RedactFilter, redact
from live_recorder_windows.recorder import Events, Recorder
from live_recorder_windows.subtitles import render_ass


def test_redact_covers_json_keys_and_exception_arguments():
    masked = redact('{"access_token": "secret-value"}')
    assert "secret-value" not in masked
    record = logging.LogRecord("live", logging.ERROR, __file__, 1, "failed %s", (RuntimeError("token=abc"),), None)
    assert _RedactFilter().filter(record) is True
    assert "abc" not in str(record.msg)
    assert record.args is None


def test_comment_lane_clears_two_line_speech():
    ass_cfg = {
        "speech_gap_threshold_seconds": 0.4,
        "speech_seconds_per_character": 0.4,
        "speech_min_duration_seconds": 1.0,
        "speech_max_duration_seconds": 8.0,
        "font_name": "EAW CONSOLE",
        "speech_font_size": 42,
        "comment_font_size": 28,
        "outline_width": 2,
        "shadow_width": 0,
    }
    raw, _omitted = render_ass(
        speech_cues=[{"start_ms": 0, "end_ms": 2000, "text": "二行になる発話"}],
        comment_cues=[{"start_ms": 0, "end_ms": 2000, "text": "コメント"}],
        duration_ms=10_000, width=1920, height=1080, ass_settings=ass_cfg,
    )
    text = raw.decode("utf-8-sig")
    speech_fs = 42
    margin_v = max(24, round(1080 * 0.04)) + round(speech_fs * 2.8)
    comment_margins = [
        int(line.split(",")[7]) for line in text.splitlines() if line.startswith("Dialogue: 0,")
    ]
    assert comment_margins
    assert min(comment_margins) >= margin_v


def test_history_lists_an_unfinished_interrupted_session(tmp_path: Path):
    engine = open_database(tmp_path / "hist.sqlite3", 5000)
    try:
        now = datetime.now(UTC).isoformat()
        with engine.begin() as connection:
            bid = int(connection.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="movie-1", account="caster-a", title="",
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id="b" * 32, broadcast_id=bid, started_at=now,
                recording_state="held", comment_state="failed", mode="instant", end_reason="interrupted",
            ))
        recorder = Recorder(None, {}, engine, tmp_path, None, Events())
        rows, total = recorder.history(1, 20, None, None)
        assert total == 1
        assert rows[0]["id"] == "b" * 32
        assert rows[0]["ended_at"] is None
    finally:
        engine.dispose()
