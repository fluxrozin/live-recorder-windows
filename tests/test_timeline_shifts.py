"""同一録画ファイル内の途中欠落区分補正（写像・FFmpegシミュレーション・DB移行・Web/ASS統合）。"""

from __future__ import annotations

import json
import math
import sqlite3
import struct
import subprocess
import time
import wave
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows.comment_srt import (
    SegmentClock,
    TimelineShift,
    assign_comments,
    dump_timeline_shifts,
    map_wall_offset_to_media,
    media_to_wall_offset,
    parse_timeline_shifts,
    place_comments,
    render_srt,
)
from live_recorder_windows.database import (
    SCHEMA_REVISION,
    broadcasts,
    comments,
    open_database,
    segments,
    sessions,
    streamers,
)
from live_recorder_windows.files import file_identity
from live_recorder_windows.media import FinalizationBudget, MediaTools
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service
from live_recorder_windows.subtitles import parse_srt


def _row(cid: int, at: datetime, body: str, *, posted: bool = True):
    row = type("Row", (), {})()
    row.id = cid
    row.posted_at = at.isoformat() if posted else None
    row.received_at = at.isoformat()
    row.body = body
    row.author = ""
    row.author_id = "viewer"
    row.author_name = "視聴者"
    row.is_anonymous = False
    row.anonymous_number = None
    return row


# ------------------------------------------------------------ 区分線形写像ユニット


def test_parse_and_dump_timeline_shifts_validation():
    shifts = [
        TimelineShift(media_ms=20_000, wall_gap_ms=4_000, kind="pts_reset_wall"),
        TimelineShift(media_ms=10_000, wall_gap_ms=15_000, kind="pts_compressed"),
    ]
    raw = dump_timeline_shifts(shifts)
    assert raw is not None
    restored = parse_timeline_shifts(raw)
    assert restored == (
        TimelineShift(media_ms=10_000, wall_gap_ms=15_000, kind="pts_compressed"),
        TimelineShift(media_ms=20_000, wall_gap_ms=4_000, kind="pts_reset_wall"),
    )
    assert dump_timeline_shifts([]) is None
    assert parse_timeline_shifts(None) == ()
    assert parse_timeline_shifts("not-json") == ()
    assert parse_timeline_shifts('[{"media_ms":0,"wall_gap_ms":1000,"kind":"pts_compressed"},{"media_ms":5000,"wall_gap_ms":1000,"kind":"unknown"}]') == ()


def test_piecewise_mapping_single_and_multiple_shifts():
    shifts = (
        TimelineShift(media_ms=10_000, wall_gap_ms=5_000, kind="pts_reset_wall"),
        TimelineShift(media_ms=15_000, wall_gap_ms=10_000, kind="pts_compressed"),
    )
    # 第1欠落より前 (wall 0..10s -> media 0..10s)
    assert map_wall_offset_to_media(5_000, shifts) == (5_000, False)
    assert media_to_wall_offset(5_000, shifts) == 5_000
    # 第1欠落の穴 (wall 10..15s -> in_gap)
    assert map_wall_offset_to_media(10_000, shifts) == (10_000, True)
    assert map_wall_offset_to_media(14_999, shifts) == (10_000, True)
    # 第1欠落後〜第2欠落前 (wall 15..20s -> media 10..15s)
    assert map_wall_offset_to_media(15_000, shifts) == (10_000, False)
    assert map_wall_offset_to_media(19_000, shifts) == (14_000, False)
    assert media_to_wall_offset(14_000, shifts) == 19_000
    # 第2欠落の穴 (wall 20..30s -> in_gap)
    assert map_wall_offset_to_media(20_000, shifts) == (15_000, True)
    assert map_wall_offset_to_media(25_000, shifts) == (15_000, True)
    # 第2欠落後 (wall 30s.. -> media 15s..)
    assert map_wall_offset_to_media(32_000, shifts) == (17_000, False)
    assert media_to_wall_offset(17_000, shifts) == 32_000


