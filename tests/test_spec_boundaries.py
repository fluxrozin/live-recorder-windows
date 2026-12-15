"""未到達だった仕様境界を、外部通信なしの専用領域で確認する。"""

from __future__ import annotations

import io
import json
import logging
import os
import sqlite3
import subprocess
import threading
import time
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from live_recorder_windows import streamlink_child, tiktok, twitcasting, twitcasting_preroll
from live_recorder_windows.capture import (
    Broadcast,
    BroadcastIdentityConflict,
    Comment,
    _LinkedStop,
    check_capacity,
    ensure_broadcast,
    find_broadcast,
    live_recheck_decision,
    mark_platform_ended,
    recheck_stop_log_level,
    safe_streamer_dir,
    same_known_live,
    same_tiktok_live,
    save_comments,
    stored_broadcast,
    tiktok_identity,
)
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, open_database, segments, sessions, streamers
from live_recorder_windows.external import Budget, ExternalHeld
from live_recorder_windows.files import checked_local_path, file_identity, replace_owned
from live_recorder_windows.maintenance import archive_delete_phase, list_deleted_archive_ids
from live_recorder_windows.media import (
    MediaTools,
    _summarize_stderr,
    capture_stream,
    finite_seconds,
    media_write_delta_ms,
    speech_audio_filter,
)
from live_recorder_windows.runtime import (
    Busy,
    Target,
    _adopt_legacy_after_stop,
    _differences,
    _read_maint_kind,
    _read_owned_busy_endpoint,
    bound_socket,
    checked_directories,
    effective_config,
    exclusive,
    integrate_shared_control,
    is_owned_process_alive,
    json_bytes,
    prepare_dedicated,
    process_creation_time,
    read_json,
    request_session_stop,
    status,
    stop,
    terminate_owned_process,
)
from live_recorder_windows.subtitles import (
    SubtitlePipeline,
    _environment_block,
    _escape_ass,
    _publish_or_replace,
    adjust_speech_cues,
    parse_srt,
    render_ass,
    render_speech_srt,
    speech_publish_plan,
)
from live_recorder_windows.twitcasting import ApiResponse, LiveGrant, TwitCasting


def _settings() -> dict:
    return deepcopy(read_toml(Path("config.toml"))[1])


def _engine(tmp_path: Path):
    return open_database(tmp_path / "boundary.sqlite3", 1000)


def test_file_identity_rejects_a_directory(tmp_path):
    with pytest.raises(ValueError, match="一意に所有を照合できるファイルではありません"):
        file_identity(tmp_path)


def test_media_refuses_a_missing_ffmpeg_pair_and_keeps_audio_skew_finite(tmp_path):
    with pytest.raises(FileNotFoundError):
        MediaTools.resolve(str(tmp_path))
    assert speech_audio_filter(30).startswith("adelay=30")
    assert speech_audio_filter(-30).startswith("asetpts=PTS-STARTPTS,atrim=start=0.030")
    assert speech_audio_filter(0) == "aresample=async=1:osr=16000"
    assert finite_seconds("nan") is None
    assert finite_seconds("not-a-number") is None
    assert finite_seconds("N/A") is None


def test_preroll_does_not_trim_when_the_boundary_is_not_a_silent_known_prefix(tmp_path):
    tools = MediaTools.resolve()
    clip = tmp_path / "mixed.mp4"
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
        "-f", "lavfi", "-i", "color=black:s=160x90:r=25", "-f", "lavfi", "-i", "color=white:s=160x90:r=25",
        "-filter_complex", "[1:v][2:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map", "0:a",
        "-t", "1", "-c:v", "libx264", "-c:a", "aac", str(clip),
    ], capture_output=True, check=True, timeout=20)
    hashed = subprocess.check_output([
        str(tools.ffmpeg), "-v", "error", "-i", str(clip), "-map", "0:v:0",
        "-f", "framehash", "-hash", "md5", "-",
    ], text=True, timeout=10)
    first = next(line.rsplit(",", 1)[-1].strip() for line in hashed.splitlines() if not line.startswith("#"))
    twitcasting_preroll.CYCLE = (first,)
    try:
        assert twitcasting_preroll.analyse_head(tools, clip, time.monotonic() + 15) == 0.0
    finally:
        twitcasting_preroll.CYCLE = tuple(
            json.loads(Path(twitcasting_preroll.__file__).with_suffix(".json").read_text(encoding="utf-8"))["frame_md5"]
        )


def test_preservation_file_without_a_ledger_is_not_a_deletion_record(tmp_path):
    control = tmp_path / "control"
    control.mkdir()
    sqlite3.connect(control / "preservation.sqlite3").close()
    assert list_deleted_archive_ids(control) == set()
    assert archive_delete_phase(control, "missing") is None


def test_streamlink_child_enforces_plugin_movie_and_quality(monkeypatch):
    copied = io.BytesIO()

    class _Stdout:
        buffer = copied

    monkeypatch.setattr(streamlink_child.sys, "stdout", _Stdout())

    class _Stream:
        def open(self):
            return io.BytesIO(b"segment-bytes")

    class _Plugin:
        __module__ = "streamlink.plugins.twitcasting"
        id = "42"

        def __init__(self, session, url):
            self.session = session
            self.url = url

        def streams(self):
            return {"hls_high": _Stream()}

    url = "https://twitcasting.tv/caster"
    with (
        patch.object(streamlink_child.Streamlink, "resolve_url", return_value=("other", _Plugin, url)),
        pytest.raises(ValueError, match="Unexpected Streamlink plugin"),
    ):
        streamlink_child.copy_twitcasting(url, "42", "hls_high", 5)

    _Plugin.id = "99"
    with (
        patch.object(streamlink_child.Streamlink, "resolve_url", return_value=("twitcasting", _Plugin, url)),
        pytest.raises(ValueError, match="Movie ID mismatch"),
    ):
        streamlink_child.copy_twitcasting(url, "42", "hls_high", 5)

    _Plugin.id = "42"

    class _Empty(_Plugin):
        __module__ = "streamlink.plugins.twitcasting"

        def streams(self):
            return {}

    with (
        patch.object(streamlink_child.Streamlink, "resolve_url", return_value=("twitcasting", _Empty, url)),
        pytest.raises(ValueError, match="No allowed Streamlink quality"),
    ):
        streamlink_child.copy_twitcasting(url, "42", "hls_high", 5)

    with patch.object(streamlink_child.Streamlink, "resolve_url", return_value=("twitcasting", _Plugin, url)):
        streamlink_child.copy_twitcasting(url, "42", "hls_high,hls_low", 5)
    assert copied.getvalue() == b"segment-bytes"

    class _TikTok(_Plugin):
        __module__ = "streamlink.plugins.other"

    live = "https://www.tiktok.com/@alice/live"
    with (
        patch.object(streamlink_child.Streamlink, "resolve_url", return_value=("youtube", _TikTok, live)),
        pytest.raises(ValueError, match="Unexpected Streamlink plugin"),
    ):
        streamlink_child.copy_tiktok(live, "best", 5)

    class _TikTokOk(_Plugin):
        __module__ = "streamlink.plugins.tiktok"

        def streams(self):
            return {"best": _Stream()}

    copied.seek(0)
    copied.truncate(0)
    with patch.object(streamlink_child.Streamlink, "resolve_url", return_value=("tiktok", _TikTokOk, live)):
        with pytest.raises(ValueError, match="identity unavailable or mismatched"):
            streamlink_child.copy_tiktok(live, "best", 5, "99")
        assert copied.getvalue() == b""
        streamlink_child.copy_tiktok(live, "best", 5, "42")
    assert copied.getvalue() == b"segment-bytes"


