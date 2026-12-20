"""コンポーネント自動準備（部品台帳・align-env データ領域分離・レジューム・進捗・中止・自動補完・API）の回帰テスト。"""

from __future__ import annotations

import copy
import errno
import hashlib
import json
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from live_recorder_windows import gpu_idle, media, models, speech_realign
from live_recorder_windows.configuration import normalize_operating_config, read_toml, validate
from live_recorder_windows.database import open_database
from live_recorder_windows.models import (
    ALIGN_MODEL,
    ALIGN_RUNTIME,
    ALLOWED_MODELS,
    DownloadCancelled,
    ModelManager,
)
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service


class _Events:
    def __init__(self):
        self.calls: list[tuple[str, ...]] = []

    def notify(self, *topics):
        self.calls.append(topics)


class _Secrets:
    def __init__(self, token: str | None = None):
        self.token = token

    def get(self, _name: str):
        return self.token


def _settings() -> dict:
    return copy.deepcopy(read_toml(Path("config.toml"))[1])


def _wait_until(pred, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.02)
    assert pred()


# ------------------------------------------------------------ 設定・ハードウェア・FFmpeg
def test_setup_config_validation_and_backfill():
    defaults = _settings()
    validate(defaults, defaults)

    # 旧運用コピーに [setup] が無い場合は配布初期値で補完される
    legacy = copy.deepcopy(defaults)
    del legacy["setup"]
    normalize_operating_config(legacy, defaults)
    assert legacy["setup"] == defaults["setup"]
    validate(legacy, defaults)

    # 旧運用コピーに large-v3-turbo が残っていても large-v3 へ安全に移行される
    turbo_legacy = copy.deepcopy(defaults)
    turbo_legacy["subtitles"]["speech"]["speech_model"] = "large-v3-turbo"
    normalize_operating_config(turbo_legacy, defaults)
    assert turbo_legacy["subtitles"]["speech"]["speech_model"] == "large-v3"
    validate(turbo_legacy, defaults)

    # 不正なパック名や重複は拒否される
    bad = copy.deepcopy(defaults)
    bad["setup"]["enabled_packs"] = ["speech_core", "speech_core"]
    with pytest.raises(ValueError, match="enabled_packs"):
        validate(bad, defaults)

    bad2 = copy.deepcopy(defaults)
    bad2["setup"]["enabled_packs"] = ["unknown_pack"]
    with pytest.raises(ValueError, match="enabled_packs"):
        validate(bad2, defaults)

    bad3 = copy.deepcopy(defaults)
    bad3["setup"]["auto_prepare_policy"] = "always"
    with pytest.raises(ValueError):
        validate(bad3, defaults)


def test_gpu_capabilities_checks_driver_580_and_cuda_13(monkeypatch):
    # GPU 不在
    monkeypatch.setattr(gpu_idle, "_library", lambda: None)
    caps = gpu_idle.query_cuda_capabilities()
    assert caps.has_gpu is False and caps.supports_alignment is False

    # ドライバ 570（CUDA 12.8）→ 整列非対応
    class _FakeNvml:
        def __init__(self, driver: bytes, cuda_ver: int, name: bytes):
            self.driver = driver
            self.cuda_ver = cuda_ver
            self.name = name

        def nvmlDeviceGetCount_v2(self, count_ptr):
            count_ptr._obj.value = 1
            return 0

        def nvmlSystemGetDriverVersion(self, buf, _size):
            buf.value = self.driver
            return 0

        def nvmlSystemGetCudaDriverVersion_v2(self, ptr):
            ptr._obj.value = self.cuda_ver
            return 0

        def nvmlDeviceGetHandleByIndex_v2(self, _idx, handle_ptr):
            handle_ptr._obj.value = 1
            return 0

        def nvmlDeviceGetName(self, _handle, buf, _size):
            buf.value = self.name
            return 0

    monkeypatch.setattr(gpu_idle, "_library", lambda: _FakeNvml(b"572.16", 12080, b"NVIDIA RTX 4090"))
    old = gpu_idle.query_cuda_capabilities()
    assert old.has_gpu is True and old.driver_major == 572 and old.cuda_version == "12.8"
    assert old.supports_alignment is False and old.device_name == "NVIDIA RTX 4090"

    monkeypatch.setattr(gpu_idle, "_library", lambda: _FakeNvml(b"581.29", 13000, b"NVIDIA RTX 5090"))
    new = gpu_idle.query_cuda_capabilities()
    assert new.has_gpu is True and new.driver_major == 581 and new.cuda_version == "13.0"
    assert new.supports_alignment is True and new.device_name == "NVIDIA RTX 5090"


def test_media_tools_resolve_prefers_bundled_bin_over_path(tmp_path, monkeypatch):
    bundled = tmp_path / "bin"
    bundled.mkdir()
    ff = bundled / "ffmpeg.exe"
    fp = bundled / "ffprobe.exe"
    ff.write_bytes(b"")
    fp.write_bytes(b"")

    def fake_output(cmd, **_kw):
        if "-version" in cmd:
            return "ffmpeg version 7.1-bundled Copyright"
        return "Protocols:\n  https\n"

    monkeypatch.setattr(media.subprocess, "check_output", fake_output)
    monkeypatch.setattr(media.shutil, "which", lambda _n: None)
    resolved = media.MediaTools.resolve("", bundled_dir=bundled)
    assert resolved.ffmpeg == ff.resolve() and resolved.ffprobe == fp.resolve()
    assert resolved.https is True


