"""確定MP4内の前方PTS飛び（媒体の欠落）の記録と、録画中の streamlink 警告の保持。"""

from __future__ import annotations

import logging
import re
import subprocess
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from starlette.testclient import TestClient

from live_recorder_windows import capture
from live_recorder_windows.comment_srt import (
    MediaGap,
    TimelineShift,
    group_media_gaps,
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
    _av_media_gaps,
    _child_warnings,
    _detect_media_gaps,
    _merge_media_gaps,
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


def test_one_second_gap_at_ffprobe_precision():
    # 15fpsで15フレーム欠落。ffprobeの小数6桁では通常間隔と欠落両端の丸め方向が異なる。
    for missing, expected in [(15, [MediaGap(1133, 2133, "video")]), (14, [])]:
        packets = [(round(i / 15, 6), None) for i in range(60) if not 17 <= i < 17 + missing]
        assert _detect_media_gaps(packets, duration_ms=4000, track="video") == expected
    near = [(pts, None) for pts in (0, 0.1, 0.2, 1.299998, 1.399998, 1.499998)]
    assert _detect_media_gaps(near, duration_ms=1500) == []


@pytest.mark.parametrize("track", ["video", "audio"])
def test_gap_rounding_phase(track):
    pts = [0.033833, 1.100500, 1.167167, 1.233833, 1.300500, 1.367167]
    for shift in (0, 0.001, 0.025, 0.2, 1.5):
        packets = [(stamp + shift, None) for stamp in pts]
        gap, = _detect_media_gaps(packets, duration_ms=4000, track=track)
        assert gap.end_ms - gap.start_ms == 1000 and gap.track == track
        assert not _detect_media_gaps(packets, duration_ms=1100 + round(shift * 1000), track=track)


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


def test_media_gaps_split_overlaps_without_counting_the_same_time_twice():
    video = [MediaGap(1000, 5000, "video"), MediaGap(6000, 8000, "video")]
    audio = [MediaGap(3000, 7000, "audio")]
    assert _merge_media_gaps(video, audio) == [
        MediaGap(1000, 3000, "video"), MediaGap(3000, 5000, "both"), MediaGap(5000, 6000, "audio"),
        MediaGap(6000, 7000, "both"), MediaGap(7000, 8000, "video"),
    ]
    assert _merge_media_gaps(video, []) == video
    assert _merge_media_gaps([], audio) == audio
    assert _merge_media_gaps(video[:1], [MediaGap(1050, 4930, "audio")]) == [MediaGap(1000, 5000, "both")]
    assert _merge_media_gaps(video[:1], [MediaGap(5000, 7000, "audio")]) == video[:1] + [MediaGap(5000, 7000, "audio")]


def test_video_without_audio_detects_one_second_gap_and_ignores_trimmed_packets(tmp_path):
    tools = MediaTools.resolve()
    raw, mp4 = tmp_path / "source.mkv", tmp_path / "out.mp4"
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=25:d=5",
        "-vf", "select='not(between(t,2,2.99))'", "-fps_mode", "vfr", "-c:v", "libx264", str(raw),
    ], check=True, timeout=30)
    budget = FinalizationBudget(time.monotonic() + 30)
    duration = tools.remux(raw, mp4, budget, "warning")
    gaps = []
    shifts, _ = tools.analyse_timeline(raw, mp4, budget, duration_ms=duration, gaps_out=gaps)
    assert not shifts and gaps == [MediaGap(2000, 3000, "video")]
    trimmed = _packets((-4.0, -2.0), (0.1, 3.0))
    assert not _detect_media_gaps(trimmed, duration_ms=3000)


def test_media_gap_reason_round_trip():
    reason = media_gap_reason(2, MediaGap(1_099_321, 1_107_911))
    assert reason == "media_gap:segment_no=2:media_ms=1099321-1107911"
    assert parse_media_gap_reason(reason) == (2, MediaGap(1_099_321, 1_107_911))
    assert parse_media_gap_reason("recording_reconnect") is None
    assert parse_media_gap_reason(None) is None
    for track in ("video", "audio", "both"):
        gap = MediaGap(1200, 3600, track)
        encoded = media_gap_reason(3, gap)
        assert encoded.endswith(f":track={track}")
        assert parse_media_gap_reason(encoded) == (3, gap)
    assert parse_media_gap_reason(reason + ":track=other") is None
    for item in (MediaGap(0, 1500, "audio", "head"), MediaGap(3200, 7600, "video", "tail", True)):
        assert parse_media_gap_reason(media_gap_reason(2, item)) == (2, item)
    assert parse_media_gap_reason(reason + ":track=audio:audio=small") is None


