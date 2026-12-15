"""合成FLVによるストリーム別の進捗・再照合の確認。"""

import io
import subprocess
import threading
import time
from pathlib import Path

import pytest

from live_recorder_windows import media
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.flv_progress import FlvMonitor
from live_recorder_windows.media import MediaTools

HEADER = b"FLV\x01\x05\x00\x00\x00\x09" + bytes(4)
AAC = b"\xaf\x01aa"
AVC = b"\x17\x01\0\0\0vv"
HEVC = b"\x91hvc1\0\0\0vv"


def tag(ms, payload):
    kind = 8 if payload[:1] == b"\xaf" else 9
    head = bytes([kind]) + len(payload).to_bytes(3, "big") + (ms % 2**24).to_bytes(3, "big") + bytes([ms >> 24]) + bytes(3)
    return head + payload + (len(payload) + 11).to_bytes(4, "big")


def baseline(video=AVC, step=100):
    return HEADER + b"".join(tag(ms, video) + tag(ms, AAC) for ms in range(0, 6 * step, step))


def finish_probe(monitor):
    if monitor.probe is not None:
        monitor.probe.result(timeout=2)


def feed(monitor, stop, seconds, data=b""):
    monitor.source.seek(0, 2)
    monitor.source.write(data)
    return monitor.poll(monitor.source.tell(), 100 + seconds, 1000 + seconds, stop)


@pytest.mark.parametrize("video", [AVC, HEVC, b"\x93hvc1vv", b"\x1c\x01\0\0\0vv"])
def test_video_stops_then_recovers_without_cutting_the_segment(caplog, video):
    caplog.set_level("INFO", logger="live_recorder_windows")
    stop = threading.Event()
    monitor = FlvMonitor(io.BytesIO(), "session1", "attempt1", 60, None)
    data = baseline(video)
    for end in range(len(data)):
        feed(monitor, stop, 0, data[end:end+1])
    for t in range(1, 16):
        assert feed(monitor, stop, t, tag(500 + t * 1000, AAC) + tag(500, video) + tag(500 + t * 1000, b"\x17\x00\0\0\0vv")) is None
        assert stop.track_wait == (None if t < 10 else ("waiting_video", 1000))
        assert ("映像受信の停滞" in caplog.text) == (t >= 5)
    feed(monitor, stop, 16, tag(16500, video))
    assert not stop.track_wait and caplog.text.count("映像受信の停滞") == 1
    assert "映像受信再開 session=session1 attempt=attempt1 停止時間=16.0秒" in caplog.text


@pytest.mark.parametrize(("moving", "phase", "timeout"), [
    (AAC, "waiting_video", "video_stall_timeout"), (HEVC, "waiting_audio", "audio_stall_timeout"),
])
@pytest.mark.parametrize("final", [True, False, None])
def test_recovery_requires_recent_progress_and_live_recheck(moving, phase, timeout, final):
    stop = threading.Event()
    calls = []

    def probe(cancel):
        calls.append(1)
        if len(calls) == 1:
            return True
        if final is None:
            raise TimeoutError
        return final

    monitor = FlvMonitor(io.BytesIO(), "s", "a", 60, probe)
    feed(monitor, stop, 0, baseline(HEVC))
    for t in range(10, 61, 10):
        # 少量の音声などがまとめて書き込まれた場合
        chunk = b"".join(tag(i * 1000 + 500, moving) for i in range(t-9, t+1))
        outcome = feed(monitor, stop, t, chunk)
        finish_probe(monitor)
        assert stop.track_wait == (phase, 1000)
        assert len(calls) == (0 if t < 20 else 1 if t < 60 else 2)
        outcome = outcome or feed(monitor, stop, t + 0.1)
        assert outcome == (timeout if t == 60 and final else None)
    assert feed(monitor, stop, 65) is None  # 両方の書き込み停止
    stop.set()
    assert feed(monitor, stop, 66, tag(61500, moving)) is None