def test_tiktok_room_contract_keeps_live_when_only_a_room_id_exists(monkeypatch):
    assert tiktok._parse_tiktok_timestamp(1_700_000_000_000).year == 2023
    assert tiktok._parse_tiktok_timestamp(1_700_000_000_000_000).year == 2023
    assert tiktok._parse_tiktok_timestamp(1) is None

    event = SimpleNamespace(
        common=SimpleNamespace(msg_id="m1", create_time=1_700_000_000_000),
        user=SimpleNamespace(display_id=None, unique_id="alice", id=7, nickname=None, nick_name=None),
        content="こんにちは",
        comment=None,
    )
    comment = tiktok._comment_from_event(event)
    assert comment.event_id == "m1" and comment.author == "alice" and comment.posted_at is not None
    held = tiktok.TikTokCommentBuffer("stream-a", "room-a")
    assert held.flush_verified() == []
    assert held.push(comment) == []
    assert held.verify("stream-b", "room-b") is False and held.rejected is True
    assert held.verify("stream-a", "room-a") is False
    matched = tiktok.TikTokCommentBuffer("stream-a", "room-a")
    assert matched.push(comment) == []
    assert matched.verify("stream-a", "room-a") is True
    assert [item.event_id for item in matched.flush_verified()] == ["m1"]

    payload = {
        "data": {
            "user": {"roomId": "room-9"},
            "liveRoom": {"status": 2, "title": "配信", "startTime": 1_700_000_000},
        },
    }
    raw = json.dumps(payload).encode()

    class _UnrepresentableTime:
        @staticmethod
        def fromtimestamp(*_args, **_kwargs):
            raise OSError("unrepresentable")

    monkeypatch.setattr(tiktok, "datetime", _UnrepresentableTime)
    probe = tiktok.parse_room_response("alice", 200, "application/json", raw)
    assert probe.state == "LIVE"
    assert probe.stream_id is None and probe.room_id == "room-9" and probe.started_at is None
    broadcast = probe.as_broadcast("alice")
    assert broadcast is not None and broadcast.id_kind == "room" and broadcast.external_id == "room-9"

    stop = threading.Event()
    stop.set()
    tiktok._LAST_ROOM_REQUEST_AT = time.monotonic()
    try:
        tiktok._wait_room_gap(30, stop)
    finally:
        tiktok._LAST_ROOM_REQUEST_AT = 0


def test_twitcasting_api_errors_hold_without_treating_every_404_as_offline(tmp_path):
    settings = _settings()
    settings["monitoring"]["twitcasting_min_gap_seconds"] = 0
    grant = LiveGrant("caster", time.time() + 3600, 5, 30, True)
    budgets = 0

    def client(status: int, body: bytes = b"{}", headers: dict | None = None):
        def handler(_request):
            return httpx.Response(status, content=body, headers=headers or {"Content-Type": "application/json"})

        return httpx.Client(transport=httpx.MockTransport(handler), base_url="https://apiv2.twitcasting.tv")

    def api(status: int, body: bytes = b"{}", headers: dict | None = None):
        nonlocal budgets
        budgets += 1
        return TwitCasting(client(status, body, headers), Budget(tmp_path / f"budget-{budgets}.sqlite3"), grant, settings)

    with pytest.raises(ExternalHeld, match="試行上限または期限"):
        api(200)._get("/users/caster/current_live", deadline=time.monotonic() - 1)
    expired = LiveGrant("caster", time.time() - 1, 5, 30, True)
    with pytest.raises(ExternalHeld, match="許可期限"):
        TwitCasting(client(200), Budget(tmp_path / "budget-expired.sqlite3"), expired, settings)._get(
            "/users/caster/current_live", deadline=time.monotonic() + 30,
        )
    with pytest.raises(ExternalHeld, match="認証に失敗"):
        api(401)._get("/users/caster/current_live", deadline=time.monotonic() + 30)
    with pytest.raises(ExternalHeld, match="アクセス制限"):
        api(403)._get("/users/caster/current_live", deadline=time.monotonic() + 30)
    with pytest.raises(ApiResponse) as limited:
        api(429, headers={"Content-Type": "application/json", "Retry-After": "9"})._get(
            "/users/caster/current_live", deadline=time.monotonic() + 30,
        )
    assert limited.value.status == 429
    with pytest.raises(ApiResponse) as missing:
        api(404, json.dumps({"error": {"code": 100, "message": "other"}}).encode())._get(
            "/users/caster/current_live", deadline=time.monotonic() + 30,
        )
    assert missing.value.payload["error"]["code"] == 100
    with pytest.raises(ExternalHeld, match="応答形式"):
        api(200, b"not-json", {"Content-Type": "text/plain"})._get(
            "/users/caster/current_live", deadline=time.monotonic() + 30,
        )

    assert twitcasting.probe_current_live_response("caster", 404, {"error": {"code": 404, "message": "User is not found"}})[0] == "OFFLINE"
    assert twitcasting.probe_current_live_response("caster", 404, {"error": {"code": 100, "message": "other"}})[0] == "UNKNOWN"
    assert twitcasting.comment_collection_floor("auto", datetime.now(UTC), "not-a-time") <= datetime.now(UTC)