def test_av_edges_clip_to_available_media_and_split_an_internal_audio_gap():
    video = [t for t, _ in _packets((1, 8), step=0.04)] + [7.96] * 3
    audio = _packets((2, 35), (38, 40), step=0.02)
    sizes = bytearray(240 if stamp < 8 else 23 for stamp, _ in audio)
    gaps = _av_media_gaps(video, audio, sizes, 39_600)
    assert gaps == [
        MediaGap(1000, 2000, "audio", "head"),
        MediaGap(8000, 35000, "video", "tail", True),
        MediaGap(35000, 38000, "both", "tail"),
        MediaGap(38000, 39600, "video", "tail", True),
    ]
    assert sum(g.end_ms - g.start_ms for g in gaps[1:]) == 31_600
    assert _av_media_gaps(video, [], bytearray(), 40000) == []
    assert _av_media_gaps([], audio, sizes, 40000) == [MediaGap(35000, 38000, "audio")]


@pytest.mark.parametrize("missing", ["audio", "video"])
def test_av_edge_rounding_at_one_second(missing):
    # 48kHz の AAC 150パケットと、先頭・末尾が各1秒短い15fpsの映像。
    long = [round(0.000501 + i * 1024 / 48000, 6) for i in range(150)]
    short = [round(1.000500 + i / 15, 6) for i in range(18)]
    video, audio = (short, long) if missing == "video" else (long, short)
    for duration, edges in [(4000, ["head", "tail"]), (3200, ["head"])]:
        gaps = _av_media_gaps(video, [(s, None) for s in audio], bytearray(), duration)
        assert [gap.edge for gap in gaps] == edges
        assert all(gap.track == missing and gap.end_ms - gap.start_ms == 1000 for gap in gaps)


def test_av_edges_ignore_shared_padding_small_differences_and_trim():
    video = [t for t, _ in _packets((2, 10), step=0.04)]
    for start, end in [(2, 10), (1.1, 9.1), (2.9, 10.9), (2, 10.99)]:
        audio = _packets((start, end), step=0.01)
        assert not _av_media_gaps(video, audio, bytearray(len(audio)), 15000)
    audio = _packets((-2, 8), step=0.02)
    assert _av_media_gaps(video, audio, bytearray(len(audio)), 15000) == [
        MediaGap(0, 2000, "video", "head"), MediaGap(8000, 10000, "audio", "tail"),
    ]


def test_small_audio_during_video_gap_needs_sustained_change_and_never_confirms_audio_loss():
    video = [t for t, _ in _packets((0, 2), (4, 6), step=0.04)]
    audio = _packets((0, 6), step=0.02)
    normal = bytearray([255] * len(audio))
    small = bytearray([23] * len(audio))
    for sizes in (normal, small, bytearray(len(audio)), normal[:100] + small[100:160] + normal[160:]):
        assert _av_media_gaps(video, audio, sizes, 6000) == [MediaGap(2000, 4000, "video")]
    sizes = normal[:100] + bytearray([32, 28, 23, 240, 23] * 20) + normal[200:]
    assert _av_media_gaps(video, audio, sizes, 6000) == [MediaGap(2000, 4000, "video", audio_suspect=True)]


def test_grouped_gaps_keep_exact_totals_and_do_not_cross_segments_or_tracks():
    spans = [(0, 1919), (4001, 5562), (7521, 9441), (10280, 11361), (11681, 13279),
             (15521, 16880), (18881, 20242)]
    rows = [dict(MediaGap(a, b, "video").as_dict(), segment_no=1) for a, b in spans]
    rows.extend(dict(MediaGap(a, a + 1000, track).as_dict(), segment_no=part)
                for a, track, part in [(23243, "video", 1), (24300, "both", 1), (25400, "both", 2)])
    grouped = group_media_gaps(rows[::-1])
    assert [g["count"] for g in grouped] == [7, 1, 1, 1]
    assert (grouped[0]["end_ms"], grouped[0]["duration_ms"]) == (20242, 10799)
    assert rows[0]["end_ms"] == 1919