def test_ended_or_different_broadcast_does_not_trigger_another_probe():
    stop = threading.Event()
    calls = []
    monitor = FlvMonitor(io.BytesIO(), "s", "a", 60, lambda cancel: calls.append(1) or False)
    feed(monitor, stop, 0, baseline())
    for t in range(1, 66):
        assert feed(monitor, stop, t, tag(500 + t * 1000, AAC)) is None
        if t == 20:
            finish_probe(monitor)
    assert calls == [1]


def test_late_live_check_is_discarded_on_resume():
    stop, release = threading.Event(), threading.Event()
    monitor = FlvMonitor(io.BytesIO(), "s", "a", 20, lambda cancel: release.wait(2))
    feed(monitor, stop, 0, baseline())
    assert not feed(monitor, stop, 20, b"".join(tag(i * 1000 + 500, AAC) for i in range(1, 21)))
    pending = monitor.probe
    assert pending is not None
    assert not feed(monitor, stop, 21, tag(21500, AVC))
    release.set()
    assert monitor.cancel.is_set()
    pending.result(timeout=2)
    assert not feed(monitor, stop, 22)
    assert not stop.track_wait and monitor.probe is None


@pytest.mark.parametrize("moving", [AAC, AVC])
def test_short_peer_gap_keeps_wait_and_counts_only_observed_progress(moving):
    stop, calls = threading.Event(), []
    monitor = FlvMonitor(io.BytesIO(), "s", "a", 60, lambda cancel: calls.append(True) or True)
    feed(monitor, stop, 0, baseline())
    for t in range(1, 16):
        feed(monitor, stop, t, tag(500 + 1000 * t, moving))
    wait = stop.track_wait
    assert wait
    for t in range(18, 24):
        feed(monitor, stop, t, tag(500 + 1000 * t, moving))
        assert stop.track_wait == wait
        if t < 23:
            assert not calls and monitor.probe is None
    finish_probe(monitor)
    assert calls == [True]
    feed(monitor, stop, 24, tag(0, moving))
    for t in range(25, 31):
        feed(monitor, stop, t, tag((t - 24) * 1000, moving))
    assert stop.track_wait is None


@pytest.mark.parametrize("duration", [5, 10, 19, 20, 20.817, 27.507, 30.044, 40.008, 44.745, 49.391, 59, 60, 61])
def test_default_stall_boundary_with_tiny_audio_and_natural_recovery(duration):
    stop, calls = threading.Event(), []
    timeout = read_toml(Path("config.toml"))[1]["recording"]["streamlink"]["stall_timeout_seconds"]
    monitor = FlvMonitor(io.BytesIO(), "s", "a", timeout, lambda cancel: calls.append(True) or True)
    feed(monitor, stop, 0, baseline(HEVC))
    for t in range(1, int(duration) + 1):
        # 20msごとに小さなAACタグが届く。サイズだけで音声停止とはしない。
        data = b"".join(tag(ms, AAC) for ms in range(500 + (t - 1) * 1000 + 20, 501 + t * 1000, 20))
        result = feed(monitor, stop, t, data)
        finish_probe(monitor)
        result = result or feed(monitor, stop, t + 0.01)
        if result:
            assert t == 60 and result == "video_stall_timeout" and len(calls) == 2
            return
    assert duration < 60
    assert len(calls) == int(duration >= 20)
    assert bool(stop.track_wait) == (duration >= 10)
    assert feed(monitor, stop, duration, tag(500 + round(duration * 1000), HEVC)) is None
    assert not stop.track_wait and monitor.missing is None


def test_repeated_short_stalls_do_not_accumulate_across_video_recoveries():
    stop, calls = threading.Event(), []
    monitor = FlvMonitor(io.BytesIO(), "s", "a", 60, lambda cancel: calls.append(True) or True)
    feed(monitor, stop, 0, baseline())
    for start in (0, 16, 32, 48, 64):
        for t in range(start + 1, start + 16):
            assert feed(monitor, stop, t, tag(500 + 1000 * t, AAC)) is None
        assert stop.track_wait
        frames = b"".join(tag(1000 * (start + 16) + ms, AVC) for ms in range(0, 501, 100))
        feed(monitor, stop, start + 16, frames + tag(1000 * (start + 16) + 500, AAC))
        assert not stop.track_wait and not monitor.probe
    assert not calls


