"""DBの自動バックアップ・世代管理・管理画面からの復元要求・停止中の復元実行（要求§18.4）。"""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import tomlkit
from fastapi.testclient import TestClient

from live_recorder_windows import cli, maintenance
from live_recorder_windows.database import SCHEMA_REVISION, open_database
from live_recorder_windows.files import file_identity, pin_media_input
from live_recorder_windows.maintenance import (
    BACKUP_KEEP,
    backup_database,
    backup_directory,
    backup_due,
    create_backup,
    execute_staged_restore,
    list_backups,
    read_maintenance_request,
    resolve_backup,
    rollback_pending_restore,
    stage_backup_restore,
)
from live_recorder_windows.runtime import RESTORE_MARKER, Target, json_bytes, prepare_dedicated
from live_recorder_windows.server import Service


def _root(tmp_path: Path, port: int):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    for folder in (data, state, recording):
        folder.mkdir(parents=True, exist_ok=True)
    (data / ".live-recorder-owner.json").write_bytes(json_bytes({"project_root": str(root), "path": str(data)}))
    settings["paths"]["backup_dir"] = str(data / "backups")
    return target, settings, data, state, recording


def _add_broadcast(db_path: Path, external_id: str) -> None:
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "INSERT INTO broadcasts(platform, external_id, account, title) VALUES ('fixture', ?, 'loopback', '')",
            (external_id,),
        )


def _broadcast_ids(db_path: Path) -> list[str]:
    with closing(sqlite3.connect(db_path)) as db:
        return [row[0] for row in db.execute("SELECT external_id FROM broadcasts ORDER BY id")]


def _revision(target: Target) -> str:
    return hashlib.sha256(target.config.read_bytes()).hexdigest()


def test_dedicated_default_backup_directory_is_inside_root(tmp_path):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 8082)
    _, settings = Target.resolve(root).load()
    assert Path(settings["paths"]["backup_dir"]) == root / "data" / "backups"


def test_backup_names_retention_and_due(tmp_path):
    db_path = tmp_path / "live.sqlite3"
    open_database(db_path, 1000).dispose()
    directory = tmp_path / "backups"
    assert backup_due(directory)
    directory.mkdir()
    (directory / "other.sqlite3").write_bytes(b"not ours")
    unowned = directory / "live-recorder-20261130T000000Z.sqlite3"
    unowned.write_bytes(b"user copy")
    start = datetime(2026, 12, 1, tzinfo=UTC)
    for day in range(BACKUP_KEEP + 2):
        result = create_backup(db_path, directory, now=start + timedelta(days=day))
    assert result["name"] == "live-recorder-20261209T000000Z.sqlite3" and result["removed"] == 1
    names = [item["name"] for item in list_backups(directory) if item["name"] != unowned.name]
    assert len(names) == BACKUP_KEEP and names[0] == result["name"] and names[-1].startswith("live-recorder-20261203")
    assert (directory / "other.sqlite3").is_file()
    assert unowned.read_bytes() == b"user copy"
    assert not backup_due(directory, now=start + timedelta(days=8, hours=23))
    assert backup_due(directory, now=start + timedelta(days=9))
    summary = list_backups(directory, summarize=True)[0]
    assert summary["restorable"] and summary["schema_revision"] == SCHEMA_REVISION and summary["sessions"] == 0


def test_resolve_backup_accepts_only_listed_names(tmp_path):
    directory = tmp_path / "backups"
    directory.mkdir()
    for bad in ("../live-recorder-20261201T000000Z.sqlite3", "live.sqlite3", "C:\\x.sqlite3", 3):
        with pytest.raises(ValueError):
            resolve_backup(directory, bad)
    with pytest.raises(FileNotFoundError):
        resolve_backup(directory, "live-recorder-20261201T000000Z.sqlite3")


def test_unknown_schema_backup_is_listed_but_not_restorable(tmp_path):
    directory = tmp_path / "backups"
    directory.mkdir()
    path = directory / "live-recorder-20261201T000000Z.sqlite3"
    open_database(path, 1000).dispose()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE alembic_version SET version_num = '9999'")
    item = list_backups(directory, summarize=True)[0]
    assert item["restorable"] is False and "新しい" in item["reason"]


