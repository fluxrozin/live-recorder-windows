"""コメント字幕の区間割当、補正の公開時保存、字幕ビューワーの補正入力。"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows.comment_srt import SegmentClock, assign_comments, place_comments
from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions, streamers
from live_recorder_windows.files import file_identity
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service
from live_recorder_windows.subtitles import parse_srt


def _row(i, at, body, *, posted=True):
    row = type("Row", (), {})()
    row.id = i
    row.posted_at = at.isoformat() if posted else None
    row.received_at = at.isoformat()
    row.body = body
    row.author = ""
    row.author_id = "viewer"
    row.author_name = "視聴者"
    row.is_anonymous = False
    row.anonymous_number = None
    return row


def test_comment_is_assigned_to_one_segment_and_not_clamped():
    start = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    early = _row(1, start - timedelta(milliseconds=500), "開始前")
    inside = _row(2, start + timedelta(seconds=1), "本編", posted=False)
    clocks = [
        SegmentClock("a", 1, start, 10_000, 2_000),
        SegmentClock("b", 2, start - timedelta(seconds=1), 10_000, 0),
    ]
    assigned = assign_comments([early, inside], clocks)
    assert assigned.excluded == 0
    assert assigned.cues["b"][0].start_ms == 500
    assert "開始前" in assigned.cues["b"][0].text
    assert assigned.cues["a"][0].start_ms == 3_000
    assert "本編" in assigned.cues["a"][0].text
    assert assigned.received_fallback == {"a": 1, "b": 0}


def test_overlapping_windows_keep_the_lower_segment_number():
    start = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    comment = _row(7, start + timedelta(seconds=9), "重なり")
    clocks = [
        SegmentClock("later", 2, start, 20_000, 0),
        SegmentClock("earlier", 1, start, 20_000, 0),
    ]
    assigned = assign_comments([comment], clocks)
    assert assigned.cues["earlier"] and not assigned.cues["later"]


def _placements(rows, clocks, display_ms=3_000):
    return place_comments(rows, clocks, display_ms)


def test_viewer_places_comments_outside_the_file_without_duplicating():
    start = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    clocks = [
        SegmentClock("a", 1, start, 10_000, 0),
        SegmentClock("b", 2, start + timedelta(seconds=12), 10_000, 0),
    ]
    before = _row(1, start - timedelta(milliseconds=800), "開始前")
    gap = _row(2, start + timedelta(seconds=11), "あいだ")
    after = _row(3, start + timedelta(seconds=23), "終了後")
    inside = _row(4, start + timedelta(seconds=14), "次の区間")
    untimed = _row(5, start, "時刻なし")
    untimed.posted_at = None
    untimed.received_at = None
    placed = {item.comment_id: item for item in _placements([before, gap, after, inside, untimed], clocks)}

    assert placed[1].segment_id == "a" and placed[1].start_ms == -800 and placed[1].in_file is False
    assert placed[1].end_ms == 2_200
    assert placed[2].segment_id == "b" and placed[2].start_ms == -1_000 and placed[2].in_file is False
    assert placed[3].segment_id == "b" and placed[3].start_ms == 11_000 and placed[3].in_file is False
    assert placed[3].end_ms == 14_000
    assert placed[4].segment_id == "b" and placed[4].start_ms == 2_000 and placed[4].in_file is True
    assert placed[4].end_ms == 5_000
    assert placed[5].segment_id == "a" and placed[5].start_ms is None and placed[5].in_file is False
    assert [item.segment_id for item in placed.values()].count("a") == 2
    assert [item.segment_id for item in placed.values()].count("b") == 3


def test_viewer_offset_moves_a_comment_across_zero_without_clamping_the_file_rule():
    start = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    early = _row(1, start - timedelta(milliseconds=500), "境界")
    inside = _row(2, start + timedelta(seconds=9), "末尾")
    clocks = [SegmentClock("a", 1, start, 10_000, 0)]
    before = _placements([early, inside], clocks)[0]
    assert before.start_ms == -500 and before.in_file is False
    crossed = _placements([early], [SegmentClock("a", 1, start, 10_000, 500)])[0]
    assert crossed.start_ms == 0 and crossed.in_file is True
    tail = [item for item in _placements([inside], clocks) if item.comment_id == 2][0]
    assert tail.in_file is True and tail.end_ms == 10_000
    assigned = assign_comments([early], clocks)
    assert assigned.excluded == 1 and not assigned.cues["a"]


def test_offset_only_refreshes_an_existing_export_and_detail_shows_editor(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18094)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    recording.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        start = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
        session_id = "a" * 32
        first_id, second_id = "b" * 32, "c" * 32
        first = recording / "s001.mp4"
        second = recording / "s002.mp4"
        first.write_bytes(b"video-a")
        second.write_bytes(b"video-b")
        first_identity = file_identity(first)
        second_identity = file_identity(second)
        with engine.begin() as connection:
            broadcast_id = int(connection.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="ext", account="demo", title="live",
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id=session_id, broadcast_id=broadcast_id, started_at=start.isoformat(),
                ended_at=(start + timedelta(seconds=20)).isoformat(),
                converged_at=(start + timedelta(seconds=20)).isoformat(),
                recording_state="valid", comment_state="complete", mode="instant",
            ))
            for seg_id, path, identity, number in (
                (first_id, first, first_identity, 1),
                (second_id, second, second_identity, 2),
            ):
                connection.execute(segments.insert().values(
                    id=seg_id, session_id=session_id, state="valid", temporary_path=str(path.with_suffix(".part")),
                    path=str(path), volume_id=str(identity[0]), file_id=str(identity[1]),
                    duration_ms=20_000, started_at=start.isoformat(), sync_method="first_write_observed",
                    size_bytes=path.stat().st_size, raw_retained=False, segment_no=number,
                    srt_state="pending", speech_state="pending", ass_state="pending",
                    last_write_at=(start + timedelta(seconds=30)).isoformat() if seg_id == first_id else None,
                ))
            connection.execute(comments.insert().values(
                session_id=session_id, event_id="early", posted_at=(start - timedelta(seconds=8)).isoformat(),
                received_at=start.isoformat(), author="視聴者", author_name="視聴者", author_id="viewer",
                body="開始前", saved_at=start.isoformat(),
            ))
            connection.execute(comments.insert().values(
                session_id=session_id, event_id="inside", posted_at=None,
                received_at=(start + timedelta(seconds=1)).isoformat(), author="視聴者", author_name="視聴者",
                author_id="viewer", body="本編", saved_at=start.isoformat(),
            ))

        result = service.subtitles.regenerate_comment_srt(second_id)
        assert result["srt_state"] == "none"
        assert result["excluded"] == 1
        first_srt = first.with_name(first.stem + "_comment.srt")
        assert not first_srt.exists()
        assert not second.with_name(second.stem + "_comment.srt").exists()

        updated = service.subtitles.save_comment_sync(first_id, sync_offset_ms=5_000)
        assert updated["saved"]
        assert not first_srt.exists()
        assert service.subtitles.regenerate_comment_srt(first_id)["srt_state"] == "valid"
        assert b"00:00:06,000" in first_srt.read_bytes()
        with engine.connect() as connection:
            offset = connection.execute(sa.select(segments.c.sync_offset_ms).where(segments.c.id == first_id)).scalar_one()
        assert offset == 5_000

        client = TestClient(service.app, base_url="http://127.0.0.1:18094")
        page = client.get(f"/partials/recordings/{session_id}")
        assert page.status_code == 200
        assert "data-sync-offset=" not in page.text
        assert f'href="/recordings/{session_id}/timeline?seg={first_id}"' in page.text
        assert "s001.mp4" in page.text
        # 範囲外の件数は数値の帯のコメント欄（見出し側の部分更新）に出す（2026-12-15 AB 共通）
        status = client.get(f"/partials/recordings/{session_id}?part=status").text
        assert 'title="セッション全体の範囲外で、どの字幕にも入れていないコメント">範囲外 1</small>' in status
        assert '<span class="matrix-seg">区間1</span>' in page.text
        assert '<span class="matrix-seg">区間2</span>' in page.text
        assert ">s1<" not in page.text
        assert "書込み開始基準" not in page.text
        assert "受信時刻" not in page.text
        assert "媒体は書込期間より" not in page.text
        # 旧字幕一覧は転送せずに廃止。録画の行は録画一覧、失敗の再試行はシステムに置く。
        for gone in ("/subtitles", "/partials/subtitles", f"/subtitles/{first_id}", f"/subtitles/session/{session_id}"):
            assert client.get(gone).status_code == 404
        listing = client.get("/recordings")
        assert listing.status_code == 200 and "demo" in listing.text and " cue" not in listing.text
        assert 'id="retry-failed-speech"' not in client.get("/system").text  # 失敗0件では出さない
        assert client.get("/search?q=本編").status_code == 200
        assert "本編" in client.get("/search?q=本編").text
        viewer = client.get(f"/recordings/{session_id}/timeline?seg={first_id}")
        assert viewer.status_code == 200
        assert f'?seg={first_id}" aria-current="page">区間1</a>' in viewer.text
        assert "書込み開始基準" in viewer.text
        assert "受信時刻 1 件" in viewer.text
        assert "媒体は書込期間より10.0秒短い" in viewer.text
        assert 'data-sync-offset="' + first_id + '"' in viewer.text
        assert 'data-base="5000"' in viewer.text
        assert "開始前" in viewer.text and "ファイルに含まれません" not in viewer.text
        assert '<span class="kind kind-comment">コメント</span>' in viewer.text and ">発話</option>" in viewer.text
        # 行には投稿者名だけ、識別番号と @ID は選んだ行の右列（行内の隠れた詳細）に置く（2026-12-15 AB-1 lite）
        assert '<div class="sub">視聴者</div>' in viewer.text
        assert '<h2 class="num">comment#' in viewer.text and '<dd>視聴者 <span class="sub">@viewer</span></dd>' in viewer.text
        assert "<td>音声</td>" not in viewer.text and ">音声</option>" not in viewer.text
        assert "ツイキャスの投稿時刻は秒単位です。" in viewer.text
        before = client.get(f"/partials/recordings/{session_id}/timeline?seg={first_id}&sync_offset_ms=-400")
        assert before.status_code == 200 and "未保存の補正" in before.text
        with engine.connect() as connection:
            preview_offset = connection.execute(sa.select(segments.c.sync_offset_ms).where(segments.c.id == first_id)).scalar_one()
        assert preview_offset == 5_000
        assert b"00:00:06,000" in first_srt.read_bytes()
        for gone in ("/comments", "/speech", "/speech/cues", "/partials/comments", "/partials/speech", "/partials/speech/cues"):
            assert client.get(gone).status_code == 404
        headers = {"X-CSRF-Token": service.csrf, "Origin": "http://127.0.0.1:18094"}
        response = client.post(
            f"/api/v1/segments/{first_id}/comment-sync", headers=headers, json={"sync_offset_ms": 1500},
        )
        assert response.status_code == 200
        assert response.json()["saved"] and response.json()["srt_state"] == "valid"
        assert b"00:00:02,500" in first_srt.read_bytes()
        conflict = client.post(
            f"/api/v1/segments/{first_id}/comment-sync", headers=headers,
            json={"sync_offset_ms": 0, "expected_sync_offset_ms": 5000},
        )
        assert conflict.status_code == 409 and b"00:00:02,500" in first_srt.read_bytes()
        assert client.post(f"/api/v1/segments/{first_id}/comment-srt", headers=headers, json={}).json()["srt_state"] == "valid"
        assert b"00:00:02,500" in first_srt.read_bytes()
    finally:
        engine.dispose()


def test_cross_search_attributes_speech_to_the_registered_streamer(tmp_path):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18121)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    recording.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        start = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
        session_id, segment_id = "d" * 32, "e" * 32
        video = recording / "s001.mp4"
        speech = recording / "s001_speech.srt"
        video.write_bytes(b"video")
        speech.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nおはよう発話\n\n2\n00:00:03,000 --> 00:00:04,000\nゲストの声\n",
            encoding="utf-8",
        )
        video_id = file_identity(video)
        speech_id = file_identity(speech)
        with engine.begin() as connection:
            streamer_id = int(connection.execute(streamers.insert().values(
                platform="twitcasting", normalized_id="streamer-a", display_name="配信者A", search_key="streamer-a",
                created_at=start.isoformat(), updated_at=start.isoformat(),
            )).inserted_primary_key[0])
            broadcast_id = int(connection.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="ext", account="streamer-a", title="live", streamer_id=streamer_id,
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id=session_id, broadcast_id=broadcast_id, started_at=start.isoformat(),
                ended_at=(start + timedelta(seconds=20)).isoformat(),
                converged_at=(start + timedelta(seconds=20)).isoformat(),
                recording_state="valid", comment_state="complete", mode="instant",
            ))
            connection.execute(segments.insert().values(
                id=segment_id, session_id=session_id, state="valid", temporary_path=str(video.with_suffix(".part")),
                path=str(video), volume_id=str(video_id[0]), file_id=str(video_id[1]),
                duration_ms=20_000, started_at=start.isoformat(), sync_method="first_write_observed",
                size_bytes=video.stat().st_size, raw_retained=False, segment_no=1,
                srt_state="pending", speech_state="completed", ass_state="pending",
                speech_path=str(speech), speech_volume_id=str(speech_id[0]), speech_file_id=str(speech_id[1]),
                transcript_json=json.dumps(parse_srt(speech), ensure_ascii=False), transcript_generation=f"{speech_id[0]}-{speech_id[1]}",
            ))
            connection.execute(comments.insert().values(
                session_id=session_id, event_id="c1", posted_at=(start + timedelta(seconds=1)).isoformat(),
                received_at=(start + timedelta(seconds=1)).isoformat(), author="花子", author_name="花子",
                author_id="hanako", body="こんにちはテスト", saved_at=start.isoformat(),
            ))
            instant_session = "f" * 32
            connection.execute(broadcasts.insert().values(
                platform="tiktok", external_id="instant-ext", account="instant-only", title="instant",
            ))
            instant_broadcast = connection.execute(
                sa.select(broadcasts.c.id).where(broadcasts.c.external_id == "instant-ext")
            ).scalar_one()
            connection.execute(sessions.insert().values(
                id=instant_session, broadcast_id=instant_broadcast, started_at=start.isoformat(),
                ended_at=(start + timedelta(seconds=5)).isoformat(),
                converged_at=(start + timedelta(seconds=5)).isoformat(),
                recording_state="valid", comment_state="complete", mode="instant",
            ))
            connection.execute(streamers.insert().values(
                platform="twitcasting", normalized_id="nobody", display_name="録画なし", search_key="nobody",
                created_at=start.isoformat(), updated_at=start.isoformat(), registered=True,
            ))
            connection.execute(broadcasts.insert().values(
                platform="tiktok", external_id="same-ext", account="streamer-a", title="other",
            ))
            other_broadcast = connection.execute(
                sa.select(broadcasts.c.id).where(broadcasts.c.external_id == "same-ext")
            ).scalar_one()
            connection.execute(sessions.insert().values(
                id="1" * 32, broadcast_id=other_broadcast, started_at=start.isoformat(),
                ended_at=(start + timedelta(seconds=5)).isoformat(),
                converged_at=(start + timedelta(seconds=5)).isoformat(),
                recording_state="valid", comment_state="complete", mode="instant",
            ))
        client = TestClient(service.app, base_url="http://127.0.0.1:18121")
        speech_hit = client.get("/search?q=おはよう")
        assert speech_hit.status_code == 200
        assert "おはよう発話" in speech_hit.text and "配信者A" in speech_hit.text and "@streamer-a" in speech_hit.text
        assert f'href="/recordings/{session_id}/timeline?seg={segment_id}&amp;kind=speech' in speech_hit.text
        assert '<span class="kind kind-speech">発話</span>' in speech_hit.text
        assert "こんにちはテスト" not in speech_hit.text
        partial = client.get("/partials/search?q=おはよう")
        assert partial.status_code == 200 and "おはよう発話" in partial.text and "配信者A" in partial.text
        by_name = client.get("/search?author=配信者A").text
        assert "おはよう発話" in by_name and "ゲストの声" in by_name and "こんにちはテスト" not in by_name
        by_id = client.get("/search?author=streamer-a").text
        assert "おはよう発話" in by_id and "ゲストの声" in by_id
        by_commenter = client.get("/search?author=花子").text
        assert "こんにちはテスト" in by_commenter
        assert "おはよう発話" not in by_commenter
        assert '<span class="kind kind-speech">発話</span>' not in by_commenter
        assert "こんにちはテスト" in client.get("/search?q=テスト").text
        assert "おはよう発話" not in client.get("/search?q=テスト").text
        mixed = client.get("/search").text
        assert mixed.index("ゲストの声") < mixed.index("こんにちはテスト") < mixed.index("おはよう発話")
        assert "おはよう発話" not in client.get("/search?q=おはよう&date_from=2026-11-30&date_to=2026-11-30").text
        assert "おはよう発話" in client.get("/search?q=おはよう&date_from=2026-11-29&date_to=2026-11-29").text
        viewer = client.get(f"/recordings/{session_id}/timeline?seg={segment_id}")
        assert viewer.status_code == 200 and "おはよう発話" in viewer.text
        # UI§8.1.1：見出しは「表示名 @ID」
        assert '<h1>配信者A' in viewer.text and '@streamer-a' in viewer.text
        comments_only = client.get("/search?kind=comment").text
        assert "こんにちはテスト" in comments_only and "おはよう発話" not in comments_only and '<span class="kind kind-speech">発話</span>' not in comments_only
        speech_only = client.get("/search?kind=speech").text
        assert "おはよう発話" in speech_only and "ゲストの声" in speech_only and "こんにちはテスト" not in speech_only
        assert 'aria-current="page">発話</a>' in speech_only and "kind=speech" in speech_only
        speech_partial = client.get("/partials/search?kind=speech").text
        assert "おはよう発話" in speech_partial and "こんにちはテスト" not in speech_partial
        assert client.get("/search?kind=other").status_code == 422
        listed = client.get("/search").text
        # 選択肢は表示名だけ（無ければID）。IDやサービスは足さない。
        assert 'value="twitcasting/streamer-a">配信者A</option>' in listed
        assert 'value="tiktok/streamer-a">streamer-a</option>' in listed
        assert 'value="tiktok/instant-only">instant-only' in listed
        assert "録画なし" not in listed and "nobody" not in listed
        # 配信者一覧の「履歴」から録画の無い配信者を選んでも、ID表記の別要素を増やさず表示名で選ばれる。
        nobody = client.get("/recordings?platform=twitcasting&account=twitcasting/nobody").text
        assert 'value="twitcasting/nobody" selected>録画なし</option>' in nobody
        chosen = client.get("/search?account=twitcasting/streamer-a").text
        assert "おはよう発話" in chosen and "こんにちはテスト" in chosen
        assert "おはよう発話" not in client.get("/search?account=tiktok/instant-only").text
        assert client.get("/search?account=not-a-choice").status_code == 422
        assert 'value="twitcasting/streamer-a"' in client.get("/recordings").text
        assert 'value="tiktok/instant-only"' in client.get("/recordings").text
        with engine.begin() as connection:
            connection.execute(segments.update().where(segments.c.id == segment_id).values(speech_file_id="1" if speech_id[1] != 1 else "2"))
        assert "おはよう発話" in client.get("/search?q=おはよう").text
        assert "こんにちはテスト" in client.get("/search?q=テスト").text
        for path in ("/search", "/recordings"):
            assert "ローカル試験入力" in client.get(path).text
        service.target = replace(service.target, dedicated=False)
        for path in ("/search", "/recordings", "/partials/search", "/partials/recordings"):
            assert "ローカル試験入力" not in client.get(path).text
            assert client.get(f"{path}?platform=fixture").status_code == 422
    finally:
        engine.dispose()