def test_mp4_video_edges_and_audio_size_change_during_video_stop(tmp_path):
    tools = MediaTools.resolve()
    raw, mp4 = tmp_path / "source.mkv", tmp_path / "out.mp4"
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=25:d=12",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=12",
        "-vf", "select='between(t,1.5,3.99)+between(t,7,9.99)'", "-fps_mode", "vfr",
        "-af", "volume=0:enable='between(t,4,7)'", "-c:v", "libx264", "-c:a", "aac", str(raw),
    ], check=True, timeout=30)
    budget = FinalizationBudget(time.monotonic() + 30)
    duration = tools.remux(raw, mp4, budget, "warning")
    gaps = []
    shifts, _ = tools.analyse_timeline(raw, mp4, budget, duration_ms=duration, gaps_out=gaps)
    assert not shifts
    assert [(g.track, g.edge, g.audio_suspect) for g in gaps] == [
        ("video", "head", False), ("video", None, True), ("video", "tail", False),
    ]
    for gap, (start, end) in zip(gaps, [(0, 1500), (4000, 7000), (10000, 12000)], strict=True):
        assert abs(gap.start_ms - start) < 100 and abs(gap.end_ms - end) < 100


def test_mp4_distinguishes_missing_video_audio_and_both_without_shifting_subtitles(tmp_path, monkeypatch):
    tools = MediaTools.resolve()
    raw, mp4 = tmp_path / "source.mkv", tmp_path / "out.mp4"
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=25:d=14",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=14",
        "-vf", "select='not(between(t,2,3.99)+between(t,10,11.99))'", "-fps_mode", "vfr",
        "-af", "aselect='not(between(t,6,7.99)+between(t,10,11.99))'",
        "-c:v", "libx264", "-c:a", "aac", str(raw),
    ], check=True, timeout=30)
    budget = FinalizationBudget(time.monotonic() + 30)
    duration_ms = tools.remux(raw, mp4, budget, "warning")
    scans = []
    run = FinalizationBudget.run

    def counted(self, command):
        entries = command[command.index("-show_entries") + 1]
        scans.append((entries.partition("=")[0], command[-1]))
        return run(self, command)

    monkeypatch.setattr(FinalizationBudget, "run", counted)
    gaps = []
    shifts, _ = tools.analyse_timeline(raw, mp4, budget, duration_ms=duration_ms, gaps_out=gaps)
    # 寸法・音声有無の取得も停止管理下。全パケットの走査は各ファイル1回だけ。
    assert scans == [("stream", str(mp4)), ("packet", str(raw)), ("packet", str(mp4))]
    assert not shifts
    assert [gap.track for gap in gaps] == ["video", "audio", "both"]
    for gap, start in zip(gaps, (2000, 6000, 10000), strict=True):
        assert abs(gap.start_ms - start) < 100
        assert abs(gap.end_ms - start - 2000) < 100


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

            def probe(self, *_a, **_k):
                return "h264", "mp4", 60_000

            def analyse_timeline(self, *_a, gaps_out=None, **_k):
                gaps_out.append(MediaGap(20_000, 28_600, "video"))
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
        assert gap.reason == "media_gap:segment_no=1:media_ms=20000-28600:track=video"
        # 媒体20秒は、手前で詰まった3秒を足した壁時計23秒
        assert gap.started_at == (first + timedelta(seconds=23)).isoformat()
        assert gap.ended_at == (first + timedelta(seconds=31.6)).isoformat()
    finally:
        engine.dispose()


