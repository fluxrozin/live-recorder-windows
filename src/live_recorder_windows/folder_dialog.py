"""保存先を選ぶWindowsのフォルダ選択ダイアログ。"""

from __future__ import annotations

import ctypes
import queue
import threading
import uuid
from ctypes import HRESULT, POINTER, WINFUNCTYPE, byref, c_void_p, wintypes

_ole32 = ctypes.WinDLL("ole32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_COINIT_APARTMENTTHREADED = 0x2
_CLSCTX_INPROC_SERVER = 0x1
_FOS_NOCHANGEDIR = 0x8
_FOS_PICKFOLDERS = 0x20
_FOS_FORCEFILESYSTEM = 0x40
_FOS_PATHMUSTEXIST = 0x800
_FOS_DONTADDTORECENT = 0x02000000
_SIGDN_FILESYSPATH = 0x80058000
_ERROR_CANCELLED = 1223
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TOOLWINDOW = 0x00000080
_WS_POPUP = 0x80000000

_ole32.CoInitializeEx.argtypes = [c_void_p, wintypes.DWORD]
_ole32.CoInitializeEx.restype = ctypes.c_long
_ole32.CoTaskMemFree.argtypes = [c_void_p]
_ole32.CoTaskMemFree.restype = None
_user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, c_void_p, c_void_p, c_void_p,
]
_user32.CreateWindowExW.restype = wintypes.HWND
_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.restype = wintypes.BOOL
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, c_void_p]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
_user32.AttachThreadInput.restype = wintypes.BOOL
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid(text: str) -> GUID:
    value = uuid.UUID(text)
    return GUID(value.time_low, value.time_mid, value.time_hi_version, (ctypes.c_ubyte * 8)(*value.bytes[8:]))


_CLSID_FILE_OPEN_DIALOG = _guid("{DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7}")
_IID_FILE_OPEN_DIALOG = _guid("{d57c7288-d4ad-4768-be02-9d969532d960}")
_IID_SHELL_ITEM = _guid("{43826d1e-e718-42ee-bc55-a1e261c37bfe}")

_ole32.CoCreateInstance.argtypes = [POINTER(GUID), c_void_p, wintypes.DWORD, POINTER(GUID), POINTER(c_void_p)]
_ole32.CoCreateInstance.restype = HRESULT
_shell32.SHCreateItemFromParsingName.argtypes = [wintypes.LPCWSTR, c_void_p, POINTER(GUID), POINTER(c_void_p)]
_shell32.SHCreateItemFromParsingName.restype = HRESULT


class FolderDialogBusy(Exception):
    """別のフォルダ選択が開いている。"""


def _method(pointer, index, restype, *argtypes):
    table = ctypes.cast(pointer, POINTER(POINTER(c_void_p)))[0]
    function = WINFUNCTYPE(restype, c_void_p, *argtypes)(table[index])

    def call(*args):
        return function(pointer, *args)

    return call


def _release(pointer) -> None:
    if pointer:
        _method(pointer, 2, ctypes.c_ulong)()


def _create_dialog():
    dialog = c_void_p()
    _ole32.CoCreateInstance(
        byref(_CLSID_FILE_OPEN_DIALOG), None, _CLSCTX_INPROC_SERVER, byref(_IID_FILE_OPEN_DIALOG), byref(dialog),
    )
    return dialog


def probe_folder_dialog() -> None:
    """ダイアログを表示せず、フォルダ選択に必要なCOMオブジェクトを作って解放する。"""
    code = _ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED) & 0xFFFFFFFF
    if code not in {0, 1}:
        raise OSError(f"CoInitializeEx failed: {code:#x}")
    dialog = _create_dialog()
    try:
        options = wintypes.DWORD()
        _method(dialog, 10, HRESULT, POINTER(wintypes.DWORD))(byref(options))
        _method(dialog, 9, HRESULT, wintypes.DWORD)(
            options.value | _FOS_PICKFOLDERS | _FOS_FORCEFILESYSTEM | _FOS_PATHMUSTEXIST,
        )
    finally:
        _release(dialog)


