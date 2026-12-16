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
        assert "<span>コメント</span>" in html and "発話＋コメント" not in html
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
            assert "gaps-title" not in body
            assert "コメントの盛り上がり" in body and "2.5 件/分" in body
            assert "<span>発話＋コメント</span>" in body
            # 2026-12-16：各分は高さ一様のセルで、段階は色だけ。凡例も5つの同じ四角。
            assert 'class="heat-cell heat-4" x="0" y="0" width="60000" height="28"' in body
            assert 'class="heat-cell heat-3" x="60000" y="0" width="60000" height="28"' in body
            assert '少 <i class="heat-0"></i><i class="heat-1"></i><i class="heat-2"></i><i class="heat-3"></i><i class="heat-4"></i> 多' in body
            # 表と同じグリッドの中で、表→右の列→盛り上がりの順（1280px以上の配置はCSSのグリッドで決める）
            grid = body[body.index('<div class="rec-grid">'):]
            assert grid.index('id="files-title"') < grid.index('class="rec-side"') < grid.index('<section class="card activity-section"')
            assert f'/recordings/{SID}/timeline?seg={SEG}&amp;at=60000#at">00:01:00〜</a>' in body
        assert "author=hanako&amp;author_mode=id_exact" in html and "匿名 2 件は含めない" in html

        page = client.get(f"/recordings/{SID}/timeline?seg={SEG}&at=60000&page_size=4").text
        assert 'class="heat-cell heat-1"' in page and 'class="heat-cell heat-4"' in page
        # 発話6件とコメント1件が0〜59秒にあり、60秒以降の最初の行（65秒のコメント）は2ページ目
        assert 'id="at"' in page and "本文1" in page and "本文0" not in page
        assert "5〜8 件目" in page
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
