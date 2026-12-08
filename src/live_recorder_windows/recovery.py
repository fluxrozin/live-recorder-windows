import os
import socket
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

import tomlkit

from .configuration import load_configuration, normalize_operating_config, read_toml, validate
from .files import checked_local_path, file_identity, publish_new, remove_owned, write_new
from .runtime import (
    Busy,
    Target,
    exclusive,
    is_owned_process_alive,
    is_recorded_process_gone,
    json_bytes,
    read_json,
    status,
    terminate_owned_process,
)


def _owned_endpoint(target: Target, expect_instance: str | None = None) -> tuple[dict, tuple[int, int]]:
    identity = file_identity(target.endpoint)
    endpoint = read_json(target.endpoint)
    instance = endpoint.get("instance_id")
    if (endpoint.get("project_root") != str(target.root) or not isinstance(instance, str) or not instance
            or (expect_instance is not None and instance != expect_instance)
            or identity != file_identity(target.endpoint)):
        raise ValueError("実行情報の所有または起動世代が一致しません")
    return endpoint, identity


def _check_runtime_recovery(target: Target, *, allow_restore_request: bool = False) -> None:
    target.check_owner()
    if target.recovery_marker.exists() or (target.maint_request_file.exists() and not allow_restore_request):
        raise ValueError("実行情報の復旧より先に保守・復元状態を確認してください")


def _runtime_files(target: Target, endpoint: dict):
    entries = []
    for path in (target.stop_file, target.stop_intent_file):
        if path.exists():
            identity = file_identity(path)
            if read_json(path).get("instance_id") != endpoint["instance_id"] or identity != file_identity(path):
                raise ValueError("残存する停止情報の起動世代が一致しません")
            if path == target.stop_file:
                entries.append((path, identity))
    return entries


def _abandoned_restore_request(target: Target, endpoint: dict) -> tuple[Path, tuple[int, int]] | None:
    from .maintenance import read_maintenance_request

    path = target.maint_request_file
    if not path.exists():
        return None
    identity = file_identity(path)
    request = read_maintenance_request(target)
    if (request is None or request.get("kind") != "restore" or request.get("instance_id") != endpoint["instance_id"]
            or identity != file_identity(path)):
        raise ValueError("残存する保守・復元要求の所有または起動世代が一致しません")
    if not is_recorded_process_gone(endpoint):
        raise ValueError("復元を要求したバックエンドの終了を確認できません")
    return path, identity


def _inspection_body(target: Target, *, state: str, reason: str, detail: str) -> dict:
    return {
        "state": state, "project_root": str(target.root),
        "reason": reason, "detail": detail, "writable": False, "sources": [],
        "restore_pending": False,
        "safely_stopped": False,
        "stale_runtime_state": False,
        "unresponsive_owned_process": False,
        "unresponsive_pid": None,
        "runtime_instance_id": None,
        "maintenance_request": None,
    }


def _absent_normal_area(target: Target) -> dict | None:
    """Classify a normal target that has no owner and no operating config.

    A clean absence is uninitialized and may be created by start. Any existing
    management area stays held and is not treated as a first start.
    """
    if target.dedicated or target.owner_file.exists() or target.config.exists():
        return None
    try:
        target.fresh_configuration()
    except (OSError, ValueError) as exc:
        return _inspection_body(target, state="held", reason=type(exc).__name__, detail=str(exc))
    return _inspection_body(
        target, state="inspection_only", reason="uninitialized",
        detail="管理領域がまだありません。起動すると初期化して開始します。",
    )


