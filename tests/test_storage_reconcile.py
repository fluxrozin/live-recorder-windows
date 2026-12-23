"""保存済み世代と走査中に動いた世代、実際の異常を区別する。"""

import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_recorder_windows import files, maintenance, media_ops
from live_recorder_windows.database import app_state, segments
from live_recorder_windows.files import file_identity
from test_subtitles_behavior import _add_comment, _cue, _seg, world  # noqa: F401


@pytest.fixture
def scan(world):  # noqa: F811
    reconciler = maintenance.StorageReconciler(
        world.engine, world.pipe.settings, world.tmp, "test", SimpleNamespace(active={}), world.pipe.events,
    )

    def run():
        reconciler.start()
        deadline = time.monotonic() + 5
        while (result := reconciler.latest())["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert result["state"] == "completed"
        assert result["target_count"] == result["checked"] == result["ok"] + result["unconfirmed"] + sum(
            count for issue, count in result["issue_counts"].items() if issue not in ("unregistered", "orphan_temp")
        )
        return result

    return run


def _speech(env, text):
    env.pipe._commit_transcript(_seg(env), [_cue(100, 900, text)], 0, env.base.isoformat())


def _both(env):
    _add_comment(env, "c1", "コメント", 1000)
    env.pipe.regenerate_comment_srt("seg1")
    _speech(env, "旧")
    env.pipe.export_speech_srt("seg1")


@pytest.mark.parametrize("kind", ["srt", "speech"])
def test_delete_one_srt_keeps_sources_and_stops_refresh_until_export(world, scan, kind):  # noqa: F811
    world.pipe.settings["paths"]["recording_root"] = str(world.tmp)
    _both(world)
    ass = world.video.with_suffix(".ass")
    ass.write_bytes(b"keep")
    vol, fid = file_identity(ass)
    with world.engine.begin() as conn:
        conn.execute(segments.update().values(
            ass_kind="extended", ass_path=str(ass), ass_volume_id=str(vol), ass_file_id=str(fid),
        ))
    seg = _seg(world)
    target = Path(getattr(seg, kind + "_path"))
    other = Path(seg.speech_path if kind == "srt" else seg.srt_path)
    other_bytes = other.read_bytes()
    generation = media_ops.srt_generation(seg, kind)
    assert world.pipe.delete_srt(seg.id, kind, generation)["removed"]
    after = _seg(world)
    assert not target.exists() and other.read_bytes() == other_bytes
    assert ass.read_bytes() == b"keep" and after.ass_path == seg.ass_path and world.video.exists()
    assert (after.transcript_generation, after.transcript_json) == (seg.transcript_generation, seg.transcript_json)
    assert after.speech_last_good_at == seg.speech_last_good_at
    for suffix in ("_path", "_volume_id", "_file_id"):
        assert getattr(after, kind + suffix) is None
    if kind == "srt":
        assert after.srt_state == "unexported" and not after.srt_saved_at
    else:
        assert after.speech_export_state == "unexported" and not after.speech_srt_saved_at and not after.speech_last_good_path
    assert scan()["ok"] == 3
    world.pipe.save_comment_sync(seg.id, sync_offset_ms=200)
    _speech(world, "新")
    assert not target.exists()
    if kind == "srt":
        world.pipe.regenerate_comment_srt(seg.id)
        assert "00:00:01,200" in target.read_text(encoding="utf-8")
    else:
        world.pipe.export_speech_srt(seg.id)
        assert "新" in target.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError, match="変わりました"):
        world.pipe.delete_srt(seg.id, kind, generation)
    assert scan()["ok"] == 4


