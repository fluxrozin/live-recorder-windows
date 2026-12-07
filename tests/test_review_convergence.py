"""横断修正の代表確認。監視の譲り、終了記録、字幕の待ちと削除。"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from live_recorder_windows.capture import Broadcast, converge_comment_state
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, open_database, segments, sessions
from live_recorder_windows.external import Budget, ExternalHeld
from live_recorder_windows.maintenance import _archive_delete_block_reason
from live_recorder_windows.media import media_filename
from live_recorder_windows.monitor import MonitorScheduler
from live_recorder_windows.recorder import Events, Recorder
from live_recorder_windows.streamers import create_streamer
from live_recorder_windows.subtitles import SubtitlePipeline
from live_recorder_windows.twitcasting import TwitCasting


def test_comment_state_converges_only_while_it_is_open():
    row = type("Row", (), {"comment_state": "active", "comment_saved": 2})()
    assert converge_comment_state(row) == "partial"
    row.comment_saved = 0
    assert converge_comment_state(row) == "failed"
    row.comment_state = "complete"
    assert converge_comment_state(row) is None


def test_shared_budget_wait_is_transient_and_expiry_is_not(tmp_path):
    budget = Budget(tmp_path / "budget.sqlite3")
    expires = datetime.now(UTC).timestamp() + 3600
    budget.reserve("scope", maximum=1, seconds=60, expires=expires)
    with pytest.raises(ExternalHeld) as held:
        budget.reserve("scope", maximum=1, seconds=60, expires=expires)
    assert held.value.transient is True
    with pytest.raises(ExternalHeld) as expired:
        budget.reserve("scope", maximum=1, seconds=60, expires=datetime.now(UTC).timestamp() - 1)
    assert expired.value.transient is False


def test_idle_target_is_checked_after_two_active_picks(tmp_path):
    _, settings = read_toml(Path("config.toml"))
    engine = open_database(tmp_path / "monitor.sqlite3", 5000)
    try:
        active_a = create_streamer(engine, platform="tiktok", identifier="active_a")
        active_b = create_streamer(engine, platform="tiktok", identifier="active_b")
        idle = create_streamer(engine, platform="tiktok", identifier="idle_c")

        class Stub:
            def __init__(self):
                self.lock = threading.Lock()
                self.active = {
                    "a": type("A", (), {"platform": "tiktok", "account": "active_a", "streamer_id": active_a["id"]})(),
                    "b": type("A", (), {"platform": "tiktok", "account": "active_b", "streamer_id": active_b["id"]})(),
                }

            def find_active_for_account(self, platform, account):
                return next((item for item in self.active.values() if item.platform == platform and item.account == account), None)

        seen = []
        sched = MonitorScheduler(settings, engine, Stub(), Events(), probe_fn=lambda *_: None)

        def check(row, now_monotonic=None):
            seen.append(row["id"])
            with sched.lock:
                sched._last_checked_monotonic[row["id"]] = now_monotonic or 0.0

        sched.check_streamer = check
        for moment in (1_000.0, 1_040.0, 1_080.0):
            sched._tick_once("tiktok", now_monotonic=moment)
        assert seen[0] in {active_a["id"], active_b["id"]}
        assert seen[1] in {active_a["id"], active_b["id"]}
        assert seen[2] == idle["id"]
    finally:
        engine.dispose()


def test_unstarted_speech_pending_does_not_block_delete(tmp_path):
    part = {"state": "valid", "srt_state": "none", "speech_state": "pending", "ass_state": "empty"}
    assert _archive_delete_block_reason(tmp_path, False, "ended", [part]) is None
    running = {**part, "speech_state": "running"}
    assert _archive_delete_block_reason(tmp_path, False, "ended", [running])
    video = {**part, "state": "pending"}
    assert _archive_delete_block_reason(tmp_path, False, "ended", [video])


def test_monitoring_off_closes_a_parked_auto_session(tmp_path):
    engine = open_database(tmp_path / "parked.sqlite3", 5000)
    try:
        recorder = Recorder(None, {}, engine, tmp_path, None, Events())
        now = datetime.now(UTC).isoformat()
        with engine.begin() as connection:
            bid = int(connection.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:parked", account="parked", title="",
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id="p" * 32, broadcast_id=bid, started_at=now,
                recording_state="held", comment_state="active", mode="auto", comment_saved=1,
            ))
        assert recorder.stop_auto_for_streamer("tiktok", "parked") is True
        with engine.connect() as connection:
            row = connection.execute(sessions.select().where(sessions.c.id == "p" * 32)).one()
        assert row.ended_at is not None
        assert row.end_reason == "config_disabled"
        assert row.comment_state == "partial"
    finally:
        engine.dispose()


def test_missing_model_blocks_before_the_gpu_wait(tmp_path):
    _, settings = read_toml(Path("config.toml"))
    engine = open_database(tmp_path / "speech.sqlite3", 5000)
    try:
        now = datetime.now(UTC).isoformat()
        sid = "s" * 32
        with engine.begin() as connection:
            bid = int(connection.execute(broadcasts.insert().values(
                platform="fixture", external_id="speech", account="demo", title="live",
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=now, ended_at=now,
                recording_state="valid", comment_state="complete", mode="instant",
            ))
            connection.execute(segments.insert().values(
                id=sid, session_id=sid, state="valid", segment_no=1,
                temporary_path=str(tmp_path / "clip.part"), path=str(tmp_path / "clip.mp4"),
                speech_state="pending", srt_state="none", ass_state="pending", raw_retained=False,
            ))

        class Models:
            def is_ready(self, _name):
                return False

        pipe = SubtitlePipeline(engine, settings, Models(), Events(), gpu_occupancy=lambda: None)
        pipe.run_ass_for_segment = lambda _seg_id: {"ass_state": "pending"}
        pipe._start_speech_or_wait(sid)
        with engine.connect() as connection:
            row = connection.execute(segments.select().where(segments.c.id == sid)).one()
        assert row.speech_state == "blocked"
        assert "未取得" in (row.speech_error or "")
        assert row.speech_path is None
    finally:
        engine.dispose()


def test_one_offline_does_not_end_comments_before_the_grace(tmp_path):
    created = int(datetime.now(UTC).timestamp())
    calls = {"live": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if "current_live" in str(req.url):
            calls["live"] += 1
            return httpx.Response(200, json={"movie": {
                "id": "777", "is_live": calls["live"] == 1, "is_protected": False,
                "is_membership": False, "is_premier": False, "title": "tc", "created": created,
            }})
        return httpx.Response(200, json={
            "movie_id": "777", "all_count": 1,
            "comments": [{"id": "1", "message": "m", "created": created, "from_user": {"screen_id": "viewer", "name": "Viewer"}}],
        })

    _, settings = read_toml(Path("config.toml"))
    settings["monitoring"]["twitcasting_min_gap_seconds"] = 0
    settings["monitoring"]["end_grace_seconds"] = 30
    settings["comments"]["twitcasting"]["twitcasting_comment_poll_seconds"] = 0.01
    budget = Budget(tmp_path / "budget.sqlite3")
    grant = SimpleNamespace(account="bob", expires=time.time() + 120, api_requests=100)
    class Stop(threading.Event):
        """終了を5回見たら試験側で収集を終える。収集側が set() したかを数える。"""

        def __init__(self):
            super().__init__()
            self.collector_sets = 0

        def set(self):
            self.collector_sets += 1
            super().set()

        def is_set(self):
            return super().is_set() or calls["live"] >= 6  # 初回のLIVE後にOFFLINEを5回観測

    stop = Stop()
    movie = Broadcast("twitcasting", "bob", "777", "tc")
    with httpx.Client(base_url="https://apiv2.twitcasting.tv", transport=httpx.MockTransport(handler)) as client:
        adapter = TwitCasting(client, budget, grant, settings)
        # 締切は保険。負荷で遅くても、猶予(30秒)内にOFFLINEを複数回見るまで待つ。
        status = adapter.collect(
            movie, lambda _events: None, datetime.fromtimestamp(created - 5, UTC),
            time.monotonic() + 60, stop,
        )
    assert calls["live"] >= 6
    assert status == "complete"
    assert stop.collector_sets == 0  # 猶予前の終了でコメント収集が自分で止まらない


def test_long_folder_shortens_the_title_and_a_deeper_one_is_rejected():
    folder = Path("D:/") / ("d" * 167)
    name = media_filename("tiktok", "account", "20261201_120000", "とても長い配信タイトル" * 8, folder=folder)
    assert len(str(folder / (name.removesuffix(".mp4") + "_comment.srt"))) <= 240
    assert "とても長い配信タイトル" * 8 not in name
    with pytest.raises(ValueError):
        media_filename("tiktok", "account", "20261201_120000", "title", folder=Path("D:/") / ("d" * 190))