def test_runtime_refuses_unowned_processes_overlapping_paths_and_bad_markers(tmp_path):
    assert process_creation_time(0) is None
    assert process_creation_time(2**31) is None
    created = process_creation_time(os.getpid())
    assert isinstance(created, int) and created > 0
    assert is_owned_process_alive({"pid": True}) == (False, None)
    assert is_owned_process_alive({"pid": os.getpid(), "pid_created_at": created + 1}) == (False, None)
    assert is_owned_process_alive({"pid": os.getpid(), "pid_created_at": created}) == (True, os.getpid())
    assert terminate_owned_process({"pid": 0, "pid_created_at": 1}, confirm_current=lambda: True) is False
    assert terminate_owned_process({"pid": 2**31, "pid_created_at": 1}, confirm_current=lambda: False) is False

    payload = tmp_path / "runtime.json"
    payload.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="不正な実行時情報"):
        read_json(payload)
    payload.write_text(json_bytes({"ok": True}).decode(), encoding="utf-8")
    assert read_json(payload) == {"ok": True}

    lock = tmp_path / "runtime.lock"
    lock.write_bytes(b"x")
    started, release = threading.Event(), threading.Event()

    def hold():
        with exclusive(lock):
            started.set()
            release.wait(2)

    holder = threading.Thread(target=hold)
    holder.start()
    assert started.wait(2)
    with pytest.raises(Busy, match="排他できません"):
        with exclusive(lock):
            pass
    release.set()
    holder.join(2)

    nested = tmp_path / "recordings" / "day"
    nested.mkdir(parents=True)
    with pytest.raises(ValueError, match="重複"):
        checked_directories((checked_local_path(tmp_path / "recordings"), checked_local_path(nested)))

    empty = tmp_path / "missing-toml"
    empty.mkdir()
    with pytest.raises(ValueError, match="配布TOML"):
        Target.resolve(empty)

    dedicated = tmp_path / "dedicated-root"
    dedicated.mkdir()
    (dedicated / "config.toml").write_text("x", encoding="utf-8")
    marker_dir = dedicated / ".local-checks"
    marker_dir.mkdir()
    (marker_dir / "dedicated.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="所有記録が一致しません"):
        Target.resolve(dedicated)

    hidden = tmp_path / ".local-checks" / "child"
    hidden.mkdir(parents=True)
    (hidden / "config.toml").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="準備済みの所有記録"):
        Target.resolve(hidden)


def test_capture_identity_comment_floor_and_directory_names(tmp_path):
    engine = _engine(tmp_path)
    try:
        reserved = safe_streamer_dir(engine, "CON")
        assert reserved.casefold() != "con" and reserved.startswith("con_")
        assert safe_streamer_dir(engine, "CON") == reserved

        assert live_recheck_decision("LIVE", True) is True
        assert live_recheck_decision("LIVE", False) is False
        assert live_recheck_decision("OFFLINE", True) is False
        assert live_recheck_decision("ERROR", True) is None
        assert same_tiktok_live("stream-a", "room-a", "stream-a", "room-b") is False
        assert same_tiktok_live("stream-a", None, "stream-a", "room-b") is True
        assert same_tiktok_live(None, "room-a", None, "room-a") is True
        assert same_known_live("twitcasting", None, None, Broadcast("twitcasting", "caster", "1", "")) is True
        assert same_known_live("twitcasting", "1", None, Broadcast("twitcasting", "caster", "2", "")) is False

        legacy = stored_broadcast({
            "platform": "tiktok", "external_id": "room-old", "account": "alice",
            "room_id": "room-old", "title": "旧",
        })
        assert legacy.id_kind == "room" and legacy.stream_id is None
        prefixed = stored_broadcast({
            "platform": "tiktok", "external_id": "stream:live-1", "account": "alice",
            "room_id": "room-1", "title": "新", "platform_started_at": "2026-01-01T00:00:00+00:00",
        })
        assert prefixed.id_kind == "stream" and prefixed.stream_id == "live-1" and prefixed.platform_started_at

        started = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
        with engine.begin() as connection:
            broadcast_id = connection.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:live-9", account="alice", title="",
                room_id="room-9", platform_started_at=started,
            )).inserted_primary_key[0]
            connection.execute(sessions.insert().values(
                id="s" * 32, broadcast_id=broadcast_id, started_at=started,
                recording_state="active", comment_state="active",
            ))
            mark_platform_ended(connection, None, started)
            mark_platform_ended(connection, int(broadcast_id), started)
            mark_platform_ended(connection, int(broadcast_id), "2099-01-01T00:00:00+00:00")
            stored_end = connection.execute(
                broadcasts.select().where(broadcasts.c.id == broadcast_id)
            ).one().platform_ended_at
            assert stored_end == started
            with pytest.raises(BroadcastIdentityConflict, match="同一性を確認できません"):
                find_broadcast(connection, Broadcast("tiktok", "alice", "live-9", "", room_id="room-other"))

        assert save_comments(engine, "s" * 32, []) == 0
        posted = datetime(2026, 1, 1, 0, 0, 2, tzinfo=UTC)
        inserted = save_comments(engine, "s" * 32, [Comment("c1", "本文", "alice", posted, posted_at=posted)])
        assert inserted == 1
        again = save_comments(engine, "s" * 32, [Comment("c1", "本文", "alice", posted, posted_at=posted)])
        assert again == 0
        with engine.connect() as connection:
            row = connection.execute(sessions.select().where(sessions.c.id == "s" * 32)).one()
            assert row.comment_saved == 1 and row.comment_duplicates == 1

        outer, local = threading.Event(), threading.Event()
        linked = _LinkedStop(outer, local)
        assert linked.wait(0) is False
        linked.note_comment_progress("active")
        assert outer.comment_progress == "active"
        linked.stop_session("restricted")
        assert outer.is_set() and outer.end_reason == "restricted" and linked.wait(0) is True
    finally:
        engine.dispose()


def _ass() -> dict:
    return {
        "speech_gap_threshold_seconds": 0.2,
        "speech_seconds_per_character": 0.2,
        "speech_min_duration_seconds": 1,
        "speech_max_duration_seconds": 8,
        "speech_font_size": 48,
        "comment_font_size": 36,
        "outline_width": 2,
        "shadow_width": 1,
        "font_name": "EAW CONSOLE",
    }


