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
    # 正常な無発話では空の発話結果を保存し、前回のSRTは保持する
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
    assert gen({"ass_kind": "extended", "ass_path": "p", "ass_volume_id": "1", "ass_file_id": "2"}) == "1-2"
    assert gen({"ass_kind": "standard", "ass_path": "p", "ass_volume_id": "1", "ass_file_id": "2"}) is None
    assert gen({"ass_kind": "extended", "ass_path": "p", "ass_volume_id": None, "ass_file_id": "2"}) is None
    assert gen(SimpleNamespace(ass_kind="extended", ass_path="", ass_volume_id="1", ass_file_id="2")) is None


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
        pipe.save_comment_sync("seg1", expected_sync_offset_ms=999)
    with pytest.raises(RuntimeError, match="同期補正が変更"):
        pipe.save_comment_sync("seg1", expected_use_timeline_shifts=False)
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


def test_sync_saves_without_exporting_srt(world):
    _add_comment(world, "c1", "本文", 5_000)
    world.pipe.save_comment_sync("seg1", sync_offset_ms=500, expected_sync_offset_ms=0)
    assert _seg(world).sync_offset_ms == 500
    assert not world.video.with_name("clip_s001_comment.srt").exists()


@pytest.mark.parametrize("exported", [False, True])
def test_sync_moves_a_comment_and_refreshes_only_exported_files(world, exported):
    _add_comment(world, "c1", "最後のコメント", 59_500)
    _add_comment(world, "c2", "前半", 2_000)
    _add_comment(world, "c3", "後半", 62_000)
    other = world.video.with_name("clip_s002.mp4")
    other.write_bytes(b"mp4")
    volume, file_id = file_identity(other)
    peer = dict(_seg(world)._mapping)
    peer.update(
        id="seg2", path=str(other), temporary_path=str(world.tmp / "other.part"), segment_no=2,
        volume_id=str(volume), file_id=str(file_id), sync_offset_ms=1_000,
        started_at=(world.base + timedelta(seconds=60)).isoformat(),
    )
    with world.engine.begin() as conn:
        conn.execute(segments.insert().values(**peer))
        conn.execute(sessions.update().values(comment_state="partial"))
    if exported:
        for sid in ("seg1", "seg2"):
            assert world.pipe.regenerate_comment_srt(sid)["srt_state"] == "valid"
    checked = []

    def check_outputs(conn):
        if checked or not exported:
            return
        rows = conn.execute(sa.select(segments).order_by(segments.c.segment_no)).all()
        if rows[0].sync_offset_ms != 1_000:
            return
        for row in rows:
            path = Path(row.srt_path)
            assert file_identity(path) == (int(row.srt_volume_id), int(row.srt_file_id))
            with pytest.raises(PermissionError):
                path.rename(path.with_suffix(".moved"))
            checked.append(row.id)

    sa.event.listen(world.engine, "commit", check_outputs)
    try:
        result = world.pipe.save_comment_sync("seg1", sync_offset_ms=1_000)
    finally:
        sa.event.remove(world.engine, "commit", check_outputs)
    if exported:
        assert checked == ["seg1", "seg2"]
    assert result["saved"] and not result["sibling_failures"]
    assert world.pipe._queued == {("ass", "seg1"), ("ass", "seg2")}
    if not exported:
        assert not list(world.tmp.glob("*_comment.srt"))
        return
    with world.engine.connect() as conn:
        parts = conn.execute(sa.select(segments).order_by(segments.c.segment_no)).all()
    for part, starts in zip(parts, [[3000], [500, 3000]], strict=True):
        assert part.srt_state == "valid"
        assert file_identity(Path(part.srt_path)) == (int(part.srt_volume_id), int(part.srt_file_id))
        assert [c["start_ms"] for c in subtitles.parse_srt(Path(part.srt_path))] == starts
    # 別区間が管理外ファイルに差し替わっていても、補正と更新できた区間は確定する。
    sibling = Path(parts[1].srt_path)
    sibling.rename(sibling.with_suffix(".old"))
    sibling.write_bytes(b"foreign")
    result = world.pipe.save_comment_sync("seg1", sync_offset_ms=0)
    assert result["saved"] and result["srt_state"] == "valid" and result["sibling_failures"] == ["seg2"]
    assert [c["start_ms"] for c in subtitles.parse_srt(Path(parts[0].srt_path))] == [2000, 59500]
    assert sibling.read_bytes() == b"foreign"
    with world.engine.connect() as conn:
        assert conn.scalar(sa.select(segments.c.srt_state).where(segments.c.id == "seg2")) == "failed"