def test_web_backup_now_stage_and_cancel_restore(tmp_path):
    target, settings, data, state, recording = _root(tmp_path, 18331)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        port = settings["server"]["web_port"]
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{port}")
        headers = {"X-CSRF-Token": service.csrf, "Origin": f"http://127.0.0.1:{port}"}

        assert client.post("/api/v1/backups").status_code == 403  # CSRFなしは拒否
        created = client.post("/api/v1/backups", headers=headers)
        assert created.status_code == 201 and created.json()["state"] == "ok"
        name = created.json()["name"]
        page = client.get("/system").text
        assert "DBのバックアップ" in page and f'data-backup-restore="{name}"' in page

        assert client.post("/api/v1/backups/restore", json={"name": "../x"}, headers=headers).status_code == 422
        assert client.post("/api/v1/backups/restore", json={"name": name, "x": 1}, headers=headers).status_code == 422
        staged = client.post("/api/v1/backups/restore", json={"name": name}, headers=headers)
        assert staged.status_code == 202
        health = client.get("/api/v1/health").json()
        assert health["maintenance_pending"] is True and health["maintenance_kind"] == "restore"
        assert "復元を待っています" in client.get("/partials/system/storage").text
        # 復元の実行待ちの間は新しいバックアップを取らない（自動も手動も）
        assert service.run_backup(automatic=True) is None
        assert client.post("/api/v1/backups", headers=headers).status_code == 409

        assert client.request("DELETE", "/api/v1/backups/restore", headers=headers).json() == {"cancelled": True}
        assert read_maintenance_request(target) is None
        assert client.get("/api/v1/health").json()["maintenance_pending"] is False
    finally:
        engine.dispose()


def test_automatic_backup_runs_once_per_interval(tmp_path):
    target, settings, data, state, recording = _root(tmp_path, 18332)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        assert service.run_backup(automatic=True)["state"] == "ok"
        assert service.run_backup(automatic=True) is None  # 24時間たっていない
        assert len(list_backups(data / "backups")) == 1
        outside = tmp_path.resolve() / "unowned"
        settings["paths"]["backup_dir"] = str(outside)
        failed = service.run_backup(automatic=True)
        assert failed["state"] == "failed" and service.last_backup == failed
        assert not outside.exists()
        assert service.run_backup(automatic=True) is None
    finally:
        engine.dispose()


def test_staged_restore_rolls_db_back_and_consumes_request(tmp_path):
    target, settings, data, state, recording = _root(tmp_path, 18333)
    db_path = data / "live-recorder.sqlite3"
    open_database(db_path, 1000).dispose()
    _add_broadcast(db_path, "before")
    backups = data / "backups"
    name = create_backup(db_path, backups)["name"]
    _add_broadcast(db_path, "after")
    stage_backup_restore(target, settings, instance_id="i", config_revision=_revision(target), name=name)

    assert cli.main(["--project-root", str(target.root), "recovery", "restore", "--confirm"]) == 0
    assert _broadcast_ids(db_path) == ["before"]
    assert read_maintenance_request(target) is None and not target.has_pending_restore()
    assert (backups / name).is_file()  # 元のバックアップは変えない
    assert not list(target.control.glob("restore-candidate-*"))
    # 要求が無ければ何もしない
    assert cli.main(["--project-root", str(target.root), "recovery", "restore", "--confirm"]) == 1


def test_staged_restore_upgrades_an_older_backup_copy(tmp_path):
    target, settings, data, state, recording = _root(tmp_path, 18334)
    db_path = data / "live-recorder.sqlite3"
    open_database(db_path, 1000).dispose()
    backups = data / "backups"
    backups.mkdir()
    old = backups / "live-recorder-20261201T000000Z.sqlite3"
    open_database(old, 1000).dispose()
    _add_broadcast(old, "old-schema")
    with closing(sqlite3.connect(old)) as db, db:
        db.execute("ALTER TABLE segments DROP COLUMN head_lead_ms")
        db.execute("UPDATE alembic_version SET version_num = '0007'")
        db.execute("PRAGMA journal_mode=DELETE")
    assert list_backups(backups, summarize=True)[0]["restorable"]
    stage_backup_restore(target, settings, instance_id="i", config_revision=_revision(target), name=old.name)

    result = execute_staged_restore(target)
    assert result["state"] == "restored"
    assert _broadcast_ids(db_path) == ["old-schema"]
    with closing(sqlite3.connect(old)) as db:  # 元のバックアップは旧い形式のまま
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0007",)
    open_database(db_path, 1000).dispose()