def test_subtitle_contracts_drop_invalid_cues_and_keep_the_previous_file(tmp_path):
    assert _environment_block("モデル未取得") is True
    assert _environment_block("CUDA driver mismatch") is True
    assert _environment_block("disk full") is False
    assert _escape_ass("行1\n{tag}\\x") == "行1\\N｛tag｝＼x"

    srt = tmp_path / "sample.srt"
    srt.write_text(
        "\n\nshort\n\n"
        "1\nbad time\n本文\n\n"
        "2\n00:00:02,000 --> 00:00:01,000\n逆転\n\n"
        "3\n00:00:00,000 --> 00:00:01,500\n残す\n",
        encoding="utf-8",
    )
    cues = parse_srt(srt)
    assert [cue["text"] for cue in cues] == ["残す"]
    assert render_speech_srt([{"start_ms": 0, "end_ms": 100, "text": "a"}], 0) == b""
    clipped = render_speech_srt(
        [{"start_ms": -100, "end_ms": 5_000, "text": "長い"}, {"start_ms": 0, "end_ms": 10, "text": ""}],
        1_000,
    )
    assert b"00:00:01,000" in clipped and "長い".encode() in clipped

    assert speech_publish_plan([], 0, word_timestamps_skipped=False, has_existing=True)[0] == "keep"
    assert speech_publish_plan([], 1_000, word_timestamps_skipped=False, has_existing=True, empty_audio=True)[0] == "keep"
    assert speech_publish_plan([], 1_000, word_timestamps_skipped=False, has_existing=True, raw_cues_dropped=True)[0] == "keep"
    assert speech_publish_plan([], 1_000, word_timestamps_skipped=True, has_existing=True)[0] == "keep"
    assert speech_publish_plan([], 1_000, word_timestamps_skipped=False, has_existing=False) == ("empty", "")

    extended = adjust_speech_cues(
        [{"start_ms": 0, "end_ms": 100, "text": "あいうえおかきくけこ"}],
        10_000,
        _ass(),
    )
    assert extended[0]["end_ms"] > 100

    comments = [{"start_ms": 0, "end_ms": 5_000, "text": f"c{index}"} for index in range(12)]
    body, omitted = render_ass(
        speech_cues=[{"start_ms": 0, "end_ms": 1_000, "text": "音声"}],
        comment_cues=comments,
        duration_ms=5_000,
        width=640,
        height=360,
        ass_settings=_ass(),
    )
    assert body.startswith(b"\xef\xbb\xbf") and omitted > 0
    empty, omitted_empty = render_ass(
        speech_cues=[], comment_cues=[{"start_ms": 0, "end_ms": 100, "text": ""}],
        duration_ms=1_000, width=640, height=360, ass_settings=_ass(),
    )
    assert empty == b"" and omitted_empty == 0

    target = tmp_path / "speech.srt"
    target.write_bytes(b"previous")
    identity = file_identity(target)
    with pytest.raises(ValueError, match="所有・世代が一致しない"):
        _publish_or_replace(target, b"next", existing_path=str(target), existing_id=(identity[0], identity[1] + 1))
    assert target.read_bytes() == b"previous"



def test_replace_refuses_the_same_path(tmp_path):
    target = tmp_path / "same.mp4"
    target.write_bytes(b"x")
    with pytest.raises(ValueError, match="同一ディレクトリ内の別ファイル"):
        replace_owned(target, target, file_identity(target))


def test_silent_known_prefix_trims_at_the_next_keyframe(tmp_path, monkeypatch):
    first, second = "a" * 32, "b" * 32
    monkeypatch.setattr(twitcasting_preroll, "CYCLE", (first,))

    def fake_run(_budget, args):
        command = " ".join(str(part) for part in args)
        if "framehash" in command:
            return subprocess.CompletedProcess(args, 0, f"#\n0, {first}\n1, {second}\n".encode(), b"")
        if "ffprobe" in command:
            payload = {"frames": [
                {"best_effort_timestamp_time": "0.000", "key_frame": 1},
                {"best_effort_timestamp_time": "0.400", "key_frame": 1},
            ]}
            return subprocess.CompletedProcess(args, 0, json.dumps(payload).encode(), b"")
        return subprocess.CompletedProcess(args, 0, b"", b"max_volume: -inf dB\n")

    monkeypatch.setattr(twitcasting_preroll.FinalizationBudget, "run", fake_run)
    tools = SimpleNamespace(ffmpeg="ffmpeg", ffprobe="ffprobe")
    trim = twitcasting_preroll.analyse_head(tools, tmp_path / "prefix.mp4", time.monotonic() + 15)
    assert trim == pytest.approx(0.4)


def test_stopped_dedicated_target_reports_stopped_and_stale_restart(tmp_path):
    root = tmp_path / "dedicated"
    prepare_dedicated(Path.cwd(), root, 18991)
    target = Target.resolve(root)
    body, endpoint = status(target)
    assert body["state"] == "stopped" and body["recording_count"] == 0 and endpoint is None

    target.run_lock.write_bytes(b"x")
    target.endpoint.write_text(json_bytes({
        "project_root": str(target.root), "instance_id": "owned-1",
    }).decode(), encoding="utf-8")
    body, _endpoint = status(target)
    assert body["restart_allowed"] is True

    target.stop_intent_file.write_text(json_bytes({
        "project_root": str(target.root), "instance_id": "owned-1",
    }).decode(), encoding="utf-8")
    body, _endpoint = status(target)
    assert body["restart_allowed"] is False

    target.restore_marker.write_text("{}", encoding="utf-8")
    target.maint_request_file.write_text(json_bytes({
        "project_root": str(target.root), "kind": "restore",
    }).decode(), encoding="utf-8")
    body, _endpoint = status(target)
    assert body["maintenance_pending"] is True and body["maintenance_kind"] == "restore"


def test_subtitle_recovery_requeues_pending_work_and_releases_environment_blocks(tmp_path):
    engine = _engine(tmp_path)
    try:
        started = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
        with engine.begin() as connection:
            broadcast_id = connection.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="7", account="caster", title="",
            )).inserted_primary_key[0]
            connection.execute(sessions.insert().values(
                id="p" * 32, broadcast_id=broadcast_id, started_at=started, ended_at=started,
                recording_state="valid", comment_state="complete",
            ))
            connection.execute(segments.insert().values(
                id="seg-pending", session_id="p" * 32, state="valid", segment_no=1,
                temporary_path=str(tmp_path / "pending.part"), srt_state="pending",
                speech_state="blocked", speech_error="モデル未取得", ass_state="pending",
            ))
        pipeline = SubtitlePipeline(engine, _settings(), None, None)
        assert pipeline.recover_pending() >= 1
        assert pipeline.release_environment_blocked() == 1
        with engine.connect() as connection:
            state = connection.execute(
                segments.select().where(segments.c.id == "seg-pending")
            ).one().speech_state
        assert state == "pending"
    finally:
        engine.dispose()


def test_subtitle_start_recovers_interrupted_extended_ass_before_releasing_blocks(tmp_path):
    """EA-R11: 前回中断した拡張ASSを回収してから環境起因 blocked を解除する。"""
    engine = _engine(tmp_path)
    try:
        started = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
        with engine.begin() as connection:
            broadcast_id = connection.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="8", account="caster", title="",
            )).inserted_primary_key[0]
            connection.execute(sessions.insert().values(
                id="q" * 32, broadcast_id=broadcast_id, started_at=started, ended_at=started,
                recording_state="valid", comment_state="complete",
            ))
            connection.execute(segments.insert().values(
                id="seg-interrupted", session_id="q" * 32, state="valid", segment_no=1,
                temporary_path=str(tmp_path / "interrupted.part"), srt_state="complete",
                speech_state="blocked", speech_error="モデル large-v3 が未取得です",
                ass_state="running",
                ass_attempt_kind="extended",
            ))
        pipeline = SubtitlePipeline(engine, _settings(), None, None)
        pipeline._worker = lambda: None
        pipeline.start()
        pipeline.stop(timeout=1)
        with engine.connect() as connection:
            row = connection.execute(segments.select().where(segments.c.id == "seg-interrupted")).one()
        assert row.ass_state == "failed"
        assert row.speech_state == "pending"
        assert row.speech_error is None
    finally:
        engine.dispose()