def test_sync_db_rollback_restores_previous_file_and_identity(world):
    _add_comment(world, "c1", "本文", 500)
    world.pipe.regenerate_comment_srt("seg1")
    seg = _seg(world)
    target = Path(seg.srt_path)
    old = target.read_bytes()
    with world.engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER fail_sync BEFORE UPDATE OF sync_offset_ms ON segments "
            "BEGIN SELECT RAISE(ABORT, 'sync failed'); END"
        )
    with pytest.raises(sa.exc.IntegrityError, match="sync failed"):
        world.pipe.save_comment_sync("seg1", sync_offset_ms=500)
    assert _seg(world).sync_offset_ms == 0 and target.read_bytes() == old
    assert file_identity(target) == (int(seg.srt_volume_id), int(seg.srt_file_id))
    assert not list(world.tmp.glob("*.part")) and not list(world.tmp.glob("*.replaced"))


def test_sync_keeps_previous_file_on_empty_and_reports_missing_file(world):
    _add_comment(world, "c1", "本文", 500)
    world.pipe.regenerate_comment_srt("seg1")
    target = Path(_seg(world).srt_path)
    old = target.read_bytes()
    world.pipe.save_comment_sync("seg1", sync_offset_ms=-1000)
    assert _seg(world).srt_state == "none" and target.read_bytes() == old
    target.unlink()
    result = world.pipe.save_comment_sync("seg1", sync_offset_ms=500)
    assert result["saved"] and result["srt_state"] == "failed"
    assert not target.exists() and _seg(world).sync_offset_ms == 500
    assert world.pipe.regenerate_comment_srt("seg1")["srt_state"] == "valid"
    assert subtitles.parse_srt(target)[0]["start_ms"] == 1000


def test_retranscription_refreshes_export_even_if_first_export_was_during_recognition(world, monkeypatch):
    monkeypatch.setattr(subtitles.MediaTools, "resolve", lambda _, **kw: SimpleNamespace(probe_geometry=lambda *_: (640, 360, True)))
    pipe = world.pipe
    pipe.transcribe_fn = lambda *_: ("completed", [_cue(100, 900, "旧")], "")
    assert pipe.run_speech_for_segment("seg1")["speech_state"] == "completed"
    target = world.video.with_name("clip_s001_speech.srt")
    assert not target.exists()

    def recognize(*_):
        assert pipe.export_speech_srt("seg1")["export_state"] == "valid"
        assert subtitles.parse_srt(target)[0]["text"] == "旧"
        return "completed", [_cue(300, 1100, "新")], ""

    pipe.transcribe_fn = recognize
    assert pipe.run_speech_for_segment("seg1")["speech_state"] == "completed"
    seg = _seg(world)
    assert seg.speech_export_state == "valid" and seg.speech_srt_saved_at >= seg.speech_last_good_at
    assert subtitles.parse_srt(target) == subtitles.read_transcript(seg)
    assert file_identity(target) == (int(seg.speech_volume_id), int(seg.speech_file_id))
    old = target.read_bytes()
    pipe.transcribe_fn = lambda *_: ("failed", [], "失敗")
    assert pipe.run_speech_for_segment("seg1")["speech_state"] == "failed"
    assert _seg(world).transcript_generation == seg.transcript_generation and target.read_bytes() == old
    pipe.transcribe_fn = lambda *_: ("completed", [], "")
    assert pipe.run_speech_for_segment("seg1")["speech_state"] == "empty"
    assert _seg(world).speech_export_state == "none" and target.read_bytes() == old


