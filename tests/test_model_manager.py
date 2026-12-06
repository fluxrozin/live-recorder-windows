"""モデル取得の安全条件：明示許可なしに取得せず、検証失敗・中断時に既存モデルと一時領域を壊さない。"""

from __future__ import annotations

import hashlib
import json
import sys
import types
from pathlib import Path

import pytest

from live_recorder_windows import models
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.models import ALLOWED_MODELS, ModelManager


class _Events:
    def __init__(self):
        self.calls = []

    def notify(self, *topics):
        self.calls.append(topics)


class _Secrets:
    def __init__(self, token=None):
        self.token = token
        self.asked = []

    def get(self, name):
        self.asked.append(name)
        return self.token


@pytest.fixture
def settings() -> dict:
    return read_toml(Path("config.toml"))[1]


def _manager(tmp_path, settings, *, download_fn=None, allow=True, on_ready=None, secrets=None) -> ModelManager:
    return ModelManager(
        tmp_path, settings, secrets or _Secrets(), _Events(),
        allow_download=allow, download_fn=download_fn, on_ready=on_ready,
    )


def _wait(manager: ModelManager, name: str) -> None:
    manager._threads[name].join(10)
    assert not manager._threads[name].is_alive()


def _whisper_payload(repo_id, staging, token):
    (staging / "model.bin").write_bytes(b"weights")
    (staging / "config.json").write_text("{}", encoding="utf-8")
    return "rev-123"


def test_model_names_outside_the_allow_list_are_rejected(tmp_path, settings):
    manager = _manager(tmp_path, settings)
    for call in (manager.model_path, manager.model_file_path, manager.request_download):
        with pytest.raises(ValueError, match="許可されていない"):
            call("../../evil")


def test_download_is_refused_without_explicit_permission_and_nothing_is_fetched(tmp_path, settings):
    fetched = []
    manager = _manager(tmp_path, settings, allow=False, download_fn=lambda *a: fetched.append(a))
    with pytest.raises(PermissionError):
        manager.request_download("large-v3")
    assert fetched == [] and not (tmp_path / "models").exists()
    listing = {m["name"]: m for m in manager.list_models()}
    assert listing["large-v3"]["state"] == "failed" and "保留" in listing["large-v3"]["error"]


def test_successful_download_publishes_a_manifest_and_marks_ready(tmp_path, settings):
    ready = []
    secrets = _Secrets(token="hf_secret_value")
    seen = {}

    def fetch(repo, staging, token):
        seen.update(repo=repo, token=token)
        return _whisper_payload(repo, staging, token)

    manager = _manager(tmp_path, settings, download_fn=fetch, on_ready=ready.append, secrets=secrets)
    assert manager.request_download("large-v3")["state"] == "downloading"
    assert manager.request_download("large-v3")["state"] == "downloading"  # 二重起動しない
    _wait(manager, "large-v3")
    assert seen == {"repo": ALLOWED_MODELS["large-v3"]["repo_id"], "token": "hf_secret_value"}
    assert secrets.asked == [settings["credentials"]["hf_token_env"]]
    manifest = manager.read_manifest("large-v3")
    assert manifest["revision"] == "rev-123" and manifest["complete"] is True
    assert manager.is_ready("large-v3") and ready == ["large-v3"]
    assert manager.request_download("large-v3")["state"] == "ready"  # 取得済みは再取得しない
    row = next(m for m in manager.list_models() if m["name"] == "large-v3")
    assert row["state"] == "ready" and row["in_use"] == (settings["subtitles"]["speech"]["speech_model"] == "large-v3")
    assert row["progress"] == 100 and row["revision"] == "rev-123"
    assert not [p for p in (tmp_path / "models").iterdir() if p.name.startswith(".")]


def test_incomplete_download_never_becomes_ready_and_leaves_no_staging(tmp_path, settings):
    def partial(repo, staging, token):
        (staging / "config.json").write_text("{}", encoding="utf-8")
        return "rev"

    manager = _manager(tmp_path, settings, download_fn=partial)
    manager.request_download("large-v3-turbo")
    _wait(manager, "large-v3-turbo")
    row = next(m for m in manager.list_models() if m["name"] == "large-v3-turbo")
    assert row["state"] == "failed" and "model.bin" in row["error"]
    assert not manager.is_ready("large-v3-turbo")
    assert list((tmp_path / "models").iterdir()) == []


