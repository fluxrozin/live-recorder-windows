"""音声認識モデル管理（要求§7.9：明示取得・manifest確定・自動取得禁止・使用中保護）。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .files import checked_local_path
from .logs import redact

logger = logging.getLogger("live_recorder_windows")

ALIGN_MODEL = "cohere-transcribe-2"

ALLOWED_MODELS = {
    "large-v3": {
        "repo_id": "Systran/faster-whisper-large-v3",
        "label": "Whisper large-v3",
        "purpose": "speech",
        "kind": "whisper",
        "required_files": ("model.bin", "config.json"),
    },
    "large-v3-turbo": {
        "repo_id": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        "label": "Whisper large-v3-turbo",
        "purpose": "speech",
        "kind": "whisper",
        "required_files": ("model.bin", "config.json"),
    },
    "pyannote-seg-3": {
        "repo_id": "onnx-community/pyannote-segmentation-3.0",
        "label": "pyannote segmentation 3.0 (ONNX)",
        "purpose": "extended_ass",
        "kind": "onnx",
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
REQUIRED_MODEL_FILES = ("model.bin", "config.json")
EXTENDED_ASS_REQUIRED_MODELS = ("pyannote-seg-3", "wespeaker-resnet34-lm")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _default_hf_download(repo_id: str, staging_dir: Path, token: str | None) -> str:
    """許可済み配布元（Hugging Face）から一時ディレクトリへ取得し確定revisionを返す。"""
    from huggingface_hub import HfApi, hf_hub_download, snapshot_download

    meta = next((item for item in ALLOWED_MODELS.values() if item["repo_id"] == repo_id), None)
    if meta and meta.get("pinned_revision"):
        revision = str(meta["pinned_revision"])
        for rel_file in meta["required_files"]:
            hf_hub_download(
                repo_id=repo_id,
                filename=rel_file,
                revision=revision,
                local_dir=str(staging_dir),
                token=token or False,
            )
        return revision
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


class ModelManager:
    def __init__(
        self, data_dir: Path, settings: dict, secrets, events, *,
        allow_download: bool = False, download_fn=None, on_ready=None,
    ):
        self.models_dir = checked_local_path(data_dir / "models")
        self.settings = settings
        self.secrets = secrets
        self.events = events
        self.allow_download = allow_download
        self.download_fn = download_fn or _default_hf_download
        self.on_ready = on_ready
        self.lock = threading.Lock()
        self._jobs: dict[str, dict] = {}
        self._threads: dict[str, threading.Thread] = {}

    def cleanup_residue(self) -> int:
        """起動時に、取得中断で残った `.{モデル名}.downloading-*` と `.{モデル名}.replaced-*` だけを掃除する。

        命名が許可モデル名と完全一致するもののみ対象。`.replaced-*` は置換途中で最終ディレクトリが
        無いときだけ旧版として戻し、それ以外は削除する。取得中のジョブがあれば何もしない。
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
            for name in ALLOWED_MODELS:
                for kind in ("downloading", "replaced"):
                    if not re.fullmatch(rf"\.{re.escape(name)}\.{kind}-[0-9a-f]{{8}}", entry.name):
                        continue
                    try:
                        if not entry.is_dir() or entry.is_symlink():
                            continue
                        final_dir = self.model_path(name)
                        if kind == "replaced" and not final_dir.exists():
                            os.replace(entry, final_dir)
                        else:
                            shutil.rmtree(entry)
                        removed += 1
                    except OSError as exc:
                        logger.warning("model residue cleanup skipped name=%s: %s", entry.name, type(exc).__name__)
        return removed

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
        return self.read_manifest(name) is not None

    def list_models(self) -> list[dict]:
        configured = self.settings["subtitles"]["speech"]["speech_model"]
        items = []
        with self.lock:
            jobs = dict(self._jobs)
        for name, meta in ALLOWED_MODELS.items():
            manifest = self.read_manifest(name)
            job = jobs.get(name)
            if job and job.get("state") == "downloading":
                state = "downloading"
            elif manifest is not None:
                state = "ready"
            elif job and job.get("state") == "failed":
                state = "failed"
            else:
                state = "not_installed"
            purpose = meta.get("purpose", "speech")
            extra = {}
            if purpose == "alignment":
                # 整列は別実行環境（align-env）とモデルが両方そろったときだけ働く。環境の有無も画面に出す。
                from .speech_realign import environment_ready

                extra["environment_ready"] = environment_ready()
            items.append({
                **extra,
                "name": name,
                "label": meta["label"],
                "purpose": purpose,
                "repo_id": meta["repo_id"],
                "state": state,
                "in_use": name == configured if purpose == "speech" else True,
                "revision": manifest.get("revision") if manifest else None,
                "completed_at": manifest.get("completed_at") if manifest else None,
                "path": str(self.model_path(name)),
                "progress": job.get("progress") if job else (100 if manifest else 0),
                "error": job.get("error") if job else None,
            })
        return items

    def _run_download(self, name: str) -> None:
        meta = ALLOWED_MODELS[name]
        repo_id = meta["repo_id"]
        required = meta["required_files"]
        expected_hashes: dict[str, str] = meta.get("sha256") or {}
        self.models_dir.mkdir(parents=True, exist_ok=True)
        staging = checked_local_path(self.models_dir / f".{name}.downloading-{uuid4().hex[:8]}")
        staging.mkdir(parents=True, exist_ok=True)
        token = self.secrets.get(self.settings["credentials"]["hf_token_env"])
        try:
            revision = str(self.download_fn(repo_id, staging, token) or "unknown")
            missing = [req for req in required if not (staging / req).is_file()]
            if missing:
                raise ValueError(f"取得結果に必要ファイルが不足しています: {', '.join(missing)}")
            recorded_hashes: dict[str, str] = {}
            for rel_file, expected in expected_hashes.items():
                actual = _file_sha256(staging / rel_file)
                if actual != expected.lower():
                    raise ValueError(f"取得ファイルのSHA-256整合検証に失敗しました: {rel_file}")
                recorded_hashes[rel_file] = actual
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
            handle, tmp_manifest = tempfile.mkstemp(dir=staging, prefix=".manifest-")
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    json.dump(manifest_payload, stream, ensure_ascii=False, indent=2)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp_manifest, staging / "manifest.json")
            except BaseException:
                Path(tmp_manifest).unlink(missing_ok=True)
                raise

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
            with self.lock:
                self._jobs[name] = {
                    "state": "ready",
                    "progress": 100,
                    "error": None,
                    "revision": revision,
                    "updated_at": completed_at,
                }
            if self.on_ready is not None:
                self.on_ready(name)
        except Exception as exc:
            shutil.rmtree(staging, ignore_errors=True)
            with self.lock:
                self._jobs[name] = {
                    "state": "failed",
                    "progress": 0,
                    "error": redact(str(exc))[:200],
                    "updated_at": datetime.now(UTC).isoformat(),
                }
        finally:
            self.events.notify("settings", "speech", "system")

    def request_download(self, name: str) -> dict:
        """許可済みモデルの明示取得を受け付ける（起動・推論・診断から自動取得しない）。"""
        if name not in ALLOWED_MODELS:
            raise ValueError("許可されていないモデル名です")
        if self.is_ready(name):
            return {"model": name, "state": "ready", "message": "このモデルは取得済みです"}
        if not self.allow_download:
            with self.lock:
                self._jobs[name] = {
                    "state": "failed",
                    "progress": 0,
                    "error": "モデル取得は明示許可・配布元確認が未確定のため保留中です",
                    "updated_at": datetime.now(UTC).isoformat(),
                }
            self.events.notify("settings", "speech", "system")
            raise PermissionError("モデル取得の明示許可が未確定のため実行を保留しました")
        with self.lock:
            if self._jobs.get(name, {}).get("state") == "downloading":
                return {"model": name, "state": "downloading", "message": "取得を実行中です"}
            self._jobs[name] = {
                "state": "downloading", "progress": 10, "error": None,
                "updated_at": datetime.now(UTC).isoformat(),
            }
            worker = threading.Thread(target=self._run_download, args=(name,), name=f"model-dl-{name}", daemon=True)
            self._threads[name] = worker
            worker.start()
        self.events.notify("settings", "speech", "system")
        return {"model": name, "state": "downloading", "message": "モデル取得を開始しました"}
