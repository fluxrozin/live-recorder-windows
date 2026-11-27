import os
import tempfile
import time
from uuid import uuid4

from .configuration import read_toml, validate
from .files import checked_local_path, file_identity, publish_new, remove_owned, write_new
from .runtime import (
    Busy,
    Target,
    exclusive,
    is_owned_process_alive,
    json_bytes,
    read_json,
    status,
    terminate_owned_process,
)


def _is_owned_stale_endpoint(target: Target) -> bool:
    if not target.endpoint.exists():
        return True
    try:
        ep = read_json(target.endpoint)
        return ep.get("project_root") == str(target.root)
    except (OSError, ValueError):
        return False


def inspect(target: Target) -> dict:
    from .maintenance import read_maintenance_request

    reason = "ready"
    detail = ""
    safely_stopped = False
    restore_pending = False
    stale_runtime_state = False
    unresponsive_owned_process = False
    unresponsive_pid: int | None = None
    try:
        target.check_owner(allow_pending_restore=True)
        restore_pending = target.has_pending_restore()
        with exclusive(target.run_lock, create=True):
            if target.endpoint.exists() or target.stop_file.exists():
                if _is_owned_stale_endpoint(target):
                    stale_runtime_state = True
                    detail = "前回終了時の実行情報（endpoint.json / stop.json）が残存しています。残骸を整理すると再起動できます。"
                else:
                    detail = "残存実行情報の所有が一致しません。"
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
                ep = read_json(target.endpoint)
                if ep.get("project_root") == str(target.root) and ep.get("instance_id"):
                    st, _ = status(target)
                    if st.get("state") == "unknown":
                        unresponsive_owned_process = True
                        alive, pid = is_owned_process_alive(ep)
                        unresponsive_pid = pid if alive else None
                        detail = (
                            f"バックエンド（PID {unresponsive_pid}）がロックを保持したままHTTP応答していません。明示確認後に停止・整理できます。"
                            if unresponsive_pid
                            else "バックエンドがロックを保持したままHTTP応答していません。明示確認後に停止・整理を試行できます。"
                        )
                    else:
                        detail = f"バックエンドは現在 {st.get('state')} 状態です。"
            except (OSError, ValueError):
                detail = "実行中ロックが保持されていますが実行情報を読み取れません。"
    except (OSError, ValueError, RuntimeError) as exc:
        reason = type(exc).__name__
        if not detail:
            detail = str(exc)
    sources = []
    if safely_stopped and not target.recovery_marker.exists() and not restore_pending:
        for name, path in (("last-good", target.control / "last-good.toml"), ("defaults", target.root / "config.toml")):
            try:
                _, defaults = read_toml(checked_local_path(target.root / "config.toml"))
                _, values = read_toml(checked_local_path(path))
                validate(values, defaults)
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
        "maintenance_request": staged,
    }


def _cleanup_stale_files_locked(target: Target) -> list[str]:
    if target.endpoint.exists():
        ep = read_json(target.endpoint)
        if ep.get("project_root") != str(target.root):
            raise ValueError("残存実行情報の所有が一致しません")
    removed: list[str] = []
    for path in (target.stop_file, target.endpoint, target.stop_intent_file):
        if path.exists():
            path.unlink()
            removed.append(path.name)
    return removed


def clear_stale(target: Target) -> dict:
    """Clear owned stale endpoint.json / stop.json / stop-intent.json only when run_lock is free."""
    target.check_owner(allow_pending_restore=True)
    with exclusive(target.run_lock, create=True):
        removed = _cleanup_stale_files_locked(target)
    return {"state": "cleared", "project_root": str(target.root), "removed": removed}


def stop_unresponsive(target: Target, *, graceful_wait_seconds: float = 5.0) -> dict:
    """Stop an owned HTTP-unresponsive backend (graceful stop first, then verified PID termination) and clear stale files."""
    target.check_owner(allow_pending_restore=True)
    if not target.endpoint.exists():
        with exclusive(target.run_lock, create=True):
            removed = _cleanup_stale_files_locked(target)
        return {"state": "stopped", "project_root": str(target.root), "terminated_pid": None, "method": "cleared", "removed": removed}
    endpoint = read_json(target.endpoint)
    if endpoint.get("project_root") != str(target.root) or not endpoint.get("instance_id"):
        raise ValueError("実行情報の所有が一致しないため停止できません")

    # If lock is already free, simply clean up stale runtime files.
    try:
        with exclusive(target.run_lock, create=True):
            removed = _cleanup_stale_files_locked(target)
        return {"state": "stopped", "project_root": str(target.root), "terminated_pid": None, "method": "already_stopped_cleared", "removed": removed}
    except Busy:
        pass

    # 1) Try graceful stop signal first.
    instance_id = endpoint["instance_id"]
    try:
        target.stop_intent_file.unlink(missing_ok=True)
        write_new(target.stop_intent_file, json_bytes({"instance_id": instance_id, "intent": "recovery_stop"}))
    except OSError:
        pass
    try:
        write_new(target.stop_file, json_bytes({"instance_id": instance_id}))
    except FileExistsError:
        if read_json(target.stop_file) != {"instance_id": instance_id}:
            raise ValueError("既存の停止要求が対象と一致しません") from None

    deadline = time.monotonic() + max(0.5, float(graceful_wait_seconds))
    while time.monotonic() < deadline:
        try:
            with exclusive(target.run_lock, create=True):
                removed = _cleanup_stale_files_locked(target)
            return {"state": "stopped", "project_root": str(target.root), "terminated_pid": None, "method": "graceful_stop", "removed": removed}
        except Busy:
            time.sleep(0.1)

    # 2) Terminate verified owned PID if still holding the lock.
    if not terminate_owned_process(endpoint):
        raise ValueError(
            "所有プロセスIDを確認できないため強制終了できません。"
            "タスクマネージャーで対象プロセスを終了してから再試行してください"
        )

    lock_deadline = time.monotonic() + 5.0
    while time.monotonic() < lock_deadline:
        try:
            with exclusive(target.run_lock, create=True):
                removed = _cleanup_stale_files_locked(target)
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
        raw, values = read_toml(checked_local_path(candidate))
        validate(values, defaults)
        target.directories(values)
        backup = original.with_name(f"config-recovery-{uuid4().hex}.toml")
        write_new(pending, json_bytes({"project_root": str(target.root), "backup": str(backup)}))
        pending_id = file_identity(pending)
        if original.exists():
            publish_new(original, backup, expected_id=file_identity(original))
        try:
            write_new(original, raw)
            target.load()
            save_last_good(target, raw)
        except (ValueError, OSError):
            if backup.exists() and not original.exists():
                publish_new(backup, original, expected_id=file_identity(backup))
                remove_owned(pending, pending_id)
            raise
        remove_owned(pending, pending_id)
        return {"state": "repaired", "project_root": str(target.root)}