# ------------------------------------------------------------ align-env 分離・フォールバック
def test_align_env_prefers_managed_manifest_and_falls_back_to_legacy(tmp_path, monkeypatch):
    legacy_root = tmp_path / "repo" / "align-env"
    monkeypatch.setattr(speech_realign, "ENV_ROOT", legacy_root)
    data_dir = tmp_path / "data"

    # どちらも未作成
    assert speech_realign.environment_source(data_dir) == "missing"
    assert speech_realign.environment_ready(data_dir) is False

    # 開発ツリー側に旧環境があればフォールバック利用（Choice 2A）
    legacy_py = legacy_root / ".venv" / "Scripts" / "python.exe"
    legacy_py.parent.mkdir(parents=True)
    legacy_py.write_bytes(b"legacy")
    assert speech_realign.environment_source(data_dir) == "legacy"
    assert speech_realign.align_python(data_dir) == legacy_py
    assert speech_realign.environment_ready(data_dir) is True

    # data_dir 側に python.exe だけあっても manifest.json が無ければ managed 扱いしない（途中中断の誤認防止）
    managed_py = speech_realign.runtime_dir(data_dir) / ".venv" / "Scripts" / "python.exe"
    managed_py.parent.mkdir(parents=True)
    managed_py.write_bytes(b"managed")
    assert speech_realign.read_runtime_manifest(data_dir) is None
    assert speech_realign.environment_source(data_dir) == "legacy"

    # manifest.json 確定後は data_dir 管理実体を優先
    (speech_realign.runtime_dir(data_dir) / "manifest.json").write_text(
        json.dumps({"component": "align-env", "complete": True, "lock_sha256": "abc"}),
        encoding="utf-8",
    )
    assert speech_realign.environment_source(data_dir) == "managed"
    assert speech_realign.align_python(data_dir) == managed_py


# ------------------------------------------------------------ Whisper 版固定・レジューム・中止
def test_whisper_models_have_pinned_revisions_and_sha256():
    assert "large-v3-turbo" not in ALLOWED_MODELS
    meta = ALLOWED_MODELS["large-v3"]
    assert len(meta["pinned_revision"]) == 40
    assert set(meta["download_files"]) == set(meta["sha256"])
    assert all(len(h) == 64 for h in meta["sha256"].values())


def test_http_downloader_supports_range_resume_and_cancellation(tmp_path, monkeypatch):
    payload = b"0123456789abcdefghij"  # 20 bytes
    meta = ALLOWED_MODELS["pyannote-seg-3"]
    monkeypatch.setitem(meta, "sha256", {"onnx/model.onnx": hashlib.sha256(payload).hexdigest()})
    monkeypatch.setitem(meta, "approx_bytes", len(payload))

    requests_seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range")
        requests_seen.append({"url": str(request.url), "range": rng})
        if rng and rng.startswith("bytes="):
            start = int(rng.split("=")[1].split("-")[0])
            body = payload[start:]
            return httpx.Response(206, content=body, headers={"content-length": str(len(body))})
        return httpx.Response(200, content=payload, headers={"content-length": str(len(payload))})

    real_client = httpx.Client
    monkeypatch.setattr(
        models.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **{k: v for k, v in kw.items() if k != "transport"}),
    )

    staging = tmp_path / "staging"
    part = staging / "onnx" / "model.onnx.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(payload[:8])  # 前回途中まで取得した 8 バイト

    # 既に中止フラグが立っていれば即座に DownloadCancelled（.part を消さない）
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(DownloadCancelled):
        models._default_hf_download(meta["repo_id"], staging, None, cancel_event=cancel)
    assert part.read_bytes() == payload[:8]

    # 再開すると Range: bytes=8- で続きだけ取得して完成する
    cancel.clear()
    rev = models._default_hf_download(meta["repo_id"], staging, None, cancel_event=cancel)
    assert rev == meta["pinned_revision"]
    assert requests_seen[-1]["range"] == "bytes=8-"
    assert (staging / "onnx" / "model.onnx").read_bytes() == payload
    assert not part.exists()


def test_fixed_staging_is_preserved_on_cancel_and_cleaned_on_revision_mismatch(tmp_path):
    settings = _settings()
    mgr = ModelManager(tmp_path, settings, _Secrets(), _Events(), allow_download=True)
    staging = tmp_path / "models" / ".large-v3.downloading"
    staging.mkdir(parents=True)
    (staging / "model.bin.part").write_bytes(b"partial")
    (staging / "staging-meta.json").write_text(
        json.dumps({"model": "large-v3", "revision": ALLOWED_MODELS["large-v3"]["pinned_revision"]}),
        encoding="utf-8",
    )
    # 現行 revision と一致するレジューム用一時領域は起動時掃除で消さない
    assert mgr.cleanup_residue() == 0
    assert (staging / "model.bin.part").is_file()

    # 別 revision の古い一時領域は掃除する
    (staging / "staging-meta.json").write_text(
        json.dumps({"model": "large-v3", "revision": "old-rev"}),
        encoding="utf-8",
    )
    assert mgr.cleanup_residue() == 1
    assert not staging.exists()


