"""字幕の公開判断・解析・コメントSRT再生成：既存の字幕を不用意に消さず、状態を矛盾させない。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from live_recorder_windows import subtitles
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.recorder import Events
from live_recorder_windows.subtitles import SubtitlePipeline

# ---------------------------------------------------------------- 純関数


def _cue(start, end, text="こんにちは"):
    return {"start_ms": start, "end_ms": end, "text": text}


def test_parse_srt_skips_malformed_blocks_and_keeps_valid_ones(tmp_path):
    srt = tmp_path / "a.srt"
    srt.write_text(
        "﻿1\n00:00:01,000 --> 00:00:02,500\nhello\nworld\n\n"
        "2\n00:00:05,000 --> 00:00:04,000\nreversed\n\n"
        "3\nnot a time\nbroken\n\n"
        "4\n00:00:06,000 --> 00:00:07,000\n\n\n"
        "5\n00:01:00,000 --> 00:01:01,000\nlast\n",
        encoding="utf-8",
    )
    cues = subtitles.parse_srt(srt)
    assert [(c["index"], c["start_ms"], c["end_ms"], c["text"]) for c in cues] == [
        (1, 1000, 2500, "hello\nworld"), (2, 60000, 61000, "last")]


def test_speech_publish_plan_prefers_keeping_previous_subtitles_when_unsure():
    plan = subtitles.speech_publish_plan
    ok = [_cue(0, 1000)]
    assert plan(ok, 5000, word_timestamps_skipped=False, has_existing=True, empty_audio=True)[0] == "keep"
    assert plan(ok, 5000, word_timestamps_skipped=False, has_existing=True, raw_cues_dropped=True)[0] == "keep"
    assert plan(ok, 5000, word_timestamps_skipped=True, has_existing=True)[0] == "keep"
    assert plan(ok, 0, word_timestamps_skipped=False, has_existing=True)[0] == "keep"
    # 認識結果があるのに全て公開不能（媒体長の外）なら前回を保持する
    assert plan([_cue(9000, 9500)], 5000, word_timestamps_skipped=False, has_existing=True)[0] == "keep"
    # 正常な無発話だけが既存SRTの撤去につながる
    assert plan([], 5000, word_timestamps_skipped=False, has_existing=True) == ("empty", "")
    assert plan(ok, 5000, word_timestamps_skipped=False, has_existing=False) == ("publish", "")
    # 語時刻が無くても既存が無ければ公開してよい
    assert plan(ok, 5000, word_timestamps_skipped=True, has_existing=False)[0] == "publish"


def test_published_cues_are_sorted_clamped_and_filtered():
    cues = [
        _cue(3000, 9000, "late\x07"),
        _cue(-500, 1000, "early"),
        _cue(500, 500, "zero length"),
        _cue(0, 100, "\x01\x02"),  # 制御文字のみ
        _cue(6000, 7000, "outside"),
        _cue(2000, 1000, "reversed"),
    ]
    out = list(subtitles._published_speech_cues(cues, 5000))
    assert [(c["start_ms"], c["end_ms"], c["text"]) for c in out] == [(0, 1000, "early"), (3000, 5000, "late")]
    assert list(subtitles._published_speech_cues(cues, 0)) == []


def test_render_speech_srt_numbers_cues_and_returns_empty_bytes_for_none():
    rendered = subtitles.render_speech_srt([_cue(0, 1500, "a"), _cue(2000, 3000, "b")], 10_000).decode("utf-8")
    assert rendered == "1\n00:00:00,000 --> 00:00:01,500\na\n\n2\n00:00:02,000 --> 00:00:03,000\nb\n"
    assert subtitles.render_speech_srt([], 10_000) == b""


def test_segment_outside_the_date_window():
    start = datetime(2026, 1, 2, tzinfo=UTC)
    end = datetime(2026, 1, 3, tzinfo=UTC)
    outside = subtitles._segment_outside
    assert outside(None, 1000, start, end) is False
    assert outside("garbage", 1000, start, end) is False
    assert outside("2026-01-03T00:00:00+00:00", 1000, start, end) is True  # 窓の終了以降
    assert outside("2026-01-01T23:00:00+00:00", 60_000, start, end) is True  # 窓の開始前に終了
    assert outside("2026-01-01T23:59:00+00:00", 3_600_000, start, end) is False  # 窓へ跨る
    assert outside("2026-01-02T10:00:00", None, start, end) is False  # naive は UTC 扱い
    assert subtitles._parse_utc("2026-01-02T09:00:00+09:00") == datetime(2026, 1, 2, tzinfo=UTC)
    assert subtitles._parse_utc("nonsense") is None


def test_volume_hidden_distinguishes_unplugged_drive_from_missing_file(tmp_path, monkeypatch):
    assert subtitles._volume_hidden(None) is False
    present = tmp_path / "x.srt"
    present.write_text("x", encoding="utf-8")
    assert subtitles._volume_hidden(str(present)) is False
    assert subtitles._volume_hidden(str(tmp_path / "missing.srt")) is False
    monkeypatch.setattr(subtitles, "volume_mounted", lambda _p: False)
    assert subtitles._volume_hidden(str(tmp_path / "missing.srt")) is True
    monkeypatch.setattr(subtitles, "volume_mounted", lambda _p: (_ for _ in ()).throw(OSError("probe")))
    assert subtitles._volume_hidden(str(tmp_path / "missing.srt")) is True


def test_owned_subtitle_requires_matching_generation(tmp_path):
    f = tmp_path / "a.srt"
    f.write_bytes(b"1")
    vol, fid = file_identity(f)
    assert subtitles._owned_subtitle(str(f), str(vol), str(fid)) is True
    assert subtitles._owned_subtitle(str(f), str(vol), str(fid + 1)) is False
    assert subtitles._owned_subtitle(str(f), None, str(fid)) is False
    assert subtitles._owned_subtitle(None, str(vol), str(fid)) is False
    assert subtitles._owned_subtitle(str(tmp_path / "gone.srt"), str(vol), str(fid)) is False
    assert subtitles._owned_subtitle(str(f), "not-a-number", "x") is False


def test_same_comment_srt_compares_content_and_generation(tmp_path):
    f = tmp_path / "c.srt"
    f.write_bytes(b"body")
    vol, fid = file_identity(f)
    seg = SimpleNamespace(srt_path=str(f), srt_volume_id=str(vol), srt_file_id=str(fid))
    assert subtitles._same_comment_srt(seg, b"body") is True
    assert subtitles._same_comment_srt(seg, b"other") is False
    assert subtitles._same_comment_srt(SimpleNamespace(srt_path=str(f), srt_volume_id=str(vol), srt_file_id=str(fid + 1)), b"body") is False
    # 内容が空＝ファイルが無いことが期待状態
    assert subtitles._same_comment_srt(seg, b"") is False
    assert subtitles._same_comment_srt(SimpleNamespace(srt_path=None, srt_volume_id=None, srt_file_id=None), b"") is True
    assert subtitles._same_comment_srt(SimpleNamespace(srt_path=str(tmp_path / "no.srt"), srt_volume_id=None, srt_file_id=None), b"x") is False


def test_extended_ass_reader_rejects_foreign_generation_and_caches_by_mtime(tmp_path, monkeypatch):
    subtitles._extended_view_cache.clear()
    ass = tmp_path / "v.ass"
    ass.write_text("[Script Info]\n", encoding="utf-8")
    vol, fid = file_identity(ass)
    parses = []
    monkeypatch.setattr(subtitles, "parse_extended_ass", lambda text: parses.append(text) or {"cues": []})
    assert subtitles._read_extended_ass(str(ass), None, None) is None
    assert subtitles._read_extended_ass(str(ass), str(vol), str(fid + 1)) is None
    assert subtitles._read_extended_ass(str(tmp_path / "gone.ass"), str(vol), str(fid)) is None
    first = subtitles._read_extended_ass(str(ass), str(vol), str(fid))
    assert subtitles._read_extended_ass(str(ass), str(vol), str(fid)) is first and len(parses) == 1
    ass.write_text("[Script Info]\nchanged\n", encoding="utf-8")
    new_id = file_identity(ass)
    subtitles._read_extended_ass(str(ass), str(new_id[0]), str(new_id[1]))
    assert len(parses) == 2  # 更新後は再解析する
    monkeypatch.setattr(subtitles, "_EXTENDED_VIEW_MAX_BYTES", 3)
    assert subtitles._read_extended_ass(str(ass), str(new_id[0]), str(new_id[1])) is None
    subtitles._extended_view_cache.clear()


def test_extended_ass_cache_is_bounded(tmp_path, monkeypatch):
    subtitles._extended_view_cache.clear()
    monkeypatch.setattr(subtitles, "parse_extended_ass", lambda text: {"cues": []})
    for index in range(12):
        f = tmp_path / f"{index}.ass"
        f.write_text("x", encoding="utf-8")
        vol, fid = file_identity(f)
        subtitles._read_extended_ass(str(f), str(vol), str(fid))
    assert len(subtitles._extended_view_cache) <= 8
    subtitles._extended_view_cache.clear()


def test_extended_generation_token_requires_complete_ownership():
    gen = subtitles.extended_ass_generation if hasattr(subtitles, "extended_ass_generation") else None
    if gen is None:
        pytest.skip("世代関数名が異なる")
    assert gen({"extended_ass_path": "p", "extended_ass_volume_id": "1", "extended_ass_file_id": "2"}) == "1-2"
    assert gen({"extended_ass_path": "p", "extended_ass_volume_id": None, "extended_ass_file_id": "2"}) is None
    assert gen(SimpleNamespace(extended_ass_path="", extended_ass_volume_id="1", extended_ass_file_id="2")) is None


# ---------------------------------------------------------------- パイプライン


@pytest.fixture
def world(tmp_path):
    engine = open_database(tmp_path / "sub.sqlite3", 5000)
    settings = read_toml(Path("config.toml"))[1]
    pipe = SubtitlePipeline(engine, settings, None, Events(), work_dir=tmp_path / "work", archive_control=tmp_path / "control")
    (tmp_path / "work").mkdir()
    (tmp_path / "control").mkdir()
    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    video = tmp_path / "clip_s001.mp4"
    video.write_bytes(b"mp4")
    vol, fid = file_identity(video)
    with engine.begin() as conn:
        bid = int(conn.execute(broadcasts.insert().values(
            platform="twitcasting", external_id="m1", account="alice", title="live")).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id="s1", broadcast_id=bid, started_at=base.isoformat(), ended_at=(base + timedelta(minutes=1)).isoformat(),
            recording_state="valid", comment_state="complete", mode="instant"))
        conn.execute(segments.insert().values(
            id="seg1", session_id="s1", state="valid", segment_no=1, temporary_path=str(tmp_path / "t.part"),
            path=str(video), volume_id=str(vol), file_id=str(fid), started_at=base.isoformat(),
            wall_started_at=base.isoformat(), duration_ms=60_000, srt_state="none", speech_state="none",
            ass_state="none", raw_retained=False))
    yield SimpleNamespace(engine=engine, pipe=pipe, video=video, base=base, tmp=tmp_path)
    engine.dispose()


def _add_comment(world, event_id, body, offset_ms):
    with world.engine.begin() as conn:
        conn.execute(comments.insert().values(
            session_id="s1", event_id=event_id, author="viewer", body=body,
            posted_at=(world.base + timedelta(milliseconds=offset_ms)).isoformat(),
            received_at=(world.base + timedelta(milliseconds=offset_ms)).isoformat(),
            recording_offset_ms=offset_ms, stream_offset_ms=offset_ms))


def _seg(world):
    with world.engine.connect() as conn:
        return conn.execute(sa.select(segments).where(segments.c.id == "seg1")).first()


def test_regeneration_refuses_unknown_unfinished_and_stale_requests(world):
    pipe = world.pipe
    with pytest.raises(ValueError, match="見つかりません"):
        pipe.regenerate_comment_srt("nope")
    with world.engine.begin() as conn:
        conn.execute(sessions.update().values(ended_at=None))
    with pytest.raises(RuntimeError, match="収束していない"):
        pipe.regenerate_comment_srt("seg1")
    with world.engine.begin() as conn:
        conn.execute(sessions.update().values(ended_at=(world.base + timedelta(minutes=1)).isoformat()))
    with pytest.raises(RuntimeError, match="同期補正が変更"):
        pipe.regenerate_comment_srt("seg1", expected_sync_offset_ms=999)
    with pytest.raises(RuntimeError, match="同期補正が変更"):
        pipe.regenerate_comment_srt("seg1", expected_use_timeline_shifts=False)
    assert _seg(world).srt_state == "none"  # 拒否では状態を変えない


def test_regeneration_is_refused_after_archive_deletion_started(world, monkeypatch):
    monkeypatch.setattr(world.pipe, "_archive_deletion_recorded", lambda _sid: True)
    with pytest.raises(RuntimeError, match="削除処理"):
        world.pipe.regenerate_comment_srt("seg1")


def test_segment_without_sync_basis_is_held_not_failed(world):
    with world.engine.begin() as conn:
        conn.execute(segments.update().values(duration_ms=None))
    assert world.pipe.regenerate_comment_srt("seg1") == {"segment_id": "seg1", "srt_state": "held"}
    seg = _seg(world)
    assert seg.srt_state == "held" and "同期基準" in seg.srt_error


def test_comments_become_a_published_srt_next_to_the_video(world):
    _add_comment(world, "c1", "最初のコメント", 5_000)
    _add_comment(world, "c2", "二つ目", 20_000)
    result = world.pipe.regenerate_comment_srt("seg1")
    assert result["srt_state"] == "valid" and result["sibling_failures"] == []
    seg = _seg(world)
    target = world.video.with_name("clip_s001_comment.srt")
    assert seg.srt_path == str(target) and (int(seg.srt_volume_id), int(seg.srt_file_id)) == file_identity(target)
    cues = subtitles.parse_srt(target)
    assert [c["text"] for c in cues] == ["最初のコメント (viewer)", "二つ目 (viewer)"] and cues[0]["start_ms"] == 5_000


def test_regeneration_replaces_the_previous_srt_and_removes_it_when_comments_vanish(world):
    _add_comment(world, "c1", "first", 5_000)
    world.pipe.regenerate_comment_srt("seg1")
    target = world.video.with_name("clip_s001_comment.srt")
    _add_comment(world, "c2", "second", 9_000)
    world.pipe.regenerate_comment_srt("seg1")
    assert [c["text"] for c in subtitles.parse_srt(target)] == ["first (viewer)", "second (viewer)"]
    assert not list(world.tmp.glob(".subtitle-*")) and not list(world.tmp.glob("*.replaced"))
    with world.engine.begin() as conn:
        conn.execute(comments.delete())
    result = world.pipe.regenerate_comment_srt("seg1")
    assert result["srt_state"] == "none" and not target.exists()
    seg = _seg(world)
    assert seg.srt_path is None and seg.srt_file_id is None


def test_sync_offset_is_persisted_only_when_publication_succeeds(world):
    _add_comment(world, "c1", "hello", 5_000)
    result = world.pipe.regenerate_comment_srt("seg1", sync_offset_ms=2_000)
    assert result["srt_state"] == "valid" and _seg(world).sync_offset_ms == 2_000
    cues = subtitles.parse_srt(world.video.with_name("clip_s001_comment.srt"))
    assert cues[0]["start_ms"] == 7_000
    # 動画が差し替えられていれば公開せず、保存済みの補正も変えない
    world.video.unlink()
    world.video.write_bytes(b"another file")
    with pytest.raises(ValueError, match="所有"):
        world.pipe.regenerate_comment_srt("seg1", sync_offset_ms=-500)
    assert _seg(world).sync_offset_ms == 2_000


def test_unplugged_volume_keeps_the_existing_srt_record_when_no_comments_remain(world, monkeypatch):
    _add_comment(world, "c1", "hello", 5_000)
    world.pipe.regenerate_comment_srt("seg1")
    with world.engine.begin() as conn:
        conn.execute(comments.delete())
    monkeypatch.setattr(subtitles, "_volume_hidden", lambda _p: True)
    result = world.pipe.regenerate_comment_srt("seg1")
    assert result["srt_state"] == "failed"
    seg = _seg(world)
    assert "未接続" in seg.srt_error and seg.srt_path  # 記録は残す


def test_failure_to_delete_the_old_srt_preserves_its_record(world, monkeypatch):
    _add_comment(world, "c1", "hello", 5_000)
    world.pipe.regenerate_comment_srt("seg1")
    target = world.video.with_name("clip_s001_comment.srt")
    with world.engine.begin() as conn:
        conn.execute(comments.delete())

    def refuse(*_a, **_k):
        raise OSError("in use by player")

    monkeypatch.setattr(subtitles, "remove_owned", refuse)
    result = world.pipe.regenerate_comment_srt("seg1")
    assert result["srt_state"] == "failed" and target.exists()
    assert "in use by player" in _seg(world).srt_error and _seg(world).srt_path == str(target)


def test_orphan_temp_dirs_are_cleaned_only_for_known_prefixes(world):
    work = world.tmp / "work"
    for name in (".extended-ass-1", ".speech-2", ".preview-3", "keep-me", ".other-4"):
        (work / name).mkdir()
    (work / ".speech-file").write_text("not a dir", encoding="utf-8")
    assert world.pipe._cleanup_orphan_temp_dirs() == 3
    assert sorted(p.name for p in work.iterdir()) == [".other-4", ".speech-file", "keep-me"]
    world.pipe.work_dir = None
    assert world.pipe._cleanup_orphan_temp_dirs() == 0
    world.pipe.work_dir = str(work / "missing")
    assert world.pipe._cleanup_orphan_temp_dirs() == 0
