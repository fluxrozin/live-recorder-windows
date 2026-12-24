"""M4 録画コア（配信者入力・両サービス判定・再試行予算・手動停止抑止・監視猶予・欠損）の検証。"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from live_recorder_windows.capture import Broadcast, Comment, safe_streamer_dir
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, open_database, sessions, streamers
from live_recorder_windows.monitor import MonitorScheduler, ProbeResult, max_patrol_interval_seconds
from live_recorder_windows.recorder import Events
from live_recorder_windows.retry_budget import (
    budget_owner_key,
    is_broadcast_auto_suppressed,
    list_gaps,
    record_gap,
    reserve_attempt,
    suppress_broadcast_auto,
)
from live_recorder_windows.streamers import (
    StreamerError,
    archive_streamer,
    create_streamer,
    ensure_unregistered_streamer,
    list_streamers,
    parse_instant_url,
    parse_streamer_input,
    reorder_streamers,
    update_streamer,
    validate_account,
)
from live_recorder_windows.tiktok import TikTokCommentBuffer, parse_room_response
from live_recorder_windows.twitcasting import parse_ws_anonymous_number, probe_current_live_response


def test_max_patrol_interval_follows_monitored_count():
    assert max_patrol_interval_seconds(45, 3, 0) is None
    assert max_patrol_interval_seconds(45, 3, 1) == 3
    assert max_patrol_interval_seconds(45, 3, 2) == 3
    assert max_patrol_interval_seconds(45, 3, 3) == pytest.approx((60 / 45 + 0.1) * 3)
    assert max_patrol_interval_seconds(45, 3, 2, halved=True) == pytest.approx((60 / 45 + 0.1) * 4)
    assert max_patrol_interval_seconds(10, 8, 1) == 8
    assert max_patrol_interval_seconds(5, 8, 1) == pytest.approx(60 / 5 + 0.1)
    assert max_patrol_interval_seconds(5, 8, 3) == pytest.approx((60 / 5 + 0.1) * 3)


def test_streamer_input_normalization_and_rejection():
    assert parse_streamer_input("tiktok", "@User_Name.1") == ("tiktok", "user_name.1")
    assert parse_streamer_input("tiktok", "https://www.tiktok.com/@User_Name.1/live") == ("tiktok", "user_name.1")
    assert parse_streamer_input("twitcasting", "https://twitcasting.tv/c:sample_01/") == ("twitcasting", "c:sample_01")
    assert parse_instant_url("https://m.tiktok.com/@alpha/live", dedicated=False) == (
        "tiktok", "alpha", "https://www.tiktok.com/@alpha/live",
    )
    assert parse_instant_url(
        "https://www.tiktok.com/@alpha/live?foo=1&next=%2Fignored", dedicated=False,
    ) == ("tiktok", "alpha", "https://www.tiktok.com/@alpha/live")
    assert parse_instant_url(
        "https://m.tiktok.com/@User_Name.1/live?is_from_webapp=1", dedicated=False,
    ) == ("tiktok", "user_name.1", "https://www.tiktok.com/@user_name.1/live")
    with pytest.raises(StreamerError):
        parse_instant_url("https://www.tiktok.com/@alpha/live?foo=1#room", dedicated=False)
    for bad_plat, bad_val in [
        ("tiktok", "a..b"),
        ("tiktok", "https://www.tiktok.com/@alpha/live?foo=1"),
        ("tiktok", "https://evil.example/@alpha/live"),
        ("twitcasting", "https://user:pass@twitcasting.tv/foo"),
        ("twitcasting", "https://twitcasting.tv/foo#frag"),
        ("twitcasting", "foo\\bar"),
        ("twitcasting", "https://twitcasting.tv/foo%2fbar"),
    ]:
        with pytest.raises(StreamerError):
            parse_streamer_input(bad_plat, bad_val)


def test_streamer_url_for_other_service_names_the_right_service():
    with pytest.raises(StreamerError) as tiktok_url:
        parse_streamer_input("twitcasting", "https://www.tiktok.com/@alpha/live")
    assert tiktok_url.value.message == "TikTokのURLです。サービスを「TikTok」にしてください"
    assert tiktok_url.value.fields == {"platform": tiktok_url.value.message}
    with pytest.raises(StreamerError) as twitcasting_url:
        parse_streamer_input("tiktok", "https://twitcasting.tv/alpha")
    assert "サービスを「ツイキャス」" in twitcasting_url.value.message


def test_streamer_list_relative_time_and_probe_reason_labels():
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from live_recorder_windows.web import Web

    now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    stub = SimpleNamespace(dt=lambda value, fmt: value.strftime(fmt))
    assert Web.ago(stub, None) == "未確認"
    assert Web.ago(stub, (now - timedelta(seconds=20)).isoformat(), now) == "20秒前"
    assert Web.ago(stub, now - timedelta(minutes=5), now) == "5分前"
    assert Web.ago(stub, now - timedelta(hours=3), now) == "3時間前"
    assert Web.ago(stub, now - timedelta(days=2), now) == ""
    assert Web.probe_reason("rate_limited_429") == "アクセスが制限されています（429）"
    assert Web.probe_reason("http_502") == "HTTP 502 エラー"
    assert Web.probe_reason("missing_live_room") == "応答を確認できませんでした"
    assert Web.probe_reason("接続がタイムアウトしました") == "接続がタイムアウトしました"


def test_twitcasting_colon_usernames_and_encoded_urls(tmp_path):
    valid_cases = [
        ("https://twitcasting.tv/c:sample_01", "c:sample_01"),
        ("https://twitcasting.tv/g:10891234567890", "g:10891234567890"),
        ("https://twitcasting.tv/f:123456", "f:123456"),
        ("https://twitcasting.tv/ig:user.name", "ig:user.name"),
        ("https://twitcasting.tv/c:user-1", "c:user-1"),
        ("https://twitcasting.tv/c%3Asample_01", "c:sample_01"),
        ("https://twitcasting.tv/g%3A10891234567890/", "g:10891234567890"),
    ]
    for raw_url, expected_id in valid_cases:
        assert parse_instant_url(raw_url, dedicated=False) == (
            "twitcasting", expected_id, f"https://twitcasting.tv/{expected_id}",
        )
        assert parse_streamer_input("twitcasting", raw_url) == ("twitcasting", expected_id)
        assert validate_account("twitcasting", expected_id) == expected_id
    for raw_url, expected_id in [
        ("https://twitcasting.tv/c:foo?x=1", "c:foo"),
        ("https://twitcasting.tv/c%3Asample_01?ref=%2E%2E%2Fsecret", "c:sample_01"),
    ]:
        assert parse_instant_url(raw_url, dedicated=False) == (
            "twitcasting", expected_id, f"https://twitcasting.tv/{expected_id}",
        )
        with pytest.raises(StreamerError):
            parse_streamer_input("twitcasting", raw_url)

    for bad_url in [
        "https://twitcasting.tv/:foo",
        "https://twitcasting.tv/foo:",
        "https://twitcasting.tv/c::foo",
        "https://twitcasting.tv/c:..",
        "https://twitcasting.tv/c:a..b",
        "https://twitcasting.tv/c%2Ffoo",
        "https://twitcasting.tv/c:foo#frag",
        "https://user:pass@twitcasting.tv/foo?x=1",
        "https://twitcasting.tv/c:foo?x=1#live",
    ]:
        with pytest.raises(StreamerError):
            parse_instant_url(bad_url, dedicated=False)

    engine = open_database(tmp_path / "colon.sqlite3", 5000)
    try:
        folder = safe_streamer_dir(engine, "g:10891234567890")
        assert ":" not in folder and folder.startswith("g_10891234567890_")
    finally:
        engine.dispose()


def test_registration_compacts_sort_orders_without_changing_existing_order(tmp_path):
    engine = open_database(tmp_path / "app.sqlite3", 5000)
    try:
        first = create_streamer(engine, platform="tiktok", identifier="first")
        second = create_streamer(engine, platform="twitcasting", identifier="second")
        with engine.begin() as connection:
            connection.execute(streamers.update().where(streamers.c.id == first["id"]).values(sort_order=2_000_000_000))
        third = create_streamer(engine, platform="tiktok", identifier="third")
        rows, revision = list_streamers(engine, order_mode="custom")
        assert [(row["id"], row["sort_order"]) for row in rows] == [
            (second["id"], 1), (first["id"], 2), (third["id"], 3),
        ]
        assert revision == 3
    finally:
        engine.dispose()


def test_streamer_crud_monitoring_off_rule_and_reorder(tmp_path):
    engine = open_database(tmp_path / "app.sqlite3", 5000)
    try:
        # Unregistered instant streamer is excluded from registered list and order.
        unreg_id = ensure_unregistered_streamer(engine, "tiktok", "instant_only")
        rows, rev = list_streamers(engine, order_mode="custom")
        assert rows == []
        assert rev == 0

        # Formal registration reuses unregistered row ID.
        s1 = create_streamer(engine, platform="tiktok", identifier="@instant_only", display_name="配信者A")
        assert s1["id"] == unreg_id
        s2 = create_streamer(engine, platform="twitcasting", identifier="caster_b", display_name="配信者B")
        with pytest.raises(StreamerError) as dup:
            create_streamer(engine, platform="twitcasting", identifier="caster_b")
        assert dup.value.status == 409

        # Monitoring OFF disables standalone recording_enabled change while preserving saved value.
        updated, stop_auto = update_streamer(engine, s1["id"], monitoring_enabled=False)
        assert updated["monitoring_enabled"] is False
        assert updated["recording_enabled"] is True
        assert stop_auto is True
        with pytest.raises(StreamerError) as rejected:
            update_streamer(engine, s1["id"], recording_enabled=False)
        assert rejected.value.status == 409

        # Simultaneous edit enabling monitoring and toggling recording succeeds.
        updated2, _ = update_streamer(engine, s1["id"], monitoring_enabled=True, recording_enabled=False)
        assert updated2["monitoring_enabled"] is True
        assert updated2["recording_enabled"] is False

        # Atomic reorder with revision conflict check.
        rows, rev = list_streamers(engine, order_mode="custom")
        assert [r["id"] for r in rows] == [s1["id"], s2["id"]]
        new_rev = reorder_streamers(engine, [s2["id"], s1["id"]], rev)
        assert new_rev == rev + 1
        with pytest.raises(StreamerError) as conflict:
            reorder_streamers(engine, [s1["id"], s2["id"]], rev)
        assert conflict.value.status == 409
        rows_after, _ = list_streamers(engine, order_mode="custom")
        assert [r["id"] for r in rows_after] == [s2["id"], s1["id"]]

        # Archive sets sort_order=NULL and excludes from active list; re-register restores same ID.
        archived, _ = archive_streamer(engine, s1["id"])
        assert archived["sort_order"] is None and archived["archived_at"] is not None
        reactivated = create_streamer(engine, platform="tiktok", identifier="instant_only", display_name="復帰A")
        assert reactivated["id"] == s1["id"]
    finally:
        engine.dispose()


def test_tiktok_room_parser_and_comment_buffer():
    live_body = b'{"data":{"liveRoom":{"status":2,"streamId":"987654","roomId":"111222","title":"hello"}}}'
    p_live = parse_room_response("alice", 200, "application/json", live_body)
    assert p_live.state == "LIVE" and p_live.stream_id == "987654" and p_live.room_id == "111222"

    # status==2 without streamId falls back to roomId; without either ID it remains UNKNOWN.
    room_only = b'{"data":{"liveRoom":{"status":2,"roomId":"111222"}}}'
    p_room = parse_room_response("alice", 200, "application/json", room_only)
    assert p_room.state == "LIVE" and p_room.stream_id is None and p_room.room_id == "111222"
    no_id = b'{"data":{"liveRoom":{"status":2}}}'
    assert parse_room_response("alice", 200, "application/json", no_id).state == "UNKNOWN"
    assert parse_room_response("alice", 200, "application/json", b'{"data":{"liveRoom":{"status":4}}}').state == "OFFLINE"
    assert parse_room_response("alice", 200, "application/json", b'{"data":{"liveRoom":{"status":1}}}').state == "UNKNOWN"
    assert parse_room_response("alice", 200, "application/json", b'{"data":{"liveRoom":{"status":3}}}').state == "UNKNOWN"
    assert parse_room_response("alice", 429, "text/html", b"").state == "UNKNOWN"
    assert parse_room_response("alice", 503, "text/html", b"err").state == "ERROR"

    buf = TikTokCommentBuffer("987654", "111222", limit=2)
    now = datetime.now(UTC)
    assert buf.push(Comment("1", "a", "u", now)) == []
    assert buf.push(Comment("2", "b", "u", now)) == []
    assert buf.push(Comment("3", "c", "u", now)) == []
    assert buf.dropped == 1
    assert buf.verify("987654", "111222") is True
    assert [c.event_id for c in buf.flush_verified()] == ["1", "2"]

    bad_buf = TikTokCommentBuffer("987654", "111222")
    bad_buf.push(Comment("1", "a", "u", now))
    assert bad_buf.verify("987654", "999999") is False
    assert bad_buf.dropped == 1


def test_twitcasting_probe_and_anonymous_ws_matching():
    assert probe_current_live_response("u", 404, {})[0] == "UNKNOWN"
    assert probe_current_live_response("u", 404, {"error": {"code": 404, "message": "Not Found"}})[0] == "OFFLINE"
    assert probe_current_live_response("u", 200, {"movie": {"is_live": False}})[0] == "OFFLINE"
    assert probe_current_live_response("u", 200, {"movie": {"id": "123", "is_live": True, "is_protected": True, "is_membership": False, "is_premier": False}})[0] == "RESTRICTED"
    assert parse_ws_anonymous_number({"movie_id": "123", "id": "555", "isAnonymous": True, "author": {"name": "匿名コメント#23"}}, "123") == ("555", 23)
    assert parse_ws_anonymous_number({"movie_id": "999", "id": "555", "isAnonymous": True, "author": {"name": "匿名コメント#23"}}, "123") is None
    assert parse_ws_anonymous_number({"movie_id": "123", "id": "555", "isAnonymous": False, "author": {"name": "匿名コメント#23"}}, "123") is None
    assert parse_ws_anonymous_number(
        {"type": "comment", "id": 989, "isAnonymous": True, "author": {"name": "匿名コメント#989"}}, "777",
    ) == ("989", 989)
    assert parse_ws_anonymous_number(
        {"type": "gift", "id": 989, "isAnonymous": True, "author": {"name": "匿名コメント#989"}}, "777",
    ) is None


def test_retry_budget_suppression_gaps_and_monitor_grace(tmp_path):
    engine = open_database(tmp_path / "app.sqlite3", 5000)
    try:
        _, settings = read_toml(tmp_path.parent if False else __import__("pathlib").Path("config.toml"))
        s = create_streamer(engine, platform="twitcasting", identifier="live_user")
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="777", account="live_user", streamer_id=s["id"],
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id="a" * 32, broadcast_id=bid, started_at=datetime.now(UTC).isoformat(),
                recording_state="active", comment_state="active", mode="auto",
            ))

        # Budget: initial does not consume, max_attempts=1 allows 1 reconnect then exhausts.
        key = budget_owner_key("auto", bid, "a" * 32, "recording")
        assert reserve_attempt(engine, owner_key=key, job_kind="recording", max_attempts=1)[0] is True
        assert reserve_attempt(engine, owner_key=key, job_kind="recording", max_attempts=1)[0] is True
        ok, _, reason = reserve_attempt(engine, owner_key=key, job_kind="recording", max_attempts=1)
        assert ok is False and reason == "retry_exhausted"

        # New instant session gets its own independent budget even on the same broadcast.
        inst_key = budget_owner_key("instant", bid, "b" * 32, "recording")
        assert reserve_attempt(engine, owner_key=inst_key, job_kind="recording", max_attempts=1)[0] is True

        # Broadcast-level manual stop suppression persists.
        suppress_broadcast_auto(engine, bid, "manual_stop")
        assert is_broadcast_auto_suppressed(engine, bid) == (True, "manual_stop")

        # Gaps persist and are never overwritten.
        record_gap(engine, session_id="a" * 32, job_kind="recording", gap_kind="confirmed", reason="stall")
        assert len(list_gaps(engine, "a" * 32)) == 1

        # Monitor grace period and unconfirmed orphan convergence.
        stopped = []

        class StubRecorder:
            def __init__(self):
                self.active_item = type("A", (), {"id": "a" * 32, "broadcast_id": bid, "orphan_candidate": False})()
            def find_active_for_account(self, p, a):
                return self.active_item
            def stop_internal(self, sid, *, reason, unconfirmed=False):
                stopped.append((sid, reason, unconfirmed))
                self.active_item = None
            def start_auto(self, b, sid):
                return None
            def open_session_id(self, platform, account, external_id=None):
                return None
            def close_open_session(self, session_id, *, reason, unconfirmed=False):
                return False

        stub = StubRecorder()
        probes = [
            ProbeResult("OFFLINE", reason="ended"),
            ProbeResult("LIVE", Broadcast("twitcasting", "live_user", "777", "t")),
            ProbeResult("OFFLINE", reason="ended"),
            ProbeResult("OFFLINE", reason="ended"),
        ]
        sched = MonitorScheduler(settings, engine, stub, Events(), probe_fn=lambda p, a: probes.pop(0))
        sched.check_streamer(s, now_monotonic=100.0)
        assert stopped == []  # Grace not expired
        sched.check_streamer(s, now_monotonic=105.0)  # LIVE cancels grace
        sched.check_streamer(s, now_monotonic=110.0)  # New OFFLINE starts grace
        assert stopped == []
        sched.check_streamer(s, now_monotonic=130.0)  # Grace expired (15s) + reconfirmed
        assert stopped == [("a" * 32, "broadcast_ended", False)]
    finally:
        engine.dispose()


def test_tiktok_status_1_no_backoff_stream_id_fallback_and_no_double_probe(tmp_path):
    import json
    import threading
    import time
    from pathlib import Path
    from unittest.mock import patch

    import httpx
    import sqlalchemy as sa

    from live_recorder_windows import capture as capture_mod
    from live_recorder_windows.database import streamers as streamers_tbl
    from live_recorder_windows.external import Budget
    from live_recorder_windows.runtime import Target, prepare_dedicated
    from live_recorder_windows.tiktok import probe_room, record_tiktok_live

    # 1) status 1 / 3 are UNKNOWN with backoff=False; 403/429/503 set backoff=True.
    p1 = parse_room_response("alice", 200, "application/json", b'{"data":{"liveRoom":{"status":1}}}')
    p3 = parse_room_response("alice", 200, "application/json", b'{"data":{"liveRoom":{"status":3}}}')
    assert p1.state == "UNKNOWN" and p1.reason == "status_1_ambiguous" and p1.backoff is False
    assert p3.state == "UNKNOWN" and p3.reason == "status_3_ambiguous" and p3.backoff is False
    assert parse_room_response("alice", 403, "text/html", b"").backoff is True
    assert parse_room_response("alice", 429, "text/html", b"").backoff is True
    assert parse_room_response("alice", 503, "text/html", b"").backoff is True

    # 2) status==2 extracts Stream ID from streamData.pull_data.stream_data when top-level streamId is absent;
    #    roomId alone is still rejected as live_without_stream_id.
    stream_data_inner = json.dumps({"common": {"stream_id": "stream-nested-999"}})
    nested_payload = json.dumps({
        "data": {
            "liveRoom": {
                "status": 2,
                "roomId": "room-123",
                "title": "live!",
                "streamData": {"pull_data": {"stream_data": stream_data_inner}},
            }
        }
    }).encode("utf-8")
    p_nested = parse_room_response("alice", 200, "application/json", nested_payload)
    assert p_nested.state == "LIVE" and p_nested.stream_id == "stream-nested-999" and p_nested.room_id == "room-123"

    # status==2 with roomId only falls back to roomId as LIVE; with neither streamId nor roomId it stays UNKNOWN.
    room_only = json.dumps({"data": {"liveRoom": {"status": 2, "roomId": "room-123"}}}).encode("utf-8")
    p_room_fb = parse_room_response("alice", 200, "application/json", room_only)
    assert p_room_fb.state == "LIVE" and p_room_fb.stream_id is None and p_room_fb.room_id == "room-123"

    no_id = json.dumps({"data": {"liveRoom": {"status": 2}}}).encode("utf-8")
    p_no_id = parse_room_response("alice", 200, "application/json", no_id)
    assert p_no_id.state == "UNKNOWN" and p_no_id.reason == "live_without_stream_id" and p_no_id.backoff is False

    # TikTokCommentBuffer with roomId fallback verifies by matching room_id even if SDK observes a distinct stream_id.
    fb_buf = TikTokCommentBuffer(None, "room-123")
    assert fb_buf.verify("real-stream-999", "room-123") is True
    fb_buf_bad = TikTokCommentBuffer(None, "room-123")
    assert not TikTokCommentBuffer("same-number", "same-number").verify("different-stream", "same-number")
    assert fb_buf_bad.verify("real-stream-999", "other-room-456") is False

    # 3) probe_room matches Streamlink 8.6.3 URL/params and reserves against MONITOR_MAX_PER_MIN (10/min)
    #    so lowering tiktok_monitor_rate leaves headroom for manual checks.
    _, settings = read_toml(Path("config.toml"))
    settings["monitoring"]["tiktok_monitor_rate"] = 6
    settings["monitoring"]["tiktok_min_gap_seconds"] = 0.0  # 模擬通信では共有枠を検証し、実時間の待機を省く。
    seen_urls: list[str] = []

    def _transport(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, json={"data": {"liveRoom": {"status": 1}}})

    budget = Budget(tmp_path / "b.sqlite3", lock_path=tmp_path / "b.lock")
    with httpx.Client(transport=httpx.MockTransport(_transport)) as hc:
        for _ in range(8):
            res = probe_room(hc, budget, "alice", settings, expires=time.time() + 60.0)
    assert res.state == "UNKNOWN" and res.backoff is False
    assert len(seen_urls) == 8
    assert seen_urls[0].startswith("https://www.tiktok.com/api-live/user/room?")
    assert "staleTime=600000" in seen_urls[0]

    # 4) MonitorScheduler does NOT back off on status_1_ambiguous and immediately catches status==2 -> start_auto.
    engine = open_database(tmp_path / "mon.sqlite3", 5000)
    try:
        s = create_streamer(engine, platform="tiktok", identifier="alice")
        started_auto: list[tuple[Broadcast, int]] = []

        class StubRecorder:
            lock = threading.Lock()
            active: dict = {}

            def find_active_for_account(self, p, a):
                return None

            def start_auto(self, b, sid):
                started_auto.append((b, sid))
                return {"session_id": "s1"}

            def open_session_id(self, platform, account, external_id=None):
                return None

            def close_open_session(self, session_id, *, reason, unconfirmed=False):
                return False

        live_b = Broadcast("tiktok", "alice", "stream-nested-999", "live!", room_id="room-123")
        sequence = [
            ProbeResult("UNKNOWN", None, "status_1_ambiguous", backoff=False),
            ProbeResult("UNKNOWN", None, "status_1_ambiguous", backoff=False),
            ProbeResult("LIVE", live_b, "", backoff=False),
            ProbeResult("UNKNOWN", None, "http_403_unconfirmed", backoff=True),
        ]
        probe_calls = {"n": 0}

        def _probe(p, a):
            probe_calls["n"] += 1
            return sequence.pop(0)

        sched = MonitorScheduler(settings, engine, StubRecorder(), Events(), probe_fn=_probe)
        settings["monitoring"]["tiktok_monitor_rate"] = 0.005
        assert sched.diagnostics()["tiktok"]["configured_rate"] == 0.005
        sched._tick_once("tiktok", now_monotonic=100.0)
        sched._tick_once("tiktok", now_monotonic=131.0)  # Must NOT be skipped by backoff! (past 30s per-streamer gap)
        assert probe_calls["n"] == 2
        with engine.connect() as conn:
            cf = conn.scalar(sa.select(streamers_tbl.c.consecutive_failures).where(streamers_tbl.c.id == s["id"]))
        assert cf == 0 and sched.warnings == []

        sched._tick_once("tiktok", now_monotonic=162.0)  # Transitions 1 -> 2 and triggers start_auto!
        assert probe_calls["n"] == 3 and len(started_auto) == 1
        assert started_auto[0][0].external_id == "stream-nested-999"

        # 403 (backoff=True) STILL triggers backoff on the next tick.
        sched._tick_once("tiktok", now_monotonic=193.0)
        sched._tick_once("tiktok", now_monotonic=194.0)
        assert probe_calls["n"] == 4
        # budget_wait must NOT overwrite monitor_state or trigger backoff.
        sched2 = MonitorScheduler(
            settings, engine, StubRecorder(), Events(),
            probe_fn=lambda p, a: ProbeResult("UNKNOWN", None, "共有外部枠の上限に達しています（待機中）", backoff=False, budget_wait=True),
        )
        with engine.connect() as conn:
            before_state = conn.scalar(sa.select(streamers_tbl.c.monitor_state).where(streamers_tbl.c.id == s["id"]))
        sched2._tick_once("tiktok", now_monotonic=200.0)
        with engine.connect() as conn:
            after_state = conn.scalar(sa.select(streamers_tbl.c.monitor_state).where(streamers_tbl.c.id == s["id"]))
        assert after_state == before_state and s["id"] not in sched2._backoff_until
    finally:
        engine.dispose()

    # 5) record_tiktok_live with initial_broadcast skips redundant initial probe_room().
    root = tmp_path.resolve() / "tt_auto"
    prepare_dedicated(Path.cwd(), root, 18199)
    target = Target.resolve(root)
    http_calls = {"n": 0}

    def _fail_if_called(req: httpx.Request) -> httpx.Response:
        http_calls["n"] += 1
        raise AssertionError("probe_room should not be called when initial_broadcast is provided")

    captured: list[Broadcast] = []

    def _fake_run_capture(_engine, _settings, _rec, bcast, *_args, **_kwargs):
        captured.append(bcast)
        return "sid1", None

    with (
        httpx.Client(transport=httpx.MockTransport(_fail_if_called)) as hc,
        patch.object(capture_mod, "run_capture", side_effect=_fake_run_capture),
    ):
        record_tiktok_live(
            target, settings, None, root / "recordings", "alice", threading.Event(),
            "sid1", "auto", None, 60.0, http_client=hc, initial_broadcast=live_b,
        )
    assert http_calls["n"] == 0 and len(captured) == 1 and captured[0].external_id == "stream-nested-999"


def test_tiktok_disconnect_loop_prevention_diagnostics_and_headers(tmp_path):
    import threading
    import time
    from pathlib import Path
    from unittest.mock import patch

    from live_recorder_windows import capture as capture_mod
    from live_recorder_windows import streamlink_child
    from live_recorder_windows.logs import redact_diagnostic
    from live_recorder_windows.media import _summarize_stderr
    from live_recorder_windows.retry_budget import is_auto_recording_blocked, record_backoff

    # 1) redact_diagnostic / _summarize_stderr mask signed URLs and secrets.
    raw_err = (
        b"Traceback (most recent call last):\n"
        b"streamlink.exceptions.PluginError: 403 Client Error: Forbidden for url: "
        b"https://pull-flv.tiktokcdn.com/live/stream.flv?sign=secret123&expire=9999 token=abc Cookie: sid=xyz\n"
    )
    summary = _summarize_stderr(raw_err)
    assert "403 Client Error" in summary
    assert "secret123" not in summary
    assert "abc" not in summary
    assert "sid=xyz" not in summary
    assert "https://" not in summary
    assert redact_diagnostic("https://example.com/a?auth_key=topsecret") == "[REDACTED URL]"
    assert "unlabelled-secret" not in _summarize_stderr(b"Error: unlabelled-secret")

    # 2) MonitorScheduler does NOT restart auto recording when retry_budgets is backoff_waiting or retry_exhausted.
    engine = open_database(tmp_path / "loop.sqlite3", 5000)
    try:
        _, settings = read_toml(Path("config.toml"))
        settings["comments"]["collection"]["late_receive_wait_seconds"] = 5
        s = create_streamer(engine, platform="tiktok", identifier="loop_user")
        bcast = Broadcast("tiktok", "loop_user", "stream-loop-1", "title", room_id="room-1", streamer_id=s["id"])
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream-loop-1", account="loop_user", streamer_id=s["id"],
            )).inserted_primary_key[0])

        started = []

        class StubRecorder:
            def find_active_for_account(self, p, a):
                return None
            def start_auto(self, b, sid):
                started.append((b, sid))
                return {"session_id": "s1"}
            def open_session_id(self, platform, account, external_id=None):
                return None
            def close_open_session(self, session_id, *, reason, unconfirmed=False):
                return False

        sched = MonitorScheduler(
            settings, engine, StubRecorder(), Events(),
            probe_fn=lambda p, a: ProbeResult("LIVE", bcast),
        )
        key = budget_owner_key("auto", bid, "ignored", "recording")
        # Initial attempt reserved + backoff active -> blocked.
        assert reserve_attempt(engine, owner_key=key, job_kind="recording", max_attempts=1)[0] is True
        record_backoff(engine, owner_key=key, delay_seconds=30.0)
        assert is_auto_recording_blocked(engine, bid) == (True, "backoff_waiting")
        sched.check_streamer(s, now_monotonic=100.0)
        assert started == []

        # Backoff cleared, consume remaining attempt -> exhausted -> still blocked.
        record_backoff(engine, owner_key=key, delay_seconds=0.0)
        assert reserve_attempt(engine, owner_key=key, job_kind="recording", max_attempts=1)[0] is True
        assert is_auto_recording_blocked(engine, bid) == (True, "retry_exhausted")
        sched.check_streamer(s, now_monotonic=110.0)
        assert started == []

        # 3) run_capture with valid_segments == 0 skips the 5-second late_receive_wait_seconds
        #    and records diagnostic stderr/return_code in collection_gaps.
        rec_root = tmp_path / "rec"
        rec_root.mkdir()
        settings["recording"]["streamlink"]["retry_initial_delay_seconds"] = 1
        bcast2 = Broadcast("tiktok", "loop_user", "stream-loop-2", "title", room_id="room-2", streamer_id=s["id"])

        def _fake_capture_stream(
            url, quality, raw, sl_cfg, deadline, stop, movie_id, check_cap, *,
            platform=None, diagnostics_out=None, tiktok_identity=None, on_raw_ready=None, recheck_stall=None,
        ):
            if diagnostics_out is not None:
                diagnostics_out.update({
                    "return_code": 1,
                    "bytes_written": 0,
                    "timed_out": None,
                    "stderr": "PluginError: 403 Forbidden for url: https://www.tiktok.com/api-live/user/room?[REDACTED]",
                })
            return None

        def _slow_comments(save, deadline, comment_stop):
            comment_stop.wait(10.0)
            return "failed"

        t0 = time.monotonic()

        def _recheck_after_wait():
            assert time.monotonic() - t0 >= 0.95
            return False

        with (
            patch.object(capture_mod, "capture_stream", side_effect=_fake_capture_stream),
            pytest.raises(ValueError, match="書込済み映像データがありません"),
        ):
            capture_mod.run_capture(
                engine, settings, rec_root, bcast2, "https://www.tiktok.com/@loop_user/live",
                "best", 30.0, _slow_comments, threading.Event(),
                identifier="b" * 32, mode="auto", recheck_live=_recheck_after_wait,
            )
        elapsed = time.monotonic() - t0
        assert elapsed < 5.0, f"Expected immediate stop without 5s late_wait, took {elapsed:.2f}s"
        gaps = list_gaps(engine, "b" * 32)
        assert len(gaps) == 1
        assert "rc=1" in gaps[0]["reason"] and "403 Forbidden" in gaps[0]["reason"]
    finally:
        engine.dispose()

    # 4) copy_tiktok sets Referer (without Origin on GET) and includes available qualities in error.
    captured_headers = {}

    class FakePlugin:
        __module__ = "streamlink.plugins.tiktok"
        def __init__(self, session, url):
            captured_headers.update(dict(session.http.headers))
        def streams(self):
            return {}

    with (
        patch.object(streamlink_child.Streamlink, "resolve_url", return_value=("tiktok", FakePlugin, "https://www.tiktok.com/@alice/live")),
        pytest.raises(ValueError, match=r"No allowed Streamlink quality \(available=\[\], requested=best\)"),
    ):
        streamlink_child.copy_tiktok("https://www.tiktok.com/@alice/live", "best", 10)
    assert captured_headers.get("Referer") == "https://www.tiktok.com/"
    assert "Origin" not in captured_headers


def test_tiktok_rate_redesign_advanced_settings_and_403_no_global_cooldown(tmp_path):
    import json
    import threading
    import time
    from pathlib import Path
    from unittest.mock import patch

    import httpx

    from live_recorder_windows import capture as capture_mod
    from live_recorder_windows import settings_meta
    from live_recorder_windows import tiktok as tiktok_mod
    from live_recorder_windows.configuration import load_configuration
    from live_recorder_windows.external import Budget, ExternalHeld
    from live_recorder_windows.runtime import Target, prepare_dedicated

    # 1) All 6 monitoring rate/gap/interval settings are advanced-only (excluded from GUI settings_meta.KEYS).
    for hidden_key in (
        "monitoring.tiktok_monitor_rate",
        "monitoring.tiktok_min_gap_seconds",
        "monitoring.tiktok_per_streamer_interval_seconds",
        "monitoring.twitcasting_monitor_rate",
        "monitoring.twitcasting_min_gap_seconds",
        "monitoring.twitcasting_per_streamer_interval_seconds",
    ):
        assert hidden_key not in settings_meta.KEYS

    # 2) Backward compatibility: existing operating config.toml without the 4 new keys loads cleanly.
    raw_dist = Path("config.toml").read_text(encoding="utf-8")
    legacy_lines = [
        line for line in raw_dist.splitlines()
        if not line.startswith((
            "tiktok_min_gap_seconds",
            "tiktok_per_streamer_interval_seconds",
            "twitcasting_min_gap_seconds",
            "twitcasting_per_streamer_interval_seconds",
        ))
    ]
    legacy_cfg = tmp_path / "legacy_config.toml"
    legacy_cfg.write_text("\n".join(legacy_lines) + "\n", encoding="utf-8")
    _, loaded = load_configuration(Path("config.toml").resolve(), legacy_cfg.resolve())
    assert loaded["monitoring"]["tiktok_min_gap_seconds"] == 3.0
    assert loaded["monitoring"]["tiktok_per_streamer_interval_seconds"] == 8
    assert loaded["monitoring"]["twitcasting_min_gap_seconds"] == 1.0
    assert loaded["monitoring"]["twitcasting_per_streamer_interval_seconds"] == 3

    # 3) Per-streamer polling intervals enforced in MonitorScheduler (TikTok 8s, TwitCasting 3s).
    _, settings = read_toml(Path("config.toml"))
    settings["monitoring"]["tiktok_min_gap_seconds"] = 0.0
    settings["monitoring"]["twitcasting_min_gap_seconds"] = 0.0
    engine = open_database(tmp_path / "rate.sqlite3", 5000)
    try:
        create_streamer(engine, platform="tiktok", identifier="mi_28sns")
        create_streamer(engine, platform="twitcasting", identifier="tc_user")
        calls = {"tiktok": 0, "twitcasting": 0}

        class StubRecorder:
            def __init__(self):
                self.lock = threading.Lock()
                self.active = {}
            def find_active_for_account(self, p, a):
                return None
            def start_auto(self, b, sid):
                return None
            def open_session_id(self, platform, account, external_id=None):
                return None
            def close_open_session(self, session_id, *, reason, unconfirmed=False):
                return False

        def _probe(p, a):
            calls[p] += 1
            return ProbeResult("OFFLINE", reason="status_4_ended")

        sched = MonitorScheduler(settings, engine, StubRecorder(), Events(), probe_fn=_probe)
        sched._tick_once("tiktok", now_monotonic=100.0)
        sched._tick_once("tiktok", now_monotonic=107.0)  # +7s (< 8s) -> skipped!
        assert calls["tiktok"] == 1
        sched._tick_once("tiktok", now_monotonic=108.0)  # +8s -> allowed!
        assert calls["tiktok"] == 2

        sched._tick_once("twitcasting", now_monotonic=100.0)
        sched._tick_once("twitcasting", now_monotonic=102.0)  # +2s (< 3s) -> skipped!
        assert calls["twitcasting"] == 1
        sched._tick_once("twitcasting", now_monotonic=103.0)  # +3s -> allowed!
        assert calls["twitcasting"] == 2
        interval = (60.0 / settings["monitoring"]["twitcasting_monitor_rate"]) + 0.1
        skipped = sched._status["twitcasting"].skipped_internal
        assert sched._patrol_delay("twitcasting", 103.0, 0.0, interval) == pytest.approx(interval)
        assert sched._patrol_delay("twitcasting", 105.0, 0.0, interval) == pytest.approx(1.0)
        assert sched._patrol_delay("twitcasting", 106.0, 0.0, interval) == 0
        assert sched._status["twitcasting"].skipped_internal == skipped
    finally:
        engine.dispose()

    # 4) 403 does NOT set global cooldown and clears cookies; 429 sets cooldown with remaining seconds;
    #    instant recording retries once after transient 403 and succeeds.
    budget = Budget(tmp_path / "b.sqlite3", lock_path=tmp_path / "b.lock")
    responses = [
        httpx.Response(403, headers={"Content-Type": "text/html"}, content=b"Forbidden"),
        httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=json.dumps({"data": {"liveRoom": {"status": 2, "streamId": "st-1", "roomId": "rm-1", "title": "live"}}}).encode(),
        ),
        httpx.Response(429, headers={"Content-Type": "text/html", "Retry-After": "45"}, content=b"Too Many Requests"),
    ]

    with httpx.Client(transport=httpx.MockTransport(lambda req: responses.pop(0))) as hc:
        hc.cookies.set("ttwid", "stale-cookie", domain="www.tiktok.com")
        p1 = tiktok_mod.probe_room(hc, budget, "mi_28sns", settings, expires=time.time() + 60)
        assert p1.reason == "http_403_unconfirmed"
        assert len(hc.cookies) == 0  # Cookie cleared on 403!
        # Immediately calling probe_room again MUST NOT fail with "共有外部枠は待機中です"!
        p2 = tiktok_mod.probe_room(hc, budget, "mi_28sns", settings, expires=time.time() + 60)
        assert p2.state == "LIVE" and p2.stream_id == "st-1"
        # 429 STILL sets global cooldown with remaining seconds shown.
        p3 = tiktok_mod.probe_room(hc, budget, "mi_28sns", settings, expires=time.time() + 60)
        assert p3.reason == "rate_limited_429"
        with pytest.raises(ExternalHeld, match=r"共有外部枠は待機中です（残り約\d+秒）"):
            tiktok_mod.probe_room(hc, budget, "mi_28sns", settings, expires=time.time() + 60)

    # 5) Instant recording retries once on transient 403 and starts capture.
    root = tmp_path.resolve() / "tt_instant_403"
    prepare_dedicated(Path.cwd(), root, 18198)
    target = Target.resolve(root)
    inst_resps = [
        httpx.Response(403, headers={"Content-Type": "text/html"}, content=b"Forbidden"),
        httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=json.dumps({"data": {"liveRoom": {"status": 2, "streamId": "st-retry", "roomId": "rm-retry", "title": "ok"}}}).encode(),
        ),
    ]
    started_bcasts = []
    with (
        httpx.Client(transport=httpx.MockTransport(lambda req: inst_resps.pop(0))) as hc,
        patch.object(capture_mod, "run_capture", side_effect=lambda _e, _s, _r, b, *_a, **_kw: (started_bcasts.append(b) or ("sid", None))),
    ):
        stop_ev = threading.Event()
        with patch.object(stop_ev, "wait", return_value=False):
            tiktok_mod.record_tiktok_live(
                target, settings, None, root / "recordings", "mi_28sns", stop_ev,
                "sid", "instant", None, 60.0, http_client=hc,
            )
    assert len(started_bcasts) == 1 and started_bcasts[0].external_id == "st-retry"


def test_twitcasting_patrol_does_not_starve_second_id(tmp_path):
    """候補リストの添字で回すと、ID順2番目が永久に飛ばされる。最古確認なら5人が公平に回る。"""
    import threading
    from pathlib import Path
    from types import SimpleNamespace

    _, settings = read_toml(Path("config.toml"))
    settings["monitoring"]["tiktok_min_gap_seconds"] = 0.0
    settings["monitoring"]["twitcasting_min_gap_seconds"] = 0.0
    engine = open_database(tmp_path / "fair.sqlite3", 5000)
    try:
        rows = [
            create_streamer(engine, platform="twitcasting", identifier=f"tc_fair_{index}", recording_enabled=False)
            for index in range(5)
        ]
        rows.sort(key=lambda row: row["id"])
        second = rows[1]["normalized_id"]
        seen: list[tuple[str, float]] = []
        moment = {"t": 0.0}

        class StubRecorder:
            def __init__(self):
                self.lock = threading.Lock()
                self.active = {}

            def find_active_for_account(self, platform, account):
                for item in self.active.values():
                    if item.platform == platform and item.account == account:
                        return item
                return None

            def start_auto(self, broadcast, streamer_id, *, resume_instant=False):
                return None

            def open_session_id(self, platform, account, external_id=None):
                return None

            def close_open_session(self, session_id, *, reason, unconfirmed=False):
                return False

            def stop_internal(self, session_id, reason, unconfirmed=False):
                return None

        def _probe(_platform, account):
            seen.append((account, moment["t"]))
            return ProbeResult("OFFLINE")

        recorder = StubRecorder()
        sched = MonitorScheduler(settings, engine, recorder, Events(), probe_fn=_probe)
        step = 1.6
        moment["t"] = 100.0
        for _ in range(40):
            sched._tick_once("twitcasting", now_monotonic=moment["t"])
            moment["t"] += step

        by_account: dict[str, list[float]] = {row["normalized_id"]: [] for row in rows}
        for account, checked_at in seen:
            by_account[account].append(checked_at)
        fair = len(rows) * step
        for account, times in by_account.items():
            assert len(times) >= 2, account
            gaps = [times[index] - times[index - 1] for index in range(1, len(times))]
            assert max(gaps) <= fair + step, (account, max(gaps), fair)

        active_row = rows[1]
        before_active = len(by_account[second])
        recorder.active["live"] = SimpleNamespace(
            id="live", platform="twitcasting", account=second, streamer_id=active_row["id"],
            thread=None, orphan_candidate=False, broadcast_id=0, external_id=None, room_id=None,
        )
        for _ in range(24):
            sched._tick_once("twitcasting", now_monotonic=moment["t"])
            moment["t"] += step
        during_active = sum(1 for account, _checked_at in seen if account == second) - before_active
        assert during_active >= 1

        recorder.active.clear()
        released = sum(1 for account, _checked_at in seen if account == second)
        for _ in range(15):
            sched._tick_once("twitcasting", now_monotonic=moment["t"])
            moment["t"] += step
        after_release = sum(1 for account, _checked_at in seen if account == second)
        assert after_release > released
    finally:
        engine.dispose()
