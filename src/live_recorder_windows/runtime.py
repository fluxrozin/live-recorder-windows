import ctypes
import hashlib
import json
import msvcrt
import os
import socket
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from .configuration import configured_path, load_configuration, read_toml, validate
from .files import checked_local_path, overlaps, require_ntfs, write_new

STARTUP_GRACE_SECONDS = 15.0
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


def process_creation_time(pid: int) -> int | None:
    """Return Windows FILETIME creation timestamp for a live PID, or None if unavailable."""
    if sys.platform != "win32" or not isinstance(pid, int) or pid <= 0:
        return None
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid))
    if not handle:
        return None
    try:
        return _live_process_creation_time(kernel32, handle)
    finally:
        kernel32.CloseHandle(handle)


def _live_process_creation_time(kernel32, handle) -> int | None:
    exit_code = ctypes.c_uint32(0)
    if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value != STILL_ACTIVE:
        return None
    created, exited, kernel, user = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
    if not kernel32.GetProcessTimes(
        handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user),
    ):
        return None
    return (created.dwHighDateTime << 32) | created.dwLowDateTime


def is_owned_process_alive(endpoint: dict) -> tuple[bool, int | None]:
    """Verify whether the PID recorded in endpoint.json is still alive and matches its creation time."""
    pid = endpoint.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False, None
    actual = process_creation_time(pid)
    if actual is None:
        return False, None
    expected = endpoint.get("pid_created_at")
    if type(expected) is not int or actual != expected:
        return False, None
    return True, pid


def is_recorded_process_gone(endpoint: dict) -> bool:
    """Confirm the recorded Windows process has exited, including when its PID was reused."""
    pid, expected = endpoint.get("pid"), endpoint.get("pid_created_at")
    if sys.platform != "win32" or type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
        return False
    if type(expected) is not int or expected <= 0:
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid))
    if not handle:
        return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER: no process with this PID
    try:
        result = kernel32.WaitForSingleObject(handle, 0)
        if result == 0:  # WAIT_OBJECT_0: the process terminated
            return True
        if result != 258:  # WAIT_TIMEOUT: the process is still running
            return False
        actual = _live_process_creation_time(kernel32, handle)
        return actual is not None and actual != expected
    finally:
        kernel32.CloseHandle(handle)


def terminate_owned_process(endpoint: dict, *, confirm_current, wait_ms: int = 5000) -> bool:
    """Terminate an owned backend process after verifying PID and creation time."""
    pid, created = endpoint.get("pid"), endpoint.get("pid_created_at")
    if sys.platform != "win32" or type(pid) is not int or pid <= 0 or type(created) is not int or created <= 0:
        return False
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = ctypes.c_void_p
    rights = PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE | SYNCHRONIZE
    handle = ctypes.c_void_p(kernel32.OpenProcess(rights, False, pid))
    if not handle:
        return False
    try:
        if _live_process_creation_time(kernel32, handle) != created or not confirm_current():
            return False
        return bool(kernel32.TerminateProcess(handle, 1)) and kernel32.WaitForSingleObject(handle, wait_ms) == 0
    finally:
        kernel32.CloseHandle(handle)


class Busy(RuntimeError):
    pass


