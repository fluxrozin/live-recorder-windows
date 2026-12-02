"""横断レビュー P1/P2 の局所確認。実配信・ログオフ・ブラウザは対象外。"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import sqlalchemy as sa

from live_recorder_windows.capture import Broadcast, live_recheck_decision, same_known_live, tiktok_identity
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, collection_gaps, open_database, sessions
from live_recorder_windows.external import Budget
from live_recorder_windows.media import MediaTools
from live_recorder_windows.monitor import MonitorScheduler, ProbeResult
from live_recorder_windows.recorder import Active, Events, Recorder
from live_recorder_windows.secrets_env import SecretEnvironmentLocked, Secrets
from live_recorder_windows.streamers import avatar_mark, create_streamer
from live_recorder_windows.tiktok import explicit_age_restriction
from live_recorder_windows.twitcasting import (
    TwitCasting,
    comment_collection_floor,
    parse_ws_anonymous_number,
    run_anonymous_ws_helper,
)


def test_tiktok_storage_id_stays_the_same_live(tmp_path):
    """保存形 stream: と生のStream IDは同一配信。Roomだけの再確認でも録画を終わらせない。"""
    assert tiktok_identity("stream:156", "7713") == ("156", "7713")
    assert tiktok_identity("room:7713", None) == (None, "7713")
    same = Broadcast("tiktok", "maid_live", "156", "", room_id="7713", id_kind="stream")
    assert same_known_live("tiktok", "stream:156", "7713", same) is True
    room_only = Broadcast("tiktok", "maid_live", "7713", "", room_id="7713", id_kind="room")
    assert same_known_live("tiktok", "stream:156", "7713", room_only) is True
    other = Broadcast("tiktok", "maid_live", "999", "", room_id="8888", id_kind="stream")
    assert same_known_live("tiktok", "stream:156", "7713", other) is False
    movie = Broadcast("twitcasting", "maid_live", "42", "")
    assert same_known_live("twitcasting", "42", None, movie) is True
    assert same_known_live("twitcasting", "7", None, movie) is False

    engine = open_database(tmp_path / "app.sqlite3", 5000)
    try:
        created = create_streamer(
            engine, platform="tiktok", identifier="maid_live", monitoring_enabled=False, recording_enabled=False,
        )
        with engine.begin() as connection:
            broadcast_id = int(connection.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:156", account="maid_live",
                streamer_id=created["id"], room_id="7713",
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id="c" * 32, broadcast_id=broadcast_id, started_at=datetime.now(UTC).isoformat(),
                recording_state="active", comment_state="active", mode="instant",
            ))
        recorder = Recorder.__new__(Recorder)
        recorder.engine = engine
        item = Active("c" * 32, "tiktok", "maid_live", "instant", datetime.now(UTC), threading.Event())
        recorder._bind_broadcast(item, broadcast_id)
        assert item.external_id == "156" and item.room_id == "7713"
        assert recorder.open_session_id("tiktok", "maid_live", "156") == "c" * 32
        assert recorder.open_session_id("tiktok", "maid_live", "stream:156") == "c" * 32
        assert recorder.open_session_id("tiktok", "maid_live", "7713") == "c" * 32
        assert recorder.open_session_id("tiktok", "maid_live", "999") is None
        assert recorder.open_session_id("tiktok", "maid_live", room_only) == "c" * 32
        assert recorder.open_session_id(
            "tiktok", "maid_live", Broadcast("tiktok", "maid_live", "7713", "", room_id="9876", id_kind="stream"),
        ) is None

        stopped: list[str] = []

        class Stub:
            def __init__(self):
                self.active_item = Active(
                    "c" * 32, "tiktok", "maid_live", "instant", datetime.now(UTC), threading.Event(),
                    broadcast_id=broadcast_id, streamer_id=created["id"],
                    external_id="stream:156", room_id="7713",
                )

            def find_active_for_account(self, _platform, _account):
                return self.active_item

            def stop_internal(self, _sid, *, reason, unconfirmed=False):
                stopped.append(reason)

            def open_session_id(self, *_args, **_kwargs):
                return None

            def close_open_session(self, *_args, **_kwargs):
                return False

            def start_auto(self, *_args, **_kwargs):
                return None

        _, settings = read_toml(Path("config.toml"))
        probes = [same, room_only, other]

        def _probe(_platform, _account):
            return ProbeResult("LIVE", probes.pop(0))

        scheduler = MonitorScheduler(settings, engine, Stub(), Events(), probe_fn=_probe)
        row = {
            "id": created["id"], "platform": "tiktok", "normalized_id": "maid_live",
            "monitoring_enabled": False, "recording_enabled": False, "consecutive_failures": 0,
        }
        scheduler.check_streamer(row, now_monotonic=10.0)
        scheduler.check_streamer(row, now_monotonic=50.0)
        assert stopped == []
        scheduler.check_streamer(row, now_monotonic=90.0)
        assert stopped == ["broadcast_ended"]
    finally:
        engine.dispose()


def test_live_recheck_holds_unknown_and_stops_other_live():
    assert live_recheck_decision("LIVE", True) is True
    assert live_recheck_decision("LIVE", False) is False
    assert live_recheck_decision("OFFLINE", True) is False
    assert live_recheck_decision("RESTRICTED", True) is False
    assert live_recheck_decision("UNKNOWN", True) is None
    assert live_recheck_decision("ERROR", False) is None


def test_age_restriction_needs_explicit_evidence():
    assert explicit_age_restriction(RuntimeError("age restricted")) is False

    class AgeRestrictedError(Exception):
        pass

    assert explicit_age_restriction(AgeRestrictedError("AgeRestrictedError")) is False
    assert explicit_age_restriction(AgeRestrictedError("Request params error")) is False
    assert explicit_age_restriction(AgeRestrictedError("viewer is age restricted")) is True


def test_anonymous_number_requires_matching_movie():
    payload = {"id": "555", "isAnonymous": True, "author": {"name": "匿名コメント#23"}}
    assert parse_ws_anonymous_number(payload, "123") == ("555", 23)
    assert parse_ws_anonymous_number({**payload, "movie_id": ""}, "123") is None
    assert parse_ws_anonymous_number({**payload, "movie_id": "999"}, "123") is None
    assert parse_ws_anonymous_number({**payload, "movie_id": "123"}, "123") == ("555", 23)


def _comment_item(identifier: int, created: int) -> dict:
    return {
        "id": str(identifier), "message": "m", "created": created,
        "from_user": {"screen_id": "viewer", "name": "Viewer"},
    }


def _comment_client(handler, directory: Path) -> tuple[TwitCasting, httpx.Client]:
    _, settings = read_toml(Path("config.toml"))
    settings["monitoring"]["twitcasting_min_gap_seconds"] = 0
    settings["comments"]["twitcasting"]["twitcasting_comment_poll_seconds"] = 0.01
    budget = Budget(directory / "budget.sqlite3")
    grant = SimpleNamespace(account="bob", expires=time.time() + 120, api_requests=100)
    client = httpx.Client(base_url="https://apiv2.twitcasting.tv", transport=httpx.MockTransport(handler))
    return TwitCasting(client, budget, grant, settings), client


def test_comment_collection_completes_when_the_movie_ends(tmp_path):
    """配信終了の404はコメント欠損にしない。確認済みなら収集完了でSRTを保留にしない。"""
    calls = {"live": 0, "comments": 0}
    created = int(datetime.now(UTC).timestamp())

    def handler(req: httpx.Request) -> httpx.Response:
        if "current_live" in str(req.url):
            calls["live"] += 1
            return httpx.Response(200, json={"movie": {
                "id": "777", "is_live": calls["live"] == 1, "is_protected": False,
                "is_membership": False, "is_premier": False, "title": "tc", "created": created,
            }})
        calls["comments"] += 1
        if calls["comments"] == 1:
            return httpx.Response(200, json={
                "movie_id": "777", "all_count": 1, "comments": [_comment_item(1, created)],
            })
        return httpx.Response(404, json={"error": {"code": 404, "message": "not found"}})

    adapter, client = _comment_client(handler, tmp_path)
    adapter.settings["monitoring"]["end_grace_seconds"] = 0
    saved: list[str] = []
    stop = threading.Event()
    movie = Broadcast("twitcasting", "bob", "777", "tc")
    try:
        status = adapter.collect(
            movie, lambda events: saved.extend(event.event_id for event in events),
            datetime.fromtimestamp(created - 5, UTC), time.monotonic() + 10, stop,
        )
    finally:
        client.close()
    assert status == "complete"
    assert saved == ["1"]
    assert stop.is_set()


def test_auto_comment_floor_keeps_opening_comments(tmp_path):
    """自動録画は配信開始時刻以降を残す。検知時刻より前でも開始直後のコメントを捨てない。"""
    broadcast_start = int(datetime.now(UTC).timestamp()) - 40
    detected = datetime.fromtimestamp(broadcast_start + 30, UTC)
    floor = comment_collection_floor("auto", detected, datetime.fromtimestamp(broadcast_start, UTC).isoformat())
    assert int(floor.timestamp()) == broadcast_start
    instant = comment_collection_floor("instant", detected, datetime.fromtimestamp(broadcast_start, UTC).isoformat())
    assert int(instant.timestamp()) == int(detected.timestamp())

    saved: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        offset = int(req.url.params.get("offset", "0"))
        comments = [] if offset else [
            _comment_item(3, broadcast_start + 20),
            _comment_item(2, broadcast_start + 1),
            _comment_item(1, broadcast_start - 5),
        ]
        return httpx.Response(200, json={"movie_id": "777", "all_count": 3, "comments": comments})

    adapter, client = _comment_client(handler, tmp_path)
    movie = Broadcast("twitcasting", "bob", "777", "tc")
    stop = threading.Event()
    try:
        cursor, reached, reason = adapter._comment_pages(
            movie, lambda events: saved.extend(event.event_id for event in events),
            floor, None, time.monotonic() + 10, stop, 50,
        )
    finally:
        client.close()
    assert (cursor, reached, reason) == ("3", True, None)
    assert saved == ["3", "2"]


def test_twitcasting_pages_keep_sparse_ids_and_a_quiet_slice(tmp_path):
    """新しい順の短いページを遡り、欠番でも最大IDまでカーソルを進める。新着なしの slice は欠損にしない。"""
    created = int(datetime.now(UTC).timestamp())
    pages = {
        0: [_comment_item(30, created), _comment_item(12, created)],
        2: [_comment_item(5, created - 5)],
    }
    saved: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if "slice_id" in str(req.url):
            return httpx.Response(200, json={"movie_id": "777", "all_count": 3, "comments": []})
        offset = int(req.url.params.get("offset", "0"))
        return httpx.Response(200, json={"movie_id": "777", "all_count": 3, "comments": pages.get(offset, [])})

    adapter, client = _comment_client(handler, tmp_path)
    started = datetime.fromtimestamp(created - 30, UTC)
    movie = Broadcast("twitcasting", "bob", "777", "tc")
    stop = threading.Event()
    try:
        cursor, reached, reason = adapter._comment_pages(
            movie, lambda events: saved.extend(event.event_id for event in events),
            started, None, time.monotonic() + 10, stop, 2,
        )
        assert (cursor, reached, reason) == ("30", True, None)
        assert saved == ["30", "12", "5"]
        saved.clear()
        cursor, reached, reason = adapter._comment_pages(
            movie, lambda events: saved.extend(event.event_id for event in events),
            started, cursor, time.monotonic() + 10, stop, 2,
        )
        assert (cursor, reached, reason) == ("30", True, None)
        assert saved == []
    finally:
        client.close()

    def newer(req: httpx.Request) -> httpx.Response:
        if "slice_id=5" in str(req.url):
            return httpx.Response(200, json={"movie_id": "777", "all_count": 3, "comments": [_comment_item(30, created)]})
        offset = int(req.url.params.get("offset", "0"))
        body = {0: [_comment_item(30, created), _comment_item(12, created)], 2: [_comment_item(5, created)]}.get(offset, [])
        return httpx.Response(200, json={"movie_id": "777", "all_count": 3, "comments": body})

    newer_dir = tmp_path / "newer"
    newer_dir.mkdir()
    adapter, client = _comment_client(newer, newer_dir)
    saved.clear()
    try:
        cursor, reached, reason = adapter._comment_pages(
            movie, lambda events: saved.extend(event.event_id for event in events),
            started, "5", time.monotonic() + 10, stop, 2,
        )
        assert (cursor, reached, reason) == ("30", True, None)
        assert saved == ["30", "12"]
    finally:
        client.close()

    def empty_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"movie_id": "777", "all_count": 4, "comments": []})

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    adapter, client = _comment_client(empty_handler, empty_dir)
    saved.clear()
    try:
        cursor, reached, reason = adapter._comment_pages(
            movie, lambda events: saved.extend(events), started, None, time.monotonic() + 10, stop, 2,
        )
        assert (cursor, reached, reason) == (None, False, "twitcasting_comment_gap")
        assert saved == []
    finally:
        client.close()

    def capped(req: httpx.Request) -> httpx.Response:
        offset = int(req.url.params.get("offset", "0"))
        return httpx.Response(200, json={
            "movie_id": "777", "all_count": 100, "comments": [_comment_item(1000 + offset, created)],
        })

    cap_dir = tmp_path / "cap"
    cap_dir.mkdir()
    adapter, client = _comment_client(capped, cap_dir)
    saved.clear()
    try:
        cursor, reached, reason = adapter._comment_pages(
            movie, lambda events: saved.extend(event.event_id for event in events),
            started, None, time.monotonic() + 10, stop, 1,
        )
        assert (cursor, reached, reason) == (None, False, "twitcasting_page_limit_unreached")
        assert len(saved) == 40
    finally:
        client.close()


def test_overlapping_page_reaches_saved_cursor(tmp_path):
    """slice と同じ先頭ページは飛ばし、保存カーソル以下のIDに届いたら境界を確定する。"""
    created = int(datetime.now(UTC).timestamp())
    saved: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if "slice_id=5" in str(req.url):
            body = [_comment_item(30, created), _comment_item(12, created)]
        else:
            offset = int(req.url.params.get("offset", "0"))
            body = {
                0: [_comment_item(30, created), _comment_item(12, created)],
                2: [_comment_item(8, created), _comment_item(5, created)],
            }.get(offset, [])
        return httpx.Response(200, json={"movie_id": "777", "all_count": 10, "comments": body})

    adapter, client = _comment_client(handler, tmp_path)
    started = datetime.fromtimestamp(created - 30, UTC)
    movie = Broadcast("twitcasting", "bob", "777", "tc")
    stop = threading.Event()
    try:
        cursor, reached, reason = adapter._comment_pages(
            movie, lambda events: saved.extend(event.event_id for event in events),
            started, "5", time.monotonic() + 10, stop, 2,
        )
    finally:
        client.close()
    assert (cursor, reached, reason) == ("30", True, None)
    assert saved == ["30", "12", "8"]


def test_repeated_duplicate_page_keeps_saved_cursor(tmp_path):
    """新しいIDが連続して増えないページは、保存カーソルを進めずに欠損とする。"""
    created = int(datetime.now(UTC).timestamp())
    saved: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = [_comment_item(30, created), _comment_item(12, created)]
        return httpx.Response(200, json={"movie_id": "777", "all_count": 10, "comments": body})

    adapter, client = _comment_client(handler, tmp_path)
    started = datetime.fromtimestamp(created - 30, UTC)
    movie = Broadcast("twitcasting", "bob", "777", "tc")
    stop = threading.Event()
    try:
        cursor, reached, reason = adapter._comment_pages(
            movie, lambda events: saved.extend(event.event_id for event in events),
            started, "5", time.monotonic() + 10, stop, 2,
        )
    finally:
        client.close()
    assert (cursor, reached, reason) == ("5", False, "twitcasting_comment_gap")
    assert saved == ["30", "12"]


def test_twitcasting_repeated_empty_page_is_one_gap(tmp_path):
    """総件数だけあって本文が空のまま終わる収集は、境界未照合を1件だけ残す。"""
    _, settings = read_toml(Path("config.toml"))
    settings["monitoring"]["twitcasting_min_gap_seconds"] = 0
    settings["comments"]["twitcasting"]["twitcasting_comment_poll_seconds"] = 0.01
    settings["recording"]["reconnect_max_attempts"] = 5
    engine = open_database(tmp_path / "comments.sqlite3", 5000)
    calls = {"n": 0}
    stop = threading.Event()

    def handler(req: httpx.Request) -> httpx.Response:
        if "current_live" in str(req.url):
            return httpx.Response(200, json={"movie": {
                "id": "777", "is_live": True, "is_protected": False,
                "is_membership": False, "is_premier": False, "title": "tc",
            }})
        calls["n"] += 1
        if calls["n"] >= 3:
            stop.set()
        return httpx.Response(200, json={"movie_id": "777", "all_count": 4, "comments": []})

    try:
        now = datetime.now(UTC).isoformat()
        sid = "d" * 32
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="777", account="bob", title="tc",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=now, recording_state="active",
                comment_state="active", mode="instant",
            ))
        budget = Budget(tmp_path / "budget.sqlite3", lock_path=tmp_path / "budget.lock")
        grant = SimpleNamespace(account="bob", expires=time.time() + 120, api_requests=20)
        movie = Broadcast("twitcasting", "bob", "777", "tc")
        with httpx.Client(base_url="https://apiv2.twitcasting.tv", transport=httpx.MockTransport(handler)) as client:
            adapter = TwitCasting(client, budget, grant, settings)
            status = adapter.collect(
                movie, lambda events: None, datetime.now(UTC) - timedelta(seconds=5),
                time.monotonic() + 10, stop, engine=engine, session_id=sid, mode="instant", broadcast_id=bid,
            )
        assert status == "failed"
        with engine.connect() as conn:
            rows = conn.execute(sa.select(collection_gaps.c.gap_kind, collection_gaps.c.reason).where(
                collection_gaps.c.session_id == sid,
            )).all()
        assert [(row.gap_kind, row.reason) for row in rows] == [("boundary_unknown", "twitcasting_comment_gap")]
        assert calls["n"] >= 3
    finally:
        engine.dispose()


def test_twitcasting_page_gap_is_dropped_when_the_next_poll_reaches(tmp_path):
    """次の取得で境界まで届いたページ不一致は、欠損にも収集失敗にもしない。"""
    _, settings = read_toml(Path("config.toml"))
    settings["monitoring"]["twitcasting_min_gap_seconds"] = 0
    settings["comments"]["twitcasting"]["twitcasting_comment_poll_seconds"] = 0.01
    settings["recording"]["reconnect_max_attempts"] = 5
    engine = open_database(tmp_path / "comments.sqlite3", 5000)
    calls = {"n": 0}
    stop = threading.Event()
    created = int(datetime.now(UTC).timestamp())

    def handler(req: httpx.Request) -> httpx.Response:
        if "current_live" in str(req.url):
            return httpx.Response(200, json={"movie": {
                "id": "777", "is_live": True, "is_protected": False,
                "is_membership": False, "is_premier": False, "title": "tc",
            }})
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json={"movie_id": "777", "all_count": 1, "comments": []})
        stop.set()
        return httpx.Response(200, json={
            "movie_id": "777", "all_count": 1, "comments": [_comment_item(30, created)],
        })

    try:
        now = datetime.now(UTC).isoformat()
        sid = "e" * 32
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="777", account="bob", title="tc",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=now, recording_state="active",
                comment_state="active", mode="instant",
            ))
        budget = Budget(tmp_path / "budget.sqlite3", lock_path=tmp_path / "budget.lock")
        grant = SimpleNamespace(account="bob", expires=time.time() + 120, api_requests=20)
        movie = Broadcast("twitcasting", "bob", "777", "tc")
        with httpx.Client(base_url="https://apiv2.twitcasting.tv", transport=httpx.MockTransport(handler)) as client:
            adapter = TwitCasting(client, budget, grant, settings)
            status = adapter.collect(
                movie, lambda events: None, datetime.now(UTC) - timedelta(seconds=5),
                time.monotonic() + 10, stop, engine=engine, session_id=sid, mode="instant", broadcast_id=bid,
            )
        assert status == "complete"
        with engine.connect() as conn:
            count = conn.execute(sa.select(sa.func.count()).select_from(collection_gaps).where(
                collection_gaps.c.session_id == sid,
            )).scalar_one()
        assert count == 0
    finally:
        engine.dispose()


def test_audio_only_probe_is_not_valid(monkeypatch, tmp_path):
    tools = MediaTools(tmp_path / "ffmpeg.exe", tmp_path / "ffprobe.exe", "test", False)
    payload = json.dumps({
        "streams": [{"codec_type": "audio", "codec_name": "aac"}],
        "format": {"format_name": "mov,mp4", "duration": "3.0"},
    })
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: payload)
    with pytest.raises(ValueError, match="映像ストリームのコーデックを確認できません"):
        tools.probe(tmp_path / "audio.mp4", 1)


def test_interrupted_session_stays_open_and_keeps_saved_comments(tmp_path):
    engine = open_database(tmp_path / "app.sqlite3", 5000)
    try:
        created = create_streamer(engine, platform="twitcasting", identifier="held_user")
        with engine.begin() as connection:
            broadcast_id = int(connection.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="900", account="held_user", streamer_id=created["id"],
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id="b" * 32, broadcast_id=broadcast_id, started_at=datetime.now(UTC).isoformat(),
                recording_state="active", comment_state="active", mode="auto", comment_saved=4,
            ))
        recorder = Recorder.__new__(Recorder)
        recorder.engine = engine
        assert recorder.recover_interrupted() == 1
        with engine.connect() as connection:
            row = connection.execute(sa.select(sessions).where(sessions.c.id == "b" * 32)).first()
        assert row.ended_at is None
        assert row.recording_state == "held"
        assert row.end_reason == "interrupted"
        assert row.comment_state == "partial"
        assert recorder.open_session_id("twitcasting", "held_user", "900") == "b" * 32
    finally:
        engine.dispose()


def test_secret_write_reloads_and_refuses_environment_override(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    secrets = Secrets(root)
    secrets.write("LIVE_RECORDER_SIGN_API_KEY", "stored-value")
    assert secrets.state("LIVE_RECORDER_SIGN_API_KEY") == "stored"
    assert secrets.get("LIVE_RECORDER_SIGN_API_KEY") is None
    reloaded = Secrets(root)
    assert reloaded.state("LIVE_RECORDER_SIGN_API_KEY") == "stored"
    assert reloaded.get("LIVE_RECORDER_SIGN_API_KEY") == "stored-value"
    monkeypatch.setenv("LIVE_RECORDER_SIGN_API_KEY", "from-env")
    with pytest.raises(SecretEnvironmentLocked):
        secrets.write("LIVE_RECORDER_SIGN_API_KEY", "other")
    assert "LIVE_RECORDER_SIGN_API_KEY" in os.environ


def test_avatar_uses_grapheme_and_stable_identity():
    assert avatar_mark("あい", "tiktok:a")["mark"] == "あ"
    assert avatar_mark("e\u0301x", "twitcasting:e")["mark"] == "e\u0301"
    assert avatar_mark("@bob", "tiktok:bob")["mark"] == "B"
    assert avatar_mark("", "tiktok:bob")["mark"] == "B"
    assert avatar_mark("表示", "tiktok:bob")["color"] == avatar_mark("別の名前", "tiktok:bob")["color"]
    assert avatar_mark("表示", "tiktok:bob")["color"].startswith("#")


def test_recheck_end_stores_platform_ended_at(tmp_path, monkeypatch):
    """配信終了の再確認で録画が先に閉じても、配信の終了時刻を未確認のままにしない。"""
    import copy

    from live_recorder_windows import capture as capture_mod
    from live_recorder_windows.capture import run_capture

    _, settings = read_toml(Path("config.toml"))
    settings = copy.deepcopy(settings)
    settings["recording"]["streamlink"]["retry_initial_delay_seconds"] = 0
    monkeypatch.setattr(capture_mod.MediaTools, "resolve", lambda _path: object())
    monkeypatch.setattr(capture_mod, "record", lambda *args, **kwargs: None)
    engine = open_database(tmp_path / "end.sqlite3", 5000)
    stop = threading.Event()
    recordings = tmp_path / "rec"
    recordings.mkdir()
    try:
        with pytest.raises(ValueError, match="書込済み映像データがありません"):
            run_capture(
                engine, settings, recordings,
                Broadcast("twitcasting", "bob", "777", "title"),
                "https://twitcasting.tv/bob", "best", 30,
                lambda save, deadline, stop_event: "failed",
                stop, recheck_live=lambda: False,
            )
        assert stop.end_reason == "broadcast_ended"
        with engine.connect() as connection:
            assert connection.scalar(sa.select(broadcasts.c.platform_ended_at))
    finally:
        engine.dispose()


def test_same_live_accepts_official_end(tmp_path):
    created = int(datetime.now(UTC).timestamp())
    live = {
        "id": "777", "is_live": True, "is_protected": False, "is_membership": False,
        "is_premier": False, "title": "tc", "created": created,
    }
    ended = {**live, "is_live": False}
    responses = [
        httpx.Response(200, json={"movie": live}),
        httpx.Response(200, json={"movie": ended}),
        httpx.Response(404, json={"error": {"code": 404, "message": "Not Found"}}),
        httpx.Response(404, json={}),
    ]

    def handler(_req: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    adapter, client = _comment_client(handler, tmp_path)
    movie = Broadcast("twitcasting", "bob", "777", "tc")
    try:
        assert adapter.same_live(movie, time.monotonic() + 10) is True
        assert adapter.same_live(movie, time.monotonic() + 10) is False
        assert adapter.same_live(movie, time.monotonic() + 10) is False
        assert adapter.same_live(movie, time.monotonic() + 10) is None
    finally:
        client.close()


def test_offline_grace_keeps_end_time_after_capture_exits(tmp_path):
    """猶予中に録画スレッドが消えても、再確認できた終了時刻を配信へ残す。"""
    _, settings = read_toml(Path("config.toml"))
    engine = open_database(tmp_path / "mon.sqlite3", 5000)
    try:
        created = create_streamer(
            engine, platform="twitcasting", identifier="bob", monitoring_enabled=True, recording_enabled=True,
        )
        now = datetime.now(UTC).isoformat()
        with engine.begin() as connection:
            bid = int(connection.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="777", account="bob", streamer_id=created["id"], title="t",
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id="d" * 32, broadcast_id=bid, started_at=now, ended_at=now,
                recording_state="valid", comment_state="complete", mode="auto",
            ))

        class Stub:
            def __init__(self):
                self.item = Active(
                    "d" * 32, "twitcasting", "bob", "auto", datetime.now(UTC), threading.Event(), broadcast_id=bid,
                )

            def find_active_for_account(self, _platform, _account):
                return self.item

            def stop_internal(self, *_args, **_kwargs):
                raise AssertionError("取得はすでに終了しています")

            def open_session_id(self, *_args, **_kwargs):
                return None

            def close_open_session(self, *_args, **_kwargs):
                return False

            def start_auto(self, *_args, **_kwargs):
                return None

        stub = Stub()
        mon = MonitorScheduler(settings, engine, stub, Events(), probe_fn=lambda _p, _a: ProbeResult("OFFLINE"))
        row = {
            "id": created["id"], "platform": "twitcasting", "normalized_id": "bob",
            "monitoring_enabled": True, "recording_enabled": True, "consecutive_failures": 0,
        }
        mon.check_streamer(row, now_monotonic=100.0)
        with engine.connect() as connection:
            assert connection.scalar(sa.select(broadcasts.c.platform_ended_at)) is None
        stub.item = None
        mon.check_streamer(row, now_monotonic=100.0 + settings["monitoring"]["end_grace_seconds"] + 1)
        with engine.connect() as connection:
            assert connection.scalar(sa.select(broadcasts.c.platform_ended_at))
    finally:
        engine.dispose()


def test_anonymous_helper_stops_after_attempt_cap():
    calls = []

    def connect(_url):
        calls.append(1)
        raise RuntimeError("down")

    stop = threading.Event()
    settings = {"comments": {"twitcasting": {"anonymous_ws_retry_seconds": 0.01}}, "recording": {"reconnect_max_attempts": 9}}
    run_anonymous_ws_helper(
        None, "session", "movie", "wss://twitcasting.tv/socket", settings, stop, connect_fn=connect, max_attempts=2,
    )
    assert calls == [1, 1, 1]
    calls.clear()
    run_anonymous_ws_helper(
        None, "session", "movie", "wss://twitcasting.tv/socket", settings, stop, connect_fn=connect, max_attempts=0,
    )
    assert calls == [1]
