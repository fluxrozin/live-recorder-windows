"""logs.py の未実行分岐テスト。"""

from __future__ import annotations

from pathlib import Path

import pytest

from live_recorder_windows import logs
from live_recorder_windows.database import broadcasts, collection_gaps, open_database, segments, sessions


def _line(ts: str, level: str, source: str, message: str) -> bytes:
    return f"{ts} {level} [{source}] {message}\n".encode()


def test_logs_consume_load_entries_slicing_and_cache(tmp_path, monkeypatch):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    app_log = log_dir / "app.log"
    content = (
        b"orphan non-digit line\n"
        b"2026 bad header line\n"
        b"2026-99-99T00:00:00+00:00 INFO [app] invalid iso date\n"
        + _line("2026-05-01T10:00:00+00:00", "INFO", "monitor", "alpha hello")
        + _line("2026-05-02T10:00:00+00:00", "WARNING", "recorder", "beta warn")
        + b"2026-05-03T10:00:00+00:00 ERROR [app] incomplete trailing line"
    )
    app_log.write_bytes(content)

    # _consume_complete_lines edge cases
    idx = logs._FileIndex(app_log, 1)
    assert logs._consume_complete_lines(idx, b"", 0) == 0
    assert logs._consume_complete_lines(idx, b"no newline at all", 0) == 0

    # _load_file handles normal load and missing file
    built, limited = logs._load_file(app_log, None)
    assert not limited
    assert built.unparsed is True
    assert built.invalid_count == 1
    assert built.valid_count == 2

    with pytest.raises(OSError):
        logs._load_file(log_dir / "missing.log", None)

    # _load_file retry & limited=True when file shrinks/disappears after read
    calls = {"n": 0}
    orig_stat = logs._file_stat

    def flaky_stat(path: Path):
        calls["n"] += 1
        if calls["n"] in (2, 4):
            return (999999, 0, 0)
        return orig_stat(path)

    monkeypatch.setattr(logs, "_file_stat", flaky_stat)
    _idx2, limited2 = logs._load_file(app_log, None)
    assert limited2 is True
    monkeypatch.undo()

    # _entry_from_blob edge cases
    assert logs._entry_from_blob(b"", built, 0) is None
    assert logs._entry_from_blob(b"not a header", built, 0) is None
    assert logs._entry_from_blob(b"2026-99-99T00:00:00+00:00 INFO [app] bad date", built, 0) is None

    # _slice_plain, _slice_filtered, _load_entries
    chosen_plain, total_plain = logs._slice_plain([built], 0, 10)
    assert total_plain == 2 and len(chosen_plain) == 2

    chosen_filt, total_filt = logs._slice_filtered(
        [built], lambda i, r: bool(i.valid[r]) and logs.LEVELS[i.levels[r]] == "WARNING", 0, 10,
    )
    assert total_filt == 1
    loaded = logs._load_entries(chosen_filt)
    assert len(loaded) == 1 and loaded[0]["level"] == "WARNING"

    # _load_entries ignores OSError on vanished file
    ghost = logs._FileIndex(log_dir / "gone.log", 2)
    ghost.offsets.append(0)
    ghost.stable_end = 10
    assert logs._load_entries([(ghost, 0)]) == []


