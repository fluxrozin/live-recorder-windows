"""DBの自動バックアップ・世代管理・管理画面からの復元要求・停止中の復元実行（要求§18.4）。"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import tomlkit
from fastapi.testclient import TestClient

from live_recorder_windows import cli, maintenance, server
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
    with pytest.raises(maintenance.BackupNameCollision):
        create_backup(db_path, directory, now=start + timedelta(days=8))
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


def test_system_page_shows_backup_directory_with_variables_expanded(tmp_path, monkeypatch):
    target, settings, data, state, recording = _root(tmp_path, 18332)
    monkeypatch.setenv("LR_BACKUP_TEST_ROOT", str(data))
    settings["paths"]["backup_dir"] = "%LR_BACKUP_TEST_ROOT%\\backups"
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        port = settings["server"]["web_port"]
        page = TestClient(service.app, base_url=f"http://127.0.0.1:{port}").get("/system").text
        assert f"<dt>保存先</dt><dd class=\"num\">{data}\\backups " in page and "%LR_BACKUP_TEST_ROOT%" not in page
    finally:
        engine.dispose()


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
        selection = re.search(r'data-selection="([0-9a-f]{64})"', page)[1]
        assert client.post("/api/v1/backups/restore", json={"name": name}, headers=headers).status_code == 422
        staged = client.post("/api/v1/backups/restore", json={"name": name, "selection": selection}, headers=headers)
        assert staged.status_code == 202
        health = client.get("/api/v1/health").json()
        assert health["maintenance_pending"] is True and health["maintenance_kind"] == "restore"
        # 左の列の部分更新：復元の待ちを示し、取り消せる。待ちの間は戻すボタンを押せない
        maint = client.get("/partials/system?col=main").text
        assert "復元を待っています" in maint and 'id="backup-restore-cancel"' in maint
        assert re.search(rf'data-backup-restore="{re.escape(name)}" data-selection="[0-9a-f]{{64}}" data-label="[^"]*" disabled>', maint)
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


def test_restore_requires_new_selection_even_with_matching_file_ids(tmp_path):
    target, settings, data, _, _ = _root(tmp_path, 18333)
    live = data / "live-recorder.sqlite3"
    open_database(live, 1000).dispose()
    name = create_backup(live, data / "backups")["name"]
    _add_broadcast(live, "current")
    args = dict(instance_id="i", config_revision=_revision(target), name=name)
    request = stage_backup_restore(target, settings, **args)
    del request["selection"]
    target.maint_request_file.write_bytes(json_bytes(request))
    with pytest.raises(ValueError, match="選び直し"):
        execute_staged_restore(target)
    assert not target.maint_request_file.exists() and not target.has_pending_restore()
    assert _broadcast_ids(live) == ["current"]
    stage_backup_restore(target, settings, **args)
    assert execute_staged_restore(target)["state"] == "restored"
    assert _broadcast_ids(live) == []


def test_wal_only_change_rejected_at_selection_and_execution(tmp_path, monkeypatch):
    target, settings, data, _, _ = _root(tmp_path, 18333)
    live = data / "live-recorder.sqlite3"
    open_database(live, 1000).dispose()
    _add_broadcast(live, "current")
    directory = data / "backups"
    directory.mkdir()
    candidate = directory / "live-recorder-20261201T000000Z.sqlite3"
    source = data / "fixture.sqlite3"
    open_database(source, 1000).dispose()
    with closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        candidate.write_bytes(source.read_bytes())
        _add_broadcast(source, "wal-only")
        assert _broadcast_ids(source) == ["wal-only"]
        wal_bytes = Path(str(source) + "-wal").read_bytes()
    before = candidate.read_bytes()
    args = dict(instance_id="i", config_revision=_revision(target), name=candidate.name)
    selection = list_backups(directory, summarize=True, config_revision=_revision(target))[0]["selection"]
    wal = Path(str(candidate) + "-wal")
    wal.write_bytes(wal_bytes)
    with closing(sqlite3.connect(f"{candidate.as_uri()}?mode=ro", uri=True)) as db:
        assert db.execute("SELECT external_id FROM broadcasts").fetchall() == [("wal-only",)]
    assert candidate.read_bytes() == before
    assert list_backups(directory, summarize=True)[0]["reason"] == "書き込み途中の可能性があるため、戻せません"
    with pytest.raises(ValueError, match="書き込み途中"):
        stage_backup_restore(target, settings, selection=selection, **args)
    assert not target.maint_request_file.exists()
    wal.unlink()
    Path(str(candidate) + "-shm").unlink(missing_ok=True)
    # fe8f15e の照合値には WAL の有無を含まない。WAL 消失後も本体の属性は同じ。
    stat = candidate.stat()
    legacy_selection = hashlib.sha256(json_bytes({
        "path": str(candidate), "identity": file_identity(candidate), "mtime": stat.st_mtime_ns,
        "size": stat.st_size, "revision": _revision(target),
    })).hexdigest()
    with pytest.raises(RuntimeError, match="選び直し"):
        stage_backup_restore(target, settings, selection=legacy_selection, **args)
    stage_backup_restore(target, settings, selection=selection, **args)
    wal.write_bytes(wal_bytes)
    with pytest.raises(ValueError, match="書き込み途中"):
        execute_staged_restore(target)
    assert candidate.read_bytes() == before and wal.read_bytes() == wal_bytes
    assert not target.maint_request_file.exists() and not target.has_pending_restore()
    assert _broadcast_ids(live) == ["current"]
    wal.unlink()
    stage_backup_restore(target, settings, selection=selection, **args)

    def attach_wal_then_copy(source, dest, **kwargs):
        if source == candidate:
            wal.write_bytes(wal_bytes)
        return backup_database(source, dest, **kwargs)

    monkeypatch.setattr(maintenance, "backup_database", attach_wal_then_copy)
    with pytest.raises(ValueError, match="書き込み途中"):
        execute_staged_restore(target)
    assert _broadcast_ids(live) == ["current"] and not list(target.control.glob("restore-candidate-*"))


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
        "db_identity": file_identity(db_path), "backup_identity": file_identity(backup),
    }))
    assert rollback_pending_restore(target)["state"] == "rolled_back"
    assert read_maintenance_request(target) is None and not target.has_pending_restore()
    assert _broadcast_ids(db_path) == ["before-restore"]
    with pytest.raises(ValueError, match="復元要求がありません"):
        execute_staged_restore(target)


@pytest.mark.parametrize("replaced", ["db", "backup"])
@pytest.mark.parametrize("recorded", [True, False])
def test_rollback_refuses_rebound_file_without_touching_db_or_marker(tmp_path, replaced, recorded):
    target, _, data, _, _ = _root(tmp_path, 18339)
    db_path = data / "live-recorder.sqlite3"
    backup = target.control / "restore-backup-fixture.sqlite3"
    open_database(db_path, 1000).dispose()
    _add_broadcast(db_path, "backup")
    backup_database(db_path, backup)
    _add_broadcast(db_path, "live")
    marker = target.control / RESTORE_MARKER
    record = {"project_root": str(target.root), "db_path": str(db_path), "backup_path": str(backup)}
    if recorded:
        record.update(db_identity=file_identity(db_path), backup_identity=file_identity(backup))
    marker.write_bytes(json_bytes(record))
    path = db_path if replaced == "db" else backup
    original = path.with_suffix(".original")
    path.rename(original)
    open_database(path, 1000).dispose()
    _add_broadcast(path, "unrelated")
    wal = Path(str(db_path) + "-wal")
    wal.write_bytes(b"fixture sidecar")
    files = (db_path, backup, original, wal, marker)
    before = [p.read_bytes() for p in files]
    with pytest.raises(ValueError, match="実体"):
        rollback_pending_restore(target)
    assert [p.read_bytes() for p in files] == before


@pytest.mark.parametrize("failure", ["absent", "corrupt", "missing-table", "wrong-owner"])
def test_malformed_legacy_restore_keeps_marker_and_request(tmp_path, failure):
    target, _, data, _, _ = _root(tmp_path, 18339)
    db_path = data / "live-recorder.sqlite3"
    if failure == "corrupt":
        db_path.write_bytes(b"fixture damaged database")
    elif failure == "missing-table":
        open_database(db_path, 1000).dispose()
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("DROP TABLE comments")
    elif failure == "wrong-owner":
        open_database(db_path, 1000).dispose()
        (data / ".live-recorder-owner.json").write_bytes(json_bytes({"project_root": "other"}))
    marker = target.control / "restore.json"
    marker.write_bytes(json_bytes({"project_root": str(target.root)}))
    target.maint_request_file.write_bytes(b"{}")
    before = db_path.read_bytes() if db_path.exists() else None
    with pytest.raises((ValueError, FileNotFoundError)):
        rollback_pending_restore(target)
    assert marker.exists() and target.maint_request_file.exists()
    assert (db_path.read_bytes() if db_path.exists() else None) == before


def test_same_file_attributes_cannot_reuse_a_restore_selection(tmp_path):
    target, settings, data, state, recording = _root(tmp_path, 18331)
    live = data / "live-recorder.sqlite3"
    engine = open_database(live, 1000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        origin = "http://127.0.0.1:18331"
        client = TestClient(service.app, base_url=origin)
        headers = {"Origin": origin, "X-CSRF-Token": service.csrf}
        directory = data / "backups"
        _add_broadcast(live, "initial")
        name = create_backup(live, directory)["name"]
        _add_broadcast(live, "live-only")
        candidate = directory / name
        stat = candidate.stat()
        identity = file_identity(candidate)
        first = candidate.read_bytes()
        edited = data / "edited.sqlite3"
        edited.write_bytes(first)
        with closing(sqlite3.connect(edited)) as db, db:
            db.execute("UPDATE broadcasts SET external_id='updated'")
            db.execute("INSERT INTO streamers(platform,normalized_id,display_name,search_key,created_at,updated_at) "
                       "VALUES ('fixture','test','test','test','0','0')")
        second = edited.read_bytes()
        assert first != second and len(first) == len(second)

        def overwrite(content):
            candidate.write_bytes(content)
            os.utime(candidate, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            assert (file_identity(candidate), candidate.stat().st_size, candidate.stat().st_mtime_ns) == (
                identity, stat.st_size, stat.st_mtime_ns,
            )

        def select(streamer_count):
            page = client.get("/system").text
            button = rf'data-backup-restore="{re.escape(name)}" data-selection="([0-9a-f]{{64}})"'
            # 表の列：作成日時・サイズ・録画・配信者・操作。配信者の件数で候補を見分ける
            match = re.search(rf'<td class="rt num">{streamer_count}</td>\s*<td class="rt"><button [^>]*?{button}', page)
            assert match is not None
            return {"name": name, "selection": match[1]}

        def stage(body):
            return client.post("/api/v1/backups/restore", json=body, headers=headers).status_code

        old = select(0)
        overwrite(second)
        assert stage(old) == 409 and not target.maint_request_file.exists()
        assert _broadcast_ids(live) == ["initial", "live-only"]
        selected = select(1)
        assert selected != old and stage(selected) == 202
        overwrite(first)
        with pytest.raises(ValueError, match="候補が変更"):
            execute_staged_restore(target)
        assert _broadcast_ids(live) == ["initial", "live-only"]
        assert not target.maint_request_file.exists() and not target.has_pending_restore()
        overwrite(second)
        assert stage(select(1)) == 202
        engine.dispose()
        assert execute_staged_restore(target)["state"] == "restored"
        assert _broadcast_ids(live) == ["updated"]
    finally:
        engine.dispose()


@pytest.mark.parametrize("change", ["directory", "file"])
def test_web_restore_refuses_stale_dialog_with_same_backup_name(tmp_path, change):
    target, settings, data, state, recording = _root(tmp_path, 18331)
    db_path = data / "live-recorder.sqlite3"
    engine = open_database(db_path, 1000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        origin = f"http://127.0.0.1:{settings['server']['web_port']}"
        client = TestClient(service.app, base_url=origin)
        headers = {"Origin": origin, "X-CSRF-Token": service.csrf}
        _add_broadcast(db_path, "first")
        directory = data / "backups"
        name = create_backup(db_path, directory)["name"]

        def selected():
            page = client.get("/system").text
            return re.search(r'data-selection="([0-9a-f]{64})"', page)[1]

        selection = selected()
        _add_broadcast(db_path, "second")
        if change == "directory":
            other_dir = data / "other-backups"
            backup_database(db_path, other_dir / name)
            response = client.put("/api/v1/settings", headers=headers, json={
                "revision": _revision(target), "values": {"paths.backup_dir": str(other_dir)},
            })
            assert response.status_code == 200
        else:
            (directory / name).rename(directory / "original.sqlite3")
            backup_database(db_path, directory / name)
        _add_broadcast(db_path, "live")
        body = {"name": name, "selection": selection}
        assert client.post("/api/v1/backups/restore", json=body, headers=headers).status_code == 409
        assert not target.maint_request_file.exists()
        assert _broadcast_ids(db_path) == ["first", "second", "live"]
        body["selection"] = selected()
        assert client.post("/api/v1/backups/restore", json=body, headers=headers).status_code == 202
        candidate = Path(read_maintenance_request(target)["candidate_path"])
        _add_broadcast(candidate, "after-confirmation")
        with pytest.raises(ValueError, match="候補が変更"):
            execute_staged_restore(target)
        assert _broadcast_ids(db_path) == ["first", "second", "live"]
    finally:
        engine.dispose()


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
        worker = """