def test_delete_srt_refuses_foreign_offline_locked_or_migrating_and_can_clear_absent(world, scan, monkeypatch):  # noqa: F811
    world.pipe.settings["paths"]["recording_root"] = str(world.tmp)
    _both(world)
    seg = _seg(world)
    path = Path(seg.speech_path)
    generation = media_ops.srt_generation(seg, "speech")

    def delete():
        return world.pipe.delete_srt(seg.id, "speech", generation)

    with monkeypatch.context() as mp:
        mp.setattr(world.pipe, "migration_running", lambda: True)
        with pytest.raises(RuntimeError, match="移行"):
            delete()
    with monkeypatch.context() as mp:
        mp.setattr(world.pipe, "_archive_deletion_recorded", lambda _: True)
        with pytest.raises(RuntimeError, match="アーカイブ"):
            delete()
    with path.open("rb"), pytest.raises(RuntimeError):
        delete()
    assert path.exists() and _seg(world).speech_path == str(path)
    assert scan()["ok"] == 3
    # 動画が差し替わっていれば、SRTの実体が一致していても消さない
    parked = world.video.with_suffix(".parked")
    world.video.rename(parked)
    world.video.write_bytes(b"mp4")
    with pytest.raises(RuntimeError, match="所有"):
        delete()
    assert path.exists()
    world.video.unlink()
    parked.rename(world.video)
    # 動画に対応する名前でないSRTは消さない
    other = path.with_name("other_speech.srt")
    path.rename(other)
    with world.engine.begin() as conn:
        conn.execute(segments.update().values(speech_path=str(other)))
    with pytest.raises(RuntimeError, match="保存先を確認できません"):
        world.pipe.delete_srt(seg.id, "speech", media_ops.srt_generation(_seg(world), "speech"))
    assert other.exists()
    other.rename(path)
    with world.engine.begin() as conn:
        conn.execute(segments.update().values(speech_path=str(path)))
    path.rename(path.with_suffix(".old"))
    path.write_bytes(b"foreign")
    with pytest.raises(RuntimeError, match="差し替わ"):
        delete()
    assert path.read_bytes() == b"foreign"
    path.unlink()
    with monkeypatch.context() as mp:
        mp.setattr(media_ops, "volume_mounted", lambda _: False)
        with pytest.raises(RuntimeError):
            delete()
    assert _seg(world).speech_path == str(path)
    assert delete()["removed"] is False and _seg(world).speech_path is None


@pytest.mark.parametrize("kind", ["srt", "speech"])
def test_delete_srt_after_recording_root_changed(world, kind):  # noqa: F811
    """保存先を変更しても、旧保存先の動画の隣に出力したSRTを削除できる。"""
    new_root = world.tmp / "elsewhere"
    new_root.mkdir()
    world.pipe.settings["paths"]["recording_root"] = str(new_root)
    _both(world)
    seg = _seg(world)
    target = Path(getattr(seg, kind + "_path"))
    other = Path(seg.speech_path if kind == "srt" else seg.srt_path)
    assert world.pipe.delete_srt(seg.id, kind, media_ops.srt_generation(seg, kind))["removed"]
    assert not target.exists() and other.exists() and world.video.exists()


@pytest.mark.parametrize("kind", ["srt", "speech"])
@pytest.mark.parametrize("removed", [False, True])
def test_interrupted_srt_delete_only_clears_confirmed_absent_file(world, scan, monkeypatch, removed, kind):  # noqa: F811
    world.pipe.settings["paths"]["recording_root"] = str(world.tmp)
    _both(world)
    seg = _seg(world)
    target = Path(getattr(seg, kind + "_path"))

    def interrupted(*args):
        if removed:
            files.remove_owned(*args)
        raise SystemExit("中断")

    with monkeypatch.context() as mp:
        mp.setattr(media_ops, "remove_owned", interrupted)
        with pytest.raises(SystemExit):
            world.pipe.delete_srt(seg.id, kind, media_ops.srt_generation(seg, kind))
    assert scan()["unconfirmed_counts"] == {"changed": 1}
    if kind == "srt":
        world.pipe.save_comment_sync(seg.id, sync_offset_ms=200)
        state = _seg(world).srt_state
    else:
        _speech(world, "新")
        state = _seg(world).speech_export_state
    assert state == ("unexported" if removed else "valid")
    assert target.exists() is not removed
    assert getattr(_seg(world), kind + "_path") == (None if removed else str(target))
    assert scan()["ok"] == (2 if removed else 3)


