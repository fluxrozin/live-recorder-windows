"""コメント統計（盛り上がりのヒートマップ・人の内訳・速度・常連・タイムラインの再生位置指定）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from starlette.testclient import TestClient

from live_recorder_windows.comment_stats import per_minute, regulars, session_activity, session_people_counts
from live_recorder_windows.database import comments, streamers
from test_extended_ass_stage2 import SAMPLE_SRT, _make_service, _seed_segment

SID = "a" * 32
SEG = "b" * 32
START = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)


def _seed_comments(engine, session_id: str = SID, prefix: str = "ev") -> None:
    rows = [
        (5, dict(author="花子", author_id="hanako", author_name="花子")),
        (65, dict(author="花子", author_id="hanako", author_name="花子")),
        (70, dict(author="太郎", author_id=None, author_name="太郎")),
        (75, dict(author="匿名", is_anonymous=True, anonymous_number=1)),
        (80, dict(author="匿名", is_anonymous=True, anonymous_number=2)),
    ]
    with engine.begin() as conn:
        for index, (second, who) in enumerate(rows):
            at = (START + timedelta(seconds=second)).isoformat()
            conn.execute(comments.insert().values(
                session_id=session_id, event_id=f"{prefix}-{index}", body=f"本文{index}", posted_at=at, received_at=at, **who,
            ))


def test_session_activity_counts_speech_and_comments_per_minute(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18271)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        _seed_comments(engine)
        a = session_activity(engine, service.settings, SID)
        [part] = a["parts"]
        assert [(b["speech"], b["comment"], b["total"], b["level"]) for b in part["bins"]] == [(6, 1, 7, 4), (0, 4, 4, 3)]
        assert part["speech_reason"] == "ok" and a["speech_missing"] is False
        assert [(p["start_ms"], p["total"]) for p in a["peaks"]] == [(0, 7), (60_000, 4)]
        assert a["comments"] == 5 and a["people"] == 2 and a["anonymous"] == 2
        assert [(p["name"], p["author_id"], p["count"]) for p in a["top"]] == [("花子", "hanako", 2), ("太郎", None, 1)]
        assert a["speed_avg"] == 2.5 and a["speed_max"] == 4
        assert session_people_counts(engine, [SID]) == {SID: 2}
    finally:
        engine.dispose()


def test_session_activity_without_speech_counts_comments_only(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18272)
    try:
        _seed_segment(engine, recording, srt_text=None, speech_state="failed")
        _seed_comments(engine)
        a = session_activity(engine, service.settings, SID)
        assert a["speech_missing"] is True
        assert [b["total"] for b in a["parts"][0]["bins"]] == [1, 4]
        client = TestClient(service.app, base_url="http://127.0.0.1:18272")
        html = client.get(f"/recordings/{SID}").text
        # 全区間で文字起こしを確認できないときは凡例を「コメント」にし、コメントだけで数えたことを注記する（UI§9.2）
        assert '<span class="lg">コメント 少 ' in html and "発話＋コメント" not in html
        assert "文字起こしの結果を確認できないため、コメントだけで数えています。" in html
        assert per_minute(3, None) is None and per_minute(0, 60_000) == 0
    finally:
        engine.dispose()


def test_recording_detail_shows_activity_and_timeline_jumps_to_position(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18273)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        _seed_comments(engine)
        client = TestClient(service.app, base_url="http://127.0.0.1:18273")
        html = client.get(f"/recordings/{SID}").text
        for body in (html, client.get(f"/partials/recordings/{SID}").text):
            assert 'id="gaps"' not in body
            assert "コメントの盛り上がり" in body and "2.5件/分・4件/分" in body
            # 2026-12-16：各分は高さ一様のセルで、段階は色だけ。凡例も5つの同じ四角。
            assert '<span class="lg">発話＋コメント 少 <i class="heat-0"></i><i class="heat-1"></i><i class="heat-2"></i><i class="heat-3"></i><i class="heat-4"></i> 多</span>' in body
            assert '<rect class="heat-4" x="0.04" width="0.92" y="0" height="30"><title>00:00:00.000〜：発話 6／コメント 1／合計 7</title>' in body
            assert '<rect class="heat-3" x="1.04" width="0.92" y="0" height="30">' in body
            assert "コメントだけで数えています" not in body
            # 区間と成果物の後に、取得の記録とコメント（盛り上がり）の右の列
            assert body.index('id="files-title"') < body.index('id="facts-title"') < body.index('id="cmt-title"') < body.index('id="heat-title"')
            # 帯は支援技術から隠し、同じ情報への経路として上位の表（タイムラインへのリンク）を置く
            assert f'/recordings/{SID}/timeline?seg={SEG}&amp;at=60000#at">00:01:00〜</a>' in body
            assert '<caption class="sr-only">盛り上がりの上位</caption>' in body
        assert "author=hanako&amp;author_mode=id_exact" in html and "2人（匿名 2件）" in html

        page = client.get(f"/recordings/{SID}/timeline?seg={SEG}&at=60000&page_size=4").text
        # 読むの右列の「コメントの密度」（青）：各分のコメント件数、押すとその位置
        assert "コメントの密度（区間1）" in page and "：コメント 4</title>" in page
        assert f"timeline?seg={SEG}&amp;page_size=4&amp;at=60000#at" in page
        # 発話6件とコメント1件が0〜59秒にあり、60秒以降の最初の行（65秒のコメント）は2ページ目
        assert 'id="at"' in page and "本文1" in page and "本文0" not in page
        assert "11件・2 / 3ページ" in page
        assert client.get(f"/recordings/{SID}/timeline?seg={SEG}&at=-1").status_code == 422
    finally:
        engine.dispose()


def test_streamer_panel_shows_per_broadcast_counts_and_regulars(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18274)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        _seed_segment(engine, recording, session_id="c" * 32, segment_id="d" * 32)  # 同じ配信者の別の配信回
        _seed_comments(engine)
        _seed_comments(engine, session_id="c" * 32, prefix="ev2")
        now = START.isoformat()
        with engine.begin() as conn:
            streamer_id = int(conn.execute(streamers.insert().values(
                platform="twitcasting", normalized_id="streamer-s2", display_name="配信者A", search_key="配信者a",
                created_at=now, updated_at=now,
            )).inserted_primary_key[0])
        assert [(p["name"], p["sessions"], p["count"]) for p in regulars(engine, "twitcasting", "streamer-s2")] == [
            ("花子", 2, 4), ("太郎", 2, 2),
        ]
        client = TestClient(service.app, base_url="http://127.0.0.1:18274")
        html = client.get(f"/partials/streamers/{streamer_id}/panel").text
        # 常連は名前と配信回数。最近の録画にはコメントした人数と速度を出さない（2026-12-15）
        assert "常連" in html and "2回" in html and ">人数<" not in html and "件/分" not in html
        assert "account=twitcasting/streamer-s2&amp;author=hanako&amp;author_mode=id_exact" in html
        found = client.get("/search?kind=comment&account=twitcasting/streamer-s2&author=hanako&author_mode=id_exact")
        assert found.status_code == 200 and "本文1" in found.text
    finally:
        engine.dispose()
