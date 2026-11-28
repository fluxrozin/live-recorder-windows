import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

import tomlkit

from . import settings_meta as meta
from .configuration import normalize_operating_config, read_toml, validate
from .runtime import Target, effective_config, exclusive, request_session_stop, status, stop


def _write(value, as_json):
    if as_json:
        sys.stdout.reconfigure(encoding="utf-8")
        print(json.dumps(value, ensure_ascii=False))
    else:
        print(value["state"] if isinstance(value, dict) and "state" in value else value)


def _flatten_keys(data: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in data.items():
        full = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(_flatten_keys(v, full))
        else:
            out[full] = v
    return out


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    parser = argparse.ArgumentParser(prog="live-recorder")
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[2])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("start", "status", "stop", "restart", "url"):
        command = commands.add_parser(name)
        if name == "status":
            command.add_argument("--json", action="store_true")
        elif name == "start":
            command.add_argument("--auto-restart", action="store_true")
        elif name == "stop":
            command.add_argument("--request-session-stop", metavar="INSTANCE_ID", help=argparse.SUPPRESS)
    diag = commands.add_parser("diagnose")
    diag.add_argument("--json", action="store_true", required=True)
    backup_cmd = commands.add_parser("backup")
    backup_cmd.add_argument("destination", type=Path)

    config = commands.add_parser("config").add_subparsers(dest="action", required=True)
    config.add_parser("validate")
    config.add_parser("list")
    cget = config.add_parser("get")
    cget.add_argument("key")
    cset = config.add_parser("set")
    cset.add_argument("key")
    cset.add_argument("value")
    cset.add_argument("--confirm", action="store_true")
    show = config.add_parser("show")
    show.add_argument("--effective", action="store_true", required=True)
    show.add_argument("--json", action="store_true")

    recovery = commands.add_parser("recovery").add_subparsers(dest="action", required=True)
    inspect = recovery.add_parser("inspect")
    inspect.add_argument("--json", action="store_true")
    repair = recovery.add_parser("repair")
    repair.add_argument("--source", choices=("last-good", "defaults"), required=True)
    repair.add_argument("--confirm", action="store_true", required=True)
    rollback = recovery.add_parser("rollback")
    rollback.add_argument("--confirm", action="store_true", required=True)
    restore = recovery.add_parser("restore")
    restore.add_argument("candidate", type=Path)
    restore.add_argument("--confirm", action="store_true", required=True)
    clear_stale_cmd = recovery.add_parser("clear-stale")
    clear_stale_cmd.add_argument("--confirm", action="store_true", required=True)
    clear_stale_cmd.add_argument("--expect-instance")
    stop_unresp_cmd = recovery.add_parser("stop-unresponsive")
    stop_unresp_cmd.add_argument("--confirm", action="store_true", required=True)
    stop_unresp_cmd.add_argument("--expect-instance")

    args = parser.parse_args(argv)
    try:
        target = Target.resolve(args.project_root)
        if args.command == "start":
            from .server import start

            start(target, auto_restart=args.auto_restart)
        elif args.command == "restart":
            from .server import start

            st, _ = status(target)
            if st["state"] == "running":
                stop_res = stop(target)
                if stop_res.get("state") != "stopped":
                    print("安全停止を確認できないため再起動を中止しました", file=sys.stderr)
                    return 1
            elif st["state"] not in {"stopped", "uninitialized"}:
                print(f"再起動できない状態です: {st['state']}", file=sys.stderr)
                return 1
            start(target)
        elif args.command == "status":
            state, _ = status(target)
            _write(state, args.json)
            return int(state["state"] in {"unknown", "conflict"})
        elif args.command == "stop":
            result = request_session_stop(target, args.request_session_stop) if args.request_session_stop is not None else stop(target)
            _write(result, False)
        elif args.command == "url":
            state, _ = status(target)
            if not state["url"]:
                return 1
            print(state["url"])
        elif args.command == "diagnose":
            from .maintenance import diagnose

            payload, code = diagnose(target)
            _write(payload, True)
            return code
        elif args.command == "backup":
            from .maintenance import backup_database

            target.check_owner()
            _, settings = target.load()
            data_dir, _, _ = target.directories(settings)
            result = backup_database(data_dir / "live-recorder.sqlite3", args.destination)
            _write(result, True)
        elif args.command == "config":
            if args.action == "validate":
                target.load()
            elif args.action == "list":
                _, values = target.load()
                _write(_flatten_keys(values), True)
            elif args.action == "get":
                _, values = target.load()
                _write({args.key: meta.lookup(values, args.key)}, True)
            elif args.action == "set":
                from .maintenance import is_retention_expansion, record_retention_approval

                target.check_owner()
                st, _ = status(target)
                if st["state"] != "stopped":
                    raise ValueError("設定変更はバックエンド停止中のみ実行できます")
                with exclusive(target.run_lock, create=True):
                    target.check_owner()
                    if target.endpoint.exists() or target.stop_file.exists() or target.recovery_marker.exists():
                        raise ValueError("対象の停止または復旧状態を確認できません")
                    raw = target.config.read_bytes()
                    doc = tomlkit.parse(raw.decode("utf-8"))
                    defaults = read_toml(target.root / "config.toml")[1]
                    normalize_operating_config(doc, defaults)
                    before = doc.unwrap()
                    validate(before, defaults)
                    cur = meta.lookup(before, args.key)
                    if isinstance(cur, bool):
                        parsed = args.value.lower() == "true" if args.value.lower() in {"true", "false"} else None
                        if parsed is None:
                            raise ValueError("true または false を指定してください")
                    elif isinstance(cur, int) and not args.key.endswith(("_monitor_rate", "_gib")):
                        parsed = int(args.value)
                    elif isinstance(cur, (int, float)):
                        parsed = float(args.value)
                    else:
                        parsed = args.value
                    meta.assign(doc, args.key, parsed)
                    after = doc.unwrap()
                    validate(after, defaults)
                    target.directories(after)
                    expanding = is_retention_expansion(
                        before["storage"]["auto_delete_enabled"], before["storage"]["archive_retention_days"],
                        after["storage"]["auto_delete_enabled"], after["storage"]["archive_retention_days"],
                        old_max=before["storage"]["max_recording_gib"], new_max=after["storage"]["max_recording_gib"],
                        old_min=before["storage"]["min_free_gib"], new_min=after["storage"]["min_free_gib"],
                    )
                    if expanding and not args.confirm:
                        raise ValueError("自動削除の有効化または保存期限の短縮には --confirm が必要です")
                    content = tomlkit.dumps(doc).encode("utf-8")
                    handle, tmp_name = tempfile.mkstemp(dir=target.config.parent, prefix=".config-cli-")
                    try:
                        with os.fdopen(handle, "wb") as stream:
                            stream.write(content)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(tmp_name, target.config)
                    except BaseException:
                        Path(tmp_name).unlink(missing_ok=True)
                        raise
                    if expanding or args.key in {"storage.auto_delete_enabled", "storage.archive_retention_days"}:
                        record_retention_approval(
                            target.control,
                            after["storage"]["auto_delete_enabled"],
                            after["storage"]["archive_retention_days"],
                            max_gib=float(after["storage"]["max_recording_gib"]),
                            min_gib=float(after["storage"]["min_free_gib"]),
                        )
                    _write({args.key: parsed}, True)
            else:
                values = effective_config(target)
                _write(values, args.json)
                return int(values["effective"] is None and values["state"] != "uninitialized")
        elif args.command == "recovery":
            from . import maintenance
            from . import recovery as actions

            if args.action == "inspect":
                _write(actions.inspect(target), args.json)
            elif args.action == "repair":
                _write(actions.repair(target, args.source), True)
            elif args.action == "rollback":
                _write(maintenance.rollback_pending_restore(target), True)
            elif args.action == "restore":
                expected_id = None
                req = maintenance.read_maintenance_request(target)
                if req and req.get("kind") == "restore" and req.get("candidate_path") and req.get("volume_id") and req.get("file_id"):
                    try:
                        if Path(req["candidate_path"]).resolve() == args.candidate.resolve():
                            expected_id = (int(req["volume_id"]), int(req["file_id"]))
                    except OSError:
                        pass
                _write(maintenance.execute_stopped_restore(target, args.candidate, expected_identity=expected_id), True)
            elif args.action == "clear-stale":
                _write(actions.clear_stale(target, expect_instance=args.expect_instance), True)
            elif args.action == "stop-unresponsive":
                _write(actions.stop_unresponsive(target, expect_instance=args.expect_instance), True)
        return 0
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