# ------------------------------------------------------------ キュー・録画譲歩・同意・自動準備
def test_queue_prepare_builds_packs_records_consent_and_yields_during_recording(tmp_path, monkeypatch):
    settings = _settings()
    saved_consent: list[dict] = []
    busy_flag = {"busy": True}
    order: list[str] = []

    # 軽量テスト用に全モデルの期待ハッシュを統一
    fake_bytes = b"verified-content"
    fake_sha = hashlib.sha256(fake_bytes).hexdigest()
    for name in ("large-v3", "pyannote-seg-3", "wespeaker-resnet34-lm", ALIGN_MODEL):
        req_files = ALLOWED_MODELS[name].get("download_files") or ALLOWED_MODELS[name]["required_files"]
        monkeypatch.setitem(ALLOWED_MODELS[name], "sha256", {f: fake_sha for f in req_files})

    def fake_download(repo_id, staging, _token, *, progress_cb=None, cancel_event=None):
        name = next(k for k, v in ALLOWED_MODELS.items() if v["repo_id"] == repo_id)
        order.append(name)
        files = ALLOWED_MODELS[name].get("download_files") or ALLOWED_MODELS[name]["required_files"]
        for rel in files:
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(fake_bytes)
        if progress_cb:
            progress_cb(len(fake_bytes), len(fake_bytes), files[-1])
        return ALLOWED_MODELS[name]["pinned_revision"]

    def fake_build_runtime(data_dir, _def_dir, *, uv_bin=None, progress_cb=None, cancel_event=None):
        order.append(ALIGN_RUNTIME)
        if progress_cb:
            progress_cb(50, "syncing", "構築中")
        py = speech_realign.runtime_dir(data_dir) / ".venv" / "Scripts" / "python.exe"
        py.parent.mkdir(parents=True, exist_ok=True)
        py.write_bytes(b"py")
        return {"lock_sha256": "lock123", "torch_version": "2.14.1", "transformers_version": "5.27.0"}

    monkeypatch.setattr(speech_realign, "ENV_ROOT", tmp_path / "no-legacy-align")
    mgr = ModelManager(
        tmp_path / "data",
        settings,
        _Secrets(),
        _Events(),
        allow_download=True,
        download_fn=fake_download,
        runtime_builder_fn=fake_build_runtime,
        is_busy_fn=lambda: busy_flag["busy"],
        persist_setup_fn=saved_consent.append,
        gpu_caps_fn=lambda: gpu_idle.GpuCapabilities(True, 1, "RTX 5090", "581.29", 581, "13.0", 13000),
        metered_fn=lambda: False,
        disk_free_fn=lambda _p: 100 * 1024**3,
        uv_bin_fn=lambda: Path("C:/uv.exe"),
    )

    # 1) 自動準備は録画中（busy=True）なら待機する
    settings["setup"]["consent_completed"] = True
    assert mgr.trigger_on_demand(["pyannote-seg-3"]) is True
    time.sleep(0.15)
    assert order == []
    st = mgr.setup_status()
    assert st["active"] is not None and st["active"]["waiting"] is True

    # 2) 録画終了で自動再開し完了する
    busy_flag["busy"] = False
    mgr.notify_activity_changed()
    _wait_until(lambda: mgr.is_ready("pyannote-seg-3"))
    assert order == ["pyannote-seg-3"]

    # 3) 「まとめて準備」で残りの基本パック＋時刻合わせパックを順序付きで準備し同意を記録
    res = mgr.queue_prepare(packs=["speech_core", "alignment"], record_consent=True)
    assert res["state"] == "queued"
    assert saved_consent[-1] == {"consent_completed": True, "enabled_packs": ["speech_core", "alignment"]}
    _wait_until(lambda: mgr.is_ready("large-v3") and mgr.is_runtime_ready() and mgr.is_ready(ALIGN_MODEL))
    assert order == ["pyannote-seg-3", "wespeaker-resnet34-lm", "large-v3", ALIGN_RUNTIME, ALIGN_MODEL]
    mgr.shutdown()


def test_queue_prepare_checks_disk_space_gpu_and_metered(tmp_path, monkeypatch):
    settings = _settings()
    monkeypatch.setattr(speech_realign, "ENV_ROOT", tmp_path / "no-legacy")
    # 1) 容量不足は拒否
    mgr_low = ModelManager(
        tmp_path / "d1", settings, _Secrets(), _Events(),
        allow_download=True,
        gpu_caps_fn=lambda: gpu_idle.GpuCapabilities(False),
        disk_free_fn=lambda _p: 500 * 1024**2,
        metered_fn=lambda: False,
        uv_bin_fn=lambda: None,
    )
    with pytest.raises(ValueError, match="空き容量が不足"):
        mgr_low.queue_prepare(packs=["speech_core"])

    # 2) GPU 非対応で alignment を明示要求すると拒否
    with pytest.raises(ValueError, match="NVIDIA GPU"):
        mgr_low.queue_prepare(packs=["alignment"])

    # 3) 従量制回線では自動準備は待機扱い（ダウンロードしない）
    mgr_metered = ModelManager(
        tmp_path / "d2", settings, _Secrets(), _Events(),
        allow_download=True,
        gpu_caps_fn=lambda: gpu_idle.GpuCapabilities(False),
        disk_free_fn=lambda _p: 50 * 1024**3,
        metered_fn=lambda: True,
        uv_bin_fn=lambda: None,
    )
    res = mgr_metered.queue_prepare(packs=["speech_core"], automatic=True)
    assert res["state"] == "paused" and "従量制" in res["message"]

    # 4) allow_download=False では自動も明示も一切実行しない
    mgr_blocked = ModelManager(tmp_path / "d3", settings, _Secrets(), _Events(), allow_download=False)
    settings["setup"]["consent_completed"] = True
    settings["setup"]["auto_prepare_policy"] = "eager"
    assert mgr_blocked.trigger_eager_on_startup() is False
    assert mgr_blocked.trigger_on_demand(["large-v3"]) is False
    with pytest.raises(PermissionError):
        mgr_blocked.queue_prepare(packs=["speech_core"])