@pytest.mark.parametrize("fault", ["missing", "foreign", "locked"])
def test_retranscription_saves_db_but_never_creates_or_overwrites_unverified_srt(world, monkeypatch, fault):
    pipe = world.pipe
    pipe._commit_transcript(_seg(world), [_cue(100, 900, "旧")], 0, world.base.isoformat())
    pipe.export_speech_srt("seg1")
    seg = _seg(world)
    target = Path(seg.speech_path)
    old = target.read_bytes()
    if fault == "locked":
        monkeypatch.setattr(subtitles, "replace_owned", _fail_publish)
    else:
        target.rename(target.with_suffix(".old"))
        if fault == "foreign":
            target.write_bytes(b"foreign")
    pipe._commit_transcript(seg, [_cue(200, 900, "新")], 0, world.base.isoformat())
    latest = _seg(world)
    assert latest.speech_state == "completed" and subtitles.read_transcript(latest)[0]["text"] == "新"
    assert latest.speech_export_state == "failed" and latest.speech_srt_saved_at == seg.speech_srt_saved_at
    assert latest.speech_file_id == seg.speech_file_id
    if fault == "missing":
        assert not target.exists()
    else:
        assert target.read_bytes() == (b"foreign" if fault == "foreign" else old)
    assert not list(world.tmp.glob("*.part")) and not list(world.tmp.glob("*.replaced"))


def _fail_publish(*args, **kwargs):
    raise PermissionError("locked")


def test_speech_export_reads_the_committed_transcript(world, monkeypatch):
    with world.engine.begin() as conn:
        conn.execute(segments.update().values(
            speech_state="completed", transcript_generation="1-1", speech_last_good_at=world.base.isoformat(),
            transcript_json='[{"index":1,"start_ms":100,"end_ms":1100,"text":"発話"}]',
        ))
    target = world.video.with_name("clip_s001_speech.srt")
    assert not target.exists()
    assert world.pipe.export_speech_srt("seg1")["export_state"] == "valid"
    assert subtitles.parse_srt(target)[0]["text"] == "発話"
    assert subtitles.speech_generation(_seg(world)) == "1-1"
    saved = _seg(world).speech_srt_saved_at
    assert saved and saved != world.base.isoformat()
    assert _seg(world).speech_last_good_at == world.base.isoformat()

    monkeypatch.setattr(subtitles, "_publish_or_replace", _fail_publish)
    assert world.pipe.export_speech_srt("seg1")["export_state"] == "failed"
    assert _seg(world).speech_srt_saved_at == saved


def test_speech_attempt_saves_cue_details_without_changing_outputs(world, monkeypatch, caplog):
    tools = SimpleNamespace(probe_geometry=lambda *_args: (640, 360, True))
    monkeypatch.setattr(subtitles.MediaTools, "resolve", lambda _path, **kw: tools)
    worker_cue = {
        "start_ms": 100, "end_ms": 1100, "raw_start_ms": 50, "raw_end_ms": 1200, "text": "発話です",
        "timing_source": "segment", "avg_logprob": -0.5, "compression_ratio": 1.1, "no_speech_prob": 0.2,
        "quality_flags": ["alignment_miss"], "words": [[120, 600, "発話"], [600, 900, "です"]],
    }
    world.pipe.transcribe_fn = lambda *_args: ("completed", [worker_cue], "")
    with caplog.at_level("INFO"):
        assert world.pipe.run_speech_for_segment("seg1")["speech_state"] == "completed"

    stored = _seg(world).transcript_json
    saved = {
        "index": 1, "start_ms": 100, "end_ms": 1100, "text": "発話です", "avg_logprob": -0.5,
        "timing_source": "segment", "quality_flags": ["alignment_miss"], "no_speech_prob": 0.2,
        "compression_ratio": 1.1, "words": [[120, 600, "発話"], [600, 900, "です"]],
    }
    assert subtitles.read_transcript(_seg(world)) == [saved]
    assert '[[120,600,"発話"],[600,900,"です"]]' in stored  # 長尺向けに空白を入れない
    assert "#1 100-1100 segment alignment_miss raw=50-1200" in caplog.text

    # 検索と手動のSRT出力は付帯情報の影響を受けない
    cues, total, _available, _reason = world.pipe.read_cues(segment_id="seg1")
    assert total == 1 and not set(subtitles._CUE_DETAIL_KEYS) & set(cues[0])
    assert world.pipe.export_speech_srt("seg1")["export_state"] == "valid"
    target = world.video.with_name("clip_s001_speech.srt")
    assert target.read_bytes() == "1\n00:00:00,100 --> 00:00:01,100\n発話です\n".encode()


