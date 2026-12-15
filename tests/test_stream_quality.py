"""片側の長時間停止からの復旧と、再取得した候補内だけでの画質切替。"""

import io
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy as sa

from live_recorder_windows import capture, streamlink_child
from live_recorder_windows.capture import Broadcast, run_capture
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import collection_gaps, open_database, retry_budgets
from live_recorder_windows.files import file_identity
from live_recorder_windows.media import TWITCASTING_QUALITY, _child_warnings, _summarize_stderr
from live_recorder_windows.stream_quality import StreamRecovery, reconnect_label, select_stream
from live_recorder_windows.tiktok import TIKTOK_QUALITY


def test_best_alias_is_resolved_again_after_each_fresh_identity_check(monkeypatch):
    outputs = io.BytesIO()
    diagnostics = io.StringIO()
    monkeypatch.setattr(streamlink_child, "_configure_logging", lambda level: None)
    monkeypatch.setattr(streamlink_child.sys, "stdout", SimpleNamespace(buffer=outputs))
    monkeypatch.setattr(streamlink_child.sys, "stderr", diagnostics)
    opened = []

    class Stream:
        def __init__(self, name):
            self.name = name

        def open(self):
            opened.append(self.name)
            return io.BytesIO(b"video")

    class Plugin:
        __module__ = "streamlink.plugins.tiktok"
        id = "123"
        calls = 0

        def __init__(self, *_):
            pass

        def streams(self):
            Plugin.calls += 1
            hd = Stream(f"hd-{Plugin.calls}")
            top = Stream(f"origin-{Plugin.calls}")
            return {"best": hd if Plugin.calls == 1 else top, "h265_hd": hd, "h265_origin": top,
                    "h264_hd": Stream(f"avc-{Plugin.calls}"), "h264_ao": Stream("audio")}

    live = "https://www.tiktok.com/@alice/live"
    recovery = StreamRecovery("best")
    with patch.object(streamlink_child.Streamlink, "resolve_url", return_value=("tiktok", Plugin, live)):
        for i in range(3):
            diagnostics.seek(0)
            diagnostics.truncate()
            streamlink_child.copy_tiktok(live, recovery.candidates(), 5, "123")
            diag = {}
            raw = diagnostics.getvalue().encode()
            assert _child_warnings(io.BytesIO(raw), diag) == ([], 0)
            assert not _summarize_stderr(raw)
            recovery.observe(diag["selected_quality"], "video" if i < 2 else None)
        Plugin.id = "456"
        with pytest.raises(ValueError, match="identity"):
            streamlink_child.copy_tiktok(live, recovery.candidates(), 5, "123")
    assert opened == ["hd-1", "hd-2", "avc-3"]
    assert outputs.getvalue() == b"video" * 3
    assert recovery.candidates() == "best"


@pytest.mark.parametrize("setting", ["medium", "high"])
def test_quality_limit_applies_to_best_alias_and_previous_selection(setting):
    origin = object()
    available = {"best": origin, "h265_origin": origin}
    recovery = StreamRecovery(TIKTOK_QUALITY[setting])
    assert select_stream(available, recovery.candidates()) == (None, None)
    for _ in range(2):
        recovery.observe("h265_origin", "video")
        assert select_stream(available, recovery.candidates()) == (None, None)
    available["h264_ld"] = object()
    assert select_stream(available, recovery.candidates())[1] == "h264_ld"
    available["h265_hd"] = object()
    assert select_stream(available, recovery.candidates())[1] == ("h265_hd" if setting == "high" else "h264_ld")
    assert select_stream(available, "best") == (origin, "h265_origin")


