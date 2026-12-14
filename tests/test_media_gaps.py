"""確定MP4内の前方PTS飛び（媒体の欠落）の記録と、録画中の streamlink 警告の保持。"""

from __future__ import annotations

import logging
import subprocess
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import sqlalchemy as sa
from starlette.testclient import TestClient

from live_recorder_windows import capture
from live_recorder_windows.comment_srt import (
    MediaGap,
    TimelineShift,
    media_gap_reason,
    parse_media_gap_reason,
)
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, collection_gaps, open_database, segments, sessions
from live_recorder_windows.extended_ass_render import ExtendedAssMeta, render_extended_ass
from live_recorder_windows.files import file_identity
from live_recorder_windows.logs import _read_ledger_rows
from live_recorder_windows.media import (
    FinalizationBudget,
    MediaTools,
    _child_warnings,
    _detect_media_gaps,
    _summarize_stderr,
    capture_stream,
)
from live_recorder_windows.retry_budget import record_gap
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service

SESSION_ID = "a" * 32
SEGMENT_ID = "b" * 32


def _packets(*spans: tuple[float, float], step: float = 0.023) -> list[tuple[float, int | None]]:
    packets: list[tuple[float, int | None]] = []
    for start, end in spans:
        packets += [(start + index * step, None) for index in range(round((end - start) / step))]
    return packets


def test_detect_media_gaps_reports_forward_jumps_above_threshold():
    packets = _packets((0.0, 10.0), (18.6, 30.0), (30.9, 40.0), (41.5, 50.0))
    gaps = _detect_media_gaps(packets, duration_ms=50_000)
    # 8.6秒と1.5秒の欠落は記録し、0.9秒（通常間隔＋1秒未満）は記録しない
    assert len(gaps) == 2
    assert abs(gaps[0].start_ms - 10_000) <= 30 and abs(gaps[0].end_ms - 18_600) <= 30
    assert abs(gaps[1].start_ms - 40_000) <= 30 and abs(gaps[1].end_ms - 41_500) <= 30


def test_detect_media_gaps_ignores_reordering_and_keeps_playback_positions():
    # 冒頭の切り落としで残る負のPTSがあっても、位置は再生位置のままにする
    trimmed = _packets((-2.0, 10.0), (15.0, 20.0))
    (gap,) = _detect_media_gaps(trimmed, duration_ms=20_000)
    assert abs(gap.start_ms - 10_000) <= 30 and abs(gap.end_ms - 15_000) <= 30
    # Bフレーム相当の表示順入れ替わりと、0でない開始時刻
    frames = [5.0 + index / 30 for index in range(300)]
    for index in range(0, 297, 3):
        frames[index], frames[index + 2] = frames[index + 2], frames[index]
    assert _detect_media_gaps([(pts, None) for pts in frames], duration_ms=10_000) == []
    assert _detect_media_gaps([], duration_ms=10_000) == []
    assert _detect_media_gaps([(1.0, None)], duration_ms=10_000) == []
    # 元から間隔の長い映像は、通常間隔に対して判定する
    slow = [(index * 2.0, None) for index in range(10)]
    assert _detect_media_gaps(slow, duration_ms=20_000) == []


def test_media_gap_reason_round_trip():
    reason = media_gap_reason(2, MediaGap(1_099_321, 1_107_911))
    assert reason == "media_gap:segment_no=2:media_ms=1099321-1107911"
    assert parse_media_gap_reason(reason) == (2, MediaGap(1_099_321, 1_107_911))
    assert parse_media_gap_reason("recording_reconnect") is None
    assert parse_media_gap_reason(None) is None


def _seed(engine, folder: Path, *, state: str = "pending") -> Path:
    now = datetime(2026, 12, 14, 2, 17, 5, tzinfo=UTC).isoformat()
    raw = folder / f".{SEGMENT_ID}.recording.part"
    with engine.begin() as connection:
        broadcast_id = int(connection.execute(broadcasts.insert().values(
            platform="tiktok", external_id="live-1", account="demo", title="live",
        )).inserted_primary_key[0])
        connection.execute(sessions.insert().values(
            id=SESSION_ID, broadcast_id=broadcast_id, started_at=now, ended_at=now, recording_state="active",
            comment_state="complete", mode="instant", naming_directory=str(folder), naming_stem="stem",
        ))
        connection.execute(segments.insert().values(
            id=SEGMENT_ID, session_id=SESSION_ID, state=state, segment_no=1, temporary_path=str(raw),
            wall_started_at=now, raw_retained=False,
        ))
    return raw


