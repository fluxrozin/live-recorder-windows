"""書込専用の秘密保存（ルート .env）。値は返さず、設定済み／未設定だけを公開する。

値は Windows DPAPI（現在のユーザー）で暗号化して `NAME="dpapi:v1:<base64>"` として置く。ファイルは所有者だけが
読めるACLにする。バックアップやドライブの複製からも平文が読まれないようにするためで、同じWindowsユーザーで
なければ復号できない（別のPC・ユーザーへ移したときは「復号できません」と表示し、再入力を求める）。
旧版の平文の値は読み込み時に暗号化して書き直す。プロセス環境変数が優先する扱いは従来どおり。
"""

import base64
import ctypes
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from .files import checked_local_path
from .runtime import exclusive

logger = logging.getLogger("live_recorder_windows")

NAME = re.compile(r"LIVE_RECORDER_[A-Z0-9_]{1,64}")
LABELS = {
    "twitcasting_client_id_env": "ツイキャス Client ID",
    "twitcasting_client_secret_env": "ツイキャス Client Secret",
    "sign_api_key_env": "Euler Stream APIキー",
}
SPEECH_LABELS = {
    "hf_token_env": "Hugging Face トークン（任意）",
}
ALL_LABELS = {**LABELS, **SPEECH_LABELS}
PREFIX = "dpapi:v1:"
INSTAGRAM_SESSION = "LIVE_RECORDER_INSTAGRAM_SESSION"
TRIAL_SESSION = "LIVE_RECORDER_INSTAGRAM_TRIAL_SESSION"
SESSION_KEYS = (INSTAGRAM_SESSION, TRIAL_SESSION)
_ENTROPY = "live-recorder-windows/secret/v1/"


class SecretUnavailable(RuntimeError):
    """DPAPI を使えない、または復号できない。"""


