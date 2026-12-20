import ctypes
import errno
import hashlib
import msvcrt
import os
import re
import stat
import tempfile
import threading
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path


def checked_local_path(path: Path) -> Path:
    """Reject ambiguous paths and reparse points before using any managed path."""
    if not path.is_absolute() or path.drive.startswith(("\\\\", "//")) or ".." in path.parts:
        raise ValueError(f"ローカルの絶対パスが必要です: {path}")
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"再解析ポイントを含むパスです: {component}")
    return path.resolve()


def overlaps(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def require_ntfs(path: Path) -> None:
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    api.GetVolumeInformationW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
        wintypes.LPVOID, wintypes.LPWSTR, wintypes.DWORD,
    ]
    volume = ctypes.create_unicode_buffer(32768)
    filesystem = ctypes.create_unicode_buffer(64)
    checked = checked_local_path(path)
    existing = next((part for part in (checked, *checked.parents) if part.exists()), checked)
    if not api.GetVolumePathNameW(str(existing), volume, len(volume)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not api.GetVolumeInformationW(volume.value, None, 0, None, None, None, filesystem, len(filesystem)):
        raise ctypes.WinError(ctypes.get_last_error())
    if filesystem.value.upper() != "NTFS":
        raise ValueError("管理領域にはWindowsローカルNTFSが必要です")


def volume_mounted(path: Path) -> bool:
    """ドライブ未接続をファイル不在と区別する。未マウントは削除・欠損断定をしない。"""
    drive = path.drive
    if not drive or drive.startswith("\\\\"):
        return False
    return Path(drive + "\\").exists()


_FULL_PATH_TAIL = re.compile(r"""\s*[:：]?\s*['"（(\[]*(?:(?<![A-Za-z])[A-Za-z]:[\\/]|\\\\).*$""", re.DOTALL)
_JAPANESE = re.compile(r"[ぁ-んァ-ヶ一-龠]")


def file_failure_reason(
    exc: BaseException, *, video: Path | None = None, action: str = "書き込め", fallback: str | None = None,
) -> str:
    """ファイル操作の失敗を利用者向けの文にする。OSのエラー文とフルパスは含めない（詳細は呼び出し側がログへ残す）。

    `video` を渡すと、その録画の動画やドライブが無いことを先に原因とする。`action` は「書き込め」「削除でき」など。
    原因を特定できないときは `fallback`（省略時はファイル操作の文）を返す。
    """
    if video is not None:
        if not volume_mounted(video):
            return "保存先ドライブが接続されていません。接続してから再試行してください"
        if not os.path.isfile(video):
            return "動画ファイルが見つかりません。移動や削除をしていないか確認してください"
    unknown = fallback or f"ファイルを{action}ませんでした。詳しくはログを確認してください"
    # errno も winerror も無い OSError は、自前の文を持って送出したもの。下の文の扱いに回す。
    if isinstance(exc, OSError) and (exc.errno is not None or getattr(exc, "winerror", None) is not None):
        if isinstance(exc, FileExistsError):
            return "同じ名前のファイルがあるため上書きしませんでした"
        if isinstance(exc, PermissionError):
            return f"ファイルを{action}ません。使用中のアプリを閉じるか、保存先の権限を確認してください"
        if isinstance(exc, FileNotFoundError):
            return "ファイルかフォルダが見つかりません。保存先を確認してください"
        if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (39, 112):
            return "保存先の空き容量が足りません"
        return unknown
    # 自前の日本語の理由は残し、末尾のフルパスだけ落とす。ライブラリの英語の例外文は出さない。
    message = str(exc)
    if "[WinError " in message or "[Errno " in message:  # OSの文は日本語環境では日本語になる
        return unknown
    message = _FULL_PATH_TAIL.sub("", message)
    return message[:200] if _JAPANESE.search(message) else unknown


_session_locks: dict[str, threading.RLock] = {}
_session_guard = threading.Lock()


def session_work_lock(session_id: str) -> threading.RLock:
    """同一セッションの字幕生成・置換・削除を直列化する。"""
    with _session_guard:
        lock = _session_locks.get(session_id)
        if lock is None:
            lock = threading.RLock()
            _session_locks[session_id] = lock
        return lock


def busy_media_sessions() -> set[str]:
    """照合は処理中の録画を待たず、ファイル操作の予約前後も区別する。"""
    with _session_guard:
        locks = list(_session_locks.items())
    busy = set()
    for session_id, lock in locks:
        if lock.acquire(blocking=False):
            lock.release()
        else:
            busy.add(session_id)
    return busy


def file_identity(path: Path) -> tuple[int, int]:
    return _identity(checked_local_path(path).stat(), path)


@contextmanager
def open_owned_for_update(path: Path, expected_id: tuple[int, int]):
    """Hold the destination open without delete sharing before writing any bytes."""
    path = checked_local_path(path)
    with _owned_handle(path.parent, directory=True) as (_, _, directory), path.open("r+b") as stream:
        if directory.st_dev != expected_id[0] or _identity(os.fstat(stream.fileno()), path) != expected_id:
            raise ValueError("書込先のファイル実体が確認時点と一致しません")
        yield stream


def owned_file_size(path: Path, expected_id: tuple[int, int]) -> int:
    info = checked_local_path(path).stat()
    return info.st_size if _identity(info, path) == expected_id else 0


def owned_file_mtime(path: Path, expected_id: tuple[int, int]) -> float | None:
    """照合と同じstatから最終更新時刻を返す。別の実体の日時は使わない。"""
    info = checked_local_path(path).stat()
    return info.st_mtime if _identity(info, path) == expected_id else None


def _identity(info, path: Path) -> tuple[int, int]:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
        raise ValueError(f"一意に所有を照合できるファイルではありません: {path}")
    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"ファイル実体が再解析ポイントになりました: {path}")
    return info.st_dev, info.st_ino


