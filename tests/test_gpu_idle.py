"""CUDA の音声字幕は、GPU の使用率と使用メモリが空いているときだけ開始する。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, open_database, segments, sessions
from live_recorder_windows.gpu_idle import (
    WAIT_MEMORY,
    WAIT_SETTLE,
    WAIT_UNKNOWN,
    WAIT_UTILIZATION,
    GpuSample,
    occupancy_reason,
    query_cuda_occupancy,
)
from live_recorder_windows.recorder import Events
from live_recorder_windows.subtitles import SubtitlePipeline


def _idle(**overrides) -> GpuSample:
    sample = {
        "observable": True, "gpu_util": 2, "encoder_util": 0, "decoder_util": 0,
        "memory_used_mib": 512, "memory_total_mib": 16384,
    }
    sample.update(overrides)
    return GpuSample(**sample)


def test_low_utilization_and_memory_is_idle():
    assert occupancy_reason(_idle()) is None


def test_high_utilization_waits():
    assert occupancy_reason(_idle(gpu_util=40)) == WAIT_UTILIZATION
    assert occupancy_reason(_idle(encoder_util=19)) is None
    assert occupancy_reason(_idle(decoder_util=20)) == WAIT_UTILIZATION


def test_memory_at_sixty_percent_of_capacity_waits():
    assert occupancy_reason(_idle(memory_used_mib=5999, memory_total_mib=10000)) is None
    assert occupancy_reason(_idle(memory_used_mib=6000, memory_total_mib=10000)) == WAIT_MEMORY


def test_unobservable_gpu_does_not_count_as_idle():
    assert occupancy_reason(GpuSample(False)) == WAIT_UNKNOWN
    assert occupancy_reason(_idle(memory_used_mib=None)) == WAIT_UNKNOWN


def test_query_cuda_occupancy_returns_a_sample():
    sample = query_cuda_occupancy()
    assert isinstance(sample.observable, bool)
    if sample.observable:
        assert sample.gpu_util is not None
        assert sample.encoder_util is not None
        assert sample.decoder_util is not None
        assert sample.memory_used_mib is not None
        assert sample.memory_total_mib


def _pipeline(tmp_path: Path, occupancy, *, device: str = "cuda") -> tuple[SubtitlePipeline, str]:
    _, settings = read_toml(Path("config.toml"))
    settings["subtitles"]["speech"]["speech_device"] = device
    engine = open_database(tmp_path / "gpu-idle.sqlite3", 5000)
    now = datetime.now(UTC).isoformat()
    sid = "g" * 32
    with engine.begin() as conn:
        bid = int(conn.execute(broadcasts.insert().values(
            platform="fixture", external_id="gpu-idle", account="demo", title="live",
        )).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id=sid, broadcast_id=bid, started_at=now, ended_at=now,
            recording_state="valid", comment_state="complete", mode="instant",
        ))
        conn.execute(segments.insert().values(
            id=sid, session_id=sid, state="valid", segment_no=1,
            temporary_path=str(tmp_path / "clip.part"), path=str(tmp_path / "clip.mp4"),
            speech_state="pending", ass_state="pending", raw_retained=False,
        ))
    pipe = SubtitlePipeline(engine, settings, None, Events(), gpu_occupancy=occupancy)
    return pipe, sid


def test_cuda_start_stays_pending_while_gpu_memory_is_held(tmp_path):
    pipe, sid = _pipeline(tmp_path, lambda: _idle(memory_used_mib=8000, memory_total_mib=10000, gpu_util=4))
    started: list[str] = []
    pipe.run_speech_for_segment = lambda seg_id: started.append(seg_id)
    try:
        pipe._start_speech_or_wait(sid)
        assert started == []
        with pipe.engine.connect() as conn:
            row = conn.execute(segments.select().where(segments.c.id == sid)).first()
        assert row.speech_state == "pending"
        assert row.speech_error == WAIT_MEMORY
        assert row.ass_state == "pending"
        assert pipe.run_ass_for_segment(sid)["ass_state"] == "pending"
        with pipe.engine.connect() as conn:
            row = conn.execute(segments.select().where(segments.c.id == sid)).first()
        assert row.ass_error is None
    finally:
        pipe.engine.dispose()


def test_cuda_start_runs_after_the_gpu_stays_idle(tmp_path):
    pipe, sid = _pipeline(tmp_path, lambda: _idle())
    started: list[str] = []
    pipe.run_speech_for_segment = lambda seg_id: started.append(seg_id) or {"speech_state": "interrupted"}
    try:
        pipe._start_speech_or_wait(sid)
        assert started == []
        assert pipe._cuda_wait_reason() == WAIT_SETTLE
        pipe._gpu_idle_since -= 3
        pipe._start_speech_or_wait(sid)
        assert started == [sid]
    finally:
        pipe.engine.dispose()


def test_cpu_device_does_not_wait_for_the_gpu(tmp_path):
    def forbidden():
        raise AssertionError("cpu では GPU を見ない")

    pipe, sid = _pipeline(tmp_path, forbidden, device="cpu")
    started: list[str] = []
    pipe.run_speech_for_segment = lambda seg_id: started.append(seg_id) or {"speech_state": "interrupted"}
    try:
        pipe._start_speech_or_wait(sid)
        assert started == [sid]
    finally:
        pipe.engine.dispose()


def test_cuda_start_block_and_nvml_fallback_branches(monkeypatch):
    import ctypes
    from types import SimpleNamespace

    from live_recorder_windows import gpu_idle

    monkeypatch.setattr(gpu_idle, "_devices_seen", False)
    monkeypatch.setattr(gpu_idle, "_library", lambda: None)
    assert gpu_idle.cuda_start_block() == "absent"
    assert gpu_idle.query_cuda_occupancy() == GpuSample(False)

    class _BadCount:
        def nvmlDeviceGetCount_v2(self, _ptr):
            raise OSError("boom")

    monkeypatch.setattr(gpu_idle, "_library", lambda: _BadCount())
    assert gpu_idle.cuda_start_block() == "absent"

    class _ZeroCount:
        def nvmlDeviceGetCount_v2(self, ptr):
            ptr._obj.value = 0
            return gpu_idle.NVML_SUCCESS

    monkeypatch.setattr(gpu_idle, "_library", lambda: _ZeroCount())
    assert gpu_idle.cuda_start_block() == "absent"
    assert gpu_idle.query_cuda_occupancy() == GpuSample(False)

    class _FakeNvml:
        def __init__(self, *, count=2, handle_ok=True, util_ok=True, enc_ok=True, mem_ok=True, zero_total=False):
            self.count = count
            self.handle_ok = handle_ok
            self.util_ok = util_ok
            self.enc_ok = enc_ok
            self.mem_ok = mem_ok
            self.zero_total = zero_total

        def nvmlDeviceGetCount_v2(self, ptr):
            ptr._obj.value = self.count
            return gpu_idle.NVML_SUCCESS

        def nvmlDeviceGetHandleByIndex_v2(self, index, ptr):
            if not self.handle_ok:
                return 1
            ptr._obj.value = index + 1
            return gpu_idle.NVML_SUCCESS

        def nvmlDeviceGetUtilizationRates(self, _handle, ptr):
            if not self.util_ok:
                return 1
            ptr._obj.gpu = 5
            ptr._obj.memory = 5
            return gpu_idle.NVML_SUCCESS

        def nvmlDeviceGetEncoderUtilization(self, _handle, val, _period):
            if not self.enc_ok:
                return 1
            val._obj.value = 3
            return gpu_idle.NVML_SUCCESS

        def nvmlDeviceGetDecoderUtilization(self, _handle, val, _period):
            val._obj.value = 2
            return gpu_idle.NVML_SUCCESS

        def nvmlDeviceGetMemoryInfo(self, handle, ptr):
            if not self.mem_ok:
                return 1
            if self.zero_total:
                ptr._obj.total = 512 * 1024
                ptr._obj.used = 0
                return gpu_idle.NVML_SUCCESS
            mib = 1024 * 1024
            if handle.value == 1:
                ptr._obj.total = 1000 * mib
                ptr._obj.used = 500 * mib
            else:
                ptr._obj.total = 1000 * mib
                ptr._obj.used = 100 * mib
            return gpu_idle.NVML_SUCCESS

    monkeypatch.setattr(gpu_idle, "_library", lambda: _FakeNvml())
    assert gpu_idle.cuda_start_block() is None
    sample = gpu_idle.query_cuda_occupancy()
    assert sample == GpuSample(True, 5, 3, 2, 500, 1000)

    # Once a device was seen, subsequent read errors stay None (wait instead of absent)
    monkeypatch.setattr(gpu_idle, "_library", lambda: None)
    assert gpu_idle.cuda_start_block() is None
    monkeypatch.setattr(gpu_idle, "_library", lambda: _BadCount())
    assert gpu_idle.cuda_start_block() is None
    monkeypatch.setattr(gpu_idle, "_library", lambda: _ZeroCount())
    assert gpu_idle.cuda_start_block() is None

    monkeypatch.setattr(gpu_idle, "_library", lambda: _FakeNvml(handle_ok=False))
    assert gpu_idle.query_cuda_occupancy() == GpuSample(False)
    monkeypatch.setattr(gpu_idle, "_library", lambda: _FakeNvml(util_ok=False))
    assert gpu_idle.query_cuda_occupancy() == GpuSample(False)
    monkeypatch.setattr(gpu_idle, "_library", lambda: _FakeNvml(enc_ok=False))
    assert gpu_idle.query_cuda_occupancy() == GpuSample(False)
    monkeypatch.setattr(gpu_idle, "_library", lambda: _FakeNvml(mem_ok=False))
    assert gpu_idle.query_cuda_occupancy() == GpuSample(False)
    monkeypatch.setattr(gpu_idle, "_library", lambda: _FakeNvml(count=1, zero_total=True))
    assert gpu_idle.query_cuda_occupancy() == GpuSample(False)

    # _library() failure paths
    monkeypatch.undo()
    monkeypatch.setattr(gpu_idle, "_nvml", None)
    monkeypatch.setattr(ctypes, "WinDLL", lambda _name: (_ for _ in ()).throw(OSError("no dll")))
    assert gpu_idle._library() is None

    monkeypatch.setattr(ctypes, "WinDLL", lambda _name: SimpleNamespace())
    assert gpu_idle._library() is None

    def _fail_init():
        return 99

    monkeypatch.setattr(ctypes, "WinDLL", lambda _name: SimpleNamespace(nvmlInit_v2=_fail_init))
    assert gpu_idle._library() is None

    def _ok_init():
        return gpu_idle.NVML_SUCCESS

    monkeypatch.setattr(ctypes, "WinDLL", lambda _name: SimpleNamespace(nvmlInit_v2=_ok_init))
    assert gpu_idle._library() is None
