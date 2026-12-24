"""外部動画（HDD上の過去配信動画）の取り込み・字幕処理・除外・削除・一括再生成。実音声・GPU・実データは使わない。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from html import unescape
from pathlib import Path

import numpy as np
import pytest
import sqlalchemy as sa

from live_recorder_windows import external_videos
from live_recorder_windows.comment_srt import EXTERNAL_RAW_AUTHOR, UNSYNCED_INSTANT, format_comment_line
from live_recorder_windows.comment_stats import session_activity, session_people_counts
from live_recorder_windows.database import (
    SCHEMA_REVISION,
    broadcasts,
    comments,
    open_database,
    segments,
    sessions,
    speaker_profiles,
    streamers,
)
from live_recorder_windows.extended_ass_view import parse_extended_ass
from live_recorder_windows.extended_ass_worker import run_worker_pipeline
from live_recorder_windows.external_videos import (
    ExternalVideos,
    parse_air_date,
    parse_comment_srt,
    parse_liverecorder_ass,
)
from live_recorder_windows.maintenance import delete_archive, run_retention_sweep
from live_recorder_windows.media_ops import srt_generation
from live_recorder_windows.migration import pending_count
from test_extended_ass_stage2 import _make_service, _seed_segment
from test_subtitle_cancel import _fake_media
from test_voice_profiles import SEGMENT, SRT, _add_streamer, _Tools, _vector, _Worker

NORMAL_SESSION = "a" * 32
GAP = 65_000
CUES = [{"start_ms": i * GAP + 1000, "end_ms": i * GAP + 5000, "text": f"発話{i}"} for i in range(5)]

COMMENT_SRT = (
    "1\n00:00:10,000 --> 00:00:13,000\nこんにちは\n\n"
    "2\n00:01:05,500 --> 00:01:08,000\n二行目\n続き\n\n"
)
COMMENT_TXT = """【ライブURL】https://twitcasting.tv/sample/movie/123
【録画開始時間】2021年04月22日23時59分50秒
【ユーザー名】配信者A
【ユーザーID】sample
【タイトル】テスト配信
[2021/04/22 23:59:55] こんばんは（user_1）
[2021/04/23 0:00:12] 一行目
二行目🥲（c:user_2）
"""
LIVERECORDER_ASS = """[Script Info]
; 拡張ASS
YCbCr Matrix: None

[V4+ Styles]
Format: Name, Fontname, Fontsize
Style: Speech,Noto Sans JP,40
Style: Comment,Noto Sans JP,28

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:04.00,Speech,,0,0,10,,旧版の発話
Dialogue: 0,0:00:10.00,0:00:13.00,Comment,,0,0,40,,{\\an7}ASSのコメント\\N二行目
Comment: 0,0:00:20.00,0:00:21.00,Speech,,0,0,10,,ORIG: 隠し
Dialogue: 0,0:01:05.50,0:01:08.00,Comment,,0,0,40,,後ろのコメント
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    service, engine, recording = _make_service(tmp_path, 18431)
    _video, generation, _ = _seed_segment(engine, recording, srt_text=SRT)
    streamer_id = _add_streamer(engine)
    worker = _Worker()
    service.voices.worker_fn = worker
    service.voices.tools_fn = _Tools
    monkeypatch.setattr(service.models, "is_ready", lambda name: True)
    profile = service.voices.create(None, streamer_id)
    service.voices.register(SEGMENT, generation, list(range(1, 11)), profile)
    other_streamer = _add_streamer(engine, account="other", name="配信者B")
    thin = service.voices.create(None, other_streamer)  # サンプル不足（登録なし）
    service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
    service.external.probe_fn = lambda _path: 340_000
    _fake_media(monkeypatch)
    hdd = tmp_path / "hdd"
    hdd.mkdir()
    try:
        yield service, engine, recording, profile, thin, hdd
    finally:
        service.voices.stop()
        engine.dispose()


def _video(hdd: Path, name: str = "2026-12-20_配信A.mp4", data: bytes = b"video-bytes") -> Path:
    path = hdd / name
    path.write_bytes(data)
    return path


def _import(service, path: Path, mode: str, **entry) -> dict:
    result = service.external.import_now({"path": str(path), **entry}, mode)
    assert result["state"] == "done", result
    return result


def _session(engine, session_id: str):
    with engine.connect() as connection:
        sess = connection.execute(sa.select(sessions).where(sessions.c.id == session_id)).one()
        seg = connection.execute(sa.select(segments).where(segments.c.session_id == session_id)).one()
    return sess, seg


def _segment(engine, segment_id: str):
    with engine.connect() as connection:
        return connection.execute(sa.select(segments).where(segments.c.id == segment_id)).one()


def _process(service, seg_id: str, monkeypatch=None):
    pipe = service.subtitles
    pipe.transcribe_fn = lambda *_: ("completed", CUES, "")

    def worker(video, request):
        output = run_worker_pipeline(
            video, request,
            pyannote_fn=lambda *_: (np.ones(3400), np.zeros(3400), 100, []),
            embed_fn=lambda _wav, _model, spans: {i: _vector(1) for i, *_ in spans},
            reasr_fn=lambda *a, **kw: [],
        )
        return "ok", output, ""

    pipe.extended_ass_worker_fn = worker
    pipe._start_speech_or_wait(seg_id)
    return _segment(service.engine, seg_id)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------ 解析
def test_air_date_comes_from_the_file_name_only():
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Asia/Tokyo")
    assert parse_air_date("2026-12-20_配信A", zone).astimezone(zone).strftime("%Y-%m-%d %H:%M") == "2026-12-20 00:00"
    assert parse_air_date("20261220_2105_配信A", zone).astimezone(zone).strftime("%H:%M") == "21:05"
    assert parse_air_date("配信者A (@sample)がLIVE中 - TikTok LIVE 2026-07-27 00_34", zone) == datetime(
        2026, 7, 27, 0, 34, tzinfo=zone,
    )
    assert parse_air_date("20200813", zone) == datetime(2020, 8, 13, tzinfo=zone)
    assert parse_air_date("tiktok_@sample_20261118_014832_さぎょう_seg01", zone) == datetime(
        2026, 11, 18, 1, 48, 32, tzinfo=zone,
    )
    assert parse_air_date("2026-07-27 00_34_12", zone) == datetime(2026, 7, 27, 0, 34, 12, tzinfo=zone)
    assert parse_air_date("配信A（2021年04月22日13時57分13秒）", zone) == datetime(2021, 4, 22, 13, 57, 13, tzinfo=zone)
    assert parse_air_date("2024年2月29日 配信B", zone) == datetime(2024, 2, 29, tzinfo=zone)
    assert parse_air_date("配信C 2021年4月3日 2時5分", zone) == datetime(2021, 4, 3, 2, 5, tzinfo=zone)
    assert parse_air_date("2021年2月29日", zone) is None
    assert parse_air_date("2021年4月3日25時12分", zone) is None
    assert parse_air_date("配信A_最終回", zone) is None
    assert parse_air_date("1234567890123", zone) is None  # 数字の羅列を日付と誤認しない


def test_comment_parsers_read_comment_events_only():
    events, skipped = parse_comment_srt(COMMENT_SRT + "壊れたブロック\n")
    assert events == [(10_000, "こんにちは"), (65_500, "二行目 続き")] and skipped == 1
    ass_events, _ = parse_liverecorder_ass(LIVERECORDER_ASS)
    # 発話イベント・隠しCommentは読まず、{}タグと改行は整える
    assert ass_events == [(10_000, "ASSのコメント 二行目"), (65_500, "後ろのコメント")]


@pytest.mark.parametrize("kind", ["srt", "ass"])
def test_external_subtitle_authors_are_searchable_and_counted_by_id(env, kind):
    service, engine, _, _, _, hdd = env
    video = _video(hdd)
    lines = [
        "おはよー (視聴者A | @guest_1)", "またね (笑) (視聴者A | @guest_1)",
        "別人 (視聴者A | @guest_2)", "匿名です (匿名コメント#23 | @c:tw1)", "本文だけ (笑)",
    ]
    if kind == "srt":
        path = video.with_suffix(".comment.srt")
        text = "".join(f"{i}\n00:03:55,520 --> 00:03:58,520\n{line}\n\n" for i, line in enumerate(lines, 1))
    else:
        path = video.with_suffix(".ass")
        text = LIVERECORDER_ASS.partition("Dialogue:")[0] + "".join(
            f"Dialogue: 0,0:03:55.52,0:03:58.52,Comment,,0,0,40,,{{\\an7}}{line}\n" for line in lines
        )
    path.write_text(text, encoding="utf-8")
    sid = _import(service, video, "managed")["session_id"]
    _, seg = _session(engine, sid)
    with engine.connect() as conn:
        rows = conn.execute(sa.select(comments).where(comments.c.session_id == sid).order_by(comments.c.id)).all()
    assert (rows[0].recording_offset_ms, rows[0].body, rows[0].author_name, rows[0].author_id) == (
        235520, "おはよー", "視聴者A", "guest_1",
    )
    assert rows[1].body == "またね (笑)" and rows[-1].body == "本文だけ (笑)"
    assert rows[3].is_anonymous and rows[3].anonymous_number == 23
    assert [format_comment_line(row) for row in rows] == lines
    activity = session_activity(engine, service.settings, sid)
    assert (activity["comments"], activity["people"], activity["anonymous"]) == (5, 2, 1)
    assert [(p["author_id"], p["count"]) for p in activity["top"]] == [("guest_1", 2), ("guest_2", 1)]
    assert session_people_counts(engine, [sid]) == {sid: 2}
    client, _ = _client(service)
    page = client.get(f"/recordings/{sid}/timeline?seg={seg.id}").text
    assert EXTERNAL_RAW_AUTHOR not in page
    assert 'おはよー<span class="au">視聴者A<span class="id">@guest_1</span>' in page
    assert "上位2</span>" in page and "author=guest_1&amp;author_mode=id_exact" in page
    found = client.get("/search", params={"session_id": sid, "author": "@guest_1", "author_mode": "id_exact"})
    assert "おはよー" in found.text and "またね" in found.text and "別人" not in found.text
    assert EXTERNAL_RAW_AUTHOR not in client.get("/search", params={"session_id": sid}).text
    overview = client.get(f"/recordings/{sid}").text
    assert "2人（匿名 1件）" in overview and "author=guest_2&amp;author_mode=id_exact" in overview
    ass = Path(_process(service, seg.id).ass_path).read_text(encoding="utf-8-sig")
    assert ass.count("@guest_1") == 2 and EXTERNAL_RAW_AUTHOR not in ass
    assert path.read_text(encoding="utf-8") == text


def test_extended_timeline_shows_external_author_once_even_without_body(env):
    service, engine, _, profile, _, hdd = env
    video = _video(hdd)
    video.with_suffix(".comment.srt").write_text(
        COMMENT_SRT.replace("こんにちは", "(視聴者A | @guest_1)"), encoding="utf-8",
    )
    sid = _import(service, video, "reference", profile_id=profile)["session_id"]
    _, seg = _session(engine, sid)
    _process(service, seg.id)
    assert service.subtitles._run_extended_ass_for_segment(seg.id)["ass_state"] == "completed"
    client, _ = _client(service)
    page = client.get(f"/recordings/{sid}/timeline?seg={seg.id}&view=extended").text
    assert 'コメント</span><span class="au">視聴者A<span class="id">@guest_1</span>' in page
    assert "(視聴者A | @guest_1)" not in page and EXTERNAL_RAW_AUTHOR not in page


def test_comment_txt_requires_a_recording_start_and_skips_bad_timestamps():
    parse = external_videos.parse_comment_txt
    assert parse("[2021/04/22 23:59:55] 個人メモ")[0] == []
    assert parse(COMMENT_TXT.replace("04月", "13月"))[0] == []
    events, skipped = parse(COMMENT_TXT + "[2021/04/23 25:00:00] 不正\n[2021/04/22 23:59:49] 開始前\n")
    assert events == [(5000, "こんばんは", "user_1"), (22000, "一行目 二行目🥲", "c:user_2")]
    assert skipped == 2
    events, _ = parse(COMMENT_TXT + (
        "[2021/04/23 0:00:13] 本文（笑） (@Guest.3)\n"
        "[2021/04/23 0:00:14] 括弧（補足）\n"
        "[2021/04/23 0:00:15] IDなし\n"
    ))
    assert events[-3:] == [(23000, "本文（笑）", "Guest.3"), (24000, "括弧（補足）", None), (25000, "IDなし", None)]


@pytest.mark.parametrize("mode", ["reference", "managed"])
def test_same_stem_txt_import_preserves_comments_timing_and_original(env, mode):
    service, engine, _recording, _profile, _thin, hdd = env
    video = _video(hdd, "配信A（2021年04月22日23時59分50秒）.mp4")
    txt = video.with_suffix(".TXT")
    txt.write_text(COMMENT_TXT, encoding="utf-8-sig")
    before = _sha(txt)
    item = service.external.inspect(video, storage_mode=mode)
    source = item["comment_source"]
    assert (source["name"], source["kind"], source["count"], source["skipped"]) == (txt.name, "txt", 2, 0)
    result = _import(service, video, mode)
    sess, seg = _session(engine, result["session_id"])
    with engine.connect() as connection:
        rows = connection.execute(sa.select(comments).where(comments.c.session_id == sess.id).order_by(comments.c.id)).all()
    assert [(r.recording_offset_ms, r.body, r.author_id, r.author_name) for r in rows] == [
        (5000, "こんばんは", "user_1", None), (22000, "一行目 二行目🥲", "c:user_2", None),
    ]
    assert rows[1].posted_at == "2021-04-22T15:00:12+00:00"
    ass = Path(_process(service, seg.id).ass_path).read_text(encoding="utf-8-sig")
    assert "こんばんは (@user_1)" in ass and "二行目🥲 (@c:user_2)" in ass and "ライブURL" not in ass
    service.external.remove(sess.id, mode="unregister" if mode == "reference" else "delete_copy")
    assert _sha(txt) == before