@pytest.mark.parametrize("kind", ["srt", "speech"])
@pytest.mark.parametrize("interruption", ["reserved", "published", "foreign", "db-changed", "db-cleared"])
def test_missing_srt_reexport_recovers_before_db_commit(world, monkeypatch, kind, interruption):  # noqa: F811
    _both(world)
    seg = _seg(world)
    target = Path(getattr(seg, kind + "_path"))
    generation = media_ops.srt_generation(seg, kind)
    target.unlink()
    publish = media_ops.publish_new

    def interrupt(source, destination, **kwargs):
        if interruption != "reserved":
            publish(source, destination, **kwargs)
        raise InterruptedError("interrupted before commit")

    with monkeypatch.context() as patch, ExitStack() as pins:
        patch.setattr(media_ops, "publish_new", interrupt)
        values, error = world.pipe._stage_srt(seg, kind, b"new", pins=pins, outputs=pins, replace_only=False)
        assert error and "failed" in values.values()
    assert target.exists() == (interruption != "reserved")
    if interruption == "foreign":
        target.rename(target.with_suffix(".moved"))
        target.write_bytes(b"foreign")
    if interruption in ("db-changed", "db-cleared"):
        changed_id = "123" if interruption == "db-changed" else None
        with world.engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == seg.id).values({kind + "_file_id": changed_id}))
        assert not media_ops.reconcile_subtitle_replacements(world.engine, seg.session_id)
        assert target.read_bytes() == b"new"
        return
    assert media_ops.reconcile_subtitle_replacements(world.engine, seg.session_id)
    assert media_ops.srt_generation(_seg(world), kind) == generation
    assert not list(target.parent.glob(".subtitle-*.part"))
    if interruption == "foreign":
        assert target.read_bytes() == b"foreign"
    else:
        assert not target.exists()
        export = world.pipe.regenerate_comment_srt if kind == "srt" else world.pipe.export_speech_srt
        export(seg.id)
        assert target.is_file() and media_ops.srt_generation(_seg(world), kind) != generation


@pytest.mark.parametrize("kind", ["srt", "speech"])
def test_srt_rollback_rechecks_restored_original_before_cleanup(world, monkeypatch, kind):  # noqa: F811
    _both(world)
    seg = _seg(world)
    target = Path(getattr(seg, kind + "_path"))
    old, content = file_identity(target), target.read_bytes()
    with ExitStack() as pins:
        _, error = world.pipe._stage_srt(seg, kind, b"new", pins=pins, outputs=pins, replace_only=True)
        assert not error
    publish = media_ops.publish_new

    def change_after_restore(source, destination, **kwargs):
        publish(source, destination, **kwargs)
        if destination == target:
            target.write_bytes(b"")

    with monkeypatch.context() as patch:
        patch.setattr(media_ops, "publish_new", change_after_restore)
        assert not media_ops.reconcile_subtitle_replacements(world.engine)
    candidate, = target.parent.glob(f".{target.stem}.*.part")
    assert file_identity(target) == old and candidate.read_bytes() == b"new"
    with pytest.raises(RuntimeError, match="字幕置換"):
        maintenance.delete_archive(world.engine, world.tmp, seg.session_id, active_session_ids=set())
    assert candidate.is_file() and target.read_bytes() == b""
    target.write_bytes(content)
    assert media_ops.reconcile_subtitle_replacements(world.engine)
    assert not candidate.exists() and target.read_bytes() == content


def _move_video_to_folder(env):
    folder = env.tmp / "recordings"
    folder.mkdir()
    env.video = env.video.rename(folder / env.video.name)
    with env.engine.begin() as conn:
        conn.execute(segments.update().where(segments.c.id == "seg1").values(path=str(env.video)))
    return folder


@pytest.mark.parametrize("kind", ["srt", "speech"])
@pytest.mark.parametrize("substitute", ["empty", "other-video", "return-during-check"])
def test_srt_recovery_waits_for_original_folder(world, kind, substitute, restore_after_absence):  # noqa: F811
    folder = _move_video_to_folder(world)
    _both(world)
    seg = _seg(world)
    target = Path(getattr(seg, kind + "_path"))
    target.unlink()
    # 再出力の公開後、DB確定前に中断。次回起動時には同じパスが別の保存先を指す。
    with ExitStack() as pins:
        _, error = world.pipe._stage_srt(seg, kind, b"uncommitted", pins=pins, outputs=pins, replace_only=False)
    assert not error and target.read_bytes() == b"uncommitted"
    key = f"{media_ops.PREFIX}{seg.id}:{kind}"

    def reservation():
        with world.engine.connect() as conn:
            return conn.scalar(app_state.select().with_only_columns(app_state.c.value).where(app_state.c.key == key))

    saved = reservation()
    assert saved
    original = folder.rename(world.tmp / "offline")
    folder.mkdir()
    if substitute == "other-video":
        world.video.write_bytes(b"foreign")
    if substitute == "return-during-check":
        restore_after_absence(target, original)
    assert not media_ops.reconcile_subtitle_replacements(world.engine)
    assert reservation() == saved and _seg(world) == seg
    if substitute != "return-during-check":
        folder.rename(world.tmp / "substitute")
        original.rename(folder)
    assert target.read_bytes() == b"uncommitted"
    assert media_ops.reconcile_subtitle_replacements(world.engine)
    assert reservation() is None and not target.exists()
    export = world.pipe.regenerate_comment_srt if kind == "srt" else world.pipe.export_speech_srt
    export(seg.id)
    after = _seg(world)
    assert file_identity(target) == (int(getattr(after, kind + "_volume_id")), int(getattr(after, kind + "_file_id")))


