"""旧2ファイル構成のASSと字幕置換の照合：区間の削除との競合、保留の理由、使用量の数え方。"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path

import pytest
import sqlalchemy as sa

from live_recorder_windows import media_ops
from live_recorder_windows.database import app_state, open_database, segments
from live_recorder_windows.files import file_identity
from live_recorder_windows.maintenance import delete_archive
from live_recorder_windows.media_ops import reconcile_subtitle_replacements, subtitle_hold_message
from live_recorder_windows.migration import Skip, migrate_session
from test_extended_ass_layout import SEG, _setup
from test_storage_migration_skips import SID, _seed, _unchanged


@pytest.fixture
def env(tmp_path: Path):
    old_root, new_root, control = tmp_path / "old", tmp_path / "new", tmp_path / "control"
    for path in (old_root, new_root, control):
        path.mkdir()
    engine = open_database(tmp_path / "m.sqlite3", 5000)
    yield engine, old_root, new_root, control
    engine.dispose()


def _state(engine, key: str, value: str) -> None:
    with engine.begin() as conn:
        conn.execute(app_state.delete().where(app_state.c.key == key))
        conn.execute(app_state.insert().values(key=key, value=value))


def _legacy(engine, segment_id: str, path: Path, identity: tuple[int, int] | None = None) -> None:
    volume, file_id = identity or file_identity(path)
    _state(engine, f"ass_legacy:{segment_id}", json.dumps([str(path), str(volume), str(file_id)]))


def _has_state(engine, key: str) -> bool:
    with engine.connect() as conn:
        return conn.scalar(sa.select(sa.func.count()).where(app_state.c.key == key)) == 1


@pytest.mark.parametrize("key", [f"ass_legacy:{SID}", f"subtitle_replace:{SID}:ass"])
def test_segment_deleted_while_reconciling_drops_the_record(env, monkeypatch, key):
    engine, old_root, _new_root, _control = env
    _seed(engine, old_root)
    _state(engine, key, "{}")

    @contextmanager
    def delete_before_lock(_session_id):
        with engine.begin() as conn:
            conn.execute(segments.delete())
        yield

    monkeypatch.setattr(media_ops, "session_work_lock", delete_before_lock)
    assert reconcile_subtitle_replacements(engine) is True
    assert not _has_state(engine, key)


def test_hardlinked_legacy_ass_holds_operations_with_the_cause(env, tmp_path):
    engine, old_root, new_root, control = env
    video = _seed(engine, old_root)
    legacy = video.with_name("clip_seg001_normal.ass")
    legacy.write_text("standard", encoding="utf-8")
    _legacy(engine, SID, legacy)
    extra = tmp_path / "extra.ass"
    os.link(legacy, extra)

    assert reconcile_subtitle_replacements(engine) is False
    message = subtitle_hold_message(engine, SID, "default")
    assert message == "旧ASSの片付け待ちです（理由: ファイルのリンク数が2以上です）"
    with pytest.raises(Skip, match="旧ASSの片付け待ち.*リンク数"):
        migrate_session(engine, control, new_root, SID, active=set())
    with pytest.raises(RuntimeError, match="旧ASSの片付け待ち.*リンク数"):
        delete_archive(engine, control, SID, active_session_ids=set())
    _unchanged(engine, video, old_root)
    assert legacy.is_file() and _has_state(engine, f"ass_legacy:{SID}")

    extra.unlink()
    assert reconcile_subtitle_replacements(engine) is True
    assert not legacy.exists()
    assert subtitle_hold_message(engine, SID, "default") == "default"


@pytest.mark.parametrize("published", [False, True])
def test_legacy_ass_record_is_kept_until_original_folder_returns(env, published):
    engine, old_root, _, _ = env
    video = _seed(engine, old_root)
    legacy = video.with_name("clip_seg001_normal.ass")
    legacy.write_bytes(b"standard")
    _legacy(engine, SID, legacy)
    if published:
        volume, fid = file_identity(legacy)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == SID).values(
                ass_path=str(legacy), ass_kind="standard", ass_volume_id=str(volume), ass_file_id=str(fid),
            ))
    original = video.parent.rename(old_root / "offline")
    video.parent.mkdir()
    assert not reconcile_subtitle_replacements(engine)
    assert _has_state(engine, f"ass_legacy:{SID}")
    video.parent.rmdir()
    original.rename(video.parent)
    assert reconcile_subtitle_replacements(engine)
    assert not legacy.exists() and not _has_state(engine, f"ass_legacy:{SID}")
    assert video.with_suffix(".ass").exists() == published


def test_legacy_absence_pins_video_and_folder_through_commit(env):
    engine, root, _, _ = env
    video = _seed(engine, root)
    legacy = video.with_suffix(".ass")
    legacy.write_bytes(b"old")
    _legacy(engine, SID, legacy)
    legacy.unlink()
    checked = False

    def try_rename(connection):
        nonlocal checked
        if connection.scalar(sa.select(app_state.c.key).where(app_state.c.key == f"ass_legacy:{SID}")):
            return
        with pytest.raises(PermissionError):
            video.rename(root / "moved.mp4")
        with pytest.raises(PermissionError):
            video.parent.rename(root / "offline")
        checked = True

    sa.event.listen(engine, "commit", try_rename)
    try:
        assert reconcile_subtitle_replacements(engine)
    finally:
        sa.event.remove(engine, "commit", try_rename)
    assert checked and not _has_state(engine, f"ass_legacy:{SID}")
    video.rename(root / "moved.mp4")
    video.parent.rename(root / "offline")


def test_unmounted_volume_is_named_as_the_cause(env, monkeypatch):
    engine, old_root, _new_root, _control = env
    video = _seed(engine, old_root)
    legacy = video.with_name("clip_seg001_normal.ass")
    legacy.write_text("standard", encoding="utf-8")
    _legacy(engine, SID, legacy)
    monkeypatch.setattr(media_ops, "volume_mounted", lambda _path: False)

    assert reconcile_subtitle_replacements(engine) is False
    assert subtitle_hold_message(engine, SID, "default") == "旧ASSの片付け待ちです（理由: 保存先ボリュームが未接続です）"
    assert legacy.is_file()


def test_generation_held_by_legacy_ass_records_the_cause(tmp_path):
    service, engine, video, _gen, _main, normal, _extended = _setup(tmp_path, 8791)
    try:
        normal.write_text("standard", encoding="utf-8")
        _legacy(engine, SEG, normal)
        os.link(normal, tmp_path / "extra.ass")
        assert service.subtitles.run_ass_for_segment(SEG)["ass_state"] == "held"
        with engine.connect() as conn:
            error = conn.scalar(sa.select(segments.c.ass_error).where(segments.c.id == SEG))
        assert error.startswith("旧ASSの片付け待ちです") and str(video.parent) not in error
    finally:
        engine.dispose()


def test_hold_note_keeps_other_reasons_and_disappears_once_settled(tmp_path):
    service, engine, _video, _gen, _main, normal, _extended = _setup(tmp_path, 8793)
    try:
        normal.write_text("standard", encoding="utf-8")
        _legacy(engine, SEG, normal)
        extra = tmp_path / "extra.ass"
        os.link(normal, extra)

        def held_with(**values) -> str | None:
            with engine.begin() as conn:
                conn.execute(segments.update().where(segments.c.id == SEG).values(**values))
            assert service.subtitles.run_ass_for_segment(SEG)["ass_state"] == "held"
            with engine.connect() as conn:
                return conn.scalar(sa.select(segments.c.ass_error).where(segments.c.id == SEG))

        for kind in ("extended", "standard"):
            assert held_with(ass_attempt_kind=kind, ass_state="failed", ass_error="直近の失敗") == "直近の失敗"
        assert held_with(ass_state="partial", ass_error="一部を省略") == "一部を省略"
        assert held_with(ass_state="completed", ass_error=None).startswith("旧ASSの片付け待ちです")

        extra.unlink()
        assert reconcile_subtitle_replacements(engine) is True
        with engine.connect() as conn:
            row = conn.execute(sa.select(segments).where(segments.c.id == SEG)).one()
        assert row.ass_error is None and row.ass_state == "completed"
    finally:
        engine.dispose()


def test_usage_counts_each_file_once_and_forgets_records_without_a_segment(tmp_path):
    service, engine, video, _gen, main, normal, _extended = _setup(tmp_path, 8792)
    try:
        assert service.subtitles.run_ass_for_segment(SEG)["ass_state"] == "completed"
        base = service.recorder.totals()["managed_bytes"]
        # 公開中と同じパス・同じ実体は二重に数えない
        _legacy(engine, SEG, main, (1, 1))
        assert service.recorder.totals()["managed_bytes"] == base
        _legacy(engine, SEG, main)
        assert service.recorder.totals()["managed_bytes"] == base
        normal.write_text("old standard", encoding="utf-8")
        _legacy(engine, SEG, normal)
        assert service.recorder.totals()["managed_bytes"] == base + normal.stat().st_size

        orphan = video.with_name("gone.ass")
        orphan.write_text("orphan", encoding="utf-8")
        _legacy(engine, "f" * 32, orphan)
        assert reconcile_subtitle_replacements(engine) is True
        assert not _has_state(engine, "ass_legacy:" + "f" * 32)
        assert orphan.is_file() and not normal.exists()
        assert service.recorder.totals()["managed_bytes"] == base
    finally:
        engine.dispose()