def test_txt_viewer_names_use_latest_non_anonymous_comment_on_same_service(env):
    service, engine, _recording, _profile, _thin, hdd = env
    with engine.begin() as conn:
        for i, (uid, name, anonymous) in enumerate([
            ("user_1", "旧表示名", False), ("USER_1", "視聴者A", False), ("user_1", "匿名コメント", True),
            ("c:tw123", "共有IDの名前", False), ("c:user_2", "匿名の名前", True),
        ]):
            conn.execute(comments.insert().values(
                session_id=NORMAL_SESSION, event_id=f"past-{i}", body="過去", author=name,
                author_id=uid, author_name=name, is_anonymous=anonymous, received_at=f"2026-12-04T00:00:0{i}+00:00",
            ))
    video = _video(hdd)
    video.with_suffix(".txt").write_text(COMMENT_TXT + "[2021/04/23 0:00:13] 匿名投稿（c:tw123）\n", encoding="utf-8")
    session_id = _import(service, video, "reference")["session_id"]
    with engine.connect() as conn:
        rows = conn.execute(sa.select(comments).where(comments.c.session_id == session_id).order_by(comments.c.id)).all()
    assert [(r.body, r.author_id, r.author_name, r.is_anonymous) for r in rows] == [
        ("こんばんは", "user_1", "視聴者A", False), ("一行目 二行目🥲", "c:user_2", None, False),
        ("匿名投稿", "c:tw123", None, True),
    ]
    client, _ = _client(service)
    found = client.get("/search", params={"session_id": session_id, "author": "@user_1", "author_mode": "id_exact"})
    assert "こんばんは" in found.text and "視聴者A" in found.text and "二行目" not in found.text
    by_name = client.get("/search", params={"session_id": session_id, "author": "視聴者A", "author_mode": "name"})
    assert "こんばんは" in by_name.text and "@user_1" in by_name.text
    by_id = client.get("/search", params={"session_id": session_id, "author": "c:user_2", "author_mode": "id_exact"})
    assert "二行目" in by_id.text and "@c:user_2" in by_id.text and "投稿者不明" not in by_id.text
    timeline = client.get(f"/recordings/{session_id}/timeline?seg=all").text
    assert "視聴者A" in timeline and "@c:user_2" in timeline and "共有IDの名前" not in timeline
    seg = _session(engine, session_id)[1]
    ass = Path(_process(service, seg.id).ass_path).read_text(encoding="utf-8-sig")
    assert "こんばんは (視聴者A | @user_1)" in ass and "匿名投稿 (匿名コメント | @c:tw123)" in ass
    for host in ("www.tiktok.com", "twitcasting.tv.invalid"):
        other = _video(hdd, host + ".mp4")
        other.with_suffix(".txt").write_text(COMMENT_TXT.replace("twitcasting.tv", host), encoding="utf-8")
        other_id = _import(service, other, "reference")["session_id"]
        with engine.connect() as conn:
            assert conn.execute(sa.select(comments.c.author_name).where(
                comments.c.session_id == other_id, comments.c.author_id == "user_1",
            )).scalar_one() is None


def test_comment_txt_selection_and_opt_out(env):
    service, engine, _recording, _profile, _thin, hdd = env
    video = _video(hdd)
    txt = video.with_suffix(".txt")
    txt.write_text("メモ", encoding="utf-8")
    video.with_name(video.stem + "_other.txt").write_text(COMMENT_TXT, encoding="utf-8")
    assert service.external.inspect(video, storage_mode="managed")["comment_source"] is None
    txt.write_text(COMMENT_TXT, encoding="utf-8")
    video.with_suffix(".ass").write_text(LIVERECORDER_ASS, encoding="utf-8")
    assert service.external.inspect(video, storage_mode="managed")["comment_source"]["kind"] == "txt"
    result = _import(service, video, "managed", import_comments=False)
    assert _session(engine, result["session_id"])[0].comment_saved == 0
    video.with_name(video.stem + "_comment.srt").write_text(COMMENT_SRT, encoding="utf-8")
    assert service.external.inspect(video, storage_mode="managed")["comment_source"]["kind"] == "srt"


# ------------------------------------------------------------------ T01/T02/T04 同じ処理経路・拡張ASS
def test_ass_recording_header_uses_segment_clock_and_safe_broadcast_fields(env):
    service, engine, _recording, _profile, _thin, _hdd = env
    with engine.begin() as conn:
        conn.execute(broadcasts.update().values(title="夜の配信\r\n[Events]\nDialogue: 偽物"))
        conn.execute(segments.update().values(wall_ended_at="2026-12-04T00:02:03+00:00"))
    result = service.subtitles.run_ass_for_segment(SEGMENT)
    assert result["ass_state"] == "completed"
    text = Path(_segment(engine, SEGMENT).ass_path).read_text(encoding="utf-8-sig")
    assert text.startswith("[Script Info]\nScriptType: v4.00+\n")
    assert text.count("\n[Events]\n") == 1 and "\nDialogue: 偽物" not in text
    header = text.partition("[V4+ Styles]")[0]
    assert "Title: 夜の配信" in header
    assert "; Platform: TwitCasting\n; Streamer: 配信者A\n; Streamer-ID: @streamer-s2\n" in header
    assert "; Recording-Start: 2026-12-04T09:00:00+09:00\n" in header
    assert "; Recording-End: 2026-12-04T09:02:03+09:00\n" in header
    assert "; Duration: 00:02:00\n; Timezone: Asia/Tokyo\n; Source: recording\n; Date-Source: first_write_observed\n" in header


def test_both_ass_headers_keep_imported_metadata_without_original_txt(env):
    service, engine, _recording, profile, _thin, hdd = env
    video = _video(hdd, "配信（2021年04月22日23時59分50秒）.mp4")
    txt = video.with_suffix(".txt")
    txt.write_text(COMMENT_TXT.replace("配信者A", "録画時の名前 result_kind=partial"), encoding="utf-8")
    result = _import(service, video, "managed", profile_id=profile, air_date="2021-04-22 23:59:50")
    sess, seg = _session(engine, result["session_id"])
    txt.rename(hdd / "別の場所.txt")
    path = Path(_process(service, seg.id).ass_path)
    standard = path.read_text(encoding="utf-8-sig")
    assert service.subtitles._run_extended_ass_for_segment(seg.id)["ass_state"] == "completed"
    extended = path.read_text(encoding="utf-8-sig")
    assert parse_extended_ass(extended)["header"]["result_kind"] == "completed"
    for text in (standard, extended):
        header = text.partition("[V4+ Styles]")[0]
        assert "Title: テスト配信\n" in header
        assert "; Platform: TwitCasting\n; Streamer: 録画時の名前 result_kind=partial\n; Streamer-ID: @sample\n" in header
        assert "; Recording-Start: 2021-04-22T23:59:50+09:00\n" in header
        assert "; Recording-End: 2021-04-23T00:05:30+09:00\n" in header
        assert "; Duration: 00:05:40\n; Timezone: Asia/Tokyo\n; Source: external\n; Date-Source: filename\n" in header
        assert "https://" not in header and str(hdd) not in header and sess.ended_at not in header


def test_reference_import_runs_the_normal_pipeline_and_keeps_originals(env, monkeypatch):
    service, engine, _recording, profile, _thin, hdd = env
    video = _video(hdd)
    comment_srt = hdd / "2026-12-20_配信A_comment.srt"
    comment_srt.write_text(COMMENT_SRT, encoding="utf-8")
    old_ass = hdd / "2026-12-20_配信A_extended.ass"
    old_ass.write_text(LIVERECORDER_ASS, encoding="utf-8")
    speech_srt = hdd / "2026-12-20_配信A_speech.srt"
    speech_srt.write_text("1\n00:00:01,000 --> 00:00:03,000\n旧版の発話\n", encoding="utf-8")
    before = {p: _sha(p) for p in (video, comment_srt, old_ass, speech_srt)}

    item = service.external.inspect(video, storage_mode="reference")
    assert item["comment_source"]["kind"] == "srt" and item["comment_source"]["count"] == 2  # コメントSRTを優先
    assert {"2026-12-20_配信A_extended.ass", "2026-12-20_配信A_speech.srt"} == set(item["existing_subtitles"])
    assert item["collision"] is False  # 動画名.ass は無い（_extended.ass は別名）

    result = _import(service, video, "reference", profile_id=profile)
    sess, seg = _session(engine, result["session_id"])
    assert (sess.origin, sess.storage_mode, sess.mode, sess.broadcast_id) == ("external", "reference", "external", None)
    assert sess.speaker_profile_id == profile and sess.started_at_known and seg.temporary_path is None
    with engine.connect() as connection:
        rows = connection.execute(sa.select(comments).where(comments.c.session_id == sess.id).order_by(comments.c.id)).all()
        assert connection.scalar(sa.select(sa.func.count()).select_from(streamers)) == 2  # 架空のアカウントは作らない
        assert connection.scalar(sa.select(sa.func.count()).select_from(broadcasts)) == 1
    assert [(r.body, r.recording_offset_ms) for r in rows] == [("こんにちは", 10_000), ("二行目 続き", 65_500)]
    assert rows[0].posted_at.startswith("2026-12-19T15:00:10")  # 2026-12-20 00:00 JST + 10秒

    row = _process(service, seg.id)
    assert row.speech_state == "completed" and row.ass_kind == "standard"
    target = video.with_name(video.stem + ".ass")
    assert Path(row.ass_path) == target and target.is_file()
    assert "; Recording-Start: 2026-12-20\n; Recording-End: unknown\n" in target.read_text(encoding="utf-8-sig")
    assert "こんにちは" in target.read_text(encoding="utf-8-sig") and "旧版の発話" not in target.read_text(encoding="utf-8-sig")

    # 同じ登録済みプロファイルで、通常の録画と同じ拡張ASSの自動生成まで進む（放送・コメントの有無に依存しない）
    assert row.ass_state == "pending" and row.ass_attempt_kind == "extended"
    assert service.subtitles._run_extended_ass_for_segment(seg.id)["ass_state"] == "completed"
    published = _segment(engine, seg.id)
    assert published.ass_kind == "extended" and json.loads(published.ass_published_snapshot_json)["selection_mode"] == "auto"
    # 原本・入力コメント・既存字幕は読み取り専用（バイト単位で不変）
    assert {p: _sha(p) for p in before} == before


def test_extended_ass_with_unknown_account_and_no_comments(env, monkeypatch):
    service, engine, _recording, profile, _thin, hdd = env
    video = _video(hdd, "配信日不明.mp4")
    result = _import(service, video, "managed", profile_id=profile)
    sess, seg = _session(engine, result["session_id"])
    assert sess.started_at_known is False  # ファイル名に日付が無い→更新日時を配信日にしない
    assert sess.comment_state == "complete" and sess.comment_saved == 0
    assert Path(seg.path).parent.name == "日付不明" and Path(seg.path) != video
    row = _process(service, seg.id)
    assert row.ass_attempt_kind == "extended" and row.ass_state == "pending"
    assert service.subtitles._run_extended_ass_for_segment(seg.id)["ass_state"] == "completed"
    assert _segment(engine, seg.id).ass_kind == "extended"
    header = Path(row.ass_path).read_text(encoding="utf-8-sig").partition("[V4+ Styles]")[0]
    assert "; Recording-Start: unknown\n; Recording-End: unknown\n" in header
    assert "; Date-Source: unknown\n" in header and "media_zero_utc=unknown" in header
    assert "; Streamer: 配信者A\n" in header and sess.started_at not in header
    assert not video.with_name(video.stem + ".ass").exists()  # 管理コピーの字幕は録画先に置き、原本の隣に出さない


def test_standard_ass_is_kept_when_the_registration_is_insufficient(env, monkeypatch):
    service, engine, _recording, _profile, thin, hdd = env
    video = _video(hdd)
    unassigned = _import(service, _video(hdd, "未割当.mp4"), "reference")
    result = _import(service, video, "reference", profile_id=thin)
    for session_id in (unassigned["session_id"], result["session_id"]):
        _sess, seg = _session(engine, session_id)
        row = _process(service, seg.id)
        # 登録不足・配信者なしでは拡張ASSを待機にせず、標準ASSを公開したまま残す
        assert (row.ass_kind, row.ass_state, row.ass_attempt_kind) == ("standard", "completed", "standard")
        assert Path(row.ass_path).is_file()
    state = service.voices.segment_state(_session(engine, unassigned["session_id"])[1].id)
    assert state["profile_id"] is None and state["status"]["state"] != "ready"


def test_unsynced_comments_are_not_overlaid_on_speech(env):
    service, engine, _recording, profile, _thin, hdd = env
    video = _video(hdd)
    (hdd / "2026-12-20_配信A_comment.srt").write_text(COMMENT_SRT, encoding="utf-8")
    result = _import(service, video, "reference", profile_id=profile, comment_basis="unsynced")
    sess, seg = _session(engine, result["session_id"])
    assert sess.comment_state == "unsynced"
    with engine.connect() as connection:
        rows = connection.execute(sa.select(comments).where(comments.c.session_id == sess.id)).all()
    assert {r.received_at for r in rows} == {UNSYNCED_INSTANT}
    row = _process(service, seg.id)
    text = Path(row.ass_path).read_text(encoding="utf-8-sig")
    assert "こんにちは" not in text and "二行目" not in text and Path(row.ass_path).is_file()