def test_download_errors_are_redacted_and_bounded(tmp_path, settings):
    def boom(repo, staging, token):
        raise RuntimeError("401 Authorization: Bearer hf_abcdefghijklmnopqrstuvwxyz0123456789 " + "x" * 400)

    manager = _manager(tmp_path, settings, download_fn=boom)
    manager.request_download("large-v3")
    _wait(manager, "large-v3")
    error = next(m for m in manager.list_models() if m["name"] == "large-v3")["error"]
    assert "hf_abcdefghijklmnopqrstuvwxyz" not in error and len(error) <= 200


def test_hash_mismatch_for_pinned_onnx_models_is_rejected(tmp_path, settings):
    def tampered(repo, staging, token):
        target = staging / "onnx"
        target.mkdir()
        (target / "model.onnx").write_bytes(b"not the pinned model")
        return "rev"

    manager = _manager(tmp_path, settings, download_fn=tampered)
    manager.request_download("pyannote-seg-3")
    _wait(manager, "pyannote-seg-3")
    row = next(m for m in manager.list_models() if m["name"] == "pyannote-seg-3")
    assert row["state"] == "failed" and "SHA-256" in row["error"]
    assert not manager.is_ready("pyannote-seg-3")


def test_matching_hash_is_recorded_in_the_manifest(tmp_path, settings, monkeypatch):
    payload = b"pinned bytes"
    monkeypatch.setitem(ALLOWED_MODELS["pyannote-seg-3"], "sha256", {"onnx/model.onnx": hashlib.sha256(payload).hexdigest()})

    def good(repo, staging, token):
        (staging / "onnx").mkdir()
        (staging / "onnx" / "model.onnx").write_bytes(payload)
        return "pinned"

    manager = _manager(tmp_path, settings, download_fn=good)
    manager.request_download("pyannote-seg-3")
    _wait(manager, "pyannote-seg-3")
    manifest = manager.read_manifest("pyannote-seg-3")
    assert manifest["sha256"] == {"onnx/model.onnx": hashlib.sha256(payload).hexdigest()}
    assert manager.model_file_path("pyannote-seg-3") == manager.model_path("pyannote-seg-3") / "onnx" / "model.onnx"


def test_failed_replacement_keeps_the_previously_installed_model(tmp_path, settings, monkeypatch):
    manager = _manager(tmp_path, settings, download_fn=_whisper_payload)
    manager.request_download("large-v3")
    _wait(manager, "large-v3")
    final = manager.model_path("large-v3")
    manifest_file = final / "manifest.json"
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    manifest["complete"] = False  # 再取得を強制する
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
    (final / "model.bin").write_bytes(b"old weights")

    real_replace = models.os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if Path(dst) == final and ".downloading-" in str(src):
            raise OSError("disk error during publish")
        return real_replace(src, dst)

    monkeypatch.setattr(models.os, "replace", flaky)
    manager.request_download("large-v3")
    _wait(manager, "large-v3")
    assert (final / "model.bin").read_bytes() == b"old weights"
    assert next(m for m in manager.list_models() if m["name"] == "large-v3")["state"] in {"failed", "ready"}
    assert not [p for p in (tmp_path / "models").iterdir() if ".downloading-" in p.name or ".replaced-" in p.name]