def test_assign_and_place_comments_with_shifts_and_toggle():
    start = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    shifts = (TimelineShift(media_ms=10_000, wall_gap_ms=5_000, kind="pts_reset_wall"),)
    rows = [
        _row(1, start + timedelta(seconds=5), "欠落前"),
        _row(2, start + timedelta(seconds=12), "欠落穴"),
        _row(3, start + timedelta(seconds=18), "欠落後"),
    ]
    # 区分補正 ON（ベース補正 +500ms 併用）
    clock_on = SegmentClock("seg1", 1, start, 20_000, 500, shifts, True)
    assigned = assign_comments(rows, [clock_on])
    assert assigned.excluded == 1
    assert assigned.gap_excluded == {"seg1": 1}
    assert [(c.comment_id, c.start_ms) for c in assigned.cues["seg1"]] == [(1, 5_500), (3, 13_500)]

    placed = {p.comment_id: p for p in place_comments(rows, [clock_on], 3_000)}
    assert placed[1].in_file is True and placed[1].in_gap is False and placed[1].start_ms == 5_500
    assert placed[2].in_file is False and placed[2].in_gap is True and placed[2].start_ms == 10_000
    assert placed[3].in_file is True and placed[3].in_gap is False and placed[3].start_ms == 13_500

    # 区分補正 OFF（従来の単一 sync_offset_ms のみ）
    clock_off = SegmentClock("seg1", 1, start, 20_000, 500, shifts, False)
    assigned_off = assign_comments(rows, [clock_off])
    assert assigned_off.excluded == 0
    assert assigned_off.gap_excluded == {"seg1": 0}
    assert [(c.comment_id, c.start_ms) for c in assigned_off.cues["seg1"]] == [(1, 5_500), (2, 12_500), (3, 18_500)]


# ------------------------------------------------------------ 実 FFmpeg シミュレーション


def _run_ffmpeg(cmd: list[str]) -> None:
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({res.returncode}): {res.stderr}")


def _find_wav_beeps(wav_path: Path) -> list[tuple[float, float]]:
    with wave.open(str(wav_path), "rb") as w:
        sr = w.getframerate()
        n = w.getnframes()
        frames = w.readframes(n)
    samples = struct.unpack(f"<{n}h", frames)
    win = int(sr * 0.05)
    active: list[tuple[float, float]] = []
    in_beep = False
    start = 0.0
    for idx in range(0, n, win):
        chunk = samples[idx:idx + win]
        if not chunk:
            break
        rms = math.sqrt(sum(x * x for x in chunk) / len(chunk))
        t = idx / sr
        if rms > 1000 and not in_beep:
            in_beep = True
            start = t
        elif rms <= 1000 and in_beep:
            in_beep = False
            active.append((round(start, 3), round(t, 3)))
    if in_beep:
        active.append((round(start, 3), round(n / sr, 3)))
    return active


