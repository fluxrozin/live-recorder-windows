import json
import re
import subprocess
from pathlib import Path

from .media import FinalizationBudget, MediaInterrupted

# Exact frame fingerprints of the known clip, not a heuristic for black frames.
CYCLE = tuple(json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))["frame_md5"])
HEAD_SECONDS = 20
MD5 = re.compile(r"[a-f0-9]{32}")
VOLUME = re.compile(r"max_volume:\s*(-?(?:inf|\d+(?:\.\d+)?)) dB")


class PrerollOnly(ValueError):
    pass


def analyse_head(tools, source: Path, deadline: float | FinalizationBudget) -> float:
    """Return a proven, keyframe-aligned trim; preserve unrecognized content."""
    ffmpeg = [str(tools.ffmpeg), "-nostdin", "-protocol_whitelist", "file,pipe", "-i", str(source)]
    budget = deadline if isinstance(deadline, FinalizationBudget) else FinalizationBudget(deadline)

    def execute(args):
        result = budget.run(args)
        result.check_returncode()
        return result

    try:
        hashed = execute([*ffmpeg, "-v", "error", "-t", str(HEAD_SECONDS), "-map", "0:v:0",
                          "-f", "framehash", "-hash", "md5", "-"]).stdout.decode("utf-8", errors="replace")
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
            _, _, duration = tools.probe(source, budget)
            if not duration or duration >= HEAD_SECONDS * 1000 or len(frames) != len(data):
                return 0.0
            end = duration / 1000
        audio = execute([*ffmpeg, "-t", str(end), "-map", "0:a:0?", "-vn",
                         "-af", "volumedetect", "-f", "null", "-"]).stderr.decode("utf-8", errors="replace")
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