@pytest.mark.parametrize("shutdown", [True, False])
def test_capture_releases_media_while_stall_probe_is_blocked(tmp_path, monkeypatch, shutdown):
    stop, started, release, done = (threading.Event() for _ in range(4))
    target, marker = tmp_path / "local.flv", tmp_path / "end"
    diag, tokens = {}, []
    popen = subprocess.Popen
    real_poll = FlvMonitor.poll
    audio = b"".join(tag(500 + i * 1000, AAC) for i in range(1, 21))

    def start_local(args, **kwargs):
        script = (
            "import sys,time,pathlib\n"
            "sys.stdin.buffer.read(1)\n"
            f"sys.stdout.buffer.write({baseline()!r})\n"
            "sys.stdout.buffer.flush()\n"
            "while not pathlib.Path('audio').exists(): time.sleep(0.01)\n"
            f"sys.stdout.buffer.write({audio!r})\n"
            "sys.stdout.buffer.flush()\n"
            "while not pathlib.Path('end').exists(): time.sleep(0.01)\n"
        )
        return popen([args[0], "-I", "-c", script], **kwargs)

    def probe(cancel):
        tokens.append(cancel)
        started.set()
        release.wait(5)
        done.set()
        return True

    def poll(monitor, size, now, wall, signal):
        if size == len(baseline()):
            real_poll(monitor, size, now, wall, signal)
            (tmp_path / "audio").touch()
        elif not started.is_set():
            real_poll(monitor, size, now + 20, wall, signal)
            assert started.wait(2)
            if shutdown:
                signal.shutdown_deadline = time.monotonic() + 2
                signal.set()
            else:
                marker.touch()

    monkeypatch.setattr(media.subprocess, "Popen", start_local)
    monkeypatch.setattr(FlvMonitor, "poll", poll)
    try:
        first, last = media.capture_stream(
            "local", "best", target, {"startup_timeout_seconds": 5, "stall_timeout_seconds": 60},
            time.monotonic() + 8, stop, None, lambda size: None, platform="tiktok",
            diagnostics_out=diag, recheck_stall=probe,
        )
        assert first and last and diag["child_ended_at"] and diag["write_checkpoints"]
        assert tokens[0].is_set() and not done.is_set()
        assert target.read_bytes() == baseline() + audio
        if shutdown:
            assert time.monotonic() < stop.shutdown_deadline
    finally:
        release.set()
        assert done.wait(2)


@pytest.mark.parametrize("data", [
    b"not an FLV", HEADER + tag(0, AVC)[:-1] + b"\xff", HEADER + tag(0, b"\x19other"),
    baseline(step=2000), HEADER + tag(500, AVC), HEADER + tag(500, AAC),
])
def test_unreliable_or_missing_track_never_triggers_recheck(data):
    stop = threading.Event()
    monitor = FlvMonitor(io.BytesIO(), "s", "a", 20, lambda cancel: True)
    feed(monitor, stop, 0, data)
    for i in range(1, 41):
        assert feed(monitor, stop, i, tag(12000 + i * 1000, AAC)) is None
        assert not stop.track_wait and monitor.probe is None


def test_real_flv_tags_and_batched_writes():
    tools = MediaTools.resolve()
    data = subprocess.check_output([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=10:d=20",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=20",
        "-vf", "select='lt(t,2)+gte(t,17)'", "-fps_mode", "vfr", "-c:v", "libx264", "-bf", "0",
        "-c:a", "aac", "-max_interleave_delta", "0", "-f", "flv", "pipe:1",
    ], timeout=30)
    monitor = FlvMonitor(io.BytesIO(), "s", "a", 60, None)
    stop = threading.Event()
    waits = []
    for index in range(0, len(data), 8192):
        feed(monitor, stop, index / len(data) * 20, data[index:index+8192])
        if stop.track_wait:
            waits.append(stop.track_wait[0])
    assert monitor.enabled and monitor.av_progress and monitor.offset == len(data)
    assert set(waits) == {"waiting_video"} and stop.track_wait is None