def test_staged_restore_rejects_replaced_file_and_keeps_db(tmp_path):
    target, settings, data, state, recording = _root(tmp_path, 18335)
    db_path = data / "live-recorder.sqlite3"
    open_database(db_path, 1000).dispose()
    _add_broadcast(db_path, "live")
    backups = data / "backups"
    name = create_backup(db_path, backups)["name"]
    stage_backup_restore(target, settings, instance_id="i", config_revision=_revision(target), name=name)
    raw = (backups / name).read_bytes()
    (backups / name).unlink()
    (backups / name).write_bytes(raw)  # 別の実体に差し替わった
    with pytest.raises(ValueError):
        execute_staged_restore(target)
    assert read_maintenance_request(target) is None  # 要求は使い切る（同じ失敗を繰り返さない）
    assert _broadcast_ids(db_path) == ["live"]


def test_staged_restore_pins_candidate_while_copying(tmp_path, monkeypatch):
    target, settings, data, _, _ = _root(tmp_path, 18341)
    db_path = data / "live-recorder.sqlite3"
    open_database(db_path, 1000).dispose()
    _add_broadcast(db_path, "before")
    directory = data / "backups"
    name = create_backup(db_path, directory)["name"]
    original = directory / name
    stage_backup_restore(target, settings, instance_id="i", config_revision=_revision(target), name=name)
    _add_broadcast(db_path, "after")
    checked = []

    def backup_with_concurrent_move(source, destination, **kwargs):
        if source == original:
            with pytest.raises(PermissionError):
                original.rename(original.with_suffix(".replacement"))
            checked.append(source)
        return backup_database(source, destination, **kwargs)

    monkeypatch.setattr(maintenance, "backup_database", backup_with_concurrent_move)
    assert execute_staged_restore(target)["state"] == "restored"
    assert checked == [original] and _broadcast_ids(db_path) == ["before"]


def test_restore_rejects_changed_data_destination(tmp_path):
    target, settings, data, _, _ = _root(tmp_path, 18336)
    db_path = data / "live-recorder.sqlite3"
    other_dir = target.root / "other-data"
    other_dir.mkdir()
    other_db = other_dir / db_path.name
    for path, external_id in ((db_path, "ours"), (other_db, "other")):
        open_database(path, 1000).dispose()
        _add_broadcast(path, external_id)
    name = create_backup(db_path, data / "backups")["name"]
    stage_backup_restore(target, settings, instance_id="i", config_revision=_revision(target), name=name)
    config = tomlkit.parse(target.config.read_text(encoding="utf-8"))
    config["paths"]["data_dir"] = str(other_dir)
    target.config.write_text(tomlkit.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError):
        execute_staged_restore(target)
    assert _broadcast_ids(db_path) == ["ours"]
    assert _broadcast_ids(other_db) == ["other"]
    assert read_maintenance_request(target) is None


def test_restore_rejects_replaced_destination_at_same_path(tmp_path):
    target, settings, data, _, _ = _root(tmp_path, 18337)
    db_path = data / "live-recorder.sqlite3"
    open_database(db_path, 1000).dispose()
    _add_broadcast(db_path, "ours")
    name = create_backup(db_path, data / "backups")["name"]
    stage_backup_restore(target, settings, instance_id="i", config_revision=_revision(target), name=name)
    original = db_path.with_name("original.sqlite3")
    db_path.rename(original)
    open_database(db_path, 1000).dispose()
    _add_broadcast(db_path, "replacement")
    with pytest.raises(ValueError, match="復元先DB"):
        execute_staged_restore(target)
    assert _broadcast_ids(db_path) == ["replacement"]
    assert _broadcast_ids(original) == ["ours"]


