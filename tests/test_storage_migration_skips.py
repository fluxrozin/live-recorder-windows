"""保存先移行の拒否条件：確認できないものは移さず、元のファイルと記録をそのまま残す。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa

from live_recorder_windows import migration
from live_recorder_windows.database import broadcasts, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.migration import MIGRATION_JOURNAL, Skip, migrate_session, pending_count, recover_migration

SID = "b" * 32


@pytest.fixture
def env(tmp_path: Path):
    old_root, new_root, control = tmp_path / "old", tmp_path / "new", tmp_path / "control"
    for path in (old_root, new_root, control):
        path.mkdir()
    engine = open_database(tmp_path / "m.sqlite3", 5000)
    yield engine, old_root, new_root, control
    engine.dispose()


def _seed(engine, root: Path, *, ended=True, naming=True, seg_state="valid", temp: Path | None = None) -> Path:
    day = root / "demo" / "2026-11-09"
    day.mkdir(parents=True, exist_ok=True)
    video = day / "clip_seg001.mp4"
    video.write_bytes(b"v" * 64)
    now = datetime.now(UTC).isoformat()
    with engine.begin() as conn:
        bid = int(conn.execute(broadcasts.insert().values(
            platform="tiktok", external_id="s", account="demo", title="t")).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id=SID, broadcast_id=bid, started_at=now, ended_at=now if ended else None,
            recording_state="valid", comment_state="complete", mode="instant",
            naming_directory=str(day) if naming else None, naming_stem="clip"))
        vol, fid = file_identity(video)
        conn.execute(segments.insert().values(
            id=SID, session_id=SID, segment_no=1, state=seg_state, path=str(video),
            temporary_path=str(temp if temp else day / f".{SID}.recording.part"), volume_id=str(vol), file_id=str(fid),
            size_bytes=64, srt_state="none", speech_state="none", ass_state="none"))
    return video


def _unchanged(engine, video: Path, old_root: Path) -> None:
    assert video.read_bytes() == b"v" * 64
    with engine.connect() as conn:
        assert conn.scalar(sa.select(segments.c.path).where(segments.c.id == SID)) == str(video)
    assert old_root.exists()


@pytest.mark.parametrize(
    ("seed", "active", "message"),
    [
        ({}, {SID}, "録画中"),
        ({"ended": False}, set(), "確定終了"),
        ({"seg_state": "running"}, set(), "進行中"),
        ({"naming": False}, set(), "保存フォルダの記録"),
    ],
)
def test_unsafe_sessions_are_skipped_without_touching_anything(env, seed, active, message):
    engine, old_root, new_root, control = env
    video = _seed(engine, old_root, **seed)
    with pytest.raises(Skip, match=message):
        migrate_session(engine, control, new_root, SID, active=active)
    _unchanged(engine, video, old_root)
    assert not (new_root / "demo").exists() and not (control / MIGRATION_JOURNAL).exists()


def test_a_file_replaced_since_recording_is_not_migrated(env):
    engine, old_root, new_root, control = env
    video = _seed(engine, old_root)
    video.unlink()
    video.write_bytes(b"v" * 64)  # 同名・同サイズでも別実体
    with pytest.raises(Skip, match="一致しません"):
        migrate_session(engine, control, new_root, SID, active=set())
    assert video.exists() and not (new_root / "demo").exists()


def test_a_missing_source_file_is_reported_by_name(env):
    engine, old_root, new_root, control = env
    video = _seed(engine, old_root)
    video.unlink()
    with pytest.raises(Skip, match="clip_seg001.mp4"):
        migrate_session(engine, control, new_root, SID, active=set())


def test_leftover_temporary_file_outside_the_new_root_blocks_the_session(env):
    engine, old_root, new_root, control = env
    part = old_root / "demo" / "2026-11-09" / f".{SID}.recording.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"partial")
    video = _seed(engine, old_root, temp=part)
    with pytest.raises(Skip, match="一時ファイル"):
        migrate_session(engine, control, new_root, SID, active=set())
    _unchanged(engine, video, old_root)
    assert part.exists()


def test_an_already_absent_temporary_file_does_not_block(env):
    engine, old_root, new_root, control = env
    _seed(engine, old_root, temp=old_root / "demo" / "2026-11-09" / "gone.part")
    assert migrate_session(engine, control, new_root, SID, active=set()) is not None


def test_unknown_session_or_nothing_outside_the_root_means_nothing_to_do(env):
    engine, old_root, new_root, control = env
    assert migrate_session(engine, control, new_root, "0" * 32, active=set()) is None
    _seed(engine, new_root)  # すでに新しい保存先にある
    assert migrate_session(engine, control, new_root, SID, active=set()) is None
    assert pending_count(engine, new_root.resolve()) == 0


def test_unmounted_source_drive_is_reported_instead_of_treated_as_missing(env, monkeypatch):
    engine, old_root, new_root, control = env
    video = _seed(engine, old_root)
    monkeypatch.setattr(migration, "volume_mounted", lambda _p: False)
    with pytest.raises(Skip, match="ドライブ"):
        migrate_session(engine, control, new_root, SID, active=set())
    _unchanged(engine, video, old_root)


def test_copy_failure_midway_leaves_the_original_and_no_destination(env, monkeypatch):
    engine, old_root, new_root, control = env
    video = _seed(engine, old_root)
    monkeypatch.setattr(migration, "_same_volume", lambda *_: False)

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(migration, "_copy_verified", broken)
    with pytest.raises(OSError):
        migrate_session(engine, control, new_root, SID, active=set())
    _unchanged(engine, video, old_root)
    assert not any(p.is_file() for p in new_root.rglob("*"))
    _unchanged(engine, video, old_root)


def test_copy_verification_detects_source_changes_and_corruption(tmp_path):
    src = tmp_path / "src.bin"
    src.write_bytes(b"abc" * 1000)
    expected = file_identity(src)
    seen = []
    result = migration._copy_verified(src, expected, tmp_path / "dst.bin", seen.append)
    assert result == file_identity(tmp_path / "dst.bin") and seen == [result]
    assert (tmp_path / "dst.bin").read_bytes() == src.read_bytes()
    with pytest.raises(ValueError, match="変更"):
        migration._copy_verified(src, (expected[0], expected[1] + 1), tmp_path / "dst2.bin", lambda _i: None)
    assert migration._sha256(src) == migration._sha256(tmp_path / "dst.bin")


def test_recover_without_a_journal_is_a_noop(env):
    engine, _old, _new, control = env
    assert recover_migration(engine, control) is None