def test_uniform_sync_offset_shifts_comments(env):
    service, engine, _recording, profile, _thin, hdd = env
    video = _video(hdd)
    (hdd / "2026-12-20_配信A_comment.srt").write_text(COMMENT_SRT, encoding="utf-8")
    result = _import(service, video, "reference", profile_id=profile, sync_offset_ms=-2000)
    _sess, seg = _session(engine, result["session_id"])
    assert seg.sync_offset_ms == -2000


# ------------------------------------------------------------------ 取り込み前の確認・拒否
def test_reference_registration_refuses_non_ntfs(env, monkeypatch):
    service, engine, _recording, profile, _thin, hdd = env
    video = _video(hdd)

    def refuse(path):
        raise ValueError("管理領域にはWindowsローカルNTFSが必要です")

    monkeypatch.setattr(external_videos, "require_ntfs", refuse)
    item = service.external.inspect(video, storage_mode="reference")
    assert item["blockers"] == [external_videos.REFERENCE_REQUIRES_NTFS]
    result = service.external.import_now({"path": str(video), "profile_id": profile}, "reference")
    assert result["state"] == "failed" and "NTFS" in result["reason"]
    with engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(sessions).where(sessions.c.origin == "external")) == 0
    # 管理コピーは録画先のNTFS確認だけで、元のドライブの形式を問わない
    assert service.external.inspect(video, storage_mode="managed")["blockers"] == []


def test_duplicates_collisions_and_unmanaged_ass(env):
    service, engine, _recording, profile, _thin, hdd = env
    video = _video(hdd)
    unmanaged = video.with_name(video.stem + ".ass")
    unmanaged.write_text("利用者のASS", encoding="utf-8")
    item = service.external.inspect(video, storage_mode="reference")
    assert item["collision"] is True and item["warnings"]
    refused = service.external.import_now({"path": str(video)}, "reference")
    assert refused["state"] == "failed" and "出力衝突" in refused["reason"]
    result = _import(service, video, "reference", profile_id=profile, accept_collision=True)
    _sess, seg = _session(engine, result["session_id"])
    row = _process(service, seg.id)
    # 既存の未管理ファイルは公開せず、置換もしない。理由を字幕に残す
    assert unmanaged.read_text(encoding="utf-8") == "利用者のASS"
    assert row.ass_state == "failed" and row.ass_error == "動画と同じ名前のASSが既にあるため公開しませんでした（既存の字幕は変更していません）"
    assert service.external.inspect(video, storage_mode="reference")["blockers"] == ["この動画は取り込み済みです"]


# ------------------------------------------------------------------ T06 競合
def test_profile_change_during_processing_blocks_stale_extended_ass(env):
    service, engine, _recording, profile, thin, hdd = env
    result = _import(service, _video(hdd), "reference", profile_id=profile)
    _sess, seg = _session(engine, result["session_id"])
    row = _process(service, seg.id)
    assert row.ass_attempt_kind == "extended" and row.ass_state == "pending"
    with engine.begin() as connection:  # 待機中に配信者の指定を差し替える
        connection.execute(sessions.update().where(sessions.c.id == result["session_id"]).values(speaker_profile_id=thin))
    outcome = service.subtitles._run_extended_ass_for_segment(seg.id)
    assert outcome["ass_state"] == "blocked"
    after = _segment(engine, seg.id)
    assert after.ass_kind == "standard" and Path(after.ass_path).is_file()  # 公開済みの標準版を保持


def test_video_replaced_during_processing_publishes_nothing(env):
    service, engine, _recording, profile, _thin, hdd = env
    video = _video(hdd)
    result = _import(service, video, "reference", profile_id=profile)
    _sess, seg = _session(engine, result["session_id"])
    pipe = service.subtitles

    def replace_then_transcribe(*_args):
        video.unlink()
        video.write_bytes(b"another-video")
        return "completed", CUES, ""

    pipe.transcribe_fn = replace_then_transcribe
    pipe._start_speech_or_wait(seg.id)
    row = _segment(engine, seg.id)
    assert row.speech_state != "completed" and not row.ass_path
    assert not video.with_name(video.stem + ".ass").exists()


# ------------------------------------------------------------------ T09 除外・削除
def test_exclusions_from_retention_migration_and_archive_delete(env, monkeypatch):
    service, engine, _recording, profile, _thin, hdd = env
    video = _video(hdd)
    ref = _import(service, video, "reference", profile_id=profile)["session_id"]
    managed = _import(service, _video(hdd, "2026-12-19_配信A.mp4"), "managed", profile_id=profile)["session_id"]
    old = "2000-01-01T00:00:00+00:00"
    with engine.begin() as connection:
        connection.execute(sessions.update().where(sessions.c.origin == "external").values(ended_at=old))
        connection.execute(sessions.update().where(sessions.c.id == NORMAL_SESSION).values(ended_at=old))
    settings = service.settings
    control = service.target.control
    control.mkdir(parents=True, exist_ok=True)
    # 自動削除（保持期間）を有効にしても、外部動画は候補に入らない
    settings["storage"]["auto_delete_enabled"] = True
    settings["storage"]["archive_retention_days"] = 1
    removed: list[str] = []
    import live_recorder_windows.maintenance as maintenance

    monkeypatch.setattr(maintenance, "delete_archive", lambda engine_, control_, sid, **kw: removed.append(sid))
    monkeypatch.setattr(maintenance, "check_retention_approval", lambda *_a: (True, ""))
    run_retention_sweep(engine, control, settings, active_session_ids=set())
    assert ref not in removed and managed not in removed and NORMAL_SESSION in removed
    monkeypatch.undo()
    # 保存先移行の対象にも入らない（原本は録画先の外にある）
    assert pending_count(engine, _recording) == 0
    # 録画の全体削除は外部動画に使えない（原本・管理コピーのどちらも消さない）
    with pytest.raises(RuntimeError, match="外部動画"):
        delete_archive(engine, control, ref, active_session_ids=set())
    assert video.is_file()


def test_unregister_keeps_original_and_delete_copy_removes_only_the_copy(env):
    service, engine, _recording, profile, _thin, hdd = env
    video = _video(hdd)
    ref = _import(service, video, "reference", profile_id=profile)["session_id"]
    copy_source = _video(hdd, "2026-12-19_配信A.mp4", b"another")
    managed = _import(service, copy_source, "managed", profile_id=profile)["session_id"]
    ref_seg = _session(engine, ref)[1]
    row = _process(service, ref_seg.id)
    ass = Path(row.ass_path)
    assert ass.is_file()
    # 方式と操作が合わない削除は拒否する
    with pytest.raises(external_videos.ExternalVideoError):
        service.external.remove(ref, mode="delete_copy")
    with pytest.raises(external_videos.ExternalVideoError):
        service.external.remove(managed, mode="unregister")
    # 処理中（待機中）の区間は削除できない
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == ref_seg.id).values(ass_state="pending"))
    with pytest.raises(external_videos.ExternalVideoError, match="生成中"):
        service.external.remove(ref, mode="unregister")
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == ref_seg.id).values(ass_state="completed"))
    service.external.remove(ref, mode="unregister")
    assert video.is_file() and video.read_bytes() == b"video-bytes" and not ass.exists()  # 原本は残り、生成字幕は片付く
    managed_path = Path(_session(engine, managed)[1].path)
    assert managed_path.is_file()
    service.external.remove(managed, mode="delete_copy")
    assert not managed_path.exists() and copy_source.is_file()  # 管理コピーだけを消し、原本は残す
    with engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(sessions).where(sessions.c.origin == "external")) == 0


def test_exported_speech_srt_of_reference_can_be_deleted_but_existing_one_is_kept(env):
    service, engine, _recording, profile, _thin, hdd = env
    client, headers = _client(service)
    for name, existing in (("2026-12-20_配信A.mp4", False), ("2026-12-19_配信A.mp4", True)):
        video = _video(hdd, name)
        target = video.with_name(video.stem + "_speech.srt")
        if existing:
            target.write_text("利用者の字幕", encoding="utf-8")
        seg_id = _session(engine, _import(service, video, "reference", profile_id=profile)["session_id"])[1].id
        _process(service, seg_id)
        url = f"/api/v1/segments/{seg_id}/speech-srt"
        client.post(url, json={}, headers=headers)
        generation = srt_generation(_segment(engine, seg_id), "speech")
        assert target.is_file()
        if existing:  # 本アプリが作っていないSRTは出力でも上書きせず、削除の対象にもならない
            assert generation is None and target.read_text(encoding="utf-8") == "利用者の字幕"
        else:
            deleted = client.request("DELETE", url, json={"generation": generation}, headers=headers)
            assert deleted.status_code == 200 and deleted.json()["removed"] and not target.exists()
        assert video.read_bytes() == b"video-bytes"


def test_unregister_can_keep_generated_subtitles(env):
    service, engine, _recording, profile, _thin, hdd = env
    video = _video(hdd)
    ref = _import(service, video, "reference", profile_id=profile)["session_id"]
    row = _process(service, _session(engine, ref)[1].id)
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.session_id == ref).values(ass_state="completed"))
    service.external.remove(ref, mode="unregister", keep_subtitles=True)
    assert Path(row.ass_path).is_file() and video.is_file()


# ------------------------------------------------------------------ T10 優先度・再起動
def test_external_work_runs_after_new_recording_postprocessing(env):
    service, engine, _recording, profile, _thin, hdd = env
    ext = _import(service, _video(hdd), "reference", profile_id=profile)["session_id"]
    pipe = service.subtitles
    while not pipe._queue.empty():
        pipe._queue.get_nowait()
    pipe._queued.clear()
    ext_seg = _session(engine, ext)[1].id
    assert pipe._enqueue("speech", ext_seg)
    assert pipe._enqueue("speech", SEGMENT)  # 後から入った通常録画の後処理
    first = pipe._queue.get_nowait()
    second = pipe._queue.get_nowait()
    assert (first[3], second[3]) == (SEGMENT, ext_seg) and first[0] < second[0]


def test_restart_recovers_pending_external_and_does_not_redo_completed(env):
    service, engine, _recording, profile, _thin, hdd = env
    first = _import(service, _video(hdd), "reference", profile_id=profile)["session_id"]
    second = _import(service, _video(hdd, "2026-12-19_配信A.mp4"), "reference", profile_id=profile)["session_id"]
    pipe = service.subtitles
    done = _session(engine, first)[1].id
    _process(service, done)
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == done).values(ass_state="completed"))
    while not pipe._queue.empty():
        pipe._queue.get_nowait()
    pipe._queued.clear()
    pipe.recover_pending()
    queued = {item[3] for item in list(pipe._queue.queue)}
    assert _session(engine, second)[1].id in queued and done not in queued


# ------------------------------------------------------------------ 一括再生成
def test_bulk_regeneration_plan_and_manual_protection(env):
    service, engine, _recording, profile, _thin, hdd = env
    ids = []
    for name in ("2026-12-20_配信A.mp4", "2026-12-19_配信A.mp4", "2026-12-18_配信A.mp4"):
        session_id = _import(service, _video(hdd, name, name.encode()), "reference", profile_id=profile)["session_id"]
        seg = _session(engine, session_id)[1]
        _process(service, seg.id)
        ids.append(seg.id)
    # 1件目を手動版にし、2件目を標準ASSのみ（自動拡張を待たずに完了）に揃える
    service.subtitles._run_extended_ass_for_segment(ids[0])
    snapshot = json.loads(_segment(engine, ids[0]).ass_published_snapshot_json)
    snapshot["selection_mode"] = "manual"
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == ids[0]).values(
            ass_published_snapshot_json=json.dumps(snapshot),
        ))
        connection.execute(segments.update().where(segments.c.id == ids[1]).values(
            ass_state="completed", ass_attempt_kind="standard",
        ))
        connection.execute(segments.update().where(segments.c.id == ids[2]).values(
            ass_state="completed", ass_attempt_kind="standard", speech_cue_count=0,
        ))
    plan = service.external.regeneration_plan(profile, "standard_only")
    assert [t["segment_id"] for t in plan["targets"]] == [ids[1]]
    reasons = {e["segment_id"]: e["reason"] for e in plan["excluded"]}
    assert reasons[ids[2]] == "確定した発話がありません"
    assert "標準ASS" in reasons[ids[0]] or "手動" in reasons[ids[0]]
    # 手動版は既定で対象外。含めるには上書きの確認が要る
    stale = service.external.regeneration_plan(profile, "stale_profile", include_manual=True)
    assert ids[0] not in {t["segment_id"] for t in stale["targets"]}  # 現在と同じ版なので対象外
    with pytest.raises(external_videos.ExternalVideoError, match="確認"):
        service.external.start_regeneration(profile, "standard_only", include_manual=True)
    generation_before = _segment(engine, ids[1]).transcript_generation
    assert generation_before
    transcribe_calls = []
    service.subtitles.transcribe_fn = lambda *a: transcribe_calls.append(a) or ("completed", CUES, "")
    started = service.external.start_regeneration(profile, "standard_only")
    assert started["accepted"] == [ids[1]]
    after = _segment(engine, ids[1])
    assert after.ass_attempt_kind == "extended" and after.ass_state == "pending"
    # 再文字起こしはしない（確定済みの発話を再利用する）
    assert after.speech_state == "completed" and after.transcript_generation == generation_before
    assert transcribe_calls == []