def test_interrupted_srt_delete_holds_record_if_folder_returns(world, monkeypatch, restore_after_absence):  # noqa: F811
    folder = _move_video_to_folder(world)
    _both(world)
    seg = _seg(world)
    target = Path(seg.srt_path)
    key = f"{media_ops.PREFIX}{seg.id}:srt"

    def interrupt(*args):
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(media_ops, "remove_owned", interrupt)
        with pytest.raises(SystemExit):
            media_ops.delete_owned_srt(world.engine, seg, "srt", media_ops.srt_generation(seg, "srt"))
    original = folder.rename(world.tmp / "offline")
    folder.mkdir()
    restore_after_absence(target, original)
    assert not media_ops.reconcile_subtitle_replacements(world.engine)
    with world.engine.connect() as conn:
        assert conn.scalar(app_state.select().where(app_state.c.key == key))
    assert _seg(world) == seg and target.is_file()
    assert media_ops.reconcile_subtitle_replacements(world.engine)
    with world.engine.connect() as conn:
        assert not conn.scalar(app_state.select().where(app_state.c.key == key))
    assert _seg(world) == seg and target.is_file()


@pytest.mark.parametrize("race", [False, True])
def test_empty_standard_ass_keeps_management_when_video_is_replaced(world, race, restore_after_absence):  # noqa: F811
    folder = _move_video_to_folder(world)
    ass = world.video.with_suffix(".ass")
    ass.write_bytes(b"last good")
    volume, fid = file_identity(ass)
    with world.engine.begin() as conn:
        conn.execute(segments.update().where(segments.c.id == "seg1").values(
            speech_state="empty", transcript_json="[]", ass_kind="standard", ass_state="completed",
            ass_path=str(ass), ass_volume_id=str(volume), ass_file_id=str(fid),
        ))
    if race:
        original = folder.rename(world.tmp / "offline")
        folder.mkdir()
        restore_after_absence(ass, original)
    else:
        original = world.video.rename(world.tmp / "original.mp4")
        world.video.write_bytes(b"foreign")
    assert world.pipe.run_ass_for_segment("seg1")["ass_state"] == "failed"
    assert _seg(world).ass_path == str(ass) and file_identity(ass) == (volume, fid)
    if not race:
        world.video.unlink()
        original.rename(world.video)
    assert world.pipe.run_ass_for_segment("seg1")["ass_state"] == "empty"
    assert not ass.exists() and _seg(world).ass_path is None


def test_exports_and_refreshes_match_but_in_place_edits_are_detected(world, scan):  # noqa: F811
    _both(world)
    assert scan()["ok"] == 3
    _speech(world, "新")
    world.pipe.save_comment_sync("seg1", sync_offset_ms=200)
    world.pipe.settings["subtitles"]["comments"]["comment_srt_duration_seconds"] = 3
    assert scan()["ok"] == 3
    seg = _seg(world)
    for path, old, new in [(seg.speech_path, "新", "別"), (seg.srt_path, "01,200", "01,300")]:
        f = Path(path)
        f.write_bytes(f.read_bytes().replace(old.encode(), new.encode()))
    result = scan()
    assert result["issue_counts"] == {"content_mismatch": 2}
    assert "別" in Path(seg.speech_path).read_text(encoding="utf-8")
    assert "コメント" not in str(result["anomalies"])


def test_open_srt_read_handle_does_not_block_replacement(world, scan):  # noqa: F811
    _both(world)
    path = Path(_seg(world).speech_path)
    with files._owned_descriptor(path, shared_read=True):
        _speech(world, "新")
        assert _seg(world).speech_export_state == "valid"
        assert "新" in path.read_text(encoding="utf-8")
    assert scan()["ok"] == 3


