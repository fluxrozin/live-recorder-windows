"""M6・M7 運用保全・診断・アイコン・99キー・Qt実ビルド疎通の代表統合検証。"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from live_recorder_windows.capture import Broadcast, ensure_broadcast
from live_recorder_windows.configuration import read_toml, validate
from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.maintenance import (
    diagnose,
    execute_stopped_restore,
    inspect_restore_candidate,
    list_deleted_archive_ids,
)
from live_recorder_windows.media import MediaTools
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


def test_distribution_config_99_keys_and_safe_defaults():
    _, dist = read_toml(Path("config.toml"))
    validate(dist, dist)
    flat = _flatten(dist)
    assert len(flat) == 99, f"expected 99 keys, got {len(flat)}"
    assert "existing_recording_roots" not in dist["paths"]
    assert "existing_roots_confirmed" not in dist["paths"]
    assert dist["storage"]["auto_delete_enabled"] is False
    assert dist["monitoring"]["tiktok_monitor_rate"] == 5
    assert dist["monitoring"]["tiktok_min_gap_seconds"] == 3.0
    assert dist["monitoring"]["tiktok_per_streamer_interval_seconds"] == 30
    assert dist["monitoring"]["twitcasting_monitor_rate"] == 10
    assert dist["monitoring"]["twitcasting_min_gap_seconds"] == 1.0
    assert dist["monitoring"]["twitcasting_per_streamer_interval_seconds"] == 15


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

        # 2) Online Backup BEFORE delete (non-overwrite verified)
        backup_file = tmp_path / "pre-delete-backup.sqlite3"
        b_res = client.post("/api/v1/maintenance/backup", json={"destination": str(backup_file)}, headers=headers)
        assert b_res.status_code == 200 and backup_file.is_file()
        assert client.post("/api/v1/maintenance/backup", json={"destination": str(backup_file)}, headers=headers).status_code == 409

        # 3) Inspect & stage restore request
        insp = client.post("/api/v1/maintenance/restore/inspect", json={"candidate_path": str(backup_file)}, headers=headers)
        assert insp.status_code == 200 and insp.json()["valid"] is True and insp.json()["sessions"] == 1
        assert client.post("/api/v1/maintenance/restore/stage", json={"candidate_path": str(backup_file)}, headers=headers).status_code == 200

        # 4) Delete archive -> removes all 4 managed files + DB rows + records in preservation store
        del_res = client.delete(f"/api/v1/sessions/{sid}", headers=headers)
        assert del_res.status_code == 200 and del_res.json()["removed_files"] == 4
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


def test_qt_tray_executable_self_test():
    exe = Path("windows/client/build/run/LiveRecorder.exe")
    if not exe.is_file():
        pytest.skip("LiveRecorder.exe not built yet")
    res = subprocess.run(
        [str(exe.resolve()), "--project-root", str(Path.cwd().resolve()), "--self-test"],
        capture_output=True, text=True, timeout=20,
    )
    assert res.returncode == 0, f"stdout={res.stdout} stderr={res.stderr}"
    payload = json.loads(res.stdout.strip().splitlines()[-1])
    assert payload["self_test"] is True and payload["icons_loaded"] is True
