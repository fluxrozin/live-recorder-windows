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


@pytest.mark.parametrize("phase", ["candidate", "published", "foreign_destination", "mute_candidate", "mute_published",
                                   "changed_size", "changed_duration", "changed_format", "valid_instagram",
                                   "raw_ts", "raw_mute", "raw_identity"])
def test_recover_video_publication_checks_generation(tmp_path, phase):
    _, settings = read_toml(Path("config.toml"))
    tools = MediaTools.resolve()
    raw = tmp_path / ".seg.recording.part"
    candidate = tmp_path / ".seg.remux.part"
    destination = tmp_path / "clip_s001.mp4"
    fallback = phase.startswith("raw_")
    if fallback:
        candidate = raw
        destination = destination.with_suffix(".ts")
    instagram = phase not in {"candidate", "published", "foreign_destination"}
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=25", "-t", "1",
        *(["-f", "lavfi", "-i", "sine=440", "-t", "1", "-c:a", "aac"] if instagram and phase != "raw_mute" else []),
        "-c:v", "libx264", "-f", "mpegts" if fallback else "mp4", str(candidate),
    ], cwd=tmp_path, check=True, timeout=15)
    original = candidate.read_bytes()
    if not fallback:
        raw.write_bytes(original)
    volume, file_id = file_identity(candidate)
    raw_volume, raw_id = file_identity(raw)
    if phase in ("published", "mute_published"):
        publish_new(candidate, destination, expected_id=(volume, file_id))
    elif phase == "foreign_destination":
        destination.write_bytes(b"unmanaged")
    output = destination if phase == "mute_published" else candidate
    if phase.startswith("mute") or phase == "changed_format":
        converted = tmp_path / "converted"
        subprocess.run([str(tools.ffmpeg), "-v", "error", "-i", str(raw), "-c", "copy",
                        *(["-an", "-f", "mp4"] if phase.startswith("mute") else ["-f", "matroska"]),
                        str(converted)], cwd=tmp_path, check=True, timeout=15)
        output.write_bytes(converted.read_bytes())
        assert file_identity(output) == (volume, file_id)
    damaged = phase.startswith(("mute", "changed")) or phase in ("raw_mute", "raw_identity")
    # 音声・形式だけの不足でも拒否する。時間とサイズの不一致は別々に検査。
    duration = tools.probe(output if damaged else raw, 5)[2]
    size = output.stat().st_size if damaged else len(original)
    engine = open_database(tmp_path / "media.sqlite3", 5000)
    try:
        now = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            bid = conn.execute(broadcasts.insert().values(
                platform="instagram" if instagram else "fixture", external_id="x", account="loopback",
            )).inserted_primary_key[0]
            conn.execute(sessions.insert().values(id="s", broadcast_id=bid, started_at=now, ended_at=now,
                                                recording_state="held", comment_state="complete", naming_directory=str(tmp_path)))
            conn.execute(segments.insert().values(
                id="seg", session_id="s", state="publishing", path=str(destination), temporary_path=str(raw),
                candidate_path=str(candidate), volume_id=str(volume), file_id=str(file_id),
                duration_ms=duration + int(phase == "changed_duration"), size_bytes=size + int(phase == "changed_size"),
                raw_volume_id=str(raw_volume), raw_file_id=str(raw_id + int(phase == "raw_identity")),
            ))
        recover_publishing_segments(engine, settings)
        with engine.connect() as conn:
            part = conn.execute(segments.select()).one()
        if damaged:
            assert part.state == "publishing" and not part.video_saved_at
            assert raw.read_bytes() == original and output.exists()
            assert destination.exists() == (phase == "mute_published")
            return
        assert bool(part.video_saved_at) == (phase in ("candidate", "valid_instagram", "raw_ts"))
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
        parked = reserve_subtitle_replacement(engine, "seg", "srt", target, candidate, old, new, content=b"uncommitted")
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
    ("tiktok", "instant", "shutdown", "remux"),
    ("twitcasting", "instant", "shutdown", "probe"),
    ("instagram", "instant", "shutdown", "timeline"),
    ("instagram", "instant", "shutdown", "geometry"),
    ("instagram", "instant", "shutdown", 10),
], ids=["tt-manual", "tc-manual", "tc-disabled", "tt-ended", "shutdown", "expired", "job-remux", "job-probe",
        "job-timeline", "job-geometry", "dash-normal"])
