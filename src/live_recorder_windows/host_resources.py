"""ダッシュボードのリソースゲージ用に、このPCの現在値だけを読む。

CPU と物理メモリは kernel32、GPU は字幕待機と同じ NVML 読取を使う。
履歴・外部通信・推論・追加パッケージは持たない。分母が無い項目は率にしない。
"""

from __future__ import annotations

import ctypes
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from .gpu_idle import (
    GPU_BUSY_UTILIZATION_PERCENT,
    MEMORY_IDLE_MAX_PERCENT,
    GpuSample,
    query_cuda_occupancy,
)

# 表示更新（250ms）のたびに取り直す。同時に届いた要求だけ短くまとめる。
CACHE_SECONDS = 0.1
PRIME_SECONDS = 0.15

_lock = threading.Lock()
_cpu_prev: tuple[int, int, int] | None = None
_cache: tuple[float, ResourceView, bool] | None = None


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


@dataclass(frozen=True)
class ResourceGauge:
    key: str
    label: str
    percent: int | None
    used: int | None = None
    total: int | None = None
    mark: int | None = None

    @property
    def over_mark(self) -> bool:
        return self.percent is not None and self.mark is not None and self.percent >= self.mark


@dataclass(frozen=True)
class ResourceView:
    sampled_at: datetime
    gauges: tuple[ResourceGauge, ...]


def reset_samples() -> None:
    global _cpu_prev, _cache
    with _lock:
        _cpu_prev = None
        _cache = None


def sample_resources(*, include_gpu: bool = True) -> ResourceView:
    global _cache
    with _lock:
        now = time.monotonic()
        if _cache is not None and _cache[2] is include_gpu and now - _cache[0] < CACHE_SECONDS:
            return _cache[1]
        view = _read(include_gpu)
        _cache = (now, view, include_gpu)
        return view


def _read(include_gpu: bool) -> ResourceView:
    cpu = _cpu_percent()
    ram_percent, ram_used, ram_total = _physical_memory()
    gauges = [
        ResourceGauge("cpu", "CPU", cpu),
        ResourceGauge("ram", "RAM", ram_percent, ram_used, ram_total),
    ]
    if include_gpu:
        gpu_percent, gpu_used, gpu_total = _gpu()
        gauges.extend((
            ResourceGauge("gpu", "GPU", gpu_percent, mark=GPU_BUSY_UTILIZATION_PERCENT),
            ResourceGauge("gpu-memory", "GPUメモリ", _ratio(gpu_used, gpu_total), gpu_used, gpu_total, mark=MEMORY_IDLE_MAX_PERCENT),
        ))
    return ResourceView(datetime.now(UTC), tuple(gauges))


def _cpu_percent() -> int | None:
    global _cpu_prev
    current = _system_times()
    if current is None:
        _cpu_prev = None
        return None
    previous = _cpu_prev
    if previous is None:
        time.sleep(PRIME_SECONDS)
        previous = current
        current = _system_times()
        if current is None:
            _cpu_prev = None
            return None
    _cpu_prev = current
    return _ratio(_busy(*current) - _busy(*previous), _span(current) - _span(previous))


def _busy(idle: int, kernel: int, user: int) -> int:
    return kernel + user - idle


def _span(times: tuple[int, int, int]) -> int:
    return times[1] + times[2]


def _system_times() -> tuple[int, int, int] | None:
    idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
    try:
        ok = ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
    except OSError:
        return None
    if not ok:
        return None
    return _filetime(idle), _filetime(kernel), _filetime(user)


def _filetime(value: _FILETIME) -> int:
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


def _physical_memory() -> tuple[int | None, int | None, int | None]:
    status = _MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(status)
    try:
        ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    except OSError:
        return None, None, None
    total = int(status.ullTotalPhys)
    avail = int(status.ullAvailPhys)
    if not ok or total <= 0 or avail < 0 or avail > total:
        return None, None, None
    return _clamp(int(status.dwMemoryLoad)), total - avail, total


def _gpu() -> tuple[int | None, int | None, int | None]:
    try:
        sample = query_cuda_occupancy()
    except OSError:
        sample = GpuSample(False)
    utils = (sample.gpu_util, sample.encoder_util, sample.decoder_util)
    percent = _clamp(max(utils)) if sample.observable and all(value is not None for value in utils) else None
    used = sample.memory_used_mib
    total = sample.memory_total_mib
    if not sample.observable or used is None or not total or used < 0:
        return percent, None, None
    return percent, used * 1024 * 1024, total * 1024 * 1024


def _ratio(used: int | None, total: int | None) -> int | None:
    if used is None or total is None or total <= 0 or used < 0:
        return None
    return _clamp(round(used * 100 / total))


def _clamp(value: int) -> int:
    return max(0, min(100, value))
