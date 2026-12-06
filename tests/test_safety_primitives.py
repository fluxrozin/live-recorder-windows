"""所有照合付きファイル操作・共有外部通信枠・再試行予算：安全側に倒れることの検証。"""

from __future__ import annotations

import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from live_recorder_windows import files, retry_budget
from live_recorder_windows.database import broadcasts, open_database
from live_recorder_windows.external import Budget, ExternalHeld
from live_recorder_windows.runtime import exclusive

# ---------------------------------------------------------------- files


def test_checked_local_path_rejects_relative_unc_and_traversal(tmp_path):
    for bad in (Path("relative.txt"), Path("\\\\host\\share\\x"), tmp_path / ".." / "x"):
        with pytest.raises(ValueError, match="絶対パス"):
            files.checked_local_path(bad)


def test_checked_local_path_rejects_a_junction_component(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    os.system(f'mklink /J "{link}" "{real}" >nul')
    if not link.exists():
        pytest.skip("junction を作成できない環境")
    with pytest.raises(ValueError, match="再解析ポイント"):
        files.checked_local_path(link / "child.txt")


def test_overlaps_is_symmetric_and_excludes_siblings(tmp_path):
    parent, child, sibling = tmp_path / "a", tmp_path / "a" / "b", tmp_path / "ab"
    assert files.overlaps(parent, child) and files.overlaps(child, parent) and files.overlaps(parent, parent)
    assert not files.overlaps(parent, sibling)


def test_volume_mounted_distinguishes_missing_drive_from_missing_file(tmp_path):
    assert files.volume_mounted(tmp_path / "does-not-exist.txt") is True
    assert files.volume_mounted(Path("relative")) is False
    assert files.volume_mounted(Path("\\\\host\\share\\a")) is False
    used = {p[0].upper() for p in (f"{c}:" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ") if Path(p + "\\").exists()}
    free = next(c for c in "ZYXWVUTSRQPONMLKJIHGFEDCBA" if c not in used)
    assert files.volume_mounted(Path(f"{free}:\\missing.txt")) is False


def test_require_ntfs_accepts_the_temp_volume_even_for_future_paths(tmp_path):
    files.require_ntfs(tmp_path / "not" / "created" / "yet")


def test_session_work_lock_is_reentrant_and_shared_per_session():
    first = files.session_work_lock("sess-x")
    assert files.session_work_lock("sess-x") is first
    assert files.session_work_lock("sess-y") is not first
    with first, first:  # RLock
        pass


def test_file_identity_rejects_hardlinks_directories_and_missing(tmp_path):
    f = tmp_path / "a.bin"
    f.write_bytes(b"x")
    identity = files.file_identity(f)
    os.link(f, tmp_path / "b.bin")
    with pytest.raises(ValueError, match="一意"):
        files.file_identity(f)
    with pytest.raises(ValueError, match="一意"):
        files.file_identity(tmp_path)
    with pytest.raises(FileNotFoundError):
        files.file_identity(tmp_path / "nope")
    with pytest.raises(ValueError, match="一意"):
        files.owned_file_size(tmp_path / "b.bin", identity)


def test_owned_file_size_is_zero_for_a_replaced_generation(tmp_path):
    f = tmp_path / "a.bin"
    f.write_bytes(b"12345")
    identity = files.file_identity(f)
    assert files.owned_file_size(f, identity) == 5
    f.unlink()
    f.write_bytes(b"123456789")
    new_identity = files.file_identity(f)
    assert files.owned_file_size(f, identity) == (9 if new_identity == identity else 0)
    assert files.owned_file_size(f, new_identity) == 9


def test_write_new_never_overwrites_and_leaves_no_temp_files(tmp_path):
    target = tmp_path / "out.json"
    files.write_new(target, b'{"a":1}')
    assert target.read_bytes() == b'{"a":1}'
    with pytest.raises(OSError):
        files.write_new(target, b"overwrite")
    assert target.read_bytes() == b'{"a":1}'
    assert not list(tmp_path.glob(".pending-*"))


def test_publish_new_checks_name_directory_and_generation(tmp_path):
    src = tmp_path / "src.part"
    src.write_bytes(b"data")
    identity = files.file_identity(src)
    sub = tmp_path / "sub"
    sub.mkdir()
    with pytest.raises(ValueError, match="同一ディレクトリ"):
        files.publish_new(src, src)
    with pytest.raises(ValueError, match="同一ディレクトリ"):
        files.publish_new(src, sub / "x")
    with pytest.raises(ValueError, match="変更"):
        files.publish_new(src, tmp_path / "dst", expected_id=(identity[0], identity[1] + 1))
    files.publish_new(src, tmp_path / "dst", expected_id=identity)
    assert (tmp_path / "dst").read_bytes() == b"data" and not src.exists()


def test_publish_new_refuses_to_replace_an_existing_name(tmp_path):
    src, dst = tmp_path / "src.part", tmp_path / "dst"
    src.write_bytes(b"new")
    dst.write_bytes(b"precious")
    with pytest.raises(OSError):
        files.publish_new(src, dst)
    assert dst.read_bytes() == b"precious" and src.read_bytes() == b"new"


def test_replace_owned_swaps_content_and_discards_the_old_generation(tmp_path):
    dst, src = tmp_path / "x.srt", tmp_path / ".x.new"
    dst.write_bytes(b"old")
    src.write_bytes(b"new")
    old_id = files.file_identity(dst)
    files.replace_owned(src, dst, old_id)
    assert dst.read_bytes() == b"new" and not src.exists()
    assert not list(tmp_path.glob(".x.srt.*.replaced"))


def test_replace_owned_keeps_the_parked_generation_when_requested(tmp_path):
    dst, src, parked = tmp_path / "x.srt", tmp_path / ".x.new", tmp_path / ".x.parked"
    dst.write_bytes(b"old")
    src.write_bytes(b"new")
    src_id = files.file_identity(src)
    files.replace_owned(src, dst, files.file_identity(dst), parked_path=parked, source_id=src_id)
    assert dst.read_bytes() == b"new" and parked.read_bytes() == b"old"


def test_replace_owned_rolls_back_when_the_source_generation_is_wrong(tmp_path):
    dst, src = tmp_path / "x.srt", tmp_path / ".x.new"
    dst.write_bytes(b"old")
    src.write_bytes(b"new")
    wrong = (1, 2)
    with pytest.raises(ValueError):
        files.replace_owned(src, dst, files.file_identity(dst), source_id=wrong)
    assert dst.read_bytes() == b"old" and src.read_bytes() == b"new"
    assert not list(tmp_path.glob("*.replaced"))


def test_replace_owned_refuses_changed_destination_and_bad_parking_names(tmp_path):
    dst, src = tmp_path / "x.srt", tmp_path / ".x.new"
    dst.write_bytes(b"old")
    src.write_bytes(b"new")
    with pytest.raises(ValueError, match="変更"):
        files.replace_owned(src, dst, (1, 1))
    with pytest.raises(ValueError, match="同一ディレクトリ"):
        files.replace_owned(src, src, files.file_identity(dst))
    with pytest.raises(ValueError, match="退避先"):
        files.replace_owned(src, dst, files.file_identity(dst), parked_path=tmp_path / "other" / "p")
    with pytest.raises(ValueError, match="退避先"):
        files.replace_owned(src, dst, files.file_identity(dst), parked_path=dst)
    assert dst.read_bytes() == b"old"


def test_move_owned_moves_without_replacing(tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"video")
    (tmp_path / "dir").mkdir()
    identity = files.file_identity(src)
    with pytest.raises(ValueError, match="同じ"):
        files.move_owned(src, src, identity)
    with pytest.raises(ValueError, match="変更"):
        files.move_owned(src, tmp_path / "dir" / "a.mp4", (9, 9))
    (tmp_path / "dir" / "a.mp4").write_bytes(b"existing")
    with pytest.raises(OSError):
        files.move_owned(src, tmp_path / "dir" / "a.mp4", identity)
    assert (tmp_path / "dir" / "a.mp4").read_bytes() == b"existing" and src.exists()
    files.move_owned(src, tmp_path / "dir" / "b.mp4", identity)
    assert (tmp_path / "dir" / "b.mp4").read_bytes() == b"video" and not src.exists()


def test_remove_owned_only_deletes_the_expected_generation(tmp_path):
    f = tmp_path / "gone.bin"
    f.write_bytes(b"x")
    identity = files.file_identity(f)
    with pytest.raises(ValueError, match="変更"):
        files.remove_owned(f, (identity[0], identity[1] + 1))
    with pytest.raises(ValueError, match="変更"):
        files.remove_owned(f, identity, require_empty=True)
    assert f.exists()
    files.remove_owned(f, identity)
    assert not f.exists()
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    files.remove_owned(empty, files.file_identity(empty), require_empty=True)
    assert not empty.exists()


def test_reserve_media_output_pins_an_exclusive_temp_file(tmp_path):
    out = tmp_path / "enc.part"
    with files.reserve_media_output(out) as identity:
        assert identity == files.file_identity(out)
        assert out.stat().st_size == 0
    out.unlink()
    out.write_bytes(b"")
    with pytest.raises(FileExistsError):
        with files.reserve_media_output(out):
            pass


def test_pin_media_input_requires_the_checked_generation(tmp_path):
    media = tmp_path / "in.mp4"
    media.write_bytes(b"frames")
    identity = files.file_identity(media)
    with files.pin_media_input(media, identity):
        assert media.read_bytes() == b"frames"
    with pytest.raises(ValueError, match="入力メディア"):
        with files.pin_media_input(media, (identity[0], identity[1] + 1)):
            pass


# ---------------------------------------------------------------- external budget


def _budget(tmp_path, *, locked=False) -> Budget:
    return Budget(tmp_path / "budget.sqlite3", lock_path=tmp_path / "budget.lock" if locked else None)


def test_budget_allows_up_to_maximum_then_holds_transiently(tmp_path):
    budget = _budget(tmp_path)
    expires = time.time() + 600
    for _ in range(3):
        budget.reserve("tiktok", maximum=3, seconds=60, expires=expires)
    with pytest.raises(ExternalHeld) as caught:
        budget.reserve("tiktok", maximum=3, seconds=60, expires=expires)
    assert caught.value.transient is True and "上限" in str(caught.value)
    budget.reserve("twitcasting", maximum=3, seconds=60, expires=expires)  # 別枠は独立


def test_budget_window_slides(tmp_path):
    budget = _budget(tmp_path)
    expires = time.time() + 600
    budget.reserve("s", maximum=1, seconds=0.2, expires=expires)
    with pytest.raises(ExternalHeld):
        budget.reserve("s", maximum=1, seconds=0.2, expires=expires)
    time.sleep(0.3)
    budget.reserve("s", maximum=1, seconds=0.2, expires=expires)


def test_budget_headroom_reserves_capacity_but_never_blocks_entirely(tmp_path):
    budget = _budget(tmp_path)
    expires = time.time() + 600
    budget.reserve("s", maximum=3, seconds=60, expires=expires, headroom=2)
    with pytest.raises(ExternalHeld):
        budget.reserve("s", maximum=3, seconds=60, expires=expires, headroom=2)
    budget.reserve("h", maximum=2, seconds=60, expires=expires, headroom=99)  # 最低1回は通る


def test_expired_grant_is_terminal_not_transient(tmp_path):
    with pytest.raises(ExternalHeld) as caught:
        _budget(tmp_path).reserve("s", maximum=5, seconds=60, expires=time.time() - 1)
    assert caught.value.transient is False and "期限" in str(caught.value)


def test_cooldown_blocks_until_expiry_and_never_shortens(tmp_path):
    budget = _budget(tmp_path)
    expires = time.time() + 600
    budget.cooldown("s", time.time() + 120)
    budget.cooldown("s", time.time() + 1)  # 短縮しない
    with pytest.raises(ExternalHeld) as caught:
        budget.reserve("s", maximum=10, seconds=60, expires=expires)
    assert caught.value.transient is True and "待機中" in str(caught.value)
    budget.reserve("other", maximum=10, seconds=60, expires=expires)


def test_future_dated_attempts_are_treated_as_clock_skew(tmp_path):
    budget = _budget(tmp_path)
    expires = time.time() + 600
    budget.reserve("s", maximum=10, seconds=60, expires=expires)
    with sqlite3.connect(budget.path) as db:
        db.execute("UPDATE consumption SET attempted = ?", (time.time() + 3600,))
    with pytest.raises(ExternalHeld, match="時計"):
        budget.reserve("s", maximum=10, seconds=60, expires=expires)


def test_old_consumption_rows_are_pruned(tmp_path):
    budget = _budget(tmp_path)
    budget.reserve("s", maximum=10, seconds=60, expires=time.time() + 600)
    with sqlite3.connect(budget.path) as db:
        db.execute("UPDATE consumption SET attempted = ?", (time.time() - 200000,))
    budget.reserve("s", maximum=10, seconds=60, expires=time.time() + 600)
    with sqlite3.connect(budget.path) as db:
        assert db.execute("SELECT COUNT(*) FROM consumption").fetchone()[0] == 1


def test_shared_lock_contention_becomes_a_transient_hold(tmp_path, monkeypatch):
    budget = _budget(tmp_path, locked=True)
    monkeypatch.setattr("live_recorder_windows.external.time.sleep", lambda _s: None)
    ticks = iter([0.0, 0.5, 3.0, 3.1])
    monkeypatch.setattr("live_recorder_windows.external.time.monotonic", lambda: next(ticks, 99.0))
    with exclusive(budget.lock_path, create=True):
        with pytest.raises(ExternalHeld) as caught:
            budget.reserve("s", maximum=5, seconds=60, expires=time.time() + 60)
    assert caught.value.transient is True and "ロック" in str(caught.value)


def test_locked_budget_works_when_uncontended(tmp_path):
    budget = _budget(tmp_path, locked=True)
    budget.reserve("s", maximum=1, seconds=60, expires=time.time() + 60)
    budget.cooldown("s", time.time() + 5)
    with pytest.raises(ExternalHeld):
        budget.reserve("s", maximum=5, seconds=60, expires=time.time() + 60)


def test_external_held_defaults_to_non_transient():
    assert ExternalHeld("x").transient is False and ExternalHeld().args == ("",)


# ---------------------------------------------------------------- retry budget


@pytest.fixture
def engine(tmp_path):
    return open_database(tmp_path / "rb.sqlite3", 5000)


def _broadcast(engine) -> int:
    with engine.begin() as conn:
        return int(conn.execute(broadcasts.insert().values(
            platform="tiktok", external_id="e1", account="a", title="t")).inserted_primary_key[0])


def test_owner_keys_differ_between_auto_and_instant_modes():
    assert retry_budget.budget_owner_key("auto", 7, "sess", "recording") == "auto:7:recording"
    assert retry_budget.budget_owner_key("instant", 7, "sess", "recording") == "instant:sess:recording"


def test_attempts_consume_initial_then_retries_then_exhaust_permanently(engine):
    key = "auto:1:recording"
    ok, first, _ = retry_budget.reserve_attempt(engine, owner_key=key, job_kind="recording", max_attempts=2)
    assert ok and first
    results = [retry_budget.reserve_attempt(engine, owner_key=key, job_kind="recording", max_attempts=2) for _ in range(3)]
    assert [r[0] for r in results] == [True, True, False]
    assert results[2][2] == "retry_exhausted"
    assert len({first, results[0][1], results[1][1]}) == 3  # 試行IDは毎回別
    again = retry_budget.reserve_attempt(engine, owner_key=key, job_kind="recording", max_attempts=99)
    assert again[:1] == (False,) and again[2] == "retry_exhausted"  # 一度枯渇したら増枠しても再開しない
    assert retry_budget.get_budget(engine, key)["consumed"] == 2


def test_backoff_blocks_until_due_and_future_updated_at_is_held(engine):
    key = "auto:2:recording"
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    retry_budget.reserve_attempt(engine, owner_key=key, job_kind="recording", max_attempts=5, now=t0)
    retry_budget.record_backoff(engine, owner_key=key, delay_seconds=30, now=t0)
    assert retry_budget.reserve_attempt(
        engine, owner_key=key, job_kind="recording", max_attempts=5, now=t0 + timedelta(seconds=29))[2] == "backoff_waiting"
    assert retry_budget.reserve_attempt(
        engine, owner_key=key, job_kind="recording", max_attempts=5, now=t0 + timedelta(seconds=31))[0] is True
    # 時計巻戻り：updated_at が現在より1分以上未来なら保守的に保留
    retry_budget.record_backoff(engine, owner_key=key, delay_seconds=1, now=t0 + timedelta(hours=1))
    held = retry_budget.reserve_attempt(
        engine, owner_key=key, job_kind="recording", max_attempts=5, now=t0 + timedelta(hours=1, seconds=5) - timedelta(hours=2))
    assert held[:1] == (False,) and held[2] == "backoff_waiting"


def test_suppression_reason_stops_attempts_and_clears_with_explicit_none(engine):
    key = "instant:s:comments"
    retry_budget.reserve_attempt(engine, owner_key=key, job_kind="comments", max_attempts=3)
    retry_budget.record_backoff(engine, owner_key=key, delay_seconds=0, suppression_reason="auth_failed")
    assert retry_budget.reserve_attempt(engine, owner_key=key, job_kind="comments", max_attempts=3) == (False, None, "auth_failed")
    retry_budget.record_backoff(engine, owner_key=key, delay_seconds=0)
    assert retry_budget.reserve_attempt(engine, owner_key=key, job_kind="comments", max_attempts=3)[0] is True


def test_auto_recording_block_reflects_budget_state(engine):
    assert retry_budget.is_auto_recording_blocked(engine, 5) == (False, None)
    key = "auto:5:recording"
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    retry_budget.reserve_attempt(engine, owner_key=key, job_kind="recording", max_attempts=1, now=t0)
    assert retry_budget.is_auto_recording_blocked(engine, 5, now=t0) == (False, None)
    retry_budget.record_backoff(engine, owner_key=key, delay_seconds=60, now=t0)
    assert retry_budget.is_auto_recording_blocked(engine, 5, now=t0 + timedelta(seconds=1)) == (True, "backoff_waiting")
    assert retry_budget.is_auto_recording_blocked(engine, 5, now=t0 + timedelta(seconds=61)) == (False, None)
    retry_budget.reserve_attempt(engine, owner_key=key, job_kind="recording", max_attempts=1, now=t0 + timedelta(seconds=61))
    assert retry_budget.is_auto_recording_blocked(engine, 5, now=t0 + timedelta(seconds=62)) == (True, "retry_exhausted")
    retry_budget.record_backoff(engine, owner_key=key, delay_seconds=0, suppression_reason="manual_stop")
    with engine.connect() as conn:
        assert retry_budget.is_auto_recording_blocked(engine, 5, connection=conn) == (True, "manual_stop")


def test_manual_stop_suppression_is_not_overwritten_by_automatic_reasons(engine):
    bid = _broadcast(engine)
    assert retry_budget.is_broadcast_auto_suppressed(engine, bid) == (False, None)
    assert retry_budget.is_broadcast_auto_suppressed(engine, 9999) == (False, None)
    retry_budget.suppress_broadcast_auto(engine, bid, "retry_exhausted")
    assert retry_budget.is_broadcast_auto_suppressed(engine, bid) == (True, "retry_exhausted")
    retry_budget.suppress_broadcast_auto(engine, bid)  # manual_stop は上書き可
    assert retry_budget.is_broadcast_auto_suppressed(engine, bid) == (True, "manual_stop")
    retry_budget.suppress_broadcast_auto(engine, bid, "retry_exhausted")
    assert retry_budget.is_broadcast_auto_suppressed(engine, bid) == (True, "manual_stop")
    with engine.begin() as conn:  # 呼出側の取引を使う経路
        retry_budget.suppress_broadcast_auto(engine, bid, "other", connection=conn)
    assert retry_budget.is_broadcast_auto_suppressed(engine, bid)[1] == "manual_stop"


def test_gaps_are_append_only_ordered_and_reasons_are_sanitized(engine):
    from live_recorder_windows.database import sessions

    bid = _broadcast(engine)
    now = datetime.now(UTC).isoformat()
    with engine.begin() as conn:
        conn.execute(sessions.insert().values(
            id="s1", broadcast_id=bid, started_at=now, recording_state="recording",
            comment_state="collecting", mode="auto"))
    retry_budget.record_gap(engine, session_id="s1", job_kind="comments", gap_kind="disconnect", reason="first")
    retry_budget.record_gap(engine, session_id="s1", job_kind="recording", gap_kind="stall", reason="second",
                            started_at="2026-01-01T00:00:00+00:00", ended_at="2026-01-01T00:00:05+00:00")
    gaps = retry_budget.list_gaps(engine, "s1")
    assert [g["reason"] for g in gaps] == ["first", "second"] and gaps[1]["ended_at"]
    assert retry_budget.list_gaps(engine, "other") == []
