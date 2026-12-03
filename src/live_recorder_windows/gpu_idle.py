"""CUDA の音声字幕を始める前に、GPU が空いているかを見る。

NVML（ドライバの nvml.dll）だけを使う。追加の Python パッケージは置かない。
Windows では待機中のアプリも GPU デバイスを開いたままになり、プロセスごとの
使用メモリは返らない。判断はデバイス全体の使用率と使用メモリで行う。
"""

from __future__ import annotations

import ctypes
import threading
from dataclasses import dataclass

NVML_SUCCESS = 0
NVML_ERROR_ALREADY_INITIALIZED = 5

GPU_BUSY_UTILIZATION_PERCENT = 20
MEMORY_IDLE_MAX_PERCENT = 60
IDLE_SUSTAIN_SECONDS = 3.0
OBSERVATION_STALE_SECONDS = 8.0

WAIT_UTILIZATION = "GPU使用率が高いため待機しています"
WAIT_MEMORY = "GPUメモリが使用中のため待機しています"
WAIT_UNKNOWN = "GPUの使用状況を確認できないため待機しています"
WAIT_SETTLE = "GPUが空くまで待機しています"

_lock = threading.Lock()
_nvml = None


class _Utilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _Memory(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    ]


@dataclass(frozen=True)
class GpuSample:
    """observable が False のときは使用率かメモリを読めていない。"""

    observable: bool
    gpu_util: int | None = None
    encoder_util: int | None = None
    decoder_util: int | None = None
    memory_used_mib: int | None = None
    memory_total_mib: int | None = None


def occupancy_reason(sample: GpuSample) -> str | None:
    """空きなら None。使用中または未確認なら待機理由を返す。"""
    if not sample.observable:
        return WAIT_UNKNOWN
    utils = (sample.gpu_util, sample.encoder_util, sample.decoder_util)
    if any(value is None for value in utils) or sample.memory_used_mib is None or not sample.memory_total_mib:
        return WAIT_UNKNOWN
    if any(value >= GPU_BUSY_UTILIZATION_PERCENT for value in utils):
        return WAIT_UTILIZATION
    if sample.memory_used_mib * 100 >= sample.memory_total_mib * MEMORY_IDLE_MAX_PERCENT:
        return WAIT_MEMORY
    return None


_devices_seen = False


def cuda_start_block() -> str | None:
    """ドライバもGPUも無いときだけ absent。一度見えたあとの読取失敗は None（待機のまま）。"""
    global _devices_seen
    lib = _library()
    if lib is None:
        return None if _devices_seen else "absent"
    count = ctypes.c_uint(0)
    try:
        status = lib.nvmlDeviceGetCount_v2(ctypes.byref(count))
    except OSError:
        return None if _devices_seen else "absent"
    if status != NVML_SUCCESS or count.value == 0:
        return None if _devices_seen else "absent"
    _devices_seen = True
    return None


def query_cuda_occupancy() -> GpuSample:
    lib = _library()
    if lib is None:
        return GpuSample(False)
    count = ctypes.c_uint(0)
    if lib.nvmlDeviceGetCount_v2(ctypes.byref(count)) != NVML_SUCCESS or count.value == 0:
        return GpuSample(False)
    gpu_util = encoder_util = decoder_util = 0
    memory_used = memory_total = 0
    for index in range(count.value):
        handle = ctypes.c_void_p()
        if lib.nvmlDeviceGetHandleByIndex_v2(index, ctypes.byref(handle)) != NVML_SUCCESS:
            return GpuSample(False)
        sm = _percent(lib.nvmlDeviceGetUtilizationRates, handle, rates=True)
        enc = _percent(lib.nvmlDeviceGetEncoderUtilization, handle)
        dec = _percent(lib.nvmlDeviceGetDecoderUtilization, handle)
        memory = _memory_mib(lib, handle)
        if None in (sm, enc, dec, memory):
            return GpuSample(False)
        used, total = memory
        gpu_util = max(gpu_util, sm)
        encoder_util = max(encoder_util, enc)
        decoder_util = max(decoder_util, dec)
        if total > 0 and used * memory_total >= memory_used * total:
            memory_used, memory_total = used, total
    if memory_total <= 0:
        return GpuSample(False)
    return GpuSample(True, gpu_util, encoder_util, decoder_util, memory_used, memory_total)


def _library():
    global _nvml
    with _lock:
        if _nvml is not None:
            return _nvml
        try:
            lib = ctypes.WinDLL("nvml.dll")
        except OSError:
            return None
        init = getattr(lib, "nvmlInit_v2", None) or getattr(lib, "nvmlInit", None)
        if init is None:
            return None
        init.restype = ctypes.c_int
        if init() not in (NVML_SUCCESS, NVML_ERROR_ALREADY_INITIALIZED):
            return None
        try:
            lib.nvmlDeviceGetCount_v2.argtypes = [ctypes.POINTER(ctypes.c_uint)]
            lib.nvmlDeviceGetCount_v2.restype = ctypes.c_int
            lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
            lib.nvmlDeviceGetHandleByIndex_v2.restype = ctypes.c_int
            lib.nvmlDeviceGetUtilizationRates.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Utilization)]
            lib.nvmlDeviceGetUtilizationRates.restype = ctypes.c_int
            for name in ("nvmlDeviceGetEncoderUtilization", "nvmlDeviceGetDecoderUtilization"):
                fn = getattr(lib, name)
                fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)]
                fn.restype = ctypes.c_int
            lib.nvmlDeviceGetMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Memory)]
            lib.nvmlDeviceGetMemoryInfo.restype = ctypes.c_int
        except AttributeError:
            return None
        _nvml = lib
        return lib


def _percent(fn, handle, *, rates: bool = False) -> int | None:
    if rates:
        util = _Utilization()
        if fn(handle, ctypes.byref(util)) != NVML_SUCCESS:
            return None
        return int(util.gpu)
    value = ctypes.c_uint()
    period = ctypes.c_uint()
    if fn(handle, ctypes.byref(value), ctypes.byref(period)) != NVML_SUCCESS:
        return None
    return int(value.value)


def _memory_mib(lib, handle) -> tuple[int, int] | None:
    info = _Memory()
    if lib.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(info)) != NVML_SUCCESS or info.total <= 0:
        return None
    return int(info.used // (1024 * 1024)), int(info.total // (1024 * 1024))