# ------------------------------------------------------------ Web API と設定永続化
def test_setup_api_status_prepare_cancel_and_consent_persistence(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "setup_api"
    prepare_dedicated(Path.cwd(), root, 18912)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)

    gate = threading.Event()
    fake_bytes = b"api-model-bytes"
    fake_sha = hashlib.sha256(fake_bytes).hexdigest()
    for name in ("large-v3", "pyannote-seg-3", "wespeaker-resnet34-lm"):
        req_files = ALLOWED_MODELS[name].get("download_files") or ALLOWED_MODELS[name]["required_files"]
        monkeypatch.setitem(ALLOWED_MODELS[name], "sha256", {f: fake_sha for f in req_files})

    def slow_download(repo_id, staging, _token, *, progress_cb=None, cancel_event=None):
        name = next(k for k, v in ALLOWED_MODELS.items() if v["repo_id"] == repo_id)
        for _ in range(100):
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelled("cancelled")
            if gate.is_set():
                break
            time.sleep(0.02)
        files = ALLOWED_MODELS[name].get("download_files") or ALLOWED_MODELS[name]["required_files"]
        for rel in files:
            target_file = staging / rel
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_bytes(fake_bytes)
        return ALLOWED_MODELS[name]["pinned_revision"]

    try:
        service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
        service.models.gpu_caps_fn = lambda: gpu_idle.GpuCapabilities(False)
        service.models.disk_free_fn = lambda _p: 50 * 1024**3
        service.models.metered_fn = lambda: False
        service.models.download_fn = slow_download

        client = TestClient(service.app, base_url="http://127.0.0.1:18912")
        headers = {"X-CSRF-Token": service.csrf}

        # GET /api/v1/setup/status と設定画面・ホーム画面の表示
        st = client.get("/api/v1/setup/status")
        assert st.status_code == 200
        body = st.json()
        assert body["policy"]["consent_completed"] is False
        assert {p["id"] for p in body["packs"]} == {"speech_core", "alignment"}
        # Z3 のホーム：「はじめに」の手順に「準備を始める」（基本パックをまとめて準備）と設定のモデルの節への導線を置く
        home_html = client.get("/").text
        assert "準備を始める" in home_html and "data-setup-prepare=" in home_html
        assert "AI機能の準備・モデル" in client.get("/settings").text

        # allow_download=False の間は 409 で拒否
        denied = client.post("/api/v1/setup/prepare", json={"packs": ["speech_core"]}, headers=headers)
        assert denied.status_code == 409

        # 許可して同意＋準備開始 → 運用 config.toml へ consent_completed=true が保存される
        service.models.allow_download = True
        before_rev = client.get("/api/v1/settings").json()["revision"]
        started = client.post(
            "/api/v1/setup/prepare",
            json={"packs": ["speech_core"], "record_consent": True},
            headers=headers,
        )
        assert started.status_code == 202
        assert started.json()["state"] == "queued"
        new_rev = started.json().get("config_revision")
        assert isinstance(new_rev, str) and len(new_rev) == 64
        # N2: 投入前の版も返し、画面はこれと保持版の一致で追従可否を判断する
        assert started.json()["previous_config_revision"] == before_rev
        assert new_rev != before_rev
        _, persisted = target.load()
        assert persisted["setup"]["consent_completed"] is True
        assert persisted["setup"]["enabled_packs"] == ["speech_core"]
        # R2: 返却された config_revision で直後に設定保存が 200 で通る
        saved = client.put(
            "/api/v1/settings",
            json={"revision": new_rev, "values": {"setup.pause_during_recording": False}},
            headers=headers,
        )
        assert saved.status_code == 200

        # 実行中に中止できる
        _wait_until(lambda: any(m["state"] == "downloading" for m in service.models.list_models()))
        cancelled = client.post("/api/v1/setup/cancel", json={}, headers=headers)
        assert cancelled.status_code == 200 and cancelled.json()["cancelled"]
        _wait_until(lambda: all(m["state"] != "downloading" for m in service.models.list_models()))

        # 再開して全件完了させる
        gate.set()
        resumed = client.post("/api/v1/setup/prepare", json={"packs": ["speech_core"]}, headers=headers)
        assert resumed.status_code == 202
        # 同意を保存しない投入では前後の版が同じ
        assert resumed.json()["previous_config_revision"] == resumed.json()["config_revision"]
        _wait_until(lambda: all(service.models.is_ready(m) for m in ("pyannote-seg-3", "wespeaker-resnet34-lm", "large-v3")))
        service.models.shutdown()
    finally:
        engine.dispose()


# ------------------------------------------------------------ ランタイム構築・416リトライ・個別中止・字幕自動再開
@pytest.mark.parametrize("cancel", [True, False])
def test_runtime_child_reaped_with_open_pipes(monkeypatch, cancel):
    import sys

    stop = threading.Event()
    children = []
    attach = media.Job.attach

    def attached(job, child):
        attach(job, child)
        children.append(child)
        if cancel:
            stop.set()

    monkeypatch.setattr(media.Job, "attach", attached)
    try:
        with pytest.raises(DownloadCancelled if cancel else RuntimeError, match="中止要求" if cancel else "制限時間"):
            models._run_cancellable_subprocess(
                [sys._base_executable, "-I", "-c", "import time; time.sleep(10)"],
                env=dict(models.os.environ), cancel_event=stop, timeout=0.2,
            )
        assert len(children) == 1 and children[0].poll() is not None
        assert children[0].stdout.closed and children[0].stderr.closed
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(5)