def test_history_quality_thresholds_and_unknown_duration():
    from types import SimpleNamespace

    from live_recorder_windows.web import _history_quality

    def media(ms):
        return SimpleNamespace(reason=media_gap_reason(1, MediaGap(1000, 1000 + ms, "video")))

    assert _history_quality([media(40_000)], 3_600_000) == [("欠落 40秒", False)]
    assert _history_quality([media(40_000)], 2_000_000) == [("欠落 40秒", True)]
    assert _history_quality([media(40_000)], None) == [("欠落 40秒", False)]
    assert _history_quality([media(60_000)], 7_200_000) == [("欠落 1分00秒", True)]
    reconnect = SimpleNamespace(reason="recording_reconnect", started_at=None, ended_at=None)
    other = SimpleNamespace(reason="empty_recording_attempt:private-detail")
    assert _history_quality([media(9000), reconnect, other], 3_600_000) == [
        ("欠落 9秒", False), ("再接続 1回", False), ("その他の欠損", False),
    ]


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
        # 録画品質の帯（Z3）：要約と「欠損の内訳」へのボタン。内訳は「取得の記録」の折りたたみ（区間と成果物の後、コメントの前）
        assert 'href="#gaps"' in detail
        for body in (detail, client.get(f"/partials/recordings/{SESSION_ID}").text):
            assert body.index('id="files-title"') < body.index('id="gaps"') < body.index('id="cmt-title"')
        assert "録画ファイル内の欠落" in detail and "区間1の" in detail and "18:19" in detail
        assert "ファイル内の欠落 1件（8.6秒）" in detail
        assert detail.count('class="gapm"') == 1
        assert f"timeline?seg={SEGMENT_ID}&amp;at=1094300#at" in detail
        listing = client.get("/recordings?quality=video").text
        assert "quality=video" in listing
        for body in (listing, client.get("/partials/recordings?quality=video").text, client.get("/partials/dashboard/recent").text):
            # 保存結果は工程の録画の段、録画品質は長さの印「!」と帯のツールチップ・読み上げ（UI§9.1.1）
            row = _row(body, SESSION_ID)
            assert 'title="動画：保存済み"' in row and "録画品質：欠落 8.6秒" in row and "録画品質：欠損あり" not in row
            assert '<span class="dur-q" title="録画品質：欠落 8.6秒" aria-hidden="true">!</span>' in row
            assert '<span class="sr-only">録画品質：欠落 8.6秒</span>' in row and 'class="db-gap"' in row
        assert SESSION_ID not in client.get("/recordings?quality=comment").text
        assert client.get("/recordings?quality=bogus").status_code == 422
        viewer = client.get(f"/recordings/{SESSION_ID}/timeline?seg={SEGMENT_ID}").text
        assert "録画ファイル内の欠落（種別不明）" in viewer and "18:19" in viewer
        assert f"timeline?seg={SEGMENT_ID}&amp;page_size=100&amp;at=1094300#at" in viewer
        with engine.begin() as connection:
            connection.execute(segments.update().where(segments.c.id == SEGMENT_ID).values(
                timeline_shifts_json='[{"media_ms":5000,"wall_gap_ms":2300,"kind":"pts_compressed"}]',
                timeline_shift_enabled=True,
            ))
        query = f"seg={SEGMENT_ID}&page_size=50&sync_offset_ms=-1200&use_timeline_shifts=0"
        url = f"/recordings/{SESSION_ID}/timeline"
        preview = client.get(f"{url}?{query}").text
        # 状態と行の部分更新は、プレビュー中の補正（offset・区分補正の切替）を保ったまま読み直す
        status_url = f"/partials/timeline/{SESSION_ID}?{query}"
        assert status_url.replace("&", "&amp;") in preview and "part=status" in preview
        assert "欠落前後を見る" not in client.get(f"{status_url}&part=status").text
        for html in (preview, client.get(f"{status_url}&part=rows").text):
            assert "時間の飛び（2.3秒）" in html
            # プレビュー中は時刻補正の手順で開く（補正の条件を保ったまま欠落の5秒前へ）
            assert f'{url}?{query.replace("&", "&amp;")}&amp;mode=finish&amp;step=sync&amp;at=1094300#at' in html
        with engine.begin() as connection:
            connection.execute(segments.update().where(segments.c.id == SEGMENT_ID).values(timeline_shifts_json=None))
        for index, track in enumerate(("video", "audio", "both"), 1):
            record_gap(
                engine, session_id=SESSION_ID, job_kind="recording", gap_kind="confirmed",
                reason=media_gap_reason(1, MediaGap(index * 10000, index * 10000 + 2000, track)),
                started_at="2026-12-14T02:17:15+00:00", ended_at="2026-12-14T02:17:17+00:00",
            )
        detail = client.get(f"/recordings/{SESSION_ID}").text
        viewer = client.get(f"/recordings/{SESSION_ID}/timeline?seg={SEGMENT_ID}").text
        for label in ("映像の欠落", "音声の欠落", "映像・音声の欠落"):
            assert f"{label} 1件（2秒）" in detail
            assert label in viewer
        for item in (MediaGap(14000, 15500, "video"), MediaGap(1198000, 1200000, "video", "tail", True)):
            record_gap(
                engine, session_id=SESSION_ID, job_kind="recording", gap_kind="confirmed",
                reason=media_gap_reason(1, item), started_at="2026-12-14T02:17:19+00:00",
                ended_at="2026-12-14T02:17:21+00:00",
            )
        detail = client.get(f"/recordings/{SESSION_ID}").text
        assert "断続的な映像の欠落（5.5秒間に2回、計3.5秒）" in detail
        assert "末尾の映像の欠落 1件（2秒）" in detail and "音声異常の疑い（未確定）" in detail
        assert "音声の欠落 1件（2秒）" in detail
        assert "音声異常の疑い" not in client.get("/recordings?quality=video").text
        viewer = client.get(f"/recordings/{SESSION_ID}/timeline?seg={SEGMENT_ID}").text
        assert "音声異常の疑い（未確定）" in viewer
        # 時系列の欠損の行（class に gap）と、概要の盛り上がり下端の赤い印は、どちらもファイル内の欠落6件
        assert len(re.findall(r'<li class="lr[^"]*\bgap\b', viewer)) == 6
        assert "映像の欠落（1.5秒）" in viewer and "欠落箇所" not in viewer
        assert detail.count('class="gapm"') == 6
        page = service.subtitles.read_timeline(SEGMENT_ID, kind="gap", at_ms=14000, size=1)
        assert page["total"] == 6 and page["page"] == 2
        assert page["rows"][0]["anchor"] and page["rows"][0]["start_ms"] == 14000
        assert service.subtitles.read_timeline(SEGMENT_ID, kind="gap", tag="outside")["total"] == 0
        assert service.subtitles.read_timeline(SEGMENT_ID, kind="gap", query="末尾")["total"] == 1
        assert "at=9000#at" in detail
        record_gap(
            engine, session_id=SESSION_ID, job_kind="recording", gap_kind="confirmed", reason="recording_reconnect",
            started_at="2026-12-14T02:36:00+00:00", ended_at="2026-12-14T02:37:26.715+00:00",
        )
        summary = client.get(f"/partials/recordings/{SESSION_ID}").text
        assert "再接続時の中断 1件（86.7秒）" in summary and "ファイル内の欠落 1件（8.6秒）" in summary
        record_gap(
            engine, session_id=SESSION_ID, job_kind="recording", gap_kind="confirmed",
            reason="recording_reconnect:video:h265_hd:h264_hd:resumed",
            started_at="2026-12-14T02:38:00+00:00", ended_at="2026-12-14T02:38:05+00:00",
        )
        detail = client.get(f"/recordings/{SESSION_ID}").text
        assert "映像停止後の再接続（映像・音声の受信再開を確認） h265_hd → h264_hd" in detail
        assert "再接続時の中断 2件（91.7秒）" in detail
        listing = client.get("/recordings?quality=video").text
        assert "h265_hd" not in listing
        row = _row(listing, SESSION_ID)
        assert "録画品質：欠落 18.1秒・" in row and "再接続 1分32秒（注意）" in row and 'class="dur-q warn"' in row
        record_gap(
            engine, session_id=SESSION_ID, job_kind="recording", gap_kind="confirmed",
            reason="recording_reconnect:mp4:av:1280x720:640x360",
            started_at="2026-12-14T02:39:00+00:00", ended_at="2026-12-14T02:39:03+00:00",
        )
        detail = client.get(f"/recordings/{SESSION_ID}").text
        assert "再接続後のMP4で映像・音声を確認（解像度 1280×720 → 640×360）" in detail
        assert "再接続時の中断 3件（94.7秒）" in detail

        rows = _read_ledger_rows(data / "live-recorder.sqlite3")
        assert any("media_gap:segment_no=1" in row["message"] for row in rows)
        assert any(row["gap_start"] == "2026-12-14T02:35:24+00:00" for row in rows)
        # 録画のログタブは行を展開せず、右列に写す詳細に発生の範囲を持つ（2026-12-15）
        assert '<dt>発生</dt><dd class="num">2026/12/14 11:35:24' in client.get(f"/recordings/{SESSION_ID}/logs").text
    finally:
        engine.dispose()


