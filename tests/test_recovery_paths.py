"""復旧機能の安全条件：他人のファイルを消さない・失敗時に元設定を失わない・誤った起動世代で動かない。"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from live_recorder_windows import recovery
from live_recorder_windows.files import write_new
from live_recorder_windows.runtime import Busy, Target, exclusive, json_bytes, prepare_dedicated, process_creation_time


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def target(tmp_path) -> Target:
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, _free_port())
    return Target.resolve(root)


def _endpoint(target: Target, instance: str = "gen-1", **extra) -> None:
    write_new(target.endpoint, json_bytes({"project_root": str(target.root), "instance_id": instance, **extra}))


def test_inspect_of_a_clean_dedicated_target_is_ready_and_writable_once_last_good_exists(target):
    report = recovery.inspect(target)
    assert report["reason"] == "ready" and report["safely_stopped"] is True
    assert report["stale_runtime_state"] is False and report["maintenance_request"] is None
    # 専用対象は同梱既定ではなく、保存済みの last-good だけを復旧元にできる
    assert report["sources"] == [] and report["writable"] is False
    recovery.save_last_good(target, target.config.read_bytes())
    report = recovery.inspect(target)
    assert report["sources"] == ["last-good"] and report["writable"] is True


def test_inspect_reports_a_corrupt_operating_config_but_offers_repair_sources(target):
    recovery.save_last_good(target, target.config.read_bytes())
    target.config.write_text("this is = not [valid toml", encoding="utf-8")
    report = recovery.inspect(target)
    assert report["state"] == "held" and report["reason"] != "ready"
    assert report["safely_stopped"] is True and report["writable"] is True
    assert report["sources"] == ["last-good"]


def test_inspect_flags_leftover_owned_endpoint_as_stale(target):
    _endpoint(target)
    report = recovery.inspect(target)
    assert report["state"] == "held"
    assert report["stale_runtime_state"] is True and report["runtime_instance_id"] == "gen-1"
    assert report["safely_stopped"] is False and report["sources"] == []


def test_inspect_holds_when_leftover_endpoint_belongs_to_another_project(target, tmp_path):
    write_new(target.endpoint, json_bytes({"project_root": str(tmp_path / "other"), "instance_id": "x"}))
    report = recovery.inspect(target)
    assert report["state"] == "held" and report["stale_runtime_state"] is False
    assert "起動世代" in report["detail"] or "所有" in report["detail"]


def test_clear_stale_removes_only_owned_runtime_files(target):
    _endpoint(target, "gen-1")
    write_new(target.stop_file, json_bytes({"instance_id": "gen-1"}))
    bystander = target.control / "keep.txt"
    bystander.write_text("mine", encoding="utf-8")
    result = recovery.clear_stale(target, expect_instance="gen-1")
    assert result["state"] == "cleared" and sorted(result["removed"]) == sorted([target.endpoint.name, target.stop_file.name])
    assert not target.endpoint.exists() and not target.stop_file.exists()
    assert bystander.read_text(encoding="utf-8") == "mine"


def test_clear_stale_is_a_noop_when_nothing_is_left(target):
    assert recovery.clear_stale(target)["removed"] == []


def test_clear_stale_refuses_a_different_start_generation(target):
    _endpoint(target, "gen-1")
    with pytest.raises(ValueError, match="起動世代"):
        recovery.clear_stale(target, expect_instance="gen-2")
    assert target.endpoint.exists()


def test_clear_stale_refuses_stop_file_from_another_generation(target):
    _endpoint(target, "gen-1")
    write_new(target.stop_file, json_bytes({"instance_id": "other-gen"}))
    with pytest.raises(ValueError, match="停止情報"):
        recovery.clear_stale(target, expect_instance="gen-1")
    assert target.endpoint.exists() and target.stop_file.exists()


def test_clear_stale_refuses_while_maintenance_or_restore_is_pending(target):
    _endpoint(target)
    target.maint_request_file.parent.mkdir(parents=True, exist_ok=True)
    write_new(target.maint_request_file, json_bytes({"kind": "restore"}))
    with pytest.raises(ValueError, match="保守・復元"):
        recovery.clear_stale(target)
    assert target.endpoint.exists()


@pytest.fixture
def dead_process():
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
        created = process_creation_time(child.pid)
        assert created is not None
        child.stdin.close()
        child.wait(timeout=10)
        return {"pid": child.pid, "pid_created_at": created}


def _staged_restore(target, **overrides):
    request = {
        "kind": "restore", "project_root": str(target.root), "instance_id": "gen-1",
        "candidate_path": str(target.root / "backup.sqlite3"), **overrides,
    }
    write_new(target.maint_request_file, json_bytes(request))


def test_clear_stale_cancels_restore_requested_for_dead_backend(target, dead_process):
    _endpoint(target, **dead_process)
    _staged_restore(target)
    write_new(target.stop_file, json_bytes({"instance_id": "gen-1"}))

    report = recovery.inspect(target)
    assert report["stale_runtime_state"] is True and report["runtime_instance_id"] == "gen-1"
    with pytest.raises(ValueError):
        recovery.clear_stale(target)
    with pytest.raises(ValueError):
        recovery.stop_unresponsive(target, expect_instance="gen-1")
    with pytest.raises(ValueError, match="起動世代"):
        recovery.clear_stale(target, expect_instance="gen-2")

    result = recovery.clear_stale(target, expect_instance="gen-1")
    assert set(result["removed"]) == {"maintenance-request.json", "endpoint.json", "stop.json"}
    assert recovery.inspect(target)["reason"] == "ready"


@pytest.mark.serial
@pytest.mark.skipif(sys.platform != "win32", reason="Windows の削除共有違反を実際に発生させる")
def test_locked_stop_during_backend_shutdown_keeps_generation_for_restore_recovery(target):
    from live_recorder_windows.runtime import read_json, status

    with subprocess.Popen([sys.executable, "-m", "live_recorder_windows.cli", "--project-root",
                           str(target.root), "start"]) as backend:
        try:
            deadline = time.monotonic() + 30
            while status(target)[0]["state"] != "running":
                assert backend.poll() is None and time.monotonic() < deadline
                time.sleep(0.1)
            endpoint = read_json(target.endpoint)
            instance = endpoint["instance_id"]
            _staged_restore(target, instance_id=instance)
            with target.stop_file.open("xb") as locked:
                locked.write(json_bytes({"instance_id": instance}))
                locked.flush()
                assert backend.wait(timeout=30) == 0
                assert read_json(target.endpoint) == endpoint
                with pytest.raises(OSError) as denied:
                    recovery.clear_stale(target, expect_instance=instance)
                assert denied.value.winerror == 32
                assert target.maint_request_file.exists() and target.endpoint.exists()
            assert recovery.inspect(target)["runtime_instance_id"] == instance
            assert set(recovery.clear_stale(target, expect_instance=instance)["removed"]) == {
                "maintenance-request.json", "stop.json", "endpoint.json",
            }
            assert recovery.inspect(target)["reason"] == "ready"
        finally:
            if backend.poll() is None:
                backend.kill()
                backend.wait(timeout=10)


@pytest.mark.parametrize("blocked_by", ["active", "unknown_process", "locked", "marker", "other_generation", "foreign_owner"])
def test_clear_stale_keeps_restore_request_without_all_safety_checks(target, dead_process, blocked_by):
    if blocked_by == "active":
        dead_process = {"pid": os.getpid(), "pid_created_at": process_creation_time(os.getpid())}
    elif blocked_by == "unknown_process":
        dead_process = {}
    _endpoint(target, **dead_process)
    if blocked_by == "other_generation":
        _staged_restore(target, instance_id="gen-2")
    elif blocked_by == "foreign_owner":
        _staged_restore(target, project_root=str(target.root.parent))
    else:
        _staged_restore(target)
    if blocked_by == "marker":
        write_new(target.restore_marker, json_bytes({}))

    if blocked_by == "locked":
        with exclusive(target.run_lock, create=True), pytest.raises(Busy):
            recovery.clear_stale(target, expect_instance="gen-1")
    else:
        assert recovery.inspect(target)["stale_runtime_state"] is False
        with pytest.raises(ValueError):
            recovery.clear_stale(target, expect_instance="gen-1")
    assert target.endpoint.exists() and target.maint_request_file.exists()


def test_stop_unresponsive_with_free_lock_only_clears_files(target):
    _endpoint(target, "gen-1")
    result = recovery.stop_unresponsive(target, expect_instance="gen-1")
    assert result["method"] == "already_stopped_cleared" and result["terminated_pid"] is None
    assert not target.endpoint.exists()


def test_stop_unresponsive_rejects_unowned_or_missing_endpoint(target, tmp_path):
    with pytest.raises(Exception):
        recovery.stop_unresponsive(target)
    write_new(target.endpoint, json_bytes({"project_root": str(tmp_path / "elsewhere"), "instance_id": "g"}))
    with pytest.raises(ValueError, match="所有"):
        recovery.stop_unresponsive(target)


def test_save_last_good_is_idempotent_and_replaces_atomically(target):
    raw = target.config.read_bytes()
    recovery.save_last_good(target, raw)
    snapshot = target.control / "last-good.toml"
    assert snapshot.read_bytes() == raw
    stamp = snapshot.stat().st_mtime_ns
    recovery.save_last_good(target, raw)  # 同一内容では書き換えない
    assert snapshot.stat().st_mtime_ns == stamp
    recovery.save_last_good(target, raw + b"\n# changed\n")
    assert snapshot.read_bytes().endswith(b"# changed\n")
    assert not list(target.control.glob(".configuration-*"))


def test_repair_from_last_good_replaces_broken_config_and_keeps_a_backup(target):
    recovery.save_last_good(target, target.config.read_bytes())
    target.config.write_text("garbage = [", encoding="utf-8")
    result = recovery.repair(target, "last-good")
    assert result["state"] == "repaired"
    _, values = target.load()
    assert values["config_version"]
    backups = list(target.config.parent.glob("config-recovery-*.toml"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "garbage = ["
    assert not (target.control / "recovery-pending.json").exists()
    assert (target.control / "last-good.toml").exists()


def test_repair_refuses_when_runtime_state_or_pending_marker_remains(target):
    _endpoint(target)
    with pytest.raises(ValueError, match="停止または前回"):
        recovery.repair(target, "last-good")
    target.endpoint.unlink()
    write_new(target.control / "recovery-pending.json", json_bytes({"x": 1}))
    with pytest.raises(ValueError, match="停止または前回"):
        recovery.repair(target, "last-good")


def test_repair_rejects_an_invalid_last_good_without_touching_the_current_config(target):
    original = target.config.read_bytes()
    (target.control / "last-good.toml").write_text('config_version = "wrong"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        recovery.repair(target, "last-good")
    assert target.config.read_bytes() == original
    assert not list(target.config.parent.glob("config-recovery-*.toml"))
    assert not (target.control / "recovery-pending.json").exists()


def test_repair_fails_closed_when_the_new_config_cannot_load(target, monkeypatch):
    recovery.save_last_good(target, target.config.read_bytes())
    original = target.config.read_bytes()

    def boom(self, *a, **k):
        raise ValueError("load failed")

    monkeypatch.setattr(Target, "load", boom)
    with pytest.raises(ValueError, match="load failed"):
        recovery.repair(target, "last-good")
    # 新設定の書込後に失敗した場合は、結果未確認として回復記録を残し、次の復旧を拒否する（安全側）
    assert target.config.read_bytes() == original
    assert (target.control / "recovery-pending.json").exists()
    monkeypatch.undo()
    with pytest.raises(ValueError, match="停止または前回"):
        recovery.repair(target, "last-good")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows固定の所有検証")
def test_repair_requires_the_owner_marker(target):
    target.owner_file.write_bytes(json_bytes({"project_root": str(target.root / "other")}))
    with pytest.raises(ValueError):
        recovery.repair(target, "last-good")
