"""横断レビュー P1/P2 の局所確認。実配信・ログオフ・ブラウザは対象外。"""

from __future__ import annotations

import json
import os
import subprocess
import threading

import sqlalchemy as sa
from datetime import UTC, datetime
from pathlib import Path

import pytest

from live_recorder_windows.capture import Broadcast, live_recheck_decision, same_known_live, tiktok_identity
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, open_database, sessions
from live_recorder_windows.media import MediaTools
from live_recorder_windows.monitor import MonitorScheduler, ProbeResult
from live_recorder_windows.recorder import Active, Events, Recorder
from live_recorder_windows.secrets_env import SecretEnvironmentLocked, Secrets
from live_recorder_windows.streamers import avatar_mark, create_streamer
from live_recorder_windows.tiktok import explicit_age_restriction
from live_recorder_windows.twitcasting import (
    contiguous_comment_cursor,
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
    assert parse_ws_anonymous_number(payload, "123") is None
    assert parse_ws_anonymous_number({**payload, "movie_id": ""}, "123") is None
    assert parse_ws_anonymous_number({**payload, "movie_id": "123"}, "123") == ("555", 23)


def test_comment_cursor_stops_at_a_gap():
    assert contiguous_comment_cursor("10", set()) == ("10", False)
    assert contiguous_comment_cursor("10", {11, 12, 14}) == ("12", True)
    assert contiguous_comment_cursor("10", {11, 12}) == ("12", False)
    assert contiguous_comment_cursor(None, {3, 5}) == ("3", True)
    assert contiguous_comment_cursor(None, {3, 4}) == ("4", False)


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
        assert row.comment_state == "active"
        assert recorder.open_session_id("twitcasting", "held_user", "900") == "b" * 32
    finally:
        engine.dispose()


def test_secret_write_reloads_and_refuses_environment_override(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    secrets = Secrets(root)
    secrets.write("LIVE_RECORDER_SIGN_API_KEY", "stored-value")
    assert secrets.state("LIVE_RECORDER_SIGN_API_KEY") == "stored"
    reloaded = Secrets(root)
    assert reloaded.state("LIVE_RECORDER_SIGN_API_KEY") == "stored"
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


def test_anonymous_helper_stops_after_attempt_cap():
    calls = []

    def connect(_url):
        calls.append(1)
        raise RuntimeError("down")

    stop = threading.Event()
    run_anonymous_ws_helper(
        None, "session", "movie", "wss://twitcasting.tv/socket",
        {"comments": {"twitcasting": {"anonymous_ws_retry_seconds": 0.01}}, "recording": {"reconnect_max_attempts": 9}},
        stop, connect_fn=connect, max_attempts=2,
    )
    assert calls == [1, 1]