def test_quality_filters_distinguish_failure_from_held_and_comment_only_gap(tmp_path):
    from test_extended_ass_stage2 import _make_service, _seed_segment
    from test_voice_profiles import _add_streamer

    service, engine, recording = _make_service(tmp_path, 18931)
    try:
        streamer_id = _add_streamer(engine)
        _seed_segment(engine, recording)
        sid, failed, held = "a" * 32, "c" * 32, "d" * 32
        start = "2026-12-04T00:00:00+00:00"
        with engine.begin() as conn:
            bid = conn.scalar(sa.select(broadcasts.c.id))
            for key in (failed, held):
                conn.execute(sessions.insert().values(
                    id=key, broadcast_id=bid, started_at=start, ended_at=start, end_reason="broadcast_ended",
                    recording_state="held", comment_state="complete",
                ))
            conn.execute(segments.insert().values(
                id="e" * 32, session_id=held, state="held", temporary_path=str(recording / "hold.part"),
            ))
        for key in (failed, held):
            record_gap(engine, session_id=key, job_kind="recording", gap_kind="confirmed",
                       reason="empty_recording_attempt:rc=1:bytes=0:403 Client Error: private-detail", started_at=start)
        record_gap(engine, session_id=sid, job_kind="comment", gap_kind="confirmed", reason="tiktok_comment:disconnect",
                   started_at=start, ended_at="2026-12-04T00:00:03.360+00:00")
        client = TestClient(service.app, base_url="http://127.0.0.1:18931")
        failed_page = client.get("/recordings?quality=failed&need=attention").text
        # 一覧・ホーム・配信者パネルの行は工程の録画の段で失敗を示す（×）。録画詳細の見出しは状態の印。
        stage = '<span class="g fail" title="動画：録画失敗">'
        assert failed in failed_page and held not in failed_page and stage in failed_page
        for url in ("/", "/partials/dashboard/recent", "/partials/recordings",
                    f"/streamers/{streamer_id}", f"/partials/streamers/{streamer_id}/panel"):
            assert client.get(url).text.count(stage) == 1, url
        badge = '<span class="bdg err inl"><i aria-hidden="true"></i>録画失敗</span>'
        head = client.get(f"/partials/recordings/{failed}/head").text
        assert head.count(badge) == 1 and client.get(f"/recordings/{failed}").text.count(badge) == 1
        for url in (f"/recordings/{failed}", f"/partials/recordings/{failed}"):
            text = client.get(url).text
            assert "HTTP 403" in text and "private-detail" not in text and "まだありません" not in text
        assert "</i>保留</span>" in client.get(f"/recordings/{held}").text
        assert sid not in client.get("/recordings?quality=video").text
        comments = client.get("/partials/recordings?quality=comment").text
        # コメントの中断はコメントの段（一部のみ）で示し、録画の段は保存済みのまま
        row = comments.split(f'href="/recordings/{sid}"')[1].split("</li>")[0]
        assert 'title="動画：保存済み"' in row and "コメント：一部のみ" in row
        assert "コメント中断 1件（3.4秒）" in client.get(f"/recordings/{sid}").text
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.session_id == sid).values(
                timeline_shifts_json='[{"media_ms":5000,"wall_gap_ms":2300,"kind":"pts_compressed"}]',
                timeline_shift_enabled=False, ass_state="failed", duration_ms=3_600_000,
            ))
        shift = client.get("/recordings?quality=shift").text
        assert sid in shift and 'title="動画：保存済み"' in shift and "時間の飛び" in shift
        record_gap(engine, session_id=sid, job_kind="recording", gap_kind="confirmed",
                   reason=media_gap_reason(1, MediaGap(1000, 171000, "both")), started_at=start)
        for url in ("/", "/partials/dashboard/recent", "/partials/recordings"):
            row = client.get(url).text.split(f'href="/recordings/{sid}"')[1].split("</li>")[0]
            quality = "録画品質：欠落 2分50秒（注意）・時間の飛び"
            assert 'title="動画：保存済み"' in row and f'title="{quality}"' in row, url
            assert 'class="dur-q warn"' in row and f'<span class="sr-only">{quality}</span>' in row
            assert ">欠落 2分50秒（注意）<" not in row
        # 配信者パネルの最近の録画は工程だけを出す（録画品質は一覧と録画詳細。2026-12-15）
        for url in (f"/streamers/{streamer_id}", f"/partials/streamers/{streamer_id}/panel"):
            row = client.get(url).text.split(f'href="/recordings/{sid}"')[1].split("</li>")[0]
            assert 'title="動画：保存済み"' in row and "録画品質" not in row and "dur-q" not in row, url
        assert sid in client.get("/recordings?quality=subtitle").text
        assert "時間の飛び 2.3秒（字幕補正無効）" in client.get(f"/partials/recordings/{sid}").text
    finally:
        engine.dispose()


