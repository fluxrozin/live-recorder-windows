"""Job.attach: 割当前に終了した子は失敗にせず、動作中の子の割当失敗は隠さない。"""
import ctypes
import subprocess
import sys
import time

import pytest

from live_recorder_windows.files import file_identity, pin_media_input
from live_recorder_windows.media import Job

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")


def _spawn(code: str, **kwargs) -> subprocess.Popen:
    # venvのlauncherを挟まず、割当対象そのものを子にする。
    return subprocess.Popen([sys._base_executable, "-I", "-c", code], creationflags=subprocess.CREATE_NO_WINDOW, **kwargs)


@pytest.mark.parametrize("exit_code", [0, 3])
def test_attach_accepts_child_that_already_exited(exit_code):
    job = Job()
    try:
        process = _spawn(f"raise SystemExit({exit_code})")
        process.wait(timeout=30)
        job.attach(process)
        assert process.returncode == exit_code
    finally:
        job.close()


@pytest.mark.parametrize("reject", [True, False])
def test_launcher_cannot_spawn_before_job_assignment(tmp_path, monkeypatch, reject):
    target = tmp_path / "worker.out"
    grandchild = "import time; print('child', flush=True); time.sleep(5)"
    launcher = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-I', '-c', sys.argv[1]], stdout=sys.stdout); "
        "time.sleep(5)"
    )
    attach = Job.attach
    attempts = []

    def delayed(job, process):
        deadline = time.monotonic() + 0.5
        while not target.stat().st_size and time.monotonic() < deadline:
            time.sleep(0.01)
        attempts.append((job, process, target.stat().st_size))
        if reject:
            def deny(*args):
                ctypes.set_last_error(5)
                return 0
            monkeypatch.setattr(job.api, "AssignProcessToJobObject", deny)
        attach(job, process)

    monkeypatch.setattr(Job, "attach", delayed)
    with target.open("xb", buffering=0) as output:
        worker = Job.worker([sys._base_executable, "-I", "-c", launcher, grandchild],
                            stdout=output, creationflags=subprocess.CREATE_NO_WINDOW)
        if reject:
            with pytest.raises(OSError) as error, worker:
                pytest.fail("割当拒否時に起動した")
            assert error.value.winerror == 5
        else:
            with worker:
                deadline = time.monotonic() + 5
                while not target.stat().st_size and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert target.stat().st_size
                assert attempts[0][0]._members().assigned >= 2
    (_, child, early), = attempts
    assert early == 0 and child.poll() is not None
    with pin_media_input(target, file_identity(target)):
        assert bool(target.stat().st_size) is not reject


def test_resume_failure_reaps_suspended_child_and_closes_pipes(monkeypatch):
    children = []

    def fail(process):
        children.append(process)
        raise OSError("resume failed")

    monkeypatch.setattr(Job, "_resume", staticmethod(fail))
    with pytest.raises(OSError, match="resume failed"), Job.worker(
        [sys.executable, "-I", "-c", "import time; time.sleep(5)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ):
        pytest.fail("再開失敗を無視した")
    (child,) = children
    assert child.poll() is not None
    assert child.stdin.closed and child.stdout.closed and child.stderr.closed


def test_close_returns_after_grandchild_released_inherited_output(tmp_path):
    """venvのpython.exeは起動器で、実体の孫が出力ハンドルを継承する。close後は書込拒否の共有でも開ける。"""

    target = tmp_path / "capture.part"
    for _ in range(5):
        target.unlink(missing_ok=True)
        job = Job()
        with target.open("xb", buffering=0) as output:
            process = subprocess.Popen(
                [sys.executable, "-I", "-c", "import sys, time; sys.stdout.write('x'); sys.stdout.flush(); time.sleep(60)"],
                stdout=output, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            try:
                job.attach(process)
                deadline = time.monotonic() + 30
                while target.stat().st_size == 0 and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert target.stat().st_size > 0
                members = job._member_handles()
                for member in members:
                    job.api.CloseHandle(member)
                assert len(members) >= 1
            finally:
                job.close()
                process.wait(timeout=5)
        with pin_media_input(target, file_identity(target)):  # 孫が残っているとWinError 32
            pass


@pytest.mark.parametrize("error", [5, 6])
def test_attach_still_fails_for_running_child(monkeypatch, error):
    job = Job()
    process = _spawn("import sys; sys.stdin.read()", stdin=subprocess.PIPE)
    try:
        monkeypatch.setattr(job.api, "AssignProcessToJobObject", lambda *_args: 0)
        monkeypatch.setattr(ctypes, "get_last_error", lambda: error)
        with pytest.raises(OSError) as raised:
            job.attach(process)
        assert raised.value.winerror == error
        assert process.poll() is None
    finally:
        process.kill()
        process.wait(timeout=30)
        job.close()