def test_idle_tick_runs_recover_pending_even_while_gpu_deferral_requeues(tmp_path, monkeypatch):
    """EA-R10: GPU空き待ちの遅延再投入が続いても recover_pending は上限間隔で実行される。"""
    engine = _engine(tmp_path)
    try:
        pipeline = SubtitlePipeline(engine, _settings(), None, None)
        now = [1000.0]
        monkeypatch.setattr("live_recorder_windows.subtitles.time.monotonic", lambda: now[0])
        calls: list[float] = []
        monkeypatch.setattr(pipeline, "recover_pending", lambda include_running=True: calls.append(now[0]) or 0)
        enqueued: list[str] = []
        monkeypatch.setattr(pipeline, "_enqueue", lambda kind, seg_id: enqueued.append(seg_id) or True)

        # 起動直後の回収済み扱い。以降、毎回 GPU 遅延が期限切れで再投入される状況を 12秒分（2秒間隔）再現する。
        pipeline._last_recover_at = now[0]
        for _ in range(6):
            now[0] += 2.0
            pipeline._deferred_extended_ass["seg-x"] = now[0] - 0.1
            pipeline._on_queue_idle()
        assert enqueued == ["seg-x"] * 6
        # 回収から5秒以上経過した tick（1006 と 1012）で実行され、それ以外は遅延再投入だけで済ませる。
        assert calls == [1006.0, 1012.0]
    finally:
        engine.dispose()

def test_tiktok_stream_id_and_probe_stop_before_http(tmp_path):
    nested = json.dumps({"common": {"stream_id": "live-77"}})
    assert tiktok._extract_stream_id({"streamData": {"pull_data": {"stream_data": nested}}}) == "live-77"
    assert tiktok._extract_stream_id({"streamData": {"pull_data": {"stream_data": "{"}}}) is None
    assert tiktok._parse_tiktok_timestamp(10**20) is None

    rejected = tiktok.TikTokCommentBuffer("stream-a", "room-a")
    rejected.rejected = True
    assert rejected.push(Comment("c", "本文", "a", datetime.now(UTC))) == []
    assert rejected.dropped == 1

    settings = _settings()
    settings["monitoring"]["tiktok_min_gap_seconds"] = 0
    budget = Budget(tmp_path / "tiktok-budget.sqlite3")
    stop = threading.Event()
    stop.set()

    def handler(_request):
        raise AssertionError("停止済みの確認がHTTPへ進みました")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ExternalHeld, match="停止要求により中止"):
        tiktok.probe_room(http, budget, "alice", settings, expires=time.time() + 60, stop=stop)
    with pytest.raises(ExternalHeld, match="停止要求により中止"):
        tiktok.probe_room(http, budget, "alice", settings, expires=time.time() + 60, cancel=stop)

    def forbidden(_request):
        return httpx.Response(403, headers={"Content-Type": "application/json"})

    http = httpx.Client(transport=httpx.MockTransport(forbidden))
    http.cookies.set("session", "stale")
    probe = tiktok.probe_room(http, Budget(tmp_path / "tiktok-403.sqlite3"), "alice", settings, expires=time.time() + 60)
    assert probe.state == "UNKNOWN" and probe.http_status == 403 and len(http.cookies) == 0

    initial = Broadcast("twitcasting", "other", "1", "")
    with pytest.raises(ExternalHeld, match="配信者が一致しません"):
        tiktok.record_tiktok_live(
            SimpleNamespace(control=tmp_path), settings, None, tmp_path, "alice", threading.Event(),
            "i" * 32, "instant", None, 5, initial_broadcast=initial,
        )


def test_tiktok_late_stall_response_cannot_change_another_attempt(tmp_path):
    settings = _settings()
    settings["monitoring"]["tiktok_min_gap_seconds"] = 0
    stop, cancel = threading.Event(), threading.Event()
    initial = Broadcast("tiktok", "alice", "s1", "title", room_id="r1", id_kind="stream")

    def delayed(_http, *_args, **kwargs):
        assert kwargs["cancel"] is cancel
        cancel.set()
        return tiktok.TikTokProbe("RESTRICTED", reason="age_restricted")

    def run(*_args, **kwargs):
        assert kwargs["recheck_progress"](cancel) is None
        assert cancel.is_set() and not stop.is_set()
        return "session", None

    with patch.object(tiktok, "probe_room", side_effect=delayed), patch("live_recorder_windows.capture.run_capture", side_effect=run):
        tiktok.record_tiktok_live(
            SimpleNamespace(control=tmp_path), settings, None, tmp_path, "alice", stop,
            "i" * 32, "instant", None, 30, initial_broadcast=initial,
        )