def inspect(target: Target) -> dict:
    from .maintenance import read_maintenance_request

    absent = _absent_normal_area(target)
    if absent is not None:
        return absent

    reason = "ready"
    detail = ""
    safely_stopped = False
    restore_pending = False
    stale_runtime_state = False
    unresponsive_owned_process = False
    unresponsive_pid: int | None = None
    runtime_instance_id: str | None = None
    try:
        target.check_owner(allow_pending_restore=True)
        restore_pending = target.has_pending_restore()
        with (exclusive(target.run_lock) if target.run_lock.exists() else nullcontext()):
            if target.endpoint.exists() or target.stop_file.exists():
                _check_runtime_recovery(target, allow_restore_request=True)
                ep, _ = _owned_endpoint(target)
                _runtime_files(target, ep)
                abandoned_request = _abandoned_restore_request(target, ep)
                runtime_instance_id = ep["instance_id"]
                stale_runtime_state = True
                detail = (
                    "前回のバックエンドが残した実行情報と未実行のDB復元要求を整理すると、再起動できます。"
                    if abandoned_request else
                    "確認済みの前回実行情報が残存しています。整理すると再起動できます。"
                )
                raise ValueError("停止未確認")
            safely_stopped = True
            if restore_pending:
                detail = "未完了の復元記録があります。差戻しまたは確認が必要です。"
                raise ValueError("未完了の復元記録があります")
            target.load()
    except Busy:
        reason = "Busy"
        if target.endpoint.exists():
            try:
                _check_runtime_recovery(target)
                ep, _ = _owned_endpoint(target)
                st, _ = status(target)
                if st.get("state") == "unknown":
                    _runtime_files(target, ep)
                    alive, pid = is_owned_process_alive(ep)
                    if alive:
                        runtime_instance_id = ep["instance_id"]
                        unresponsive_owned_process = True
                        unresponsive_pid = pid
                        detail = f"バックエンド（PID {pid}）がロックを保持したままHTTP応答していません。明示確認後に停止できます。"
                    else:
                        detail = "応答していないバックエンドのPIDと作成時刻を確認できません。"
                else:
                    detail = f"バックエンドは現在 {st.get('state')} 状態です。"
            except (OSError, ValueError, RuntimeError) as exc:
                detail = str(exc)
    except (OSError, ValueError, RuntimeError) as exc:
        reason = type(exc).__name__
        if not detail:
            detail = str(exc)
    if safely_stopped and reason == "ready":
        port = None
        try:
            _, loaded = target.load()
            port = int(loaded["server"]["web_port"])
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", port))
        except OSError as exc:
            in_use = getattr(exc, "winerror", None) == 10048 or exc.errno in {98, 48}
            if in_use and port is not None:
                reason = "port_in_use"
                detail = f"固定Webポート {port} は他のプロセスが使用中です。ポート・パス設定を変更してください。"
        except (ValueError, KeyError, TypeError):
            pass
    sources = []
    if safely_stopped and not target.recovery_marker.exists() and not restore_pending:
        for name, path in (("last-good", target.control / "last-good.toml"), ("defaults", target.root / "config.toml")):
            try:
                _, values = load_configuration(target.root / "config.toml", path)
                target.directories(values)
            except (OSError, ValueError):
                continue
            sources.append(name)
    staged = read_maintenance_request(target)
    return {
        "state": "inspection_only" if reason == "ready" else "held", "project_root": str(target.root),
        "reason": reason, "detail": detail, "writable": bool(sources), "sources": sources,
        "restore_pending": restore_pending,
        "safely_stopped": safely_stopped,
        "stale_runtime_state": stale_runtime_state,
        "unresponsive_owned_process": unresponsive_owned_process,
        "unresponsive_pid": unresponsive_pid,
        "runtime_instance_id": runtime_instance_id,
        "maintenance_request": staged,
    }


def _cleanup_stale_files_locked(
    target: Target, snapshot: tuple[dict, tuple[int, int]], *, allow_restore_request: bool = False,
) -> list[str]:
    _check_runtime_recovery(target, allow_restore_request=allow_restore_request)
    endpoint, identity = snapshot
    endpoint_exists = target.endpoint.exists()
    if allow_restore_request and not endpoint_exists:
        raise ValueError("確認後に実行情報が変更されました")
    if endpoint_exists and _owned_endpoint(target, endpoint["instance_id"]) != snapshot:
        raise ValueError("確認後に実行情報が変更されました")
    if endpoint_exists and is_owned_process_alive(endpoint)[0]:
        raise ValueError("対象プロセスの終了を確認できません")
    entries = _runtime_files(target, endpoint)
    if endpoint_exists:
        if allow_restore_request and (request := _abandoned_restore_request(target, endpoint)) is not None:
            entries.append(request)
        # Keep the generation available until all its other files have been removed.
        entries.append((target.endpoint, identity))
    for path, identity in entries:
        remove_owned(path, identity)
    return [path.name for path, _ in entries]


def clear_stale(target: Target, *, expect_instance: str | None = None) -> dict:
    """Clear owned stale runtime files and a confirmed instance's unexecuted restore request."""
    target.check_owner()
    allow_restore_request = expect_instance is not None
    with exclusive(target.run_lock, create=True):
        if not target.endpoint.exists() and not target.stop_file.exists() and expect_instance is None:
            _check_runtime_recovery(target)
            removed = []
        else:
            snapshot = _owned_endpoint(target, expect_instance)
            removed = _cleanup_stale_files_locked(target, snapshot, allow_restore_request=allow_restore_request)
    return {"state": "cleared", "project_root": str(target.root), "removed": removed}