def test_default_build_align_env_and_cancellable_subprocess(tmp_path, monkeypatch):
    def_dir = tmp_path / "def"
    def_dir.mkdir()
    (def_dir / "uv.lock").write_text("lock-content", encoding="utf-8")
    uv_exe = tmp_path / "uv.exe"
    uv_exe.write_bytes(b"uv")
    data_dir = tmp_path / "data"

    # uv 不在・lock 不在のエラー
    monkeypatch.setattr(models, "_resolve_uv_executable", lambda: None)
    with pytest.raises(RuntimeError, match="uv 実行ファイル"):
        models._default_build_align_env(data_dir, def_dir)
    with pytest.raises(RuntimeError, match="uv.lock"):
        models._default_build_align_env(data_dir, tmp_path / "missing", uv_bin=uv_exe)

    # 正常構築（sync → self-check）
    steps: list[tuple[int, str, str]] = []
    calls: list[list[str]] = []

    def fake_run(cmd, *, env, cancel_event, timeout):
        calls.append(cmd)
        if "sync" in cmd:
            py = speech_realign.runtime_dir(data_dir) / ".venv" / "Scripts" / "python.exe"
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_bytes(b"py")
            return ""
        return '{"torch": "2.14.1", "transformers": "5.27.0"}\n'

    real_run = models._run_cancellable_subprocess
    monkeypatch.setattr(models, "_run_cancellable_subprocess", fake_run)
    res = models._default_build_align_env(
        data_dir, def_dir, uv_bin=uv_exe, progress_cb=lambda p, c, m: steps.append((p, c, m)),
    )
    assert res["torch_version"] == "2.14.1" and res["transformers_version"] == "5.27.0"
    assert len(calls) == 2 and any(c == "verifying" for _, c, _ in steps)
    monkeypatch.setattr(models, "_run_cancellable_subprocess", real_run)

    # _run_cancellable_subprocess の正常・失敗・中止を実 Python 子プロセスで確認
    import sys

    out = real_run(
        [sys.executable, "-c", "print('ok')"], env=dict(models.os.environ), cancel_event=None, timeout=10.0,
    )
    assert out.strip() == "ok"
    with pytest.raises(RuntimeError, match="boom"):
        real_run(
            [sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(2)"],
            env=dict(models.os.environ), cancel_event=None, timeout=10.0,
        )
    cancel_ev = threading.Event()
    cancel_ev.set()
    with pytest.raises(DownloadCancelled):
        real_run(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            env=dict(models.os.environ), cancel_event=cancel_ev, timeout=10.0,
        )


def test_http_downloader_handles_416_restart_and_skips_verified_files(tmp_path, monkeypatch):
    payload = b"fresh-payload-bytes"
    meta = ALLOWED_MODELS["pyannote-seg-3"]
    monkeypatch.setitem(meta, "sha256", {"onnx/model.onnx": hashlib.sha256(payload).hexdigest()})
    monkeypatch.setitem(meta, "approx_bytes", len(payload))

    calls: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range")
        calls.append(rng)
        if rng:
            return httpx.Response(416)
        return httpx.Response(200, content=payload, headers={"content-length": str(len(payload))})

    real_client = httpx.Client
    monkeypatch.setattr(
        models.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **{k: v for k, v in kw.items() if k != "transport"}),
    )

    staging = tmp_path / "staging"
    part = staging / "onnx" / "model.onnx.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"oversized" * 10)  # 416 を誘発
    models._default_hf_download(meta["repo_id"], staging, None)
    assert calls == [f"bytes={len(b'oversized' * 10)}-", None]
    assert (staging / "onnx" / "model.onnx").read_bytes() == payload

    # 既に検証済みファイルが存在する場合は再取得しない
    calls.clear()
    models._default_hf_download(meta["repo_id"], staging, None)
    assert calls == []