import sys
from pathlib import Path
from live_recorder_windows.database import open_database
from live_recorder_windows.runtime import Target
from live_recorder_windows.server import Service
target = Target.resolve(Path(sys.argv[1]))
_, settings = target.load()
data, state, recording = target.directories(settings)
engine = open_database(data / "live-recorder.sqlite3", 5000)
service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state, allow_external=False)
assert service.last_backup is None
assert service.run_backup(automatic=True)["state"] == sys.argv[2]
engine.dispose()
"""
        with pin_media_input(first, file_identity(first)):
            response = client.post("/api/v1/backups", headers=headers)
            assert response.status_code == 409 and "古い世代の整理に失敗" in response.text
            assert "古い世代の整理に失敗" in client.get("/system").text
            assert service.run_backup(automatic=True) is None
            subprocess.run([sys.executable, "-c", worker, str(target.root), "failed"], check=True, timeout=30)
        subprocess.run([sys.executable, "-c", worker, str(target.root), "ok"], check=True, timeout=30)
        assert not first.exists()
        assert len(list_backups(directory)) == BACKUP_KEEP
    finally:
        engine.dispose()


@pytest.mark.parametrize("phase", ["copying", "ready", "published", "collision"])
def test_interrupted_backup_publication_is_owned_after_restart(tmp_path, phase):
    target, settings, data, state, recording = _root(tmp_path, 18343)
    db_path = data / "live-recorder.sqlite3"
    directory = data / "backups"
    engine = open_database(db_path, 5000)
    try:
        worker = """