def test_live_phase_follows_progress_even_with_nonempty_temporary_file(tmp_path):
    from live_recorder_windows.recorder import Active
    from test_extended_ass_stage2 import _make_service

    service, engine, recording = _make_service(tmp_path, 18931)
    try:
        _seed(engine, recording).write_bytes(b"partial")
        with engine.begin() as conn:
            conn.execute(sessions.update().values(ended_at=None, comment_state="active"))
        stop = threading.Event()
        stop.comment_progress = "active"
        item = Active(SESSION_ID, "tiktok", "demo", "instant", datetime.now(UTC), stop)
        service.recorder.active[item.id] = item
        client = TestClient(service.app, base_url="http://127.0.0.1:18931")
        stop.recording_phase = "receiving"
        stop.media_progress = (time.monotonic() - 4, time.time() - 4)
        assert service.recorder.active_rows()[0]["recording"]
        home = client.get("/partials/dashboard/live").text
        # 録画とコメントは独立した状態（U-K2）。受信中はどちらも脈打つ印
        assert 'class="bdg rec pulse"' in home and 'class="bdg cmt pulse"' in home
        assert "最終書込から" not in home
        stop.media_progress = (time.monotonic() - 11, time.time() - 11)
        health = client.get("/api/v1/health").json()
        assert health["recording_count"] == 1 and health["recording_active"] is True
        assert health["receiving_count"] == 0 and health["recording_activity_label"] == "データ受信待ち"
        row = client.get("/api/v1/sessions").json()["active"][0]
        assert row["recording_phase"] == "waiting_data" and row["stalled_since"] and not row["receiving"]

        def views():
            return (client.get("/partials/dashboard/live").text, client.get(f"/partials/recordings/{item.id}/head").text,
                    client.get(f"/partials/recordings/{item.id}").text)

        home, head, detail = views()
        # 見出しは録画の状態、概要の取得中の帯に経過、コメントの欄は収集中（UI§5.5）
        assert "データ受信待ち" in home and "最終書込から" in home and "data-elapsed-from" in home
        assert "データ受信待ち" in head and "最終書込から" in detail
        assert '<span class="bdg cmt pulse"><i aria-hidden="true"></i>収集中</span>' in detail
        stop.media_progress = (time.monotonic(), time.time())
        assert service.recorder.active_rows()[0]["receiving"]
        for phase, label, since in [("waiting_video", "映像受信待ち", "最終映像から"),
                                    ("waiting_audio", "音声受信待ち", "最終音声から")]:
            stop.track_wait = (phase, time.time() - 11)
            row = client.get("/api/v1/sessions").json()["active"][0]
            assert row["recording_phase"] == phase and row["recording"] and not row["receiving"]
            assert row["stalled_since"]
            assert client.get("/api/v1/health").json()["recording_activity_label"] == label
            home, head, detail = views()
            assert label in home and since in home and label in head and since in detail
        stop.track_wait = None
        assert service.recorder.active_rows()[0]["receiving"]
        for phase, label in [("starting", "録画開始待ち"), ("saving", "動画を保存中"), ("reconnecting", "再接続待ち"),
                             ("checking", "配信状態を再確認中"), ("budget_wait", "通信枠の回復待ち")]:
            stop.recording_phase = phase
            assert not service.recorder.active_rows()[0]["receiving"]
            home, head, _ = views()
            assert label in home and label in head
        stop.recording_complete = True
        assert service.recorder.active_rows()[0]["recording_phase"] == "finished"
        item.stopping = True
        assert service.recorder.active_rows()[0]["recording_phase"] == "stopping"
    finally:
        engine.dispose()


