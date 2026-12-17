"""M6・M7 運用保全・診断・アイコン・98キー・Qt実ビルド疎通の代表統合検証。"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from live_recorder_windows.capture import Broadcast, ensure_broadcast
from live_recorder_windows.configuration import read_toml, validate
from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.maintenance import (
    archive_delete_phase,
    archive_delete_status,
    backup_database,
    delete_archive,
    diagnose,
    execute_stopped_restore,
    inspect_restore_candidate,
    list_deleted_archive_ids,
    record_deleted_archive,
    stage_backup_restore,
)
from live_recorder_windows.media import MediaTools
from live_recorder_windows.recorder import Recorder
from live_recorder_windows.retry_budget import get_budget, reserve_attempt, suppress_broadcast_auto
from live_recorder_windows.runtime import Target, json_bytes, prepare_dedicated, write_new
from live_recorder_windows.server import Service


def _flatten(d: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in d.items():
        full = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(_flatten(v, full))
        else:
            out[full] = v
    return out


def _make_sample_mp4(path: Path) -> None:
    tools = MediaTools.resolve()
    subprocess.run([
        str(tools.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=duration=2:size=320x180:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
    ], check=True, timeout=30)


def test_distribution_config_103_keys_and_safe_defaults():
    _, dist = read_toml(Path("config.toml"))
    validate(dist, dist)
    flat = _flatten(dist)
    # 2026-12-07 通知の4キー（notifications.*）で102、DBのバックアップ先（paths.backup_dir）で103、
    # 2026-12-10 文字起こし直後の重なり自動検査（subtitles.speech.auto_overlap_check）で104キー、
    # 2026-12-11 コンポーネント自動準備（setup.* の4キー）で108キー
    assert len(flat) == 108, f"expected 108 keys, got {len(flat)}"
    assert dist["setup"]["auto_prepare_policy"] == "on_demand"
    assert dist["setup"]["pause_during_recording"] is True
    assert dist["setup"]["consent_completed"] is False
    assert dist["setup"]["enabled_packs"] == ["speech_core"]
    assert dist["subtitles"]["speech"]["auto_overlap_check"] is True
    assert "max_recording_gib" not in dist["storage"]
    assert "existing_recording_roots" not in dist["paths"]
    assert "existing_roots_confirmed" not in dist["paths"]
    assert dist["storage"]["auto_delete_enabled"] is False
    assert dist["monitoring"]["tiktok_monitor_rate"] == 8
    assert dist["monitoring"]["tiktok_min_gap_seconds"] == 3.0
    assert dist["monitoring"]["tiktok_per_streamer_interval_seconds"] == 8
    assert dist["monitoring"]["twitcasting_monitor_rate"] == 45
    assert dist["monitoring"]["twitcasting_min_gap_seconds"] == 1.0
    assert dist["monitoring"]["twitcasting_per_streamer_interval_seconds"] == 3


def test_icon_assets_complete_and_verified():
    res = subprocess.run([sys.executable, "scripts/generate_icons.py", "--check-only"], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr


def test_archive_delete_reconcile_backup_restore_and_diagnose(tmp_path):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18092)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    db_path = data / "live-recorder.sqlite3"
    engine = open_database(db_path, 5000)

    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        mp4 = recording / "fixture" / "ops" / "2026-11-27" / "fixture_ops_20261127_120000_live_s001.mp4"
        mp4.parent.mkdir(parents=True, exist_ok=True)
        _make_sample_mp4(mp4)
        vol, fid = file_identity(mp4)
        now = datetime.now(UTC)
        sid = "2" * 32
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(platform="fixture", external_id="ops1", account="ops", title="live")).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=now.isoformat(), ended_at=(now + timedelta(seconds=2)).isoformat(),
                converged_at=(now + timedelta(seconds=2)).isoformat(), recording_state="valid", comment_state="complete", mode="instant",
            ))
            conn.execute(segments.insert().values(
                id=sid, session_id=sid, state="valid", temporary_path=str(mp4.with_suffix(".part")),
                path=str(mp4), volume_id=str(vol), file_id=str(fid), duration_ms=2000,
                started_at=now.isoformat(), sync_method="first_write_observed", size_bytes=mp4.stat().st_size,
                raw_retained=False, srt_state="pending", speech_state="pending", ass_state="pending", segment_no=1,
            ))
            conn.execute(comments.insert().values(
                session_id=sid, event_id="c1", posted_at=(now + timedelta(seconds=1)).isoformat(),
                received_at=(now + timedelta(seconds=1)).isoformat(), author="運用確認", author_name="運用確認",
                body="削除と復元のテスト", saved_at=now.isoformat(),
            ))
            # 旧TOML時代のRoom ID代用行を含むバックアップを作る。
            conn.execute(broadcasts.insert().values(id=42, platform="tiktok", account="fixture_user",
                                                    external_id="test-room", room_id="test-room", title="live"))
        service.subtitles.transcribe_fn = lambda *a: ("completed", [{"start_ms": 200, "end_ms": 1500, "text": "音声テスト"}], "")
        service.subtitles.regenerate_comment_srt(sid)
        service.subtitles.run_speech_for_segment(sid)
        service.subtitles.export_speech_srt(sid)
        service.subtitles.run_ass_for_segment(sid)

        client = TestClient(service.app, base_url=f"http://127.0.0.1:{settings['server']['web_port']}")
        headers = {"X-CSRF-Token": service.csrf, "Origin": f"http://127.0.0.1:{settings['server']['web_port']}"}

        # 1) Storage reconcile reports 4 valid files (mp4 + comment_srt + speech_srt + ass)
        assert client.post("/api/v1/storage/reconcile", headers=headers).status_code == 202
        for _ in range(40):
            latest = client.get("/api/v1/storage/reconcile/latest").json()["result"]
            if latest and latest["state"] == "completed":
                break
            time.sleep(0.05)
        assert latest["state"] == "completed" and latest["checked"] == 4 and latest["ok"] == 4 and latest["anomaly_total"] == 0
        cancellation = client.post(f"/api/v1/storage/reconcile/cancel?run_id={latest['run_id']}", headers=headers).json()
        assert cancellation["cancelling"] is False and cancellation["result"]["state"] == "completed"

        # 2) Consistent copy before delete. The product UI does not expose backup or restore.
        backup_file = tmp_path / "pre-delete-backup.sqlite3"
        backup_database(db_path, backup_file)
        assert backup_file.is_file()
        with pytest.raises(FileExistsError):
            backup_database(db_path, backup_file)
        insp = inspect_restore_candidate(backup_file)
        assert insp["valid"] is True and insp["sessions"] == 1
        assert client.post("/api/v1/maintenance/backup", json={"destination": str(tmp_path / "nope.sqlite3")}, headers=headers).status_code == 405

        # 4) Delete archive -> removes all 4 managed files + DB rows + records in preservation store
        del_res = client.delete(f"/api/v1/sessions/{sid}", headers=headers)
        assert del_res.status_code == 200 and del_res.json()["removed_files"] == 4
        deleted_fragment = client.get(f"/partials/recordings/{sid}")
        assert deleted_fragment.status_code == 200 and 'id="archive-result"' in deleted_fragment.text
        assert "data-regen-" not in deleted_fragment.text
        assert not mp4.exists()
        assert sid in list_deleted_archive_ids(target.control)

        # 5) Diagnose JSON read-only check & exit codes
        diag_payload, diag_code = diagnose(target)
        assert diag_payload["schema_version"] == 1 and diag_code in (0, 1)
        assert "tray" in diag_payload["components"]
    finally:
        engine.dispose()

    engine = open_database(db_path, 5000)
    try:
        with engine.begin() as conn:
            proved = Broadcast("tiktok", "fixture_user", "test-stream", "live", room_id="test-room", id_kind="stream")
            assert ensure_broadcast(conn, proved).id == 42
            conn.execute(broadcasts.update().where(broadcasts.c.id == 42).values(id=84))
        suppress_broadcast_auto(engine, 84)
        assert reserve_attempt(engine, owner_key="auto:84:recording", job_kind="recording", max_attempts=1)[0]
        assert reserve_attempt(engine, owner_key="auto:84:recording", job_kind="recording", max_attempts=1)[0]
    finally:
        engine.dispose()

    # 6) Stopped DB restore: restores pre-delete backup, purges deleted archive (no revival!)
    restored = execute_stopped_restore(target, backup_file)
    assert restored["state"] == "restored" and restored["purged_deleted_archives"] == 1
    assert restored["preserved_suppressions"] == restored["preserved_budgets"] == 1
    assert not (target.control / "restore-pending.json").exists()
    engine = open_database(db_path, 5000)
    try:
        with engine.connect() as conn:
            row = conn.execute(broadcasts.select().where(broadcasts.c.id == 42)).one()
            assert row.external_id == "stream:test-stream" and row.auto_suppressed_reason == "manual_stop"
        assert get_budget(engine, "auto:42:recording")["consumed"] == 1
        assert get_budget(engine, "auto:84:recording") is None
    finally:
        engine.dispose()

    # 7) Corrupt candidate is rejected without touching live DB
    bad_file = tmp_path / "corrupt.sqlite3"
    bad_file.write_bytes(b"not a sqlite database")
    with pytest.raises(Exception):
        inspect_restore_candidate(bad_file)

    # 8) Target mismatch returns exit code 3 in diagnose
    owner_file = target.control / "owner.json"
    owner_file.unlink()
    write_new(owner_file, json_bytes({"project_root": str(tmp_path / "other-root")}))
    bad_diag, bad_code = diagnose(target)
    assert bad_code == 3 and bad_diag["status"] == "target_mismatch"


def _archive_for_restore(db_path, video, subtitle, *, naming_directory=None, srt_identity=None, sid="3" * 32):
    now = datetime.now(UTC).isoformat()
    volume, file_id = file_identity(video)
    srt_volume, srt_file = file_identity(subtitle) if srt_identity is None else srt_identity
    engine = open_database(db_path, 5000)
    try:
        with engine.begin() as conn:
            bid = conn.execute(broadcasts.insert().values(
                platform="fixture", external_id=f"restore-{sid}", account="fixture", title="sample",
            )).inserted_primary_key[0]
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=now, ended_at=now, converged_at=now,
                recording_state="valid", comment_state="complete", mode="instant",
                naming_directory=str(naming_directory) if naming_directory else None,
            ))
            conn.execute(segments.insert().values(
                id=sid, session_id=sid, state="valid", temporary_path=str(video.with_suffix(".part")),
                path=str(video), volume_id=str(volume), file_id=str(file_id), duration_ms=2000,
                srt_path=str(subtitle), srt_volume_id=str(srt_volume) if srt_volume else None,
                srt_file_id=str(srt_file) if srt_file else None, srt_state="valid", raw_retained=False,
            ))
    finally:
        engine.dispose()
    return sid


@pytest.mark.parametrize(("location", "media_change", "restore_state", "segment_state"), [
    ("old", None, "restored", "valid"),
    ("current", None, "restored", "valid"),
    ("legacy", None, "restored", "valid"),
    ("old", "missing-video", "restored", "held"),
    ("old", "one-missing-video", "restored", "valid"),
    ("current", "missing-subtitle", "restored", "valid"),
    ("current", "missing-speech", "restored", "valid"),
    ("current", "missing-ass", "restored", "valid"),
    ("current", "missing-extended_ass", "restored", "valid"),
    ("current", "missing-subtitle-id", "restored", "valid"),
    ("current", "mismatched-subtitle-id", "restored", "valid"),
    ("outside-session", None, "rolled_back", None),
    ("control", None, "rolled_back", None),
    ("data", None, "rolled_back", None),
    ("state", None, "rolled_back", None),
])
def test_stopped_restore_checks_session_media(tmp_path, location, media_change, restore_state, segment_state):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18092)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    data.mkdir()
    db_path = data / "live-recorder.sqlite3"
    open_database(db_path, 5000).dispose()

    media_root = {
        "old": root / "previous-recordings",
        "outside-session": root / "other-recordings",
        "control": target.control,
        "data": data,
        "state": state,
    }.get(location, recording)
    directory = media_root / "fixture" / "2026-11-27"
    directory.mkdir(parents=True)
    video = directory / "fixture_20261127_120000_tiktok_live_seg001.mp4"
    subtitle = video.with_suffix(".srt")
    video.write_bytes(b"fixture video")
    subtitle.write_bytes(b"fixture subtitle")
    naming_directory = directory
    if location == "legacy":
        naming_directory = None
    elif location == "outside-session":
        naming_directory = recording / "fixture" / "2026-11-27"
    srt_identity = None
    if media_change == "missing-subtitle-id":
        srt_identity = (file_identity(subtitle)[0], None)
    elif media_change == "mismatched-subtitle-id":
        srt_identity = file_identity(video)
    candidate = tmp_path / "archive.sqlite3"
    sid = _archive_for_restore(candidate, video, subtitle, naming_directory=naming_directory, srt_identity=srt_identity)
    missing_kind = media_change.removeprefix("missing-") if media_change else ""
    column = "ass" if missing_kind == "extended_ass" else missing_kind  # 拡張ASSは単一のASS列（ass_kind=extended）
    if missing_kind in {"speech", "ass", "extended_ass"}:
        other_sub = directory / ("fixture_" + missing_kind + (".srt" if missing_kind == "speech" else ".ass"))
        other_sub.write_bytes(b"other subtitle")
        vol, fid = file_identity(other_sub)
        engine = open_database(candidate, 5000)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == sid).values({
                f"{column}_path": str(other_sub), f"{column}_volume_id": str(vol),
                f"{column}_file_id": str(fid), f"{column}_state": "completed",
                **({"ass_kind": "extended"} if missing_kind == "extended_ass" else {}),
            }))
        engine.dispose()
        other_sub.unlink()
    if media_change == "one-missing-video":
        other = directory / "other.mp4"
        other.write_bytes(b"second video")
        volume, fid = file_identity(other)
        engine = open_database(candidate, 5000)
        with engine.begin() as conn:
            conn.execute(segments.insert().values(
                id="second", session_id=sid, segment_no=2, state="valid", path=str(other),
                volume_id=str(volume), file_id=str(fid), temporary_path=str(other.with_suffix(".part")),
            ))
        engine.dispose()
    if media_change in {"missing-video", "one-missing-video"}:
        video.unlink()
    elif media_change == "missing-subtitle":
        subtitle.unlink()

    result = execute_stopped_restore(target, candidate)
    assert result["state"] == restore_state, result
    if restore_state == "restored":
        assert result["media_held"] == int(media_change is not None)
    engine = open_database(db_path, 5000)
    try:
        with engine.connect() as conn:
            states = dict(conn.execute(segments.select().with_only_columns(segments.c.id, segments.c.state)).all())
        if restore_state == "restored":
            recorder = Recorder(target, settings, engine, recording, None, None)
            detail = recorder.detail(sid)
            row = recorder.history(1, 10, None, None)[0][0]
            expected_state = "held" if media_change == "missing-video" else "valid"
            assert row["recording_state"] == detail["recording_state"] == expected_state
            assert row["file_count"] == int(expected_state == "valid")
            assert row["unverified_count"] == int(media_change in {"missing-video", "one-missing-video"})
            assert row["srt_state"] == ("held" if media_change and "subtitle" in media_change else "valid")
            if missing_kind == "speech":
                assert detail["segments"][0]["speech_state"] == "completed"
                assert detail["segments"][0]["speech_export_state"] == "failed"
            if missing_kind in {"ass", "extended_ass"}:
                assert detail["segments"][0][f"{column}_state"] == "blocked"
            assert recorder.history(1, 10, None, None, need="attention")[1] == int(bool(media_change))
            assert recorder.history_need_counts(None, None)["attention"] == int(bool(media_change))
            if media_change in {"missing-video", "one-missing-video", "missing-subtitle"}:
                from fastapi.testclient import TestClient

                from live_recorder_windows.server import Service
                from live_recorder_windows.webui import status

                # 一覧の録画の段と、録画詳細の見出しの状態（Z3）。どちらも同じ判定：混在は「一部のみ」、未確定だけは「保留」。
                expected = {"missing-video": "保留", "one-missing-video": "一部のみ", "missing-subtitle": "保存済み"}[media_change]
                assert status.video_state(row, None)["label"] == expected
                data_dir, state_dir, _ = target.directories(settings)
                state_dir.mkdir(parents=True, exist_ok=True)
                service = Service(target, settings, engine, True, recording, data_dir=data_dir, state_dir=state_dir, allow_external=False)
                client = TestClient(service.app, base_url=f"http://127.0.0.1:{settings['server']['web_port']}")
                listed = client.get("/recordings").text
                assert f'aria-label="録画：{expected}、' in listed.split(f'id="recording-{sid}"')[1].split("</li>")[0]
                page = client.get(f"/recordings/{sid}").text
                head = page.split('<header class="crumb">')[1].split("</header>")[0]
                assert f"</i>{expected}</span>" in head
                if media_change == "missing-subtitle":
                    assert "復元時に字幕ファイルの実体を確認できませんでした" in page
        assert states.get(sid) == ("held" if media_change == "one-missing-video" else segment_state)
    finally:
        engine.dispose()
    if media_change not in {"missing-video", "one-missing-video"}:
        assert video.read_bytes() == b"fixture video"
    if media_change != "missing-subtitle":
        assert subtitle.read_bytes() == b"fixture subtitle"


@pytest.mark.parametrize("export", [None, "unexported", "none", "valid", "missing", "mismatch", "no-path"])
def test_restore_checks_optional_speech_export_separately_from_transcript(tmp_path, export):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18092)
    target = Target.resolve(root)
    _, settings = target.load()
    data, _, recording = target.directories(settings)
    data.mkdir()
    db_path = data / "live-recorder.sqlite3"
    open_database(db_path, 5000).dispose()
    folder = recording / "fixture"
    folder.mkdir(parents=True)
    video, comment, speech = (folder / name for name in ("clip.mp4", "clip_comment.srt", "clip_speech.srt"))
    video.write_bytes(b"video")
    comment.write_bytes(b"comment")
    candidate = tmp_path / "archive.sqlite3"
    _archive_for_restore(candidate, video, comment, naming_directory=folder)
    broken = export in ("missing", "mismatch", "no-path")
    values = dict(speech_state="completed", transcript_json="[]", transcript_generation="1-2",
                  speech_export_state="valid" if broken else export)
    if export in ("valid", "missing", "mismatch"):
        speech.write_bytes(b"speech")
        volume, fid = file_identity(video if export == "mismatch" else speech)
        values.update(speech_path=str(speech), speech_volume_id=str(volume), speech_file_id=str(fid))
        if export == "missing":
            speech.unlink()
    engine = open_database(candidate, 5000)
    with engine.begin() as conn:
        conn.execute(segments.update().values(**values))
    engine.dispose()
    result = execute_stopped_restore(target, candidate)
    assert result["state"] == "restored" and result["media_held"] == int(broken)
    engine = open_database(db_path, 5000)
    try:
        with engine.connect() as conn:
            row = conn.execute(segments.select()).one()
        assert row.speech_state == "completed" and row.speech_error is None
        assert row.transcript_generation == "1-2" and row.transcript_json == "[]"
        assert row.speech_export_state == ("failed" if broken else export)
        assert row.speech_path == values.get("speech_path")
    finally:
        engine.dispose()


@pytest.mark.parametrize("older_candidate", [False, True])
def test_restore_preserves_interrupted_archive_deletion_for_retry(tmp_path, older_candidate):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18092)
    target = Target.resolve(root)
    _, settings = target.load()
    data, _, recording = target.directories(settings)
    data.mkdir()
    db_path = data / "live-recorder.sqlite3"
    video = recording / "fixture.mp4"
    subtitle = recording / "fixture_comment.srt"
    video.write_bytes(b"fixture video")
    subtitle.write_bytes(b"fixture subtitle")
    sid = _archive_for_restore(db_path, video, subtitle)
    candidate = tmp_path / "archive.sqlite3"
    backup_database(db_path, candidate)
    if older_candidate:
        # The subtitle was published after the backup and before deletion started.
        with closing(sqlite3.connect(candidate)) as db, db:
            db.execute("UPDATE segments SET srt_path=NULL, srt_volume_id=NULL, srt_file_id=NULL, srt_state=NULL")
    record_deleted_archive(target.control, sid, "fixture", "fixture", phase="started")
    video.unlink()

    assert sid not in list_deleted_archive_ids(target.control)
    if older_candidate:
        with pytest.raises(ValueError, match="削除"):
            execute_stopped_restore(target, candidate)
        assert not target.has_pending_restore()
    else:
        result = execute_stopped_restore(target, candidate)
        assert result["state"] == "restored" and result["purged_deleted_archives"] == 0
    assert archive_delete_phase(target.control, sid) == "started"
    assert subtitle.read_bytes() == b"fixture subtitle"
    engine = open_database(db_path, 5000)
    try:
        with engine.connect() as conn:
            session = conn.execute(sessions.select()).one()
            part = dict(conn.execute(segments.select()).mappings().one())
        assert session.id == sid and part["state"] == ("valid" if older_candidate else "held")
        status = archive_delete_status(target.control, {
            "id": session.id, "active": False, "ended_at": session.ended_at, "segments": [part],
        })
        assert status["state"] == "incomplete" and status["allowed"]
        assert part["deletion_media"] == "absent"
        deletion = delete_archive(engine, target.control, sid, active_session_ids=set())
        assert deletion["removed_files"] == 1
        assert not subtitle.exists()
        assert archive_delete_phase(target.control, sid) == "completed"
        assert list_deleted_archive_ids(target.control) == {sid}
    finally:
        engine.dispose()


def test_deleted_archive_ids_include_legacy_completed_rows(tmp_path):
    with closing(sqlite3.connect(tmp_path / "preservation.sqlite3")) as db, db:
        db.execute("CREATE TABLE deleted_archives(session_id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO deleted_archives VALUES ('old-session')")
    assert list_deleted_archive_ids(tmp_path) == {"old-session"}


@pytest.fixture
def interrupted_deletion(tmp_path, browser_port):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, browser_port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    data.mkdir()
    state.mkdir()
    db_path = data / "live-recorder.sqlite3"
    for folder in (data, state):
        write_new(folder / ".live-recorder-owner.json", json_bytes({"project_root": str(root), "path": str(folder)}))
    backups = Path(settings["paths"]["backup_dir"])
    backups.mkdir()
    earlier = backups / "live-recorder-20261201T000000Z.sqlite3"
    open_database(db_path, 5000).dispose()
    backup_database(db_path, earlier)
    for name in ("deleted", "retained"):
        video = recording / f"{name}.mp4"
        subtitle = recording / f"{name}.srt"
        video.write_bytes(name.encode())
        subtitle.write_bytes(name.encode())
        _archive_for_restore(db_path, video, subtitle, sid=("3" if name == "deleted" else "4") * 32)
    sid = "3" * 32
    retained = "4" * 32
    candidate = backups / "live-recorder-20261202T000000Z.sqlite3"
    backup_database(db_path, candidate)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("UPDATE segments SET state='held' WHERE session_id=?", (retained,))

    # Exit the dedicated process between the live DB commit and the preservation commit.
    crash = """