# ------------------------------------------------------------------ スキーマ・移行
def test_upgrade_0015_recovers_only_unparsed_external_authors(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    engine = open_database(path, 5000)
    body = "一言 (視聴者 (初見) | @guest.1)"
    with engine.begin() as conn:
        for origin in ("recording", "external"):
            conn.execute(sessions.insert().values(
                id=origin, origin=origin, started_at="2026-12-01T00:00:00+00:00",
                recording_state="valid", comment_state="unsynced",
            ))
            for i, line in enumerate([body, "次 (@guest.1)", "匿名 (匿名コメント#12)", "補足 (笑)", body]):
                conn.execute(comments.insert().values(
                    session_id=origin, event_id=f"external-{i}", received_at=UNSYNCED_INSTANT, recording_offset_ms=i,
                    body=line, author=EXTERNAL_RAW_AUTHOR if i != 4 else "既知", author_id="known" if i == 4 else None,
                ))
        conn.exec_driver_sql("UPDATE alembic_version SET version_num='0015'")
    engine.dispose()
    for _ in range(2):
        engine = open_database(path, 5000)
        with engine.connect() as conn:
            rows = conn.execute(sa.select(comments).order_by(comments.c.id)).all()
            assert len(rows) == 10 and rows[0].body == body and rows[0].author_id is None
            assert (rows[5].body, rows[5].author_name, rows[5].author_id) == ("一言", "視聴者 (初見)", "guest.1")
            assert (rows[6].body, rows[6].author_name, rows[6].author_id) == ("次", None, "guest.1")
            assert rows[7].is_anonymous and rows[7].anonymous_number == 12
            assert rows[8].body == "補足 (笑)" and rows[9].body == body and rows[9].author_id == "known"
            assert all(row.received_at == UNSYNCED_INSTANT and row.recording_offset_ms == i % 5 for i, row in enumerate(rows))
        assert session_people_counts(engine, ["external"]) == {"external": 2}
        engine.dispose()


def test_schema_upgrade_from_0014_keeps_rows_and_is_idempotent(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    engine = open_database(path, 5000)
    with engine.begin() as connection:
        connection.execute(broadcasts.insert().values(platform="twitcasting", external_id="b1", account="acc", title="t"))
        connection.execute(sessions.insert().values(
            id="s" * 32, broadcast_id=1, started_at="2026-12-01T00:00:00+00:00", recording_state="valid",
            comment_state="complete",
        ))
        connection.execute(segments.insert().values(
            id="g" * 32, session_id="s" * 32, state="valid", temporary_path="C:/rec/x.part", path="C:/rec/x.mp4",
        ))
        connection.execute(comments.insert().values(
            session_id="s" * 32, event_id="e1", received_at="2026-12-01T00:00:01+00:00", author="a", body="こんにちは",
        ))
    engine.dispose()
    # 0014 相当の専用DBで、既存行を保持してメタデータ列を追加する。
    with closing(sqlite3.connect(path)) as raw:
        raw.execute("ALTER TABLE sessions DROP COLUMN external_metadata")
        raw.execute("UPDATE alembic_version SET version_num='0014'")
        raw.commit()
    engine = open_database(path, 5000)
    with engine.connect() as connection:
        assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == SCHEMA_REVISION == "0016"
        row = connection.execute(sa.select(sessions)).one()
        assert row.external_metadata is None
        assert (row.broadcast_id, row.origin, row.started_at_known) == (1, "recording", True)
        assert connection.scalar(sa.select(segments.c.temporary_path)) == "C:/rec/x.part"
        assert connection.scalar(sa.select(comments.c.body)) == "こんにちは"
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    engine.dispose()


def test_speaker_profile_delete_clears_external_assignment(env):
    service, engine, _recording, profile, _thin, hdd = env
    session_id = _import(service, _video(hdd), "reference", profile_id=profile)["session_id"]
    service.voices.delete(profile)
    assert _session(engine, session_id)[0].speaker_profile_id is None
    with engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(speaker_profiles).where(speaker_profiles.c.id == profile)) == 0


def test_service_wires_the_external_videos_service(env):
    service = env[0]
    assert isinstance(service.external, ExternalVideos)


# ------------------------------------------------------------------ 画面・API
def _client(service):
    from fastapi.testclient import TestClient

    return TestClient(service.app, base_url="http://127.0.0.1:18431"), {"X-CSRF-Token": service.csrf}


def test_import_page_scan_and_import_api(env):
    service, engine, _recording, profile, _thin, hdd = env
    client, headers = _client(service)
    page = client.get("/recordings/import")
    assert page.status_code == 200 and "外部動画を取り込む" in page.text and "原本を参照" in page.text
    _video(hdd, "2026-12-20_配信A.mp4")
    sub = hdd / "sub"
    sub.mkdir()
    _video(sub, "配信日不明.mp4", b"x")
    dated = _video(sub, "配信B（2021年04月23日02時44分16秒）.mp4")
    (hdd / "2026-12-20_配信A_comment.srt").write_text(COMMENT_SRT, encoding="utf-8")
    shallow = client.post("/api/v1/external-videos/scan", headers=headers, json={
        "folder": str(hdd), "recursive": False, "storage_mode": "reference",
    })
    assert shallow.status_code == 200 and [i["name"] for i in shallow.json()["items"]] == ["2026-12-20_配信A.mp4"]
    scanned = client.post("/api/v1/external-videos/scan", headers=headers, json={
        "folder": str(hdd), "recursive": True, "storage_mode": "reference",
    }).json()
    names = {i["name"]: i for i in scanned["items"]}
    assert set(names) == {"2026-12-20_配信A.mp4", "配信日不明.mp4", dated.name}
    assert names[dated.name]["air_date_known"] and names[dated.name]["air_date"] == "2021-04-23T02:44:16"
    assert names["配信日不明.mp4"]["air_date"] is None and names["2026-12-20_配信A.mp4"]["comment_source"]["count"] == 2
    # 画面の値は信用せず、既定の外の項目・不正な型は拒否する
    bad = client.post("/api/v1/external-videos/import", headers=headers, json={
        "storage_mode": "reference", "items": [{"path": str(hdd / "x.mp4"), "unexpected": 1}],
    })
    assert bad.status_code == 422
    started = client.post("/api/v1/external-videos/import", headers=headers, json={
        "storage_mode": "reference",
        "items": [
            {"path": names["2026-12-20_配信A.mp4"]["path"], "profile_id": profile},
            {"path": str(dated), "air_date": names[dated.name]["air_date"]},
        ],
    })
    assert started.status_code == 202
    service.external.wait_idle()
    status = client.get("/api/v1/external-videos/import").json()
    assert status["state"] == "completed" and status["results"][0]["state"] == "done"
    sess, seg = _session(engine, status["results"][1]["session_id"])
    assert sess.started_at == seg.started_at == "2021-04-22T17:44:16+00:00"
    # CSRFなしの変更は拒否される
    assert client.post("/api/v1/external-videos/scan", json={"folder": str(hdd), "recursive": True, "storage_mode": "reference"}).status_code in (401, 403)


def test_browser_external_platform_import_edit_and_regular_search(tmp_path, browser_port, monkeypatch):
    from playwright.sync_api import Error, expect, sync_playwright

    from test_review_b_fixes import _serve

    service, engine, _ = _make_service(tmp_path, browser_port)
    service.external.probe_fn = lambda _path: 340_000
    service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
    _fake_media(monkeypatch)
    profile = service.voices.create(None, _add_streamer(engine))
    folder = tmp_path / "input"
    folder.mkdir()
    _video(folder).with_suffix(".txt").write_text(COMMENT_TXT, encoding="utf-8")
    server, thread = _serve(service)
    try:
        with sync_playwright() as playwright:
            for channel in ("chrome", "msedge", None):
                try:
                    browser = playwright.chromium.launch(channel=channel)
                    break
                except Error:
                    continue
            else:
                pytest.skip("No Chromium browser available")
            page = browser.new_page(viewport={"width": 1280, "height": 850})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            base = f"http://127.0.0.1:{browser_port}"
            page.goto(base + "/recordings/import")
            page.locator("#imp-folder").fill(str(folder))
            page.locator("#imp-scan").click()
            source = page.locator("#imp-rows").get_by_role("combobox", name="配信サービス")
            expect(source).to_have_value("twitcasting")
            source.select_option("tiktok")
            page.locator("#imp-start").click()
            expect(page.locator(".imp-result-ok")).to_be_visible()
            sid = service.external.job_status()["results"][0]["session_id"]
            sess, seg = _session(engine, sid)
            assert sess.external_metadata["platform"] == "tiktok"
            _process(service, seg.id)
            page.goto(f"{base}/recordings/{sid}")
            page.locator("#external-profile").click()
            form = page.locator("#external-profile-form")
            expect(form.locator('[name="platform"]')).to_have_value("tiktok")
            form.locator('[name="platform"]').select_option("twitcasting")
            form.locator('[name="profile_id"]').select_option(profile)
            form.locator('[type="submit"]').click()
            expect(page.locator(".rmeta")).to_contain_text("ツイキャス")
            page.goto(f"{base}/streamers/profiles/{profile}")
            expect(page.locator("#pn-reg .reg")).to_have_count(2)
            page.set_viewport_size({"width": 390, "height": 800})
            expect(page.locator("#pn-reg")).to_be_visible()
            assert page.locator("#pn-reg").evaluate("el => el.scrollWidth <= el.clientWidth")
            page.locator("#pn-reg .reg").filter(has_text="user_1").click()
            expect(page.locator(".groups")).to_contain_text("こんばんは")
            expect(page.locator('[name="account"]')).to_have_value(f"profile/{profile}")
            assert not errors
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        service.voices.stop()
        engine.dispose()


def test_browser_import_status_shows_finished_result_once(tmp_path, browser_port):
    from playwright.sync_api import Error, expect, sync_playwright

    from test_review_b_fixes import _serve

    service, engine, _ = _make_service(tmp_path, browser_port)
    folder = tmp_path / "input"
    folder.mkdir()
    _video(folder)

    def job(job_id, state):
        results = [{"path": "C:/in/前回.mp4", "state": "failed", "reason": "動画が空です"}]
        service.external._job = {
            "id": job_id, "state": state, "storage_mode": "reference", "total": 2, "done": 1, "results": results, "cancel": False,
        }

    server, thread = _serve(service)
    try:
        with sync_playwright() as playwright:
            for channel in ("chrome", "msedge", None):
                try:
                    browser = playwright.chromium.launch(channel=channel)
                    break
                except Error:
                    continue
            else:
                pytest.skip("No Chromium browser available")
            page = browser.new_page(viewport={"width": 1280, "height": 850})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            url = f"http://127.0.0.1:{browser_port}/recordings/import"
            status_api = "**/api/v1/external-videos/import"
            step, progress, cancel = (page.locator(s) for s in ("#imp-progress-step", "#imp-progress", "#imp-cancel"))

            def scan():
                page.locator("#imp-folder").fill(str(folder))
                page.locator("#imp-scan").click()
                expect(page.locator("#imp-rows > li")).to_have_count(1)

            def reopen():
                with page.expect_response(status_api):
                    page.goto(url)

            # 実行中に開いても進捗を示し、中止できる。行を変えても二重に開始できない
            job("a" * 32, "running")
            reopen()
            expect(progress).to_contain_text("取り込み中")
            expect(cancel).to_be_visible()
            scan()
            expect(step).to_be_visible()
            page.locator("#imp-all").uncheck()
            page.locator("#imp-all").check()
            expect(page.locator("#imp-start")).to_be_disabled()
            # 進捗の取得に一度失敗しても、確認を続ける
            page.route(status_api, lambda route: route.abort(), times=1)
            page.wait_for_event("requestfailed")
            with page.expect_response("**/api/v1/external-videos/import/cancel"):
                cancel.click()
            assert service.external._job["cancel"] is True
            job("a" * 32, "cancelled")
            expect(progress).to_contain_text("中止しました", timeout=10000)
            expect(cancel).to_be_hidden()
            expect(page.locator("#imp-start")).to_be_enabled()

            # 表示済みの結果は、開き直すと出ない
            reopen()
            page.wait_for_timeout(300)
            expect(step).to_be_hidden()

            # 離れている間に終わった結果は一度だけ出し、「動画を探す」で消える
            job("b" * 32, "completed")
            reopen()
            expect(page.locator("#imp-results")).to_contain_text("動画が空です")
            scan()
            expect(step).to_be_hidden()
            reopen()
            page.wait_for_timeout(300)
            expect(step).to_be_hidden()

            # 実行中にアプリが再起動しても「取り込み中」のまま残らない
            job("c" * 32, "running")
            reopen()
            expect(cancel).to_be_visible()
            page.set_viewport_size({"width": 390, "height": 800})
            assert step.evaluate("el => el.scrollWidth <= el.clientWidth")
            page.screenshot(path=str(tmp_path / "import-status.png"), full_page=True)
            service.external._job = None
            expect(progress).to_contain_text("確認できなくなりました")
            expect(cancel).to_be_hidden()
            assert not errors
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        service.voices.stop()
        engine.dispose()

def test_scan_estimates_missing_times_only_on_request_and_imports_reviewed_value(env):
    service, engine, _recording, _profile, _thin, hdd = env
    client, headers = _client(service)
    unknown = _video(hdd, "配信.mp4")
    date_only = _video(hdd, "20200813.mp4")
    midnight = _video(hdd, "2026-07-27 00_00.mp4")
    exact = _video(hdd, "tiktok_@sample_20261118_014832_さぎょう_seg01.mp4")
    dotted = _video(hdd, "2024-10-04 22.29.30.mp4")
    dashed = _video(hdd, "tiktok_@sample_2026-11-08 23-13-11_720p_おはよう.mp4")
    # JST 8月14日00:01:00.500 から2分0.5秒を引くと前日23:59。
    modified = datetime(2020, 8, 13, 15, 1, 0, 500000, tzinfo=UTC).timestamp()
    for path in (unknown, date_only, midnight, exact):
        os.utime(path, (modified, modified))
    probes = []
    service.external.probe_fn = lambda path: probes.append(path) or 120_500
    url = "/api/v1/external-videos/scan"
    params = {"folder": str(hdd), "storage_mode": "managed"}
    assert client.post(url, headers=headers, json={**params, "estimate_air_date": "false"}).status_code == 422
    result = client.post(url, headers=headers, json=params).json()
    items = {item["name"]: item for item in result["items"]}
    assert not probes and items[unknown.name]["air_date"] is None
    assert items[date_only.name]["air_date"] == "2020-08-13T00:00:00"
    assert items[dotted.name]["air_date"] == "2024-10-04T22:29:30"
    assert items[dashed.name]["air_date"] == "2026-11-08T23:13:11"
    result = client.post(url, headers=headers, json={**params, "estimate_air_date": True}).json()
    items = {item["name"]: item for item in result["items"]}
    assert set(probes) == {unknown, date_only}
    assert items[midnight.name]["air_date"] == "2026-07-27T00:00:00"
    assert items[exact.name]["air_date"] == "2026-11-18T01:48:32"
    for path in (unknown, date_only):
        item = items[path.name]
        assert item["air_date"] == "2020-08-13T23:59:00" and item["air_date_known"] and item["air_date_estimated"]
    result = _import(service, unknown, "managed", air_date=items[unknown.name]["air_date"], air_date_estimated=True)
    sess, seg = _session(engine, result["session_id"])
    assert sess.started_at_known and sess.started_at == seg.started_at == "2020-08-13T14:59:00+00:00"
    assert "2020-08-13" in Path(seg.path).parts
    text = Path(_process(service, seg.id).ass_path).read_text(encoding="utf-8-sig")
    assert "; Date-Source: mtime-duration\n" in text
    assert "; Recording-End: 2020-08-14T00:01:00.500000+09:00\n" in text


def test_air_date_estimate_failure_keeps_filename_or_unknown(env):
    service, _engine, _recording, _profile, _thin, hdd = env
    _video(hdd, "20200813.mp4")
    _video(hdd, "不明.mp4")

    def unavailable(path):
        if path.stem == "不明":
            raise ValueError("no video")
        return None

    service.external.probe_fn = unavailable
    result = service.external.scan(str(hdd), recursive=False, storage_mode="reference", estimate_air_date=True)
    assert [i["air_date"] for i in result["items"]] == ["2020-08-13T00:00:00", None]
    assert all(i["warnings"] and not i["air_date_estimated"] for i in result["items"])


def test_air_date_seconds_without_override_and_manual_input(env):
    service, engine, _recording, _profile, _thin, hdd = env
    video = _video(hdd, "20210422_135713_配信A.mp4")
    result = _import(service, video, "reference")
    sess, seg = _session(engine, result["session_id"])
    assert sess.started_at == seg.started_at == "2021-04-22T04:57:13+00:00"
    zone = service.external.zone()
    for value, second in (("2021-04-22 13:57:13", 13), ("2021-04-22T13:57", 0), ("2021-04-22 13:57", 0)):
        assert external_videos.parse_user_date(value, zone) == datetime(2021, 4, 22, 13, 57, second, tzinfo=zone)
    with pytest.raises(external_videos.ExternalVideoError):
        external_videos.parse_user_date("2021-04-22T13:57:60", zone)


def test_recordings_list_filters_and_unknown_date(env):
    service, engine, _recording, profile, _thin, hdd = env
    client, _headers = _client(service)
    dated = _import(service, _video(hdd), "reference", profile_id=profile)["session_id"]
    undated = _import(service, _video(hdd, "日付なし.mp4", b"z"), "managed")["session_id"]
    everything = client.get("/recordings").text
    assert dated in everything and undated in everything and "日付不明" in everything and "外部動画" in everything
    external_only = client.get("/recordings?origin=external").text
    assert dated in external_only and NORMAL_SESSION not in external_only
    assert undated not in client.get("/recordings?origin=external&storage_mode=reference").text
    assert dated not in client.get("/recordings?origin=recording").text
    assert client.get("/recordings?origin=bogus").status_code == 422
    # 配信者（プロファイル）の絞り込みには、アカウントを持たない外部動画も含める
    by_profile = client.get(f"/recordings?account=profile/{profile}").text
    assert f'value="profile/{profile}" selected>配信者A</option>' in by_profile
    assert dated in by_profile and NORMAL_SESSION in by_profile
    by_account = client.get("/recordings?account=twitcasting/streamer-s2").text
    assert 'value="twitcasting/streamer-s2" selected>配信者A（ツイキャス）</option>' in by_account
    assert dated not in by_account and NORMAL_SESSION in by_account
    # ホームの最近の録画は通常録画だけ
    assert dated not in client.get("/").text
    detail = client.get(f"/recordings/{dated}")
    assert detail.status_code == 200 and "登録を解除" in detail.text and "配信者A" in detail.text
    assert "管理コピーを含めて削除" in client.get(f"/recordings/{undated}").text
    for tab in ("timeline", "logs"):
        assert client.get(f"/recordings/{dated}/{tab}").status_code == 200
    assert client.get("/search?q=2026-12-20").status_code == 200


def test_overview_shows_pipeline_for_external_videos(env):
    # 外部動画は放送（サービス・アカウント）を持たないが、工程は通常録画と同じ5段を出す
    service, engine, _recording, profile, _thin, hdd = env
    client, _headers = _client(service)
    dated = _import(service, _video(hdd), "reference", profile_id=profile)["session_id"]
    undated = _import(service, _video(hdd, "日付なし.mp4", b"z"), "managed")["session_id"]
    _process(service, _session(engine, dated)[1].id)

    def flow(session_id):
        block = client.get(f"/recordings/{session_id}").text.partition('<ol class="fsb"')[2].partition("</ol>")[0]
        return dict(re.findall(r"<b>([^<]+)</b><small>([^<]*)</small>", block))

    stages = ["録画", "コメント", "文字起こし", "ASS", "SRT"]
    for session_id in (NORMAL_SESSION, dated, undated):
        assert list(flow(session_id)) == stages
    assert flow(dated)["録画"] == flow(undated)["録画"] == "保存済み"
    # 別の録画の行を拾わない（文字起こしの状態が録画ごとに違う）
    assert flow(dated)["文字起こし"] == "収録済み" and flow(undated)["文字起こし"] == "未生成"


def test_service_filter_uses_source_platform_of_external_videos(env):
    """サービスの絞り込みは外部動画に指定した元サービスも見る。件数・行の表示・APIも同じ条件にする。"""
    service, engine, _recording, profile, _thin, hdd = env
    client, headers = _client(service)
    tiktok = _import(service, _video(hdd, "2026-12-18_a.mp4", b"a"), "reference", profile_id=profile, platform="tiktok")["session_id"]
    cast = _import(service, _video(hdd, "2026-12-19_b.mp4", b"b"), "managed", platform="twitcasting")["session_id"]
    unset = _import(service, _video(hdd, "2026-12-20_c.mp4", b"c"), "reference")["session_id"]
    everything = {NORMAL_SESSION, tiktok, cast, unset}

    def check(query: str, expected: set[str]) -> str:
        page = client.get(f"/recordings?{query}")
        assert page.status_code == 200
        assert {sid for sid in everything if f'id="recording-{sid}"' in page.text} == expected
        assert f'id="rec-head"><span data-head-total>{len(expected)}件<' in page.text
        return page.text

    text = check("", everything)
    assert "外部動画・TikTok・原本を参照" in text and "外部動画・ツイキャス・管理コピー" in text and "外部動画・原本を参照" in text
    check("platform=tiktok", {tiktok})
    check("platform=twitcasting", {NORMAL_SESSION, cast})
    check("platform=twitcasting&origin=external", {cast})
    check(f"platform=tiktok&account=profile/{profile}", {tiktok})
    check("platform=instagram", set())
    assert '<option value="unknown" selected>外部・不明</option>' in check("platform=unknown", {unset})
    assert client.get("/recordings?platform=bogus").status_code == 422
    assert {row["id"] for row in client.get("/api/v1/sessions?platform=tiktok").json()["items"]} == {tiktok}
    assert {row["session_id"] for row in client.get("/api/v1/speech?platform=tiktok").json()["items"]} == {tiktok}
    # 取り込んだ後に指定し直しても、再取り込みなしで反映する
    body = {"expected_profile_id": None, "profile_id": None, "expected_platform": None, "platform": "tiktok"}
    assert client.post(f"/api/v1/external-videos/{unset}/profile", headers=headers, json=body).status_code == 200
    check("platform=tiktok", {tiktok, unset})
    check("platform=unknown", set())


def test_session_delete_api_routes_external_videos(env):
    service, engine, _recording, profile, _thin, hdd = env
    client, headers = _client(service)
    video = _video(hdd)
    ref = _import(service, video, "reference", profile_id=profile)["session_id"]
    response = client.delete(f"/api/v1/sessions/{ref}", headers=headers)
    assert response.status_code == 200 and response.json()["mode"] == "unregister"
    assert video.read_bytes() == b"video-bytes"  # 原本は削除しない
    copy = _import(service, _video(hdd, "2026-12-19_配信A.mp4", b"other"), "managed")["session_id"]
    path = Path(_session(engine, copy)[1].path)
    assert client.delete(f"/api/v1/sessions/{copy}", headers=headers).json()["mode"] == "delete_copy"
    assert not path.exists()


def test_regeneration_api_validates_and_reports_plan(env):
    service, _engine, _recording, profile, _thin, _hdd = env
    client, headers = _client(service)
    plan = client.post("/api/v1/external-videos/regeneration/plan", headers=headers, json={
        "profile_id": profile, "condition": "standard_only",
    })
    assert plan.status_code == 200 and plan.json()["profile_id"] == profile
    assert client.post("/api/v1/external-videos/regeneration/plan", headers=headers, json={
        "profile_id": profile, "condition": "unknown",
    }).status_code == 422
    assert client.post("/api/v1/external-videos/regeneration", headers=headers, json={
        "profile_id": profile, "condition": "standard_only", "include_manual": True, "expected_segments": [],
    }).status_code == 422  # 手動版の上書きを確認していない
    assert client.post("/api/v1/external-videos/regeneration", headers=headers, json={
        "profile_id": profile, "condition": "standard_only",
    }).status_code == 422  # 確認した対象を示していない

# ------------------------------------------------------------------ 同期未確定コメントの確定
def _unsynced_import(env, **entry):
    service, engine, _recording, _profile, _thin, hdd = env
    video = _video(hdd)
    (hdd / "2026-12-20_配信A_comment.srt").write_text(COMMENT_SRT, encoding="utf-8")
    result = _import(service, video, "reference", comment_basis="unsynced", **entry)
    return result["session_id"], _session(engine, result["session_id"])[1]


def test_confirm_comment_sync_applies_basis_once_and_rebuilds_only_ass(env):
    service, engine, _recording, _profile, _thin, _hdd = env
    session_id, seg = _unsynced_import(env)
    before = _process(service, seg.id)
    assert "こんにちは" not in Path(before.ass_path).read_text(encoding="utf-8-sig")
    calls = []
    service.subtitles.transcribe_fn = lambda *a: calls.append(a) or ("completed", CUES, "")

    # プレビューは保存しない。配信開始からの相対：動画は配信開始の5秒後 → 10秒のコメントは動画の5秒、補正+500ms
    preview = service.external.comment_sync_preview(session_id, basis="broadcast", origin="0:00:05", offset_ms=500)
    assert preview["total"] == 2 and preview["inside"] == 2 and preview["first"]["at_ms"] == 5500
    assert _session(engine, session_id)[0].comment_state == "unsynced"
    with pytest.raises(external_videos.ExternalVideoError):
        service.external.comment_sync_preview(session_id, basis="video", origin=None, offset_ms=10**9)
    with pytest.raises(external_videos.ExternalVideoError):
        service.external.comment_sync_preview(session_id, basis="absolute", origin="bad", offset_ms=0)

    done = service.external.confirm_comment_sync(session_id, basis="broadcast", origin="0:00:05", offset_ms=500)
    assert done["confirmed"] == 2
    sess, seg = _session(engine, session_id)
    assert sess.comment_state == "complete" and seg.sync_offset_ms == 500
    with engine.connect() as connection:
        rows = connection.execute(sa.select(comments).where(comments.c.session_id == session_id).order_by(comments.c.id)).all()
    # 元の時刻は保持し、コメントの時刻へは基準だけ（補正は区間側の1か所）
    assert [r.recording_offset_ms for r in rows] == [10_000, 65_500]
    assert datetime.fromisoformat(rows[0].posted_at) - datetime.fromisoformat(seg.started_at) == timedelta(seconds=5)
    service.subtitles.run_ass_for_segment(seg.id)
    text = Path(_segment(engine, seg.id).ass_path).read_text(encoding="utf-8-sig")
    assert "こんにちは" in text and "二行目" in text
    assert calls == []  # 音声認識はやり直さない
    # 確定済みは再確定しない（補正の二重適用を防ぐ）
    with pytest.raises(external_videos.ExternalVideoError):
        service.external.confirm_comment_sync(session_id, basis="video", origin=None, offset_ms=500)
    assert _session(engine, session_id)[1].sync_offset_ms == 500


def test_confirm_comment_sync_api_and_absolute_basis(env):
    service, engine, _recording, _profile, _thin, _hdd = env
    client, headers = _client(service)
    session_id, seg = _unsynced_import(env)
    url = f"/api/v1/external-videos/{session_id}/comment-sync"
    assert client.post(url + "/preview", json={"basis": "video"}).status_code in (401, 403)
    bad = client.post(url, headers=headers, json={"basis": "video", "extra": 1})
    assert bad.status_code == 422
    # 絶対時刻：コメントが00:00:08基準の時刻（例 0:00:10）で、動画の先頭の実時刻が0:00:08 → 動画の2秒
    preview = client.post(url + "/preview", headers=headers, json={"basis": "absolute", "origin": "0:00:08"})
    assert preview.status_code == 200 and preview.json()["first"]["at_ms"] == 2000
    ok = client.post(url, headers=headers, json={"basis": "absolute", "origin": "0:00:08", "offset_ms": 0})
    assert ok.status_code == 200 and ok.json()["confirmed"] == 2
    assert client.post(url, headers=headers, json={"basis": "video"}).status_code == 409
    assert client.post(f"/api/v1/external-videos/{'0' * 32}/comment-sync", headers=headers, json={"basis": "video"}).status_code == 404

def test_delete_dialog_and_keep_subtitles_for_reference(env):
    service, engine, _recording, profile, _thin, hdd = env
    client, headers = _client(service)
    video = _video(hdd)
    session_id = _import(service, video, "reference", profile_id=profile)["session_id"]
    _sess, seg = _session(engine, session_id)
    row = _process(service, seg.id)
    ass = Path(row.ass_path)
    page = client.get(f"/recordings/{session_id}").text
    assert "ad-keep-subs" in page and f"削除：{ass.name}" in page and "残る：原本の動画" in page
    unsynced_page = client.get(f"/recordings/{session_id}").text
    assert "ext-sync-dialog" not in unsynced_page  # 同期済み（コメントなし）では出さない
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.session_id == session_id).values(ass_state="completed"))
    response = client.delete(f"/api/v1/sessions/{session_id}?keep_subtitles=1", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["removed_files"] == 0
    assert video.is_file() and ass.is_file()  # 参照の原本と、残す指定の生成字幕は消えない
    with engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(sessions).where(sessions.c.id == session_id)) == 0


