"""アーカイブ削除と自動削除の安全条件：利用者が差し替えたファイルや稼働中の録画を絶対に消さない。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa

from live_recorder_windows import maintenance
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.maintenance import (
    RESTORE_MARKER,
    archive_delete_status,
    check_retention_approval,
    delete_archive,
    record_retention_approval,
    run_retention_sweep,
)


@pytest.fixture
def engine(tmp_path):
    return open_database(tmp_path / "del.sqlite3", 5000)


@pytest.fixture
def control(tmp_path) -> Path:
    path = tmp_path / "control"
    path.mkdir()
    return path


def _seed(engine, root: Path, sid: str, *, ended=True, with_srt=False, state="valid", srt_state="none", ended_days_ago=0):
    media = root / "demo" / "2026-11-09" / f"{sid}.mp4"
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(b"media-" + sid.encode())
    volume, file_id = file_identity(media)
    stamp = (datetime.now(UTC) - timedelta(days=ended_days_ago)).isoformat()
    with engine.begin() as conn:
        bid = int(conn.execute(broadcasts.insert().values(
            platform="tiktok", external_id=f"x:{sid}", account="demo", title="t")).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id=sid, broadcast_id=bid, started_at=stamp, ended_at=stamp if ended else None,
            recording_state="valid", comment_state="complete", mode="instant"))
        values = dict(
            id=sid, session_id=sid, segment_no=1, state=state, path=str(media),
            temporary_path=str(media.with_name(f".{sid}.recording.part")),
            volume_id=str(volume), file_id=str(file_id), size_bytes=media.stat().st_size,
            srt_state=srt_state, speech_state="none", ass_state="none",
        )
        srt = None
        if with_srt:
            srt = media.with_name(f"{sid}_comment.srt")
            srt.write_bytes(b"1\n")
            sv, sf = file_identity(srt)
            values.update(srt_path=str(srt), srt_volume_id=str(sv), srt_file_id=str(sf), srt_state="completed")
        conn.execute(segments.insert().values(**values))
    return media, srt


def _row_count(engine, table, column, value) -> int:
    with engine.connect() as conn:
        return conn.scalar(sa.select(sa.func.count()).select_from(table).where(column == value))


# ---------------------------------------------------------------- delete_archive


def test_delete_removes_files_rows_comments_and_empty_dirs(engine, control, tmp_path):
    root = tmp_path / "rec"
    media, srt = _seed(engine, root, "a" * 32, with_srt=True)
    with engine.begin() as conn:
        conn.execute(comments.insert().values(session_id="a" * 32, event_id="c1", author="u", body="hi",
                                              received_at=datetime.now(UTC).isoformat()))
    result = delete_archive(engine, control, "a" * 32, active_session_ids=set())
    assert result["removed_files"] == 2 and result["removed_directories"] == 2
    assert not media.exists() and not srt.exists() and not (root / "demo").exists()
    assert _row_count(engine, sessions, sessions.c.id, "a" * 32) == 0
    assert _row_count(engine, comments, comments.c.session_id, "a" * 32) == 0
    assert archive_delete_status(control, {"id": "a" * 32, "segments": [], "active": False, "ended_at": "x"})["state"] == "deleted"


def test_a_file_replaced_by_the_user_is_never_deleted(engine, control, tmp_path):
    media, _ = _seed(engine, tmp_path / "rec", "b" * 32)
    media.unlink()
    media.write_bytes(b"the user's own recording with the same name")
    with pytest.raises(ValueError, match="所有世代"):
        delete_archive(engine, control, "b" * 32, active_session_ids=set())
    assert media.read_bytes().startswith(b"the user's own")
    assert _row_count(engine, sessions, sessions.c.id, "b" * 32) == 1  # 削除は何も起きない


def test_a_missing_media_file_does_not_block_cleanup_of_the_record(engine, control, tmp_path):
    media, _ = _seed(engine, tmp_path / "rec", "c" * 32)
    media.unlink()
    assert delete_archive(engine, control, "c" * 32, active_session_ids=set())["removed_files"] == 0
    assert _row_count(engine, sessions, sessions.c.id, "c" * 32) == 0


def test_media_row_without_generation_ids_is_held_not_deleted(engine, control, tmp_path):
    media, _ = _seed(engine, tmp_path / "rec", "d" * 32)
    with engine.begin() as conn:
        conn.execute(segments.update().values(volume_id=None, file_id=None))
    with pytest.raises(ValueError, match="所有世代"):
        delete_archive(engine, control, "d" * 32, active_session_ids=set())
    assert media.exists()


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"active": True}, "稼働中"),
        ({"ended": False}, "確定終了"),
        ({"state": "running"}, "進行中"),
        ({"srt_state": "publishing"}, "進行中"),
    ],
)
def test_unsafe_session_states_refuse_deletion(engine, control, tmp_path, kwargs, message):
    active = kwargs.pop("active", False)
    media, _ = _seed(engine, tmp_path / "rec", "e" * 32, **kwargs)
    with pytest.raises(RuntimeError, match=message):
        delete_archive(engine, control, "e" * 32, active_session_ids={"e" * 32} if active else set())
    assert media.exists() and _row_count(engine, sessions, sessions.c.id, "e" * 32) == 1


def test_pending_restore_marker_blocks_deletion(engine, control, tmp_path):
    media, _ = _seed(engine, tmp_path / "rec", "f" * 32)
    (control / RESTORE_MARKER).write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="復元"):
        delete_archive(engine, control, "f" * 32, active_session_ids=set())
    assert media.exists()


def test_unknown_session_is_reported_as_lookup_error(engine, control):
    with pytest.raises(LookupError):
        delete_archive(engine, control, "0" * 32, active_session_ids=set())


def test_foreign_temporary_file_blocks_while_owned_recording_part_is_removed(engine, control, tmp_path):
    media, _ = _seed(engine, tmp_path / "rec", "1" * 32)
    part = media.with_name(f".{'1' * 32}.recording.part")
    part.write_bytes(b"someone else's file")
    with pytest.raises(ValueError, match="一時ファイル"):
        delete_archive(engine, control, "1" * 32, active_session_ids=set())
    assert part.exists() and media.exists()
    volume, file_id = file_identity(part)
    with engine.begin() as conn:
        conn.execute(segments.update().values(raw_volume_id=str(volume), raw_file_id=str(file_id)))
    result = delete_archive(engine, control, "1" * 32, active_session_ids=set())
    assert result["removed_files"] == 2 and not part.exists() and not media.exists()


def test_capacity_deletion_requires_media_on_the_pressured_volume(engine, control, tmp_path):
    media, _ = _seed(engine, tmp_path / "rec", "2" * 32)
    other_volume = file_identity(media)[0] + 12345
    with pytest.raises(ValueError, match="空き容量"):
        delete_archive(engine, control, "2" * 32, active_session_ids=set(), capacity_volume_id=other_volume)
    assert media.exists()
    assert delete_archive(engine, control, "2" * 32, active_session_ids=set(),
                          capacity_volume_id=file_identity(media)[0])["removed_files"] == 1


# ---------------------------------------------------------------- archive_delete_status


def _detail(sid="s", **over):
    base = {"id": sid, "segments": [], "active": False, "ended_at": "2026-01-01T00:00:00+00:00"}
    return {**base, **over}


def test_status_available_blocked_and_reasons(control):
    assert archive_delete_status(control, _detail("s1"))["state"] == "available"
    assert archive_delete_status(control, _detail("s2", active=True)) == {
        "state": "blocked", "allowed": False, "reason": "稼働中の録画セッションは削除できません"}
    assert "確定終了" in archive_delete_status(control, _detail("s3", ended_at=None))["reason"]
    busy = _detail("s4", segments=[{"state": "valid", "srt_state": "running", "ass_state": "none", "speech_state": "none"}])
    assert archive_delete_status(control, busy)["allowed"] is False
    speech = _detail("s5", segments=[{"state": "valid", "speech_state": "publishing"}])
    assert "進行中" in archive_delete_status(control, speech)["reason"]
    (control / RESTORE_MARKER).write_text("{}", encoding="utf-8")
    assert "復元" in archive_delete_status(control, _detail("s6"))["reason"]


def test_status_reports_incomplete_previous_deletion_with_media_state(control, tmp_path):
    maintenance.record_deleted_archive(control, "p1", "tiktok", "demo", external_id="e", phase="started")
    media = tmp_path / "m.mp4"
    media.write_bytes(b"x")
    volume, file_id = file_identity(media)
    parts = [
        {"path": str(media), "volume_id": str(volume), "file_id": str(file_id)},
        {"path": str(media), "volume_id": None, "file_id": None},
        {"path": str(tmp_path / "gone.mp4"), "volume_id": "1", "file_id": "1"},
        {"path": str(media), "volume_id": str(volume), "file_id": str(file_id + 1)},
        {"path": ""},
    ]
    status = archive_delete_status(control, _detail("p1", segments=parts))
    assert status["state"] == "incomplete" and status["allowed"] is True
    assert [p["deletion_media"] for p in parts] == ["verified", "unknown", "absent", "unknown", "none"]


def test_status_shows_running_or_blocked_while_the_session_lock_is_held(control):
    from live_recorder_windows.files import session_work_lock

    maintenance.record_deleted_archive(control, "p2", "tiktok", "demo", external_id="e", phase="started")
    import threading

    held, release = threading.Event(), threading.Event()

    def hold(sid):
        with session_work_lock(sid):
            held.set()
            release.wait(5)

    threads = [threading.Thread(target=hold, args=(sid,)) for sid in ("p2", "p3")]
    for t in threads:
        t.start()
    try:
        held.wait(5)
        import time
        time.sleep(0.1)
        assert archive_delete_status(control, _detail("p2"))["state"] == "running"
        assert archive_delete_status(control, _detail("p3"))["state"] == "blocked"
    finally:
        release.set()
        for t in threads:
            t.join()


def test_status_is_unknown_when_the_deletion_record_is_unreadable(control, monkeypatch):
    monkeypatch.setattr(maintenance, "archive_delete_phase", lambda *_a: (_ for _ in ()).throw(ValueError("corrupt")))
    assert archive_delete_status(control, _detail())["state"] == "unknown"


def test_status_shows_deleted_after_a_completed_record(control):
    maintenance.record_deleted_archive(control, "p4", "tiktok", "demo", external_id="e", phase="completed")
    assert archive_delete_status(control, _detail("p4"))["state"] == "deleted"


# ---------------------------------------------------------------- retention approval


def _settings(**storage):
    settings = read_toml(Path("config.toml"))[1]
    settings["storage"].update({"auto_delete_enabled": True, "archive_retention_days": 30, "min_free_gib": 0, **storage})
    return settings


def test_retention_is_allowed_trivially_when_auto_delete_is_off(control):
    assert check_retention_approval(control, _settings(auto_delete_enabled=False)) == (True, "")


def test_retention_without_approval_record_is_held(control):
    approved, reason = check_retention_approval(control, _settings())
    assert approved is False and "承認記録" in reason


def test_approved_conditions_pass_and_direct_edit_expansion_is_held(control):
    record_retention_approval(control, True, 30, min_gib=0)
    assert check_retention_approval(control, _settings()) == (True, "")
    assert check_retention_approval(control, _settings(archive_retention_days=60))[0] is True  # 保持期間を延ばすのは縮小
    approved, reason = check_retention_approval(control, _settings(archive_retention_days=7))
    assert approved is False and "拡大" in reason
    approved, reason = check_retention_approval(control, _settings(min_free_gib=500))
    assert approved is False and "拡大" in reason


def test_interrupted_retention_update_holds_automatic_deletion(control, tmp_path):
    record_retention_approval(control, True, 30, min_gib=0)
    import sqlite3

    with sqlite3.connect(maintenance._preservation_path(control)) as db:
        db.execute("CREATE TABLE retention_update (id INTEGER PRIMARY KEY CHECK (id = 1))")
        db.execute("INSERT INTO retention_update VALUES (1)")
    approved, reason = check_retention_approval(control, _settings())
    assert approved is False and "中断" in reason


def test_missing_approval_table_or_row_is_held(control):
    import sqlite3

    path = maintenance._preservation_path(control)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE unrelated (x)")
    assert "承認記録" in check_retention_approval(control, _settings())[1]
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE retention_approval (id INTEGER PRIMARY KEY, enabled INTEGER, days INTEGER, updated_at TEXT)")
    assert "承認記録" in check_retention_approval(control, _settings())[1]


def test_legacy_approval_table_without_min_gib_is_upgraded_on_record(control):
    import sqlite3

    path = maintenance._preservation_path(control)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE retention_approval (id INTEGER PRIMARY KEY CHECK (id = 1), enabled INTEGER NOT NULL, days INTEGER NOT NULL, updated_at TEXT NOT NULL)")
        db.execute("INSERT INTO retention_approval VALUES (1, 1, 30, 'x')")
    assert check_retention_approval(control, _settings()) == (True, "")
    record_retention_approval(control, True, 30, min_gib=5)
    with sqlite3.connect(path) as db:
        assert {r[1] for r in db.execute("PRAGMA table_info(retention_approval)")} >= {"max_gib", "min_gib"}


# ---------------------------------------------------------------- retention sweep


def test_sweep_disabled_and_restore_pending_do_nothing(engine, control, tmp_path):
    media, _ = _seed(engine, tmp_path / "rec", "3" * 32, ended_days_ago=100)
    off = run_retention_sweep(engine, control, _settings(auto_delete_enabled=False), active_session_ids=set())
    assert off["state"] == "disabled"
    (control / RESTORE_MARKER).write_text("{}", encoding="utf-8")
    held = run_retention_sweep(engine, control, _settings(), active_session_ids=set())
    assert held["reason"] == "restore_pending" and media.exists()


def test_sweep_requires_approval_before_deleting_anything(engine, control, tmp_path):
    media, _ = _seed(engine, tmp_path / "rec", "4" * 32, ended_days_ago=100)
    result = run_retention_sweep(engine, control, _settings(), active_session_ids=set())
    assert result["state"] == "held" and "承認" in result["reason"] and media.exists()


def test_sweep_deletes_only_expired_inactive_sessions(engine, control, tmp_path):
    root = tmp_path / "rec"
    old, _ = _seed(engine, root, "5" * 32, ended_days_ago=100)
    active, _ = _seed(engine, root, "6" * 32, ended_days_ago=100)
    recent, _ = _seed(engine, root, "7" * 32, ended_days_ago=1)
    stuck, _ = _seed(engine, root, "8" * 32, ended_days_ago=100, state="running")
    record_retention_approval(control, True, 30, min_gib=0)
    result = run_retention_sweep(engine, control, _settings(), active_session_ids={"6" * 32})
    assert result["state"] == "completed" and result["deleted"] == 1 and result["deferred"] == 2
    assert not old.exists() and active.exists() and recent.exists() and stuck.exists()


def test_sweep_without_any_limit_is_unlimited(engine, control):
    record_retention_approval(control, True, 0, min_gib=0)
    result = run_retention_sweep(engine, control, _settings(archive_retention_days=0), active_session_ids=set())
    assert result["state"] == "unlimited" and result["deleted"] == 0


def test_sweep_holds_when_disk_usage_cannot_be_read(engine, control, monkeypatch):
    record_retention_approval(control, True, 30, min_gib=0)

    def unreadable(*_a, **_k):
        raise OSError("volume gone")

    monkeypatch.setattr(maintenance, "_capacity_pressure", unreadable)
    assert run_retention_sweep(engine, control, _settings(), active_session_ids=set())["reason"] == "disk_usage_unavailable"


def test_sweep_frees_capacity_oldest_first_and_reports_when_not_released(engine, control, tmp_path, monkeypatch):
    root = tmp_path / "rec"
    oldest, _ = _seed(engine, root, "9" * 32, ended_days_ago=3)
    newest, _ = _seed(engine, root, "a" * 32, ended_days_ago=1)
    record_retention_approval(control, True, 0, min_gib=10)
    volume = file_identity(oldest)[0]
    remaining = {"n": 1}

    def pressure(_engine, _settings):
        return ("free", volume) if remaining["n"] > 0 and (oldest.exists() or newest.exists()) and oldest.exists() else (None, None)

    monkeypatch.setattr(maintenance, "_capacity_pressure", pressure)
    result = run_retention_sweep(engine, control, _settings(archive_retention_days=0, min_free_gib=10), active_session_ids=set())
    assert result["state"] == "completed" and result["deleted"] == 1
    assert not oldest.exists() and newest.exists()  # 古い順に、解消した時点で止まる

    monkeypatch.setattr(maintenance, "_capacity_pressure", lambda *_a: ("free", volume))
    stuck = run_retention_sweep(engine, control, _settings(archive_retention_days=0, min_free_gib=10), active_session_ids=set())
    assert stuck["state"] == "held" and stuck["reason"] == "capacity_not_released"
    assert not newest.exists()  # 残りも削除したが、なお解消しなければ保留と報告する


def test_capacity_sweep_never_deletes_comment_only_or_active_sessions(engine, control, tmp_path, monkeypatch):
    root = tmp_path / "rec"
    media, _ = _seed(engine, root, "b" * 32, ended_days_ago=3)
    with engine.begin() as conn:
        conn.execute(segments.update().values(size_bytes=0))  # コメントのみ相当
    record_retention_approval(control, True, 0, min_gib=10)
    volume = file_identity(media)[0]
    monkeypatch.setattr(maintenance, "_capacity_pressure", lambda *_a: ("free", volume))
    result = run_retention_sweep(engine, control, _settings(archive_retention_days=0, min_free_gib=10), active_session_ids=set())
    assert result["deleted"] == 0 and result["deferred"] == 1 and media.exists()


def test_helpers_for_volume_checks_tolerate_bad_rows(engine, tmp_path):
    media, _ = _seed(engine, tmp_path / "rec", "c" * 32)
    volume, file_id = file_identity(media)
    assert maintenance._archive_has_video_on_volume(engine, "c" * 32, volume) is True
    assert maintenance._archive_has_video_on_volume(engine, "c" * 32, volume + 1) is False
    with engine.begin() as conn:
        conn.execute(segments.update().values(path=str(tmp_path / "gone.mp4")))
    assert maintenance._archive_has_video_on_volume(engine, "c" * 32, volume) is False
    assert maintenance._comment_only_session(engine, "nope") is True


def test_empty_directory_cleanup_never_touches_roots_links_or_non_empty_dirs(tmp_path):
    assert maintenance._is_drive_root(Path(tmp_path.anchor)) and not maintenance._is_drive_root(tmp_path)
    assert maintenance._rmdir_if_empty(Path(tmp_path.anchor)) is False
    full = tmp_path / "full"
    full.mkdir()
    (full / "keep").write_text("x", encoding="utf-8")
    assert maintenance._rmdir_if_empty(full) is False and full.exists()
    assert maintenance._rmdir_if_empty(tmp_path / "missing") is False
    assert maintenance._rmdir_if_empty(Path("relative")) is False
    (tmp_path / "file.txt").write_text("x", encoding="utf-8")
    assert maintenance._rmdir_if_empty(tmp_path / "file.txt") is False
    empty = tmp_path / "empty"
    empty.mkdir()
    assert maintenance._rmdir_if_empty(empty) is True and not empty.exists()
