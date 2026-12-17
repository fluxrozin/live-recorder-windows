"""リソースゲージは、分母がある現在値だけを率にする。"""

from pathlib import Path

import pytest

from live_recorder_windows.gpu_idle import GPU_BUSY_UTILIZATION_PERCENT, MEMORY_IDLE_MAX_PERCENT, GpuSample
from live_recorder_windows.host_resources import CACHE_SECONDS, ResourceGauge, reset_samples, sample_resources
from live_recorder_windows.recorder import METRICS_INTERVAL_MS


@pytest.fixture(autouse=True)
def _clean_samples():
    reset_samples()
    yield
    reset_samples()


def _patch(monkeypatch, times, gpu=None):
    import live_recorder_windows.host_resources as host

    reset_samples()
    sequence = iter(times)
    monkeypatch.setattr(host, "CACHE_SECONDS", 0)
    monkeypatch.setattr(host, "_system_times", lambda: next(sequence))
    monkeypatch.setattr(host.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(host, "_physical_memory", lambda: (40, 4_000_000_000, 10_000_000_000))
    monkeypatch.setattr(host, "query_cuda_occupancy", lambda: gpu or GpuSample(False))


def test_gpu_meters_are_over_the_mark_at_the_threshold():
    assert ResourceGauge("gpu", "GPU", 19, mark=20).over_mark is False
    assert ResourceGauge("gpu", "GPU", 20, mark=20).over_mark is True
    assert ResourceGauge("gpu-memory", "GPUメモリ", 60, mark=60).over_mark is True
    assert ResourceGauge("cpu", "CPU", 90).over_mark is False


def test_resource_refresh_uses_the_metrics_interval():
    assert METRICS_INTERVAL_MS == 250
    assert CACHE_SECONDS * 1000 < METRICS_INTERVAL_MS
    webui = Path(__file__).parents[1] / "src" / "live_recorder_windows" / "webui"
    root = webui / "templates" / "app"
    # リソースはホームに置かず、システムの計器だけを計測間隔（250ms）で読み直す（Z3）
    home = (root / "pages" / "home.html").read_text(encoding="utf-8")
    assert "system/meters" not in home and "meters" not in home
    system = (root / "pages" / "system.html").read_text(encoding="utf-8")
    assert 'data-src="/partials/system/meters" data-on="settings metrics" data-periodic="metrics"' in system
    partial = (root / "partials" / "system_meters.html").read_text(encoding="utf-8")
    assert "sampled_at" not in partial
    sse = (webui / "static" / "app" / "js" / "core" / "sse.js").read_text(encoding="utf-8")
    assert '"metrics"' in sse and "250" in sse and "document.hidden" in sse


def test_cpu_percent_comes_from_the_interval(monkeypatch):
    _patch(monkeypatch, [(100, 200, 50), (150, 300, 100), (200, 400, 150)])
    first = sample_resources()
    assert first.gauges[0].percent == 67
    second = sample_resources()
    assert second.gauges[0].percent == 67


def test_flat_cpu_counter_stays_unknown(monkeypatch):
    _patch(monkeypatch, [(100, 200, 50), (100, 200, 50)])
    assert sample_resources().gauges[0].percent is None


def test_ram_keeps_percent_and_bytes(monkeypatch):
    _patch(monkeypatch, [(100, 200, 50), (160, 260, 90)])
    ram = sample_resources().gauges[1]
    assert ram.percent == 40
    assert ram.used == 4_000_000_000
    assert ram.total == 10_000_000_000


def test_cpu_device_omits_gpu_meters_and_skips_nvml(monkeypatch):
    import live_recorder_windows.host_resources as host

    _patch(monkeypatch, [(100, 200, 50), (160, 260, 90), (220, 320, 130)], GpuSample(True, 12, 0, 0, 4096, 16384))
    monkeypatch.setattr(host, "CACHE_SECONDS", 10)

    def fail_query():
        raise AssertionError("NVMLを読まない")

    monkeypatch.setattr(host, "query_cuda_occupancy", fail_query)
    hidden = sample_resources(include_gpu=False)
    assert [item.key for item in hidden.gauges] == ["cpu", "ram"]
    monkeypatch.setattr(host, "query_cuda_occupancy", lambda: GpuSample(True, 12, 0, 0, 4096, 16384))
    shown = sample_resources(include_gpu=True)
    assert [item.key for item in shown.gauges] == ["cpu", "ram", "gpu", "gpu-memory"]


def test_missing_gpu_is_unknown(monkeypatch):
    _patch(monkeypatch, [(100, 200, 50), (160, 260, 90)])
    view = sample_resources()
    assert view.gauges[2].percent is None
    assert view.gauges[3].percent is None
    assert view.gauges[3].used is None


def test_gpu_usage_and_memory(monkeypatch):
    gpu = GpuSample(True, 12, 0, 0, 4096, 16384)
    _patch(monkeypatch, [(100, 200, 50), (160, 260, 90)], gpu)
    view = sample_resources()
    assert view.gauges[2].percent == 12
    assert view.gauges[2].mark == GPU_BUSY_UTILIZATION_PERCENT
    assert view.gauges[0].mark is None
    memory = view.gauges[3]
    assert memory.percent == 25
    assert memory.mark == MEMORY_IDLE_MAX_PERCENT
    assert memory.used == 4096 * 1024 * 1024
    assert memory.total == 16384 * 1024 * 1024


def test_gpu_bar_uses_the_highest_of_compute_encode_decode(monkeypatch):
    gpu = GpuSample(True, 4, 30, 18, 1024, 8192)
    _patch(monkeypatch, [(100, 200, 50), (160, 260, 90)], gpu)
    assert sample_resources().gauges[2].percent == 30


def test_incomplete_gpu_engines_stay_unknown(monkeypatch):
    gpu = GpuSample(True, 4, None, 18, 1024, 8192)
    _patch(monkeypatch, [(100, 200, 50), (160, 260, 90)], gpu)
    view = sample_resources()
    assert view.gauges[2].percent is None
    assert view.gauges[3].percent == 12


def test_zero_gpu_memory_is_zero_not_unknown(monkeypatch):
    gpu = GpuSample(True, 0, 0, 0, 0, 8192)
    _patch(monkeypatch, [(100, 200, 50), (160, 260, 90)], gpu)
    memory = sample_resources().gauges[3]
    assert memory.percent == 0
    assert memory.used == 0