def test_stop_saves_video(tmp_path, monkeypatch, platform, mode, reason, shutdown_seconds):
    from live_recorder_windows.media import Job

    fault = shutdown_seconds if isinstance(shutdown_seconds, str) else None
    if fault:
        shutdown_seconds = 10
        original = Job.close_capture

        def delayed(job, process, event):
            args = process.args
            if ((fault == "remux" and "-movflags" in args)
                    or (fault == "probe" and "-show_entries" in args and args[-1].endswith(".remux.part"))
                    or (fault == "geometry" and any("stream_tags=rotate" in arg for arg in args))
                    or (fault == "timeline" and any("packet=" in arg for arg in args))):
                with monkeypatch.context() as m:
                    m.setattr(job, "_members", lambda: (_ for _ in ()).throw(OSError("query")))
                    original(job, process, event)
            else:
                original(job, process, event)

        monkeypatch.setattr(Job, "close_capture", delayed)
    tools = MediaTools.resolve()
    source = tmp_path / "source.ts"
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=25", "-t", "2",
        *(["-f", "lavfi", "-i", "sine=440", "-t", "2", "-c:a", "aac"] if platform == "instagram" else []),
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
        if platform == "instagram":
            started = 1700000003.0
            _kwargs["diagnostics_out"]["dash_start"] = started - 3
        stop.end_reason = reason
        if shutdown_seconds is not None:
            stop.shutdown_deadline = time.monotonic() + shutdown_seconds
        stop.set()
        return started, started

    monkeypatch.setattr("live_recorder_windows.capture.capture_stream", capture)
    tc_auto = platform == "twitcasting" and mode == "auto"
    broadcast = Broadcast(platform, "loop_user", "777", "朝/雑談" if tc_auto else "録画")
    if platform == "instagram":
        broadcast = Broadcast(platform, "loop_user", "777", "録画", "100")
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
        if shutdown_seconds == 0 or fault:
            with pytest.raises(ValueError, match="書込済み映像データがありません"):
                record()
            with engine.connect() as connection:
                pending = connection.execute(segments.select()).one()
            if fault:
                stop.reap_child(time.monotonic() + 3)
                assert Path(pending.candidate_path).is_file()
            assert pending.state == "pending"
            if not fault:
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
        if shutdown_seconds == 0 or fault:
            assert (part.started_at, part.last_write_at) == (pending.started_at, pending.last_write_at)
        if platform == "instagram":
            from types import SimpleNamespace

            from live_recorder_windows.comment_srt import place_comments, render_srt, segment_clock_from_row

            assert tools.probe(Path(part.path), 5, require_audio=True)[2] >= 1900
            assert part.sync_method == "dash_segment_time"
            clock = segment_clock_from_row(part)
            assert clock.started_at.timestamp() == 1700000000
            rows = [SimpleNamespace(id=i, body=f"cue{i}", author="test", posted_at=datetime.fromtimestamp(
                1700000000 + i / 2, UTC).isoformat()) for i in (1, 2)]
            assert [p.start_ms for p in place_comments(rows, [clock], 300)] == [500, 1000]
            srt = render_srt(rows, clock.started_at, clock.duration_ms, 300).decode("utf-8-sig")
            assert "00:00:00,500" in srt and "00:00:01,000" in srt and srt.count("-->") == 2
        else:
            assert tools.probe(Path(part.path), 5)[2] == 2000
    finally:
        engine.dispose()


def _interrupt_recovery_job(monkeypatch, phase, engine, raw, candidate):
    from live_recorder_windows.media import Job

    attach = Job.attach
    checks = []
    original = raw.read_bytes()

    def inject(job, process):
        attach(job, process)
        args = process.args
        if checks or not {
            "job_remux": "-movflags" in args,
            "job_probe": "-show_entries" in args and args[-1] == str(candidate),
            "job_timeline": any("packet=" in arg for arg in args),
        }[phase]:
            return
        method = {"job_remux": "QueryInformationJobObject", "job_probe": "TerminateJobObject",
                  "job_timeline": "WaitForSingleObject"}[phase]
        api_call = getattr(job.api, method)
        if phase == "job_timeline":
            # 短命の検査子も作成時から待機用ハンドルを確保し、再確認まで保持させる。
            handle = job.api.OpenProcess(0x00100000, False, process.pid)
            assert handle
            monkeypatch.setattr(job, "_member_handles", lambda: [handle])

        def fail_once(*args):
            if not checks:
                checks.append(args[0])
                return 258 if phase == "job_timeline" else 0
            with engine.connect() as conn:
                part = conn.execute(segments.select()).one()
            assert part.state == "pending" and part.candidate_path == str(candidate)
            assert candidate.is_file() and raw.read_bytes() == original
            assert not list(raw.parent.glob("clip_seg001.*"))
            # 時刻解析が例外を省略扱いにした場合も、保全確認の完了を外で検出する。
            checks.append(args[0])
            return api_call(*args)

        monkeypatch.setattr(job.api, method, fail_once)

    monkeypatch.setattr(Job, "attach", inject)
    return checks


