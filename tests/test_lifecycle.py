import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest
import tomlkit

from live_recorder_windows.runtime import prepare_dedicated


@pytest.mark.serial  # The dedicated process must own one fixed TCP port for its lifecycle.
def test_dedicated_lifecycle(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows CLI and owned filesystem paths")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "dedicated"
    prepare_dedicated(Path.cwd(), root, port)
    command = [sys.executable, "-m", "live_recorder_windows.cli", "--project-root", str(root)]

    def cli(*args):
        result = subprocess.run([*command, *args], capture_output=True, timeout=45)
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
        return result

    with socket.socket() as occupied:
        occupied.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        occupied.bind(("127.0.0.1", port))
        assert subprocess.run([*command, "start"], capture_output=True, timeout=10).returncode != 0
        assert not (root / "data/live-recorder.sqlite3").exists()

    config = root / ".local-checks/config.toml"
    for index in range(2):
        if index:
            contents = tomlkit.parse(config.read_text(encoding="utf-8"))
            contents["paths"]["recording_root"] = str(root / "data")
            config.write_text(tomlkit.dumps(contents), encoding="utf-8")
        with (tmp_path / "backend.log").open("wb") as log:
            backend = subprocess.Popen([*command, "start"], stdout=log, stderr=log)
        try:
            for _ in range(40):
                status = subprocess.run([*command, "status", "--json"], capture_output=True, timeout=10)
                if backend.poll() is not None:
                    pytest.fail((tmp_path / "backend.log").read_text(encoding="utf-8", errors="replace"))
                if json.loads(status.stdout)["state"] == "running":
                    break
                time.sleep(0.1)
            else:
                pytest.fail("Dedicated backend never became ready")
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                health = client.get("/api/v1/health").json()
                assert health["ready"] is True
                assert health["features"]["media_root_ready"] is (index == 0)
                assert client.get("/api/v1/health", headers={"Host": "untrusted.invalid"}).status_code == 403
                assert client.get("/api/v1/health", headers={"Origin": "https://untrusted.invalid"}).status_code == 403
                assert client.post("/api/v1/health").status_code == 405
            assert subprocess.run([*command, "start"], capture_output=True, timeout=10).returncode != 0
            assert json.loads(cli("config", "show", "--effective", "--json").stdout)["pending_restart"] == []
            if qt_probe := os.environ.get("LIVE_RECORDER_QT_PROBE"):
                subprocess.run([
                    qt_probe, "--project-root", str(root), "--cli",
                    str(Path(sys.executable).with_name("live-recorder.exe")),
                ], timeout=20, check=True)
        finally:
            try:
                if backend.poll() is None:
                    cli("stop")
                    assert backend.wait(10) == 0
            finally:
                if backend.poll() is None:
                    backend.kill()
                    backend.wait(10)
        assert json.loads(cli("status", "--json").stdout)["state"] == "stopped"
    last_good = config.read_bytes()
    legacy = tomlkit.parse(last_good.decode("utf-8"))
    legacy["web"]["refresh_fast_ms"] = 250
    legacy["web"]["refresh_normal_ms"] = 1000
    legacy["paths"]["existing_recording_roots"] = []
    legacy["paths"]["existing_roots_confirmed"] = False
    legacy["storage"]["max_recording_gib"] = 20
    config.write_bytes(tomlkit.dumps(legacy).encode("utf-8"))
    assert json.loads(cli("config", "set", "logging.log_level", "DEBUG").stdout) == {"logging.log_level": "DEBUG"}
    saved = config.read_text(encoding="utf-8")
    assert "refresh_fast_ms" not in saved
    assert "refresh_normal_ms" not in saved
    assert "existing_recording_roots" not in saved
    assert "existing_roots_confirmed" not in saved
    assert "max_recording_gib" not in saved
    (config.parent / "last-good.toml").write_bytes(tomlkit.dumps(legacy).encode("utf-8"))
    config.write_text("[", encoding="utf-8")
    assert json.loads(cli("recovery", "inspect", "--json").stdout)["state"] == "held"
    assert json.loads(cli("recovery", "repair", "--source", "last-good", "--confirm").stdout)["state"] == "repaired"
    assert config.read_bytes() == last_good
    assert next(config.parent.glob("config-recovery-*.toml")).read_bytes() == b"["


@pytest.mark.serial
def test_tray_first_launch_starts_dedicated_backend_without_precreating_state(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows Qt tray client")
    tray_exe = Path(os.environ.get("LIVE_RECORDER_TEST_QT_EXE", "windows/client/build/run/LiveRecorder.exe")).resolve()
    cli_exe = Path(sys.executable).with_name("live-recorder.exe")
    if not tray_exe.is_file() or not cli_exe.is_file():
        pytest.skip("Built LiveRecorder.exe or live-recorder.exe not found")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "tray_dedicated"
    prepare_dedicated(Path.cwd(), root, port)
    assert not (root / "state").exists()
    assert not (root / "data").exists()

    command = [str(cli_exe), "--project-root", str(root)]
    tray = subprocess.Popen(
        [str(tray_exe), "--project-root", str(root), "--cli", str(cli_exe)],
        cwd=str(root),
    )
    try:
        for _ in range(100):
            res = subprocess.run([*command, "status", "--json"], capture_output=True, timeout=10)
            if res.returncode == 0 and json.loads(res.stdout).get("state") == "running":
                break
            time.sleep(0.2)
        else:
            pytest.fail("Tray client did not bring dedicated backend to running state")

        assert (root / "state/.live-recorder-owner.json").is_file()
        tray_log = root / "state/logs/tray.log"
        for _ in range(25):
            if tray_log.is_file() and "startDetached" in tray_log.read_text(encoding="utf-8", errors="replace"):
                break
            time.sleep(0.2)
        assert tray_log.is_file()
        assert "startDetached" in tray_log.read_text(encoding="utf-8", errors="replace")
    finally:
        if tray.poll() is None:
            tray.terminate()
            try:
                tray.wait(timeout=5)
            except subprocess.TimeoutExpired:
                tray.kill()
                tray.wait(timeout=5)
        st = subprocess.run([*command, "status", "--json"], capture_output=True, timeout=10)
        if st.returncode == 0 and json.loads(st.stdout).get("state") in {"running", "starting"}:
            subprocess.run([*command, "stop"], capture_output=True, timeout=45, check=True)
        assert json.loads(subprocess.run([*command, "status", "--json"], capture_output=True, timeout=10, check=True).stdout)["state"] == "stopped"

    # The dedicated state path now contains a marker for the wrong project.
    marker = root / "state/.live-recorder-owner.json"
    prior_log = tray_log.read_bytes()
    marker.write_text(json.dumps({"project_root": str(root / "other"), "path": str(root / "state")}), encoding="utf-8")
    with socket.socket() as port_blocker:
        port_blocker.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        port_blocker.bind(("127.0.0.1", port))
        rejected_tray = subprocess.Popen([str(tray_exe), "--project-root", str(root), "--cli", str(cli_exe)], cwd=str(root))
        try:
            time.sleep(2)
            assert rejected_tray.poll() is None
            assert tray_log.read_bytes() == prior_log
        finally:
            if rejected_tray.poll() is None:
                rejected_tray.terminate()
                try:
                    rejected_tray.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    rejected_tray.kill()
                    rejected_tray.wait(timeout=5)
            st = subprocess.run([*command, "status", "--json"], capture_output=True, timeout=10)
            if st.returncode == 0 and json.loads(st.stdout).get("state") in {"running", "starting"}:
                subprocess.run([*command, "stop"], capture_output=True, timeout=45, check=True)
    # 偽マーカーは復元せず残すことで、遅れて到達した start があっても所有不一致で確実に終了する。
    assert json.loads(subprocess.run([*command, "status", "--json"], capture_output=True, timeout=10, check=True).stdout)["state"] == "stopped"


def test_recovery_clear_stale_and_utf8_stderr(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows CLI and owned filesystem paths")
    from live_recorder_windows.files import write_new
    from live_recorder_windows.runtime import Target, json_bytes

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "stale_case"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    command = [sys.executable, "-m", "live_recorder_windows.cli", "--project-root", str(root)]

    # Simulate stale endpoint.json + stop.json left behind after a crash (lock is free).
    write_new(target.endpoint, json_bytes({
        "project_root": str(target.root),
        "instance_id": "stale-inst-1",
        "started_at": "2020-01-01T00:00:00+00:00",
        "settings": {"server": {"web_port": port}, "tray": {"advanced": {"health_timeout_seconds": 1}}},
    }))
    write_new(target.stop_file, json_bytes({"instance_id": "stale-inst-1"}))

    # 1) CLI stop fails with valid UTF-8 Japanese error message (no CP932 mojibake).
    stop_res = subprocess.run([*command, "stop"], capture_output=True, timeout=15)
    assert stop_res.returncode == 1
    err_text = stop_res.stderr.decode("utf-8")
    assert "停止対象の所有と稼働状態を確認できません" in err_text

    # 2) recovery inspect reports stale_runtime_state=True.
    insp = json.loads(subprocess.run([*command, "recovery", "inspect", "--json"], capture_output=True, timeout=15, check=True).stdout)
    assert insp["stale_runtime_state"] is True
    assert insp["safely_stopped"] is False

    target.stop_file.write_bytes(json_bytes({"instance_id": "different-generation"}))
    refused = subprocess.run([*command, "recovery", "clear-stale", "--confirm"], capture_output=True, timeout=15)
    assert refused.returncode == 1
    assert target.endpoint.exists()
    assert json.loads(target.stop_file.read_bytes()) == {"instance_id": "different-generation"}
    target.stop_file.write_bytes(json_bytes({"instance_id": "stale-inst-1"}))

    # 3) recovery clear-stale --confirm cleans up stale files and restores stopped state.
    cleared = json.loads(subprocess.run([*command, "recovery", "clear-stale", "--confirm"], capture_output=True, timeout=15, check=True).stdout)
    assert cleared["state"] == "cleared"
    assert not target.endpoint.exists()
    assert not target.stop_file.exists()
    st = json.loads(subprocess.run([*command, "status", "--json"], capture_output=True, timeout=15, check=True).stdout)
    assert st["state"] == "stopped"


def test_recovery_stop_unresponsive_owned_process(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows CLI and owned filesystem paths")
    from live_recorder_windows.files import write_new
    from live_recorder_windows.runtime import Target, json_bytes, process_creation_time

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "unresponsive_case"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    command = [sys.executable, "-m", "live_recorder_windows.cli", "--project-root", str(root)]

    # Spawn a dummy child process that holds runtime.lock without listening on HTTP.
    holder_script = (
        "import msvcrt, sys, time\n"
        "f = open(sys.argv[1], 'a+b')\n"
        "f.seek(0)\n"
        "msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)\n"
        "print('LOCKED', flush=True)\n"
        "time.sleep(60)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_script, str(target.run_lock)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == b"LOCKED"
        created_at = process_creation_time(holder.pid)
        assert created_at is not None
        write_new(target.endpoint, json_bytes({
            "project_root": str(target.root),
            "instance_id": "hung-inst-1",
            "pid": holder.pid,
            "pid_created_at": created_at,
            "started_at": "2020-01-01T00:00:00+00:00",
            "settings": {"server": {"web_port": port}, "tray": {"advanced": {"health_timeout_seconds": 1}}},
        }))

        insp = json.loads(subprocess.run([*command, "recovery", "inspect", "--json"], capture_output=True, timeout=15, check=True).stdout)
        assert insp["unresponsive_owned_process"] is True
        assert insp["unresponsive_pid"] == holder.pid

        rejected = subprocess.run(
            [*command, "recovery", "stop-unresponsive", "--confirm", "--expect-instance", "old-instance"],
            capture_output=True, timeout=15,
        )
        assert rejected.returncode == 1
        assert holder.poll() is None and not target.stop_file.exists()

        res = json.loads(subprocess.run([*command, "recovery", "stop-unresponsive", "--confirm"], capture_output=True, timeout=20, check=True).stdout)
        assert res["state"] == "stopped"
        assert res["terminated_pid"] == holder.pid
        assert holder.wait(timeout=5) != 0
        assert not target.endpoint.exists()
        assert json.loads(target.stop_intent_file.read_bytes())["instance_id"] == "hung-inst-1"
        restart = subprocess.run([*command, "start", "--auto-restart"], capture_output=True, timeout=15)
        assert restart.returncode == 1 and "正常停止" in restart.stderr.decode("utf-8")
        st = json.loads(subprocess.run([*command, "status", "--json"], capture_output=True, timeout=15, check=True).stdout)
        assert st["state"] == "stopped"
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)


def test_server_start_cleans_up_endpoint_on_serve_exception(tmp_path, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows CLI and owned filesystem paths")
    from live_recorder_windows import server as server_mod
    from live_recorder_windows.runtime import Target

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "crash_cleanup"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)

    async def boom(self, sock):
        raise RuntimeError("simulated serve crash")

    monkeypatch.setattr(server_mod.Service, "serve", boom)
    with pytest.raises(RuntimeError, match="simulated serve crash"):
        server_mod.start(target)
    assert not target.endpoint.exists()
    assert not target.stop_file.exists()


def test_server_start_uses_selector_event_loop_on_windows(tmp_path, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows SelectorEventLoop check")
    import asyncio

    from live_recorder_windows import server as server_mod
    from live_recorder_windows.runtime import Target

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "selector_loop"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    seen: list[str] = []

    async def fake_serve(self, sock):
        seen.append(type(asyncio.get_running_loop()).__name__)

    monkeypatch.setattr(server_mod.Service, "serve", fake_serve)
    server_mod.start(target)
    assert seen and "Selector" in seen[0]


@pytest.fixture
def local_appdata_outside_checkout():
    # Normal operation rejects LOCALAPPDATA inside the project checkout.
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


def test_deleted_local_area_is_uninitialized_until_initialize(local_appdata_outside_checkout, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows local app data paths")
    import shutil

    from live_recorder_windows.recovery import inspect
    from live_recorder_windows.runtime import Target, effective_config

    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata_outside_checkout))
    repo = Path(__file__).resolve().parents[1]
    target = Target.resolve(repo)

    report = inspect(target)
    assert report["reason"] == "uninitialized"
    assert report["state"] == "inspection_only"
    assert report["writable"] is False
    assert report["safely_stopped"] is False
    assert not target.config.parent.exists()
    assert effective_config(target)["state"] == "uninitialized"

    target.config.parent.mkdir(parents=True)
    (target.config.parent / "stray.txt").write_text("x", encoding="utf-8")
    held = inspect(target)
    assert held["state"] == "held"
    assert held["reason"] == "ValueError"
    assert "所有不明" in held["detail"]
    assert not target.owner_file.exists()

    shutil.rmtree(target.config.parent)
    target.initialize()
    assert json.loads(target.owner_file.read_text(encoding="utf-8")) == {"project_root": str(repo)}
    # 通常運用のインスタンスが既定の固定ポートを使っていても結果が変わらないよう、空きポートへ差し替える。
    import re
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
    text = target.config.read_text(encoding="utf-8")
    patched, count = re.subn(r"(?m)^web_port = \d+$", f"web_port = {free_port}", text)
    assert count == 1
    target.config.write_text(patched, encoding="utf-8")
    ready = inspect(target)
    assert ready["reason"] == "ready"
    assert ready["state"] == "inspection_only"
    assert ready["safely_stopped"] is True


def test_recovery_inspection_reports_port_conflict_without_mutating_target(tmp_path):
    from live_recorder_windows.recovery import inspect
    from live_recorder_windows.runtime import Target

    root = tmp_path / "recovery"
    with socket.socket() as listener:
        if sys.platform == "win32":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        prepare_dedicated(Path.cwd(), root, listener.getsockname()[1])
        target = Target.resolve(root)
        original = target.config.read_bytes()
        report = inspect(target)

    assert report["state"] == "held" and report["reason"] == "port_in_use"
    assert report["safely_stopped"] is True
    assert target.config.read_bytes() == original
    assert not target.endpoint.exists() and not target.run_lock.exists()


def test_session_control_handler_marks_only_session_end():
    import ctypes
    from threading import Event

    from live_recorder_windows.server import install_session_stop_handler, session_control_handler

    flag = Event()
    assert session_control_handler(2, flag) is True
    assert session_control_handler(5, flag) is True
    assert session_control_handler(6, flag) is True
    assert flag.is_set()
    flag.clear()
    assert session_control_handler(0, flag) is False
    assert not flag.is_set()
    if sys.platform == "win32":
        callback = install_session_stop_handler(flag)
        assert callback is not None
        ctypes.windll.kernel32.SetConsoleCtrlHandler(callback, False)


def test_release_dead_runtime_keeps_explicit_stops_and_clears_session(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows CLI and owned filesystem paths")
    import threading

    from live_recorder_windows.files import write_new
    from live_recorder_windows.runtime import (
        Target,
        exclusive,
        json_bytes,
        process_creation_time,
        release_dead_runtime,
        request_session_stop,
    )
    from live_recorder_windows.server import Service, start

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "session_stop"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    command = [sys.executable, "-m", "live_recorder_windows.cli", "--project-root", str(root)]

    def write_runtime(instance: str, *, intent: str | None, pid: int | None = None, stop: bool = False):
        for path in (target.endpoint, target.stop_file, target.stop_intent_file):
            path.unlink(missing_ok=True)
        body = {"project_root": str(target.root), "instance_id": instance}
        if pid is not None:
            body["pid"] = pid
            body["pid_created_at"] = process_creation_time(pid)
        write_new(target.endpoint, json_bytes(body))
        if stop or intent is not None:
            write_new(target.stop_file, json_bytes({"instance_id": instance}))
        if intent is not None:
            write_new(target.stop_intent_file, json_bytes({"instance_id": instance, "intent": intent}))

    write_runtime("crash-1", intent=None)
    cleared = json.loads(subprocess.run(
        [*command, "recovery", "release-dead-runtime", "--confirm"],
        capture_output=True, timeout=20, check=True,
    ).stdout)
    assert cleared["state"] == "cleared"
    assert not target.endpoint.exists()

    write_runtime("session-1", intent="session_stop", stop=True)
    assert release_dead_runtime(target)["state"] == "cleared"
    assert not target.endpoint.exists() and not target.stop_file.exists() and not target.stop_intent_file.exists()

    write_runtime("manual-1", intent="manual_stop", stop=True)
    held = release_dead_runtime(target)
    assert held["state"] == "held" and held["reason"] == "stop_intent"
    assert target.endpoint.exists() and target.stop_file.exists()

    write_runtime("recover-1", intent="recovery_stop", stop=True)
    assert release_dead_runtime(target)["reason"] == "stop_intent"
    assert target.stop_intent_file.exists()

    write_runtime("alive-1", intent=None, pid=os.getpid())
    assert release_dead_runtime(target)["reason"] == "alive"
    assert target.endpoint.exists()

    started, unblock = threading.Event(), threading.Event()

    def hold():
        with exclusive(target.run_lock):
            started.set()
            unblock.wait(5)

    worker = threading.Thread(target=hold)
    worker.start()
    assert started.wait(2)
    try:
        requested = request_session_stop(target, "alive-1")
    finally:
        unblock.set()
        worker.join(3)
    assert requested["state"] == "stop_requested"
    assert json.loads(target.stop_intent_file.read_text(encoding="utf-8"))["intent"] == "session_stop"
    service = Service.__new__(Service)
    service._session_stop = threading.Event()
    service.instance_id = "alive-1"
    service.target = target
    assert service._session_budget() is True
    service.instance_id = "other"
    assert service._session_budget() is False
    service._session_stop.set()
    assert service._session_budget() is True

    for path in (target.endpoint, target.stop_file, target.stop_intent_file):
        path.unlink(missing_ok=True)
    write_runtime("manual-start", intent="manual_stop", stop=True)
    with pytest.raises(ValueError, match="前回の停止が確認できません"):
        start(target)
    assert target.endpoint.exists()

    for path in (target.endpoint, target.stop_file, target.stop_intent_file):
        path.unlink(missing_ok=True)
    write_runtime("session-start", intent="session_stop", stop=True)

    async def started_past_gate(self, sock):
        raise RuntimeError("started-past-gate")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("live_recorder_windows.server.Service.serve", started_past_gate)
    try:
        with pytest.raises(RuntimeError, match="started-past-gate"):
            start(target)
    finally:
        monkeypatch.undo()
    assert not target.stop_file.exists()
    assert not target.stop_intent_file.exists()


def test_explicit_start_continues_after_completed_manual_stop(tmp_path, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows CLI and owned filesystem paths")
    from live_recorder_windows.files import write_new
    from live_recorder_windows.runtime import Target, json_bytes
    from live_recorder_windows.server import start

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "completed_stop"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    write_new(target.stop_intent_file, json_bytes({"instance_id": "done-1", "intent": "manual_stop"}))
    with pytest.raises(ValueError, match="正常停止"):
        start(target, auto_restart=True)
    assert target.stop_intent_file.is_file()

    async def started_past_gate(self, sock):
        raise RuntimeError("started-past-gate")

    monkeypatch.setattr("live_recorder_windows.server.Service.serve", started_past_gate)
    with pytest.raises(RuntimeError, match="started-past-gate"):
        start(target)
    assert not target.stop_intent_file.exists()


def test_staged_restart_request_starts_after_safe_stop(tmp_path, monkeypatch):
    """トレイが再起動要求で安全停止した後の明示起動は、要求を受領して起動する（停止記録で保留しない）。"""
    if sys.platform != "win32":
        pytest.skip("Windows CLI and owned filesystem paths")
    from live_recorder_windows.files import write_new
    from live_recorder_windows.runtime import Target, json_bytes
    from live_recorder_windows.server import start

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "staged_restart"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    write_new(target.stop_intent_file, json_bytes({"instance_id": "done-1", "intent": "manual_stop"}))
    write_new(target.maint_request_file, json_bytes({"kind": "restart", "project_root": str(target.root)}))
    # 自動再起動は保守要求があれば従来どおり抑止し、要求を残す
    with pytest.raises(ValueError, match="保守要求"):
        start(target, auto_restart=True)
    assert target.maint_request_file.is_file()

    async def started_past_gate(self, sock):
        raise RuntimeError("started-past-gate")

    monkeypatch.setattr("live_recorder_windows.server.Service.serve", started_past_gate)
    with pytest.raises(RuntimeError, match="started-past-gate"):
        start(target)
    assert not target.maint_request_file.exists() and not target.stop_intent_file.exists()


def test_restore_request_still_holds_explicit_start_after_stop(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows CLI and owned filesystem paths")
    from live_recorder_windows.files import write_new
    from live_recorder_windows.runtime import Target, json_bytes
    from live_recorder_windows.server import start

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "staged_restore"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    write_new(target.stop_intent_file, json_bytes({"instance_id": "done-1", "intent": "manual_stop"}))
    write_new(target.maint_request_file, json_bytes({"kind": "restore", "project_root": str(target.root)}))
    with pytest.raises(ValueError, match="前回の停止"):
        start(target)
    assert target.maint_request_file.is_file() and target.stop_intent_file.is_file()


def test_stop_waits_until_owned_process_actually_exits(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows CLI and owned filesystem paths")
    from live_recorder_windows.files import write_new
    from live_recorder_windows.runtime import Target, json_bytes, process_creation_time, stop

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "stop_waits_exit"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)

    # ロック解放・制御ファイル削除後も一定時間プロセスが生存するバックエンドを模擬する。
    linger_script = (
        "import msvcrt, pathlib, sys, time\n"
        "lock_p, ep_p, stop_p = map(pathlib.Path, sys.argv[1:4])\n"
        "linger = float(sys.argv[4])\n"
        "f = lock_p.open('a+b')\n"
        "f.seek(0)\n"
        "msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)\n"
        "print('READY', flush=True)\n"
        "while not stop_p.exists():\n"
        "    time.sleep(0.05)\n"
        "stop_p.unlink(missing_ok=True)\n"
        "ep_p.unlink(missing_ok=True)\n"
        "f.seek(0)\n"
        "msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)\n"
        "f.close()\n"
        "time.sleep(linger)\n"
    )

    def spawn(linger: float, timeout_s: float):
        proc = subprocess.Popen(
            [sys.executable, "-c", linger_script, str(target.run_lock), str(target.endpoint), str(target.stop_file), str(linger)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdout is not None and proc.stdout.readline().strip() == b"READY"
        created = process_creation_time(proc.pid)
        assert created is not None
        write_new(target.endpoint, json_bytes({
            "project_root": str(target.root),
            "instance_id": f"linger-{proc.pid}",
            "pid": proc.pid,
            "pid_created_at": created,
            "started_at": "2020-01-01T00:00:00+00:00",
            "settings": {
                "server": {"web_port": port},
                "runtime": {"shutdown_timeout_seconds": timeout_s},
                "tray": {"advanced": {"health_timeout_seconds": 0.2, "shutdown_reply_grace_seconds": 0.2}},
            },
        }))
        return proc

    # 1) 期限内に実プロセスが終了すれば、終了後に stopped を返す。
    exiting = spawn(linger=0.6, timeout_s=10.0)
    try:
        started_at = time.monotonic()
        res = stop(target)
        elapsed = time.monotonic() - started_at
        assert res["state"] == "stopped"
        # 製品は終了コードで実終了を判定する。OSは終了コード設定後にプロセスオブジェクトを
        # 通知するまで負荷時に僅かな隙間があるため、Popen.poll() は短い猶予付きで待つ。
        # 待たない実装ならlinger残り(約0.6秒)がこの猶予を超えるので検出できる。
        assert exiting.wait(timeout=0.4) == 0
        assert elapsed >= 0.5
    finally:
        if exiting.poll() is None:
            exiting.kill()
            exiting.wait(timeout=5)

    # 2) ロック解放後もプロセスが終了しない場合は停止完了と偽らず TimeoutError にする。
    stuck = spawn(linger=10.0, timeout_s=0.4)
    try:
        with pytest.raises(TimeoutError, match="停止完了を確認できません"):
            stop(target)
        assert stuck.poll() is None
    finally:
        if stuck.poll() is None:
            stuck.kill()
            stuck.wait(timeout=5)


def test_status_reports_stopping_during_graceful_stop_window_only(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows CLI and owned filesystem paths")
    from live_recorder_windows.files import write_new
    from live_recorder_windows.runtime import Target, json_bytes, process_creation_time, status

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "graceful_stop_window"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)

    holder_script = (
        "import msvcrt, sys, time\n"
        "f = open(sys.argv[1], 'a+b')\n"
        "f.seek(0)\n"
        "msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)\n"
        "print('LOCKED', flush=True)\n"
        "time.sleep(60)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_script, str(target.run_lock)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == b"LOCKED"
        created = process_creation_time(holder.pid)
        assert created is not None
        write_new(target.endpoint, json_bytes({
            "project_root": str(target.root),
            "instance_id": "stop-win-1",
            "pid": holder.pid,
            "pid_created_at": created,
            "started_at": "2020-01-01T00:00:00+00:00",
            "settings": {
                "server": {"web_port": port},
                "runtime": {"shutdown_timeout_seconds": 30},
                "tray": {"advanced": {"health_timeout_seconds": 0.2}},
            },
        }))
        # 1) 停止要求なし・起動猶予超過のHTTP不通は unknown。
        assert status(target)[0]["state"] == "unknown"

        # 2) 通常停止要求の予算内は stopping。
        write_new(target.stop_intent_file, json_bytes({"instance_id": "stop-win-1", "intent": "manual_stop"}))
        write_new(target.stop_file, json_bytes({"instance_id": "stop-win-1"}))
        assert status(target)[0]["state"] == "stopping"

        # 3) recovery_stop では stop_unresponsive の再確認契約を維持するため unknown のまま。
        target.stop_intent_file.write_bytes(json_bytes({"instance_id": "stop-win-1", "intent": "recovery_stop"}))
        assert status(target)[0]["state"] == "unknown"

        # 4) manual_stop でも停止予算を超過した mtime は unknown。
        target.stop_intent_file.write_bytes(json_bytes({"instance_id": "stop-win-1", "intent": "manual_stop"}))
        old_ts = time.time() - 120.0
        os.utime(target.stop_file, (old_ts, old_ts))
        assert status(target)[0]["state"] == "unknown"
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)


@pytest.mark.serial
def test_tray_recovers_monitoring_after_external_backend_restart(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows Qt tray client")
    tray_exe = Path(os.environ.get("LIVE_RECORDER_TEST_QT_EXE", "windows/client/build/run/LiveRecorder.exe")).resolve()
    cli_exe = Path(sys.executable).with_name("live-recorder.exe")
    if not tray_exe.is_file() or not cli_exe.is_file():
        pytest.skip("Built LiveRecorder.exe or live-recorder.exe not found")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path.resolve() / "tray_external_restart"
    prepare_dedicated(Path.cwd(), root, port)
    cfg_path = root / ".local-checks/config.toml"
    cfg = tomlkit.parse(cfg_path.read_text(encoding="utf-8"))
    cfg["tray"]["advanced"]["status_poll_interval_seconds"] = 1
    cfg["tray"]["advanced"]["health_timeout_seconds"] = 1
    cfg_path.write_text(tomlkit.dumps(cfg), encoding="utf-8")

    command = [str(cli_exe), "--project-root", str(root)]
    tray_log = root / "state/logs/tray.log"

    def read_log() -> str:
        return tray_log.read_text(encoding="utf-8", errors="replace") if tray_log.is_file() else ""

    def last_visual_state(text: str) -> str | None:
        states = [line.rsplit(" -> ", 1)[1].strip() for line in text.splitlines() if "visual state " in line and " -> " in line]
        return states[-1] if states else None

    def wait_running(previous_id: str | None = None) -> str:
        for _ in range(100):
            res = subprocess.run([*command, "status", "--json"], capture_output=True, timeout=10)
            if res.returncode == 0:
                payload = json.loads(res.stdout)
                if payload.get("state") == "running" and payload.get("instance_id") and payload.get("instance_id") != previous_id:
                    return str(payload["instance_id"])
            time.sleep(0.2)
        pytest.fail("Backend did not reach running state with a new instance_id")

    tray = subprocess.Popen(
        [str(tray_exe), "--project-root", str(root), "--cli", str(cli_exe)],
        cwd=str(root),
    )
    external_backends: list[subprocess.Popen] = []
    try:
        first_id = wait_running()
        for _ in range(50):
            if last_visual_state(read_log()) == "monitoring":
                break
            time.sleep(0.2)
        assert last_visual_state(read_log()) == "monitoring", read_log()

        # 1) トレイを起動したまま外部から即座に停止→再起動し、新インスタンスへ追従して monitoring に戻ることを確認。
        subprocess.run([*command, "stop"], capture_output=True, timeout=45, check=True)
        ext1 = subprocess.Popen([*command, "start"], cwd=str(root), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        external_backends.append(ext1)
        second_id = wait_running(previous_id=first_id)
        for _ in range(50):
            log_text = read_log()
            if last_visual_state(log_text) == "monitoring" and (
                f"adopted restarted backend instance_id={second_id}" in log_text
                or log_text.count(" -> monitoring") >= 2
            ):
                break
            time.sleep(0.2)
        time.sleep(1.5)
        assert last_visual_state(read_log()) == "monitoring", read_log()

        # 2) 外部停止後にトレイが一度 stopped を観測したあと、外部から再起動しても monitoring に追従することを確認。
        subprocess.run([*command, "stop"], capture_output=True, timeout=45, check=True)
        ext1.wait(timeout=10)
        for _ in range(50):
            if last_visual_state(read_log()) == "stopped":
                break
            time.sleep(0.2)
        assert last_visual_state(read_log()) == "stopped", read_log()

        ext2 = subprocess.Popen([*command, "start"], cwd=str(root), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        external_backends.append(ext2)
        _ = wait_running(previous_id=second_id)
        for _ in range(50):
            if last_visual_state(read_log()) == "monitoring":
                break
            time.sleep(0.2)
        assert last_visual_state(read_log()) == "monitoring", read_log()
    finally:
        if tray.poll() is None:
            tray.terminate()
            try:
                tray.wait(timeout=5)
            except subprocess.TimeoutExpired:
                tray.kill()
                tray.wait(timeout=5)
        st = subprocess.run([*command, "status", "--json"], capture_output=True, timeout=10)
        if st.returncode == 0 and json.loads(st.stdout).get("state") in {"running", "starting", "stopping"}:
            subprocess.run([*command, "stop"], capture_output=True, timeout=45, check=True)
        for proc in external_backends:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        assert json.loads(subprocess.run([*command, "status", "--json"], capture_output=True, timeout=10, check=True).stdout)["state"] == "stopped"


