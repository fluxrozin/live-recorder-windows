"""Job.attach: 割当前に終了した子は失敗にせず、動作中の子の割当失敗は隠さない。"""
import subprocess
import sys

import pytest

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


@pytest.mark.parametrize("error", [5, 6])
def test_attach_still_fails_for_running_child(monkeypatch, error):
    import ctypes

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