@pytest.fixture(scope="module")
def sim_media(tmp_path_factory):
    """35秒の合成テスト動画（5s・18s・28sにビープ音）とTS/FLVパーツを生成する。"""
    try:
        tools = MediaTools.resolve()
    except ValueError:
        pytest.skip("FFmpeg/ffprobe が利用できません")
    work = tmp_path_factory.mktemp("sim_gap")
    master = work / "master_35s.mp4"
    aexpr = (
        "aevalsrc=exprs='"
        "if(between(t,5.0,5.5),0.5*sin(2*PI*440*t),"
        "if(between(t,18.0,18.5),0.5*sin(2*PI*880*t),"
        "if(between(t,28.0,28.5),0.5*sin(2*PI*660*t),0)))"
        "':s=48000:c=mono:d=35"
    )
    _run_ffmpeg([
        str(tools.ffmpeg), "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=35",
        "-f", "lavfi", "-i", aexpr,
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-keyint_min", "30", "-sc_threshold", "0",
        "-c:a", "aac", "-b:a", "96k",
        str(master),
    ])

    def slice_ts(name: str, start: float, end: float, *, keep_pts: bool) -> Path:
        out = work / f"{name}.ts"
        cmd = [
            str(tools.ffmpeg), "-y", "-hide_banner", "-loglevel", "error",
            "-ss", str(start), "-i", str(master), "-t", str(end - start),
            "-c", "copy", "-muxdelay", "0", "-muxpreload", "0",
        ]
        if keep_pts:
            cmd.extend(["-output_ts_offset", str(start)])
        cmd.extend(["-f", "mpegts", str(out)])
        _run_ffmpeg(cmd)
        return out

    def make_flv_gap(name: str, gap_start: float, gap_end: float, total_end: float) -> Path:
        f1 = work / f"_{name}_1.flv"
        f2 = work / f"_{name}_2.flv"
        _run_ffmpeg([str(tools.ffmpeg), "-y", "-hide_banner", "-loglevel", "error", "-i", str(master), "-t", str(gap_start), "-c", "copy", "-f", "flv", str(f1)])
        _run_ffmpeg([str(tools.ffmpeg), "-y", "-hide_banner", "-loglevel", "error", "-ss", str(gap_end), "-i", str(master), "-t", str(total_end - gap_end), "-c", "copy", "-f", "flv", str(f2)])

        def iter_tags(buf: bytes):
            pos = 13
            while pos + 11 <= len(buf):
                t = buf[pos]
                sz = (buf[pos + 1] << 16) | (buf[pos + 2] << 8) | buf[pos + 3]
                ts = (buf[pos + 7] << 24) | (buf[pos + 4] << 16) | (buf[pos + 5] << 8) | buf[pos + 6]
                end = pos + 11 + sz + 4
                if end > len(buf):
                    break
                yield t, ts, buf[pos:end]
                pos = end

        shift_ms = int(gap_end * 1000)
        out = bytearray(f1.read_bytes())
        for t, ts, chunk in iter_tags(f2.read_bytes()):
            if t == 18 or (ts == 0 and t in (8, 9) and chunk[12] == 0):
                continue
            new_ts = ts + shift_ms
            mod = bytearray(chunk)
            mod[4] = (new_ts >> 16) & 0xFF
            mod[5] = (new_ts >> 8) & 0xFF
            mod[6] = new_ts & 0xFF
            mod[7] = (new_ts >> 24) & 0xFF
            out.extend(mod)
        path = work / f"{name}.flv"
        path.write_bytes(bytes(out))
        return path

    return {
        "tools": tools,
        "work": work,
        "master": master,
        "ts_0_10": slice_ts("ts_0_10", 0, 10, keep_pts=True),
        "ts_0_20": slice_ts("ts_0_20", 0, 20, keep_pts=True),
        "ts_15_25_keep": slice_ts("ts_15_25_keep", 15, 25, keep_pts=True),
        "ts_25_35_keep": slice_ts("ts_25_35_keep", 25, 35, keep_pts=True),
        "ts_15_25_reset": slice_ts("ts_15_25_reset", 15, 25, keep_pts=False),
        "flv_jump_5s": make_flv_gap("flv_jump_5s", 10, 15, 25),
        "flv_jump_15s": make_flv_gap("flv_jump_15s", 10, 25, 35),
    }


def test_ffmpeg_simulation_ts_jump_5s_kept_no_false_shift(sim_media, tmp_path):
    tools: MediaTools = sim_media["tools"]
    raw = tmp_path / "ts_jump_5s.ts"
    raw.write_bytes(sim_media["ts_0_10"].read_bytes() + sim_media["ts_15_25_keep"].read_bytes())
    mp4 = tmp_path / "out.mp4"
    wav = tmp_path / "out.wav"
    budget = FinalizationBudget(time.monotonic() + 30)
    duration_ms = tools.remux(raw, mp4, budget, "warning")
    shifts = tools.detect_timeline_shifts(raw, mp4, budget, duration_ms=duration_ms)
    assert shifts == []
    tools.extract_wav(mp4, wav, 30)
    beeps = _find_wav_beeps(wav)
    assert len(beeps) == 2
    assert abs(beeps[0][0] - 5.0) < 0.2 and abs(beeps[1][0] - 18.0) < 0.2


def test_ffmpeg_simulation_ts_jump_15s_compressed(sim_media, tmp_path):
    tools: MediaTools = sim_media["tools"]
    raw = tmp_path / "ts_jump_15s.ts"
    raw.write_bytes(sim_media["ts_0_10"].read_bytes() + sim_media["ts_25_35_keep"].read_bytes())
    mp4 = tmp_path / "out.mp4"
    wav = tmp_path / "out.wav"
    budget = FinalizationBudget(time.monotonic() + 30)
    duration_ms = tools.remux(raw, mp4, budget, "warning")
    shifts = tools.detect_timeline_shifts(raw, mp4, budget, duration_ms=duration_ms)
    assert len(shifts) == 1
    assert shifts[0].kind == "pts_compressed"
    assert abs(shifts[0].media_ms - 10_000) < 250
    assert abs(shifts[0].wall_gap_ms - 15_000) < 250

    gaps = []
    combined, _ = tools.analyse_timeline(raw, mp4, budget, duration_ms=duration_ms, gaps_out=gaps)
    assert combined == shifts and not gaps

    tools.extract_wav(mp4, wav, 30)
    beeps = _find_wav_beeps(wav)
    assert len(beeps) == 2
    assert abs(beeps[0][0] - 5.0) < 0.2 and abs(beeps[1][0] - 13.0) < 0.2

    start = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    rows = [
        _row(1, start + timedelta(seconds=5), "前半"),
        _row(2, start + timedelta(seconds=15), "欠落中"),
        _row(3, start + timedelta(seconds=28), "後半"),
    ]
    clock = SegmentClock("seg", 1, start, duration_ms, 0, tuple(shifts), True)
    assigned = assign_comments(rows, [clock])
    assert assigned.excluded == 1 and assigned.gap_excluded == {"seg": 1}
    cues = assigned.cues["seg"]
    assert len(cues) == 2
    assert abs(cues[0].start_ms - 5_000) < 250
    assert abs(cues[1].start_ms - 13_000) < 250
    assert b"00:00:13," in render_srt(rows, start, duration_ms, 3_000, timeline_shifts=shifts)