@pytest.mark.parametrize("legacy", [True, False])
def test_restore_refuses_saved_candidate_outside_backup_directory(tmp_path, legacy):
    target, settings, data, _, _ = _root(tmp_path, 18338)
    db_path = data / "live-recorder.sqlite3"
    open_database(db_path, 1000).dispose()
    _add_broadcast(db_path, "live")
    name = create_backup(db_path, data / "backups")["name"]
    request = stage_backup_restore(target, settings, instance_id="i", config_revision=_revision(target), name=name)
    outside = tmp_path.resolve() / name
    backup_database(db_path, outside)
    volume, file_id = file_identity(outside)
    request.update(candidate_path=str(outside), volume_id=str(volume), file_id=str(file_id))
    if legacy:
        del request["db_identity"], request["db_path"]
    target.maint_request_file.write_bytes(json_bytes(request))
    with pytest.raises(ValueError, match="復元先|復元候補"):
        execute_staged_restore(target)
    assert _broadcast_ids(db_path) == ["live"]
    assert _broadcast_ids(outside) == ["live"]
    assert read_maintenance_request(target) is None


def test_rollback_clears_legacy_request_before_releasing_marker(tmp_path):
    target, settings, data, _, _ = _root(tmp_path, 18339)
    db_path = data / "live-recorder.sqlite3"
    open_database(db_path, 1000).dispose()
    name = create_backup(db_path, data / "backups")["name"]
    stage_backup_restore(target, settings, instance_id="i", config_revision=_revision(target), name=name)
    _add_broadcast(db_path, "before-restore")
    backup = target.control / "restore-backup-fixture.sqlite3"
    backup_database(db_path, backup)
    _add_broadcast(db_path, "interrupted")
    (target.control / RESTORE_MARKER).write_bytes(json_bytes({
        "project_root": str(target.root), "db_path": str(db_path), "backup_path": str(backup),
    }))
    assert rollback_pending_restore(target)["state"] == "rolled_back"
    assert read_maintenance_request(target) is None and not target.has_pending_restore()
    assert _broadcast_ids(db_path) == ["before-restore"]
    with pytest.raises(ValueError, match="復元要求がありません"):
        execute_staged_restore(target)


def test_backup_retention_preserves_replaced_and_reports_locked_generation(tmp_path):
    db_path = tmp_path / "live.sqlite3"
    open_database(db_path, 1000).dispose()
    directory = tmp_path / "backups"
    start = datetime(2026, 12, 1, tzinfo=UTC)
    first = directory / create_backup(db_path, directory, now=start)["name"]
    with pin_media_input(first, file_identity(first)):
        result = create_backup(db_path, directory, keep=1, now=start + timedelta(days=1))
    assert result["prune_failed"] == 1 and first.exists()
    first.rename(first.with_suffix(".retained"))
    first.write_bytes(b"unowned replacement")
    result = create_backup(db_path, directory, keep=1, now=start + timedelta(days=2))
    assert result["prune_failed"] == 0 and result["removed"] == 1
    assert first.read_bytes() == b"unowned replacement"


def test_backup_directory_refuses_control(tmp_path):
    target, settings, *_ = _root(tmp_path, 18340)
    settings["paths"]["backup_dir"] = str(target.control / "backups")
    with pytest.raises(ValueError, match="保護領域"):
        backup_directory(target, settings)


def test_backup_pruning_failure_is_visible_and_retried(tmp_path):
    target, settings, data, state, recording = _root(tmp_path, 18342)
    db_path = data / "live-recorder.sqlite3"
    directory = data / "backups"
    engine = open_database(db_path, 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        client = TestClient(service.app, base_url="http://127.0.0.1:18342")
        headers = {"X-CSRF-Token": service.csrf, "Origin": "http://127.0.0.1:18342"}
        start = datetime.now(UTC) - timedelta(days=BACKUP_KEEP)
        names = [
            create_backup(db_path, directory, now=start + timedelta(days=day), owner=target.root)["name"]
            for day in range(BACKUP_KEEP)
        ]
        first = directory / names[0]
        with pin_media_input(first, file_identity(first)):
            response = client.post("/api/v1/backups", headers=headers)
            assert response.status_code == 409 and "古い世代の整理に失敗" in response.text
            assert "古い世代の整理に失敗" in client.get("/system").text
            assert service.run_backup(automatic=True) is None
        service._backup_retry_at = 0
        assert service.run_backup(automatic=True)["state"] == "ok"
        assert not first.exists()
        assert len(list_backups(directory)) == BACKUP_KEEP
    finally:
        engine.dispose()