def read_json(path: Path) -> dict:
    value = json.loads(checked_local_path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("不正な実行時情報です")
    return value


def json_bytes(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


@contextmanager
def exclusive(path: Path, *, create: bool = False):
    path = checked_local_path(path)
    with path.open("a+b" if create else "r+b") as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise Busy("対象を排他できません") from exc
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def checked_directories(paths: tuple[Path, ...]) -> tuple[Path, ...]:
    resolved = tuple(checked_local_path(path) for path in paths)
    for index, path in enumerate(resolved):
        if any(overlaps(path, other) for other in resolved[index + 1:]):
            raise ValueError("管理領域のパスが重複しています")
    return resolved


RESTORE_MARKER = "restore-pending.json"
LEGACY_RESTORE_MARKER = "restore.json"
RECOVERY_MARKER = "recovery-pending.json"
STOP_INTENT = "stop-intent.json"
MAINT_REQUEST = "maintenance-request.json"


@dataclass(frozen=True)
class Target:
    root: Path
    config: Path
    control: Path
    dedicated: bool

    @classmethod
    def resolve(cls, root: Path):
        root = checked_local_path(root)
        if not root.is_dir() or not (root / "config.toml").is_file():
            raise ValueError("対象プロジェクトの配布TOMLが見つかりません")
        dedicated = root / ".local-checks"
        marker = dedicated / "dedicated.json"
        if marker.exists() or (dedicated / "config.toml").exists():
            if read_json(marker) != {"project_root": str(root)}:
                raise ValueError("専用対象の所有記録が一致しません")
            return cls(root, dedicated / "config.toml", dedicated, True)
        if ".local-checks" in (part.casefold() for part in root.parts):
            raise ValueError("専用対象には準備済みの所有記録が必要です")
        local = checked_local_path(configured_path(os.environ["LOCALAPPDATA"]))
        app = local / "live-recorder-windows"
        return cls(root, app / "config.toml", integrate_shared_control(local), False)

    @property
    def owner_file(self):
        return self.control / "owner.json"

    @property
    def run_lock(self):
        return self.control / "runtime.lock"

    @property
    def endpoint(self):
        return self.control / "endpoint.json"

    @property
    def stop_file(self):
        return self.control / "stop.json"

    @property
    def stop_intent_file(self):
        return self.control / STOP_INTENT

    @property
    def restore_marker(self):
        return self.control / RESTORE_MARKER

    @property
    def recovery_marker(self):
        return self.control / RECOVERY_MARKER

    @property
    def maint_request_file(self):
        return self.control / MAINT_REQUEST

    def has_pending_restore(self) -> bool:
        return self.restore_marker.exists() or (self.control / LEGACY_RESTORE_MARKER).exists()

    def check_owner(self, *, allow_pending_restore: bool = False):
        if read_json(self.owner_file) != {"project_root": str(self.root)}:
            raise ValueError("管理領域の所有が一致しません")
        if not allow_pending_restore and self.has_pending_restore():
            raise ValueError("未完了の復元記録があります")

    def load(self):
        return load_configuration(self.root / "config.toml", self.config)

    def directories(self, settings: dict) -> tuple[Path, Path, Path]:
        paths = settings["paths"]
        data, state, control = checked_directories((
            configured_path(paths["data_dir"]), configured_path(paths["state_dir"]), self.control,
        ))
        recording = configured_path(paths["recording_root"])
        if self.dedicated:
            if not all(self.root in path.parents for path in (data, state)):
                raise ValueError("専用対象のデータ・状態は専用プロジェクトルート内に限定します")
        else:
            if any(overlaps(self.root, path) for path in (data, state, control)):
                raise ValueError("通常運用の管理領域とプロジェクトが重複しています")
        for path in (data, state, control):
            require_ntfs(path)
        return data, state, recording

    def initialize(self):
        if self.dedicated or self.owner_file.exists() or self.config.exists():
            self.check_owner()
            return
        raw = self.fresh_configuration()
        self.config.parent.mkdir()
        self.control.mkdir()
        write_new(self.owner_file, json_bytes({"project_root": str(self.root)}))
        write_new(self.config, raw)

    def fresh_configuration(self) -> bytes:
        if self.root != Path(__file__).resolve().parents[2]:
            raise ValueError("配布プロジェクトと通常対象が一致しません")
        if self.control.exists() or self.config.parent.exists():
            raise ValueError("所有不明の既存管理領域があります")
        raw, defaults = read_toml(checked_local_path(self.root / "config.toml"))
        validate(defaults, defaults)
        data, state, _ = self.directories(defaults)
        if data.exists() or state.exists():
            raise ValueError("新規対象に既存データがあります")
        return raw

    def media_ready(self, settings: dict, recording: Path) -> bool:
        paths = settings["paths"]
        try:
            recording = checked_local_path(recording)
            if not recording.is_dir() or (self.dedicated and self.root not in recording.parents):
                return False
            require_ntfs(recording)
            protected = [self.control, configured_path(paths["data_dir"]), configured_path(paths["state_dir"])]
            if not self.dedicated:
                protected.extend((self.root, self.config.parent))
            return not any(overlaps(recording, checked_local_path(path)) for path in protected)
        except (OSError, ValueError):
            return False


def integrate_shared_control(local: Path) -> Path:
    """Move a legacy sibling shared directory into the single app directory once."""
    local = checked_local_path(local)
    app = local / "live-recorder-windows"
    control = app / "control"
    legacy = local / "live-recorder-windows-shared"
    if not legacy.exists():
        return control
    legacy = checked_local_path(legacy)
    if not legacy.is_dir():
        raise ValueError("旧い共有領域の実体を確認できません")
    legacy_entries = list(legacy.iterdir())
    if control.exists():
        control = checked_local_path(control)
        if not control.is_dir():
            raise ValueError("統合先の実体を確認できません")
        if legacy_entries and any(control.iterdir()):
            raise ValueError("旧い共有領域と統合先が両方あるため起動を保留します")
        for entry in legacy_entries:
            entry.rename(control / entry.name)
        legacy.rmdir()
        return control
    app.mkdir(exist_ok=True)
    try:
        legacy.rename(control)
    except OSError:
        # The running instance still has this directory open. Keep using it so stop and status work.
        return legacy
    return checked_local_path(control)


def prepare_dedicated(source: Path, root: Path, port: int) -> None:
    import tomlkit

    source = checked_local_path(source)
    root = checked_local_path(root)
    raw, defaults = read_toml(source / "config.toml")
    settings = tomlkit.parse(raw.decode("utf-8"))
    for key, directory in (("data_dir", "data"), ("state_dir", "state"), ("recording_root", "recordings")):
        settings["paths"][key] = str(root / directory)
    settings["paths"]["backup_dir"] = str(root / "data" / "backups")
    settings["server"]["web_port"] = port
    settings["runtime"]["disable_scheduler"] = True
    validate(settings.unwrap(), defaults)
    root.mkdir()
    control = root / ".local-checks"
    control.mkdir()
    (root / "recordings").mkdir()
    write_new(root / "config.toml", raw)
    write_new(control / "config.toml", tomlkit.dumps(settings).encode("utf-8"))
    write_new(control / "owner.json", json_bytes({"project_root": str(root)}))
    write_new(control / "dedicated.json", json_bytes({"project_root": str(root)}))


def _read_maint_kind(target: Target) -> str | None:
    if not target.maint_request_file.is_file():
        return None
    try:
        req = read_json(target.maint_request_file)
        if req.get("project_root") == str(target.root) and req.get("kind") in {"restore", "restart"}:
            return req["kind"]
    except (OSError, ValueError):
        return None
    return None


def status(target: Target) -> tuple[dict, dict | None]:
    body = {
        "state": "unknown",
        "instance_id": None,
        "url": None,
        "recording_count": None,
        "recording_state": "unknown",
        "restart_allowed": False,
        "maintenance_pending": False,
        "maintenance_kind": None,
    }
    try:
        target.check_owner(allow_pending_restore=True)
    except FileNotFoundError:
        if not target.config.exists() and not target.owner_file.exists():
            body.update(state="stopped", recording_count=0, recording_state="inactive")
        return body, None
    except ValueError:
        body["state"] = "conflict"
        return body, None

    maint_kind = _read_maint_kind(target)
    body["maintenance_pending"] = maint_kind is not None
    body["maintenance_kind"] = maint_kind
    if target.has_pending_restore() or target.recovery_marker.exists():
        return body, None

    if not target.run_lock.exists():
        if not target.endpoint.exists() and not target.stop_file.exists():
            body.update(state="stopped", recording_count=0, recording_state="inactive")
        return body, None
    try:
        with exclusive(target.run_lock):
            if not target.endpoint.exists() and not target.stop_file.exists():
                body.update(state="stopped", recording_count=0, recording_state="inactive")
                return body, None
            # Lock is free while endpoint.json remains -> evaluate whether an owned crash is eligible for finite restart.
            if target.endpoint.exists() and not maint_kind:
                try:
                    stale = read_json(target.endpoint)
                    stale_id = stale.get("instance_id")
                    if stale.get("project_root") == str(target.root) and stale_id:
                        intentional = False
                        if target.stop_intent_file.is_file():
                            intent = read_json(target.stop_intent_file)
                            intentional = intent.get("instance_id") == stale_id
                        if not intentional and not target.stop_file.exists():
                            body["restart_allowed"] = True
                except (OSError, ValueError):
                    pass
            return body, None
    except Busy:
        pass
    try:
        endpoint = read_json(target.endpoint)
        if endpoint["project_root"] != str(target.root):
            body["state"] = "conflict"
            return body, None
        port = endpoint["settings"]["server"]["web_port"]
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("invalid port")
        url = f"http://127.0.0.1:{port}"
        with httpx.Client(trust_env=False, timeout=endpoint["settings"]["tray"]["advanced"]["health_timeout_seconds"]) as client:
            health = client.get(url + "/api/v1/health").json()
        if health["instance_id"] != endpoint["instance_id"] or health["project_root"] != str(target.root):
            body["state"] = "conflict"
            return body, None
    except FileNotFoundError:
        body["state"] = "starting"
        return body, None
    except (httpx.HTTPError, OSError, KeyError, ValueError, TypeError):
        try:
            started_raw = endpoint.get("started_at")
            if isinstance(started_raw, str):
                started_dt = datetime.fromisoformat(started_raw)
                if started_dt.tzinfo is None:
                    started_dt = started_dt.replace(tzinfo=UTC)
                age = (datetime.now(UTC) - started_dt).total_seconds()
                if -5.0 <= age <= STARTUP_GRACE_SECONDS:
                    body["state"] = "starting"
            if body["state"] == "unknown" and _within_graceful_stop_window(target, endpoint):
                body["state"] = "stopping"
        except (NameError, ValueError, TypeError):
            pass
        return body, None
    count = health["recording_count"]
    body.update(
        state="stopping" if health["stopping"] else "running",
        instance_id=endpoint["instance_id"], url=url, recording_count=count,
        recording_state="unknown" if count is None else ("active" if count else "inactive"),
    )
    return body, endpoint


def _within_graceful_stop_window(target: Target, endpoint: dict) -> bool:
    """Return True while an owned backend is closing HTTP within its graceful stop budget."""
    instance_id = endpoint.get("instance_id")
    if not isinstance(instance_id, str) or not instance_id:
        return False
    if not target.stop_file.is_file() or not target.stop_intent_file.is_file():
        return False
    try:
        stop_body = read_json(target.stop_file)
        intent_body = read_json(target.stop_intent_file)
        if stop_body.get("instance_id") != instance_id or intent_body.get("instance_id") != instance_id:
            return False
        if intent_body.get("intent") not in {"manual_stop", _SESSION_STOP_INTENT}:
            return False
        budget = endpoint.get("settings", {}).get("runtime", {}).get("shutdown_timeout_seconds", 30)
        if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not 1 <= float(budget) <= 600:
            return False
        stop_age = time.time() - target.stop_file.stat().st_mtime
        return -5.0 <= stop_age <= float(budget)
    except (OSError, ValueError, TypeError):
        return False


def _read_owned_busy_endpoint(target: Target) -> dict | None:
    """Return owned endpoint.json when run_lock is currently held but HTTP health is unavailable."""
    if not target.run_lock.exists() or not target.endpoint.exists():
        return None
    try:
        with exclusive(target.run_lock):
            return None
    except Busy:
        pass
    try:
        endpoint = read_json(target.endpoint)
    except (OSError, ValueError):
        return None
    if endpoint.get("project_root") != str(target.root) or not endpoint.get("instance_id"):
        return None
    return endpoint


def _adopt_legacy_after_stop(target: Target) -> None:
    if target.dedicated or target.control.name.casefold() != "live-recorder-windows-shared":
        return
    try:
        integrate_shared_control(target.control.parent)
    except (OSError, ValueError):
        return


def _request_stop(target: Target, instance_id: str, *, intent: str = "manual_stop") -> None:
    request = {"instance_id": instance_id}
    if target.stop_file.exists():
        if read_json(target.stop_file) != request:
            raise ValueError("既存の停止要求が対象と一致しません")
        return
    try:
        target.stop_intent_file.unlink(missing_ok=True)
        write_new(target.stop_intent_file, json_bytes({**request, "intent": intent}))
    except OSError:
        pass
    try:
        write_new(target.stop_file, json_bytes(request))
    except FileExistsError:
        if read_json(target.stop_file) != request:
            raise ValueError("既存の停止要求が対象と一致しません") from None


def request_session_stop(target: Target, instance_id: str) -> dict:
    target.check_owner(allow_pending_restore=True)
    endpoint = _read_owned_busy_endpoint(target)
    if (
        not instance_id or endpoint is None or endpoint["instance_id"] != instance_id
        or not is_owned_process_alive(endpoint)[0] or read_json(target.endpoint) != endpoint
    ):
        raise ValueError("セッション終了時の停止対象を確認できません")
    _request_stop(target, instance_id, intent="session_stop")
    return {"state": "stop_requested", "instance_id": instance_id}


_HELD_STOP_INTENTS = {"manual_stop", "recovery_stop"}
_SESSION_STOP_INTENT = "session_stop"


def _optional_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    body = read_json(path)
    if not isinstance(body, dict):
        raise ValueError("実行情報を読めません")
    return body


def _same_instance(body: dict | None, instance_id: str | None) -> bool:
    if body is None:
        return True
    found = body.get("instance_id")
    if not isinstance(found, str) or not found:
        return False
    return instance_id is None or found == instance_id


def _release_dead_runtime_locked(target: Target) -> dict:
    """Drop dead session/crash runtime files. Caller holds the run lock.

    A completed stop leaves only stop-intent.json. That does not block an
    explicit start. Automatic restart still treats manual_stop and
    recovery_stop as intentional. Endpoint or stop.json left with those
    intents stays until limited recovery.
    """
    try:
        endpoint = _optional_json(target.endpoint)
        stop = _optional_json(target.stop_file)
        intent = _optional_json(target.stop_intent_file)
    except (OSError, ValueError):
        return {"state": "held", "reason": "unreadable", "removed": []}
    if endpoint is None and stop is None and intent is None:
        return {"state": "absent", "reason": "absent", "removed": []}
    if target.has_pending_restore() or target.recovery_marker.exists() or target.maint_request_file.exists():
        return {"state": "held", "reason": "maintenance", "removed": []}

    instance_id = None
    if endpoint is not None:
        if endpoint.get("project_root") != str(target.root) or not isinstance(endpoint.get("instance_id"), str) or not endpoint["instance_id"]:
            return {"state": "held", "reason": "ownership", "removed": []}
        if is_owned_process_alive(endpoint)[0]:
            return {"state": "held", "reason": "alive", "removed": []}
        instance_id = endpoint["instance_id"]
    if not _same_instance(stop, instance_id) or not _same_instance(intent, instance_id):
        return {"state": "held", "reason": "ownership", "removed": []}

    intent_name = intent.get("intent") if intent else None
    if endpoint is None and stop is None and intent is not None:
        if intent_name == _SESSION_STOP_INTENT:
            target.stop_intent_file.unlink()
            return {"state": "cleared", "reason": "dead_runtime", "removed": [target.stop_intent_file.name]}
        return {"state": "held", "reason": "stop_intent_only", "removed": []}
    if intent is not None and intent_name in _HELD_STOP_INTENTS:
        return {"state": "held", "reason": "stop_intent", "removed": []}
    if stop is not None and intent_name != _SESSION_STOP_INTENT:
        return {"state": "held", "reason": "stop_request", "removed": []}
    if intent is not None and intent_name != _SESSION_STOP_INTENT:
        return {"state": "held", "reason": "stop_intent", "removed": []}
    if endpoint is None and intent_name != _SESSION_STOP_INTENT:
        return {"state": "absent", "reason": "absent", "removed": []}

    removed = []
    for path in (target.endpoint, target.stop_file, target.stop_intent_file):
        if path.exists():
            path.unlink()
            removed.append(path.name)
    return {"state": "cleared", "reason": "dead_runtime", "removed": removed}


def release_dead_runtime(target: Target) -> dict:
    """Release dead session/crash runtime files when the run lock is free."""
    target.check_owner(allow_pending_restore=True)
    if (
        not target.run_lock.exists() and not target.endpoint.exists()
        and not target.stop_file.exists() and not target.stop_intent_file.exists()
    ):
        return {"state": "absent", "reason": "absent", "removed": []}
    with exclusive(target.run_lock, create=True):
        return _release_dead_runtime_locked(target)


def stop(target: Target) -> dict:
    body, endpoint = status(target)
    if body["state"] == "stopped":
        _adopt_legacy_after_stop(target)
        return body
    if endpoint is None:
        endpoint = _read_owned_busy_endpoint(target)
    if endpoint is None:
        raise ValueError("停止対象の所有と稼働状態を確認できません")
    _request_stop(target, endpoint["instance_id"])
    settings = endpoint["settings"]
    duration = settings["runtime"]["shutdown_timeout_seconds"] + settings["tray"]["advanced"]["shutdown_reply_grace_seconds"]
    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        stopped, current = status(target)
        if stopped["state"] == "stopped":
            # ロック解放・制御ファイル削除後も、別プロセスのバックエンドが終了処理中の可能性があるため実終了を確認する。
            if endpoint.get("pid") != os.getpid() and is_owned_process_alive(endpoint)[0]:
                time.sleep(0.1)
                continue
            _adopt_legacy_after_stop(target)
            return stopped
        if current and current["instance_id"] != endpoint["instance_id"]:
            break
        time.sleep(0.1)
    raise TimeoutError("所有対象の停止完了を確認できません")


def bound_socket(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", port))
        return sock
    except OSError:
        sock.close()
        raise


def effective_config(target: Target) -> dict:
    if not target.dedicated and not target.config.exists() and not target.owner_file.exists():
        target.fresh_configuration()
        return {
            "state": "uninitialized", "project_root": str(target.root), "instance_id": None,
            "revision": None, "saved": None, "effective": None, "pending_restart": None,
        }
    raw, saved = target.load()
    current, endpoint = status(target)
    effective = endpoint["settings"] if endpoint else (saved if current["state"] == "stopped" else None)
    return {
        "state": current["state"], "project_root": str(target.root), "instance_id": current["instance_id"],
        "revision": hashlib.sha256(raw).hexdigest(), "saved": saved, "effective": effective,
        "pending_restart": None if effective is None else _differences(saved, effective),
    }


def _differences(saved: dict, effective: dict, prefix: str = "") -> list[str]:
    changed = []
    for key, value in saved.items():
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            changed.extend(_differences(value, effective[key], name))
        elif value != effective[key]:
            changed.append(name)
    return changed
