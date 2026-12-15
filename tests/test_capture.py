import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa

from live_recorder_windows import twitcasting_preroll
from live_recorder_windows.capture import (
    Broadcast,
    Comment,
    ensure_broadcast,
    recover_publishing_segments,
    recover_recording_parts,
    run_capture,
)
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import (
    broadcasts,
    collection_gaps,
    comments,
    open_database,
    retry_budgets,
    segments,
    sessions,
)
from live_recorder_windows.files import file_identity, publish_new, replace_owned
from live_recorder_windows.media import FinalizationBudget, MediaInterrupted, MediaTools
from live_recorder_windows.media_ops import reconcile_subtitle_replacements, reserve_subtitle_replacement


@pytest.mark.parametrize("failure", ["timeout", "exit", "short_output"])
def test_media_tool_discovery_reports_unavailable_version(tmp_path, monkeypatch, failure):
    for name in ("ffmpeg.exe", "ffprobe.exe"):
        (tmp_path / name).touch()

    def version(command, **_):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 5)
        if failure == "exit":
            raise subprocess.CalledProcessError(1, command)
        return "unavailable"

    monkeypatch.setattr(subprocess, "check_output", version)
    with pytest.raises(ValueError, match="バージョンと機能を確認できません"):
        MediaTools.resolve(str(tmp_path))


@pytest.mark.parametrize("phase", ["candidate", "published", "foreign_destination"])
def test_recover_video_publication_checks_generation(tmp_path, phase):
    _, settings = read_toml(Path("config.toml"))
    tools = MediaTools.resolve()
    raw = tmp_path / ".seg.recording.part"
    candidate = tmp_path / ".seg.remux.part"
    destination = tmp_path / "clip_s001.mp4"
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=25", "-t", "1",
        "-c:v", "libx264", "-f", "mp4", str(candidate),
    ], check=True, timeout=15)
    raw.write_bytes(b"raw")
    volume, file_id = file_identity(candidate)
    raw_volume, raw_id = file_identity(raw)
    if phase == "published":
        publish_new(candidate, destination, expected_id=(volume, file_id))
    elif phase == "foreign_destination":
        destination.write_bytes(b"unmanaged")
    engine = open_database(tmp_path / "media.sqlite3", 5000)
    try:
        now = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            bid = conn.execute(broadcasts.insert().values(platform="fixture", external_id="x", account="loopback")).inserted_primary_key[0]
            conn.execute(sessions.insert().values(id="s", broadcast_id=bid, started_at=now, ended_at=now,
                                                recording_state="held", comment_state="complete", naming_directory=str(tmp_path)))
            conn.execute(segments.insert().values(
                id="seg", session_id="s", state="publishing", path=str(destination), temporary_path=str(raw),
                candidate_path=str(candidate), volume_id=str(volume), file_id=str(file_id), duration_ms=1000,
                raw_volume_id=str(raw_volume), raw_file_id=str(raw_id),
            ))
        recover_publishing_segments(engine, settings)
        with engine.connect() as conn:
            part = conn.execute(segments.select()).one()
        assert bool(part.video_saved_at) == (phase == "candidate")
        if phase == "foreign_destination":
            assert part.state == "publishing" and candidate.is_file()
            assert destination.read_bytes() == b"unmanaged" and raw.exists()
        else:
            assert part.state == "valid" and file_identity(destination) == (volume, file_id)
            assert not raw.exists() and not candidate.exists()
    finally:
        engine.dispose()