@pytest.mark.parametrize("leftover", [
    "owned", "absent", "foreign", "no_owner", "empty_raw", "foreign_raw",
    "changed_candidate", "changed_destination", "pending_destination",
    "job_remux", "job_probe", "job_timeline", "job_deadline",
    pytest.param("killed_dash", marks=pytest.mark.serial),
])
def test_recover_raw_after_crash_during_remux(tmp_path, leftover, monkeypatch):
    """変換中の強制終了で残った同一世代の変換途中ファイルだけを削除して再確定する。"""
    tools = MediaTools.resolve()
    _, settings = read_toml(Path("config.toml"))
    raw = tmp_path / ".seg.recording.part"
    candidate = tmp_path / ".seg.remux.part"
    job_fault = leftover.startswith("job_")
    instagram = job_fault or leftover in {"killed_dash", "changed_candidate", "changed_destination", "pending_destination"}
    subprocess.run([
        str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=25", "-t", "2",
        *(["-f", "lavfi", "-i", "sine=440", "-t", "2", "-c:a", "aac"] if instagram else []),
        "-c:v", "libx264", "-f", "mpegts", str(raw),
    ], check=True, timeout=15)
    raw_id = file_identity(raw)
    ids = {}
    if leftover != "absent" and not instagram:
        candidate.write_bytes(b"partial remux output")
        if leftover in ("owned", "empty_raw", "foreign_raw"):
            volume, file_id = file_identity(candidate)
            ids = {"volume_id": str(volume), "file_id": str(file_id)}
        elif leftover == "foreign":
            ids = {"volume_id": "1", "file_id": "1"}
    if leftover == "empty_raw":
        raw.write_bytes(b"")
    if leftover == "foreign_raw":
        raw.rename(tmp_path / "original.part")
        raw.write_bytes(b"foreign")
    engine = open_database(tmp_path / "media.sqlite3", 5000)
    try:
        now = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            bid = conn.execute(broadcasts.insert().values(
                platform="instagram" if instagram else "tiktok", external_id="x", account="loop_user",
            )).inserted_primary_key[0]
            conn.execute(sessions.insert().values(
                id="s", broadcast_id=bid, started_at=now, recording_state="recording", comment_state="complete",
                naming_directory=str(tmp_path), naming_stem="clip",
            ))
            conn.execute(segments.insert().values(
                id="seg", session_id="s", state="pending", temporary_path=str(raw),
                candidate_path=None if instagram else str(candidate),
                raw_volume_id=str(raw_id[0]), raw_file_id=str(raw_id[1]), segment_no=1, wall_started_at=now,
                **ids,
            ))
        if job_fault:
            with engine.begin() as conn:
                conn.execute(segments.update().values(
                    started_at=datetime.fromtimestamp(1700000000, UTC).isoformat(),
                    last_write_at=datetime.fromtimestamp(1700000005, UTC).isoformat(),
                    sync_method="dash_segment_time",
                ))
            if leftover == "job_deadline":
                from live_recorder_windows.media import Job

                attach = Job.attach
                owned = []
                original = raw.read_bytes()

                def interrupt(job, process):
                    attach(job, process)
                    if "-movflags" in process.args:
                        owned.append((job, process))
                        # 強制的に残り予算を使い切り、同一ハンドルでの再確認も失敗させる。
                        mp.setattr(job.api, "QueryInformationJobObject", lambda *_args: 0)
                        mp.setattr(job, "close_worker", lambda child, *, deadline:
                                   Job.close_worker(job, child, deadline=time.monotonic()))

                try:
                    with monkeypatch.context() as mp:
                        mp.setattr(Job, "attach", interrupt)
                        with pytest.raises(MediaInterrupted, match="終了を確認できない"):
                            recover_recording_parts(engine, now, settings)
                    assert len(owned) == 1 and owned[0][0].handle
                    with engine.connect() as conn:
                        held = conn.execute(segments.select()).one()
                    assert held.state == "pending" and held.candidate_path == str(candidate)
                    assert file_identity(candidate) == (int(held.volume_id), int(held.file_id))
                    assert raw.read_bytes() == original and not list(tmp_path.glob("clip_seg001.*"))
                finally:
                    for job, process in owned:
                        job.close_worker(process, deadline=time.monotonic() + 3)
            else:
                checks = _interrupt_recovery_job(monkeypatch, leftover, engine, raw, candidate)
        elif leftover == "killed_dash":
            child = """
import os, sys
from pathlib import Path
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import open_database
from live_recorder_windows.capture import finalize_segment_media
folder = Path(sys.argv[1])
class Interrupt:
    def remux(self, raw, candidate, *args, **kwargs):
        candidate.write_bytes(b'partial')
        os._exit(78)
finalize_segment_media(open_database(folder/'media.sqlite3', 5000), read_toml(Path('config.toml'))[1],
    'seg', folder, folder/'.seg.recording.part', folder/'.seg.remux.part', 'clip_seg001.mp4',
    1700000003, 1700000005, Interrupt(), 'instagram', sys.argv[2], dash_start=1700000000)
"""
            assert subprocess.run([sys.executable, "-B", "-c", child, str(tmp_path), now], timeout=20).returncode == 78
        elif instagram:
            from live_recorder_windows import capture

            original = raw.read_bytes()
            publish = capture.publish_media

            def change(source, destination, identity):
                publish(source, destination, identity)
                destination.write_bytes(bytes(destination.stat().st_size))
                assert file_identity(destination) == identity

            def truncate(self, raw, path, *args, **kwargs):
                path.write_bytes(b"truncated")
                return [], 0

            if leftover == "changed_candidate":
                monkeypatch.setattr(MediaTools, "analyse_timeline", truncate)
            else:
                monkeypatch.setattr(capture, "publish_media", change)
            if leftover != "pending_destination":
                with pytest.raises(ValueError if leftover == "changed_candidate" else subprocess.CalledProcessError):
                    capture.finalize_segment_media(
                        engine, settings, "seg", tmp_path, raw, candidate, "clip_seg001.mp4",
                        1700000003, 1700000005, tools, "instagram", now, dash_start=1700000000,
                    )
            else:
                recover_recording_parts(engine, now, settings)
            recover_publishing_segments(engine, settings)
            with engine.connect() as conn:
                part = conn.execute(segments.select()).one()
            assert part.state == "publishing" and not part.video_saved_at and raw.read_bytes() == original
            assert candidate.exists() == (leftover == "changed_candidate")
            return
        recover_recording_parts(engine, now, settings)
        if job_fault and leftover != "job_deadline":
            assert len(checks) >= 2 and len(set(checks)) == 1
        with engine.connect() as conn:
            part = conn.execute(segments.select()).one()
        if leftover in ("foreign", "no_owner", "empty_raw", "foreign_raw"):
            assert part.state == "pending" and part.candidate_path == str(candidate)
            assert candidate.read_bytes() == b"partial remux output" and raw.exists()
        else:
            assert part.state == "valid" and Path(part.path).suffix == ".mp4"
            if instagram:
                from types import SimpleNamespace

                from live_recorder_windows.comment_srt import place_comments, segment_clock_from_row

                clock = segment_clock_from_row(part)
                assert part.sync_method == "dash_segment_time" and clock.started_at.timestamp() == 1700000000
                assert datetime.fromisoformat(part.last_write_at).timestamp() == 1700000005
                cue = SimpleNamespace(id=1, body="cue", author="test", posted_at=datetime.fromtimestamp(
                    1700000000.5, UTC).isoformat())
                assert place_comments([cue], [clock], 300)[0].start_ms == 500
            else:
                assert tools.probe(Path(part.path), 5)[2] == 2000
            assert file_identity(Path(part.path)) == (int(part.volume_id), int(part.file_id))
            assert not raw.exists() and not candidate.exists()
    finally:
        engine.dispose()


@pytest.mark.parametrize("geometry", [False, True])
def test_shutdown_deadline_interrupts_running_media_child(monkeypatch, tmp_path, geometry):
    stop = threading.Event()
    popen = subprocess.Popen
    children = []

    def start_child(*args, **kwargs):
        if geometry:
            assert "stream_tags=rotate" in args[0][6]
            args = ([sys.executable, "-I", "-c", "import time; time.sleep(30)"],)
        process = popen(*args, **kwargs)
        children.append(process)
        stop.shutdown_deadline = time.monotonic() + 0.15
        stop.set()
        return process

    monkeypatch.setattr(subprocess, "Popen", start_child)
    budget = FinalizationBudget(time.monotonic() + 5, stop)
    with pytest.raises(MediaInterrupted, match="アプリ終了の猶予"):
        if geometry:
            MediaTools(tmp_path / "ffmpeg", tmp_path / "ffprobe", "9.1", True).probe_geometry(tmp_path / "x.mp4", budget)
        else:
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
