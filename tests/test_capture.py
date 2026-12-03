import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa

from live_recorder_windows import twitcasting_preroll
from live_recorder_windows.capture import Broadcast, Comment, recover_publishing_segments, run_capture
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions
from live_recorder_windows.files import file_identity, publish_new, replace_owned
from live_recorder_windows.media import MediaTools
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


def test_streamlink_loopback_to_mp4_and_comment_srt(tmp_path, local_file_server):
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
        _, destination = run_capture(
            engine, settings, recordings, Broadcast("fixture", "loopback", "1", "短時間"),
            f"hls://http://127.0.0.1:{server.port}/index.m3u8", "best", 8, collect,
            threading.Event(),
        )
        assert destination is not None
        assert destination.name.startswith("loopback_") and destination.name.endswith("_fixture_短時間_seg001.mp4")
        assert destination.suffix == ".mp4"
        assert tools.probe(destination, 5)[2] == 2000
        assert "ローカルのコメント" in destination.with_name(destination.stem + "_comment.srt").read_text(encoding="utf-8")
        with engine.connect() as connection:
            assert connection.execute(sa.select(sa.func.count()).select_from(comments)).scalar_one() == 1
            segment = connection.execute(sa.select(segments)).one()
            assert (segment.state, segment.duration_ms, segment.srt_state) == ("valid", 2000, "valid")
            assert not segment.raw_retained
    finally:
        engine.dispose()
        server.close()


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