def test_runtime_download_cancel_eager_and_diagnosis_reasons(tmp_path, monkeypatch):
    settings = _settings()
    monkeypatch.setattr(speech_realign, "ENV_ROOT", tmp_path / "no-legacy")

    # CPU / 古いドライバ / uv 不在の診断理由を確認
    settings["subtitles"]["speech"]["speech_device"] = "cpu"
    mgr = ModelManager(
        tmp_path / "d", settings, _Secrets(), _Events(),
        allow_download=True,
        gpu_caps_fn=lambda: gpu_idle.GpuCapabilities(True, 1, "RTX", "570.0", 570, "12.8", 12080),
        uv_bin_fn=lambda: None,
        disk_free_fn=lambda _p: 50 * 1024**3,
        metered_fn=lambda: False,
    )
    assert "CPU" in mgr.environment_diagnosis()["alignment_reason"]
    settings["subtitles"]["speech"]["speech_device"] = "cuda"
    assert "580" in mgr.environment_diagnosis()["alignment_reason"]
    mgr.gpu_caps_fn = lambda: gpu_idle.GpuCapabilities(True, 1, "RTX", "581.0", 581, "13.0", 13000)
    assert "uv" in mgr.environment_diagnosis()["alignment_reason"]
    mgr.uv_bin_fn = lambda: Path("C:/uv.exe")
    assert mgr.environment_diagnosis()["alignment_eligible"] is True

    # 不正な名前やパックは拒否
    with pytest.raises(ValueError):
        mgr.is_runtime_ready("other")
    with pytest.raises(ValueError):
        mgr.runtime_status("other")
    with pytest.raises(ValueError):
        mgr.pack_component_ids("nope")

    # request_download("align-env") の失敗・成功・ready 応答・単体キャンセル
    fail_once = {"fail": True}

    def builder(data_dir, _def_dir, *, uv_bin=None, progress_cb=None, cancel_event=None):
        if fail_once["fail"]:
            raise RuntimeError("sync failed")
        py = speech_realign.runtime_dir(data_dir) / ".venv" / "Scripts" / "python.exe"
        py.parent.mkdir(parents=True, exist_ok=True)
        py.write_bytes(b"py")
        return {"lock_sha256": speech_realign.lock_sha256() or "lock", "torch_version": "2.14.1", "transformers_version": "5.27.0"}

    mgr.runtime_builder_fn = builder
    assert mgr.request_download(ALIGN_RUNTIME)["state"] == "downloading"
    mgr._threads[ALIGN_RUNTIME].join(5)
    assert mgr.runtime_status()["state"] == "failed"

    fail_once["fail"] = False
    assert mgr.request_download(ALIGN_RUNTIME)["state"] == "downloading"
    mgr._threads[ALIGN_RUNTIME].join(5)
    assert mgr.runtime_status()["state"] == "ready"
    assert mgr.request_download(ALIGN_RUNTIME)["state"] == "ready"

    # eager 方針での自動起動と個別キャンセル
    fake_bytes = b"eager-bytes"
    fake_sha = hashlib.sha256(fake_bytes).hexdigest()
    for name in ("pyannote-seg-3", "wespeaker-resnet34-lm", "large-v3"):
        req_files = ALLOWED_MODELS[name].get("download_files") or ALLOWED_MODELS[name]["required_files"]
        monkeypatch.setitem(ALLOWED_MODELS[name], "sha256", {f: fake_sha for f in req_files})
    mgr.is_busy_fn = lambda: True  # キュー内で待機させて個別キャンセルを検証
    settings["setup"]["consent_completed"] = True
    settings["setup"]["auto_prepare_policy"] = "eager"
    settings["setup"]["enabled_packs"] = ["speech_core"]
    assert mgr.trigger_eager_on_startup() is True
    cancelled = mgr.cancel("large-v3")
    assert cancelled["cancelled"] == ["large-v3"]
    mgr.shutdown()


def test_review_r1_service_busy_fn_and_idle_wait_notifications(tmp_path, monkeypatch):
    """R1: 実 Service の is_busy_fn がアイドル時 False になり、待機中に SSE 通知を連打しないこと、手動投入が自動待機を追い越せること。"""
    root = tmp_path.resolve() / "proj_r1"
    prepare_dedicated(Path.cwd(), root, 18913)
    target = Target.resolve(root)
    _, cfg = target.load()
    data_dir, state_dir, rec_dir = target.directories(cfg)
    data_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    rec_dir.mkdir(parents=True, exist_ok=True)
    engine = open_database(data_dir / "live-recorder.sqlite3", cfg["database"]["busy_timeout_ms"])
    try:
        svc = Service(target, cfg, engine, True, rec_dir, data_dir=data_dir, state_dir=state_dir, allow_external=False)
        assert svc.models.is_busy_fn is not None
        assert svc.models.is_busy_fn() is False
        assert svc.recorder.on_activity_changed == svc.models.notify_activity_changed
        svc.recorder.active["dummy"] = object()
        assert svc.models.is_busy_fn() is True
        svc.recorder.active.pop("dummy")
        assert svc.models.is_busy_fn() is False
    finally:
        engine.dispose()

    # 待機ループで SSE 通知が連打されないこと、かつ手動投入が自動待機を追い越して実行されること
    settings = _settings()
    events = _Events()
    payload = b"manual-overtake"
    sha = hashlib.sha256(payload).hexdigest()
    for name in ("pyannote-seg-3", "wespeaker-resnet34-lm"):
        req = ALLOWED_MODELS[name]["required_files"]
        monkeypatch.setitem(ALLOWED_MODELS[name], "sha256", {f: sha for f in req})

    executed: list[str] = []

    def fake_dl(repo_id, staging, _token, progress_cb=None, cancel_event=None):
        name = next(k for k, v in ALLOWED_MODELS.items() if v["repo_id"] == repo_id)
        for rel in ALLOWED_MODELS[name]["required_files"]:
            target_file = staging / rel
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_bytes(payload)
        executed.append(name)
        return ALLOWED_MODELS[name]["pinned_revision"]

    mgr = ModelManager(
        tmp_path / "d2", settings, _Secrets(), events,
        allow_download=True,
        download_fn=fake_dl,
        is_busy_fn=lambda: True,
        disk_free_fn=lambda _p: 50 * 1024**3,
        metered_fn=lambda: False,
    )
    mgr.queue_prepare(components=["pyannote-seg-3"], automatic=True)
    time.sleep(0.25)
    before_count = len(events.calls)
    mgr.notify_activity_changed()
    time.sleep(0.15)
    assert len(events.calls) == before_count  # 待機理由が変わらない間は再通知しない

    # 自動待機中でも手動投入（automatic=False）は追い越して完了する
    mgr.queue_prepare(components=["wespeaker-resnet34-lm"], automatic=False)
    deadline = time.monotonic() + 5.0
    while not mgr.is_ready("wespeaker-resnet34-lm") and time.monotonic() < deadline:
        time.sleep(0.05)
    assert executed == ["wespeaker-resnet34-lm"]
    assert not mgr.is_ready("pyannote-seg-3")
    mgr.shutdown()