def test_ffmpeg_simulation_ts_pts_reset_with_checkpoints(sim_media, tmp_path):
    tools: MediaTools = sim_media["tools"]
    part1 = sim_media["ts_0_10"].read_bytes()
    part2 = sim_media["ts_15_25_reset"].read_bytes()
    raw = tmp_path / "ts_reset_5s.ts"
    raw.write_bytes(part1 + part2)
    mp4 = tmp_path / "out.mp4"
    wav = tmp_path / "out.wav"
    budget = FinalizationBudget(time.monotonic() + 30)
    duration_ms = tools.remux(raw, mp4, budget, "warning")

    # 録画中チェックポイント：0..10sにpart1書込、5秒停止後15..25sにpart2書込
    t0 = 1_764_756_000_000
    checkpoints = [
        (max(1, len(part1) // 2), t0 + 5_000),
        (len(part1), t0 + 10_000),
        (len(part1) + max(1, len(part2) // 2), t0 + 15_000),
        (len(part1) + len(part2), t0 + 25_000),
    ]
    write_delta_ms = 25_000 - duration_ms
    shifts = tools.detect_timeline_shifts(
        raw, mp4, budget, duration_ms=duration_ms,
        checkpoints=checkpoints, write_delta_ms=write_delta_ms,
    )
    assert len(shifts) == 1
    assert shifts[0].kind == "pts_reset_wall"
    assert abs(shifts[0].media_ms - 10_000) < 250
    assert abs(shifts[0].wall_gap_ms - 5_000) < 250

    tools.extract_wav(mp4, wav, 30)
    beeps = _find_wav_beeps(wav)
    assert len(beeps) == 2
    assert abs(beeps[0][0] - 5.0) < 0.2 and abs(beeps[1][0] - 13.0) < 0.2

    start = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    rows = [
        _row(1, start + timedelta(seconds=5), "前半"),
        _row(2, start + timedelta(seconds=12), "欠落中"),
        _row(3, start + timedelta(seconds=18), "後半"),
    ]
    clock = SegmentClock("seg", 1, start, duration_ms, 0, tuple(shifts), True)
    assigned = assign_comments(rows, [clock])
    assert assigned.excluded == 1 and assigned.gap_excluded == {"seg": 1}
    assert abs(assigned.cues["seg"][0].start_ms - 5_000) < 250
    assert abs(assigned.cues["seg"][1].start_ms - 13_000) < 250


def test_ffmpeg_simulation_flv_jumps_kept_no_false_shift(sim_media, tmp_path):
    tools: MediaTools = sim_media["tools"]
    budget = FinalizationBudget(time.monotonic() + 30)
    for key in ("flv_jump_5s", "flv_jump_15s"):
        mp4 = tmp_path / f"{key}.mp4"
        duration_ms = tools.remux(sim_media[key], mp4, budget, "warning")
        shifts = tools.detect_timeline_shifts(sim_media[key], mp4, budget, duration_ms=duration_ms)
        assert shifts == []


def test_ffmpeg_simulation_transient_stall_catchup_no_false_shift(sim_media, tmp_path):
    """通信が一時5秒停滞した後に欠落なく追い付いた正常ストリームでは誤補正しない。"""
    tools: MediaTools = sim_media["tools"]
    raw = sim_media["ts_0_20"]
    size = raw.stat().st_size
    mp4 = tmp_path / "catchup.mp4"
    budget = FinalizationBudget(time.monotonic() + 30)
    duration_ms = tools.remux(raw, mp4, budget, "warning")
    t0 = 1_764_756_000_000
    checkpoints = [
        (size // 2, t0 + 10_000),
        (size // 2 + 1024, t0 + 15_000),  # 5秒停滞後に追い付く
        (size, t0 + 20_000),
    ]
    shifts = tools.detect_timeline_shifts(
        raw, mp4, budget, duration_ms=duration_ms,
        checkpoints=checkpoints, write_delta_ms=0,
    )
    assert shifts == []


def test_ffmpeg_simulation_twitcasting_preroll_trim_with_15s_gap(sim_media, tmp_path):
    """先頭4秒をプリロール除去(trim=4.0)しても、本編内6秒目の+15秒圧縮を正確に検出する。"""
    tools: MediaTools = sim_media["tools"]
    raw = tmp_path / "ts_preroll_and_gap.ts"
    raw.write_bytes(sim_media["ts_0_10"].read_bytes() + sim_media["ts_25_35_keep"].read_bytes())
    mp4 = tmp_path / "trimmed.mp4"
    budget = FinalizationBudget(time.monotonic() + 30)
    duration_ms = tools.remux(raw, mp4, budget, "warning", trim=4.0)
    shifts = tools.detect_timeline_shifts(
        raw, mp4, budget, duration_ms=duration_ms, trim_seconds=4.0,
    )
    assert len(shifts) == 1
    assert shifts[0].kind == "pts_compressed"
    # raw 0..10s の先頭4秒を切ったため、本編内の不連続点は約6秒目に来る
    assert abs(shifts[0].media_ms - 6_000) < 400
    assert abs(shifts[0].wall_gap_ms - 15_000) < 300


# ------------------------------------------------------------ DB 0005 -> 0006 移行


def test_0005_upgrade_to_0006_preserves_segments(tmp_path):
    path = tmp_path / "old-0005.sqlite3"
    open_database(path, 1000).dispose()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE segments DROP COLUMN timeline_shifts_json")
        db.execute("ALTER TABLE segments DROP COLUMN timeline_shift_enabled")
        db.execute("UPDATE alembic_version SET version_num = '0005'")
        db.execute("INSERT INTO broadcasts(id, platform, external_id, account, title) VALUES (1, 'twitcasting', 'm1', 'demo', 'live')")
        db.execute("INSERT INTO sessions(id, broadcast_id, started_at, recording_state, comment_state) VALUES ('s1', 1, '2026-12-03T10:00:00+00:00', 'valid', 'complete')")
        db.execute("INSERT INTO segments(id, session_id, state, temporary_path, segment_no) VALUES ('seg1', 's1', 'valid', 'seg1.part', 1)")
    upgraded = open_database(path, 1000)
    try:
        with upgraded.connect() as connection:
            assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() == [SCHEMA_REVISION]
            row = connection.execute(
                sa.select(segments.c.timeline_shifts_json, segments.c.timeline_shift_enabled).where(segments.c.id == "seg1")
            ).one()
            assert row == (None, True)
    finally:
        upgraded.dispose()


# ------------------------------------------------------------ Web API / ビューワー / 通常統合ASS 統合


def test_viewer_api_and_ass_sync_with_timeline_shifts(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18195)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    recording.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        monkeypatch.setattr(MediaTools, "probe_geometry", lambda _self, _path, _timeout: (1280, 720, True))
        start = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
        session_id = "1" * 32
        seg_shift_id = "2" * 32
        seg_plain_id = "3" * 32
        video1 = recording / "s001.mp4"
        video2 = recording / "s002.mp4"
        speech1 = recording / "s001_speech.srt"
        video1.write_bytes(b"video-1")
        video2.write_bytes(b"video-2")
        speech1.write_text(
            "1\n00:00:05,000 --> 00:00:06,000\n前半の発話\n\n2\n00:00:13,000 --> 00:00:14,000\n後半の発話\n",
            encoding="utf-8",
        )
        v1_id = file_identity(video1)
        v2_id = file_identity(video2)
        sp1_id = file_identity(speech1)
        shifts_json = dump_timeline_shifts([TimelineShift(media_ms=10_000, wall_gap_ms=5_000, kind="pts_reset_wall")])
        with engine.begin() as connection:
            streamer_id = int(connection.execute(streamers.insert().values(
                platform="twitcasting", normalized_id="demo", display_name="配信者A", search_key="demo",
                created_at=start.isoformat(), updated_at=start.isoformat(),
            )).inserted_primary_key[0])
            broadcast_id = int(connection.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="ext", account="demo", title="live", streamer_id=streamer_id,
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id=session_id, broadcast_id=broadcast_id, started_at=start.isoformat(),
                ended_at=(start + timedelta(seconds=50)).isoformat(),
                converged_at=(start + timedelta(seconds=50)).isoformat(),
                recording_state="valid", comment_state="complete", mode="instant",
            ))
            connection.execute(segments.insert().values(
                id=seg_shift_id, session_id=session_id, state="valid", temporary_path=str(video1.with_suffix(".part")),
                path=str(video1), volume_id=str(v1_id[0]), file_id=str(v1_id[1]),
                duration_ms=20_000, started_at=start.isoformat(), sync_method="first_write_observed",
                size_bytes=video1.stat().st_size, raw_retained=False, segment_no=1,
                srt_state="pending", speech_state="completed", ass_state="pending",
                speech_path=str(speech1), speech_volume_id=str(sp1_id[0]), speech_file_id=str(sp1_id[1]),
                transcript_json=json.dumps(parse_srt(speech1), ensure_ascii=False), transcript_generation=f"{sp1_id[0]}-{sp1_id[1]}",
                last_write_at=(start + timedelta(seconds=25)).isoformat(),
                timeline_shifts_json=shifts_json, timeline_shift_enabled=True,
            ))
            connection.execute(segments.insert().values(
                id=seg_plain_id, session_id=session_id, state="valid", temporary_path=str(video2.with_suffix(".part")),
                path=str(video2), volume_id=str(v2_id[0]), file_id=str(v2_id[1]),
                duration_ms=10_000, started_at=(start + timedelta(seconds=30)).isoformat(),
                sync_method="first_write_observed", size_bytes=video2.stat().st_size, raw_retained=False, segment_no=2,
                srt_state="pending", speech_state="empty", ass_state="pending",
            ))
            for cid, sec, body in ((1, 5, "前半コメント"), (2, 12, "欠落穴コメント"), (3, 18, "後半コメント")):
                ts = (start + timedelta(seconds=sec)).isoformat()
                connection.execute(comments.insert().values(
                    session_id=session_id, event_id=f"e{cid}", posted_at=ts, received_at=ts,
                    author="視聴者", author_name="視聴者", author_id="viewer", body=body, saved_at=ts,
                ))

        # 区分補正 ON でコメントSRT＋通常統合ASSを生成
        res = service.subtitles.regenerate_comment_srt(seg_shift_id)
        assert res["srt_state"] == "valid"
        assert res["gap_excluded"] == 1
        assert res["timeline_shift_enabled"] is True
        srt_text = (recording / "s001_comment.srt").read_text(encoding="utf-8")
        assert "00:00:05,000 --> 00:00:10,000\n前半コメント" in srt_text
        assert "00:00:13,000 --> 00:00:18,000\n後半コメント" in srt_text
        assert "欠落穴コメント" not in srt_text
        assert service.subtitles.run_ass_for_segment(seg_shift_id)["ass_state"] == "completed"
        ass_text = (recording / "s001.ass").read_text(encoding="utf-8-sig")
        assert "0:00:13.00,0:00:18.00,Comment" in ass_text
        assert "欠落穴コメント" not in ass_text

        # 横断検索の音声ヒット時刻も区分補正後の壁時計（10:00:18）に揃う
        hits = service.subtitles.search_speech_hits(
            query="後半の発話", author="", platform="", account="", session_id=session_id,
            from_utc=(start + timedelta(seconds=17)).isoformat(),
            to_utc=(start + timedelta(seconds=19)).isoformat(),
        )
        assert len(hits) == 1
        assert hits[0]["sort_at"] == (start + timedelta(seconds=18)).isoformat()

        client = TestClient(service.app, base_url="http://127.0.0.1:18195")
        # 区分点あり区間：仕上げるの時刻補正の手順にチェックボックスと補正の根拠（区分点・ファイル外の件数）
        viewer = client.get(f"/recordings/{session_id}/timeline?seg={seg_shift_id}&mode=finish&step=sync")
        assert viewer.status_code == 200
        assert "時間の飛びに合わせてコメントの時刻を補正する" in viewer.text
        assert "data-use-timeline-shifts" in viewer.text and 'data-base-shifts="1"' in viewer.text
        assert "1か所（計5秒）・補正は適用中" in viewer.text
        assert "録画の途中に時間の飛び 1か所（計5秒）" in client.get(f"/recordings/{session_id}").text
        assert "PTSリセット＋書込時刻" in viewer.text
        assert "時間が飛んだ区間（ファイル外）" in viewer.text
        assert "うち時間が飛んだ区間 1 件" in viewer.text
        read = client.get(f"/recordings/{session_id}/timeline?seg={seg_shift_id}").text
        assert "時間が飛んだ区間（ファイル外）" in read

        # 区分点なし区間ではチェックボックスも時間の飛びも出さない
        plain_viewer = client.get(f"/recordings/{session_id}/timeline?seg={seg_plain_id}&mode=finish&step=sync")
        assert plain_viewer.status_code == 200
        assert "時間の飛び" not in plain_viewer.text

        # プレビュー OFF（DB・ファイル不変）と 422 検証
        rows = f"/partials/timeline/{session_id}?seg={seg_shift_id}&part=rows"
        assert client.get(f"{rows}&use_timeline_shifts=invalid").status_code == 422
        preview_off = client.get(f"{rows}&use_timeline_shifts=0")
        assert preview_off.status_code == 200
        assert "時間が飛んだ区間（ファイル外）" not in preview_off.text
        assert "00:00:18.000" in preview_off.text
        with engine.connect() as connection:
            assert connection.execute(sa.select(segments.c.timeline_shift_enabled).where(segments.c.id == seg_shift_id)).scalar_one() is True

        headers = {"X-CSRF-Token": service.csrf, "Origin": "http://127.0.0.1:18195"}
        # 非真偽値は 422
        assert client.post(
            f"/api/v1/segments/{seg_shift_id}/comment-sync", headers=headers,
            json={"use_timeline_shifts": 1},
        ).status_code == 422
        # 期待値不一致は 409
        assert client.post(
            f"/api/v1/segments/{seg_shift_id}/comment-sync", headers=headers,
            json={"use_timeline_shifts": False, "expected_use_timeline_shifts": False},
        ).status_code == 409

        # 区分補正の切替でも出力済みのコメントSRTは自動更新する。
        saved_off = client.post(
            f"/api/v1/segments/{seg_shift_id}/comment-sync", headers=headers,
            json={"sync_offset_ms": 0, "expected_sync_offset_ms": 0, "use_timeline_shifts": False, "expected_use_timeline_shifts": True},
        )
        assert saved_off.status_code == 200
        assert saved_off.json()["timeline_shift_enabled"] is False
        assert saved_off.json()["gap_excluded"] == 0
        assert saved_off.json()["srt_state"] == "valid"
        assert service.subtitles.run_ass_for_segment(seg_shift_id)["ass_state"] == "completed"
        srt_off = (recording / "s001_comment.srt").read_text(encoding="utf-8")
        assert "00:00:12,000 --> 00:00:17,000\n欠落穴コメント" in srt_off
        assert "00:00:18,000 --> 00:00:20,000\n後半コメント" in srt_off
        ass_off = (recording / "s001.ass").read_text(encoding="utf-8-sig")
        assert "0:00:18.00,0:00:20.00,Comment" in ass_off
    finally:
        engine.dispose()


# ------------------------------------------------------------ 録画先頭のまとめ取得（head lead）


def _packets(duration_s: float, *, step: float = 0.02, origin: float = 1.4) -> list[tuple[float, int | None]]:
    count = int(duration_s / step)
    return [(origin + i * step, 188 * (i + 1)) for i in range(count)]


def _checkpoints(packets, t0: int, burst_ms: int, *, stall: tuple[int, int] | None = None) -> list[tuple[int, int]]:
    """媒体先頭 burst_ms 分を t0 に一括書込し、以後は実時間で書き込んだ約1秒ごとのチェックポイント。"""
    origin = packets[0][0]
    result: list[tuple[int, int]] = []
    last_media = -1_000
    for pts, pos in packets:
        media = round((pts - origin) * 1000)
        if media - last_media < 1_000 and pos != packets[-1][1]:
            continue
        last_media = media
        wall = t0 + max(0, media - burst_ms)
        if stall and media >= stall[0]:
            wall = max(wall, t0 + stall[0] - burst_ms + stall[1])
        result.append((pos, wall))
    return result


def test_head_lead_measures_initial_burst():
    from live_recorder_windows.media import _head_lead_from_packets

    packets = _packets(60)
    t0 = 1_764_756_000_000
    lead = _head_lead_from_packets(packets, _checkpoints(packets, t0, 15_000), t0)
    assert 14_000 <= lead <= 15_000


def test_head_lead_zero_without_evidence():
    from live_recorder_windows.media import _head_lead_from_packets

    packets = _packets(60)
    t0 = 1_764_756_000_000
    assert _head_lead_from_packets(packets, _checkpoints(packets, t0, 0), t0) == 0
    assert _head_lead_from_packets(packets, _checkpoints(packets, t0, 600), t0) == 0  # 閾値未満
    assert _head_lead_from_packets(packets, [], t0) == 0
    assert _head_lead_from_packets(packets, None, t0) == 0
    no_pos = [(pts, None) for pts, _ in packets]
    assert _head_lead_from_packets(no_pos, _checkpoints(packets, t0, 15_000), t0) == 0
    assert _head_lead_from_packets(packets[:5], _checkpoints(packets, t0, 15_000), t0) == 0
    # 一括書込の途中・直後で録画が終わり、実時間書込の裏付けが無い
    short = _packets(18)
    assert _head_lead_from_packets(short, _checkpoints(short, t0, 15_000), t0) == 0
    whole = _packets(2)
    assert _head_lead_from_packets(whole, _checkpoints(whole, t0, 2_000), t0) == 0
    # 上限超過は採用しない
    long_packets = _packets(200, step=0.1)
    assert _head_lead_from_packets(long_packets, _checkpoints(long_packets, t0, 130_000), t0) == 0


def test_head_lead_not_inflated_by_stall_catchup():
    from live_recorder_windows.media import _head_lead_from_packets

    packets = _packets(60)
    t0 = 1_764_756_000_000
    # 媒体20秒目以降が5秒遅れて書かれ、その後追い付いても、先頭の実測値は変わらない
    with_stall = _checkpoints(packets, t0, 3_000, stall=(20_000, 5_000))
    lead = _head_lead_from_packets(packets, with_stall, t0)
    assert 2_000 <= lead <= 3_000


def test_head_lead_window_stops_at_pts_discontinuity_and_respects_trim():
    from live_recorder_windows.media import _head_lead_from_packets, _trim_raw_packets

    t0 = 1_764_756_000_000
    before = _packets(10)
    after = [(pts + 30.0, pos + 10_000_000) for pts, pos in _packets(30)]
    packets = before + after
    checkpoints = _checkpoints(before, t0, 0) + [(after[-1][1], t0 - 60_000)]
    # 不連続点より後ろの（矛盾した）チェックポイントは窓に入らない
    assert _head_lead_from_packets(packets, checkpoints, t0) == 0

    trimmed = _trim_raw_packets(_packets(40), 4.0)
    assert abs(trimmed[0][0] - (1.4 + 4.0)) < 0.06
    first_wall = t0 + 4_000  # 最初の書込 + プリロール除去分
    lead = _head_lead_from_packets(trimmed, _checkpoints(trimmed, first_wall, 6_000), first_wall)
    assert 5_000 <= lead <= 6_000


def test_ffmpeg_simulation_analyse_timeline_head_burst(sim_media, tmp_path):
    """実ffprobeのraw pos とチェックポイントから、先頭8秒の一括書込を実測し誤った区分補正を出さない。"""
    tools: MediaTools = sim_media["tools"]
    raw = sim_media["ts_0_20"]
    mp4 = tmp_path / "burst.mp4"
    budget = FinalizationBudget(time.monotonic() + 30)
    duration_ms = tools.remux(raw, mp4, budget, "warning")
    packets = tools._probe_packet_timeline(raw, "a:0", budget)
    t0 = 1_764_756_000_000
    checkpoints = _checkpoints([item for item in packets if item[1] is not None], t0, 8_000)
    shifts, lead = tools.analyse_timeline(
        raw, mp4, budget, duration_ms=duration_ms, checkpoints=checkpoints,
        first_wall_ms=t0, last_write_ms=checkpoints[-1][1],
    )
    assert shifts == []
    assert 7_000 <= lead <= 8_100
    shifts, lead = tools.analyse_timeline(raw, mp4, budget, duration_ms=duration_ms, checkpoints=None, first_wall_ms=t0)
    assert shifts == [] and lead == 0
