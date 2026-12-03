"""media.py と monitor.py の未実行分岐テスト。"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from live_recorder_windows import media
from live_recorder_windows.capture import Broadcast, BroadcastIdentityConflict
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, open_database, sessions, streamers
from live_recorder_windows.external import ExternalHeld
from live_recorder_windows.media import FinalizationBudget, MediaInterrupted, MediaTools
from live_recorder_windows.monitor import MonitorScheduler, ProbeResult, make_probe_fn
from live_recorder_windows.recorder import Events
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.secrets_env import Secrets


def _settings() -> dict:
    return read_toml(Path("config.toml"))[1]


def test_media_tools_resolve_and_budget_error_paths(tmp_path, monkeypatch):
    # Expired FinalizationBudget raises TimeoutExpired
    expired = FinalizationBudget(deadline=time.monotonic() - 1.0)
    with pytest.raises(subprocess.TimeoutExpired):
        expired.remaining(["ffmpeg"])

    # Missing executable
    monkeypatch.setattr(media.shutil, "which", lambda _name: None)
    with pytest.raises(ValueError, match="実行ファイルの組を解決できません"):
        MediaTools.resolve()
    monkeypatch.undo()

    # Invalid .shim format
    bad_dir = tmp_path / "bad_shim"
    bad_dir.mkdir()
    (bad_dir / "ffmpeg.exe").write_bytes(b"")
    (bad_dir / "ffmpeg.shim").write_text("not a valid shim", encoding="utf-8")
    (bad_dir / "ffprobe.exe").write_bytes(b"")
    with pytest.raises(ValueError, match="未対応のFFmpeg shim形式"):
        MediaTools.resolve(str(bad_dir))

    # Shim pointing to mismatched executable name
    other_exe = tmp_path / "other.exe"
    other_exe.write_bytes(b"")
    (bad_dir / "ffmpeg.shim").write_text(f'path = "{other_exe}"', encoding="utf-8")
    with pytest.raises(ValueError, match="実体名が一致しません"):
        MediaTools.resolve(str(bad_dir))

    # ffmpeg and ffprobe in different parent directories via shims
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "ffmpeg.exe").write_bytes(b"")
    (dir_b / "ffprobe.exe").write_bytes(b"")
    (bad_dir / "ffmpeg.shim").write_text(f'path = "{dir_a / "ffmpeg.exe"}"', encoding="utf-8")
    (bad_dir / "ffprobe.shim").write_text(f'path = "{dir_b / "ffprobe.exe"}"', encoding="utf-8")
    with pytest.raises(ValueError, match="配置が一致しません"):
        MediaTools.resolve(str(bad_dir))

    # Version mismatch between ffmpeg and ffprobe
    (dir_a / "ffprobe.exe").write_bytes(b"")
    (bad_dir / "ffprobe.shim").write_text(f'path = "{dir_a / "ffprobe.exe"}"', encoding="utf-8")
    outputs = iter(["ffmpeg version 7.0 foo", "ffprobe version 6.0 bar"])
    monkeypatch.setattr(subprocess, "check_output", lambda *_a, **_k: next(outputs))
    with pytest.raises(ValueError, match="版が一致しません"):
        MediaTools.resolve(str(bad_dir))


def test_media_tools_remux_packets_geometry_and_clip_origin(tmp_path, monkeypatch):
    tools = MediaTools(tmp_path / "ffmpeg.exe", tmp_path / "ffprobe.exe", "7.0", True)
    src = tmp_path / "in.ts"
    dst = tmp_path / "out.mp4"
    src.write_bytes(b"ts")

    class _FakeBudget:
        def __init__(self, code=0, stdout=b"", stderr=b""):
            self.code = code
            self.stdout = stdout
            self.stderr = stderr

        def remaining(self, _cmd):
            return 5.0

        def run(self, cmd):
            return subprocess.CompletedProcess(cmd, self.code, self.stdout, self.stderr)

    # remux failure raises RuntimeError
    monkeypatch.setattr(MediaTools, "probe", lambda _self, _p, _b: ("h264", "mpegts", 1000))
    with pytest.raises(RuntimeError, match="ffmpeg確定に失敗しました"):
        tools.remux(src, dst, _FakeBudget(code=1, stderr=b"err line"), "error")

    # remux post-probe validation failure raises ValueError
    probe_results = iter([("h264", "mpegts", 1000), ("hevc", "mp4", 1000)])
    monkeypatch.setattr(MediaTools, "probe", lambda _self, _p, _b: next(probe_results))
    with pytest.raises(ValueError, match="確定候補のMP4を検証できません"):
        tools.remux(src, dst, _FakeBudget(code=0), "error")
    monkeypatch.undo()

    # detect_timeline_shifts edge cases
    assert tools.detect_timeline_shifts(src, dst, _FakeBudget(), duration_ms=0) == []

    monkeypatch.setattr(
        MediaTools, "probe_geometry",
        lambda *_a, **_k: (_ for _ in ()).throw(MediaInterrupted("interrupted")),
    )
    with pytest.raises(MediaInterrupted):
        tools.detect_timeline_shifts(src, dst, _FakeBudget(), duration_ms=1000)

    monkeypatch.setattr(
        MediaTools, "probe_geometry",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("probe fail")),
    )
    assert tools.detect_timeline_shifts(src, dst, _FakeBudget(), duration_ms=1000) == []
    monkeypatch.undo()

    # _probe_packet_timeline parsing and failure
    with pytest.raises(RuntimeError, match="ffprobe packet scan failed"):
        tools._probe_packet_timeline(src, "a:0", _FakeBudget(code=1))

    packet_stdout = b"\npts_time=1.25|noeq|pos=bad\ndts_time=2.5|pos=128\npts_time=N/A|dts_time=N/A|pos=-1\n"
    packets = tools._probe_packet_timeline(src, "a:0", _FakeBudget(code=0, stdout=packet_stdout))
    assert packets == [(1.25, None), (2.5, 128)]

    # probe_geometry with tag rotation and side_data rotation (90 deg swaps width/height)
    geo_payload = json.dumps({
        "streams": [
            {"codec_type": "audio"},
            {
                "codec_type": "video",
                "width": 1920,
                "height": 1080,
                "tags": {"rotate": "invalid"},
                "side_data_list": [{"rotation": "90"}, {"rotation": "not-an-int"}],
            },
        ]
    }).encode("utf-8")
    monkeypatch.setattr(subprocess, "check_output", lambda *_a, **_k: geo_payload)
    assert tools.probe_geometry(src, 5.0) == (1080, 1920, True)

    geo_payload2 = json.dumps({
        "streams": [{"codec_type": "video", "width": 1280, "height": 720, "tags": {"rotate": "180"}}]
    }).encode("utf-8")
    monkeypatch.setattr(subprocess, "check_output", lambda *_a, **_k: geo_payload2)
    assert tools.probe_geometry(src, 5.0) == (1280, 720, False)
    monkeypatch.undo()

    # extract_wav pre-stopped and extract_clip invalid range
    stopped = threading.Event()
    stopped.set()
    with pytest.raises(MediaInterrupted):
        tools.extract_wav(src, tmp_path / "a.wav", 5.0, stop=stopped)
    with pytest.raises(ValueError, match="試聴範囲が不正"):
        tools.extract_clip(src, tmp_path / "clip.wav", 1000, 1000, 5.0)

    # _clip_origin branches: missing start_time, missing audio, skew > 20ms
    monkeypatch.setattr(MediaTools, "_packet_start", lambda _self, _s, sel, _t: None)
    monkeypatch.setattr(MediaTools, "_declared_starts", lambda _self, _s, _t: (1.0, None))
    monkeypatch.setattr(MediaTools, "_probe_json", lambda *_a, **_k: {"format": {}})
    assert tools._clip_origin(src, 5.0) == (1.0, 1.0)

    monkeypatch.setattr(MediaTools, "_declared_starts", lambda _self, _s, _t: (1.0, 1.5))
    assert tools._clip_origin(src, 5.0) == (1.0, 1.0)


def _seed_streamer(engine, platform: str, account: str, *, recording_enabled: bool = True, monitoring_enabled: bool = True):
    now = datetime.now(UTC).isoformat()
    with engine.begin() as conn:
        sid = int(conn.execute(streamers.insert().values(
            platform=platform, normalized_id=account, display_name=account,
            search_key=account.lower(),
            registered=True, monitoring_enabled=monitoring_enabled, recording_enabled=recording_enabled,
            created_at=now, updated_at=now,
        )).inserted_primary_key[0])
        row = conn.execute(streamers.select().where(streamers.c.id == sid)).mappings().one()
    return dict(row)


class _StubRecorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.active: dict = {}
        self.open_same: str | None = None
        self.open_any: str | None = None
        self.started: list = []
        self.stopped: list = []
        self.closed: list = []

    def find_active_for_account(self, platform: str, account: str):
        for item in self.active.values():
            if item.platform == platform and item.account == account:
                return item
        return None

    def open_session_id(self, _platform: str, _account: str, broadcast=None):
        return self.open_same if broadcast is not None else self.open_any

    def start_auto(self, broadcast, streamer_id, *, resume_instant=False):
        self.started.append((broadcast.external_id, streamer_id, resume_instant))
        return {"session_id": "s-new", "state": "accepted"}

    def stop_internal(self, session_id, reason, unconfirmed=False):
        self.stopped.append((session_id, reason, unconfirmed))

    def close_open_session(self, session_id, reason, unconfirmed=False):
        self.closed.append((session_id, reason, unconfirmed))


def test_monitor_scheduler_patrol_and_state_edge_cases(tmp_path):
    engine = open_database(tmp_path / "mon.sqlite3", 5000)
    settings = _settings()
    settings["monitoring"]["warning_consecutive_failures"] = 1
    settings["monitoring"]["end_grace_seconds"] = 10
    settings["monitoring"]["orphan_recheck_seconds"] = 10
    recorder = _StubRecorder()
    try:
        sched = MonitorScheduler(settings, engine, recorder, Events(), probe_fn=None)

        # No streamers -> _next_due_at is None and _patrol_delay returns interval
        assert sched._next_due_at("twitcasting", 100.0) is None
        assert sched._patrol_delay("twitcasting", 100.0, 0.0, 5.0) == 5.0
        sched._tick_once("twitcasting", now_monotonic=100.0)

        tc_row = _seed_streamer(engine, "twitcasting", "tc_alice", recording_enabled=False)

        # probe_fn is None -> returns UNKNOWN and increments skipped_internal
        res_none = sched.check_streamer(tc_row, now_monotonic=100.0)
        assert res_none.reason == "external_probe_not_enabled"

        # TwitCasting active recording yields every other tick
        recorder.active["a1"] = SimpleNamespace(
            id="a1", platform="twitcasting", account="tc_alice", streamer_id=tc_row["id"],
            external_id="m1", room_id=None, broadcast_id=1, thread=None, orphan_candidate=False,
        )
        # _next_due_at deduplicates active_rows and targets, and respects backoff for idle
        tc_row2 = _seed_streamer(engine, "twitcasting", "tc_bob")
        sched._backoff_until[tc_row2["id"]] = 150.0
        assert sched._next_due_at("twitcasting", 100.0) == 100.0

        sched._tick_once("twitcasting", now_monotonic=100.0)
        assert sched._status["twitcasting"].skipped_internal >= 2

        # All targets backed off / cooled down -> skipped_internal increments
        recorder.active.clear()
        sched._last_checked_monotonic[tc_row["id"]] = 100.0
        sched._tick_once("twitcasting", now_monotonic=101.0)
        assert sched._status["twitcasting"].skipped_internal >= 3

        # Probe raising exception records ERROR and appends warning at threshold=1
        sched.probe_fn = lambda _p, _a: (_ for _ in ()).throw(RuntimeError("net fail"))
        err_res = sched.check_streamer(tc_row, now_monotonic=200.0)
        assert err_res.state == "ERROR"
        assert sched.warnings and sched.warnings[-1]["account"] == "tc_alice"

        # Stale monotonic timestamp is ignored
        stale = sched.check_streamer(tc_row, now_monotonic=150.0)
        assert stale.state == "ERROR"

        # BroadcastIdentityConflict in _handle_state turns into UNKNOWN identity_unconfirmed
        live_broadcast = Broadcast("twitcasting", "tc_alice", "m2", "live title")
        sched.probe_fn = lambda _p, _a: ProbeResult("LIVE", live_broadcast)
        orig_handle = sched._handle_state
        sched._handle_state = lambda *_a, **_k: (_ for _ in ()).throw(BroadcastIdentityConflict("conflict"))
        conflict_res = sched.check_streamer(tc_row, now_monotonic=210.0)
        assert conflict_res.reason == "identity_unconfirmed"
        sched._handle_state = orig_handle

        # recording_enabled=False does not start auto recording
        sched.check_streamer(tc_row, now_monotonic=220.0)
        assert recorder.started == []

        # Parked instant session resumes via start_auto(..., resume_instant=True)
        now = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="m2", account="tc_alice", title="t",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id="parked-inst", broadcast_id=bid, started_at=now, ended_at=None,
                recording_state="recording", comment_state="collecting", mode="instant",
            ))
        recorder.open_same = "parked-inst"
        recorder.open_any = "parked-inst"
        sched.check_streamer(tc_row, now_monotonic=230.0)
        assert recorder.started == [("m2", tc_row["id"], True)]

        # OFFLINE grace period: first offline tracks, before grace does nothing, after grace closes parked session
        sched.probe_fn = lambda _p, _a: ProbeResult("OFFLINE")
        sched.check_streamer(tc_row, now_monotonic=300.0)
        sched.check_streamer(tc_row, now_monotonic=305.0)
        assert recorder.closed == []
        sched.check_streamer(tc_row, now_monotonic=315.0)
        assert recorder.closed == [("parked-inst", "broadcast_ended", False)]

        # UNKNOWN on parked session triggers _recheck_parked and closes after orphan_recheck_seconds
        recorder.closed.clear()
        sched.probe_fn = lambda _p, _a: ProbeResult("UNKNOWN", reason="temp")
        sched.check_streamer(tc_row, now_monotonic=400.0)
        assert recorder.closed == []
        sched.check_streamer(tc_row, now_monotonic=415.0)
        assert recorder.closed == [("parked-inst", "ended_unconfirmed", True)]
    finally:
        engine.dispose()


def test_make_probe_fn_error_and_rate_limit_paths(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "probe_inst"
    prepare_dedicated(Path.cwd(), root, 18310)
    target = Target.resolve(root)
    _, settings = target.load()
    settings["monitoring"]["twitcasting_min_gap_seconds"] = 0.0
    secrets = Secrets(root / "secrets.env")

    # Unsupported platform
    probe_no_creds = make_probe_fn(target, settings, secrets)
    assert probe_no_creds("unknown_plat", "a").reason == "unsupported_platform:unknown_plat"

    # TwitCasting without credentials
    assert probe_no_creds("twitcasting", "alice").reason == "twitcasting_credentials_unset"

    # TikTok ExternalHeld -> budget_wait=True
    import live_recorder_windows.tiktok as tiktok_mod
    monkeypatch.setattr(tiktok_mod, "probe_room", lambda *_a, **_k: (_ for _ in ()).throw(ExternalHeld("cooldown")))
    probe_tt = make_probe_fn(target, settings, secrets, tiktok_http_client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(500))))
    tt_res = probe_tt("tiktok", "alice")
    assert tt_res.budget_wait is True
    monkeypatch.undo()

    # TwitCasting 429 with Retry-After, X-RateLimit-Reset, and invalid JSON
    creds = {
        settings["credentials"]["twitcasting_client_id_env"]: "cid",
        settings["credentials"]["twitcasting_client_secret_env"]: "csec",
    }

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={
                "Content-Type": "application/json",
                "Retry-After": "12",
                "X-RateLimit-Reset": str(int(time.time()) + 30),
                "X-RateLimit-Remaining": "0",
            },
            content=b"{not-json",
        )

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    try:
        probe = make_probe_fn(target, settings, creds, http_client=client)
        res_429 = probe("twitcasting", "alice")
        assert res_429.state != "LIVE"
        # Next call hits cooldown -> ExternalHeld -> budget_wait=True
        res_held = probe("twitcasting", "alice")
        assert res_held.budget_wait is True
    finally:
        client.close()
