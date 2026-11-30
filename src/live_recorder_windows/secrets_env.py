"""書込専用の秘密保存（ルート .env）。値は返さず、設定済み／未設定だけを公開する。"""

import ctypes
import os
import re
import subprocess
import tempfile
from pathlib import Path

from .files import checked_local_path
from .runtime import exclusive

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


def _parse(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator and NAME.fullmatch(key.strip()):
            values[key.strip()] = value.strip().strip('"')
    return values


class SecretEnvironmentLocked(ValueError):
    """プロセス環境変数が優先されている名前はファイルから変更しない。"""


class Secrets:
    """プロセス環境を優先し、無ければ起動時に読んだ .env を使う（変更は再起動後に反映）。"""

    def __init__(self, root: Path):
        self.path = checked_local_path(root / ".env")
        self.reload()
        self.stored = self._saved.copy()

    def get(self, name: str) -> str | None:
        return os.environ.get(name) or self.stored.get(name) or None

    def state(self, name: str) -> str:
        """unset / stored / environment のいずれか（値は返さない）。"""
        if os.environ.get(name):
            return "environment"
        return "stored" if self._saved.get(name) else "unset"

    def reload(self) -> None:
        self._saved = _parse(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}

    def write(self, name: str, value: str | None) -> None:
        """value=None で削除。ルート .env を共通ロック下で原子的に更新し、未知行を保持する。"""
        if os.environ.get(name):
            raise SecretEnvironmentLocked("プロセス環境変数が優先されているため変更できません")
        if not NAME.fullmatch(name) or (value is not None and (not value or len(value) > 512 or any(c in value for c in "\r\n\x00\"'"))):
            raise ValueError("秘密の名前または値が不正です")
        lock = self.path.with_name(".env.lock")
        lock.touch(exist_ok=True)
        with exclusive(lock):
            lines = self.path.read_text(encoding="utf-8").splitlines() if self.path.is_file() else []
            kept = [line for line in lines if line.partition("=")[0].strip() != name]
            if value is not None:
                kept.append(f'{name}="{value}"')
            handle, tmp_name = tempfile.mkstemp(dir=self.path.parent, prefix=".env-pending-")
            temporary = Path(tmp_name)
            try:
                with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                    _owner_only(temporary)
                    stream.write("\n".join(kept) + ("\n" if kept else ""))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
                self._saved = _parse(self.path.read_text(encoding="utf-8"))
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise


def _owner_only(path: Path) -> None:
    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < size < len(buffer):
        raise ValueError("Windowsシステムディレクトリを確認できません")
    system = Path(buffer.value)
    result = subprocess.run(
        [str(system / "whoami.exe"), "/user", "/fo", "csv", "/nh"],
        check=True, capture_output=True, timeout=10,
    )
    match = re.search(rb'"(S-1-[0-9]+(?:-[0-9]+)+)"', result.stdout)
    if not match:
        raise ValueError("現在のWindowsユーザーSIDを確認できません")
    sid = match[1].decode("ascii")
    subprocess.run(
        [str(system / "icacls.exe"), str(path), "/inheritance:r", "/grant:r", f"*{sid}:F"],
        check=True, capture_output=True, timeout=10,
    )