def _parse(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator and NAME.fullmatch(key.strip()):
            values[key.strip()] = value.strip().strip('"')
    return values


if sys.platform == "win32":
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _CRYPTPROTECT_UI_FORBIDDEN = 0x1

    def _blob(data: bytes) -> tuple[_Blob, ctypes.Array]:
        buffer = ctypes.create_string_buffer(data, len(data))
        return _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _blob_ptr = ctypes.POINTER(_Blob)
    _crypt32.CryptProtectData.argtypes = [
        _blob_ptr, wintypes.LPCWSTR, _blob_ptr, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, _blob_ptr,
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        _blob_ptr, ctypes.c_void_p, _blob_ptr, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, _blob_ptr,
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    def _call(function, data: bytes, entropy: bytes) -> bytes:
        source, source_buffer = _blob(data)
        extra, extra_buffer = _blob(entropy)
        out = _Blob()
        if function is _crypt32.CryptProtectData:
            ok = function(ctypes.byref(source), "LiveRecorder secret", ctypes.byref(extra), None, None,
                          _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
        else:
            ok = function(ctypes.byref(source), None, ctypes.byref(extra), None, None,
                          _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
        del source_buffer, extra_buffer
        if not ok:
            raise SecretUnavailable(f"DPAPI処理に失敗しました（WinError {ctypes.get_last_error()}）")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(out.pbData)

    def protect(name: str, value: str) -> str:
        sealed = _call(_crypt32.CryptProtectData, value.encode("utf-8"), (_ENTROPY + name).encode("ascii"))
        return PREFIX + base64.b64encode(sealed).decode("ascii")

    def unprotect(name: str, stored: str) -> str:
        if not stored.startswith(PREFIX):
            return stored
        try:
            sealed = base64.b64decode(stored[len(PREFIX):], validate=True)
        except ValueError as exc:
            raise SecretUnavailable("暗号化された値の形式が不正です") from exc
        plain = _call(_crypt32.CryptUnprotectData, sealed, (_ENTROPY + name).encode("ascii"))
        try:
            return plain.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SecretUnavailable("復号した値を読めません") from exc
else:  # 製品はWindows専用。開発環境の補助として平文のまま扱う。
    def protect(name: str, value: str) -> str:
        return value

    def unprotect(name: str, stored: str) -> str:
        if stored.startswith(PREFIX):
            raise SecretUnavailable("このOSではDPAPIで保存した値を復号できません")
        return stored


class SecretEnvironmentLocked(ValueError):
    """プロセス環境変数が優先されている名前はファイルから変更しない。"""


class Secrets:
    """プロセス環境を優先し、無ければ起動時に読んだ .env を使う（変更は再起動後に反映）。"""

    def __init__(self, root: Path):
        self.path = checked_local_path(root / ".env")
        self._write_lock = threading.Lock()  # 同じプロセス内の保存・削除は順に処理する（ファイルロックは待たない）
        self._pending_read: set[str] = set()
        self.reload()
        self._encrypt_plaintext()
        self.stored = self._saved.copy()
        for key in SESSION_KEYS:
            self.stored.pop(key, None)

    def instagram_session(self, *, trial=False):
        """このルートの指定されたDPAPI値だけを使用する。環境からは取り込まない。"""
        key = TRIAL_SESSION if trial else INSTAGRAM_SESSION
        with self._write_lock:
            if key in self._pending_read:
                self._read_saved()
            if self.state(key) == "unset":
                return None
            if self.state(key) != "stored":
                raise SecretUnavailable("Instagramセッションを利用できません")
            return self._saved[key]

    def save_instagram_session(self, value: str | None, *, trial=False):
        if sys.platform != "win32":
            raise SecretUnavailable("Instagramセッションを変更できません")
        if value is not None and not 0 < len(value) <= 65536:
            raise SecretUnavailable("Instagramセッションのサイズが不正です")
        key = TRIAL_SESSION if trial else INSTAGRAM_SESSION
        sealed = protect(key, value) if value is not None else None

        def replace(name, stored):
            if name != key:
                return stored
            if trial and stored and value is not None:
                raise SecretUnavailable("既存の試験セッションは上書きできません")
            return sealed

        self._rewrite(replace, changed=(key,))
        if self.instagram_session(trial=trial) != value:
            raise SecretUnavailable("Instagramセッションの保存を確認できません")

    def activate_instagram_test(self, *, auth_only=False) -> bool:
        """専用の試験発行時のみ、同じ保存世代の値を反映する。"""
        from .instagram_preparation import AUTH_CREDENTIALS, CREDENTIALS, login_name

        with self._write_lock:
            names = [key for key, _ in (AUTH_CREDENTIALS if auth_only else CREDENTIALS).values()]
            if any(self.state(name) != "stored" for name in names):
                return False
            if auth_only and any(not self._raw.get(name, "").startswith(PREFIX) for name in names):
                return False
            values = {name: self._saved[name] for name in names}
            if auth_only:
                user = AUTH_CREDENTIALS["instagram_user"][0]
                values[user] = login_name(values[user])
            self.stored.update(values)
            return True

    def get(self, name: str) -> str | None:
        if name in SESSION_KEYS:
            return None  # 通常セッションの読取は instagram_session() に限定する。
        return os.environ.get(name) or self.stored.get(name) or None

    def state(self, name: str) -> str:
        """値は返さず、置換後の読み戻しが未完なら以前の状態も返さない。"""
        if name not in SESSION_KEYS and os.environ.get(name):
            return "environment"
        if name in self._pending_read:
            return "unverified"
        if name in self._unreadable:
            return "unreadable"
        return "stored" if self._saved.get(name) else "unset"

    def reload(self) -> None:
        with self._write_lock:
            self._read_saved()

    def _read_saved(self) -> None:
        try:
            raw = _parse(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if self._pending_read:
                raise
            raw = {}
        saved, unreadable = self._decrypt(raw)
        self._raw = raw
        self._saved, self._unreadable = saved, unreadable
        self._pending_read.clear()

    def checked_state(self, name: str) -> str:
        """書込側の状態だけを再照合する。起動時の実効値は維持する。"""
        with self._write_lock:
            if name in self._pending_read:
                self._read_saved()
            return self.state(name)

    @staticmethod
    def _decrypt(raw: dict[str, str]) -> tuple[dict[str, str], set[str]]:
        saved: dict[str, str] = {}
        unreadable: set[str] = set()
        for name, stored in raw.items():
            if not stored:
                continue
            if name in SESSION_KEYS and not stored.startswith(PREFIX):
                unreadable.add(name)
                continue
            try:
                saved[name] = unprotect(name, stored)
            except SecretUnavailable:
                unreadable.add(name)  # 別ユーザー・別PCへ移した値など。値は推測せず未設定扱い＋再入力の案内
        return saved, unreadable

    def _encrypt_plaintext(self) -> None:
        """旧版の平文の値を暗号化して書き直す。書き直せなくても読み込んだ値はそのまま使う。"""
        if sys.platform != "win32":
            return
        plain = [name for name, stored in self._raw.items()
                 if name not in SESSION_KEYS and stored and not stored.startswith(PREFIX)]
        if not plain:
            return
        try:
            self._rewrite(lambda name, stored: protect(name, stored) if name not in SESSION_KEYS
                          and stored and not stored.startswith(PREFIX) else stored)
            # 名前・値は出さず、件数と例外の種類だけを残す。
            logger.info(".env converted to DPAPI entries=%d", len(plain))
        except (OSError, SecretUnavailable, subprocess.SubprocessError, ValueError) as exc:
            logger.warning(".env DPAPI conversion deferred kind=%s", type(exc).__name__)

    def write(self, name: str, value: str | None) -> None:
        """value=None で削除。ルート .env を共通ロック下で原子的に更新し、未知行を保持する。"""
        self.write_many({name: value})

    def write_many(self, values: dict[str, str | None]) -> None:
        """すべての値を検証・暗号化してから一度の置換で保存する。"""
        sealed = {}
        for name, value in values.items():
            if os.environ.get(name):
                raise SecretEnvironmentLocked("プロセス環境変数が優先されているため変更できません")
            if not NAME.fullmatch(name) or (value is not None and (
                    not value or len(value) > 512 or any(c in value for c in "\r\n\x00\"'"))):
                raise ValueError("秘密の名前または値が不正です")
            sealed[name] = protect(name, value) if value is not None else None

        self._rewrite(sealed.get, changed=tuple(sealed))

    def _rewrite(self, transform, *, changed: tuple[str, ...] = ()) -> None:
        """各秘密行を transform(name, stored) で置き換える（None なら行を消す）。未知行と順序は保つ。"""
        lock = self.path.with_name(".env.lock")
        lock.touch(exist_ok=True)
        with self._write_lock, exclusive(lock):
            if self._pending_read.intersection(changed):
                raise SecretUnavailable("変更後の設定状態を再確認してください")
            lines = self.path.read_text(encoding="utf-8").splitlines() if self._pending_read or self.path.is_file() else []
            kept: list[str] = []
            seen = set()
            for line in lines:
                key, separator, value = line.partition("=")
                key = key.strip()
                if not (separator and NAME.fullmatch(key)):
                    kept.append(line)
                    continue
                if key in changed:
                    if key in seen:
                        continue  # 重複行は1行にまとめる
                    seen.add(key)
                replaced = transform(key, value.strip().strip('"'))
                if replaced is not None:
                    kept.append(f'{key}="{replaced}"')
            for ensure in changed:
                if ensure in seen:
                    continue
                replaced = transform(ensure, "")
                if replaced is not None:
                    kept.append(f'{ensure}="{replaced}"')
            handle, tmp_name = tempfile.mkstemp(dir=self.path.parent, prefix=".env-pending-")
            temporary = Path(tmp_name)
            try:
                with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                    _owner_only(temporary)
                    stream.write("\n".join(kept) + ("\n" if kept else ""))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
            self._pending_read.update(changed)
            try:
                self._read_saved()
            except (OSError, UnicodeError) as exc:
                raise SecretUnavailable("変更後の設定状態を確認できません") from exc


def _owner_only(path: Path) -> None:
    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < size < len(buffer):
        raise SecretUnavailable("Windowsシステムディレクトリを確認できません")
    system = Path(buffer.value)
    result = subprocess.run(
        [str(system / "whoami.exe"), "/user", "/fo", "csv", "/nh"],
        check=True, capture_output=True, timeout=10,
    )
    match = re.search(rb'"(S-1-[0-9]+(?:-[0-9]+)+)"', result.stdout)
    if not match:
        raise SecretUnavailable("現在のWindowsユーザーSIDを確認できません")
    sid = match[1].decode("ascii")
    subprocess.run(
        [str(system / "icacls.exe"), str(path), "/inheritance:r", "/grant:r", f"*{sid}:F"],
        check=True, capture_output=True, timeout=10,
    )