def test_recheck_logs_wait_and_probe_separately(caplog):
    _, settings = read_toml(Path("config.toml"))
    decisions = iter([None, True])
    with caplog.at_level(logging.INFO, logger="live_recorder_windows"):
        assert capture._wait_for_live(lambda: next(decisions), threading.Event(),
                                     time.monotonic() + 5, 0, settings, SESSION_ID)
    lines = [r.getMessage() for r in caplog.records if SESSION_ID in r.getMessage()]
    assert len(lines) == 2 and all("wait_ms=" in line and "check_ms=" in line for line in lines)
    assert "未確認" in lines[0] and "同一配信" in lines[1]


def test_recheck_only_offsets_first_wait_and_respects_deadline(monkeypatch):
    from types import SimpleNamespace

    from live_recorder_windows.external import ExternalHeld

    _, settings = read_toml(Path("config.toml"))
    stop = threading.Event()
    waits = []
    now = 0.0

    def wait(seconds):
        nonlocal now
        waits.append((stop.recording_phase, round(seconds, 2)))
        now += seconds
        return stop.is_set()

    def probe():
        if len(waits) == 1:
            raise ExternalHeld("busy", transient=True)
        return True

    monkeypatch.setattr(capture, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(stop, "wait", wait)
    assert capture._wait_for_live(probe, stop, 50, 5, settings, first_wait=2)
    assert waits == [("reconnecting", 2.05), ("budget_wait", 10.05)]
    calls = []
    assert capture._wait_for_live(lambda: calls.append(1), stop, now + 1, 5, settings) is None

    def stop_during_probe():
        stop.set()
        return True

    assert capture._wait_for_live(stop_during_probe, stop, 50, 5, settings, first_wait=0) is None
    assert capture._wait_for_live(lambda: calls.append(1), stop, 50, 5, settings, first_wait=0) is None
    assert not calls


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
    assert "video=映像、audio=音声、both=両方" in text and "この間の発話は記録されていない" not in text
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
    stop = threading.Event()
    first, last = capture_stream(
        f"hls://http://127.0.0.1:{server.port}/index.m3u8", "best", raw,
        {"startup_timeout_seconds": 20, "stall_timeout_seconds": 10}, time.monotonic() + 40, stop,
        None, lambda _size: None, diagnostics_out=diag,
    )
    assert first is not None
    assert stop.recording_phase == "receiving" and first <= stop.media_progress[1] <= last
    failed = [item for item in diag["warnings"] if item["message"].startswith("Failed to fetch segment 2")]
    assert failed and datetime.fromisoformat(failed[0]["at"]).tzinfo is not None
    assert "http" not in failed[0]["message"]

    budget = FinalizationBudget(time.monotonic() + 30)
    duration_ms = tools.remux(raw, mp4, budget, "warning")
    gaps: list[MediaGap] = []
    tools.analyse_timeline(raw, mp4, budget, duration_ms=duration_ms, gaps_out=gaps)
    assert len(gaps) == 1
    assert gaps[0].track == "both"
    assert abs((gaps[0].end_ms - gaps[0].start_ms) - 2_000) <= 100
    assert abs(gaps[0].start_ms - 4_000) <= 200



def _row(body, sid):
    """録画一覧・ホームの最近の録画の1行（a.sc の中）。"""
    return body.split(f'href="/recordings/{sid}"')[1].split("</li>")[0]