def test_fallback_respects_settings_and_stops_on_exhaustion():
    recovery = StreamRecovery(TIKTOK_QUALITY["medium"])
    available = {"h264_hd": object(), "h265_sd": object(), "h264_ld": object()}
    for _ in range(2):
        recovery.observe("h265_sd", "audio")
    assert "h264_hd" not in recovery.candidates()
    assert select_stream(available, recovery.candidates())[1] == "h264_ld"
    del available["h264_ld"]
    assert select_stream(available, recovery.candidates())[1] == "h265_sd"
    recovery.observe("h265_sd", "video")
    assert recovery.candidates().startswith("h265_sd,")
    assert not recovery.failed
    recovery.observe(None, "video")
    assert recovery.candidates() == TIKTOK_QUALITY["medium"]
    hls = StreamRecovery(TWITCASTING_QUALITY["medium"])
    for _ in range(2):
        hls.observe("hls_medium", "audio")
    assert hls.candidates() == "hls_low,hls_medium"


def test_never_select_audio_only_or_record_arbitrary_stream_metadata():
    audio = object()
    assert select_stream({"h264_ao": audio, "best": audio}, "best") == (None, None)
    diag = {}
    _child_warnings(io.BytesIO(b"LR_SELECTED_QUALITY=https://example.invalid/?secret=token\n"), diag)
    assert not diag
    assert reconnect_label("recording_reconnect") == "録画の再接続"
    assert reconnect_label("recording_reconnect:mp4:av:1280x720:640x360") == (
        "再接続後のMP4で映像・音声を確認（解像度 1280×720 → 640×360）"
    )
    assert reconnect_label("recording_reconnect:mp4:av:secret:640x360") == "録画の再接続"
    assert "secret" not in reconnect_label("recording_reconnect:video:secret:h265_sd:resumed")
    assert "未確認" in reconnect_label("recording_reconnect:video:-:-:unconfirmed")


def test_two_stalls_then_alternate_quality_uses_two_reservations(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO", logger="live_recorder_windows")
    _, settings = read_toml(Path("config.toml"))
    settings["recording"]["streamlink"]["retry_initial_delay_seconds"] = 0.01
    settings["recording"]["reconnect_max_attempts"] = 2
    engine = open_database(tmp_path / "test.sqlite3", 5000)
    root = tmp_path / "recordings"
    root.mkdir()
    calls = []
    decisions = iter([True, True, False])

    def record_local(_url, quality, raw, *args, diagnostics_out, on_raw_ready, **kwargs):
        calls.append(quality.split(",")[0])
        raw.write_bytes(b"video")
        on_raw_ready(file_identity(raw))
        third = len(calls) == 3
        diagnostics_out.update(selected_quality="h264_hd" if third else "h265_hd",
                               timed_out=None if third else "video_stall_timeout", av_progress=True)
        first = 1700000000 + len(calls) * 70
        return first, first + 64

    monkeypatch.setattr(capture, "capture_stream", record_local)
    monkeypatch.setattr(capture, "finalize_segment_media", lambda *args, **kwargs: args[4])
    try:
        sid, _ = run_capture(
            engine, settings, root, Broadcast("tiktok", "loop_user", "777", "test"),
            "https://www.tiktok.com/@loop_user/live", "best", 10, lambda *_: "complete", threading.Event(),
            recheck_live=lambda: next(decisions), mode="instant",
        )
        with engine.connect() as conn:
            reasons = conn.scalars(sa.select(collection_gaps.c.reason).where(
                collection_gaps.c.session_id == sid,
            ).order_by(collection_gaps.c.id)).all()
            assert conn.scalar(sa.select(retry_budgets.c.consumed)) == 2
        assert calls == ["best", "h265_hd", "h264_hd"]
        assert reasons == ["recording_reconnect:video:h265_hd:h265_hd:video",
                           "recording_reconnect:video:h265_hd:h264_hd:resumed"]
        assert "再び停止" in reconnect_label(reasons[0])
        assert "受信再開を確認" in reconnect_label(reasons[1])
        assert "write_gap_ms=6000" in caplog.text and "pause_ms=" in caplog.text
    finally:
        engine.dispose()