import os, sys
from pathlib import Path
from live_recorder_windows import maintenance
db, folder, owner = map(Path, sys.argv[1:4])
phase = sys.argv[4]
publish = maintenance.publish_new
if phase == "copying":
    def incomplete(source, staging):
        assert staging.with_name(staging.stem[1:]).with_suffix(".owner.json").exists()
        staging.write_bytes(b"partial private snapshot")
        os._exit(73)
    maintenance._copy_snapshot = incomplete
def crash_at_publish(source, destination, **kwargs):
    if maintenance.BACKUP_NAME.fullmatch(destination.name):
        if phase == "published":
            publish(source, destination, **kwargs)
        elif phase == "collision":
            destination.write_bytes(b"user file")
        os._exit(73)
    publish(source, destination, **kwargs)
maintenance.publish_new = crash_at_publish
maintenance.create_backup(db, folder, owner=owner,
    now=maintenance.datetime.now(maintenance.UTC) - maintenance.timedelta(minutes=1))
"""
        child = subprocess.run([sys.executable, "-c", worker, str(db_path), str(directory), str(target.root), phase], timeout=30)
        assert child.returncode == 73
        copy = directory / "live-recorder-20000101T000000Z.sqlite3"
        copy.write_bytes(db_path.read_bytes())
        # 同じ所有記録を複製しても、一時ファイルの実体が異なれば公開しない。
        other = directory / ".live-recorder-20000102T000000Z.sqlite3.pending"
        other.write_bytes(copy.read_bytes())
        other_receipt = directory / "live-recorder-20000102T000000Z.owner.json"
        receipt = next(directory.glob("*.owner.json"))
        other_receipt.write_bytes(receipt.read_bytes())
        assert len(list_backups(directory)) == 1 + int(phase in {"published", "collision"})
        _add_broadcast(db_path, "after-interruption")
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        attempt = service.run_backup(automatic=True)
        if phase in {"copying", "collision"}:
            assert attempt["state"] == "ok" and not receipt.exists()
        else:
            assert attempt is None and receipt.exists()
        assert not backup_due(directory, owner=target.root)
        backups = list_backups(directory)
        assert len(backups) == 2 + int(phase == "collision") and backups[-1]["path"] == copy
        assert _broadcast_ids(backups[0]["path"]) == (["after-interruption"] if attempt else [])
        if phase == "collision":
            assert backups[1]["path"].read_bytes() == b"user file"
        assert not list(directory.glob("*.copying"))
        assert list(directory.glob("*.pending")) == [other]
        assert other.is_file() and other_receipt.is_file()
        later = datetime.now(UTC) + timedelta(days=1)
        assert create_backup(db_path, directory, keep=1, now=later, owner=target.root)["removed"] == 1
        assert not backups[0]["path"].exists() and copy.exists()
    finally:
        engine.dispose()


@pytest.mark.parametrize("suffix", [".copying", ".pending"])
@pytest.mark.parametrize("already_due", [False, True])
def test_locked_abandoned_backup_does_not_delay_daily_creation(tmp_path, monkeypatch, suffix, already_due):
    target, settings, data, state, recording = _root(tmp_path, 18344)
    db_path = data / "live-recorder.sqlite3"
    directory = data / "backups"
    engine = open_database(db_path, 5000)
    now = datetime.now(UTC).replace(microsecond=0)
    try:
        abandoned = create_backup(db_path, directory, now=now - timedelta(days=9), owner=target.root)
        abandoned_path = Path(abandoned["path"])
        staged = directory / f".{abandoned_path.name}{suffix}"
        abandoned_path.rename(staged)
        user_copy = directory / "live-recorder-20000101T000000Z.sqlite3"
        user_copy.write_bytes(b"user copy")
        latest = now - timedelta(days=1) if already_due else now - timedelta(hours=23, minutes=59)
        for offset in reversed(range(BACKUP_KEEP)):
            create_backup(db_path, directory, now=latest - timedelta(days=offset), owner=target.root)

        clock = 1000
        monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: clock))
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        client = TestClient(service.app, base_url="http://127.0.0.1:18344")
        warning = "中断したバックアップの整理を再試行します"
        with pin_media_input(staged, file_identity(staged)):
            if not already_due:
                assert service.run_backup(automatic=True) is None
                assert warning in client.get("/system").text
                assert staged.exists()

                class TwoMinutesLater(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return now + timedelta(minutes=2)

                clock += 120
                monkeypatch.setattr(maintenance, "datetime", TwoMinutesLater)
            _add_broadcast(db_path, "after-interruption")
            result = service.run_backup(automatic=True)
            assert result["state"] == "ok"
            assert _broadcast_ids(directory / result["name"]) == ["after-interruption"]
            assert warning in client.get("/system").text
            assert len(list_backups(directory)) == BACKUP_KEEP + 1

            restarted = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
            assert restarted.run_backup(automatic=True) is None
            restarted_client = TestClient(restarted.app, base_url="http://127.0.0.1:18344")
            assert warning in restarted_client.get("/system").text
        clock += 3599
        assert restarted.run_backup(automatic=True) is None
        assert staged.exists()
        clock += 1
        restarted.run_backup(automatic=True)
        assert not staged.exists() and not abandoned_path.with_suffix(".owner.json").exists()
        assert warning not in restarted_client.get("/system").text
        assert len(list_backups(directory)) == BACKUP_KEEP + 1
        assert user_copy.read_bytes() == b"user copy"
    finally:
        engine.dispose()
