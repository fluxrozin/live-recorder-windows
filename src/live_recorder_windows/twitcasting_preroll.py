import json
import re
import subprocess
import threading
import time
from pathlib import Path

from .media import Job, MediaInterrupted

# Exact frame fingerprints of the known clip, not a heuristic for black frames.
CYCLE = tuple(json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))["frame_md5"])
HEAD_SECONDS = 20
MD5 = re.compile(r"[a-f0-9]{32}")
VOLUME = re.compile(r"max_volume:\s*(-?(?:inf|\d+(?:\.\d+)?)) dB")


class PrerollOnly(ValueError):
    pass


def analyse_head(tools, source: Path, deadline: float, stop: threading.Event | None = None) -> float:
    """Return a proven, keyframe-aligned trim; preserve unrecognized content."""
    ffmpeg = [str(tools.ffmpeg), "-nostdin", "-protocol_whitelist", "file,pipe", "-i", str(source)]

    def execute(args):
        if stop is not None and stop.is_set():
            raise MediaInterrupted("停止要求によりプリロール解析を中断しました")
        if stop is None:
            return subprocess.run(
                args, capture_output=True, timeout=max(0.001, deadline - time.monotonic()),
                text=True, errors="replace", check=True,
            )
        job = Job()
        proc = None
        try:
            proc = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            job.attach(proc)
            while proc.poll() is None:
                if stop is not None and stop.is_set():
                    job.close()
                    proc.wait(timeout=5)
                    raise MediaInterrupted("停止要求によりプリロール解析を中断しました")
                if time.monotonic() >= deadline:
                    job.close()
                    proc.wait(timeout=5)
                    raise subprocess.TimeoutExpired(args, max(0.001, deadline - time.monotonic()))
                if stop is not None:
                    stop.wait(0.1)
                else:
                    time.sleep(0.1)
            stdout = proc.stdout.read() if proc.stdout else ""
            stderr = proc.stderr.read() if proc.stderr else ""
            if proc.returncode != 0:
                raise subprocess.CalledProcessError(proc.returncode, args, stdout, stderr)
            return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
        finally:
            if proc is not None:
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()
            if job.handle:
                job.close()

    try:
        hashed = execute([*ffmpeg, "-v", "error", "-t", str(HEAD_SECONDS), "-map", "0:v:0",
                          "-f", "framehash", "-hash", "md5", "-"]).stdout
        frames = tuple(value for line in hashed.splitlines() if not line.startswith("#")
                       if MD5.fullmatch(value := line.rsplit(",", 1)[-1].strip()))
        matched = 0
        while frames[matched:matched + len(CYCLE)] == CYCLE:
            matched += len(CYCLE)
        if not matched:
            return 0.0

        data = json.loads(execute([
            str(tools.ffprobe), "-v", "error", "-protocol_whitelist", "file,pipe", "-show_entries",
            "frame=best_effort_timestamp_time,key_frame", "-read_intervals", f"%+{HEAD_SECONDS}",
            "-select_streams", "v:0", "-of", "json", str(source),
        ]).stdout)["frames"]
        if matched < len(frames):
            if matched >= len(data) or data[matched]["key_frame"] != 1:
                return 0.0
            end = float(data[matched]["best_effort_timestamp_time"]) - float(data[0]["best_effort_timestamp_time"])
            if not 0 < end < HEAD_SECONDS:
                return 0.0
        else:
            _, _, duration = tools.probe(source, max(0.001, deadline - time.monotonic()))
            if not duration or duration >= HEAD_SECONDS * 1000 or len(frames) != len(data):
                return 0.0
            end = duration / 1000
        audio = execute([*ffmpeg, "-t", str(end), "-map", "0:a:0?", "-vn",
                         "-af", "volumedetect", "-f", "null", "-"]).stderr
        level = VOLUME.search(audio)
        if level is None or float(level.group(1)) > -80:
            return 0.0
    except MediaInterrupted:
        raise
    except (OSError, subprocess.SubprocessError, TypeError, ValueError, KeyError):
        return 0.0
    if matched == len(frames):
        raise PrerollOnly("既知プリロールのみ。正式採番せず一時媒体を保全します")
    return end
