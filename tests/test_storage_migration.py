"""保存先の明示的な移行：録画1件ずつ移し、DBを付け替え、途中で落ちても元に戻せる。"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa

from live_recorder_windows import migration
from live_recorder_windows.database import broadcasts, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.migration import (
    MIGRATION_JOURNAL,
    Skip,
    StorageMigrator,
    migrate_session,
    pending_count,
    recover_migration,
)

SID = "a" * 32


@pytest.fixture
def env(tmp_path: Path):
    old_root, new_root, control = tmp_path / "old", tmp_path / "new", tmp_path / "control"
    for path in (old_root, new_root, control):
        path.mkdir()
    engine = open_database(tmp_path / "m.sqlite3", 5000)
    yield engine, old_root, new_root, control
    engine.dispose()


def _session(engine, root: Path, sid: str = SID, *, speech: bool = True) -> Path:
    day = root / "demo" / "2026-11-09"
    day.mkdir(parents=True, exist_ok=True)
    video, srt = day / f"{sid[:4]}_seg001.mp4", day / f"{sid[:4]}_seg001_comment.srt"
    video.write_bytes(b"video-bytes" * 100)
    srt.write_bytes(b"1\n00:00:00,000 --> 00:00:01,000\nhi\n")
    now = datetime.now(UTC).isoformat()
    with engine.begin() as conn:
        bid = int(conn.execute(broadcasts.insert().values(
            platform="tiktok", external_id=f"stream:{sid}", account="demo", title="live",
        )).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id=sid, broadcast_id=bid, started_at=now, ended_at=now, recording_state="valid",
            comment_state="complete", mode="instant", naming_directory=str(day), naming_stem=sid[:4],
        ))
        vv, vf = file_identity(video)
        sv, sf = file_identity(srt)
        values = dict(
            id=sid, session_id=sid, segment_no=1, state="valid",
            temporary_path=str(day / f".{sid}.recording.part"),
            path=str(video), volume_id=str(vv), file_id=str(vf), size_bytes=video.stat().st_size,
            srt_state="completed", srt_path=str(srt), srt_volume_id=str(sv), srt_file_id=str(sf),
            speech_state="none", ass_state="none",
        )
        if speech:
            values["speech_last_good_path"] = str(day / f"{sid[:4]}_seg001_speech.srt")
        conn.execute(segments.insert().values(**values))
    return day


def _row(engine, sid: str = SID):
    with engine.connect() as conn:
        seg = conn.execute(sa.select(segments).where(segments.c.id == sid)).first()
        sess = conn.execute(sa.select(sessions).where(sessions.c.id == sid)).first()
    return seg, sess


@pytest.mark.parametrize("same_volume", [True, False])
def test_session_is_moved_and_records_follow(env, monkeypatch, same_volume):
    engine, old_root, new_root, control = env
    if not same_volume:
        monkeypatch.setattr(migration, "_same_volume", lambda *_: False)
    day = _session(engine, old_root)
    before = file_identity(day / "aaaa_seg001.mp4")
    assert pending_count(engine, new_root.resolve()) == 1

    plan = migrate_session(engine, control, new_root, SID, active=set())

    assert plan is not None
    seg, sess = _row(engine)
    moved = new_root.resolve() / "demo" / "2026-11-09"
    assert seg.path == str(moved / "aaaa_seg001.mp4") and Path(seg.path).read_bytes() == b"video-bytes" * 100
    assert seg.srt_path == str(moved / "aaaa_seg001_comment.srt") and Path(seg.srt_path).is_file()
    assert seg.speech_last_good_path == str(moved / "aaaa_seg001_speech.srt")
    assert sess.naming_directory == str(moved)
    assert (int(seg.volume_id), int(seg.file_id)) == file_identity(Path(seg.path))
    assert (file_identity(Path(seg.path)) == before) is same_volume
    assert not (old_root / "demo").exists() and old_root.is_dir()
    assert not (control / MIGRATION_JOURNAL).exists()
    assert pending_count(engine, new_root.resolve()) == 0


def test_existing_destination_name_is_never_overwritten(env):
    engine, old_root, new_root, control = env
    _session(engine, old_root)
    clash = new_root / "demo" / "2026-11-09" / "aaaa_seg001.mp4"
    clash.parent.mkdir(parents=True)
    clash.write_bytes(b"someone else")

    with pytest.raises(Skip, match="同じ名前"):
        migrate_session(engine, control, new_root, SID, active=set())

    assert clash.read_bytes() == b"someone else"
    assert (old_root / "demo" / "2026-11-09" / "aaaa_seg001.mp4").is_file()
    assert _row(engine)[0].path.startswith(str(old_root.resolve()))


def test_active_or_unfinished_sessions_are_skipped(env):
    engine, old_root, new_root, control = env
    day = _session(engine, old_root)
    with pytest.raises(Skip, match="録画中"):
        migrate_session(engine, control, new_root, SID, active={SID})
    (day / f".{SID}.recording.part").write_bytes(b"part")
    with pytest.raises(Skip, match="一時ファイル"):
        migrate_session(engine, control, new_root, SID, active=set())
    assert (day / "aaaa_seg001.mp4").is_file()


@pytest.mark.parametrize("same_volume", [True, False])
def test_failed_database_update_restores_the_source(env, monkeypatch, same_volume):
    engine, old_root, new_root, control = env
    if not same_volume:
        monkeypatch.setattr(migration, "_same_volume", lambda *_: False)
    day = _session(engine, old_root)
    identity = file_identity(day / "aaaa_seg001.mp4")

    def broken(*_args):
        raise RuntimeError("db down")

    monkeypatch.setattr(migration, "_commit", broken)
    with pytest.raises(RuntimeError):
        migrate_session(engine, control, new_root, SID, active=set())

    assert file_identity(day / "aaaa_seg001.mp4") == identity
    assert not (new_root / "demo").exists()
    assert _row(engine)[0].path == str(day.resolve() / "aaaa_seg001.mp4")
    assert not (control / MIGRATION_JOURNAL).exists()


@pytest.mark.parametrize("same_volume", [True, False])
def test_restart_before_commit_rolls_back(env, monkeypatch, same_volume):
    engine, old_root, new_root, control = env
    if not same_volume:
        monkeypatch.setattr(migration, "_same_volume", lambda *_: False)
    day = _session(engine, old_root)
    identity = file_identity(day / "aaaa_seg001.mp4")

    class Crash(BaseException):
        pass

    def crash(*_args):
        raise Crash()

    monkeypatch.setattr(migration, "_commit", crash)
    monkeypatch.setattr(migration, "_rollback", lambda plan: None)  # プロセスが落ちて片付けが走らない状態
    monkeypatch.setattr(migration, "_write_journal", _keep_journal(migration._write_journal))
    with pytest.raises(Crash):
        migrate_session(engine, control, new_root, SID, active=set())
    monkeypatch.undo()

    assert recover_migration(engine, control) == "rolled_back"
    assert file_identity(day / "aaaa_seg001.mp4") == identity
    assert not (new_root / "demo").exists()
    assert not (control / MIGRATION_JOURNAL).exists()


def test_restart_after_commit_finishes_source_cleanup(env, monkeypatch):
    engine, old_root, new_root, control = env
    monkeypatch.setattr(migration, "_same_volume", lambda *_: False)
    day = _session(engine, old_root)

    class Crash(BaseException):
        pass

    def crash(*_args):
        raise Crash()

    monkeypatch.setattr(migration, "_finish", crash)
    with pytest.raises(Crash):
        migrate_session(engine, control, new_root, SID, active=set())
    monkeypatch.undo()
    assert (day / "aaaa_seg001.mp4").is_file()

    assert recover_migration(engine, control) == "completed"
    assert not (old_root / "demo").exists()
    assert Path(_row(engine)[0].path).is_file()
    assert not (control / MIGRATION_JOURNAL).exists()


def _keep_journal(original):
    """片付け時の途中経過の削除だけを止め、落ちた直後の状態を残す。"""
    def write(control, value):
        if value is not None:
            original(control, value)
    return write


class _Events:
    def notify(self, *_names):
        pass


class _Recorder:
    active: dict = {}


def test_migrator_runs_every_pending_session_and_reports_skips(env):
    engine, old_root, new_root, control = env
    _session(engine, old_root, SID)
    _session(engine, old_root, "b" * 32)
    clash = new_root / "demo" / "2026-11-09" / "bbbb_seg001.mp4"
    clash.parent.mkdir(parents=True)
    clash.write_bytes(b"x")
    settings = {"storage": {"min_free_gib": 0}}
    runner = StorageMigrator(engine, control, settings, _Recorder(), _Events(), lambda: new_root)

    runner.start()
    for _ in range(200):
        if not runner.running:
            break
        threading.Event().wait(0.05)

    result = runner.latest()
    assert result["state"] == "completed"
    assert result["target_count"] == 2 and result["migrated"] == 1 and result["skipped"] == 1
    assert result["skipped_items"][0]["session_id"] == "b" * 32
    assert runner.pending() == 1


def _wait(runner):
    for _ in range(200):
        if not runner.running:
            break
        threading.Event().wait(0.05)
    return runner.latest()


def test_stuck_rollback_stops_run_and_keeps_journal_for_recovery(env, monkeypatch):
    """1件目を戻せなかったら控えを残して実行を止め、2件目の計画で上書きしない（R-1）。"""
    engine, old_root, new_root, control = env
    monkeypatch.setattr(migration, "_same_volume", lambda *_: False)
    _session(engine, old_root, SID)
    _session(engine, old_root, "b" * 32)

    def broken(*_args):
        raise RuntimeError("db down")

    monkeypatch.setattr(migration, "_commit", broken)
    monkeypatch.setattr(migration, "_rollback", lambda plan: ["aaaa_seg001.mp4"])
    runner = StorageMigrator(engine, control, {"storage": {"min_free_gib": 0}}, _Recorder(), _Events(), lambda: new_root)
    runner.start()
    result = _wait(runner)

    assert result["state"] == "failed" and "戻せなかった" in result["reason"]
    assert result["migrated"] == 0 and result["skipped"] == 0
    journal = migration._read_journal(control)
    assert journal is not None and journal["phase"] == "copying"
    first = journal["session_id"]
    other = ({SID, "b" * 32} - {first}).pop()
    assert not (new_root / "demo" / "2026-11-09" / f"{other[:4]}_seg001.mp4").exists()

    # 次の実行も控えを上書きせずに止まる
    runner.start()
    result = _wait(runner)
    assert result["state"] == "failed" and "後始末" in result["reason"]
    assert migration._read_journal(control)["session_id"] == first

    monkeypatch.undo()
    assert recover_migration(engine, control) == "rolled_back"
    assert not (control / MIGRATION_JOURNAL).exists()
    assert (old_root / "demo" / "2026-11-09" / f"{first[:4]}_seg001.mp4").is_file()
    assert not (new_root / "demo" / "2026-11-09" / f"{first[:4]}_seg001.mp4").exists()
