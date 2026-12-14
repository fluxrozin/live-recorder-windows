"""保存済み世代と走査中に動いた世代、実際の異常を区別する。"""

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_recorder_windows import files, maintenance, media_ops
from live_recorder_windows.database import segments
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