def test_unsynced_banner_and_dialog_only_while_unsynced(env):
    service, engine, _recording, _profile, _thin, _hdd = env
    client, headers = _client(service)
    session_id, _seg = _unsynced_import(env)
    page = client.get(f"/recordings/{session_id}").text
    assert "ext-sync-dialog" in page and "時刻を確定" in page
    assert client.post(f"/api/v1/external-videos/{session_id}/comment-sync", headers=headers, json={"basis": "video"}).status_code == 200
    assert "ext-sync-dialog" not in client.get(f"/recordings/{session_id}").text


# ------------------------------------------------------------------ 一括再生成の取消・配信者パネルの録画一覧
def test_cancel_regeneration_cancels_only_unstarted_and_keeps_published(env):
    service, engine, _recording, profile, _thin, hdd = env
    ids = []
    for name in ("2026-12-20_配信A.mp4", "2026-12-19_配信A.mp4"):
        session_id = _import(service, _video(hdd, name, name.encode()), "reference", profile_id=profile)["session_id"]
        seg = _session(engine, session_id)[1]
        _process(service, seg.id)
        ids.append(seg.id)
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id.in_(ids)).values(ass_state="completed", ass_attempt_kind="standard"))
    published = {i: _segment(engine, i).ass_path for i in ids}
    started = service.external.start_regeneration(profile, "standard_only")
    assert sorted(started["accepted"]) == sorted(ids)
    # 1件は処理中、1件は待機中にそろえる
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == ids[0]).values(ass_state="running"))
    # 一括以外で待機にした区間（個別の再生成など）は、一括の取消の対象にしない
    other = _import(service, _video(hdd, "2026-12-10_配信A.mp4", b"other"), "reference", profile_id=profile)["session_id"]
    other_seg = _session(engine, other)[1]
    _process(service, other_seg.id)
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == other_seg.id).values(
            ass_state="pending", ass_attempt_kind="extended", ass_attempt_snapshot_json=json.dumps({"selection_mode": "auto"})))
    assert service.external.pending_regeneration_count(profile) == 1
    result = service.external.cancel_regeneration(profile)
    assert result["cancelled"] == 1 and result["running"] == 1
    assert _segment(engine, other_seg.id).ass_state == "pending"
    assert _segment(engine, ids[0]).ass_state == "running"
    waiting = _segment(engine, ids[1])
    assert waiting.ass_state == "failed" and waiting.ass_error
    assert {i: _segment(engine, i).ass_path for i in ids} == published
    with pytest.raises(external_videos.ExternalVideoError):
        service.external.cancel_regeneration("0" * 32)


