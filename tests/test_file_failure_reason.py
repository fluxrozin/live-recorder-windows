"""ファイル操作の失敗の利用者向け文言：OSのエラー文とフルパスを画面へ出さず、詳細はログに残す。"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows import files, maintenance, media_ops, migration, models, retitle, subtitles, web
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import open_database, segments
from live_recorder_windows.files import file_failure_reason
from live_recorder_windows.media import MediaTools
from live_recorder_windows.models import ModelManager
from live_recorder_windows.reasons import capture_failure_reason, stored_reason_label
from live_recorder_windows.recorder import Active
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service
from test_subtitles_behavior import _add_comment, _seg, world  # noqa: F401


class _NoSecrets:
    def get(self, _name):
        return None


class _NoEvents:
    def notify(self, *_topics):
        pass


def _model_settings() -> dict:
    return read_toml(Path("config.toml"))[1]


def _assert_user_facing(text: str, tmp_path) -> None:
    assert text
    assert "WinError" not in text and "Errno" not in text
    assert str(tmp_path) not in text and tmp_path.name not in text and ":\\" not in text


@pytest.mark.parametrize(("exc", "expected"), [
    (ctypes.WinError(32), "使用中のアプリを閉じる"),
    (ctypes.WinError(5), "保存先の権限"),
    (ctypes.WinError(183), "同じ名前のファイル"),
    (ctypes.WinError(2), "見つかりません"),
    (ctypes.WinError(112), "空き容量"),
    (OSError(errno.ENOSPC, "No space left on device"), "空き容量"),
    (OSError(errno.EIO, "I/O error", "C:\\secret\\a.srt"), "ログを確認"),
    (ValueError("動画の所有を確認できません"), "動画の所有を確認できません"),
    (ValueError("一意に所有を照合できるファイルではありません: C:\\secret\\a.mp4"), "照合できるファイルではありません"),
    (ValueError("invalid literal for int() with base 10: 'x'"), "ログを確認"),
])
def test_reason_is_japanese_and_has_no_os_text_or_path(exc, expected, tmp_path):
    reason = file_failure_reason(exc)
    assert expected in reason
    _assert_user_facing(reason, tmp_path)
    assert "secret" not in reason


def test_reason_names_the_missing_video_and_the_missing_drive(tmp_path, monkeypatch):
    video = tmp_path / "gone.mp4"
    assert file_failure_reason(ctypes.WinError(2), video=video).startswith("動画ファイルが見つかりません")
    monkeypatch.setattr(files, "volume_mounted", lambda _path: False)
    assert file_failure_reason(ctypes.WinError(3), video=video).startswith("保存先ドライブが接続されていません")


def test_comment_srt_export_without_video_reports_the_cause_and_logs_the_detail(world, caplog):  # noqa: F811
    _add_comment(world, "c1", "本文", 5_000)
    world.video.unlink()
    with caplog.at_level("WARNING"):
        result = world.pipe.regenerate_comment_srt("seg1")
    assert result["srt_state"] == "failed"
    assert result["error"].startswith("動画ファイルが見つかりません")
    assert _seg(world).srt_error == result["error"]
    _assert_user_facing(result["error"], world.tmp)
    # 詳細（OSのエラーとパス）はログに残る
    assert "コメントSRTの出力に失敗" in caplog.text
    assert "FileNotFoundError" in caplog.text and world.video.name in caplog.text


def test_comment_srt_export_write_failure(world, monkeypatch):  # noqa: F811
    _add_comment(world, "c1", "本文", 5_000)

    def deny(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Access is denied", str(world.video))

    monkeypatch.setattr(subtitles, "_publish_or_replace", deny)
    result = world.pipe.regenerate_comment_srt("seg1")
    assert result["error"].startswith("ファイルを書き込めません")
    _assert_user_facing(result["error"], world.tmp)


@pytest.mark.parametrize(("break_it", "expected"), [
    ("video", "動画ファイルが見つかりません"),
    ("foreign", "同じ名前のファイル"),
])
def test_speech_srt_export_failure_reports_the_cause(world, caplog, break_it, expected):  # noqa: F811
    with world.engine.begin() as conn:
        conn.execute(segments.update().values(
            speech_state="completed", transcript_generation="1-1",
            transcript_json='[{"index":1,"start_ms":100,"end_ms":1100,"text":"発話"}]',
        ))
    if break_it == "video":
        world.video.unlink()
    else:
        world.video.with_name("clip_s001_speech.srt").write_bytes(b"foreign")
    with caplog.at_level("WARNING"):
        result = world.pipe.export_speech_srt("seg1")
    assert result["export_state"] == "failed" and result["error"].startswith(expected)
    _assert_user_facing(result["error"], world.tmp)
    assert "音声SRTの出力に失敗" in caplog.text and "Traceback" in caplog.text


def test_archive_delete_api_does_not_return_the_os_error(tmp_path, monkeypatch, caplog):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18122)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    for directory in (data, state, recording):
        directory.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)

    def deny(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Access is denied", str(recording / "clip.mp4"))

    monkeypatch.setattr(maintenance, "delete_archive", deny)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        client = TestClient(service.app, base_url="http://127.0.0.1:18122")
        headers = {"X-CSRF-Token": service.csrf, "Origin": "http://127.0.0.1:18122"}
        with caplog.at_level("WARNING"):
            response = client.delete(f"/api/v1/sessions/{'a' * 32}", headers=headers)
    finally:
        engine.dispose()
    assert response.status_code == 409
    assert "ファイルを削除できません" in response.text
    assert "Access is denied" not in response.text and "clip.mp4" not in response.text
    # 詳細（OSのエラー）はログに残る。アプリのログ設定は例外情報を文字列にして伏字をかける
    assert "archive delete failed" in caplog.text and "Access is denied" in caplog.text


def test_standard_ass_failure_stores_the_cause_without_the_path(world):  # noqa: F811
    _add_comment(world, "c1", "本文", 5_000)
    world.video.unlink()
    assert world.pipe.run_ass_for_segment("seg1")["ass_state"] == "failed"
    with world.engine.connect() as conn:
        stored = conn.scalar(sa.select(segments.c.ass_error).where(segments.c.id == "seg1"))
    assert stored.startswith("動画ファイルが見つかりません")
    _assert_user_facing(stored, world.tmp)

def test_blocked_speech_reason_keeps_the_environment_recovery_classification():
    """環境復旧後の自動再開は理由の文字列で判定する。日本語にしても同じ分類になる。"""
    samples = [
        "BLOCKED: faster-whisper unavailable: No module named 'faster_whisper'",
        "BLOCKED: faster-whisper unavailable: Library cublas64_12.dll is not found or cannot be loaded",
        "BLOCKED: model load failed (cuda/float16): CUDA driver version is insufficient",
        "BLOCKED: model load failed (cpu/int8): Unable to open file 'model.bin' in model 'C:\\secret\\models'",
        "BLOCKED: model load failed (cpu/int8): no kernel",
        "warning about cuda\nBLOCKED: model load failed (cpu/int8): broken",
        "BLOCKED",
        "",
    ]
    for stderr in samples:
        reason = subtitles.speech_worker_reason(stderr, 3)
        detail = subtitles._worker_detail(stderr.strip()) or "音声推論環境が利用できません"
        assert subtitles._environment_block(reason) == subtitles._environment_block(detail), (stderr, reason)
        assert "BLOCKED" not in reason and "secret" not in reason and ".dll" not in reason


@pytest.mark.parametrize(("stderr", "code", "expected"), [
    ("FAILED: transcription error: CUDA failed with error out of memory", 1, "GPU のメモリが不足"),
    ("FAILED: transcription error: std::bad_alloc", 1, "メモリが不足"),
    ("word alignment skipped: cuda\nFAILED: transcription error: C:\\secret\\a.wav is broken", 1, "終了コード 1"),
    ("", -1073740791, "終了コード -1073740791"),
])
def test_speech_worker_failure_has_a_japanese_cause(stderr, code, expected):
    reason = subtitles.speech_worker_reason(stderr, code)
    assert expected in reason
    assert "FAILED" not in reason and "secret" not in reason


@pytest.mark.parametrize(("stderr", "code", "expected"), [
    ("BLOCKED: model file missing: model.onnx", 3, "モデルのファイルが見つかりません"),
    ("BLOCKED: model SHA-256 mismatch: model.onnx", 3, "壊れています"),
    ("BLOCKED: onnxruntime unavailable: DLL load failed", 3, "部品を読み込めません"),
    ("", 3, "推論環境またはモデルが利用できません"),
    ("FAILED: extended ASS worker error: CUDA out of memory", 1, "GPU のメモリが不足"),
    ("Traceback ... KeyError: 'C:\\\\secret'", 1, "終了コード 1"),
])
def test_extended_ass_worker_reason(stderr, code, expected):
    reason = subtitles.extended_ass_worker_reason(stderr, code)
    assert expected in reason
    assert "FAILED" not in reason and "BLOCKED" not in reason and "secret" not in reason


@pytest.mark.parametrize(("exc", "expected"), [
    (RuntimeError("FFmpegを利用できません: [WinError 2] 指定されたファイルが見つかりません。: 'C:\\\\secret'"), "ログを確認"),
    (RuntimeError("Error opening input file C:\\ユーザー\\録画.mp4."), "ログを確認"),
    (subprocess.TimeoutExpired(["C:\\secret\\ffprobe.exe"], 15), "時間内に終わりませんでした"),
    (NotADirectoryError("DBのバックアップ先にはフォルダーを指定してください"), "フォルダーを指定してください"),
    (PermissionError(errno.EACCES, "Access is denied", "C:\\secret"), "ファイルを読み込めません"),
])
def test_processing_failure_reason(exc, expected, tmp_path):
    reason = subtitles._processing_failure_reason(exc, "音声認識")
    assert expected in reason
    _assert_user_facing(reason, tmp_path)
    assert "secret" not in reason and "録画.mp4" not in reason


def test_unexpected_speech_error_is_stored_in_japanese_and_logged(world, monkeypatch, caplog):  # noqa: F811
    tools = SimpleNamespace(probe_geometry=lambda *_args: (640, 360, True))
    monkeypatch.setattr(subtitles.MediaTools, "resolve", lambda _path, **kw: tools)

    def boom(*_args):
        raise KeyError("internal detail")

    world.pipe.transcribe_fn = boom
    with caplog.at_level("WARNING"):
        assert world.pipe.run_speech_for_segment("seg1")["speech_state"] == "failed"
    assert _seg(world).speech_error == "音声認識に失敗しました。詳しくはログを確認してください"
    assert "internal detail" in caplog.text


def test_unexpected_worker_stop_is_stored_in_japanese(world):  # noqa: F811
    with world.engine.begin() as conn:
        conn.execute(segments.update().values(ass_state="running"))
    world.pipe._fail_running("ass", "seg1", PermissionError(errno.EACCES, "Access is denied", str(world.video)))
    with world.engine.connect() as conn:
        stored = conn.scalar(sa.select(segments.c.ass_error).where(segments.c.id == "seg1"))
    assert stored.startswith("ファイルを処理できません")
    _assert_user_facing(stored, world.tmp)


def test_settings_path_error_and_retitle_reason_do_not_show_the_path(tmp_path, monkeypatch, caplog):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18123)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    for directory in (data, state, recording):
        directory.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    rejected = root / "other-recordings"
    real_check = web.checked_local_path

    def refuse(path):
        if path == rejected:
            raise ValueError(f"再解析ポイントを含むパスです: {path}")
        return real_check(path)

    def broken_plan(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Access is denied", str(recording / "clip.mp4"))

    monkeypatch.setattr(web, "checked_local_path", refuse)
    monkeypatch.setattr(retitle, "plan_retitle", broken_plan)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        client = TestClient(service.app, base_url="http://127.0.0.1:18123")
        headers = {"X-CSRF-Token": service.csrf, "Origin": "http://127.0.0.1:18123"}
        with caplog.at_level("WARNING"):
            response = client.put("/api/v1/settings", headers=headers, json={
                "revision": hashlib.sha256(target.config.read_bytes()).hexdigest(),
                "values": {"paths.recording_root": str(rejected)},
            })
            status = web.Web(service).retitle_status("a" * 32)
    finally:
        engine.dispose()
    assert response.status_code == 422
    assert "再解析ポイントを含むパスです" in response.text and "other-recordings" not in response.text
    assert status["allowed"] is False and status["reason"].startswith("ファイルを確認できません")
    _assert_user_facing(status["reason"], tmp_path)
    assert "settings path rejected" in caplog.text and "retitle check failed" in caplog.text


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://huggingface.co/example")
    return httpx.HTTPStatusError("boom", request=request, response=httpx.Response(status, request=request))


@pytest.mark.parametrize(("exc", "expected"), [
    (httpx.ConnectError("[Errno 11001] getaddrinfo failed"), "配布元に接続できません"),
    (ConnectionResetError(errno.ECONNRESET, "reset"), "配布元に接続できません"),
    (httpx.ReadTimeout("timed out"), "時間内に終わりませんでした"),
    (_http_error(401), "アクセストークン"),
    (_http_error(403), "アクセストークン"),
    (_http_error(404), "配布元に取得するファイルがありません"),
    (_http_error(429), "利用回数の上限"),
    (_http_error(503), "配布元でエラー"),
    (_http_error(400), "HTTP 400"),
    (OSError(errno.ENOSPC, "No space left on device"), "保存先の空き容量が足りません"),
    (RuntimeError("boom at C:/Users/someone/models"), "モデルの取得に失敗しました"),
])
def test_model_download_failure_has_a_japanese_cause_and_logs_the_detail(tmp_path, caplog, exc, expected):
    def fetch(repo, staging, token):
        raise exc

    manager = ModelManager(tmp_path, _model_settings(), _NoSecrets(), _NoEvents(), allow_download=True, download_fn=fetch)
    manager.request_download("large-v3")
    manager._threads["large-v3"].join(10)
    row = next(m for m in manager.list_models() if m["name"] == "large-v3")
    assert row["state"] == "failed" and expected in row["error"]
    _assert_user_facing(row["error"], tmp_path)
    assert type(exc).__name__ in caplog.text


@pytest.mark.parametrize(("error", "expected"), [
    (models._CommandFailed("error: Failed to download torch: No space left on device (os error 112)"), "空き容量が足りません"),
    (models._CommandFailed("error sending request for url (https://download.pytorch.org)"), "配布元に接続できません"),
    (models._CommandFailed("Caused by: Hash mismatch for torch"), "ハッシュが一致しませんでした"),
    (models._CommandFailed("failed to remove C:/x: アクセスが拒否されました。 (os error 5)"), "ファイルを書き込めません"),
    (models._CommandFailed("終了コード 2"), "時刻合わせ用ランタイムの構築に失敗しました"),
    (RuntimeError("環境構築が制限時間を超過しました"), "環境構築が制限時間を超過しました"),
])
def test_runtime_build_failure_does_not_show_the_command_output(tmp_path, caplog, error, expected):
    def build(*_args, **_kwargs):
        raise error

    manager = ModelManager(
        tmp_path, _model_settings(), _NoSecrets(), _NoEvents(), allow_download=True,
        runtime_builder_fn=build, uv_bin_fn=lambda: None,
    )
    manager._run_runtime_build(models.ALIGN_RUNTIME)
    reason = manager.runtime_status()["error"]
    assert expected in reason and "os error" not in reason and "C:/" not in reason
    assert str(error) in caplog.text


@pytest.mark.parametrize(("error", "expected"), [
    (ValueError("FFmpegとffprobeの版が一致しません"), "FFmpegとffprobeの版が一致しません"),
    (FileNotFoundError(2, "指定されたファイルが見つかりません", "C:/x/ffmpeg.exe"), "設定のFFmpegの場所を確認してください"),
])
def test_preview_reports_why_ffmpeg_is_unavailable(world, monkeypatch, caplog, error, expected):  # noqa: F811
    video = world.tmp / "clip.mp4"
    video.write_bytes(b"video")
    identity = files.file_identity(video)
    seg = SimpleNamespace(path=str(video), volume_id=str(identity[0]), file_id=str(identity[1]))

    def resolve(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(subtitles.MediaTools, "resolve", resolve)
    with pytest.raises(RuntimeError) as raised:
        world.pipe._cut_preview(seg, 0, 1000, check_only=True, log_ref="cue=0")
    message = str(raised.value)
    assert message.startswith("FFmpegを利用できません: ") and expected in message
    assert "C:/" not in message and "WinError" not in message
    assert type(error).__name__ in caplog.text


@pytest.mark.parametrize(("reason", "expected"), [
    (None, ""),
    ("http_503", "HTTP 503 エラー"),
    ("sign_rejected", "署名サービスに拒否されました"),
    ("signing_rate_limited", "signing_rate_limited"),
    (r"empty_recording_attempt:rc=1:bytes=0:Error opening C:\Users\someone\a.ts", "録画データがありません"),
    (r"finalize_failed:[WinError 5] アクセスが拒否されました。: 'C:\\x.mp4'", "録画ファイルを確定できませんでした"),
    (r"new_code:Traceback at C:\Users\someone", "new_code"),
    ("書込済み映像データがありません", "書込済み映像データがありません"),
    ("[WinError 5] アクセスが拒否されました。", "詳しくはログを確認してください"),
    ("Client error '403 Forbidden' for url", "詳しくはログを確認してください"),
])
def test_stored_reason_label_hides_exception_text(reason, expected):
    assert stored_reason_label(reason) == expected


@pytest.mark.parametrize(("exc", "expected"), [
    (httpx.ConnectError("[Errno 11001] getaddrinfo failed"), "配信サービスに接続できません"),
    (httpx.ReadTimeout("timed out"), "時間内に終わりませんでした"),
    (OSError(errno.ENOSPC, "No space left on device"), "保存先の空き容量が足りません"),
    (RuntimeError("streamlink exploded at C:/x"), "詳しくはログを確認してください"),
])
def test_capture_failure_reason(exc, expected, tmp_path):
    reason = capture_failure_reason(exc)
    assert expected in reason
    _assert_user_facing(reason, tmp_path)


def test_service_layer_message_keeps_app_japanese_and_replaces_other_text(caplog):
    with caplog.at_level("WARNING"):
        assert web._user_message(RuntimeError("音声字幕がありません")) == "音声字幕がありません"
        assert caplog.text == ""
        replaced = web._user_message(ValueError("invalid literal for int() with base 10: 'x'"))
    assert replaced.startswith("処理を完了できませんでした") and "invalid literal" in caplog.text


def test_migration_and_subtitle_hold_causes_do_not_show_exception_text(tmp_path):
    reason = migration._migration_reason(PermissionError(errno.EACCES, "Access is denied", str(tmp_path / "a.mp4")))
    assert "移動できません" in reason
    _assert_user_facing(reason, tmp_path)
    assert media_ops._hold_cause(ValueError("unexpected value")) == "記録の状態を確認できません"
    assert media_ops._hold_cause(ValueError(f"名前が一致しません: {tmp_path}")) == "名前が一致しません"


def test_probe_and_capture_failures_reach_the_screen_in_japanese(tmp_path, monkeypatch, caplog):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18124)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    for directory in (data, state, recording):
        directory.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)

    def no_tools(*_args, **_kwargs):
        raise FileNotFoundError(2, "指定されたファイルが見つかりません", str(root / "ffmpeg.exe"))

    monkeypatch.setattr(MediaTools, "resolve", no_tools)
    try:
        with caplog.at_level("WARNING"):
            service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
            assert "設定のFFmpegの場所" in service.tools_error
            _assert_user_facing(service.tools_error, tmp_path)

            diagnosis, _ = maintenance.diagnose(target)
            warning = next(w for w in diagnosis["warnings"] if w["code"] == "MEDIA_TOOLS_UNAVAILABLE")
            assert "設定のFFmpegの場所" in warning["message"]
            assert diagnosis["components"]["media_tools"]["reason"] == warning["message"]

            def refused(*_args):
                raise httpx.ConnectError("[WinError 10061] refused")

            service.monitor.probe_fn = refused
            probe = service.monitor.check_streamer(
                {"id": 1, "platform": "tiktok", "normalized_id": "account_a", "monitoring_enabled": True},
            )
            assert probe.reason.startswith("配信サービスに接続できません")

            def broken(_item, _url):
                raise RuntimeError(f"ffmpeg failed: {root / 'raw.ts'}: Invalid data")

            item = Active("s1", "tiktok", "account_a", "auto", datetime.now(UTC), threading.Event())
            service.recorder._guard(item, broken, "https://example.invalid/")
        failure = service.recorder.failures[0]
        assert failure["reason"] == "詳しくはログを確認してください"
        assert "Invalid data" in caplog.text and "WinError 10061" in caplog.text
    finally:
        engine.dispose()