def test_finalize_records_media_gap_with_wall_clock_after_timeline_shifts(tmp_path):
    engine = open_database(tmp_path / "gap.sqlite3", 5000)
    try:
        raw = _seed(engine, tmp_path)
        raw.write_bytes(b"rawdata")
        candidate = tmp_path / f".{SEGMENT_ID}.remux.part"

        class _Tools:
            def remux(self, *_a, **_k):
                candidate.write_bytes(b"mp4")
                return 60_000

            def analyse_timeline(self, *_a, gaps_out=None, **_k):
                gaps_out.append(MediaGap(20_000, 28_600))
                return [TimelineShift(media_ms=10_000, wall_gap_ms=3_000, kind="pts_compressed")], 0

        first = datetime(2026, 12, 14, 2, 17, 5, tzinfo=UTC)
        capture.finalize_segment_media(
            engine, read_toml(Path("config.toml"))[1], SEGMENT_ID, tmp_path, raw, candidate, "stem_seg001.mp4",
            first.timestamp(), first.timestamp() + 70, _Tools(), "fixture", first.isoformat(),
            expected_raw_id=file_identity(raw),
        )
        with engine.connect() as connection:
            gap = connection.execute(sa.select(collection_gaps)).one()
        assert (gap.session_id, gap.job_kind, gap.gap_kind) == (SESSION_ID, "recording", "confirmed")
        assert gap.reason == "media_gap:segment_no=1:media_ms=20000-28600"
        # 媒体20秒は、手前で詰まった3秒を足した壁時計23秒
        assert gap.started_at == (first + timedelta(seconds=23)).isoformat()
        assert gap.ended_at == (first + timedelta(seconds=31.6)).isoformat()
    finally:
        engine.dispose()


def test_media_gap_is_shown_on_recording_pages_and_failure_list(tmp_path):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18931)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    for folder in (data, state, recording):
        folder.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        _seed(engine, recording, state="valid")
        video = recording / "stem_seg001.mp4"
        video.write_bytes(b"video")
        volume, file_id = file_identity(video)
        with engine.begin() as connection:
            connection.execute(segments.update().where(segments.c.id == SEGMENT_ID).values(
                path=str(video), volume_id=str(volume), file_id=str(file_id), duration_ms=1_200_000,
                started_at="2026-12-14T02:17:05+00:00", sync_method="first_write_observed", size_bytes=5,
            ))
        record_gap(
            engine, session_id=SESSION_ID, job_kind="recording", gap_kind="confirmed",
            reason=media_gap_reason(1, MediaGap(1_099_300, 1_107_900)),
            started_at="2026-12-14T02:35:24+00:00", ended_at="2026-12-14T02:35:33+00:00",
        )
        client = TestClient(service.app, base_url="http://127.0.0.1:18931")
        detail = client.get(f"/recordings/{SESSION_ID}").text
        assert "録画ファイル内の欠落" in detail and "区間1の" in detail and "18:19" in detail
        assert "欠損 1" in client.get("/recordings").text
        viewer = client.get(f"/recordings/{SESSION_ID}/timeline?seg={SEGMENT_ID}").text
        assert "映像・音声が欠けた区間があります" in viewer and "18:19" in viewer

        rows = _read_ledger_rows(data / "live-recorder.sqlite3")
        assert any("media_gap:segment_no=1" in row["message"] for row in rows)
    finally:
        engine.dispose()


def _header(gaps: list[dict]) -> str:
    meta = ExtendedAssMeta(
        session_id=SESSION_ID, segment_id=SEGMENT_ID, segment_no=1, duration_ms=10_000,
        started_at="2026-12-14T02:17:05+00:00", sync_method="first_write_observed", speech_generation="1-2",
        speech_from_last_good=False, samples=[], srt_state="valid", sync_offset_ms=0, timeline_shift_enabled=True,
        timeline_shifts=[], media_write_delta_ms=0, received_fallback_count=0, outside_comment_count=0,
        gap_excluded_comment_count=0, collection_gaps=gaps, result_kind="completed", partial_reasons=[],
        sample_quality_issues=[], models_used={}, speech_language="ja", speech_device="cpu",
    )
    ass_settings = {
        "speech_font_size": 48, "comment_font_size": 36, "outline_width": 2,
        "shadow_width": 1, "font_name": "Noto Sans JP",
    }
    return render_extended_ass(
        meta=meta, speech_events=[], note_events=[], comment_events=[], width=1920, height=1080,
        ass_settings=ass_settings,
    ).decode("utf-8-sig")


