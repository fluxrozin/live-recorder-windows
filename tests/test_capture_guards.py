"""録画開始の拒否条件と、取得失敗時に欠損を記録して不確かな映像を保全する挙動。"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from live_recorder_windows import capture
from live_recorder_windows.capture import Broadcast, run_capture
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import (
    broadcasts,
    collection_gaps,
    open_database,
    retry_budgets,
    segments,
    sessions,
    streamers,
)
from live_recorder_windows.recorder import Active, Events, Recorder
from live_recorder_windows.retry_budget import suppress_broadcast_auto
from live_recorder_windows.streamers import create_streamer

URL = "https://twitcasting.tv/loop_user/movie/777"


@pytest.fixture
def env(tmp_path):
    settings = read_toml(Path("config.toml"))[1]
    settings["comments"]["collection"]["late_receive_wait_seconds"] = 0
    root = tmp_path / "rec"
    root.mkdir()
    engine = open_database(tmp_path / "c.sqlite3", 5000)
    yield engine, settings, root
    engine.dispose()


def _run(env, broadcast=None, *, stop=None, duration=5, mode="instant", url=URL, **kw):
    engine, settings, root = env
    return run_capture(
        engine, settings, kw.pop("root", root), broadcast or Broadcast("twitcasting", "loop_user", "777", "t"),
        url, "best", duration, lambda _s, _d, _st: "complete", stop or threading.Event(), mode=mode, **kw,
    )


def _count(engine, table) -> int:
    with engine.connect() as conn:
        return conn.scalar(sa.select(sa.func.count()).select_from(table))


@pytest.mark.parametrize(
    "broadcast",
    [
        Broadcast("twitcasting", "bad id!", "1", "t"),
        Broadcast("twitcasting", "../evil", "1", "t"),
        Broadcast("tiktok", "a..b", "1", "t"),
        Broadcast("tiktok", "UPPERCASE", "1", "t"),  # 正規化前の識別子は受け付けない
        Broadcast("fixture", "not-loopback", "1", "t"),
        Broadcast("unknown", "x", "1", "t"),
    ],
)
def test_invalid_streamer_identity_never_creates_records(env, broadcast):
    engine, _s, _r = env
    with pytest.raises(ValueError):
        _run(env, broadcast)
    assert _count(engine, sessions) == 0 and _count(engine, broadcasts) == 0


def test_unusable_root_or_duration_is_rejected_before_any_record(env, tmp_path):
    engine, _s, _r = env
    with pytest.raises(ValueError, match="録画先"):
        _run(env, root=tmp_path / "does-not-exist")
    with pytest.raises(ValueError, match="録画先"):
        _run(env, duration=0)
    with pytest.raises(ValueError):
        _run(env, root=Path("relative"))
    assert _count(engine, sessions) == 0


def test_stop_requested_before_start_creates_no_session(env):
    engine, _s, _r = env
    stop = threading.Event()
    stop.set()
    with pytest.raises(ValueError, match="停止"):
        _run(env, stop=stop)
    assert _count(engine, sessions) == 0


def test_auto_recording_is_refused_when_the_streamer_setting_disabled_it(env):
    engine, _s, _r = env
    row = create_streamer(engine, platform="twitcasting", identifier="loop_user", recording_enabled=False)
    broadcast = Broadcast("twitcasting", "loop_user", "777", "t", streamer_id=row["id"])
    with pytest.raises(ValueError, match="設定"):
        _run(env, broadcast, mode="auto")
    assert _count(engine, sessions) == 0


def test_auto_recording_is_refused_for_archived_streamers(env):
    from live_recorder_windows.streamers import archive_streamer

    engine, _s, _r = env
    row = create_streamer(engine, platform="twitcasting", identifier="loop_user")
    archive_streamer(engine, row["id"])
    with pytest.raises(ValueError, match="設定"):
        _run(env, Broadcast("twitcasting", "loop_user", "777", "t", streamer_id=row["id"]), mode="auto")


def test_auto_recording_is_held_for_a_manually_stopped_or_ended_broadcast(env):
    engine, _s, _r = env
    row = create_streamer(engine, platform="twitcasting", identifier="loop_user")
    broadcast = Broadcast("twitcasting", "loop_user", "777", "t", streamer_id=row["id"])
    stop = threading.Event()
    stop.set()
    with pytest.raises(ValueError, match="停止"):  # 先に放送だけ登録しておく
        _run(env, broadcast, mode="auto", stop=stop)
    with engine.begin() as conn:
        conn.execute(broadcasts.insert().values(platform="twitcasting", account="loop_user", external_id="777", title="t"))
        bid = conn.scalar(sa.select(broadcasts.c.id))
    suppress_broadcast_auto(engine, bid, "manual_stop")
    with pytest.raises(ValueError, match="保留中.*manual_stop"):
        _run(env, broadcast, mode="auto")
    with engine.begin() as conn:
        conn.execute(broadcasts.update().values(auto_suppressed_at=None, auto_suppressed_reason=None,
                                                platform_ended_at=datetime.now(UTC).isoformat()))
    with pytest.raises(ValueError, match="保留中.*broadcast_ended"):
        _run(env, broadcast, mode="auto")
    assert _count(engine, sessions) == 0


def test_instant_recording_ignores_auto_suppression(env, monkeypatch):
    """利用者が明示したインスタント録画は、自動録画の抑止の影響を受けない。"""
    engine, _s, _r = env

    def no_media(_url, _quality, raw, *_a, **_k):
        return None, None

    monkeypatch.setattr(capture, "capture_stream", no_media)
    with engine.begin() as conn:
        conn.execute(broadcasts.insert().values(platform="twitcasting", account="loop_user", external_id="777", title="t"))
        bid = conn.scalar(sa.select(broadcasts.c.id))
    suppress_broadcast_auto(engine, bid, "manual_stop")
    stop = threading.Event()
    stop.set()
    # 停止済みなので録画はしないが、抑止による拒否ではなく停止による拒否になる
    with pytest.raises(ValueError, match="停止"):
        _run(env, stop=stop)


@pytest.mark.parametrize("expired", ["collection", "orphan", "during_probe", "capacity", "comments"])
def test_auto_recheck_deadline_only_suppresses_on_orphan_timeout(env, monkeypatch, expired):
    engine, settings, root = env
    row = create_streamer(engine, platform="twitcasting", identifier="loop_user")
    broadcast = Broadcast("twitcasting", "loop_user", "777", "t", streamer_id=row["id"])
    settings["monitoring"]["orphan_recheck_seconds"] = 1 if expired in {"orphan", "comments"} else 120
    now = 0.0
    stop = threading.Event()
    calls = []

    def wait(seconds):
        nonlocal now
        now += seconds
        return False

    def probe():
        calls.append(now)
        wait(10)
        return True

    def capacity(*args):
        if expired == "capacity" and getattr(stop, "recording_phase", None) == "starting":
            raise OSError

    def collect(save, deadline, comment_stop):
        if expired == "comments":
            comment_stop.wait()
        return "complete"

    monkeypatch.setattr(capture, "time", SimpleNamespace(monotonic=lambda: now, sleep=wait))
    monkeypatch.setattr(stop, "wait", wait)
    monkeypatch.setattr(capture, "capture_stream", lambda *a, **kw: (None, None))
    if expired == "capacity":
        monkeypatch.setattr(capture, "check_capacity", capacity)
    recorder = Recorder(None, settings, engine, root, {}, Events())
    item = Active("a" * 32, broadcast.platform, broadcast.account, "auto", datetime.now(UTC), stop)
    recorder.active[item.id] = item
    recorder._guard(item, lambda active, url: run_capture(
        engine, settings, root, broadcast, url, "best", 1 if expired == "collection" else 6,
        collect, active.stop, identifier=active.id, mode="auto", recheck_live=probe,
    ), URL)
    assert not recorder._uncertain
    if expired == "comments":
        assert now >= 6
    assert len(calls) == int(expired == "during_probe")
    with engine.connect() as conn:
        reason, unconfirmed = conn.execute(sa.select(sessions.c.end_reason, sessions.c.ended_unconfirmed)).one()
        suppression = conn.scalar(sa.select(broadcasts.c.auto_suppressed_reason))
    assert reason == ("ended_unconfirmed" if expired == "orphan" else "collection_deadline")
    assert unconfirmed == (expired == "orphan")
    assert suppression == ("ended_unconfirmed" if expired == "orphan" else None)


@pytest.mark.parametrize("limit", [0, 1])
def test_track_recheck_respects_remaining_attempts_and_manual_stop(env, monkeypatch, limit):
    engine, settings, _ = env
    settings["recording"]["reconnect_max_attempts"] = limit
    stop = threading.Event()
    decisions, probes = [], []

    def capture_local(*args, recheck_stall, **kwargs):
        decisions.append(recheck_stall(threading.Event()))
        stop.set()
        decisions.append(recheck_stall(threading.Event()))
        return None, None

    monkeypatch.setattr(capture, "capture_stream", capture_local)
    with pytest.raises(ValueError, match="書込済み映像データがありません"):
        _run(env, stop=stop, recheck_live=lambda: probes.append(1) or True)
    assert decisions == [bool(limit), False] and len(probes) == limit
    with engine.connect() as conn:
        assert conn.scalar(sa.select(retry_budgets.c.consumed)) == 0


@pytest.mark.parametrize("platform", ["instagram", "tiktok", "twitcasting"])
def test_unconfirmed_instant_recovery(env, platform):
    engine, settings, root = env
    recorder = Recorder(None, settings, engine, root, {}, Events())
    with engine.begin() as db:
        bid = db.execute(broadcasts.insert().values(
            platform=platform, account="loop_user", external_id="700", title="test")).inserted_primary_key[0]
        db.execute(sessions.insert().values(
            id="pending", broadcast_id=bid, started_at=datetime.now(UTC).isoformat(),
            recording_state="active", comment_state="active", mode="instant"))
    assert recorder.close_open_session("pending", reason="ended_unconfirmed", unconfirmed=True)
    with engine.connect() as db:
        assert db.execute(sessions.select()).one().ended_unconfirmed
        reason = db.scalar(sa.select(broadcasts.c.auto_suppressed_reason))
        assert reason == ("ended_unconfirmed" if platform == "instagram" else None)


def test_other_open_sessions_of_the_same_streamer_are_closed_as_unconfirmed(env, monkeypatch):
    engine, _s, _r = env
    now = datetime.now(UTC).isoformat()
    with engine.begin() as conn:
        old_bid = int(conn.execute(broadcasts.insert().values(
            platform="twitcasting", account="loop_user", external_id="old", title="old")).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id="stale", broadcast_id=old_bid, started_at=now, recording_state="active",
            comment_state="active", mode="instant"))
    monkeypatch.setattr(capture, "capture_stream", lambda *_a, **_k: (None, None))
    try:
        _run(env, duration=1)
    except Exception:
        pass  # 後続の挙動はここでは問わない。重要なのは取り残された旧セッションの扱い。
    with engine.connect() as conn:
        stale = conn.execute(sa.select(sessions).where(sessions.c.id == "stale")).first()
    assert stale.ended_at is not None and stale.end_reason == "ended_unconfirmed"


def test_a_session_id_held_by_a_closed_other_broadcast_cannot_be_reused(env):
    engine, _s, _r = env
    now = datetime.now(UTC).isoformat()
    with engine.begin() as conn:
        bid = int(conn.execute(broadcasts.insert().values(
            platform="twitcasting", account="someone", external_id="9", title="x")).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id="taken", broadcast_id=bid, started_at=now, ended_at=now, recording_state="valid",
            comment_state="complete", mode="instant"))
    with pytest.raises(ValueError, match="再開できません"):
        _run(env, identifier="taken")
    with engine.connect() as conn:
        assert conn.scalar(sa.select(sa.func.count()).select_from(sessions)) == 1


def test_capture_exception_is_recorded_as_a_gap_and_leaves_no_segment(env, monkeypatch):
    engine, _s, root = env

    def boom(*_a, **_k):
        raise RuntimeError("stream refused")

    monkeypatch.setattr(capture, "capture_stream", boom)
    try:
        _run(env, duration=3)
    except Exception:
        pass
    with engine.connect() as conn:
        gaps = conn.execute(sa.select(collection_gaps)).all()
        parts = conn.execute(sa.select(segments)).all()
        session = conn.execute(sa.select(sessions)).first()
    assert gaps and all(g.job_kind == "recording" for g in gaps)
    assert any("recording_attempt_failed" in g.reason or "retry_denied" in g.reason or "empty" in g.reason for g in gaps)
    assert all(p.state != "valid" for p in parts)
    assert session is not None and session.recording_state != "valid"
    assert not list(root.rglob("*.mp4"))


def test_streamers_table_is_untouched_by_capture_guards(env):
    engine, _s, _r = env
    with pytest.raises(ValueError):
        _run(env, Broadcast("twitcasting", "bad id", "1", "t"))
    assert _count(engine, streamers) == 0