def test_confirmed_broadcast_end_is_info_and_anomaly_stays_warning(tmp_path, caplog):
    assert recheck_stop_log_level("OFFLINE") == logging.INFO
    assert recheck_stop_log_level("RESTRICTED") == logging.WARNING
    assert recheck_stop_log_level("LIVE") == logging.WARNING

    settings = _settings()
    settings["monitoring"]["tiktok_min_gap_seconds"] = 0
    initial = Broadcast("tiktok", "alice", "stream-1", "title", room_id="room-1", id_kind="stream")
    probes = [
        tiktok.TikTokProbe("OFFLINE", reason="status_4_ended"),
        tiktok.TikTokProbe("OFFLINE", reason="no_active_room"),
        tiktok.TikTokProbe("RESTRICTED", reason="age_restricted"),
        tiktok.TikTokProbe("LIVE", stream_id="stream-2", room_id="room-1"),
        RuntimeError("room api down"),
    ]

    def _run(*_args, **kwargs):
        recheck = kwargs["recheck_live"]
        assert recheck() is False
        assert recheck() is False
        assert recheck() is False
        assert recheck() is False
        assert recheck() is None
        return "session", None

    with (
        patch.object(tiktok, "probe_room", side_effect=probes),
        patch("live_recorder_windows.capture.run_capture", side_effect=_run),
        caplog.at_level(logging.INFO, logger="live_recorder_windows"),
        httpx.Client() as http,
    ):
        tiktok.record_tiktok_live(
            SimpleNamespace(control=tmp_path), settings, None, tmp_path, "alice", threading.Event(),
            "i" * 32, "instant", None, 30, http_client=http, initial_broadcast=initial,
        )
    stopped = [record for record in caplog.records if "recheck_live stopped" in record.message]
    failed = [record for record in caplog.records if "recheck_live failed" in record.message]
    assert [record.levelno for record in stopped] == [logging.INFO, logging.INFO, logging.WARNING, logging.WARNING]
    assert "status_4_ended" in stopped[0].message and "no_active_room" in stopped[1].message
    assert "age_restricted" in stopped[2].message and "mismatch" in stopped[3].message
    assert len(failed) == 1 and failed[0].levelno == logging.WARNING
    assert all("session=" + "i" * 32 in r.message for r in stopped + failed)

    class UserOfflineError(Exception):
        pass

    def ended_client(_account, _web):
        raise UserOfflineError("ended")

    def failed_client(_account, _web):
        raise RuntimeError("connect failed")

    comment_settings = _settings()
    comment_settings["recording"]["reconnect_max_attempts"] = 0
    comment_settings["comments"]["tiktok"]["retry_initial_delay_seconds"] = 0
    comment_settings["comments"]["tiktok"]["retry_max_delay_seconds"] = 0
    broadcast = Broadcast("tiktok", "alice", "live-1", "", room_id="1")

    def _collect(factory, name):
        caplog.clear()
        return tiktok.collect_tiktok_comments(
            broadcast, lambda _items: None, time.monotonic() + 5, threading.Event(),
            budget=Budget(tmp_path / f"{name}.sqlite3"), expires=time.time() + 60,
            api_key=None, settings=comment_settings, client_factory=factory,
        )

    with caplog.at_level(logging.INFO, logger="live_recorder_windows"):
        _collect(ended_client, "euler-end")
        ended = [record for record in caplog.records if "comment attempt failed" in record.message]
        assert len(ended) == 1 and ended[0].levelno == logging.INFO and "UserOfflineError" in ended[0].message
        caplog.clear()
        _collect(failed_client, "euler-fail")
        broken = [record for record in caplog.records if "comment attempt failed" in record.message]
        assert len(broken) == 1 and broken[0].levelno == logging.WARNING and "RuntimeError" in broken[0].message


def test_twitcasting_comment_and_anonymous_number_contracts():
    with pytest.raises(ValueError, match="コメントIDまたは本文が不正"):
        twitcasting.parse_comment({"id": "x", "message": "本文"})
    comment = twitcasting.parse_comment({
        "id": "15", "message": "こんにちは", "created": 1_700_000_000,
        "from_user": {"name": "匿名コメント", "screen_id": "a:123"},
    })
    assert comment.is_anonymous is True and comment.author_name is None and comment.posted_at is not None
    assert twitcasting.parse_ws_anonymous_number("not-a-dict", "15") is None
    assert twitcasting.parse_ws_anonymous_number({
        "movie_id": "15", "id": "99", "isAnonymous": True, "author": {"name": "匿名コメント#3"},
    }, "15") == ("99", 3)
    assert twitcasting.parse_ws_anonymous_number({
        "movie_id": "15", "id": "99", "isAnonymous": True, "author": {"name": "名前"},
    }, "15") is None
    movie = {
        "id": "15", "is_live": True, "is_protected": False, "is_membership": False,
        "is_premier": False, "title": "本編", "created": 1_700_000_000,
    }
    state, broadcast, reason = twitcasting.probe_current_live_response("caster", 200, {"movie": movie})
    assert state == "LIVE" and broadcast.external_id == "15" and reason == "live"
    restricted = dict(movie, is_protected=True)
    assert twitcasting.probe_current_live_response("caster", 200, {"movie": restricted})[0] == "RESTRICTED"
    with pytest.raises(ExternalHeld, match="配信情報の形式が不明"):
        twitcasting.parse_current_live("caster", {})
    with pytest.raises(ExternalHeld, match="Movie IDが不明"):
        twitcasting.parse_current_live("caster", {"movie": {**movie, "id": "abc"}})
    naive = twitcasting.comment_collection_floor("auto", datetime.now(UTC), "2026-01-01T00:00:00")
    assert naive.tzinfo is not None
    assert twitcasting._posted_before_start(None, datetime.now(UTC)) is False
    assert twitcasting.parse_ws_anonymous_number({
        "movie_id": "15", "id": "x", "isAnonymous": True, "author": {"name": "匿名コメント#1"},
    }, "15") is None
    assert twitcasting.parse_ws_anonymous_number({
        "movie_id": "15", "id": "9", "isAnonymous": True, "author": {"name": 1},
    }, "15") is None
    assert twitcasting.probe_current_live_response("caster", 429, {})[0] == "UNKNOWN"
    assert twitcasting.probe_current_live_response("caster", 500, {})[0] == "ERROR"
    assert twitcasting.probe_current_live_response("caster", 404, None)[0] == "UNKNOWN"
    assert twitcasting.probe_current_live_response("caster", 200, {})[2] == "missing_movie"
    unknown_protection = dict(movie, is_protected="yes")
    assert twitcasting.probe_current_live_response("caster", 200, {"movie": unknown_protection})[0] == "UNKNOWN"


def test_capture_capacity_and_broadcast_update_follow_the_identity_rules(tmp_path):
    engine = _engine(tmp_path)
    try:
        settings = _settings()
        settings["storage"]["min_free_gib"] = 0
        check_capacity(engine, settings, tmp_path, 0)

        with engine.begin() as connection:
            created = ensure_broadcast(connection, Broadcast(
                "tiktok", "alice", "live-new", "題", room_id=None, streamer_id=None,
            ))
            updated = ensure_broadcast(connection, Broadcast(
                "tiktok", "alice", "live-new", "題", room_id="room-new",
            ))
            assert updated.id == created.id
            stored = connection.execute(broadcasts.select().where(broadcasts.c.id == created.id)).one()
            assert stored.room_id == "room-new" and stored.external_id == "stream:live-new"
    finally:
        engine.dispose()

    outer, local = threading.Event(), threading.Event()
    linked = _LinkedStop(outer, local)

    def release():
        time.sleep(0.05)
        local.set()

    threading.Thread(target=release).start()
    assert linked.wait(None) is True


