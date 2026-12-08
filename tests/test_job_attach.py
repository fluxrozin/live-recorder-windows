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


def test_close_returns_after_grandchild_released_inherited_output(tmp_path):
    """venvのpython.exeは起動器で、実体の孫が出力ハンドルを継承する。close後は書込拒否の共有でも開ける。"""
    import time

    from live_recorder_windows.files import file_identity, pin_media_input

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