def test_logs_read_logs_ledger_and_filters(tmp_path):
    # Missing logs dir and missing DB returns empty report
    empty_state = tmp_path / "empty_state"
    empty_state.mkdir()
    empty_data = tmp_path / "empty_data"
    empty_data.mkdir()
    entries, total, processed, report = logs.read_logs(empty_state, data_dir=empty_data)
    assert entries == [] and total == 0 and processed == [] and report["unavailable"] == []

    # Invalid data_dir path and corrupt sqlite DB report unavailable
    assert logs._load_ledger(Path("relative/path")) == ([], "セッション記録")
    bad_data = tmp_path / "bad_data"
    bad_data.mkdir()
    (bad_data / "live-recorder.sqlite3").write_bytes(b"not-a-sqlite-db")
    assert logs._load_ledger(bad_data) == ([], "セッション記録")

    # _ledger_time edge cases
    assert logs._ledger_time(None) is None
    assert logs._ledger_time("") is None
    assert logs._ledger_time("not-an-iso") is None

    # Real SQLite ledger with collection_gaps (valid + invalid ts), speech_error, srt_error
    state_dir = tmp_path / "state"
    log_dir = state_dir / "logs"
    log_dir.mkdir(parents=True)
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    (log_dir / "app.log").write_bytes(
        b"unparsed preface\n"
        b"2026-99-99T00:00:00+00:00 INFO [app] bad\n"
        + _line("2026-06-01T10:00:00+00:00", "INFO", "monitor", "first msg")
        + _line("2026-06-02T10:00:00+00:00", "ERROR", "recorder", "second needle msg")
    )
    (log_dir / "app.log.1").write_bytes(b"")  # empty file exercises not index.oldest_ts

    engine = open_database(data_dir / "live-recorder.sqlite3", 5000)
    try:
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="fixture", external_id="l1", account="demo", title="live",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id="s1", broadcast_id=bid, started_at="2026-06-01T09:00:00+00:00",
                ended_at="2026-06-01T11:00:00+00:00",
                recording_state="valid", comment_state="complete", mode="instant",
            ))
            conn.execute(collection_gaps.insert().values(
                session_id="s1", job_kind="recording", gap_kind="confirmed",
                reason="dropped", created_at="2026-06-01T08:00:00+00:00",
            ))
            conn.execute(collection_gaps.insert().values(
                session_id="s1", job_kind="comment", gap_kind="possible",
                reason="bad ts", created_at="invalid-ts",
            ))
            conn.execute(segments.insert().values(
                id="seg1", session_id="s1", state="valid", segment_no=1,
                temporary_path=str(tmp_path / "a.part"), path=str(tmp_path / "a.mp4"),
                speech_state="failed", speech_error="whisper boom",
                speech_updated_at="2026-06-02T12:00:00+00:00",
                srt_state="held", srt_error="srt missing clock",
                srt_updated_at="2026-06-02T12:05:00+00:00",
                raw_retained=False,
            ))
    finally:
        engine.dispose()

    # Query + cache hit + date_from/date_to + level/source/origin filters
    e1, t1, _, rep1 = logs.read_logs(
        state_dir, data_dir=data_dir, query="needle",
        date_from="2026-06-02", date_to="2026-06-02", level="ERROR", source="recorder",
    )
    assert t1 == 1 and e1[0]["source"] == "recorder" and rep1.get("unparsed") is True

    # Repeat same query to hit _QUERY_CACHE
    e2, t2, _, _ = logs.read_logs(
        state_dir, data_dir=data_dir, query="needle",
        date_from="2026-06-02", date_to="2026-06-02", level="ERROR", source="recorder",
    )
    assert t2 == 1 and len(e2) == 1

    # Query matching ledger entries (speech/srt/session) and filtering out mismatches
    e_srt, t_srt, _, _ = logs.read_logs(
        state_dir, data_dir=data_dir, query="srt missing",
        date_from="2026-06-02", date_to="2026-06-02", level="WARNING", source="srt",
    )
    assert t_srt == 1 and e_srt[0]["source"] == "srt"

    # Ledger date_from/date_to exclusion + origin filter + ledger_error propagation
    e_none, t_none, _, _ = logs.read_logs(
        state_dir, data_dir=data_dir, query="dropped", date_from="2026-06-02",
    )
    assert t_none == 0 and e_none == []

    e_bad_ledger, _, _, rep_bad = logs.read_logs(state_dir, data_dir=bad_data)
    assert "セッション記録" in rep_bad["unavailable"]
    assert len(e_bad_ledger) >= 2


def test_logs_ledger_pending_gpu_wait_levels(tmp_path):
    from live_recorder_windows.gpu_idle import WAIT_MEMORY, WAIT_SETTLE, WAIT_UNKNOWN, WAIT_UTILIZATION

    state_dir = tmp_path / "state"
    (state_dir / "logs").mkdir(parents=True)
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    engine = open_database(data_dir / "live-recorder.sqlite3", 5000)
    try:
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="fixture", external_id="gpu1", account="demo", title="live",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id="s1", broadcast_id=bid, started_at="2026-06-01T09:00:00+00:00",
                ended_at="2026-06-01T11:00:00+00:00",
                recording_state="valid", comment_state="complete", mode="instant",
            ))
            cases = [
                ("seg1", 1, "pending", WAIT_SETTLE, "pending", WAIT_SETTLE),
                ("seg2", 2, "pending", WAIT_UTILIZATION, "pending", WAIT_MEMORY),
                ("seg3", 3, "pending", WAIT_UNKNOWN, "pending", WAIT_UNKNOWN),
                ("seg4", 4, "pending", "停止要求により中断しました", "blocked", "モデル未取得"),
                ("seg5", 5, "failed", "whisper boom", "failed", "ass boom"),
            ]
            for seg_id, seg_no, sp_st, sp_err, ass_st, ass_err in cases:
                conn.execute(segments.insert().values(
                    id=seg_id, session_id="s1", state="valid", segment_no=seg_no,
                    temporary_path=str(tmp_path / f"{seg_id}.part"), path=str(tmp_path / f"{seg_id}.mp4"),
                    speech_state=sp_st, speech_error=sp_err,
                    speech_updated_at=f"2026-06-02T12:0{seg_no}:00+00:00",
                    ass_attempt_kind="extended", ass_state=ass_st, ass_error=ass_err,
                    ass_updated_at=f"2026-06-02T12:1{seg_no}:00+00:00",
                    raw_retained=False,
                ))
    finally:
        engine.dispose()

    entries, _, _, _ = logs.read_logs(state_dir, data_dir=data_dir)
    by_pos = {entry["position"]: entry["level"] for entry in entries}
    assert by_pos["speech-seg1"] == "INFO"
    assert by_pos["ass-seg1"] == "INFO"
    assert by_pos["speech-seg2"] == "INFO"
    assert by_pos["ass-seg2"] == "INFO"
    assert by_pos["speech-seg3"] == "WARNING"
    assert by_pos["ass-seg3"] == "WARNING"
    assert by_pos["speech-seg4"] == "WARNING"
    assert by_pos["ass-seg4"] == "WARNING"
    assert by_pos["speech-seg5"] == "ERROR"
    assert by_pos["ass-seg5"] == "ERROR"
