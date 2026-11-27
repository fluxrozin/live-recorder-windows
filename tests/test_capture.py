import functools
import subprocess
import threading
import time
from datetime import UTC, datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import sqlalchemy as sa

from live_recorder_windows import twitcasting_preroll
from live_recorder_windows.capture import Broadcast, Comment, run_capture
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import comments, open_database, segments
from live_recorder_windows.media import MediaTools


class FixtureHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def test_streamlink_loopback_to_mp4_and_comment_srt(tmp_path):
    tools = MediaTools.resolve()
    files = tmp_path / "hls"
    files.mkdir()
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=25", "-t", "2",
        "-c:v", "libx264", "-f", "hls", "-hls_time", "1", "-hls_list_size", "0",
        str(files / "index.m3u8"),
    ], check=True, timeout=15)
    handler = functools.partial(FixtureHandler, directory=files)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        recordings = tmp_path / "recordings"
        recordings.mkdir()
        _, settings = read_toml(Path("config.toml"))
        settings["paths"]["existing_roots_confirmed"] = True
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
                f"hls://http://127.0.0.1:{server.server_port}/index.m3u8", "best", 8, collect,
                threading.Event(),
            )
            assert destination is not None
            assert tools.probe(destination, 5)[2] == 2000
            assert "ローカルのコメント" in destination.with_name(destination.stem + "_comment.srt").read_text(encoding="utf-8")
            with engine.connect() as connection:
                assert connection.execute(sa.select(sa.func.count()).select_from(comments)).scalar_one() == 1
                segment = connection.execute(sa.select(segments)).one()
                assert (segment.state, segment.duration_ms, segment.srt_state) == ("valid", 2000, "valid")
                assert not segment.raw_retained
        finally:
            engine.dispose()
            server.shutdown()
            thread.join(5)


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