def stop_unresponsive(target: Target, *, expect_instance: str | None = None) -> dict:
    """Stop an owned HTTP-unresponsive backend (graceful stop first, then verified PID termination) and clear stale files."""
    _check_runtime_recovery(target)
    snapshot = _owned_endpoint(target, expect_instance)
    endpoint, _ = snapshot

    # If lock is already free, simply clean up stale runtime files.
    try:
        with exclusive(target.run_lock, create=True):
            removed = _cleanup_stale_files_locked(target, snapshot)
        return {"state": "stopped", "project_root": str(target.root), "terminated_pid": None, "method": "already_stopped_cleared", "removed": removed}
    except Busy:
        pass

    instance_id = endpoint["instance_id"]
    def still_unresponsive() -> bool:
        _check_runtime_recovery(target)
        if _owned_endpoint(target, instance_id) != snapshot or status(target)[0]["state"] != "unknown":
            return False
        return _owned_endpoint(target, instance_id) == snapshot

    if not still_unresponsive() or not is_owned_process_alive(endpoint)[0]:
        raise ValueError("応答していない所有プロセスと起動世代を確認できません")
    _runtime_files(target, endpoint)
    runtime = endpoint.get("settings", {}).get("runtime", {})
    graceful_wait = runtime.get("shutdown_timeout_seconds", 5)
    if type(graceful_wait) is not int or not 5 <= graceful_wait <= 600:
        raise ValueError("対象プロセスの停止期限を確認できません")
    for path, fields in (
        (target.stop_intent_file, {"intent": "recovery_stop"}),
        (target.stop_file, {}),
    ):
        try:
            write_new(path, json_bytes({"instance_id": instance_id, **fields}))
        except FileExistsError:
            if read_json(path).get("instance_id") != instance_id:
                raise ValueError("既存の停止要求が対象と一致しません") from None

    deadline = time.monotonic() + graceful_wait
    while time.monotonic() < deadline:
        try:
            with exclusive(target.run_lock, create=True):
                removed = _cleanup_stale_files_locked(target, snapshot)
            return {"state": "stopped", "project_root": str(target.root), "terminated_pid": None, "method": "graceful_stop", "removed": removed}
        except Busy:
            time.sleep(0.1)

    if not terminate_owned_process(endpoint, confirm_current=still_unresponsive):
        raise ValueError("同じ起動世代の無応答とプロセスの終了を確認できません。対象の状態を再確認してください")

    lock_deadline = time.monotonic() + 5.0
    while time.monotonic() < lock_deadline:
        try:
            with exclusive(target.run_lock, create=True):
                removed = _cleanup_stale_files_locked(target, snapshot)
            return {
                "state": "stopped",
                "project_root": str(target.root),
                "terminated_pid": endpoint.get("pid"),
                "method": "terminated_owned_process",
                "removed": removed,
            }
        except Busy:
            time.sleep(0.1)
    raise TimeoutError("所有プロセスの終了後もロック解放を確認できませんでした")


def save_last_good(target: Target, raw: bytes) -> None:
    path = checked_local_path(target.control / "last-good.toml")
    if path.exists() and path.read_bytes() == raw:
        return
    if path.exists():
        file_identity(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".configuration-", delete=False) as stream:
        temporary = checked_local_path(path.parent / os.path.basename(stream.name))
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        # This fixed application-owned snapshot is serialized by the runtime lock.
        os.replace(temporary, path)
    except OSError:
        remove_owned(temporary, file_identity(temporary))
        raise


def repair(target: Target, source: str) -> dict:
    target.check_owner()
    with exclusive(target.run_lock, create=True):
        pending = target.control / "recovery-pending.json"
        if target.endpoint.exists() or target.stop_file.exists() or pending.exists():
            raise ValueError("停止または前回の設定復旧結果を確認できません")
        original = checked_local_path(target.config)
        distribution = checked_local_path(target.root / "config.toml")
        _, defaults = read_toml(distribution)
        candidate = target.control / "last-good.toml" if source == "last-good" else distribution
        raw = checked_local_path(candidate).read_bytes()
        document = tomlkit.parse(raw.decode("utf-8"))
        if source == "last-good":
            normalize_operating_config(document, defaults)
        values = document.unwrap()
        validate(values, defaults)
        target.directories(values)
        content = tomlkit.dumps(document).encode("utf-8")
        backup = original.with_name(f"config-recovery-{uuid4().hex}.toml")
        write_new(pending, json_bytes({"project_root": str(target.root), "backup": str(backup)}))
        pending_id = file_identity(pending)
        if original.exists():
            publish_new(original, backup, expected_id=file_identity(original))
        try:
            write_new(original, content)
            target.load()
            save_last_good(target, content)
        except (ValueError, OSError):
            if backup.exists() and not original.exists():
                publish_new(backup, original, expected_id=file_identity(backup))
                remove_owned(pending, pending_id)
            raise
        remove_owned(pending, pending_id)
        return {"state": "repaired", "project_root": str(target.root)}
