"""subtitles.py の未実行分岐テスト。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from live_recorder_windows import subtitles
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.media import MediaTools
from live_recorder_windows.recorder import Events
from live_recorder_windows.subtitles import SubtitlePipeline, speech_generation


def _settings() -> dict:
    return read_toml(Path("config.toml"))[1]


def _seed(tmp_path: Path):
    engine = open_database(tmp_path / "sub.sqlite3", 5000)
    now = datetime.now(UTC).isoformat()
    video = tmp_path / "clip_s001.mp4"
    video.write_bytes(b"mp4-bytes")
    vid_id = file_identity(video)
    with engine.begin() as conn:
        bid = int(conn.execute(broadcasts.insert().values(
            platform="twitcasting", external_id="m1", account="alice", title="live",
        )).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id="s1", broadcast_id=bid, started_at=now, ended_at=now,
            recording_state="valid", comment_state="complete", mode="instant",
        ))
        conn.execute(segments.insert().values(
            id="seg1", session_id="s1", state="valid", segment_no=1,
            temporary_path=str(tmp_path / "clip.part"), path=str(video),
            volume_id=str(vid_id[0]), file_id=str(vid_id[1]),
            started_at=now, wall_started_at=now, duration_ms=10000,
            srt_state="none", speech_state="empty", ass_state="pending",
            raw_retained=False,
        ))
    return engine, video, vid_id, now


def test_subtitles_read_cues_and_list_segments_filters(tmp_path):
    engine, video, vid_id, now = _seed(tmp_path)
    settings = _settings()
    pipe = SubtitlePipeline(engine, settings, None, Events())
    try:
        # list_segments with every filter populated
        rows, total, summary = pipe.list_segments(
            page=1, size=10, platform="twitcasting", state="empty",
            srt_state="none", ass_state="pending", session_id="s1", account="alice",
        )
        assert total == 1 and len(rows) == 1 and summary["empty"] == 1

        # read_cues when segment_id missing -> target_missing
        cues, total, avail, reason = pipe.read_cues(segment_id="nonexistent")
        assert cues == [] and total == 0 and reason == "target_missing"

        # read_cues when selected segment is empty -> reason == "empty"
        cues, total, avail, reason = pipe.read_cues(segment_id="seg1")
        assert reason == "empty" and total == 0

        # read_cues when no segments have speech_path -> not_generated
        cues, total, avail, reason = pipe.read_cues()
        assert reason == "not_generated"

        # read_cues when speech_state is failed without speech_path -> unavailable
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(speech_state="failed"))
        cues, total, avail, reason = pipe.read_cues(segment_id="seg1")
        assert reason == "unavailable"

        # Attach a real owned speech SRT and query cues (match, no_match, desc, session_id)
        speech_srt = tmp_path / "clip_s001_speech.srt"
        speech_srt.write_text(
            "1\n00:00:01,000 --> 00:00:03,000\nこんにちは世界\n\n"
            "2\n00:00:04,000 --> 00:00:06,000\nテスト発話\n",
            encoding="utf-8",
        )
        sp_id = file_identity(speech_srt)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(
                speech_state="completed", speech_path=str(speech_srt),
                transcript_json=json.dumps(subtitles.parse_srt(speech_srt)), transcript_generation="1-1",
                speech_volume_id=str(sp_id[0]), speech_file_id=str(sp_id[1]),
            ))
            # Second segment only has a legacy sidecar and is omitted from cue search.
            speech_srt2 = tmp_path / "clip_s002_speech.srt"
            speech_srt2.write_text("1\n00:00:01,000 --> 00:00:02,000\nother\n", encoding="utf-8")
            conn.execute(segments.insert().values(
                id="seg2", session_id="s1", state="valid", segment_no=2,
                temporary_path=str(tmp_path / "c2.part"), path=str(tmp_path / "clip_s002.mp4"),
                volume_id=str(vid_id[0]), file_id=str(vid_id[1]),
                started_at=now, wall_started_at=now, duration_ms=10000,
                speech_state="completed", speech_path=str(speech_srt2),
                speech_volume_id=str(sp_id[0]), speech_file_id=str(sp_id[1] + 999),
                raw_retained=False,
            ))

        cues, total, avail, reason = pipe.read_cues(session_id="s1", query="テスト", order="desc")
        assert total == 1 and len(cues) == 1 and cues[0]["text"] == "テスト発話"
        assert len(avail) == 1

        cues_miss, total_miss, _, reason_miss = pipe.read_cues(segment_id="seg1", query="存在しない")
        assert total_miss == 0 and reason_miss == "no_match"
    finally:
        engine.dispose()


def test_subtitles_run_ass_empty_failed_and_identity_branches(tmp_path, monkeypatch):
    engine, video, vid_id, _now = _seed(tmp_path)
    settings = _settings()
    pipe = SubtitlePipeline(engine, settings, None, Events())
    try:
        # 1) Both normal empty with existing owned ASS -> removes old ASS and sets ass_state=empty
        old_ass = tmp_path / "clip_s001.ass"
        old_ass.write_text("[Script Info]\n", encoding="utf-8")
        ass_id = file_identity(old_ass)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(
                srt_state="none", speech_state="empty",
                ass_path=str(old_ass), ass_volume_id=str(ass_id[0]), ass_file_id=str(ass_id[1]),
            ))
        res = pipe.run_ass_for_segment("seg1")
        assert res["ass_state"] == "empty"
        assert not old_ass.exists()

        # 2) Both normal empty but existing ASS removal fails (mismatched id) -> ass_state=failed & preserved
        old_ass.write_text("[Script Info]\n", encoding="utf-8")
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(
                ass_path=str(old_ass), ass_volume_id="1", ass_file_id="999999",
            ))
        res2 = pipe.run_ass_for_segment("seg1")
        assert res2["ass_state"] == "failed" and old_ass.exists()

        # 3) Both normal empty but volume hidden -> ass_state=failed
        monkeypatch.setattr(subtitles, "_volume_hidden", lambda _p: True)
        res3 = pipe.run_ass_for_segment("seg1")
        assert res3["ass_state"] == "failed"
        monkeypatch.undo()

        # 4) Missing inputs (speech blocked) -> ass_state=blocked
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(
                srt_state="held", speech_state="blocked",
            ))
        res4 = pipe.run_ass_for_segment("seg1")
        assert res4["ass_state"] == "blocked"

        # 5) Legacy SRT is not a committed transcript -> ass_state=failed
        sp = tmp_path / "clip_s001_speech.srt"
        sp.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(
                srt_state="none", speech_state="completed",
                speech_path=str(sp), speech_volume_id="1", speech_file_id="999999",
            ))
        res5 = pipe.run_ass_for_segment("seg1")
        assert res5["ass_state"] == "failed"

        # 6) Valid transcript, but render_ass returns empty bytes -> preserved_last_good
        sp_id = file_identity(sp)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(
                speech_volume_id=str(sp_id[0]), speech_file_id=str(sp_id[1]),
                transcript_json=json.dumps(subtitles.parse_srt(sp)), transcript_generation="1-1",
            ))
        monkeypatch.setattr(MediaTools, "resolve", lambda *_a, **_k: type("T", (), {"probe_geometry": lambda *_a: (1920, 1080, True)})())
        monkeypatch.setattr(subtitles, "render_ass", lambda **_k: (b"", 0))
        res6 = pipe.run_ass_for_segment("seg1")
        assert res6["ass_state"] == "failed" and res6.get("preserved_last_good") is True
        monkeypatch.undo()

        # 7) Valid speech SRT, but video identity mismatched -> ass_state=failed
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(
                volume_id="1", file_id="999999",
            ))
        res7 = pipe.run_ass_for_segment("seg1")
        assert res7["ass_state"] == "failed"

        # 8) parse_srt raises ValueError -> ass_state=failed
        monkeypatch.setattr(subtitles, "parse_srt", lambda _p: (_ for _ in ()).throw(ValueError("bad srt")))
        res8 = pipe.run_ass_for_segment("seg1")
        assert res8["ass_state"] == "failed"
    finally:
        engine.dispose()


def test_subtitles_speech_preview_error_branches(tmp_path, monkeypatch):
    engine, video, vid_id, _now = _seed(tmp_path)
    settings = _settings()
    pipe = SubtitlePipeline(engine, settings, None, Events(), work_dir=tmp_path)
    try:
        # Missing speech_path
        with pytest.raises(RuntimeError, match="音声字幕が更新されました"):
            pipe.speech_preview("seg1", 1, "gen", check_only=True)

        # Attach valid speech SRT
        sp = tmp_path / "clip_s001_speech.srt"
        sp.write_text("1\n00:00:15,000 --> 00:00:16,000\nout of duration\n", encoding="utf-8")
        sp_id = file_identity(sp)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(
                speech_state="completed", speech_path=str(sp),
                transcript_json=json.dumps(subtitles.parse_srt(sp)), transcript_generation="1-1",
                speech_volume_id=str(sp_id[0]), speech_file_id=str(sp_id[1]),
            ))
            seg = conn.execute(segments.select().where(segments.c.id == "seg1")).first()
        gen = speech_generation(seg)

        # Cue start >= duration -> ValueError
        with pytest.raises(ValueError, match="時刻範囲が無効"):
            pipe.speech_preview("seg1", 1, gen, check_only=True)

        # Cue in range, but MediaTools.resolve fails -> RuntimeError
        sp.write_text("1\n00:00:01,000 --> 00:00:02,000\nok\n", encoding="utf-8")
        sp_id2 = file_identity(sp)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(
                speech_volume_id=str(sp_id2[0]), speech_file_id=str(sp_id2[1]),
                transcript_json=json.dumps(subtitles.parse_srt(sp)), transcript_generation="1-2",
            ))
            seg2 = conn.execute(segments.select().where(segments.c.id == "seg1")).first()
        gen2 = speech_generation(seg2)

        monkeypatch.setattr(MediaTools, "resolve", lambda *_a, **_k: (_ for _ in ()).throw(ValueError("no ffmpeg")))
        with pytest.raises(RuntimeError, match="FFmpegを利用できません"):
            pipe.speech_preview("seg1", 1, gen2, check_only=True)

        # extract_clip fails -> RuntimeError
        class _FailExtract:
            def extract_clip(self, *_a, **_k):
                raise RuntimeError("clip boom")

        monkeypatch.setattr(MediaTools, "resolve", lambda *_a, **_k: _FailExtract())
        with pytest.raises(RuntimeError, match="試聴用の音声を切り出せませんでした"):
            pipe.speech_preview("seg1", 1, gen2, check_only=False)
        monkeypatch.undo()

        # Preview slot busy -> RuntimeError
        pipe._preview_slot.acquire()
        monkeypatch.setattr(subtitles, "PREVIEW_WAIT_SECONDS", 0.01)
        try:
            with pytest.raises(RuntimeError, match="別の試聴を準備中"):
                pipe.speech_preview("seg1", 1, gen2, check_only=False)
        finally:
            pipe._preview_slot.release()
    finally:
        engine.dispose()