def test_n1_manual_prepare_promotes_waiting_automatic_item(tmp_path, monkeypatch):
    """N1: 録画中に自動待機している部品を手動で投入すると手動へ格上げされ、録画中でも実行される。"""
    settings = _settings()
    events = _Events()
    payload = b"manual-promote"
    sha = hashlib.sha256(payload).hexdigest()
    name = "pyannote-seg-3"
    monkeypatch.setitem(ALLOWED_MODELS[name], "sha256", {f: sha for f in ALLOWED_MODELS[name]["required_files"]})
    executed: list[str] = []

    def fake_dl(repo_id, staging, _token, progress_cb=None, cancel_event=None):
        for rel in ALLOWED_MODELS[name]["required_files"]:
            target_file = staging / rel
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_bytes(payload)
        executed.append(name)
        return ALLOWED_MODELS[name]["pinned_revision"]

    mgr = ModelManager(
        tmp_path / "d", settings, _Secrets(), events,
        allow_download=True,
        download_fn=fake_dl,
        is_busy_fn=lambda: True,  # 録画中のまま
        disk_free_fn=lambda _p: 50 * 1024**3,
        metered_fn=lambda: False,
    )
    try:
        first = mgr.queue_prepare(components=[name], automatic=True)
        assert first["queued"] == [name]
        _wait_until(lambda: mgr._jobs[name]["step"] == "録画・文字起こしを優先して待機しています")
        assert executed == []

        # 自動からの再投入は格上げしない（新規受付0件の文言）
        again = mgr.queue_prepare(components=[name], automatic=True)
        assert again["queued"] == [] and again["message"] != "準備を開始しました"

        manual = mgr.queue_prepare(components=[name], automatic=False)
        assert manual["queued"] == [name]
        assert manual["message"] == "準備を開始しました"
        _wait_until(lambda: mgr.is_ready(name))
        assert executed == [name]

        # 準備済みの再投入は ready
        assert mgr.queue_prepare(components=[name])["state"] == "ready"
    finally:
        mgr.shutdown()


def test_review_r2_r3_consent_order_revision_sync_and_exclusion(tmp_path, monkeypatch):
    """R2/R3: 容量不足時の同意非保存、setup/prepare の config_revision 返却、待機中部品への個別取得排他、非対応環境拒否。"""
    settings = _settings()
    persisted: list[dict] = []
    mgr = ModelManager(
        tmp_path / "d", settings, _Secrets(), _Events(),
        allow_download=True,
        persist_setup_fn=lambda u: persisted.append(dict(u)),
        gpu_caps_fn=lambda: gpu_idle.GpuCapabilities(False),
        disk_free_fn=lambda _p: 100 * 1024 * 1024,  # 100 MiB（不足）
        metered_fn=lambda: False,
    )
    with pytest.raises(ValueError, match="空き容量"):
        mgr.queue_prepare(packs=["speech_core"], record_consent=True)
    assert persisted == []
    assert settings["setup"]["consent_completed"] is False

    # R3: 個別 request_download も非対応 GPU と空き容量不足を拒否する
    with pytest.raises(ValueError, match="NVIDIA GPU"):
        mgr.request_download(ALIGN_MODEL)
    with pytest.raises(ValueError, match="空き容量"):
        mgr.request_download("large-v3")
    with pytest.raises(models.UnknownModelError):
        mgr.request_download("nonexistent-model")

    # R3: キュー待機中のモデルへ request_download しても二重実行されない
    mgr.disk_free_fn = lambda _p: 50 * 1024**3
    mgr.is_busy_fn = lambda: True
    payload = b"single-exec"
    sha = hashlib.sha256(payload).hexdigest()
    monkeypatch.setitem(ALLOWED_MODELS["pyannote-seg-3"], "sha256", {"onnx/model.onnx": sha})
    call_count = {"n": 0}

    def dl_once(repo_id, staging, _token, progress_cb=None, cancel_event=None):
        call_count["n"] += 1
        f = staging / "onnx" / "model.onnx"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(payload)
        return ALLOWED_MODELS["pyannote-seg-3"]["pinned_revision"]

    mgr.download_fn = dl_once
    mgr.queue_prepare(components=["pyannote-seg-3"], automatic=True)
    res = mgr.request_download("pyannote-seg-3")
    assert res["state"] == "downloading"
    mgr._threads["pyannote-seg-3"].join(5)
    mgr.is_busy_fn = lambda: False
    mgr.notify_activity_changed()
    time.sleep(0.2)
    assert mgr.is_ready("pyannote-seg-3")
    assert call_count["n"] == 1
    mgr.shutdown()


