"""アーカイブ削除後に、空の日付フォルダと配信者フォルダだけを外す。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from live_recorder_windows.database import app_state, broadcasts, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.maintenance import delete_archive


def _session(engine, sid: str, path: Path, *, srt: Path | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"media")
    volume, file_id = file_identity(path)
    now = datetime.now(UTC).isoformat()
    with engine.begin() as conn:
        broadcast_id = int(conn.execute(broadcasts.insert().values(
            platform="tiktok", external_id=f"stream:{sid}", account="demo", title="live",
        )).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id=sid, broadcast_id=broadcast_id, started_at=now, ended_at=now,
            recording_state="valid", comment_state="complete", mode="instant",
        ))
        values = {
            "id": sid, "session_id": sid, "segment_no": 1, "state": "valid",
            "temporary_path": str(path.with_name(f".{sid}.recording.part")),
            "path": str(path), "volume_id": str(volume), "file_id": str(file_id),
            "size_bytes": path.stat().st_size,
            "srt_state": "none", "speech_state": "none", "ass_state": "none",
        }
        if srt is not None:
            srt.write_bytes(b"1\n")
            srt_volume, srt_id = file_identity(srt)
            values.update(
                srt_state="completed", srt_path=str(srt),
                srt_volume_id=str(srt_volume), srt_file_id=str(srt_id),
            )
        conn.execute(segments.insert().values(**values))


def test_delete_archive_removes_only_empty_date_and_streamer_dirs(tmp_path: Path):
    root = tmp_path / "LiveRecorder"
    root.mkdir()
    (root / "keep.txt").write_text("stay", encoding="utf-8")
    control = tmp_path / "control"
    control.mkdir()
    engine = open_database(tmp_path / "dirs.sqlite3", 5000)
    try:
        with engine.begin() as conn:
            conn.execute(app_state.insert().values(key="streamer_dir:demo", value="demo"))

        day = root / "demo" / "2026-11-09"
        first = day / "a.mp4"
        second = day / "b.mp4"
        _session(engine, "a" * 32, first)
        _session(engine, "b" * 32, second, srt=day / "b_comment.srt")

        other_day = root / "demo" / "2026-11-10" / "other.mp4"
        other_day.parent.mkdir(parents=True)
        other_day.write_bytes(b"other-day")
        (root / "demo" / "desktop.ini").write_text("x", encoding="utf-8")

        kept_note = root / "noted" / "2026-11-09" / "note.txt"
        kept_note.parent.mkdir(parents=True)
        kept_note.write_text("user", encoding="utf-8")
        noted = root / "noted" / "2026-11-09" / "clip.mp4"
        _session(engine, "c" * 32, noted)

        loose = tmp_path / "loose.mp4"
        _session(engine, "d" * 32, loose)

        orphan = root / "orphan" / "2026-11-09"
        orphan.mkdir(parents=True)
        now = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            broadcast_id = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:comments", account="demo", title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id="e" * 32, broadcast_id=broadcast_id, started_at=now, ended_at=now,
                recording_state="none", comment_state="complete", mode="instant",
            ))

        first_result = delete_archive(engine, control, "a" * 32, active_session_ids=set())
        assert first_result["removed_files"] == 1 and first_result["removed_directories"] == 0
        assert first.is_file() is False and second.is_file()
        assert day.is_dir() and (root / "demo").is_dir()

        second_result = delete_archive(engine, control, "b" * 32, active_session_ids=set())
        assert second_result["removed_files"] == 2 and second_result["removed_directories"] == 1
        assert not second.exists() and not (day / "b_comment.srt").exists()
        assert day.is_dir() is False
        assert (root / "demo").is_dir() and other_day.is_file() and (root / "demo" / "desktop.ini").is_file()

        noted_result = delete_archive(engine, control, "c" * 32, active_session_ids=set())
        assert noted_result["removed_directories"] == 0
        assert kept_note.is_file() and (root / "noted").is_dir()

        loose_result = delete_archive(engine, control, "d" * 32, active_session_ids=set())
        assert loose_result["removed_files"] == 1 and loose_result["removed_directories"] == 0
        assert not loose.exists() and tmp_path.is_dir() and root.is_dir()

        comment_result = delete_archive(engine, control, "e" * 32, active_session_ids=set())
        assert comment_result["removed_files"] == 0 and comment_result["removed_directories"] == 0
        assert orphan.is_dir() and (root / "keep.txt").is_file()
        with engine.connect() as conn:
            assert conn.scalar(app_state.select().where(app_state.c.key == "streamer_dir:demo").with_only_columns(app_state.c.value)) == "demo"

        other_day.unlink()
        (root / "demo" / "desktop.ini").unlink()
        last = root / "demo" / "2026-11-10" / "last.mp4"
        _session(engine, "f" * 32, last)
        last_result = delete_archive(engine, control, "f" * 32, active_session_ids=set())
        assert last_result["removed_directories"] == 2
        assert not (root / "demo").exists()
        assert root.is_dir() and (root / "keep.txt").is_file()
    finally:
        engine.dispose()