def test_regeneration_cancel_api_validates(env):
    service, _engine, _recording, profile, _thin, _hdd = env
    client, headers = _client(service)
    assert client.post("/api/v1/external-videos/regeneration/cancel", headers=headers, json={"profile_id": "x"}).status_code == 422
    ok = client.post("/api/v1/external-videos/regeneration/cancel", headers=headers, json={"profile_id": profile})
    assert ok.status_code == 200 and ok.json()["cancelled"] == 0


def test_profile_regulars_totals_and_search_follow_service_and_assignment(env):
    service, engine, recording, profile, thin, hdd = env
    client, headers = _client(service)
    other = _add_streamer(engine, account="second")
    service.voices.link(other, profile)
    second = "d" * 32
    _seed_segment(engine, recording, session_id=second, segment_id="e" * 32)
    with engine.begin() as conn:
        conn.execute(broadcasts.update().where(broadcasts.c.external_id == f"ext-{second}").values(account="second"))
        for sid, uid in [(NORMAL_SESSION, "Guest"), (second, "guest")]:
            conn.execute(comments.insert().values(
                session_id=sid, event_id="1", received_at="2026-12-04T00:00:05+00:00", body="通常" + uid,
                author="視聴者A", author_name="視聴者A", author_id=uid,
            ))
        for i, name in enumerate(["同名", "同名別"]):
            conn.execute(comments.insert().values(
                session_id=second, event_id=f"name{i}", received_at="2026-12-04T00:00:06+00:00",
                body=f"名前のみ{i}", author=name,
            ))
    video = _video(hdd, "2026-12-20_12-35.mp4")
    video.with_suffix(".comment.srt").write_text(
        COMMENT_SRT.replace("こんにちは", "外部一 (視聴者A | @guest)").replace("続き", "続き (視聴者A | @guest)"),
        encoding="utf-8",
    )
    sid = _import(service, video, "reference", title="旧動画")["session_id"]
    seg = _process(service, _session(engine, sid)[1].id)
    before = _sha(Path(seg.ass_path))
    url = f"/api/v1/external-videos/{sid}/profile"
    body = {"expected_profile_id": None, "profile_id": profile, "expected_platform": None, "platform": "tiktok"}
    assert client.post(url, headers=headers, json={**body, "platform": "bad"}).status_code == 422
    assert client.post(url, headers=headers, json=body).status_code == 200

    def ranking():
        return [(p["platform"], p["sessions"], p["count"]) for p in service.web._profile_model(profile)["regulars"] if p["author_id"]]

    assert ranking() == [("twitcasting", 2, 2), ("tiktok", 1, 2)]
    model = service.web._profile_model(profile)
    total = model["total"]
    assert (total["sessions"], total["duration_ms"], total["comments"]) == (3, 580000, 6)
    assert total["size_bytes"] == sum(_session(engine, s)[1].size_bytes for s in (NORMAL_SESSION, second, sid))
    panel = client.get(f"/partials/streamers/profiles/{profile}/panel").text
    assert "12/20 12:35" in panel and "TikTok" in panel

    def links(text):
        return [unescape(link) for link in re.findall(r'class="reg" href="([^"]+)"', text)]

    assert links(panel) == links(client.get(f"/partials/streamers/{other}/panel").text)
    assert len(links(panel)) == 4
    a, b, c, _ = [client.get(link).text for link in links(panel)]
    assert "通常Guest" in a and "通常guest" in a and "外部一" not in a
    assert "外部一" in b and "通常Guest" not in b and "2件・1本の録画" in b
    assert "発話0" in client.get(f"/search?kind=speech&account=profile/{profile}&platform=tiktok").text
    assert "発話0" not in client.get(f"/search?kind=speech&account=profile/{thin}&platform=tiktok").text
    assert "名前のみ0" in c and "名前のみ1" not in c
    change = dict(body, expected_profile_id=profile, expected_platform="tiktok", platform="twitcasting")
    assert client.post(url, headers=headers, json=change).status_code == 200
    assert client.post(url, headers=headers, json=change).status_code == 409
    assert ranking() == [("twitcasting", 3, 4)]
    assert "4件・3本の録画" in client.get(links(panel)[0]).text
    assert client.post(url, headers=headers, json=dict(change, expected_platform="twitcasting", platform=None)).status_code == 200
    assert ranking() == [("twitcasting", 2, 2), ("unknown", 1, 2)]
    assert _session(engine, sid)[0].external_metadata == {"date_source": "filename", "title": "旧動画"}
    service.voices.assign_external(sid, profile, thin)
    assert ranking() == [("twitcasting", 2, 2)]
    assert service.web._profile_model(profile)["total"]["comments"] == 4
    assert _sha(Path(seg.ass_path)) == before


def test_external_only_profile_unknown_service_and_date(env):
    service, engine, _, _, thin, hdd = env
    service.voices.unlink(service.voices.profile(thin)["accounts"][0]["id"])
    video = _video(hdd)
    video.with_suffix(".comment.srt").write_text(COMMENT_SRT.replace("こんにちは", "外部のみ (@guest)"), encoding="utf-8")
    _import(service, video, "reference", profile_id=thin, air_date_unknown=True)
    client, _ = _client(service)
    panel = client.get(f"/partials/streamers/profiles/{thin}/panel").text
    assert "外部・不明" in panel and "記録なし" in panel
    link = unescape(re.search(r'class="reg" href="([^"]+)"', panel)[1])
    assert "外部のみ" in client.get(link).text
    assert service.web._profile_model(thin)["total"]["latest_started_at"] is None
    dated = _video(hdd, "2025-01-02_配信B.mp4", b"second")
    _import(service, dated, "managed", profile_id=thin, platform="instagram")
    panel = client.get(f"/partials/streamers/profiles/{thin}/panel").text
    assert '最終配信</small><b class="num">01/02</b>' in panel
    assert service.web._profile_model(thin)["total"]["sessions"] == 2


def test_profile_heatmap_counts_external_videos_with_a_known_start_time(env):
    service, engine, _, _, thin, hdd = env
    service.voices.unlink(service.voices.profile(thin)["accounts"][0]["id"])
    client, _ = _client(service)

    def filled():
        counts = service.web._profile_model(thin)["heatmap"]["counts"]
        return {(day, hour): n for day, row in enumerate(counts) for hour, n in enumerate(row) if n}

    def panel():
        return client.get(f"/partials/streamers/profiles/{thin}/panel").text

    # 日付だけ・日付不明の動画は時刻が分からないため数えない
    _import(service, _video(hdd, "2026-12-19_日付だけ.mp4", b"date"), "reference", profile_id=thin)
    _import(service, _video(hdd, "日付不明.mp4", b"none"), "reference", profile_id=thin, air_date_unknown=True)
    assert filled() == {} and "録画の時間帯" not in panel()
    # 2026-12-20 は日曜。長さ5分40秒は21時台と22時台にかかり、取り込み時刻までは延びない
    late = _import(service, _video(hdd, "2026-12-20_21-57.mp4", b"late"), "reference", profile_id=thin)["session_id"]
    assert filled() == {(0, 21): 1, (0, 22): 1}
    # 同じ日・同じ時間帯の重なりは1回。管理コピーも数える
    _import(service, _video(hdd, "2026-12-20_21-10.mp4", b"same"), "managed", profile_id=thin)
    assert filled() == {(0, 21): 1, (0, 22): 1}
    assert "日曜 21時台：1回" in panel() and "開始時刻の分かる外部動画" in panel()
    with engine.begin() as connection:
        connection.execute(sessions.update().where(sessions.c.id == late).values(speaker_profile_id=None))
    assert filled() == {(0, 21): 1}


def test_profile_panel_lists_external_videos_with_origin_tag(env):
    service, engine, _recording, profile, _thin, hdd = env
    result = _import(service, _video(hdd), "reference", profile_id=profile)
    client, _headers = _client(service)
    html = client.get(f"/partials/streamers/profiles/{profile}/panel").text
    assert f"/recordings/{result['session_id']}" in html and "外部動画" in html
    assert 'data-profile-regen-cancel' in html and re.search(r'data-profile-regen-cancel="[^"]*"\s+disabled', html)  # 待機中が無ければ取消は無効
    seg = _session(service.engine, result['session_id'])[1]
    with service.engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == seg.id).values(ass_state='pending', ass_attempt_kind='extended', ass_attempt_snapshot_json=json.dumps({'batch_id': 'b' * 32})))
    assert not re.search(r'data-profile-regen-cancel="[^"]*"\s+disabled', client.get(f'/partials/streamers/profiles/{profile}/panel').text)


def test_regeneration_plan_counts_normal_recordings_of_the_profile(env):
    service, engine, _recording, profile, _thin, hdd = env
    # 通常録画は録画のアカウント（platform/account）から配信者を引く。既定の試験データのアカウントは配信者に結び付いている
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == SEGMENT).values(
            speech_state="completed", speech_cue_count=5, ass_state="completed", ass_attempt_kind="standard"))
    external = _import(service, _video(hdd), "reference", profile_id=profile)
    _process(service, _session(engine, external["session_id"])[1].id)
    plan = service.external.regeneration_plan(profile, "standard_only")
    counted = {t["segment_id"]: "target" for t in plan["targets"]} | {e["segment_id"]: e["reason"] for e in plan["excluded"]}
    assert SEGMENT in counted and counted[SEGMENT]  # 通常録画も対象か除外（理由つき）に必ず数える
    assert counted[SEGMENT] != "target"  # 標準ASSの実体が無いので、理由つきの除外になる
    # 動画と標準ASSの実体がそろえば、通常録画も対象に入る
    video = _video(hdd, "recording.mp4")
    volume_id, file_id = external_videos.file_identity(video)
    ass = hdd / "recording.ass"
    ass.write_text("[Script Info]\n", encoding="utf-8")
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == SEGMENT).values(
            path=str(video), volume_id=str(volume_id), file_id=str(file_id), ass_kind="standard", ass_path=str(ass)))
    after = service.external.regeneration_plan(profile, "standard_only")
    assert SEGMENT in {t["segment_id"] for t in after["targets"]}
    assert {t["origin"] for t in plan["targets"] + plan["excluded"]} >= {"external", "recording"}