def test_extended_ass_header_lists_media_gap():
    text = _header([{
        "job_kind": "recording", "gap_kind": "confirmed", "started_at": "2026-12-14T02:35:24+00:00",
        "ended_at": "2026-12-14T02:35:33+00:00", "reason": "media_gap:segment_no=1:media_ms=1099300-1107900",
    }])
    assert "; collection_gaps=none" not in text
    assert "reason=media_gap:segment_no=1:media_ms=1099300-1107900" in text
    assert "; media_gap は録画ファイル内で映像・音声が欠けた区間" in text
    assert "; media_gap は" not in _header([])


def test_child_warnings_are_redacted_and_bounded():
    stamp = "2026-12-14T02:35:24+0900"
    with tempfile.TemporaryFile() as handle:
        handle.write(f"{stamp} [stream.hls][info] Resuming stream output\n".encode())
        handle.write(
            f"{stamp} [stream.hls][error] Failed to fetch segment 7: Unable to open URL: "
            "https://cdn.example/a.ts?sign=SECRET1 (HTTPSConnectionPool(host='cdn.example', port=443): "
            "Max retries exceeded with url: /private/a.ts?sign=SECRET2&expire=9)\n".encode()
        )
        handle.write(f"{stamp} [stream.hls][warning] Reloading failed: token=SECRET3 ?auth_key=SECRET4\n".encode())
        handle.write(b"Traceback (most recent call last):\n")
        for index in range(100):
            handle.write(f"{stamp} [stream.hls][warning] Encountered a stream discontinuity {index}\n".encode())
        warnings, omitted = _child_warnings(handle)
    assert len(warnings) == 40 and omitted == 62
    assert warnings[0]["at"] == stamp and warnings[0]["source"] == "stream.hls"
    assert warnings[0]["message"].startswith("Failed to fetch segment 7")
    assert warnings[-1]["message"].endswith("discontinuity 99")
    text = " ".join(item["message"] for item in warnings)
    assert "SECRET" not in text and "https://" not in text and "/private/" not in text


def test_stderr_summary_is_unchanged_by_child_timestamps():
    assert _summarize_stderr(b"2026-12-14T02:35:24+0900 [cli][error] Unable to open URL") == (
        "streamlink_open_failed: [cli][error] Unable to open URL"
    )


def test_log_stream_warnings_names_session_and_segment(caplog):
    diag = {
        "warnings": [{"at": "2026-12-14T02:35:24+0900", "source": "stream.hls", "message": "Reloading failed: x"}],
        "warnings_omitted": 3,
    }
    with caplog.at_level(logging.WARNING, logger="live_recorder_windows"):
        capture._log_stream_warnings(diag, SESSION_ID, SEGMENT_ID)
        capture._log_stream_warnings({}, SESSION_ID, SEGMENT_ID)
    assert len(caplog.records) == 2
    assert f"session={SESSION_ID} segment={SEGMENT_ID} at=2026-12-14T02:35:24+0900" in caplog.records[0].getMessage()
    assert "count=3" in caplog.records[1].getMessage()


def test_missing_hls_segment_is_logged_and_recorded_as_media_gap(tmp_path, local_file_server):
    tools = MediaTools.resolve()
    files = tmp_path / "hls"
    files.mkdir()
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=25",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "8",
        "-c:v", "libx264", "-g", "50", "-c:a", "aac", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
        "-hls_segment_filename", str(files / "part%d.ts"), str(files / "index.m3u8"),
    ], check=True, timeout=30)
    (files / "part2.ts").unlink()
    server = local_file_server(files)
    raw, mp4 = tmp_path / "raw.part", tmp_path / "out.mp4"
    diag: dict = {}
    first, _ = capture_stream(
        f"hls://http://127.0.0.1:{server.port}/index.m3u8", "best", raw,
        {"startup_timeout_seconds": 20, "stall_timeout_seconds": 10}, time.monotonic() + 40, threading.Event(),
        None, lambda _size: None, diagnostics_out=diag,
    )
    assert first is not None
    failed = [item for item in diag["warnings"] if item["message"].startswith("Failed to fetch segment 2")]
    assert failed and datetime.fromisoformat(failed[0]["at"]).tzinfo is not None
    assert "http" not in failed[0]["message"]

    budget = FinalizationBudget(time.monotonic() + 30)
    duration_ms = tools.remux(raw, mp4, budget, "warning")
    gaps: list[MediaGap] = []
    tools.analyse_timeline(raw, mp4, budget, duration_ms=duration_ms, gaps_out=gaps)
    assert len(gaps) == 1
    assert abs((gaps[0].end_ms - gaps[0].start_ms) - 2_000) <= 100
    assert abs(gaps[0].start_ms - 4_000) <= 200