def test_review_r5_r6_align_env_secrets_and_transient_error_keeps_staging(tmp_path, monkeypatch):
    """R5: align-env 構築で LIVE_RECORDER_* 秘密環境変数を継承しない。R6: 通信例外で .part を保持し整合失敗時のみ破棄。"""
    monkeypatch.setenv("LIVE_RECORDER_TEST_SECRET", "super-secret-value")
    captured_envs: list[dict[str, str]] = []

    def fake_run(cmd, *, env, cancel_event=None, timeout=0):
        captured_envs.append(dict(env))
        if "sync" in cmd:
            py = Path(env["UV_PROJECT_ENVIRONMENT"]) / "Scripts" / "python.exe"
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_bytes(b"py")
            return ""
        return '{"torch": "2.14.1", "transformers": "5.27.0"}'

    monkeypatch.setattr(models, "_run_cancellable_subprocess", fake_run)
    uv_bin = tmp_path / "uv.exe"
    uv_bin.write_bytes(b"uv")
    def_dir = tmp_path / "def"
    def_dir.mkdir()
    (def_dir / "uv.lock").write_text("lock", encoding="utf-8")
    models._default_build_align_env(tmp_path / "data", def_dir, uv_bin=uv_bin)
    assert len(captured_envs) == 2
    assert "LIVE_RECORDER_TEST_SECRET" not in captured_envs[0]
    assert "LIVE_RECORDER_TEST_SECRET" not in captured_envs[1]
    assert any(k.upper() == "SYSTEMROOT" for k in captured_envs[1])

    # R6: 一時エラー時は固定ステージング（.part）を保持、SHA-256 整合エラー時は破棄
    settings = _settings()
    staging = tmp_path / "mdata" / "models" / ".pyannote-seg-3.downloading"

    def dl_transient(repo_id, stg, _token, progress_cb=None, cancel_event=None):
        part = stg / "onnx" / "model.onnx.part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"partial-bytes")
        raise RuntimeError("network timeout")

    mgr = ModelManager(
        tmp_path / "mdata", settings, _Secrets(), _Events(),
        allow_download=True, download_fn=dl_transient, disk_free_fn=lambda _p: 50 * 1024**3,
    )
    mgr.request_download("pyannote-seg-3")
    mgr._threads["pyannote-seg-3"].join(5)
    assert (staging / "onnx" / "model.onnx.part").is_file()

    def dl_corrupt(repo_id, stg, _token, progress_cb=None, cancel_event=None):
        f = stg / "onnx" / "model.onnx"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"wrong-content-for-sha256")
        return ALLOWED_MODELS["pyannote-seg-3"]["pinned_revision"]

    mgr.download_fn = dl_corrupt
    mgr.request_download("pyannote-seg-3")
    mgr._threads["pyannote-seg-3"].join(5)
    assert not staging.exists()
    mgr.shutdown()


@pytest.mark.parametrize(
    ("packs", "expected"),
    [
        ([], []),
        (["speech_core"], ["large-v3"]),
        (["alignment"], [ALIGN_RUNTIME, ALIGN_MODEL]),
        (["speech_core", "alignment"], ["large-v3", ALIGN_RUNTIME, ALIGN_MODEL]),
    ],
)
def test_on_demand_uses_only_consented_packs(tmp_path, monkeypatch, packs, expected):
    settings = _settings()
    settings["setup"].update(consent_completed=True, enabled_packs=packs)
    mgr = ModelManager(tmp_path, settings, _Secrets(), _Events(), allow_download=True)
    queued = []

    def queue_prepare(*, components, automatic):
        assert automatic
        queued.extend(components)
        return {"queued": components}

    monkeypatch.setattr(mgr, "is_ready", lambda _name: False)
    monkeypatch.setattr(mgr, "queue_prepare", queue_prepare)
    result = mgr.trigger_on_demand(["large-v3", ALIGN_RUNTIME, ALIGN_MODEL])
    assert result is bool(expected)
    assert queued == expected


@pytest.mark.parametrize("failure", ["mkdir", "metadata"])
def test_download_setup_failure_can_retry_and_does_not_stop_queue(tmp_path, monkeypatch, failure):
    first, second = "pyannote-seg-3", "wespeaker-resnet34-lm"
    payload = b"test-model"
    for name in (first, second):
        monkeypatch.setitem(ALLOWED_MODELS[name], "sha256", {})

    def download(repo_id, staging, _token):
        name = next(name for name in (first, second) if ALLOWED_MODELS[name]["repo_id"] == repo_id)
        for rel in ALLOWED_MODELS[name]["required_files"]:
            path = staging / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        return ALLOWED_MODELS[name]["pinned_revision"]

    mgr = ModelManager(
        tmp_path, _settings(), _Secrets(), _Events(), allow_download=True,
        download_fn=download, disk_free_fn=lambda _p: 50 * 1024**3,
    )
    staging = mgr.models_dir / f".{first}.downloading"
    mkdir = Path.mkdir
    write_json = models._write_json_atomic

    def fail_mkdir(path, *args, **kwargs):
        if path == staging:
            raise PermissionError(errno.EACCES, "staging denied")
        return mkdir(path, *args, **kwargs)

    def fail_metadata(path, data):
        if path == staging / "staging-meta.json":
            raise PermissionError(errno.EACCES, "staging denied")
        return write_json(path, data)

    try:
        with monkeypatch.context() as patch:
            if failure == "mkdir":
                patch.setattr(Path, "mkdir", fail_mkdir)
            else:
                patch.setattr(models, "_write_json_atomic", fail_metadata)
            mgr.queue_prepare(components=[first, second])
            _wait_until(lambda: mgr.is_ready(second))
            job = next(model for model in mgr.list_models() if model["name"] == first)
            assert job["state"] == "failed"
            assert "ファイルを書き込めません" in job["error"] and "staging denied" not in job["error"]
        assert mgr.queue_prepare(components=[first])["queued"] == [first]
        _wait_until(lambda: mgr.is_ready(first))
    finally:
        mgr.shutdown()