def test_unsynced_external_holds_auto_extended_and_confirm_rebuilds_auto_extended(env):
    service, engine, _recording, profile, _thin, _hdd = env
    session_id, seg = _unsynced_import(env, profile_id=profile)
    row = _process(service, seg.id)
    # 同期未確定のあいだは、コメントの入らない拡張ASSを自動で公開しない（保留）
    assert not (row.ass_attempt_kind == "extended" and row.ass_state == "pending") and row.ass_kind != "extended"
    # 保留前の状態を再現：コメントなしの自動選択版を公開済みにする
    generation = external_videos.speech_generation(row)
    service.subtitles.request_extended_ass(seg.id, speech_generation_id=generation, auto_select={
        "profile_id": profile, "profile_version": _profile_version(engine, profile), "overwrite_generation": external_videos.extended_ass_generation(_segment(engine, seg.id)),
    })
    service.subtitles._run_extended_ass_for_segment(seg.id)
    published = _segment(engine, seg.id)
    assert published.ass_kind == "extended" and "こんにちは" not in Path(published.ass_path).read_text(encoding="utf-8-sig")
    before_generation = external_videos.speech_generation(published)
    calls = []
    service.subtitles.transcribe_fn = lambda *a: calls.append(a) or ("completed", CUES, "")
    done = service.external.confirm_comment_sync(session_id, basis="video", origin=None, offset_ms=0)
    assert done["ass_requested"] and done["note"] is None
    pending = _segment(engine, seg.id)
    assert pending.ass_state == "pending" and pending.ass_attempt_kind == "extended"
    assert external_videos.speech_generation(pending) == before_generation  # 文字起こしを再利用する
    service.subtitles._run_extended_ass_for_segment(seg.id)
    text = Path(_segment(engine, seg.id).ass_path).read_text(encoding="utf-8-sig")
    assert "こんにちは" in text and calls == []


def test_confirm_does_not_replace_a_manual_extended_ass(env):
    service, engine, _recording, profile, _thin, _hdd = env
    session_id, seg = _unsynced_import(env, profile_id=profile)
    row = _process(service, seg.id)
    service.subtitles.request_extended_ass(seg.id, speech_generation_id=external_videos.speech_generation(row), auto_select={
        "profile_id": profile, "profile_version": _profile_version(engine, profile), "overwrite_generation": external_videos.extended_ass_generation(_segment(engine, seg.id)),
    })
    service.subtitles._run_extended_ass_for_segment(seg.id)
    snapshot = json.loads(_segment(engine, seg.id).ass_published_snapshot_json)
    snapshot["selection_mode"] = "manual"
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == seg.id).values(ass_published_snapshot_json=json.dumps(snapshot)))
    done = service.external.confirm_comment_sync(session_id, basis="video", origin=None, offset_ms=0)
    assert not done["ass_requested"] and "手動" in done["note"]
    assert _segment(engine, seg.id).ass_kind == "extended" and _segment(engine, seg.id).ass_state != "pending"


def _profile_version(engine, profile_id):
    with engine.connect() as connection:
        return connection.scalar(sa.select(speaker_profiles.c.version).where(speaker_profiles.c.id == profile_id))


def test_start_regeneration_refuses_when_targets_changed_since_confirmation(env):
    service, engine, _recording, profile, _thin, hdd = env
    session_id = _import(service, _video(hdd), "reference", profile_id=profile)["session_id"]
    seg = _session(engine, session_id)[1]
    _process(service, seg.id)
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == seg.id).values(ass_state="completed", ass_attempt_kind="standard"))
    plan = service.external.regeneration_plan(profile, "standard_only")
    shown = [t["segment_id"] for t in plan["targets"]]
    assert shown == [seg.id]
    with pytest.raises(external_videos.ExternalVideoError, match="変わりました") as info:
        service.external.start_regeneration(profile, "standard_only", expected_segments=[])
    assert info.value.status == 409
    assert _segment(engine, seg.id).ass_state == "completed"  # 何も始めていない
    started = service.external.start_regeneration(profile, "standard_only", expected_segments=shown)
    assert started["accepted"] == [seg.id] and started["batch_id"]


def test_regeneration_excludes_sessions_being_migrated_or_deleted(env, monkeypatch):
    service, engine, _recording, profile, _thin, hdd = env
    session_id = _import(service, _video(hdd), "reference", profile_id=profile)["session_id"]
    seg = _session(engine, session_id)[1]
    _process(service, seg.id)
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == seg.id).values(ass_state="completed", ass_attempt_kind="standard"))
    monkeypatch.setattr(service.subtitles, "migration_running", lambda: True)
    reasons = {e["segment_id"]: e["reason"] for e in service.external.regeneration_plan(profile, "standard_only")["excluded"]}
    assert "移行中" in reasons[seg.id]
    monkeypatch.setattr(service.subtitles, "migration_running", lambda: False)
    monkeypatch.setattr(service.subtitles, "_archive_deletion_recorded", lambda _session: True)
    reasons = {e["segment_id"]: e["reason"] for e in service.external.regeneration_plan(profile, "standard_only")["excluded"]}
    assert "削除中" in reasons[seg.id]


@pytest.mark.parametrize("mode", ["reference", "managed"])
def test_external_voice_registration_and_source_lifetime(env, mode):
    service, engine, _recording, profile, _thin, hdd = env
    client, headers = _client(service)
    video = _video(hdd, "日付なし.mp4" if mode == "reference" else "20261118_014832_作業.mp4")
    video.with_name(video.stem + "_comment.srt").write_text(COMMENT_SRT, encoding="utf-8")
    sid = _import(service, video, mode, profile_id=profile, comment_basis="unsynced", title="過去の配信")["session_id"]
    sess, seg = _session(engine, sid)
    assert sess.comment_state == "unsynced"
    row = _process(service, seg.id)
    url = f"/api/v1/segments/{seg.id}/voice-samples"
    body = {"speech_generation": external_videos.speech_generation(row), "profile_id": profile, "cue_ids": [1, 2]}
    service.voices.worker_fn.overlap.add(2)
    result = client.post(url, headers=headers, json=body)
    assert result.status_code == 200, result.text
    assert result.json()["accepted"] == [1] and result.json()["rejected"][0]["cue_id"] == 2
    assert service.voices.segment_state(SEGMENT)["status"]["usable"] == 11
    sample = next(s for s in service.voices.profile(profile)["samples"] if s["session_id"] == sid)
    assert sample["available"] and sample["segment_id"] == seg.id
    panel = client.get(f"/partials/streamers/profiles/{profile}/panel").text
    assert f'/recordings/{sid}/timeline?seg={seg.id}' in panel
    assert "外部動画・過去の配信" in panel
    assert ("日付不明" if mode == "reference" else "2026/11/18 01:48:32") in panel
    if mode == "reference":
        backup = video.rename(hdd / "退避.mp4")
        assert client.post(url, headers=headers, json={**body, "cue_ids": [3]}).status_code == 409
        assert service.voices.segment_state(SEGMENT)["status"]["usable"] == 11
        backup.rename(video)
    service.external.remove(sid, mode="unregister" if mode == "reference" else "delete_copy")
    remaining = service.voices.profile(profile)
    assert remaining["status"]["usable"] == 11
    assert not next(s for s in remaining["samples"] if s["id"] == sample["id"])["available"]
    assert video.is_file()


def test_external_samples_enable_auto_ass_for_normal_recording(env):
    service, engine, _recording, _profile, thin, hdd = env
    for i in range(2):
        video = _video(hdd, f"過去の配信{i}.mp4", bytes([i]))
        sid = _import(service, video, "reference", profile_id=thin)["session_id"]
        row = _process(service, _session(engine, sid)[1].id)
        ids = [1, 2, 3, 4, 5]
        assert service.voices.register(row.id, external_videos.speech_generation(row), ids, thin)["accepted"] == ids
    with engine.begin() as connection:
        connection.execute(broadcasts.update().values(account="other"))
        connection.execute(segments.update().where(segments.c.id == SEGMENT).values(speech_state="pending", duration_ms=340_000))
    normal = _process(service, SEGMENT)
    assert normal.ass_attempt_kind == "extended" and normal.ass_state == "pending"
    assert json.loads(normal.ass_attempt_snapshot_json)["profile_id"] == thin
    assert service.subtitles._run_extended_ass_for_segment(SEGMENT)["ass_state"] == "completed"


def test_external_voice_assignment_checks_target_and_preserves_samples(env):
    service, engine, _recording, profile, thin, hdd = env
    client, headers = _client(service)
    sid = _import(service, _video(hdd), "reference")["session_id"]
    seg = _process(service, _session(engine, sid)[1].id)
    ass = _sha(Path(seg.ass_path))
    url = f"/api/v1/external-videos/{sid}/profile"
    body = {"expected_profile_id": None, "profile_id": thin}
    register = f"/api/v1/segments/{seg.id}/voice-samples"
    sample = {"speech_generation": external_videos.speech_generation(seg), "profile_id": thin, "cue_ids": [1]}
    assert client.post(register, headers=headers, json=sample).status_code == 409
    assert client.post(url, json=body).status_code in (401, 403)
    assert client.post(url, headers=headers, json={"profile_id": thin}).status_code == 422
    assert client.post(url.replace(sid, NORMAL_SESSION), headers=headers, json=body).status_code == 404
    assert client.post(url, headers=headers, json={**body, "profile_id": "0" * 32}).status_code == 404
    assert client.post(url, headers=headers, json=body).status_code == 200
    assert client.post(url, headers=headers, json=body).status_code == 409
    assert client.post(register, headers=headers, json=sample).json()["accepted"] == [1]
    panel = client.get(f"/partials/streamers/profiles/{thin}/panel").text
    assert "2026/12/20・外部動画・" in panel
    assert client.post(url, headers=headers, json={"expected_profile_id": thin, "profile_id": profile}).status_code == 200
    assert client.post(register, headers=headers, json={**sample, "cue_ids": [2]}).status_code == 409
    assert service.voices.profile(thin)["status"]["usable"] == 1
    assert service.voices.segment_state(seg.id)["registered_cues"] == []
    assert client.post(url, headers=headers, json={"expected_profile_id": profile, "profile_id": None}).status_code == 200
    assert _session(engine, sid)[0].speaker_profile_id is None
    assert _sha(Path(seg.ass_path)) == ass


def test_external_voice_registration_rechecks_profile_after_extraction(env, monkeypatch):
    service, engine, _recording, profile, thin, hdd = env
    sid = _import(service, _video(hdd), "reference", profile_id=thin)["session_id"]
    seg = _process(service, _session(engine, sid)[1].id)
    worker = service.voices.worker_fn

    def change_profile(request):
        service.voices.assign_external(sid, thin, profile)
        return worker(request)

    monkeypatch.setattr(service.voices, "worker_fn", change_profile)
    client, headers = _client(service)
    result = client.post(f"/api/v1/segments/{seg.id}/voice-samples", headers=headers, json={
        "speech_generation": external_videos.speech_generation(seg), "profile_id": thin, "cue_ids": [1],
    })
    assert result.status_code == 409 and "結び付き" in result.text
    assert service.voices.profile(thin)["status"]["total"] == 0
    assert service.voices.profile(profile)["status"]["total"] == 10


def test_delete_copy_refuses_paths_outside_managed_area_and_reports_os_errors(env, monkeypatch):
    service, engine, _recording, profile, _thin, hdd = env
    session_id = _import(service, _video(hdd, "2026-12-20_配信A.mp4", b"x" * 10), "managed")["session_id"]
    seg = _session(engine, session_id)[1]
    outside = hdd / "outside.mp4"
    outside.write_bytes(b"keep me")
    from live_recorder_windows.files import file_identity
    volume, file_id = file_identity(outside)
    original = seg.path
    # 記録が壊れて管理領域の外を指しても、範囲外は消さない
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == seg.id).values(
            path=str(outside), volume_id=str(volume), file_id=str(file_id)))
    with pytest.raises(external_videos.ExternalVideoError, match="管理領域の外") as info:
        service.external.remove(session_id, mode="delete_copy")
    assert info.value.status == 409 and outside.exists()
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == seg.id).values(path=original, volume_id=seg.volume_id, file_id=seg.file_id))
    # 削除中のOSErrorは500ではなく409（登録は残る）
    monkeypatch.setattr(external_videos, "remove_owned", lambda *_: (_ for _ in ()).throw(PermissionError(13, "アクセスが拒否されました")))
    with pytest.raises(external_videos.ExternalVideoError, match="削除できませんでした") as info:
        service.external.remove(session_id, mode="delete_copy")
    assert info.value.status == 409
    assert _session(engine, session_id)[0] is not None


def test_orphan_report_lists_leftovers_without_deleting(env):
    service, _engine, _recording, _profile, _thin, hdd = env
    session_id = _import(service, _video(hdd), "managed")["session_id"]
    assert session_id
    managed = service.external.recording_root / external_videos.MANAGED_DIRECTORY / "未割当" / "2026-12-20"
    part = managed / ".abc.part"
    stray = managed / "stray.mp4"
    part.write_bytes(b"p")
    stray.write_bytes(b"s")
    kinds = {Path(item["path"]).name: item["kind"] for item in service.external.orphan_report()}
    assert kinds[".abc.part"] == "part" and kinds["stray.mp4"] == "unregistered_copy"
    assert part.exists() and stray.exists()  # 報告だけで消さない
    assert len(kinds) == 2  # 登録済みのコピーは報告しない