def test_successful_replacement_swaps_the_model_and_drops_the_backup(tmp_path, settings):
    manager = _manager(tmp_path, settings, download_fn=_whisper_payload)
    manager.request_download("large-v3")
    _wait(manager, "large-v3")
    final = manager.model_path("large-v3")
    manifest = json.loads((final / "manifest.json").read_text(encoding="utf-8"))
    manifest["complete"] = False
    (final / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (final / "stale.bin").write_bytes(b"old")
    manager.request_download("large-v3")
    _wait(manager, "large-v3")
    assert manager.is_ready("large-v3") and not (final / "stale.bin").exists()
    assert [p.name for p in (tmp_path / "models").iterdir()] == ["large-v3"]


@pytest.mark.parametrize("content", ["{broken", "[]", '{"complete": false, "model": "large-v3"}', '{"complete": true, "model": "other"}'])
def test_manifest_must_be_complete_and_match_the_model(tmp_path, settings, content):
    manager = _manager(tmp_path, settings)
    final = manager.model_path("large-v3")
    final.mkdir(parents=True)
    (final / "model.bin").write_bytes(b"x")
    (final / "config.json").write_text("{}", encoding="utf-8")
    (final / "manifest.json").write_text(content, encoding="utf-8")
    assert manager.read_manifest("large-v3") is None and manager.is_ready("large-v3") is False


def test_manifest_is_rejected_when_a_required_file_disappears(tmp_path, settings):
    manager = _manager(tmp_path, settings, download_fn=_whisper_payload)
    manager.request_download("large-v3")
    _wait(manager, "large-v3")
    (manager.model_path("large-v3") / "model.bin").unlink()
    assert manager.is_ready("large-v3") is False
    assert manager.read_manifest("large-v3-turbo") is None


def test_cleanup_residue_removes_only_exact_residue_names(tmp_path, settings):
    manager = _manager(tmp_path, settings)
    base = tmp_path / "models"
    assert manager.cleanup_residue() == 0  # フォルダ未作成
    base.mkdir()
    stale = base / ".large-v3.downloading-0123abcd"
    stale.mkdir()
    (stale / "partial.bin").write_bytes(b"x")
    lookalikes = [base / ".large-v3.downloading-XYZ", base / "large-v3.downloading-0123abcd", base / ".unknown.downloading-0123abcd"]
    for path in lookalikes:
        path.mkdir()
    (base / ".large-v3-turbo.downloading-0123abcd").write_text("a file, not a directory", encoding="utf-8")
    assert manager.cleanup_residue() == 1
    assert not stale.exists() and all(p.exists() for p in lookalikes)


def test_cleanup_restores_an_interrupted_replacement_only_when_the_final_dir_is_missing(tmp_path, settings):
    manager = _manager(tmp_path, settings)
    base = tmp_path / "models"
    base.mkdir()
    old = base / ".large-v3.replaced-0123abcd"
    old.mkdir()
    (old / "model.bin").write_bytes(b"old")
    assert manager.cleanup_residue() == 1
    assert (base / "large-v3" / "model.bin").read_bytes() == b"old" and not old.exists()
    again = base / ".large-v3.replaced-89abcdef"
    again.mkdir()
    (again / "model.bin").write_bytes(b"older")
    assert manager.cleanup_residue() == 1
    assert (base / "large-v3" / "model.bin").read_bytes() == b"old" and not again.exists()


def test_cleanup_is_skipped_while_a_download_is_running(tmp_path, settings):
    manager = _manager(tmp_path, settings)
    (tmp_path / "models").mkdir()
    residue = tmp_path / "models" / ".large-v3.downloading-0123abcd"
    residue.mkdir()
    manager._jobs["large-v3"] = {"state": "downloading"}
    assert manager.cleanup_residue() == 0 and residue.exists()


def test_default_downloader_pins_onnx_revisions_and_snapshots_whisper(tmp_path, monkeypatch):
    calls = []
    fake = types.ModuleType("huggingface_hub")
    fake.hf_hub_download = lambda **kw: calls.append(("file", kw))
    fake.snapshot_download = lambda **kw: calls.append(("snap", kw))

    class Api:
        def __init__(self, token=None):
            calls.append(("api", token))

        def model_info(self, repo_id, token=None):
            return types.SimpleNamespace(sha="resolved-sha")

    fake.HfApi = Api
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake)
    onnx = ALLOWED_MODELS["pyannote-seg-3"]
    assert models._default_hf_download(onnx["repo_id"], tmp_path, "tok") == onnx["pinned_revision"]
    kind, kwargs = calls[0]
    assert kind == "file" and kwargs["revision"] == onnx["pinned_revision"] and kwargs["token"] == "tok"
    calls.clear()
    assert models._default_hf_download(ALLOWED_MODELS["large-v3"]["repo_id"], tmp_path, None) == "resolved-sha"
    assert ("api", False) in calls and calls[-1][1]["token"] is False and calls[-1][1]["revision"] == "resolved-sha"


def test_file_sha256_streams_large_files(tmp_path):
    big = tmp_path / "big.bin"
    data = b"a" * (2 * 1024 * 1024 + 17)
    big.write_bytes(data)
    assert models._file_sha256(big) == hashlib.sha256(data).hexdigest()