def test_uncommitted_subtitle_replacement_restores_last_good_generation(tmp_path):
    video = tmp_path / "clip.mp4"
    target = tmp_path / "clip_comment.srt"
    candidate = tmp_path / ".subtitle.part"
    target.write_bytes(b"last good")
    candidate.write_bytes(b"uncommitted")
    old, new = file_identity(target), file_identity(candidate)
    engine = open_database(tmp_path / "media.sqlite3", 5000)
    try:
        with engine.begin() as conn:
            bid = conn.execute(broadcasts.insert().values(platform="fixture", external_id="x", account="loopback")).inserted_primary_key[0]
            conn.execute(sessions.insert().values(
                id="s", broadcast_id=bid, started_at=datetime.now(UTC).isoformat(), recording_state="valid", comment_state="complete",
            ))
            conn.execute(segments.insert().values(
                id="seg", session_id="s", state="valid", path=str(video), temporary_path=str(tmp_path / ".raw.part"),
                srt_path=str(target), srt_volume_id=str(old[0]), srt_file_id=str(old[1]),
            ))
        parked = reserve_subtitle_replacement(engine, "seg", "srt", target, candidate, old, new)
        replace_owned(candidate, target, old, parked_path=parked, source_id=new)
        assert target.read_bytes() == b"uncommitted" and parked.read_bytes() == b"last good"
        assert reconcile_subtitle_replacements(engine)
        assert file_identity(target) == old and target.read_bytes() == b"last good"
        assert not parked.exists() and not candidate.exists()
    finally:
        engine.dispose()


@pytest.mark.parametrize("reconnect", [False, True])
def test_streamlink_loopback_to_mp4_without_subtitle_export(tmp_path, local_file_server, caplog, reconnect):
    caplog.set_level("INFO", logger="live_recorder_windows")
    tools = MediaTools.resolve()
    files = tmp_path / "hls"
    files.mkdir()
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=25", "-t", "2",
        "-c:v", "libx264", "-f", "hls", "-hls_time", "1", "-hls_list_size", "0",
        str(files / "index.m3u8"),
    ], check=True, timeout=15)
    server = local_file_server(files)
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    _, settings = read_toml(Path("config.toml"))
    engine = open_database(tmp_path / "test.sqlite3", settings["database"]["busy_timeout_ms"])

    stop_event = threading.Event()
    probes = []
    settings["recording"]["streamlink"]["retry_initial_delay_seconds"] = 0.01

    def recheck():
        with engine.connect() as connection:
            valid = connection.scalars(sa.select(segments.c.segment_no).where(segments.c.state == "valid")).all()
        probes.append((stop_event.recording_phase, sorted(valid)))
        return len(probes) == 1

    def collect(save, deadline, stop):
        while time.monotonic() < deadline and not stop.is_set():
            if any(path.stat().st_size for path in recordings.rglob("*.recording.part")):
                time.sleep(0.25)
                event = Comment("1", "ローカルのコメント", "チェック", datetime.now(UTC))
                save([event, event])
                return "complete"
            stop.wait(0.10)
        return "failed"

    try:
        session_id, destination = run_capture(
            engine, settings, recordings, Broadcast("fixture", "loopback", "1", "短時間"),
            f"hls://http://127.0.0.1:{server.port}/index.m3u8", "best", 20, collect,
            stop_event, recheck_live=recheck if reconnect else None,
        )
        assert destination is not None
        messages = [r.getMessage() for r in caplog.records if f"session={session_id}" in r.getMessage()]
        assert any("first_write=" in m and "last_write=" in m and "attempt=" in m for m in messages)
        assert any("finalize_ms=" in m for m in messages)
        assert any("codec=h264 size=160x90" in m for m in messages)
        suffix = "002" if reconnect else "001"
        assert destination.name.startswith("loopback_") and destination.name.endswith(f"_fixture_短時間_seg{suffix}.mp4")
        assert destination.suffix == ".mp4"
        assert tools.probe(destination, 5)[2] == 2000
        assert not destination.with_name(destination.stem + "_comment.srt").exists()
        with engine.connect() as connection:
            assert connection.execute(sa.select(sa.func.count()).select_from(comments)).scalar_one() == 1
            if reconnect:
                assert probes == [("checking", [1]), ("checking", [1, 2])]
                assert sum("overlap_ms=10" in m for m in messages) == 2
                assert connection.scalar(sa.select(retry_budgets.c.consumed)) == 1
                assert connection.scalar(sa.select(sa.func.count()).select_from(collection_gaps).where(
                    collection_gaps.c.reason == "recording_reconnect",
                )) == 1
            segment = connection.execute(sa.select(segments).where(segments.c.segment_no == int(suffix))).one()
            assert (segment.state, segment.duration_ms, segment.srt_state) == ("valid", 2000, "unexported")
            assert segment.video_saved_at and segment.srt_saved_at is None and segment.speech_srt_saved_at is None
            assert not segment.raw_retained
    finally:
        engine.dispose()
        server.close()