def _shell_item(path: str):
    item = c_void_p()
    _shell32.SHCreateItemFromParsingName(path, None, byref(_IID_SHELL_ITEM), byref(item))
    return item


def _result_path(dialog) -> str:
    item = c_void_p()
    _method(dialog, 19, HRESULT, POINTER(c_void_p))(byref(item))
    try:
        text = c_void_p()
        _method(item, 5, HRESULT, wintypes.DWORD, POINTER(c_void_p))(_SIGDN_FILESYSPATH, byref(text))
        try:
            return ctypes.wstring_at(text) if text else ""
        finally:
            if text:
                _ole32.CoTaskMemFree(text)
    finally:
        _release(item)


def _owner_window():
    hwnd = _user32.CreateWindowExW(
        _WS_EX_TOPMOST | _WS_EX_TOOLWINDOW, "Static", "保存先フォルダを選択", _WS_POPUP,
        0, 0, 0, 0, None, None, None, None,
    )
    current = _kernel32.GetCurrentThreadId()
    other = _user32.GetWindowThreadProcessId(_user32.GetForegroundWindow(), None) if hwnd else 0
    attached = bool(hwnd and other and other != current and _user32.AttachThreadInput(current, other, True))
    if hwnd:
        _user32.SetForegroundWindow(hwnd)
    return hwnd, (current, other) if attached else None


def _show(initial: str | None) -> str | None:
    dialog = _create_dialog()
    hwnd = None
    attached = None
    try:
        options = wintypes.DWORD()
        _method(dialog, 10, HRESULT, POINTER(wintypes.DWORD))(byref(options))
        _method(dialog, 9, HRESULT, wintypes.DWORD)(
            options.value | _FOS_PICKFOLDERS | _FOS_FORCEFILESYSTEM | _FOS_PATHMUSTEXIST
            | _FOS_NOCHANGEDIR | _FOS_DONTADDTORECENT,
        )
        _method(dialog, 13, HRESULT, wintypes.LPCWSTR)("保存先フォルダを選択")
        _method(dialog, 14, HRESULT, wintypes.LPCWSTR)("このフォルダを選択")
        if initial:
            try:
                item = _shell_item(initial)
            except OSError:
                item = None
            if item:
                try:
                    _method(dialog, 12, HRESULT, c_void_p)(item)
                finally:
                    _release(item)
        hwnd, attached = _owner_window()
        try:
            _method(dialog, 3, HRESULT, wintypes.HWND)(hwnd or 0)
        except OSError as exc:
            if exc.winerror == _ERROR_CANCELLED:
                return None
            raise
        return _result_path(dialog)
    finally:
        _release(dialog)
        if attached:
            _user32.AttachThreadInput(attached[0], attached[1], False)
        if hwnd:
            _user32.DestroyWindow(hwnd)


_busy = threading.Lock()
_jobs: queue.Queue | None = None
_jobs_guard = threading.Lock()


def _loop() -> None:
    code = _ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED) & 0xFFFFFFFF
    init_error = None if code in {0, 1} else OSError(f"CoInitializeEx failed: {code:#x}")
    assert _jobs is not None
    while True:
        initial, box = _jobs.get()
        if init_error is not None:
            box.put((None, init_error))
            continue
        try:
            box.put((_show(initial), None))
        except Exception as exc:
            box.put((None, exc))


def _worker() -> queue.Queue:
    global _jobs
    with _jobs_guard:
        if _jobs is None:
            _jobs = queue.Queue()
            threading.Thread(target=_loop, name="folder-dialog", daemon=True).start()
        return _jobs


def pick_folder(initial: str | None = None) -> str | None:
    """選択されたフォルダ。取消は None。同時に一つだけ開く。"""
    if not _busy.acquire(blocking=False):
        raise FolderDialogBusy()
    try:
        box: queue.Queue = queue.Queue(1)
        _worker().put((initial, box))
        result, error = box.get()
        if error:
            raise error
        return result
    finally:
        _busy.release()