import os, sys
from pathlib import Path
from live_recorder_windows import maintenance
from live_recorder_windows.database import open_database
original = maintenance.record_deleted_archive
def interrupt(*args, **kwargs):
    if kwargs.get("phase") == "completed":
        os._exit(71)
    return original(*args, **kwargs)
maintenance.record_deleted_archive = interrupt
maintenance.delete_archive(open_database(Path(sys.argv[1]), 5000), Path(sys.argv[2]), sys.argv[3], active_session_ids=set())
"""
    child = subprocess.run([sys.executable, "-c", crash, str(db_path), str(target.control), sid], timeout=30)
    assert child.returncode == 71
    assert archive_delete_phase(target.control, sid) == "started"
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT id FROM sessions").fetchall() == [(retained,)]
    assert not (recording / "deleted.mp4").exists()
    assert not (recording / "deleted.srt").exists()
    return target, db_path, earlier, candidate


def _legacy_deletion_ledger(target):
    with closing(sqlite3.connect(target.control / "preservation.sqlite3")) as db, db:
        db.execute("ALTER TABLE deleted_archives DROP COLUMN db_identity")
        if "legacy_source" in {row[1] for row in db.execute("PRAGMA table_info(deleted_archives)")}:
            db.execute("ALTER TABLE deleted_archives DROP COLUMN legacy_source")


def _run_restore_cli(target, backup):
    raw, settings = target.load()
    stage_backup_restore(target, settings, instance_id="dedicated", name=backup.name,
                         config_revision=hashlib.sha256(raw).hexdigest())
    return subprocess.run([sys.executable, "-m", "live_recorder_windows.cli", "--project-root", str(target.root),
                           "recovery", "restore", "--confirm"], capture_output=True, encoding="utf-8", timeout=30)


def _switch_data_directory(target, directory):
    result = subprocess.run([sys.executable, "-m", "live_recorder_windows.cli", "--project-root", str(target.root),
                             "config", "set", "paths.data_dir", str(directory)],
                            capture_output=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    assert target.directories(target.load()[1])[0] == directory


@pytest.mark.parametrize("recovery", [
    "startup", "restore", "legacy", "wrong-db", "wrong-broadcast",
    "legacy-wrong-account", "legacy-wrong-volume", "legacy-media",
])
def test_committed_archive_deletion_survives_interruption(interrupted_deletion, recovery, monkeypatch):
    target, db_path, _, candidate = interrupted_deletion
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    sid, retained = "3" * 32, "4" * 32
    if recovery.startswith("legacy"):
        _legacy_deletion_ledger(target)
    if recovery == "legacy-wrong-account":
        with closing(sqlite3.connect(candidate)) as db, db:
            db.execute("UPDATE broadcasts SET account='other' WHERE external_id=?", (f"restore-{sid}",))
    if recovery == "legacy-wrong-volume":
        with closing(sqlite3.connect(candidate)) as db, db:
            db.execute("UPDATE segments SET volume_id='-1' WHERE session_id=?", (sid,))
    if recovery == "legacy-media":
        (recording / "deleted.mp4").write_bytes(b"replacement")
    if recovery == "wrong-db":
        db_path.rename(data / "original.sqlite3")
        backup_database(data / "original.sqlite3", db_path)
    if recovery == "wrong-broadcast":
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("UPDATE broadcasts SET account='other' WHERE external_id=?", (f"restore-{sid}",))

    if recovery not in {"startup", "restore", "legacy"}:
        with pytest.raises(ValueError, match="削除"):
            execute_stopped_restore(target, candidate)
        assert archive_delete_phase(target.control, sid) == "started"
        assert not target.has_pending_restore()
        if recovery == "legacy-media":
            assert (recording / "deleted.mp4").read_bytes() == b"replacement"
        return

    if recovery == "startup":
        monkeypatch.setattr("live_recorder_windows.server.configure_file_logging", lambda *_: state / "app.log")
        engine = open_database(db_path, 5000)
        try:
            Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
            assert archive_delete_phase(target.control, sid) == "completed"
        finally:
            engine.dispose()
    result = execute_stopped_restore(target, candidate)
    assert result["state"] == "restored" and result["purged_deleted_archives"] == 1
    assert archive_delete_phase(target.control, sid) == ("started" if recovery.startswith("legacy") else "completed")
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT id FROM sessions").fetchall() == [(retained,)]
        assert db.execute("SELECT session_id, state FROM segments").fetchall() == [(retained, "valid")]
    assert (recording / "retained.mp4").read_bytes() == b"retained"


@pytest.mark.serial
def test_legacy_deletion_survives_older_restore_and_restart(interrupted_deletion):
    target, db_path, earlier, candidate = interrupted_deletion
    _, settings = target.load()
    _, state, recording = target.directories(settings)
    _legacy_deletion_ledger(target)
    sid, retained = "3" * 32, "4" * 32
    engine = open_database(db_path, 5000)
    try:
        with engine.connect() as conn:
            bid = conn.scalar(sessions.select().with_only_columns(sessions.c.broadcast_id).where(sessions.c.id == retained))
        suppress_broadcast_auto(engine, bid)
        assert reserve_attempt(engine, owner_key=f"auto:{bid}:recording", job_kind="recording", max_attempts=1)[0]
    finally:
        engine.dispose()
    command = [sys.executable, "-m", "live_recorder_windows.cli", "--project-root", str(target.root)]

    def cli_restore(path):
        child = _run_restore_cli(target, path)
        assert child.returncode == 0, child.stderr
        return json.loads(child.stdout)

    assert cli_restore(earlier)["purged_deleted_archives"] == 0
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT id FROM sessions").fetchall() == []
        assert db.execute("SELECT external_id FROM broadcasts").fetchall() == [(f"restore-{retained}",)]
    log_path = state / "test-startup.log"
    with log_path.open("wb") as log:
        backend = subprocess.Popen([*command, "start"], stdout=log, stderr=log)
    try:
        for _ in range(40):
            health = subprocess.run([*command, "status", "--json"], capture_output=True, timeout=10)
            if json.loads(health.stdout)["state"] == "running":
                break
            assert backend.poll() is None, log_path.read_text(encoding="utf-8", errors="replace")
            time.sleep(0.1)
        else:
            pytest.fail("専用バックエンドが起動しませんでした")
        assert archive_delete_phase(target.control, sid) == "started"
        subprocess.run([*command, "stop"], check=True, capture_output=True, timeout=45)
        assert backend.wait(15) == 0
    finally:
        if backend.poll() is None:
            backend.kill()
            backend.wait(10)
    result = cli_restore(candidate)
    assert result["state"] == "restored" and result["purged_deleted_archives"] == 1
    assert archive_delete_phase(target.control, sid) == "started"
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT id FROM sessions").fetchall() == [(retained,)]
        assert db.execute("SELECT session_id, state FROM segments").fetchall() == [(retained, "valid")]
        bid, reason = db.execute("SELECT id, auto_suppressed_reason FROM broadcasts WHERE external_id=?",
                                 (f"restore-{retained}",)).fetchone()
        assert reason == "manual_stop"
        assert db.execute("SELECT owner_key, initial_used FROM retry_budgets").fetchall() == [(f"auto:{bid}:recording", 1)]
    for suffix in ("mp4", "srt"):
        assert (recording / f"retained.{suffix}").read_bytes() == b"retained"
        assert not (recording / f"deleted.{suffix}").exists()


@pytest.mark.parametrize("copy_method", ["file", "sqlite"])
def test_legacy_deletion_after_switching_data_directory(interrupted_deletion, copy_method):
    target, db_a, earlier, candidate = interrupted_deletion
    _legacy_deletion_ledger(target)
    sid, retained = "3" * 32, "4" * 32
    _, settings = target.load()
    _, _, recording = target.directories(settings)
    data_b = target.root / "data-b"
    data_b.mkdir()
    write_new(data_b / ".live-recorder-owner.json", json_bytes({"project_root": str(target.root), "path": str(data_b)}))
    db_b = data_b / db_a.name
    open_database(db_b, 5000).dispose()
    original_a = file_identity(db_a), db_a.read_bytes()
    # Bの初回復元で候補から配信情報が入る。次の復元でその配信を根拠にはできない。
    with closing(sqlite3.connect(earlier)) as db, db:
        db.execute("INSERT INTO broadcasts(platform,account,external_id,title) VALUES ('fixture','fixture',?,'')",
                   (f"restore-{sid}",))

    backups = earlier.read_bytes(), candidate.read_bytes()
    _switch_data_directory(target, data_b)
    result = _run_restore_cli(target, earlier)
    assert result.returncode == 0 and json.loads(result.stdout)["state"] == "restored", result.stderr
    with closing(sqlite3.connect(db_b)) as db:
        assert db.execute("SELECT external_id FROM broadcasts").fetchall() == [(f"restore-{sid}",)]
        assert not db.execute("SELECT id FROM sessions").fetchall()
    before = db_b.read_bytes()
    refused = _run_restore_cli(target, candidate)
    assert refused.returncode == 1 and "削除" in refused.stderr
    assert db_b.read_bytes() == before and not target.has_pending_restore()
    assert (file_identity(db_a), db_a.read_bytes()) == original_a

    _switch_data_directory(target, db_a.parent)
    original = db_a.rename(db_a.with_name("original-a.sqlite3"))
    if copy_method == "file":
        db_a.write_bytes(before)
    else:
        backup_database(db_b, db_a)
        with closing(sqlite3.connect(db_a)) as db, db:
            db.execute("UPDATE broadcasts SET title='unrelated change'")
    assert file_identity(db_a) not in (file_identity(db_b), original_a[0])
    copied = db_a.read_bytes()
    refused = _run_restore_cli(target, candidate)
    assert refused.returncode == 1 and "削除" in refused.stderr
    assert db_a.read_bytes() == copied and not target.has_pending_restore() and not target.maint_request_file.exists()
    assert archive_delete_phase(target.control, sid) == "started"
    db_a.rename(db_a.with_name("copy-of-b.sqlite3"))
    original.rename(db_a)
    assert (file_identity(db_a), db_a.read_bytes()) == original_a
    result = _run_restore_cli(target, candidate)
    assert result.returncode == 0, result.stderr
    restored = json.loads(result.stdout)
    assert restored["state"] == "restored" and restored["purged_deleted_archives"] == 1
    assert archive_delete_phase(target.control, sid) == "started"
    with closing(sqlite3.connect(db_a)) as db:
        assert db.execute("SELECT id FROM sessions").fetchall() == [(retained,)]
        assert db.execute("SELECT session_id, state FROM segments").fetchall() == [(retained, "valid")]
    for suffix in ("mp4", "srt"):
        assert not (recording / f"deleted.{suffix}").exists()
        assert (recording / f"retained.{suffix}").read_bytes() == b"retained"
    assert db_b.read_bytes() == before
    if copy_method == "sqlite":
        # Aの実体IDが照合済みでも、Bの内容で上書きした後に無関係な世代を復元して根拠を作り直せない。
        db_a.write_bytes(before)
        assert file_identity(db_a) == original_a[0]
        unrelated = _run_restore_cli(target, earlier)
        assert unrelated.returncode == 0 and json.loads(unrelated.stdout)["state"] == "restored", unrelated.stderr
        copied = db_a.read_bytes()
        refused = _run_restore_cli(target, candidate)
        assert refused.returncode == 1 and "削除" in refused.stderr and db_a.read_bytes() == copied
    assert (earlier.read_bytes(), candidate.read_bytes()) == backups


@pytest.mark.parametrize("change", [
    "platform", "account", "external_id", "media", "db-file",
    "unverified-source", "unverified-replaced", "unverified-moved", "unverified-old-record", "unverified-old-locations",
])
def test_legacy_second_restore_requires_independent_evidence(interrupted_deletion, change):
    target, db_path, earlier, candidate = interrupted_deletion
    _legacy_deletion_ledger(target)
    sid = "3" * 32
    external_id = f"restore-{sid}"
    if change.startswith("unverified"):
        # 最初の候補だけに配信があっても、次の候補の除外根拠にしない。
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("DELETE FROM broadcasts WHERE external_id=?", (external_id,))
        with closing(sqlite3.connect(earlier)) as db, db:
            db.execute("INSERT INTO broadcasts(platform,account,external_id,title) VALUES ('fixture','fixture',?,'')",
                       (external_id,))
    assert execute_stopped_restore(target, earlier)["state"] == "restored"
    if change in {"platform", "account", "external_id"}:
        with closing(sqlite3.connect(candidate)) as db, db:
            db.execute(f"UPDATE broadcasts SET {change}='other' WHERE external_id=?", (external_id,))
    elif change == "media":
        _, settings = target.load()
        replacement = target.directories(settings)[2] / "deleted.srt"
        replacement.write_bytes(b"replacement")
    elif change in {"db-file", "unverified-replaced"}:
        original = db_path.with_name("original.sqlite3")
        db_path.rename(original)
        backup_database(original, db_path)
        assert file_identity(original) != file_identity(db_path)
    elif change == "unverified-moved":
        data = target.root / "moved"
        data.mkdir()
        write_new(data / ".live-recorder-owner.json", json_bytes({"project_root": str(target.root), "path": str(data)}))
        identity = file_identity(db_path)
        db_path = db_path.rename(data / db_path.name)
        assert file_identity(db_path) == identity
        _switch_data_directory(target, data)
    elif change in {"unverified-old-record", "unverified-old-locations"}:
        # 以前の版は復元したDBに出所を記録しない。識別できないコピーが後から現れる場合を再現する。
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("DELETE FROM app_state WHERE key LIKE 'restore:legacy-deletion:%'")
        old_evidence = "" if change == "unverified-old-record" else json.dumps({
            "unverified": [[str(target.root / "other" / db_path.name), [1, 2]]],
        })
        with closing(sqlite3.connect(target.control / "preservation.sqlite3")) as db, db:
            db.execute("UPDATE deleted_archives SET legacy_source=? WHERE session_id=?", (old_evidence, sid))
    before = db_path.read_bytes()
    refused = _run_restore_cli(target, candidate)
    assert refused.returncode == 1 and "削除" in refused.stderr
    assert archive_delete_phase(target.control, sid) == "started"
    assert not target.has_pending_restore() and not target.maint_request_file.exists()
    assert db_path.read_bytes() == before
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT id FROM sessions").fetchall() == []
    if change == "media":
        assert replacement.read_bytes() == b"replacement"


@pytest.mark.serial
def test_qt_tray_executable_self_test(tmp_path):
    exe = Path(os.environ.get("LIVE_RECORDER_TEST_QT_EXE", "windows/client/build/run/LiveRecorder.exe"))
    cli = Path(sys.executable).with_name("live-recorder.exe")
    if not exe.is_file() or not cli.is_file():
        pytest.skip("Built LiveRecorder.exe or live-recorder.exe not found")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "qt_self_test"
    prepare_dedicated(Path.cwd(), root, port)
    res = subprocess.run(
        [str(exe.resolve()), "--project-root", str(root), "--cli", str(cli), "--self-test"],
        capture_output=True, text=True, timeout=20,
    )
    assert res.returncode == 0, f"stdout={res.stdout} stderr={res.stderr}"
    payload = json.loads(res.stdout.strip().splitlines()[-1])
    assert payload["self_test"] is True and payload["icons_loaded"] is True and payload["backend_state"] == "stopped"