@pytest.mark.parametrize(("platform", "mode", "reason", "shutdown_seconds"), [
    ("tiktok", "instant", "manual_stop", None),
    ("twitcasting", "instant", "manual_stop", None),
    ("twitcasting", "auto", "config_disabled", None),
    ("tiktok", "auto", "broadcast_ended", None),
    ("tiktok", "instant", "shutdown", 10),
    ("tiktok", "instant", "shutdown", 0),
], ids=["tt-manual", "tc-manual", "tc-disabled", "tt-ended", "shutdown", "expired"])
def test_stop_saves_video(tmp_path, monkeypatch, platform, mode, reason, shutdown_seconds):
    tools = MediaTools.resolve()
    source = tmp_path / "source.ts"
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=25", "-t", "2",
        "-c:v", "libx264", "-f", "mpegts", str(source),
    ], check=True, timeout=15)
    _, settings = read_toml(Path("config.toml"))
    settings["comments"]["collection"]["late_receive_wait_seconds"] = 0
    recordings = tmp_path / "rec"
    recordings.mkdir()
    engine = open_database(tmp_path / "test.sqlite3", 5000)
    stop = threading.Event()

    def capture(_url, _quality, raw, *_args, on_raw_ready, **_kwargs):
        raw.write_bytes(source.read_bytes())
        on_raw_ready(file_identity(raw))
        started = time.time()
        stop.end_reason = reason
        if shutdown_seconds is not None:
            stop.shutdown_deadline = time.monotonic() + shutdown_seconds
        stop.set()
        return started, started

    monkeypatch.setattr("live_recorder_windows.capture.capture_stream", capture)
    tc_auto = platform == "twitcasting" and mode == "auto"
    broadcast = Broadcast(platform, "loop_user", "777", "朝/雑談" if tc_auto else "録画")
    url = ("https://www.tiktok.com/@loop_user/live" if platform == "tiktok"
           else "https://twitcasting.tv/loop_user/movie/777")

    def record():
        return run_capture(
            engine, settings, recordings, broadcast, url, "best", 10,
            lambda _save, _deadline, _stop: "complete", stop, mode=mode,
        )

    try:
        if tc_auto:
            # 監視で定型タイトルを登録した直後、録画側の再取得で正式タイトルが届く。
            with engine.begin() as connection:
                ensure_broadcast(connection, Broadcast(platform, "loop_user", "777", "Radio #777"))
        if shutdown_seconds == 0:
            with pytest.raises(ValueError, match="書込済み映像データがありません"):
                record()
            with engine.connect() as connection:
                pending = connection.execute(segments.select()).one()
            assert pending.state == "pending"
            assert pending.candidate_path is None
            assert Path(pending.temporary_path).read_bytes() == source.read_bytes()
            recover_recording_parts(engine, datetime.now(UTC).isoformat(), settings)
        else:
            _, destination = record()
            assert destination is not None and destination.suffix == ".mp4"
        with engine.connect() as connection:
            part = connection.execute(segments.select()).one()
            session = connection.execute(sessions.select()).one()
            if tc_auto:
                assert connection.scalar(sa.select(broadcasts.c.title)) == "朝/雑談"
                assert Path(part.path).name.endswith("_朝_雑談_seg001.mp4")
        assert (part.state, session.recording_state, session.end_reason) == ("valid", "valid", reason)
        if shutdown_seconds == 0:
            assert (part.started_at, part.last_write_at) == (pending.started_at, pending.last_write_at)
        assert tools.probe(Path(part.path), 5)[2] == 2000
    finally:
        engine.dispose()


