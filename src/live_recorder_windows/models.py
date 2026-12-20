"""モデルと追加実行環境の管理（部品台帳・版/SHA-256固定・レジューム・実進捗・中止・自動準備）。"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx

from . import speech_realign
from .files import checked_local_path, file_failure_reason
from .gpu_idle import MIN_ALIGNMENT_DRIVER_MAJOR, GpuCapabilities, query_cuda_capabilities
from .logs import redact
from .media import Job, child_environment

logger = logging.getLogger("live_recorder_windows")

ALIGN_MODEL = "cohere-transcribe-2"
ALIGN_RUNTIME = "align-env"
DISK_MARGIN_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
_CHUNK_BYTES = 256 * 1024
_PROGRESS_INTERVAL_SECONDS = 0.25


class DownloadCancelled(Exception):
    """利用者の中止操作または終了要求で準備処理を安全中断した。"""


class ModelStopping(PermissionError):
    """停止中のため、新たな取得・準備の受付を終了した。"""


class UnknownModelError(ValueError):
    """許可一覧に存在しないモデル名が指定された。"""


class TransientDownloadError(RuntimeError):
    """ダウンロード中の一時的な通信・I/O失敗（ステージングをレジューム用に保持）。"""


class _CommandFailed(RuntimeError):
    """構築コマンドが失敗した。本文は uv などの出力の末尾で、画面へは出さない。"""


_NETWORK_REASON = "配布元に接続できません。インターネット接続を確認して再試行してください"

# 構築コマンドの出力に含まれる原因の目印（上から順に照合する）。
_COMMAND_CAUSES = tuple(
    (re.compile(pattern, re.IGNORECASE), reason)
    for pattern, reason in (
        (r"no space left|not enough space|os error (?:39|112)\b|空き領域", "保存先の空き容量が足りません"),
        (r"hash mismatch|checksum", "取得ファイルのハッシュが一致しませんでした。もう一度取得してください"),
        (
            r"os error (?:5|32)\b|access is denied|permission denied|アクセスが拒否",
            "ファイルを書き込めません。使用中のアプリを閉じるか、保存先の権限を確認してください",
        ),
        (
            r"error sending request|failed to (?:fetch|download)|dns error|connection (?:refused|reset|closed)"
            r"|timed out|os error (?:10051|10054|10060|10061|11001)\b",
            _NETWORK_REASON,
        ),
    )
)


def _http_failure_reason(status: int) -> str:
    if status in (401, 403):
        return "配布元の認証に失敗しました。Hugging Face のアクセストークンと利用権限を確認してください"
    if status == 404:
        return "配布元に取得するファイルがありません。アプリの更新を確認してください"
    if status == 429:
        return "配布元の利用回数の上限に達しました。時間をおいて再試行してください"
    if status >= 500:
        return "配布元でエラーが起きています。時間をおいて再試行してください"
    return f"配布元が取得を受け付けませんでした（HTTP {status}）。詳しくはログを確認してください"


def _preparation_failure_reason(exc: BaseException, what: str) -> str:
    """モデル取得・ランタイム構築の失敗を、画面に出す原因の分かる日本語にする。例外の詳細は呼び出し側がログに残す。"""
    fallback = f"{what}に失敗しました。詳しくはログを確認してください"
    if isinstance(exc, TransientDownloadError) and exc.__cause__ is not None:
        exc = exc.__cause__
    if isinstance(exc, _CommandFailed):
        return next((reason for pattern, reason in _COMMAND_CAUSES if pattern.search(str(exc))), fallback)
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int) and status >= 400:
        return _http_failure_reason(status)
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "配布元との通信が時間内に終わりませんでした。接続を確認して再試行してください"
    if isinstance(exc, (httpx.TransportError, ConnectionError, socket.gaierror)):
        return _NETWORK_REASON
    return file_failure_reason(exc, fallback=fallback)


ALLOWED_MODELS = {
    "large-v3": {
        "repo_id": "Systran/faster-whisper-large-v3",
        "label": "Whisper large-v3",
        "purpose": "speech",
        "kind": "whisper",
        "pack": "speech_core",
        "license": "MIT",
        "approx_bytes": 3_090_835_702,
        "required_files": ("model.bin", "config.json"),
        "download_files": (
            "model.bin",
            "config.json",
            "preprocessor_config.json",
            "tokenizer.json",
            "vocabulary.json",
        ),
        "pinned_revision": "edaa852ec7e145841d8ffdb056a99866b5f0a478",
        "sha256": {
            "model.bin": "69f74147e3334731bc3a76048724833325d2ec74642fb52620eda87352e3d4f1",
            "config.json": "a9306624f5ec14270a014b647e5c316b6e03a662c369758d1b90697a7b0655b9",
            "preprocessor_config.json": "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711",
            "tokenizer.json": "6d8cbd7cd0d8d5815e478dac67b85a26bbe77c1f5e0c6d76d1ce2abc0e5f21ca",
            "vocabulary.json": "c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1",
        },
    },
    "pyannote-seg-3": {
        "repo_id": "onnx-community/pyannote-segmentation-3.0",
        "label": "pyannote segmentation 3.0 (ONNX)",
        "purpose": "extended_ass",
        "kind": "onnx",
        "pack": "speech_core",
        "license": "MIT",
        "approx_bytes": 6_000_000,
        "required_files": ("onnx/model.onnx",),
        "pinned_revision": "733a93b6473d019a773298e08cefa686894b1854",
        "sha256": {
            "onnx/model.onnx": "057ee564753071c0b09b5b611648b50ac188d50846bff5f01e9f7bbf1591ea25",
        },
    },
    "wespeaker-resnet34-lm": {
        "repo_id": "Wespeaker/wespeaker-voxceleb-resnet34-LM",
        "label": "WeSpeaker ResNet34-LM (ONNX)",
        "purpose": "extended_ass",
        "kind": "onnx",
        "pack": "speech_core",
        "license": "Apache-2.0",
        "approx_bytes": 27_000_000,
        "required_files": ("voxceleb_resnet34_LM.onnx",),
        "pinned_revision": "f0c48c298fd835726c27956a5d617bad7115627e",
        "sha256": {
            "voxceleb_resnet34_LM.onnx": "7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068",
        },
    },
    # 音声字幕の cue の時刻だけを強制整列で付け直す任意の部品（別実行環境の PyTorch で動かす。#subtitle-alignment）。
    # Apache 2.0・gated ではない（2026-12-09 に Hugging Face のモデル情報で確認）。
    ALIGN_MODEL: {
        "repo_id": "CohereLabs/cohere-transcribe-2.0",
        "label": "Cohere Transcribe 2.0（字幕の時刻合わせ）",
        "purpose": "alignment",
        "kind": "transformers",
        "pack": "alignment",
        "license": "Apache-2.0",
        "approx_bytes": 4_100_000_000,
        "requires_gpu": True,
        "min_driver_major": MIN_ALIGNMENT_DRIVER_MAJOR,
        "required_files": (
            "model.safetensors", "config.json", "generation_config.json", "processor_config.json",
            "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json", "chat_template.jinja",
            "alignment_tokenizer/tokenizer.json", "alignment_tokenizer/tokenizer_config.json",
        ),
        "pinned_revision": "48365bd792a8542f8a833ee468c261106a9dc80d",
        "sha256": {
            "model.safetensors": "fa297096a0ca09110b7d21c89a8987ed5e8bfbd377809221dd45f0da11319e30",
            "config.json": "ef82fbeab78cb16d616784ca68a0b718c1fefde75bb22de1703fb7a9fa006a68",
            "generation_config.json": "66f1c7bee7c16a0ec29b660a9c178693aa3aebc527b5b49491eae5485f947bf4",
            "processor_config.json": "c6b8badb39b4621af0348edf9c2fca088ff178d8b6e664933c5023ced493b773",
            "tokenizer.json": "e1d0e811976d86979b8d4320d26b52c626b45588b1d9bb39846613bdb054fee5",
            "tokenizer_config.json": "9acb489676f6933e83f121cb0974d1f055b283dca5b7bf7c99cc647c7942abc3",
            "special_tokens_map.json": "d385b32b139031cd70ae6d5010b6ad47803e4e5e672418a8e2a10353eddb09bf",
            "chat_template.jinja": "54a355aeca36937a3152140f93316847497717c68bdcbd534ec0db154812746c",
            "alignment_tokenizer/tokenizer.json": "f8cc0473d6eddf38289a2084c3a12bbf211911ff95819fe5f3ee43c113bb1587",
            "alignment_tokenizer/tokenizer_config.json": (
                "0c661b8af99274bf302673793b8e85ae90050d330a8be42cf121f61c64c75f68"
            ),
        },
    },
}

ALLOWED_RUNTIMES = {
    ALIGN_RUNTIME: {
        "label": "字幕の時刻合わせ用ランタイム（PyTorch CUDA 13.0）",
        "purpose": "alignment",
        "kind": "uv_env",
        "pack": "alignment",
        "license": "BSD-3-Clause / Apache-2.0",
        "approx_bytes": 3_600_000_000,
        "requires_gpu": True,
        "min_driver_major": MIN_ALIGNMENT_DRIVER_MAJOR,
    },
}

SETUP_PACKS = {
    "speech_core": {
        "id": "speech_core",
        "label": "音声字幕・話者識別（基本）",
        "description": "配信の音声を文字起こしし、声の重なり検査と拡張ASSを使えるようにします",
        "recommended": True,
    },
    "alignment": {
        "id": "alignment",
        "label": "字幕の時刻合わせ（高精度・GPU専用）",
        "description": "NVIDIA GPU（ドライバ 580系以上）で音声字幕の開始・終了時刻を音声に精密に合わせます",
        "recommended": False,
        "requires_gpu": True,
        "min_driver_major": MIN_ALIGNMENT_DRIVER_MAJOR,
    },
}

REQUIRED_MODEL_FILES = ("model.bin", "config.json")
EXTENDED_ASS_REQUIRED_MODELS = ("pyannote-seg-3", "wespeaker-resnet34-lm")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _resolve_uv_executable() -> Path | None:
    """`uv.exe` を解決する（将来の同梱バイナリを優先し、無ければ PATH を参照）。"""
    app_root = Path(__file__).resolve().parents[2]
    for candidate in (app_root / "uv.exe", app_root / "bin" / "uv.exe"):
        if candidate.is_file():
            return candidate
    found = shutil.which("uv.exe") or shutil.which("uv")
    return Path(found) if found else None


def _disk_free_bytes(path: Path) -> int | None:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return None


def _is_metered_connection() -> bool | None:
    """Windows の従量制課金回線かどうかを軽量・非ブロッキングで確認する。取得不能なら None。"""
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\NetworkList\DefaultMediaCost",
        ) as key:
            # 既定のメディアコストが 2（固定上限）なら従量制とみなす。
            for name in ("WiFi", "Ethernet"):
                try:
                    value, _ = winreg.QueryValueEx(key, name)
                    if value == 2:
                        return True
                except OSError:
                    continue
        return False
    except OSError:
        return None


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _default_hf_download(
    repo_id: str,
    staging_dir: Path,
    token: str | None,
    *,
    progress_cb=None,
    cancel_event: threading.Event | None = None,
) -> str:
    """許可済み配布元（Hugging Face）から一時ディレクトリへ取得し確定 revision を返す。

    版固定されたモデルは HTTP Range によるレジューム、チャンク単位の中止確認、実バイト進捗通知に対応する。
    """
    meta = next((item for item in ALLOWED_MODELS.values() if item["repo_id"] == repo_id), None)
    if meta and meta.get("pinned_revision"):
        revision = str(meta["pinned_revision"])
        files = tuple(meta.get("download_files") or meta["required_files"])
        expected_hashes: dict[str, str] = meta.get("sha256") or {}
        approx_total = int(meta.get("approx_bytes") or 0)
        headers = {"Authorization": f"Bearer {token}"} if token else {}

        done_bytes = 0
        total_bytes = approx_total
        last_report = 0.0

        def _emit(current_file: str, force: bool = False) -> None:
            nonlocal last_report
            if progress_cb is None:
                return
            now = time.monotonic()
            if not force and now - last_report < _PROGRESS_INTERVAL_SECONDS:
                return
            last_report = now
            progress_cb(done_bytes, max(total_bytes, done_bytes, 1), current_file)

        with httpx.Client(
            follow_redirects=True,
            trust_env=False,
            timeout=httpx.Timeout(30.0, read=120.0),
        ) as client:
            for rel_file in files:
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled("利用者の中止要求により取得を中断しました")
                target = staging_dir / rel_file
                target.parent.mkdir(parents=True, exist_ok=True)
                expected = expected_hashes.get(rel_file)
                if target.is_file():
                    if expected is None or _file_sha256(target) == expected.lower():
                        done_bytes += target.stat().st_size
                        _emit(rel_file, force=True)
                        continue
                    target.unlink(missing_ok=True)

                part = target.with_name(target.name + ".part")
                offset = part.stat().st_size if part.is_file() else 0
                url = f"https://huggingface.co/{repo_id}/resolve/{revision}/{rel_file}"
                req_headers = dict(headers)
                if offset > 0:
                    req_headers["Range"] = f"bytes={offset}-"
                with client.stream("GET", url, headers=req_headers) as response:
                    if response.status_code == 416 and offset > 0:
                        part.unlink(missing_ok=True)
                        offset = 0
                        with client.stream("GET", url, headers=headers) as retry_resp:
                            retry_resp.raise_for_status()
                            mode = "wb"
                            file_total = int(retry_resp.headers.get("content-length") or 0)
                            if total_bytes < done_bytes + file_total:
                                total_bytes = done_bytes + file_total
                            with part.open(mode) as fp:
                                for chunk in retry_resp.iter_bytes(_CHUNK_BYTES):
                                    if cancel_event is not None and cancel_event.is_set():
                                        raise DownloadCancelled("利用者の中止要求により取得を中断しました")
                                    fp.write(chunk)
                                    done_bytes += len(chunk)
                                    _emit(rel_file)
                    else:
                        response.raise_for_status()
                        if response.status_code == 206 and offset > 0:
                            mode = "ab"
                            done_bytes += offset
                            rem = int(response.headers.get("content-length") or 0)
                            if total_bytes < done_bytes + rem:
                                total_bytes = done_bytes + rem
                        else:
                            mode = "wb"
                            file_total = int(response.headers.get("content-length") or 0)
                            if total_bytes < done_bytes + file_total:
                                total_bytes = done_bytes + file_total
                        _emit(rel_file, force=True)
                        with part.open(mode) as fp:
                            for chunk in response.iter_bytes(_CHUNK_BYTES):
                                if cancel_event is not None and cancel_event.is_set():
                                    raise DownloadCancelled("利用者の中止要求により取得を中断しました")
                                fp.write(chunk)
                                done_bytes += len(chunk)
                                _emit(rel_file)
                os.replace(part, target)
                _emit(rel_file, force=True)
        return revision

    from huggingface_hub import HfApi, snapshot_download

    api = HfApi(token=token or False)
    info = api.model_info(repo_id, token=token or False)
    revision = str(info.sha or "main")
    snapshot_download(
        repo_id=repo_id,
        revision=revision,
        local_dir=str(staging_dir),
        token=token or False,
    )
    return revision


def _default_build_align_env(
    data_dir: Path,
    definition_dir: Path,
    *,
    uv_bin: Path | None = None,
    progress_cb=None,
    cancel_event: threading.Event | None = None,
) -> dict:
    """`data_dir/runtimes/align-env/.venv` に `align-env` を構築し自己検証結果を返す。"""
    uv_exe = uv_bin or _resolve_uv_executable()
    if uv_exe is None or not uv_exe.is_file():
        raise RuntimeError("uv 実行ファイルが見つからないため、時刻合わせ用ランタイムを構築できません")
    lock_hash = speech_realign.lock_sha256(definition_dir)
    if not lock_hash:
        raise RuntimeError("align-env/uv.lock が見つかりません")

    rt_dir = checked_local_path(speech_realign.runtime_dir(data_dir))
    venv_dir = checked_local_path(rt_dir / ".venv")
    rt_dir.mkdir(parents=True, exist_ok=True)
    # 構築中は旧 manifest を無効化し、途中中断が ready 扱いにならないようにする。
    (rt_dir / "manifest.json").unlink(missing_ok=True)

    if progress_cb:
        progress_cb(10, "syncing", "PyTorch 実行環境を構築しています")

    # 親プロセスの秘密環境変数（LIVE_RECORDER_*）は外部構築子プロセスへ継承しない。
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("LIVE_RECORDER_")}
    env["UV_PROJECT_ENVIRONMENT"] = str(venv_dir)
    env["UV_CACHE_DIR"] = str(checked_local_path(data_dir / "runtimes" / ".uv-cache"))
    env["UV_PYTHON_INSTALL_DIR"] = str(checked_local_path(data_dir / "runtimes" / ".uv-python"))
    env.pop("VIRTUAL_ENV", None)

    cmd = [str(uv_exe), "sync", "--project", str(definition_dir), "--locked", "--no-editable"]
    _run_cancellable_subprocess(cmd, env=env, cancel_event=cancel_event, timeout=3600.0)

    if progress_cb:
        progress_cb(90, "verifying", "実行環境の動作を確認しています")

    py_exe = venv_dir / "Scripts" / "python.exe"
    if not py_exe.is_file():
        raise RuntimeError("構築後の Python 実行ファイルが見つかりません")
    probe = _run_cancellable_subprocess(
        [
            str(py_exe), "-I", "-X", "utf8", "-c",
            "import json, torch, transformers; print(json.dumps({'torch': torch.__version__, 'transformers': transformers.__version__}))",
        ],
        env=child_environment(),
        cancel_event=cancel_event,
        timeout=120.0,
    )
    try:
        versions = json.loads(probe.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise RuntimeError("構築後の動作確認に失敗しました") from exc
    return {
        "lock_sha256": lock_hash,
        "torch_version": str(versions.get("torch") or ""),
        "transformers_version": str(versions.get("transformers") or ""),
    }


def _run_cancellable_subprocess(
    cmd: list[str], *, env: dict[str, str], cancel_event: threading.Event | None, timeout: float,
) -> str:
    deadline = time.monotonic() + timeout
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def _drain(stream, bucket: list[bytes]) -> None:
        with stream:
            for block in iter(lambda: stream.read(8192), b""):
                bucket.append(block)

    readers = []
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelled("利用者の中止要求により環境構築を中断しました")
    try:
        with Job.worker(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, creationflags=creationflags) as proc:
            for stream, bucket in ((proc.stdout, out_chunks), (proc.stderr, err_chunks)):
                reader = threading.Thread(target=_drain, args=(stream, bucket), daemon=True)
                reader.start()
                readers.append(reader)
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled("利用者の中止要求により環境構築を中断しました")
                if time.monotonic() >= deadline:
                    raise RuntimeError("環境構築が制限時間を超過しました")
                time.sleep(0.15)
    finally:
        # 出力を継承した子孫も回収してから、読取スレッドの終了を確認する。
        for reader in readers:
            reader.join()
    if proc.returncode != 0:
        err_text = b"".join(err_chunks)[-400:].decode("utf-8", errors="replace").strip()
        raise _CommandFailed(err_text or f"終了コード {proc.returncode}")
    return b"".join(out_chunks).decode("utf-8", errors="replace")


def _supports_progress_kwargs(fn) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return True
    return "progress_cb" in params and "cancel_event" in params


class ModelManager:
    def __init__(
        self,
        data_dir: Path,
        settings: dict,
        secrets,
        events,
        *,
        allow_download: bool = False,
        download_fn=None,
        on_ready=None,
        runtime_builder_fn=None,
        is_busy_fn=None,
        persist_setup_fn=None,
        gpu_caps_fn=None,
        metered_fn=None,
        disk_free_fn=None,
        uv_bin_fn=None,
    ):
        self.data_dir = checked_local_path(data_dir)
        self.models_dir = checked_local_path(self.data_dir / "models")
        self.runtimes_dir = checked_local_path(self.data_dir / "runtimes")
        self.settings = settings
        self.secrets = secrets
        self.events = events
        self.allow_download = allow_download
        self.download_fn = download_fn or _default_hf_download
        self.on_ready = on_ready
        self.runtime_builder_fn = runtime_builder_fn or _default_build_align_env
        self.is_busy_fn = is_busy_fn
        self.persist_setup_fn = persist_setup_fn
        self.gpu_caps_fn = gpu_caps_fn or query_cuda_capabilities
        self.metered_fn = metered_fn or _is_metered_connection
        self.disk_free_fn = disk_free_fn or _disk_free_bytes
        self.uv_bin_fn = uv_bin_fn or _resolve_uv_executable
        # 取得の開始は、ロックを持ったまま準備状態（runtime_status もロックを取る）を確かめる。
        self.lock = threading.RLock()
        self._jobs: dict[str, dict] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._queue: deque[tuple[str, bool]] = deque()
        self._queue_set: set[str] = set()
        self._queue_wake = threading.Event()
        self._shutdown = threading.Event()
        self._queue_thread: threading.Thread | None = None
        self._paused_reason: str | None = None

    # ------------------------------------------------------------ 残骸掃除・パス解決
    def cleanup_residue(self) -> int:
        """起動時に残骸を掃除する。

        - 旧形式 `.{モデル名}.downloading-<8hex>` と `.{モデル名}.replaced-<8hex>` を安全に掃除（`.replaced-*` は最終先が無いときだけ復旧）。
        - レジューム用の固定名 `.{モデル名}.downloading` は、`staging-meta.json` の revision が現行の固定版と一致するときだけ保持し、不一致・破損のみ掃除する。
        """
        removed = 0
        with self.lock:
            if any(job.get("state") == "downloading" for job in self._jobs.values()):
                return 0
        try:
            if not self.models_dir.is_dir():
                return 0
            entries = list(self.models_dir.iterdir())
        except OSError:
            return 0
        for entry in entries:
            if not entry.is_dir() or entry.is_symlink():
                continue
            for name, meta in ALLOWED_MODELS.items():
                if entry.name == f".{name}.downloading":
                    if not self._staging_matches_current(entry, name, meta):
                        try:
                            shutil.rmtree(entry)
                            removed += 1
                        except OSError as exc:
                            logger.warning("model staging cleanup skipped name=%s: %s", entry.name, type(exc).__name__)
                    continue
                for kind in ("downloading", "replaced"):
                    if not re.fullmatch(rf"\.{re.escape(name)}\.{kind}-[0-9a-f]{{8}}", entry.name):
                        continue
                    try:
                        final_dir = self.model_path(name)
                        if kind == "replaced" and not final_dir.exists():
                            os.replace(entry, final_dir)
                        else:
                            shutil.rmtree(entry)
                        removed += 1
                    except OSError as exc:
                        logger.warning("model residue cleanup skipped name=%s: %s", entry.name, type(exc).__name__)
        return removed

    @staticmethod
    def _staging_matches_current(staging: Path, name: str, meta: dict) -> bool:
        expected_rev = meta.get("pinned_revision")
        if not expected_rev:
            return False
        meta_file = staging / "staging-meta.json"
        if not meta_file.is_file():
            return False
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        return isinstance(data, dict) and data.get("model") == name and data.get("revision") == expected_rev

    def model_path(self, name: str) -> Path:
        if name not in ALLOWED_MODELS:
            raise ValueError("許可されていないモデル名です")
        return checked_local_path(self.models_dir / name)

    def model_file_path(self, name: str) -> Path:
        """ONNXモデル等の主実体ファイルパスを返す。"""
        base = self.model_path(name)
        required = ALLOWED_MODELS[name]["required_files"]
        return checked_local_path(base / required[0])

    def read_manifest(self, name: str) -> dict | None:
        manifest = self.model_path(name) / "manifest.json"
        if not manifest.is_file():
            return None
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or data.get("complete") is not True or data.get("model") != name:
            return None
        target = self.model_path(name)
        required = ALLOWED_MODELS[name]["required_files"]
        if not all((target / req).is_file() for req in required):
            return None
        return data

    def is_ready(self, name: str) -> bool:
        if name == ALIGN_RUNTIME:
            return self.is_runtime_ready(name)
        return self.read_manifest(name) is not None

    def is_runtime_ready(self, name: str = ALIGN_RUNTIME) -> bool:
        if name != ALIGN_RUNTIME:
            raise ValueError("許可されていないランタイム名です")
        return speech_realign.environment_ready(self.data_dir)

    def align_python_path(self) -> Path:
        return speech_realign.align_python(self.data_dir)

    def runtime_status(self, name: str = ALIGN_RUNTIME) -> dict:
        if name != ALIGN_RUNTIME:
            raise ValueError("許可されていないランタイム名です")
        meta = ALLOWED_RUNTIMES[name]
        manifest = speech_realign.read_runtime_manifest(self.data_dir)
        source = speech_realign.environment_source(self.data_dir)
        expected_lock = speech_realign.lock_sha256()
        outdated = bool(manifest and expected_lock and manifest.get("lock_sha256") != expected_lock)
        with self.lock:
            job = dict(self._jobs.get(name) or {})
        if job.get("state") in ("downloading", "waiting"):
            state = job["state"]
        elif source != "missing":
            state = "update_available" if outdated else "ready"
        elif job.get("state") == "failed":
            state = "failed"
        elif job.get("state") == "cancelled":
            state = "cancelled"
        else:
            state = "not_installed"
        return {
            "name": name,
            "label": meta["label"],
            "purpose": meta["purpose"],
            "kind": meta["kind"],
            "pack": meta["pack"],
            "license": meta["license"],
            "approx_bytes": meta["approx_bytes"],
            "state": state,
            "source": source,
            "environment_ready": source != "missing",
            "outdated": outdated,
            "revision": (manifest.get("lock_sha256") or "")[:12] if manifest else None,
            "completed_at": manifest.get("completed_at") if manifest else None,
            "path": str(speech_realign.runtime_dir(self.data_dir)),
            "progress": job.get("progress", 100 if state == "ready" else 0),
            "downloaded_bytes": job.get("downloaded_bytes", 0),
            "total_bytes": job.get("total_bytes", meta["approx_bytes"]),
            "step": job.get("step"),
            "error": job.get("error"),
        }

    # ------------------------------------------------------------ 一覧・状態・診断
    def list_models(self) -> list[dict]:
        configured = self.settings["subtitles"]["speech"]["speech_model"]
        items = []
        with self.lock:
            jobs = {k: dict(v) for k, v in self._jobs.items()}
        env_ready = self.is_runtime_ready(ALIGN_RUNTIME)
        env_source = speech_realign.environment_source(self.data_dir)
        for name, meta in ALLOWED_MODELS.items():
            manifest = self.read_manifest(name)
            job = jobs.get(name)
            if job and job.get("state") in ("downloading", "waiting"):
                state = job["state"]
            elif manifest is not None:
                state = "ready"
            elif job and job.get("state") in ("failed", "cancelled"):
                state = job["state"]
            else:
                state = "not_installed"
            purpose = meta.get("purpose", "speech")
            extra: dict = {}
            if purpose == "alignment":
                extra["environment_ready"] = env_ready
                extra["environment_source"] = env_source
            items.append({
                **extra,
                "name": name,
                "label": meta["label"],
                "purpose": purpose,
                "kind": meta.get("kind", "model"),
                "pack": meta.get("pack", "speech_core"),
                "license": meta.get("license", ""),
                "approx_bytes": int(meta.get("approx_bytes") or 0),
                "repo_id": meta["repo_id"],
                "state": state,
                "in_use": name == configured if purpose == "speech" else True,
                "revision": manifest.get("revision") if manifest else None,
                "completed_at": manifest.get("completed_at") if manifest else None,
                "path": str(self.model_path(name)),
                "progress": job.get("progress", 0) if job and state in ("downloading", "waiting") else (100 if manifest else 0),
                "downloaded_bytes": job.get("downloaded_bytes", 0) if job else 0,
                "total_bytes": job.get("total_bytes", int(meta.get("approx_bytes") or 0)) if job else int(meta.get("approx_bytes") or 0),
                "step": job.get("step") if job else None,
                "error": job.get("error") if job else None,
            })
        return items

    def pack_component_ids(self, pack_id: str) -> list[str]:
        if pack_id == "speech_core":
            return ["pyannote-seg-3", "wespeaker-resnet34-lm", "large-v3"]
        if pack_id == "alignment":
            return [ALIGN_RUNTIME, ALIGN_MODEL]
        raise ValueError(f"未対応の機能パックです: {pack_id}")

    def environment_diagnosis(self) -> dict:
        gpu: GpuCapabilities = self.gpu_caps_fn()
        uv_path = self.uv_bin_fn()
        free_bytes = self.disk_free_fn(self.data_dir)
        metered = self.metered_fn()
        busy = bool(self.is_busy_fn()) if self.is_busy_fn is not None else False
        device = self.settings.get("subtitles", {}).get("speech", {}).get("speech_device", "cuda")
        alignment_eligible = bool(gpu.supports_alignment and uv_path is not None and device == "cuda")
        alignment_reason: str | None = None
        if device != "cuda":
            alignment_reason = "実行デバイスが CPU のため時刻合わせは使いません"
        elif not gpu.has_gpu:
            alignment_reason = "NVIDIA GPU が検出されないため利用できません"
        elif not gpu.supports_alignment:
            ver = gpu.driver_version or "不明"
            alignment_reason = f"NVIDIA ドライバ {MIN_ALIGNMENT_DRIVER_MAJOR} 系以上が必要です（現在: {ver}）"
        elif uv_path is None:
            alignment_reason = "ランタイム構築用の uv が見つかりません"
        return {
            "has_gpu": gpu.has_gpu,
            "gpu_name": gpu.device_name,
            "driver_version": gpu.driver_version,
            "driver_major": gpu.driver_major,
            "cuda_version": gpu.cuda_version,
            "supports_alignment": gpu.supports_alignment,
            "alignment_eligible": alignment_eligible,
            "alignment_reason": alignment_reason,
            "uv_available": uv_path is not None,
            "data_free_bytes": free_bytes,
            "metered_connection": metered,
            "busy_recording": busy,
        }

    def setup_status(self) -> dict:
        env = self.environment_diagnosis()
        models_list = self.list_models()
        runtime_row = self.runtime_status(ALIGN_RUNTIME)
        by_id = {m["name"]: m for m in models_list}
        by_id[ALIGN_RUNTIME] = runtime_row

        setup_cfg = self.settings.get("setup") or {}
        policy = {
            "auto_prepare_policy": setup_cfg.get("auto_prepare_policy", "on_demand"),
            "pause_during_recording": bool(setup_cfg.get("pause_during_recording", True)),
            "consent_completed": bool(setup_cfg.get("consent_completed", False)),
            "enabled_packs": list(setup_cfg.get("enabled_packs", ["speech_core"])),
        }

        packs = []
        for pack_id, meta in SETUP_PACKS.items():
            comp_ids = self.pack_component_ids(pack_id)
            comps = [by_id[cid] for cid in comp_ids]
            total_bytes = sum(int(c.get("approx_bytes") or 0) for c in comps)
            remaining_bytes = sum(
                int(c.get("approx_bytes") or 0) for c in comps if c["state"] != "ready"
            )
            ready_count = sum(1 for c in comps if c["state"] == "ready")
            if all(c["state"] == "ready" for c in comps):
                pack_state = "ready"
            elif any(c["state"] == "downloading" for c in comps):
                pack_state = "downloading"
            elif any(c["state"] == "waiting" for c in comps):
                pack_state = "waiting"
            elif any(c["state"] == "failed" for c in comps):
                pack_state = "failed"
            elif any(c["state"] == "update_available" for c in comps):
                pack_state = "update_available"
            else:
                pack_state = "not_installed"
            eligible = True if pack_id == "speech_core" else env["alignment_eligible"]
            reason = None if eligible else env["alignment_reason"]
            default_checked = (
                pack_id in policy["enabled_packs"]
                if policy["consent_completed"]
                else (pack_id == "speech_core" or eligible)
            )
            packs.append({
                "id": pack_id,
                "label": meta["label"],
                "description": meta["description"],
                "state": pack_state,
                "ready_count": ready_count,
                "total_count": len(comps),
                "total_bytes": total_bytes,
                "remaining_bytes": remaining_bytes,
                "eligible": eligible,
                "reason": reason,
                "default_checked": bool(default_checked and eligible),
                "components": comp_ids,
            })

        with self.lock:
            paused_reason = self._paused_reason
            queued_ids = list(self._queue_set)
        active_items = [c for c in by_id.values() if c["state"] in ("downloading", "waiting")]
        running = next((c for c in active_items if c["state"] == "downloading"), None)
        active = None
        if running or active_items or paused_reason:
            focus = running or (active_items[0] if active_items else None)
            active = {
                "running": running is not None,
                "waiting": running is None and bool(active_items),
                "paused_reason": paused_reason,
                "component": focus["name"] if focus else None,
                "label": focus["label"] if focus else None,
                "progress": focus["progress"] if focus else 0,
                "downloaded_bytes": focus.get("downloaded_bytes", 0) if focus else 0,
                "total_bytes": focus.get("total_bytes", 0) if focus else 0,
                "step": focus.get("step") if focus else None,
                "remaining_count": len(set(queued_ids) | {c["name"] for c in active_items}),
            }
        return {
            "as_of": datetime.now(UTC).isoformat(),
            "allow_download": self.allow_download,
            "environment": env,
            "policy": policy,
            "packs": packs,
            "models": models_list,
            "runtime": runtime_row,
            "active": active,
        }

    # ------------------------------------------------------------ ダウンロード・構築実行
    def _update_job(self, name: str, **fields) -> None:
        with self.lock:
            current = dict(self._jobs.get(name) or {})
            current.update(fields)
            current["updated_at"] = datetime.now(UTC).isoformat()
            self._jobs[name] = current

    def _run_download(self, name: str, cancel_event: threading.Event | None = None) -> None:
        meta = ALLOWED_MODELS[name]
        repo_id = meta["repo_id"]
        required = meta["required_files"]
        expected_hashes: dict[str, str] = meta.get("sha256") or {}
        approx_total = int(meta.get("approx_bytes") or 0)
        cancel_ev = cancel_event or threading.Event()
        discard_on_failure: Path | None = None

        def _on_progress(done_bytes: int, total_bytes: int, current_file: str) -> None:
            pct = min(99, max(1, int(done_bytes * 100 // max(total_bytes, 1))))
            self._update_job(
                name,
                state="downloading",
                progress=pct,
                downloaded_bytes=done_bytes,
                total_bytes=total_bytes,
                step=f"取得中 ({current_file})",
                error=None,
            )
            self.events.notify("settings", "speech", "system")

        try:
            if cancel_ev.is_set():
                raise DownloadCancelled("利用者の中止要求により取得を中断しました")
            self.models_dir.mkdir(parents=True, exist_ok=True)
            staging = checked_local_path(self.models_dir / f".{name}.downloading")
            target_rev = meta.get("pinned_revision")
            if staging.exists() and not self._staging_matches_current(staging, name, meta):
                shutil.rmtree(staging)
            staging.mkdir(parents=True, exist_ok=True)
            if target_rev:
                _write_json_atomic(staging / "staging-meta.json", {"model": name, "revision": target_rev})
            token = self.secrets.get(self.settings["credentials"]["hf_token_env"])
            if cancel_ev.is_set():
                raise DownloadCancelled("利用者の中止要求により取得を中断しました")
            try:
                if _supports_progress_kwargs(self.download_fn):
                    revision = str(
                        self.download_fn(
                            repo_id, staging, token, progress_cb=_on_progress, cancel_event=cancel_ev,
                        )
                        or "unknown"
                    )
                else:
                    revision = str(self.download_fn(repo_id, staging, token) or "unknown")
            except DownloadCancelled:
                raise
            except Exception as exc:
                raise TransientDownloadError(str(exc)) from exc
            if cancel_ev.is_set():
                raise DownloadCancelled("利用者の中止要求により取得を中断しました")

            discard_on_failure = staging
            self._update_job(name, state="downloading", progress=99, step="整合性を検証中", error=None)
            missing = [req for req in required if not (staging / req).is_file()]
            if missing:
                raise ValueError(f"取得結果に必要ファイルが不足しています: {', '.join(missing)}")
            recorded_hashes: dict[str, str] = {}
            for rel_file, expected in expected_hashes.items():
                file_path = staging / rel_file
                if not file_path.is_file():
                    raise ValueError(f"取得結果に必要ファイルが不足しています: {rel_file}")
                actual = _file_sha256(file_path)
                if actual != expected.lower():
                    raise ValueError(f"取得ファイルのSHA-256整合検証に失敗しました: {rel_file}")
                recorded_hashes[rel_file] = actual
            (staging / "staging-meta.json").unlink(missing_ok=True)
            completed_at = datetime.now(UTC).isoformat()
            manifest_payload = {
                "model": name,
                "purpose": meta.get("purpose", "speech"),
                "repo_id": repo_id,
                "revision": revision,
                "complete": True,
                "completed_at": completed_at,
                "required_files": list(required),
            }
            if recorded_hashes:
                manifest_payload["sha256"] = recorded_hashes
            _write_json_atomic(staging / "manifest.json", manifest_payload)

            final_dir = self.model_path(name)
            if final_dir.exists():
                backup_dir = checked_local_path(self.models_dir / f".{name}.replaced-{uuid4().hex[:8]}")
                os.replace(final_dir, backup_dir)
                try:
                    os.replace(staging, final_dir)
                except BaseException:
                    os.replace(backup_dir, final_dir)
                    raise
                shutil.rmtree(backup_dir, ignore_errors=True)
            else:
                os.replace(staging, final_dir)
            self._update_job(
                name,
                state="ready",
                progress=100,
                downloaded_bytes=approx_total,
                total_bytes=approx_total,
                step="完了",
                error=None,
                revision=revision,
            )
            if self.on_ready is not None:
                self.on_ready(name)
        except DownloadCancelled:
            # 固定ステージングはレジューム用に保持する。
            self._update_job(name, state="cancelled", step="中止しました", error=None)
        except TransientDownloadError as exc:
            # 取得中の一時的な通信エラー等では固定ステージングを保持し、次回再試行でレジューム可能にする。
            logger.warning("model download failed model=%s", name, exc_info=True)
            self._update_job(
                name,
                state="failed",
                progress=0,
                step="失敗",
                error=_preparation_failure_reason(exc, "モデルの取得"),
            )
        except Exception as exc:
            # 整合検証失敗や公開時エラーはステージングを破棄し、次回クリーンに取り直す。
            if discard_on_failure is not None:
                shutil.rmtree(discard_on_failure, ignore_errors=True)
            logger.warning("model preparation failed model=%s", name, exc_info=True)
            self._update_job(
                name,
                state="failed",
                progress=0,
                step="失敗",
                error=_preparation_failure_reason(exc, "モデルの取得"),
            )
        finally:
            self.events.notify("settings", "speech", "system")

    def _run_runtime_build(self, name: str, cancel_event: threading.Event | None = None) -> None:
        meta = ALLOWED_RUNTIMES[name]
        cancel_ev = cancel_event or threading.Event()

        def _on_step(pct: int, _code: str, message: str) -> None:
            self._update_job(name, state="downloading", progress=pct, step=message, error=None)
            self.events.notify("settings", "speech", "system")

        try:
            if cancel_ev.is_set():
                raise DownloadCancelled("利用者の中止要求により環境構築を中断しました")
            uv_bin = self.uv_bin_fn()
            result = self.runtime_builder_fn(
                self.data_dir,
                speech_realign.definition_dir(),
                uv_bin=uv_bin,
                progress_cb=_on_step,
                cancel_event=cancel_ev,
            )
            if cancel_ev.is_set():
                raise DownloadCancelled("利用者の中止要求により環境構築を中断しました")
            completed_at = datetime.now(UTC).isoformat()
            rt_dir = checked_local_path(speech_realign.runtime_dir(self.data_dir))
            manifest_payload = {
                "component": name,
                "complete": True,
                "lock_sha256": result.get("lock_sha256") or speech_realign.lock_sha256() or "",
                "torch_version": result.get("torch_version", ""),
                "transformers_version": result.get("transformers_version", ""),
                "completed_at": completed_at,
            }
            _write_json_atomic(rt_dir / "manifest.json", manifest_payload)
            self._update_job(
                name,
                state="ready",
                progress=100,
                downloaded_bytes=meta["approx_bytes"],
                total_bytes=meta["approx_bytes"],
                step="完了",
                error=None,
            )
            if self.on_ready is not None:
                self.on_ready(name)
        except DownloadCancelled:
            self._update_job(name, state="cancelled", step="中止しました", error=None)
        except Exception as exc:
            logger.warning("runtime build failed component=%s", name, exc_info=True)
            self._update_job(
                name,
                state="failed",
                progress=0,
                step="失敗",
                error=_preparation_failure_reason(exc, "時刻合わせ用ランタイムの構築"),
            )
        finally:
            self.events.notify("settings", "speech", "system")

    def _ready_response(self, name: str) -> dict | None:
        """準備済みなら `request_download` の応答を返す。準備が必要なら None。"""
        if name == ALIGN_RUNTIME:
            if self.runtime_status(name)["state"] != "ready":
                return None
            return {"model": name, "state": "ready", "message": "このランタイムは準備済みです"}
        if not self.is_ready(name):
            return None
        return {"model": name, "state": "ready", "message": "このモデルは取得済みです"}

    def _check_admission(self) -> None:
        if self._shutdown.is_set():
            raise ModelStopping("停止処理中のため操作を受け付けません")

    def _register_cancel(self, name: str) -> threading.Event:
        cancel = threading.Event()
        self._cancel_events[name] = cancel
        # 停止担当が起動できず、受付と登録の間にロックを待たない一斉取消が済んだ場合。
        if self._shutdown.is_set():
            cancel.set()
        return cancel

    def request_download(self, name: str) -> dict:
        """許可済みモデルまたは時刻合わせランタイムの取得・構築を受け付ける。"""
        is_runtime = name == ALIGN_RUNTIME
        if not is_runtime and name not in ALLOWED_MODELS:
            raise UnknownModelError("許可されていないモデル名です")
        done = self._ready_response(name)
        if done is not None:
            return done
        if not self.allow_download:
            self._update_job(
                name,
                state="failed",
                progress=0,
                error="モデル取得は明示許可・配布元確認が未確定のため保留中です",
            )
            self.events.notify("settings", "speech", "system")
            raise PermissionError("モデル取得の明示許可が未確定のため実行を保留しました")
        env = self.environment_diagnosis()
        if name in (ALIGN_RUNTIME, ALIGN_MODEL) and not env["alignment_eligible"]:
            raise ValueError(env["alignment_reason"] or "字幕の時刻合わせはこの環境で利用できません")
        total = int((ALLOWED_RUNTIMES[name] if is_runtime else ALLOWED_MODELS[name]).get("approx_bytes") or 0)
        free_bytes = env["data_free_bytes"]
        if free_bytes is not None and free_bytes < total + DISK_MARGIN_BYTES:
            need_gib = (total + DISK_MARGIN_BYTES) / (1024 ** 3)
            free_gib = free_bytes / (1024 ** 3)
            raise ValueError(f"空き容量が不足しています（必要目安 {need_gib:.1f} GiB / 空き {free_gib:.1f} GiB）")
        with self.lock:
            if self._jobs.get(name, {}).get("state") == "downloading":
                return {"model": name, "state": "downloading", "message": "取得を実行中です"}
            # 上の完了確認の後（環境診断中など）に直前の取得が終わった場合は、取り直さない。
            done = self._ready_response(name)
            if done is not None:
                return done
            # shutdown の取消・回収先の取得と同じロックで、起動までを直列化する。
            self._check_admission()
            if name in self._queue_set:
                self._queue = deque(item for item in self._queue if item[0] != name)
                self._queue_set.discard(name)
            cancel_ev = self._register_cancel(name)
            self._jobs[name] = {
                "state": "downloading",
                "progress": 1,
                "downloaded_bytes": 0,
                "total_bytes": total,
                "step": "準備中",
                "error": None,
                "updated_at": datetime.now(UTC).isoformat(),
            }
            target = self._run_runtime_build if is_runtime else self._run_download
            worker = threading.Thread(target=target, args=(name, cancel_ev), name=f"model-dl-{name}", daemon=True)
            self._threads[name] = worker
            worker.start()
        self.events.notify("settings", "speech", "system")
        return {"model": name, "state": "downloading", "message": "準備を開始しました" if is_runtime else "モデル取得を開始しました"}

    # ------------------------------------------------------------ 一括・自動準備キュー
    def queue_prepare(
        self,
        *,
        packs: list[str] | None = None,
        components: list[str] | None = None,
        record_consent: bool = False,
        automatic: bool = False,
        ignore_metered: bool = False,
    ) -> dict:
        """機能パックまたは部品一覧を順序付きで準備キューへ投入する。"""
        if not self.allow_download:
            raise PermissionError("モデル取得の明示許可が未確定のため実行を保留しました")

        env = self.environment_diagnosis()
        selected_packs: list[str] = []
        ordered_ids: list[str] = []
        for pack_id in packs or ():
            if pack_id not in SETUP_PACKS:
                raise ValueError(f"未対応の機能パックです: {pack_id}")
            if pack_id == "alignment" and not env["alignment_eligible"]:
                if automatic:
                    continue
                raise ValueError(env["alignment_reason"] or "字幕の時刻合わせはこの環境で利用できません")
            if pack_id not in selected_packs:
                selected_packs.append(pack_id)
            for cid in self.pack_component_ids(pack_id):
                if cid not in ordered_ids:
                    ordered_ids.append(cid)
        for cid in components or ():
            if cid != ALIGN_RUNTIME and cid not in ALLOWED_MODELS:
                raise ValueError(f"許可されていない部品です: {cid}")
            if cid in (ALIGN_RUNTIME, ALIGN_MODEL) and not env["alignment_eligible"]:
                if automatic:
                    continue
                raise ValueError(env["alignment_reason"] or "字幕の時刻合わせはこの環境で利用できません")
            if cid not in ordered_ids:
                ordered_ids.append(cid)

        pending: list[str] = []
        for cid in ordered_ids:
            if cid == ALIGN_RUNTIME:
                if self.runtime_status(cid)["state"] != "ready":
                    pending.append(cid)
            elif not self.is_ready(cid):
                pending.append(cid)

        if pending:
            needed_bytes = sum(
                int((ALLOWED_RUNTIMES[c] if c == ALIGN_RUNTIME else ALLOWED_MODELS[c]).get("approx_bytes") or 0)
                for c in pending
            )
            free_bytes = env["data_free_bytes"]
            if free_bytes is not None and free_bytes < needed_bytes + DISK_MARGIN_BYTES:
                need_gib = (needed_bytes + DISK_MARGIN_BYTES) / (1024 ** 3)
                free_gib = free_bytes / (1024 ** 3)
                raise ValueError(f"空き容量が不足しています（必要目安 {need_gib:.1f} GiB / 空き {free_gib:.1f} GiB）")

        if record_consent:
            self._check_admission()
            consent_packs = selected_packs or list(self.settings.get("setup", {}).get("enabled_packs", ["speech_core"]))
            updates = {"consent_completed": True, "enabled_packs": list(consent_packs)}
            if self.persist_setup_fn is not None:
                self.persist_setup_fn(updates)
            self.settings.setdefault("setup", {}).update(updates)

        if not pending:
            self.events.notify("settings", "speech", "system")
            return {"state": "ready", "queued": [], "message": "選択された機能はすべて準備済みです"}

        if automatic and not ignore_metered and env["metered_connection"] is True:
            with self.lock:
                self._paused_reason = "従量制課金回線のため自動準備を待機しています"
            self.events.notify("settings", "speech", "system")
            return {"state": "paused", "queued": [], "message": self._paused_reason}

        with self.lock:
            self._check_admission()
            self._paused_reason = None
            added: list[str] = []
            for cid in pending:
                if self._jobs.get(cid, {}).get("state") == "downloading":
                    continue
                if cid in self._queue_set:
                    # 手動投入は、録画終了を待つ同じ部品の自動項目を手動へ格上げし、待機を追い越させる。
                    idx = next((i for i, (item_cid, _auto) in enumerate(self._queue) if item_cid == cid), None)
                    if automatic or idx is None or not self._queue[idx][1]:
                        continue
                    self._queue[idx] = (cid, False)
                    job = self._jobs.get(cid)
                    if job is not None and job.get("state") == "waiting":
                        job["step"] = "順番待ち"
                        job["updated_at"] = datetime.now(UTC).isoformat()
                    added.append(cid)
                    continue
                self._queue.append((cid, automatic))
                self._queue_set.add(cid)
                total = int((ALLOWED_RUNTIMES[cid] if cid == ALIGN_RUNTIME else ALLOWED_MODELS[cid]).get("approx_bytes") or 0)
                self._jobs[cid] = {
                    "state": "waiting",
                    "progress": 0,
                    "downloaded_bytes": 0,
                    "total_bytes": total,
                    "step": "録画・文字起こしの終了を待っています" if automatic and self._should_yield() else "順番待ち",
                    "error": None,
                    "updated_at": datetime.now(UTC).isoformat(),
                }
                added.append(cid)
            self._ensure_queue_thread_locked()
            self._queue_wake.set()
        self.events.notify("settings", "speech", "system")
        if not added:
            return {"state": "queued", "queued": [], "message": "選択された部品はすでに準備中または順番待ちです"}
        return {"state": "queued", "queued": added, "message": "準備を開始しました"}

    def _should_yield(self) -> bool:
        pause_enabled = bool(self.settings.get("setup", {}).get("pause_during_recording", True))
        return pause_enabled and self.is_busy_fn is not None and bool(self.is_busy_fn())

    def _ensure_queue_thread_locked(self) -> None:
        if self._queue_thread is not None and self._queue_thread.is_alive():
            return
        self._queue_thread = threading.Thread(target=self._queue_loop, name="setup-queue", daemon=True)
        self._queue_thread.start()

    def _queue_loop(self) -> None:
        while not self._shutdown.is_set():
            cid: str | None = None
            cancel_ev: threading.Event | None = None
            notify_paused = False
            with self.lock:
                if self._shutdown.is_set():
                    return
                if not self._queue:
                    self._queue_thread = None
                    self._queue_wake.clear()
                    return
                busy = self._should_yield()
                pick_idx = next(
                    (idx for idx, (_item_cid, auto) in enumerate(self._queue) if not (auto and busy)),
                    None,
                )
                if pick_idx is None:
                    reason = "録画・文字起こしを優先して待機しています"
                    if self._paused_reason != reason:
                        self._paused_reason = reason
                        notify_paused = True
                    head_cid = self._queue[0][0]
                    if self._jobs.get(head_cid, {}).get("state") == "waiting" and self._jobs[head_cid].get("step") != reason:
                        self._jobs[head_cid]["step"] = reason
                        notify_paused = True
                else:
                    self._paused_reason = None
                    if pick_idx == 0:
                        picked_cid, _ = self._queue.popleft()
                    else:
                        items = list(self._queue)
                        picked_cid, _ = items.pop(pick_idx)
                        self._queue = deque(items)
                    self._queue_set.discard(picked_cid)
                    if self._jobs.get(picked_cid, {}).get("state") != "downloading":
                        cid = picked_cid
                        cancel_ev = self._register_cancel(cid)
                        total = int((ALLOWED_RUNTIMES[cid] if cid == ALIGN_RUNTIME else ALLOWED_MODELS[cid]).get("approx_bytes") or 0)
                        self._jobs[cid] = {
                            "state": "downloading",
                            "progress": 1,
                            "downloaded_bytes": 0,
                            "total_bytes": total,
                            "step": "準備中",
                            "error": None,
                            "updated_at": datetime.now(UTC).isoformat(),
                        }
            if cid is None:
                if notify_paused:
                    self.events.notify("settings", "speech", "system")
                self._queue_wake.wait(timeout=1.0)
                self._queue_wake.clear()
                continue
            already_ready = (
                self.runtime_status(cid)["state"] == "ready"
                if cid == ALIGN_RUNTIME
                else self.is_ready(cid)
            )
            if already_ready:
                total = int((ALLOWED_RUNTIMES[cid] if cid == ALIGN_RUNTIME else ALLOWED_MODELS[cid]).get("approx_bytes") or 0)
                self._update_job(
                    cid, state="ready", progress=100, downloaded_bytes=total, total_bytes=total, step="完了", error=None,
                )
                self.events.notify("settings", "speech", "system")
                continue
            self.events.notify("settings", "speech", "system")
            if cid == ALIGN_RUNTIME:
                self._run_runtime_build(cid, cancel_ev)
            else:
                self._run_download(cid, cancel_ev)

    def notify_activity_changed(self) -> None:
        """録画・文字起こしの状態変化時に待機中の自動準備を起こす。"""
        self._queue_wake.set()

    def trigger_on_demand(self, component_ids: list[str]) -> bool:
        """同意済みかつ自動準備ポリシーが有効な場合のみ、不足部品をバックグラウンドで自動投入する。"""
        setup_cfg = self.settings.get("setup") or {}
        if not self.allow_download or not setup_cfg.get("consent_completed"):
            return False
        if setup_cfg.get("auto_prepare_policy", "on_demand") not in ("on_demand", "eager"):
            return False
        enabled = {
            cid
            for pack_id in setup_cfg.get("enabled_packs", ["speech_core"])
            for cid in self.pack_component_ids(pack_id)
        }
        filtered = [cid for cid in component_ids if cid in enabled and not self.is_ready(cid)]
        if not filtered:
            return False
        try:
            result = self.queue_prepare(components=filtered, automatic=True)
            return bool(result.get("queued"))
        except (PermissionError, ValueError) as exc:
            logger.info("自動準備をスキップしました: %s", redact(str(exc)))
            return False

    def trigger_eager_on_startup(self) -> bool:
        """同意済みかつ eager 方針のときだけ、有効パックの不足部品をバックグラウンドで自動投入する。"""
        setup_cfg = self.settings.get("setup") or {}
        if not self.allow_download or not setup_cfg.get("consent_completed"):
            return False
        if setup_cfg.get("auto_prepare_policy") != "eager":
            return False
        packs = list(setup_cfg.get("enabled_packs", ["speech_core"]))
        try:
            result = self.queue_prepare(packs=packs, automatic=True)
            return bool(result.get("queued"))
        except (PermissionError, ValueError) as exc:
            logger.info("起動時の自動準備をスキップしました: %s", redact(str(exc)))
            return False

    def cancel(self, component_id: str | None = None) -> dict:
        """実行中・待機中の準備ジョブを安全に中止する（取得済み一時ファイルはレジューム用に保持）。"""
        cancelled: list[str] = []
        with self.lock:
            self._paused_reason = None
            if component_id is None:
                for cid, ev in self._cancel_events.items():
                    if self._jobs.get(cid, {}).get("state") == "downloading":
                        ev.set()
                        cancelled.append(cid)
                while self._queue:
                    cid, _ = self._queue.popleft()
                    self._queue_set.discard(cid)
                    self._jobs[cid] = {
                        **self._jobs.get(cid, {}),
                        "state": "cancelled",
                        "step": "中止しました",
                        "error": None,
                        "updated_at": datetime.now(UTC).isoformat(),
                    }
                    cancelled.append(cid)
            else:
                ev = self._cancel_events.get(component_id)
                if ev is not None and self._jobs.get(component_id, {}).get("state") == "downloading":
                    ev.set()
                    cancelled.append(component_id)
                if component_id in self._queue_set:
                    self._queue = deque(item for item in self._queue if item[0] != component_id)
                    self._queue_set.discard(component_id)
                    self._jobs[component_id] = {
                        **self._jobs.get(component_id, {}),
                        "state": "cancelled",
                        "step": "中止しました",
                        "error": None,
                        "updated_at": datetime.now(UTC).isoformat(),
                    }
                    cancelled.append(component_id)
        self._queue_wake.set()
        self.events.notify("settings", "speech", "system")
        return {"cancelled": cancelled, "message": "準備を中止しました" if cancelled else "実行中の準備はありません"}

    def shutdown(self) -> None:
        self._shutdown.set()
        self.cancel()
        with self.lock:
            threads = list(self._threads.values())
            q_thread = self._queue_thread
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=5.0)
        if q_thread is not None and q_thread.is_alive():
            q_thread.join(timeout=5.0)