def test_capture_identity_keeps_unknown_tiktok_ids_and_reserves_directory_names(tmp_path):
    assert tiktok_identity(None, "room-9") == (None, "room-9")
    observed = Broadcast("tiktok", "alice", "live-1", "")
    assert same_known_live("tiktok", None, None, observed) is True
    assert same_known_live("tiktok", "stream:", None, observed) is True
    outer = threading.Event()
    outer.end_reason = "already"
    linked = _LinkedStop(outer, threading.Event())
    linked.set()
    assert linked.is_set() is True
    linked.stop_session("restricted")
    assert outer.end_reason == "already"
    engine = _engine(tmp_path)
    try:
        assert safe_streamer_dir(engine, "hello").startswith("hello")
        suffixed = safe_streamer_dir(engine, "hello.")
        assert suffixed.startswith("hello_") and suffixed != "hello"
        with engine.begin() as connection:
            streamer_id = connection.execute(streamers.insert().values(
                platform="tiktok", normalized_id="bob", display_name="bob", search_key="bob",
                created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00",
            )).inserted_primary_key[0]
            created = ensure_broadcast(connection, Broadcast("tiktok", "bob", "live-b", ""))
            updated = ensure_broadcast(connection, Broadcast(
                "tiktok", "bob", "live-b", "", streamer_id=streamer_id,
            ))
            assert updated.id == created.id
            stored = connection.execute(broadcasts.select().where(broadcasts.c.id == created.id)).one()
            assert stored.streamer_id == streamer_id
    finally:
        engine.dispose()


def test_media_classifies_streamlink_failures_and_refuses_remote_fixtures(tmp_path):
    assert _summarize_stderr(b"Unable to open URL") == "streamlink_open_failed"
    assert _summarize_stderr(b"503 Server Error for url") == "503 Server Error"
    assert media_write_delta_ms("not-a-time", "also-bad", 1000) is None
    with pytest.raises(ValueError, match="ローカル試験入力は専用loopback HLSに限定"):
        capture_stream(
            "http://example.invalid/live.m3u8", "best", tmp_path / "out.ts",
            {"startup_timeout_seconds": 1, "stall_timeout_seconds": 1},
            time.monotonic() + 1, threading.Event(), None, lambda _size: None,
        )


def test_runtime_ownership_directories_and_stop_requests(tmp_path):
    root = tmp_path / "runtime-root"
    prepare_dedicated(Path.cwd(), root, 18993)
    target = Target.resolve(root)
    target.owner_file.write_text("{}", encoding="utf-8")
    assert status(target)[0]["state"] == "conflict"
    target.owner_file.write_text(
        json_bytes({"project_root": str(target.root)}).decode(), encoding="utf-8",
    )

    bare = Target(tmp_path / "bare", tmp_path / "bare" / "config.toml", tmp_path / "bare-control", False)
    (tmp_path / "bare").mkdir()
    assert status(bare)[0]["state"] == "stopped"

    settings = _settings()
    outside = tmp_path / "outside-data"
    other = tmp_path / "outside-state"
    outside.mkdir()
    other.mkdir()
    settings["paths"]["data_dir"] = str(outside)
    settings["paths"]["state_dir"] = str(other)
    with pytest.raises(ValueError, match="専用プロジェクトルート内に限定"):
        target.directories(settings)
    plain = Target(tmp_path / "proj", tmp_path / "proj" / "config.toml", tmp_path / "proj" / "control", False)
    settings["paths"]["data_dir"] = str(tmp_path / "proj" / "data")
    with pytest.raises(ValueError, match="管理領域とプロジェクトが重複"):
        plain.directories(settings)
    assert target.media_ready(settings, Path("relative-recording")) is False

    target.maint_request_file.write_text("[]", encoding="utf-8")
    assert _read_maint_kind(target) is None
    target.maint_request_file.unlink()
    assert stop(target)["state"] == "stopped"
    assert effective_config(target)["state"] == "stopped"
    assert _differences({"server": {"web_port": 1}, "name": "a"}, {"server": {"web_port": 2}, "name": "a"}) == [
        "server.web_port",
    ]

    held = bound_socket(0)
    try:
        with pytest.raises(OSError):
            bound_socket(held.getsockname()[1])
    finally:
        held.close()

    file_root = tmp_path / "legacy-file"
    file_root.mkdir()
    (file_root / "live-recorder-windows-shared").write_bytes(b"x")
    with pytest.raises(ValueError, match="旧い共有領域の実体"):
        integrate_shared_control(file_root)
    blocked = tmp_path / "legacy-blocked"
    shared = blocked / "live-recorder-windows-shared"
    shared.mkdir(parents=True)
    (shared / "kept.txt").write_text("kept", encoding="utf-8")
    blocked_control = blocked / "live-recorder-windows" / "control"
    blocked_control.parent.mkdir(parents=True)
    blocked_control.write_text("not-a-directory", encoding="utf-8")
    with pytest.raises(ValueError, match="統合先の実体"):
        integrate_shared_control(blocked)
    movable = tmp_path / "legacy-move"
    legacy = movable / "live-recorder-windows-shared"
    legacy.mkdir(parents=True)
    (legacy / "moved.txt").write_text("moved", encoding="utf-8")
    destination = movable / "live-recorder-windows" / "control"
    destination.mkdir(parents=True)
    assert integrate_shared_control(movable) == destination.resolve()
    assert (destination / "moved.txt").read_text(encoding="utf-8") == "moved"
    adopt = tmp_path / "adopt"
    adopt_legacy = adopt / "live-recorder-windows-shared"
    adopt_legacy.mkdir(parents=True)
    (adopt_legacy / "a.txt").write_text("a", encoding="utf-8")
    adopt_control = adopt / "live-recorder-windows" / "control"
    adopt_control.mkdir(parents=True)
    (adopt_control / "b.txt").write_text("b", encoding="utf-8")
    _adopt_legacy_after_stop(Target(tmp_path / "adopt-proj", tmp_path / "no.toml", adopt_legacy, False))

    target.run_lock.write_bytes(b"x")
    target.endpoint.write_text("[]", encoding="utf-8")
    assert status(target)[0]["restart_allowed"] is False
    assert _read_owned_busy_endpoint(target) is None

    def while_locked(check):
        target.run_lock.unlink(missing_ok=True)
        target.run_lock.write_bytes(b"x")
        started, release = threading.Event(), threading.Event()

        def hold():
            with exclusive(target.run_lock):
                started.set()
                release.wait()

        worker = threading.Thread(target=hold)
        worker.start()
        assert started.wait(2)
        try:
            check()
        finally:
            release.set()
            worker.join(3)

    def expect_conflict():
        target.endpoint.write_text(json_bytes({
            "project_root": str(tmp_path), "instance_id": "owned-1",
        }).decode(), encoding="utf-8")
        assert status(target)[0]["state"] == "conflict"

    def expect_starting():
        target.endpoint.write_text(json_bytes({
            "project_root": str(target.root), "instance_id": "owned-1",
            "started_at": datetime.now(UTC).replace(tzinfo=None).isoformat(),
        }).decode(), encoding="utf-8")
        assert status(target)[0]["state"] == "starting"

    def expect_busy_endpoint():
        assert _read_owned_busy_endpoint(target)["instance_id"] == "owned-1"

    def expect_stop_refused():
        with pytest.raises(ValueError, match="停止対象を確認できません"):
            request_session_stop(target, "owned-1")

    while_locked(expect_conflict)
    while_locked(expect_starting)
    while_locked(expect_busy_endpoint)
    while_locked(expect_stop_refused)