@pytest.mark.parametrize("leftover", ["owned", "absent", "foreign"])
def test_recover_raw_after_crash_during_remux(tmp_path, leftover):
    """変換中の強制終了で残った同一世代の変換途中ファイルだけを削除して再確定する。"""
    tools = MediaTools.resolve()
    _, settings = read_toml(Path("config.toml"))
    raw = tmp_path / ".seg.recording.part"
    candidate = tmp_path / ".seg.remux.part"
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=25", "-t", "2",
        "-c:v", "libx264", "-f", "mpegts", str(raw),
    ], check=True, timeout=15)
    raw_id = file_identity(raw)
    ids = {}
    if leftover != "absent":
        candidate.write_bytes(b"partial remux output")
        if leftover == "owned":
            volume, file_id = file_identity(candidate)
            ids = {"volume_id": str(volume), "file_id": str(file_id)}
        else:
            ids = {"volume_id": "1", "file_id": "1"}
    engine = open_database(tmp_path / "media.sqlite3", 5000)
    try:
        now = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            bid = conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="x", account="loop_user",
            )).inserted_primary_key[0]
            conn.execute(sessions.insert().values(
                id="s", broadcast_id=bid, started_at=now, recording_state="recording", comment_state="complete",
                naming_directory=str(tmp_path), naming_stem="clip",
            ))
            conn.execute(segments.insert().values(
                id="seg", session_id="s", state="pending", temporary_path=str(raw), candidate_path=str(candidate),
                raw_volume_id=str(raw_id[0]), raw_file_id=str(raw_id[1]), segment_no=1, wall_started_at=now,
                **ids,
            ))
        recover_recording_parts(engine, now, settings)
        with engine.connect() as conn:
            part = conn.execute(segments.select()).one()
        if leftover == "foreign":
            assert part.state == "pending" and part.candidate_path == str(candidate)
            assert candidate.read_bytes() == b"partial remux output" and raw.exists()
        else:
            assert part.state == "valid" and Path(part.path).suffix == ".mp4"
            assert tools.probe(Path(part.path), 5)[2] == 2000
            assert file_identity(Path(part.path)) == (int(part.volume_id), int(part.file_id))
            assert not raw.exists() and not candidate.exists()
    finally:
        engine.dispose()


def test_shutdown_deadline_interrupts_running_media_child(monkeypatch):
    stop = threading.Event()
    popen = subprocess.Popen
    children = []

    def start_child(*args, **kwargs):
        process = popen(*args, **kwargs)
        children.append(process)
        stop.shutdown_deadline = time.monotonic() + 0.15
        stop.set()
        return process

    monkeypatch.setattr(subprocess, "Popen", start_child)
    budget = FinalizationBudget(time.monotonic() + 5, stop)
    with pytest.raises(MediaInterrupted, match="アプリ終了の猶予"):
        budget.run([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
    assert children[0].poll() is not None


def test_preroll_requires_known_frames_and_silence(tmp_path, monkeypatch):
    tools = MediaTools.resolve()
    clip = tmp_path / "source.mp4"
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=25",
        "-f", "lavfi", "-i", "anullsrc", "-t", "1", "-c:v", "libx264", "-c:a", "aac", str(clip),
    ], capture_output=True, check=True, timeout=10)
    assert twitcasting_preroll.analyse_head(tools, clip, time.monotonic() + 10) == 0
    hashes = subprocess.check_output([
        str(tools.ffmpeg), "-v", "error", "-i", str(clip), "-map", "0:v:0",
        "-f", "framehash", "-hash", "md5", "-",
    ], text=True, timeout=10)
    known = next(line.rsplit(",", 1)[-1].strip() for line in hashes.splitlines() if not line.startswith("#"))
    monkeypatch.setattr(twitcasting_preroll, "CYCLE", (known,))
    with pytest.raises(twitcasting_preroll.PrerollOnly):
        twitcasting_preroll.analyse_head(tools, clip, time.monotonic() + 10)