@contextmanager
def _owned_descriptor(
    path: Path, *, directory=False, pinned_input=False, pinned_output=False, shared_read=False, read_for_update=False,
):
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                               wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    api.CreateFileW.restype = wintypes.HANDLE
    api.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    # データアクセスを要求しない属性専用ハンドルでは、Windowsが共有モードを強制しない。
    access = 0xA0 if directory else (0x80000000 if pinned_input or shared_read else 0x80 if pinned_output else 0x10080)
    if read_for_update:
        access |= 0x80000000  # 改名・削除と同じハンドルで内容も照合する。
    flags = 0x02200000 if directory else 0x00200000  # BACKUP_SEMANTICS / OPEN_REPARSE_POINT
    share = 7 if shared_read else 3 if directory or pinned_output else 1
    handle = api.CreateFileW(str(path), access, share, None, 3, flags, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except OSError:
        api.CloseHandle(handle)
        raise
    try:
        details = os.fstat(descriptor)
        if details.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("確認後に管理パスの実体が変わりました")
        yield api, descriptor, details
    finally:
        os.close(descriptor)


@contextmanager
def _owned_handle(path: Path, *, directory=False, pinned_input=False, pinned_output=False):
    with _owned_descriptor(
        path, directory=directory, pinned_input=pinned_input, pinned_output=pinned_output,
    ) as (api, descriptor, info):
        yield api, msvcrt.get_osfhandle(descriptor), info


def read_owned_for_check(path: Path, expected_id: tuple[int, int], limit: int) -> bytes:
    """照合専用。書込み・削除も共有して公開を妨げず、開いた世代の内容だけを読む。"""
    path = checked_local_path(path)
    with _owned_descriptor(path, shared_read=True) as (_, descriptor, info):
        if _identity(info, path) != expected_id:
            raise ValueError("照合中にファイルの実体が変わりました")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            return stream.read(limit)


@contextmanager
def reserve_media_output(path: Path):
    """Pin an exclusively created temporary file so a child cannot truncate an external replacement."""
    path = checked_local_path(path)
    with path.open("xb") as stream:
        identity = _identity(os.fstat(stream.fileno()), path)
    with (
        _owned_handle(path.parent, directory=True) as (_, _, directory),
        _owned_handle(path, pinned_output=True) as (_, _, info),
    ):
        if _identity(info, path) != identity or directory.st_dev != identity[0]:
            raise ValueError("一時ファイルの所有を確認できません")
        yield identity


@contextmanager
def pin_media_directory(path: Path):
    """照合から管理情報の確定まで保存先の改名・削除を防ぐ。"""
    with _owned_handle(checked_local_path(path), directory=True) as (_, _, directory):
        yield directory


def _content_digest(descriptor) -> str:
    with os.fdopen(descriptor, "rb", closefd=False) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def owned_content_id(path: Path, expected_id: tuple[int, int]) -> tuple[int, str]:
    with _owned_descriptor(checked_local_path(path), pinned_input=True) as (_, descriptor, info):
        if _identity(info, path) != expected_id:
            raise ValueError("内容の照合前にファイル実体が変更されました")
        return info.st_size, _content_digest(descriptor)


def _check_content(descriptor, info, expected_content):
    if expected_content is None:
        return
    size, digest = expected_content
    if info.st_size != size or _content_digest(descriptor) != digest:
        raise ValueError("ファイルの内容が記録と一致しません")


@contextmanager
def pin_media_input(path: Path, expected_id: tuple[int, int], *, expected_content: tuple[int, str] | None = None):
    """Keep the checked input generation at its path while the media tool opens it."""
    path = checked_local_path(path)
    with (
        pin_media_directory(path.parent) as directory,
        _owned_descriptor(path, pinned_input=True) as (_, descriptor, info),
    ):
        if _identity(info, path) != expected_id or directory.st_dev != expected_id[0]:
            raise ValueError("入力メディアの所有を確認できません")
        _check_content(descriptor, info, expected_content)
        yield


class _RenameInfo(ctypes.Structure):
    _fields_ = [
        ("replace_existing", wintypes.BOOL), ("root_directory", wintypes.HANDLE),
        ("name_length", wintypes.DWORD), ("name", wintypes.WCHAR * 1),
    ]


def publish_new(
    source: Path, destination: Path, *, expected_id: tuple[int, int] | None = None,
    expected_content: tuple[int, str] | None = None,
) -> None:
    """Publish a new file without replacing an existing name on Windows."""
    source = checked_local_path(source)
    destination = checked_local_path(destination)
    if source == destination or source.parent != destination.parent:
        raise ValueError("異なる名前の同一ディレクトリ内の確定先が必要です")
    name = str(destination).encode("utf-16-le")
    size = max(ctypes.sizeof(_RenameInfo), _RenameInfo.name.offset + len(name) + ctypes.sizeof(wintypes.WCHAR))
    storage = ctypes.create_string_buffer(size)
    info = _RenameInfo.from_buffer(storage)
    with _owned_handle(destination.parent, directory=True) as (_, _, directory):
        with _owned_descriptor(source, read_for_update=expected_content is not None) as (api, descriptor, details):
            identity = _identity(details, source)
            if identity[0] != directory.st_dev or (expected_id is not None and identity != expected_id):
                raise ValueError("公開前にファイル実体が変更されました")
            _check_content(descriptor, details, expected_content)
            handle = msvcrt.get_osfhandle(descriptor)
            info.name_length = len(name)
            ctypes.memmove(ctypes.addressof(storage) + _RenameInfo.name.offset, name, len(name))
            if not api.SetFileInformationByHandle(handle, 3, storage, size):
                raise ctypes.WinError(ctypes.get_last_error())


def _rename_handle(api, handle, target: Path, *, replace_existing: bool) -> None:
    name = str(target).encode("utf-16-le")
    size = max(ctypes.sizeof(_RenameInfo), _RenameInfo.name.offset + len(name) + ctypes.sizeof(wintypes.WCHAR))
    storage = ctypes.create_string_buffer(size)
    info = _RenameInfo.from_buffer(storage)
    info.replace_existing = replace_existing
    info.name_length = len(name)
    ctypes.memmove(ctypes.addressof(storage) + _RenameInfo.name.offset, name, len(name))
    if not api.SetFileInformationByHandle(handle, 3, storage, size):
        raise ctypes.WinError(ctypes.get_last_error())


def replace_owned(
    source: Path, destination: Path, expected_id: tuple[int, int], *,
    parked_path: Path | None = None, source_id: tuple[int, int] | None = None,
) -> None:
    """照合した宛先ハンドルを握ったまま、その実体を退避してから新しいファイルへ置き換える。"""
    source = checked_local_path(source)
    destination = checked_local_path(destination)
    if source == destination or source.parent != destination.parent:
        raise ValueError("同一ディレクトリ内の別ファイルから置換する必要があります")
    parked = checked_local_path(parked_path) if parked_path else destination.with_name(
        f".{destination.name}.{os.urandom(8).hex()}.replaced"
    )
    if parked.parent != destination.parent or parked in {source, destination}:
        raise ValueError("退避先は同一ディレクトリ内の別名である必要があります")
    with (
        _owned_handle(destination.parent, directory=True) as (_, _, directory),
        _owned_handle(destination) as (api, dest_handle, details),
    ):
        if _identity(details, destination) != expected_id:
            raise ValueError("置換前にファイル実体が変更されました")
        volume = details.st_dev
        if directory.st_dev != volume:
            raise ValueError("字幕の保存先ボリュームを確認できません")
        _rename_handle(api, dest_handle, parked, replace_existing=False)
        try:
            with _owned_handle(source) as (_, src_handle, src_details):
                identity = _identity(src_details, source)
                if identity[0] != volume or (source_id is not None and identity != source_id):
                    raise ValueError("同一ボリューム上の一時ファイルが必要です")
                _rename_handle(api, src_handle, destination, replace_existing=False)
        except BaseException:
            try:
                _rename_handle(api, dest_handle, destination, replace_existing=False)
            except (OSError, ValueError):
                pass
            raise
        if parked_path:
            return
        disposition = wintypes.BOOL(True)
        if not api.SetFileInformationByHandle(dest_handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
            raise ctypes.WinError(ctypes.get_last_error())


def move_owned(source: Path, destination: Path, expected_id: tuple[int, int]) -> None:
    """同一ボリューム上の照合済みファイルを、既存名を置き換えずに別フォルダへ移す。"""
    source = checked_local_path(source)
    destination = checked_local_path(destination)
    if source == destination:
        raise ValueError("移動元と移動先が同じです")
    with (
        _owned_handle(destination.parent, directory=True) as (_, _, directory),
        _owned_handle(source) as (api, handle, details),
    ):
        if _identity(details, source) != expected_id:
            raise ValueError("移動前にファイル実体が変更されました")
        if directory.st_dev != expected_id[0]:
            raise ValueError("移動先が同一ボリュームではありません")
        _rename_handle(api, handle, destination, replace_existing=False)


def remove_owned(
    path: Path, expected_id: tuple[int, int], *, require_empty: bool = False, expected_content: tuple[int, str] | None = None,
) -> None:
    with _owned_descriptor(checked_local_path(path), read_for_update=expected_content is not None) as (api, descriptor, details):
        if _identity(details, path) != expected_id or (require_empty and details.st_size):
            raise ValueError("削除前にファイル実体が変更されました")
        _check_content(descriptor, details, expected_content)
        handle = msvcrt.get_osfhandle(descriptor)
        disposition = wintypes.BOOL(True)
        if not api.SetFileInformationByHandle(handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
            raise ctypes.WinError(ctypes.get_last_error())


def write_new(path: Path, content: bytes) -> None:
    path = checked_local_path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    identity = file_identity(temporary)
    try:
        publish_new(temporary, path, expected_id=identity)
    except (OSError, ValueError):
        if temporary.exists():
            remove_owned(temporary, identity)
        raise