def test_speech_export_preserves_unowned_sidecar(world):
    target = world.video.with_name("clip_s001_speech.srt")
    target.write_bytes(b"foreign")
    world.pipe._commit_transcript(
        _seg(world), [{"index": 1, "start_ms": 100, "end_ms": 900, "text": "hello"}], 0,
        world.base.isoformat(),
    )
    generation = subtitles.speech_generation(_seg(world))
    assert world.pipe.export_speech_srt("seg1")["export_state"] == "failed"
    assert target.read_bytes() == b"foreign"
    assert subtitles.speech_generation(_seg(world)) == generation


def test_0009_upgrade_preserves_legacy_srt_and_requests_retranscription(world):
    target = world.video.with_name("clip_s001_speech.srt")
    target.write_bytes(b"legacy")
    volume, file_id = file_identity(target)
    with world.engine.begin() as conn:
        conn.execute(segments.update().values(
            speech_state="completed", speech_path=str(target), speech_volume_id=str(volume),
            speech_file_id=str(file_id), srt_state="pending",
        ))
        for column in ("transcript_json", "transcript_generation", "speech_export_state"):
            conn.exec_driver_sql(f"ALTER TABLE segments DROP COLUMN {column}")
        conn.exec_driver_sql("UPDATE alembic_version SET version_num = '0009'")
    world.engine.dispose()
    upgraded = open_database(world.tmp / "sub.sqlite3", 5000)
    try:
        with upgraded.connect() as conn:
            segment = conn.execute(sa.select(segments)).one()
        assert segment.speech_state == "needs_transcription"
        assert segment.srt_state == "unexported"
        assert segment.speech_path == str(target) and target.read_bytes() == b"legacy"
        assert subtitles.read_transcript(segment) is None
        assert world.pipe.recover_pending() == 0
    finally:
        upgraded.dispose()


def test_manual_export_replaces_owned_srt_and_preserves_it_when_comments_vanish(world, monkeypatch):
    _add_comment(world, "c1", "first", 5_000)
    world.pipe.regenerate_comment_srt("seg1")
    target = world.video.with_name("clip_s001_comment.srt")
    _add_comment(world, "c2", "second", 9_000)
    world.pipe.regenerate_comment_srt("seg1")
    assert [c["text"] for c in subtitles.parse_srt(target)] == ["first (viewer)", "second (viewer)"]
    saved = _seg(world).srt_saved_at
    assert saved
    assert not list(world.tmp.glob(".subtitle-*")) and not list(world.tmp.glob("*.replaced"))
    with monkeypatch.context() as mp:
        mp.setattr(subtitles, "_publish_or_replace", _fail_publish)
        assert world.pipe.regenerate_comment_srt("seg1")["srt_state"] == "failed"
        assert _seg(world).srt_saved_at == saved
    with world.engine.begin() as conn:
        conn.execute(comments.delete())
    result = world.pipe.regenerate_comment_srt("seg1")
    assert result["srt_state"] == "none" and target.exists()
    seg = _seg(world)
    assert seg.srt_saved_at == saved
    assert seg.srt_path == str(target) and seg.srt_file_id == str(file_identity(target)[1])


def test_sync_offset_requires_video_ownership(world):
    _add_comment(world, "c1", "hello", 5_000)
    result = world.pipe.save_comment_sync("seg1", sync_offset_ms=2_000)
    assert result["saved"] and _seg(world).sync_offset_ms == 2_000
    world.pipe.regenerate_comment_srt("seg1")
    cues = subtitles.parse_srt(world.video.with_name("clip_s001_comment.srt"))
    assert cues[0]["start_ms"] == 7_000
    # 動画が差し替えられていれば公開せず、保存済みの補正も変えない
    world.video.unlink()
    world.video.write_bytes(b"another file")
    with pytest.raises(RuntimeError, match="所有"):
        world.pipe.save_comment_sync("seg1", sync_offset_ms=-500)
    assert _seg(world).sync_offset_ms == 2_000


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