def test_subtitle_pipeline_records_failures_and_refuses_a_broken_replace(tmp_path):
    clipped = render_speech_srt([{"start_ms": 500, "end_ms": 2_000, "text": "切る"}], 500)
    assert clipped == b""
    engine = _engine(tmp_path)
    try:
        started = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
        with engine.begin() as connection:
            broadcast_id = connection.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="9", account="caster", title="",
            )).inserted_primary_key[0]
            connection.execute(sessions.insert().values(
                id="q" * 32, broadcast_id=broadcast_id, started_at=started, ended_at=started,
                recording_state="valid", comment_state="complete",
            ))
            connection.execute(segments.insert().values(
                id="seg-running", session_id="q" * 32, state="valid", segment_no=1,
                temporary_path=str(tmp_path / "running.part"), speech_state="running",
            ))
            connection.execute(segments.insert().values(
                id="seg-disk", session_id="q" * 32, state="valid", segment_no=2,
                temporary_path=str(tmp_path / "disk.part"), speech_state="blocked", speech_error="disk full",
            ))
        pipeline = SubtitlePipeline(engine, _settings(), None, None)
        pipeline._fail_running("unknown", "seg-running", RuntimeError("無視"))
        pipeline._fail_running("speech", "seg-running", RuntimeError("推論失敗"))
        with engine.connect() as connection:
            row = connection.execute(segments.select().where(segments.c.id == "seg-running")).one()
        assert row.speech_state == "failed" and "推論失敗" in row.speech_error
        assert pipeline.release_environment_blocked() == 0
        assert pipeline.enqueue_session("q" * 32) == 2
        assert pipeline._enqueue("speech", "seg-running") is False
        finished = threading.Thread(target=lambda: None)
        finished.start()
        finished.join()
        pipeline._thread = finished
        pipeline.stop(0)
    finally:
        engine.dispose()

    target = tmp_path / "speech.srt"
    target.write_bytes(b"previous")
    identity = file_identity(target)
    with patch("live_recorder_windows.subtitles.replace_owned", side_effect=RuntimeError("置換失敗")):
        with pytest.raises(RuntimeError, match="置換失敗"):
            _publish_or_replace(target, b"next", existing_path=str(target), existing_id=identity)
    assert target.read_bytes() == b"previous"
    assert not list(tmp_path.glob(".speech*.part"))


def test_tiktok_comment_collection_stops_on_restriction_and_budget(tmp_path):
    class AgeRestrictedError(Exception):
        def __init__(self, message, response=None):
            super().__init__(message)
            self.response = response

    assert tiktok.explicit_age_restriction(AgeRestrictedError("x", {"prompts": "Request Params Error"})) is False
    assert tiktok.explicit_age_restriction(AgeRestrictedError("x", {"age_restricted": True})) is True
    assert tiktok._extract_stream_id({"streamId": "live-1"}) == "live-1"
    assert tiktok._extract_stream_id({"streamData": "nope"}) is None
    assert tiktok._extract_stream_id({"streamData": {"pull_data": "nope"}}) is None
    assert tiktok._extract_stream_id({"streamData": {"pull_data": {"stream_data": "plain"}}}) is None
    held = tiktok.TikTokCommentBuffer("stream-a", "room-a")
    held.push(Comment("c1", "本文", "alice", datetime.now(UTC)))
    assert held.verify("other-stream", "room-a") is False
    assert held.rejected is True and held.dropped == 1
    tiktok._LAST_ROOM_REQUEST_AT = time.monotonic() - 0.02
    try:
        tiktok._wait_room_gap(0.05, stop=None)
    finally:
        tiktok._LAST_ROOM_REQUEST_AT = 0

    settings = _settings()
    settings["recording"]["reconnect_max_attempts"] = 0
    settings["comments"]["tiktok"]["retry_initial_delay_seconds"] = 0
    settings["comments"]["tiktok"]["retry_max_delay_seconds"] = 0
    broadcast = Broadcast("tiktok", "alice", "live-1", "", room_id="1")
    engine = _engine(tmp_path)
    try:
        with engine.begin() as connection:
            broadcast_id = connection.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:live-1", account="alice", title="",
            )).inserted_primary_key[0]
            connection.execute(sessions.insert().values(
                id="t" * 32, broadcast_id=broadcast_id, started_at="2026-01-01T00:00:00+00:00",
                recording_state="valid", comment_state="pending",
            ))

        def fail(_account, _web_kwargs):
            raise RuntimeError("connect failed")

        expired = tiktok.collect_tiktok_comments(
            broadcast, lambda _items: None, time.monotonic() + 5, threading.Event(),
            budget=Budget(tmp_path / "euler-expired.sqlite3"), expires=time.time() - 1,
            api_key=None, settings=settings, client_factory=fail,
        )
        assert "許可期限" in expired["reason"]

        failed = tiktok.collect_tiktok_comments(
            broadcast, lambda _items: None, time.monotonic() + 5, threading.Event(),
            budget=Budget(tmp_path / "euler-fail.sqlite3"), expires=time.time() + 60,
            api_key=None, settings=settings, client_factory=fail,
            engine=engine, session_id="t" * 32, mode="instant", broadcast_id=broadcast_id,
        )
        assert failed["state"] == "failed" and "connect failed" in failed["reason"]
        denied = tiktok.collect_tiktok_comments(
            broadcast, lambda _items: None, time.monotonic() + 5, threading.Event(),
            budget=Budget(tmp_path / "euler-denied.sqlite3"), expires=time.time() + 60,
            api_key=None, settings=settings, client_factory=fail,
            engine=engine, session_id="t" * 32, mode="instant", broadcast_id=broadcast_id,
        )
        assert denied["reason"] == "retry_exhausted"

        def restricted(_account, _web_kwargs):
            raise AgeRestrictedError("viewer age is restricted")

        stop = threading.Event()
        restricted_stats = tiktok.collect_tiktok_comments(
            broadcast, lambda _items: None, time.monotonic() + 5, stop,
            budget=Budget(tmp_path / "euler-restricted.sqlite3"), expires=time.time() + 60,
            api_key=None, settings=settings, client_factory=restricted,
        )
        assert stop.is_set() and restricted_stats["reason"] == "viewer age is restricted"
    finally:
        engine.dispose()