def test_checked_generation_disappears_and_drive_goes_offline(world, scan, monkeypatch):  # noqa: F811
    _both(world)
    with monkeypatch.context() as mp:
        mp.setattr(maintenance, "volume_mounted", lambda _p: False)
        result = scan()
    assert not result["issue_counts"] and result["unconfirmed_counts"] == {"offline": 3}

    def delete_on_disk_scan(*args, **kwargs):
        Path(_seg(world).speech_path).unlink()
        with world.engine.begin() as conn:
            conn.execute(segments.update().values(speech_path=None, speech_file_id=None, speech_volume_id=None))
        yield from walk(*args, **kwargs)

    walk = maintenance.os.walk
    with monkeypatch.context() as mp:
        mp.setattr(maintenance.os, "walk", delete_on_disk_scan)
        result = scan()
    assert result["ok"] == 2 and result["unconfirmed_counts"] == {"changed": 1}
    assert scan()["target_count"] == 2


def test_change_during_scan_is_unconfirmed_then_clean(world, scan, monkeypatch):  # noqa: F811
    _both(world)

    def during_check(path):
        if path == world.video:
            _speech(world, "新")
            world.pipe.save_comment_sync("seg1", sync_offset_ms=200)
            ass = path.with_suffix(".ass")
            ass.write_bytes(b"ASS")
            volume, fid = file_identity(ass)
            with world.engine.begin() as conn:
                conn.execute(segments.update().values(ass_path=str(ass), ass_volume_id=str(volume), ass_file_id=str(fid)))
        return file_identity(path)

    with monkeypatch.context() as mp:
        mp.setattr(maintenance, "file_identity", during_check)
        result = scan()
    assert result["anomaly_total"] == 0 and result["unconfirmed"] == 3
    assert result["unconfirmed_counts"] == {"changed": 3}
    assert scan()["ok"] == 4


def test_initial_export_while_scanning_never_reports_the_reserved_temp(world, scan, monkeypatch):  # noqa: F811
    _speech(world, "発話")
    publish = media_ops.publish_new
    reserve = media_ops.reserve_subtitle_replacement
    seen = []

    def scan_before_registration(*args, **kwargs):
        seen.append(scan())
        return reserve(*args, **kwargs)

    def publish_during_scan(*args, **kwargs):
        seen.append(scan())
        publish(*args, **kwargs)
        seen.append(scan())

    monkeypatch.setattr(media_ops, "publish_new", publish_during_scan)
    monkeypatch.setattr(media_ops, "reserve_subtitle_replacement", scan_before_registration)
    world.pipe.export_speech_srt("seg1")
    assert len(seen) == 3
    for result in seen:
        assert result["anomaly_total"] == 0 and result["unconfirmed"] >= 1
    assert scan()["ok"] == 2


def test_video_publishing_and_changed_generation_are_unconfirmed(world, scan, monkeypatch):  # noqa: F811
    with world.engine.begin() as conn:
        conn.execute(segments.update().values(state="publishing"))
    result = scan()
    assert result["unconfirmed"] == 1 and not result["issue_counts"]
    with world.engine.begin() as conn:
        conn.execute(segments.update().values(state="valid"))

    def change_video(path):
        path.rename(path.with_suffix(".old"))
        path.write_bytes(b"new")
        volume, fid = file_identity(path)
        with world.engine.begin() as conn:
            conn.execute(segments.update().values(volume_id=str(volume), file_id=str(fid)))
        return volume, fid

    with monkeypatch.context() as mp:
        mp.setattr(maintenance, "file_identity", change_video)
        result = scan()
    assert result["unconfirmed"] == 1 and not result["issue_counts"]
    assert scan()["ok"] == 1


def test_previous_srt_missing_foreign_and_unmanaged_files(world, scan):  # noqa: F811
    _both(world)
    world.pipe._commit_transcript(_seg(world), [], 0, world.base.isoformat())
    world.pipe.save_comment_sync("seg1", sync_offset_ms=-2000)
    assert scan()["ok"] == 3
    seg = _seg(world)
    Path(seg.srt_path).unlink()
    speech = Path(seg.speech_path)
    speech.rename(speech.with_suffix(".old"))
    speech.write_bytes(b"foreign")
    (world.tmp / "loose.part").touch()
    (world.tmp / "loose.srt").touch()
    result = scan()
    assert result["issue_counts"] == {"identity_mismatch": 1, "missing": 1, "orphan_temp": 1, "unregistered": 1}
    assert speech.read_bytes() == b"foreign"