def test_external_comments_appear_in_timeline_and_search_and_unsynced_is_separated(env):
    service, engine, _recording, _profile, _thin, hdd = env
    client, _headers = _client(service)
    (hdd / "2026-12-20_配信A_comment.srt").write_text(COMMENT_SRT, encoding="utf-8")
    synced = _import(service, _video(hdd), "reference", comment_basis="video")["session_id"]
    page = client.get(f"/recordings/{synced}/timeline?seg=all")
    assert page.status_code == 200 and "こんにちは" in page.text
    found = client.get("/search?q=こんにちは")
    assert found.status_code == 200 and "こんにちは" in found.text and synced in found.text
    # セッションID中の偶然の「1970」と日付を区別する。
    epoch_date = re.compile(r"(?<![0-9a-f])1970[-/年]")
    assert not epoch_date.search(page.text) and not epoch_date.search(found.text)
    # 同期未確定：1970年の時刻で出さず、「同期未確定」として分ける
    other = hdd / "other"
    other.mkdir()
    (other / "2026-12-19_配信B_comment.srt").write_text(COMMENT_SRT.replace("こんにちは", "未確定の挨拶"), encoding="utf-8")
    unsynced = _import(service, _video(other, "2026-12-19_配信B.mp4", b"b"), "reference", comment_basis="unsynced")["session_id"]
    page = client.get(f"/recordings/{unsynced}/timeline?seg=all")
    assert page.status_code == 200 and "未確定の挨拶" in page.text and "同期未確定" in page.text
    found = client.get("/search?q=未確定の挨拶")
    assert found.status_code == 200 and "同期未確定" in found.text
    assert not epoch_date.search(page.text) and not epoch_date.search(found.text)
    listing = client.get("/recordings?origin=external")
    assert "同期未確定" in listing.text and "同期不能" not in listing.text


def test_explicit_unknown_air_date_overrides_the_file_name_candidate(env):
    service, engine, _recording, _profile, _thin, hdd = env
    video = _video(hdd, "2026-12-20_配信A.mp4")
    known = _import(service, video, "reference")["session_id"]
    assert _session(engine, known)[0].started_at_known
    other = _video(hdd, "2026-12-19_配信A.mp4", b"other")
    result = _import(service, other, "reference", air_date_unknown=True)
    sess = _session(engine, result["session_id"])[0]
    assert sess.started_at_known is False  # ファイル名の日付は既定の候補にとどまり、利用者の「日付不明」が優先
    client, headers = _client(service)
    bad = client.post("/api/v1/external-videos/import", headers=headers, json={
        "items": [{"path": str(other), "air_date_unknown": "yes"}], "storage_mode": "reference",
    })
    assert bad.status_code == 422


def test_sync_preview_with_unknown_duration_does_not_count_everything_outside(env):
    service, engine, _recording, _profile, _thin, _hdd = env
    session_id, seg = _unsynced_import(env)
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == seg.id).values(duration_ms=None))
    preview = service.external.comment_sync_preview(session_id, basis="video")
    assert preview["duration_known"] is False and preview["note"] and preview["inside"] == 2 and preview["outside"] == 0
    early = service.external.comment_sync_preview(session_id, basis="broadcast", origin="0:00:30")
    assert early["inside"] == 1 and early["outside"] == 1  # 先頭より前のコメントだけが範囲外


def test_absolute_basis_across_midnight_and_negative_results(env):
    service, engine, _recording, _profile, _thin, hdd = env
    (hdd / "2026-12-20_配信A_comment.srt").write_text(
        "1\n23:59:50,000 --> 23:59:53,000\n日付をまたぐ前\n\n2\n24:00:10,000 --> 24:00:13,000\n日付をまたいだ後\n\n", encoding="utf-8")
    result = _import(service, _video(hdd), "reference", comment_basis="unsynced")
    session_id = result["session_id"]
    # 動画の先頭の実時刻が 23:59:40：コメントは動画の10秒（前）と30秒（日付またぎの後）に当たる
    preview = service.external.comment_sync_preview(session_id, basis="absolute", origin="23:59:40")
    assert preview["total"] == 2 and preview["inside"] == 2
    assert [preview["first"]["at_ms"], preview["last"]["at_ms"]] == [10_000, 30_000]
    # 先頭の実時刻が 24:00:00 より後なら、前のコメントは先頭より前（範囲外）になる
    after = service.external.comment_sync_preview(session_id, basis="absolute", origin="24:00:05")
    assert after["inside"] == 1 and after["outside"] == 1 and after["first"]["at_ms"] == 5_000


def test_managed_copy_is_refused_when_free_space_is_short(env, monkeypatch):
    service, engine, _recording, _profile, _thin, hdd = env
    video = _video(hdd, data=b"x" * 4096)
    real = external_videos.shutil.disk_usage
    monkeypatch.setattr(external_videos.shutil, "disk_usage", lambda path: real(path)._replace(free=1024))
    result = service.external.import_now({"path": str(video)}, "managed")
    assert result["state"] == "failed" and "空き容量" in result["reason"]
    with engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(sessions).where(sessions.c.origin == "external")) == 0
    root = service.external.recording_root / external_videos.MANAGED_DIRECTORY
    assert not root.exists() or not any(p.is_file() for p in root.rglob("*"))  # コピーも一時ファイルも残さない
    assert video.read_bytes() == b"x" * 4096


def test_changing_the_recording_root_keeps_old_copies_deletable_and_moves_new_imports(env):
    service, engine, recording, _profile, _thin, hdd = env
    client, headers = _client(service)
    old_id = _import(service, _video(hdd, "2026-12-20_配信A.mp4", b"old"), "managed")["session_id"]
    old_copy = Path(_session(engine, old_id)[1].path)
    assert old_copy.is_file() and _is_old_root(old_copy, recording)
    new_root = hdd / "new_recordings"
    new_root.mkdir()
    revision = client.get("/api/v1/settings").json()["revision"]
    changed = client.put("/api/v1/settings", headers=headers, json={"revision": revision, "values": {"paths.recording_root": str(new_root)}})
    assert changed.status_code == 200, changed.text
    # 保存先を変えた直後の取り込みは、新しい保存先へ複製される
    new_id = _import(service, _video(hdd, "2026-12-19_配信A.mp4", b"new"), "managed")["session_id"]
    new_copy = Path(_session(engine, new_id)[1].path)
    assert new_copy.is_file() and new_root in new_copy.parents and not _is_old_root(new_copy, recording)
    # 旧保存先の管理コピーも、構造と所有世代の照合で削除できる（再起動後も同じ）
    service.external.recording_root = new_root
    service.external.remove(old_id, mode="delete_copy")
    assert not old_copy.exists()
    service.external.remove(new_id, mode="delete_copy")
    assert not new_copy.exists()


def _is_old_root(path: Path, root: Path) -> bool:
    return Path(root).resolve() in path.resolve().parents


def test_confirm_after_hold_queues_the_auto_extended_ass(env):
    service, engine, _recording, profile, _thin, _hdd = env
    session_id, seg = _unsynced_import(env, profile_id=profile)
    row = _process(service, seg.id)
    assert row.ass_kind == "standard" and row.ass_state in ("completed", "partial")  # 保留：標準ASSだけで、拡張は待機にもなっていない
    done = service.external.confirm_comment_sync(session_id, basis="video", origin=None, offset_ms=0)
    assert done["ass_requested"] and done["note"] is None
    pending = _segment(engine, seg.id)
    assert pending.ass_state == "pending" and pending.ass_attempt_kind == "extended"
    assert json.loads(pending.ass_attempt_snapshot_json)["selection_mode"] == "auto"
    service.subtitles._run_extended_ass_for_segment(seg.id)
    assert "こんにちは" in Path(_segment(engine, seg.id).ass_path).read_text(encoding="utf-8-sig")


def test_confirm_after_hold_rebuilds_standard_and_explains_when_not_matchable(env):
    service, engine, _recording, _profile, _thin, hdd = env
    session_id, seg = _unsynced_import(env, profile_id=None)  # 配信者の指定なし：声を照合できない
    _process(service, seg.id)
    done = service.external.confirm_comment_sync(session_id, basis="video", origin=None, offset_ms=0)
    assert done["ass_requested"]
    row = _segment(engine, seg.id)
    assert row.ass_attempt_kind == "standard" and row.ass_state == "pending"


def test_external_video_timeline_offers_voice_registration(env):
    service, engine, _recording, profile, _thin, hdd = env
    session_id = _import(service, _video(hdd), "reference", profile_id=profile)["session_id"]
    seg = _session(engine, session_id)[1]
    _process(service, seg.id)
    client, _headers = _client(service)
    page = client.get(f"/recordings/{session_id}/timeline?seg={seg.id}&mode=finish&step=voice")
    assert page.status_code == 200, page.text[:300]
    assert f'data-voice-profile="{profile}"' in page.text and "data-voice-overlap" in page.text
    assert f'data-voice-register="{seg.id}" disabled>' in page.text
    assert "data-voice-candidates" in client.get(f"/recordings/{session_id}/timeline?seg={seg.id}&mode=finish&step=ext").text
    assert client.post(f"/api/v1/external-videos/{session_id}/profile", headers=_headers, json={
        "expected_profile_id": profile, "profile_id": None,
    }).status_code == 409  # 拡張ASSの待機中は変更しない
    service.subtitles._run_extended_ass_for_segment(seg.id)
    extended = client.get(f"/recordings/{session_id}/timeline?seg={seg.id}&mode=finish&step=voice&view=extended")
    assert "標準に切り替えて発話を選ぶ" in extended.text
    unassigned = _import(service, _video(hdd, "未指定.mp4"), "reference")["session_id"]
    missing = client.get(f"/recordings/{unassigned}/timeline?mode=finish&step=voice").text
    assert f'href="/recordings/{unassigned}#external-profile"' in missing
    assert re.search(r'data-voice-register="[^"]*"\s+disabled\s+hidden', missing)
    # 通常録画では従来どおり登録できる（隠さない）
    normal = client.get(f"/recordings/{NORMAL_SESSION}/timeline?seg={SEGMENT}&mode=finish&step=voice")
    assert normal.status_code == 200 and "data-voice-external" not in normal.text


def test_plan_explains_unlisted_account_and_unsynced_comments(env):
    service, engine, _recording, profile, _thin, hdd = env
    plan = service.external.regeneration_plan(profile, "standard_only")
    assert SEGMENT in {t["segment_id"] for t in plan["targets"]} | {e["segment_id"] for e in plan["excluded"]}
    # 一覧から外した（アーカイブした）アカウントの録画は、対象にも除外にも出さない扱いをやめ、理由を示す
    with engine.begin() as connection:
        connection.execute(streamers.update().where(streamers.c.speaker_profile_id == profile).values(archived_at=datetime.now().isoformat()))
    plan = service.external.regeneration_plan(profile, "standard_only")
    reasons = {e["segment_id"]: e["reason"] for e in plan["excluded"]}
    assert SEGMENT not in {t["segment_id"] for t in plan["targets"]}
    assert "一覧から外れ" in reasons[SEGMENT]
    # コメントの同期が未確定の外部動画は、除外理由として示す
    session_id, seg = _unsynced_import(env, profile_id=profile)
    _process(service, seg.id)
    plan = service.external.regeneration_plan(profile, "standard_only")
    reasons = {e["segment_id"]: e["reason"] for e in plan["excluded"]}
    assert "同期が未確定" in reasons[seg.id] and seg.id not in {t["segment_id"] for t in plan["targets"]}


def test_orphan_report_compares_resolved_paths(env):
    service, engine, _recording, _profile, _thin, hdd = env
    session_id = _import(service, _video(hdd), "managed")["session_id"]
    seg = _session(engine, session_id)[1]
    real = Path(seg.path)
    odd = real.parent / ".." / real.parent.name / real.name  # 同じファイルを指す別の表記
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == seg.id).values(path=str(odd)))
    assert service.external.orphan_report() == []  # 登録済みのコピーを孤立と誤報しない


@pytest.mark.parametrize(("air_date", "expected"), [
    ("2021-04-22 20:00:00", "2021/04/22 20:00:00 – 22:00:00（02:00:00）"),
    ("2021-04-22 23:30:00", "2021/04/22 23:30:00 – 04/23 01:30:00（02:00:00）"),
    ("2021-12-31 23:30:00", "2021/12/31 23:30:00 – 2022/01/01 01:30:00（02:00:00）"),
    ("2021-04-23", "2021/04/23（02:00:00）"),
    ("", "日付不明（02:00:00）"),
])
def test_overview_separates_air_time_from_import_time(env, air_date, expected):
    """取り込み時刻を配信の終了として見せない（終了は動画の長さから求める）。"""
    service, engine, _recording, _profile, _thin, hdd = env
    service.external.probe_fn = lambda _path: 7_200_000
    client, _headers = _client(service)
    sid = _import(service, _video(hdd, "video.mp4"), "reference", air_date=air_date, air_date_unknown=not air_date)["session_id"]
    sess, _seg = _session(engine, sid)
    imported = datetime.fromisoformat(sess.ended_at).astimezone(service.external.zone()).strftime("%Y/%m/%d %H:%M:%S")
    page = client.get(f"/recordings/{sid}").text
    facts = page[page.index('id="facts-title"'):page.index('id="cmt-title"')]
    assert f'<dt>配信日時</dt><dd class="num">{expected}</dd>' in facts
    assert f'<dt>取り込み日時</dt><dd class="num">{imported}</dd>' in facts
    assert not any(f"<dt>{label}</dt>" in facts for label in ("取得", "配信", "終了理由", "再接続", "欠損・中断"))
    assert sid in facts
