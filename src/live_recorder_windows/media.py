import ctypes
import io
import json
import logging
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from bisect import bisect_left
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, suppress
from ctypes import wintypes
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from urllib.parse import urlsplit

from .comment_srt import MediaGap, TimelineShift
from .configuration import configured_path
from .external import Budget
from .files import checked_local_path, file_identity, publish_new
from .flv_progress import FlvMonitor
from .stream_quality import QUALITY_MARKER, QUALITY_NAMES

logger = logging.getLogger("live_recorder_windows")


class MediaInterrupted(RuntimeError):
    """停止処理のため媒体処理を打ち切った。"""

TWITCASTING_QUALITY = {
    "best": "hls_high,hls_medium,hls_low",
    "high": "hls_high,hls_medium,hls_low",
    "medium": "hls_medium,hls_low",
}


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t), ("active_processes", wintypes.DWORD),
        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD),
    ]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [("basic", _BasicLimit), ("io", ctypes.c_ulonglong * 6), ("memory", ctypes.c_size_t * 4)]


class _ProcessIdList(ctypes.Structure):
    _fields_ = [("assigned", wintypes.DWORD), ("listed", wintypes.DWORD), ("ids", ctypes.c_size_t * 64)]


_CREATE_SUSPENDED = 0x00000004


class Job:
    """Hold Windows ownership of this process tree until it is reaped."""

    def __init__(self):
        self._waiting = []
        self._suspended = None
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        self.api.CreateJobObjectW.restype = wintypes.HANDLE
        self.api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.api.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        self.api.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.api.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD,
        ]
        self.api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.api.OpenProcess.restype = wintypes.HANDLE
        self.api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.api.WaitForSingleObject.restype = wintypes.DWORD
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedLimit()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.api.CloseHandle(self.handle)
            raise error

    def spawn_suspended(self, command, *, creationflags=0, **kwargs):
        # 起動器がJob所属前に孫を作ると、後から割り当てても孫は回収できない。
        self._suspended = subprocess.Popen(command, creationflags=creationflags | _CREATE_SUSPENDED, **kwargs)
        return self._suspended

    @staticmethod
    def _resume(process):
        # Popenは主スレッドのハンドルを閉じる。PIDから開き直さず、作成時のプロセスハンドルで再開する。
        try:
            resume = ctypes.WinDLL("ntdll").NtResumeProcess
        except AttributeError as exc:
            raise OSError("子プロセスの再開機能がありません") from exc
        resume.argtypes = [wintypes.HANDLE]
        resume.restype = wintypes.LONG
        status = resume(int(process._handle))
        if status != 0:
            raise OSError(f"子プロセスの再開に失敗しました (NTSTATUS 0x{status & 0xffffffff:08x})")

    def attach(self, process):
        if self.api.AssignProcessToJobObject(self.handle, int(process._handle)):
            if process is self._suspended:
                self._resume(process)
                self._suspended = None
            return
        error = ctypes.get_last_error()
        if error == 5 and process is not self._suspended:  # ERROR_ACCESS_DENIED: 通常起動の短命な子は終了し得る。
            # 終了処理中はまだ通知されていないことがあるため、短く待って確かめる。
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=1)
                return  # 終了済みなら束ねる対象がない。成否は呼び出し側が終了コードで判定する。
        raise ctypes.WinError(error)

    def close(self, wait_seconds: float = 5.0, *, retain_on_failure=False):
        # 直接の子（venvのpython.exeは起動器）だけでなく孫も、継承した出力ハンドルを持つ。
        # 終了指示は非同期なので、全員の終了（=ハンドルの解放）を待ってから返す。
        members = self._waiting
        reaped = False
        try:
            try:
                if not members:
                    members = self._member_handles()
            finally:
                if not self.api.TerminateJobObject(self.handle, 1):
                    raise ctypes.WinError(ctypes.get_last_error())
            deadline = time.monotonic() + wait_seconds
            for member in members:
                result = self.api.WaitForSingleObject(member, max(0, int((deadline - time.monotonic()) * 1000)))
                if result == 258:  # WAIT_TIMEOUT
                    raise TimeoutError("録画子の終了待ちが期限を超えました")
                if result != 0:
                    raise ctypes.WinError(ctypes.get_last_error())
            # 列挙直後の生成・OpenProcess失敗も含めて、Job自体が空になったことを確認する。
            while self._members().assigned:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Jobに未回収のプロセスがあります")
                time.sleep(0.01)
            reaped = True
        finally:
            if not reaped and retain_on_failure:
                # 再照会で既に一覧から消えた子も、元のハンドルで終了まで確認する。
                self._waiting = members
            else:
                self._waiting = []
                for member in members:
                    self.api.CloseHandle(member)
                if not self.api.CloseHandle(self.handle):
                    raise ctypes.WinError(ctypes.get_last_error())
                self.handle = None

    def _members(self):
        listing = _ProcessIdList()
        if not self.api.QueryInformationJobObject(self.handle, 3, ctypes.byref(listing), ctypes.sizeof(listing), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return listing

    def _member_handles(self) -> list[int]:
        """所属プロセスの待機用ハンドル。取得できなかった分は終了後の再照会で確認する。"""
        listing = self._members()
        handles = []
        for pid in listing.ids[:min(listing.listed, len(listing.ids))]:
            member = self.api.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if member:
                handles.append(member)
        return handles

    def _reap(self, process, deadline):
        try:
            if self.handle:
                self.close(max(0, deadline - time.monotonic()), retain_on_failure=True)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=max(0, deadline - time.monotonic()))
            if process is self._suspended:
                # 割当・再開失敗時は呼出元がまだパイプを受け取っていない。
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
                self._suspended = None

    @classmethod
    @contextmanager
    def worker(cls, command, **kwargs):
        """割当前から直接の子を所有し、起動失敗・中止でも回収後にだけ呼出元へ戻る。"""
        job = cls()
        try:
            process = job.spawn_suspended(command, **kwargs)
        except BaseException:
            job.close()
            raise
        try:
            job.attach(process)
            yield process
        finally:
            job.close_worker(process)

    def close_worker(self, process, *, deadline=None):
        # 未確認の子を残してワーカー終了にしない。親は共通期限までだけワーカーを待つ。
        reported = False
        while True:
            try:
                attempt = time.monotonic() + 0.1
                self._reap(process, attempt if deadline is None else min(attempt, deadline))
                return
            except (OSError, subprocess.TimeoutExpired) as exc:
                # 起動復旧は親ワーカーがいない。期限内に再確認できなければ起動自体を中断する。
                if reported and deadline is not None and time.monotonic() >= deadline:
                    raise MediaInterrupted("復旧中の子プロセスの終了を確認できないため起動を中断しました") from exc
                if not reported:
                    logger.error("worker process tree unreclaimed pid=%d error=%s", process.pid, type(exc).__name__)
                    reported = True
                time.sleep(0.05 if deadline is None else min(0.05, max(0, deadline - time.monotonic())))

    def close_capture(self, process, stop):
        # 通常の確定処理と同じく、停止後は親の残り時間だけを使う。
        def reap(deadline):
            self._reap(process, deadline)

        try:
            reap(min(time.monotonic() + 5, getattr(stop, "shutdown_deadline", math.inf)))
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.error("capture process tree unreclaimed pid=%d error=%s", process.pid, type(exc).__name__)
            stop.reap_child = reap
            stop.set()
            if revoke := getattr(stop, "revoke_child", None):
                revoke()
            raise MediaInterrupted("録画子の終了を確認できないため媒体を保留しました") from exc


@dataclass(frozen=True)
class FinalizationBudget:
    """媒体確定はアプリ終了時に猶予を短縮し、字幕処理は停止通知で即時中断する。"""

    deadline: float
    capture_stop: threading.Event | None = None
    segment_id: str | None = None
    cwd: Path | None = None
    interrupt: threading.Event | None = None

    def remaining(self, command: list[str]) -> float:
        if self.interrupt is not None and self.interrupt.is_set():
            raise MediaInterrupted("停止要求により字幕用の媒体処理を中断しました")
        now = time.monotonic()
        shutdown = getattr(self.capture_stop, "shutdown_deadline", None)
        # 期限を使い切ってから非同期の終了を開始すると、回収確認の時間が残らない。
        if shutdown is not None:
            shutdown -= 0.1
        if shutdown is not None and now >= shutdown:
            raise MediaInterrupted("アプリ終了の猶予を使い切ったため録画の確定を中断しました")
        remaining = self.deadline - now
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, 0)
        return min(remaining, shutdown - now) if shutdown is not None else remaining

    def run(self, command: list[str]) -> subprocess.CompletedProcess:
        self.remaining(command)
        # プリロール解析やFFmpegの診断出力がパイプを満杯にしても停止しないようにする。
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            job = Job()
            process = None
            try:
                process = job.spawn_suspended(
                    command, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, cwd=self.cwd,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                job.attach(process)
                while True:
                    wait = min(0.1, self.remaining(command))
                    try:
                        code = process.wait(timeout=wait)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                self.remaining(command)
                stdout.seek(0)
                return subprocess.CompletedProcess(command, code, stdout.read(), _stderr_tail(stderr))
            finally:
                if process is None:
                    job.close()
                elif self.interrupt is not None:
                    job.close_worker(process)
                elif self.capture_stop is not None:
                    job.close_capture(process, self.capture_stop)
                else:
                    # 再確定でも照会・終了要求・待機の失敗を変換失敗や解析省略にしない。
                    job.close_worker(process, deadline=min(self.deadline, time.monotonic() + 5))


def _tool_output(command, timeout, stop, *, text=False):
    if stop is None:
        return subprocess.check_output(command, stderr=subprocess.DEVNULL, timeout=timeout, text=text)
    # 字幕用の検査は停止時に即時中断する。録画の確定猶予は使わない。
    result = FinalizationBudget(time.monotonic() + timeout, interrupt=stop).run(command)
    result.check_returncode()
    return result.stdout.decode(errors="replace") if text else result.stdout


@dataclass(frozen=True)
class MediaTools:
    ffmpeg: Path
    ffprobe: Path
    release: str
    https: bool
    stop: threading.Event | None = field(default=None, repr=False, compare=False)

    @classmethod
    def resolve(cls, binary_dir: str = "", *, bundled_dir: Path | None = None, stop=None):
        """FFmpeg/ffprobe の組を解決する（明示設定 → 同梱 bin → PATH）。"""
        effective_bundled = bundled_dir if bundled_dir is not None else Path(__file__).resolve().parents[2] / "bin"
        use_bundled = (
            not binary_dir
            and (effective_bundled / "ffmpeg.exe").is_file()
            and (effective_bundled / "ffprobe.exe").is_file()
        )
        paths = []
        for name in ("ffmpeg", "ffprobe"):
            if binary_dir:
                requested = configured_path(binary_dir) / (name + ".exe")
            elif use_bundled:
                requested = effective_bundled / (name + ".exe")
            else:
                requested = shutil.which(name + ".exe")
            if not requested:
                raise ValueError("FFmpeg/ffprobeの実行ファイルの組を解決できません")
            executable = Path(requested)
            shim = executable.with_suffix(".shim")
            if shim.is_file():
                match = re.fullmatch(r'path\s*=\s*"([^"\r\n]+)"\s*', shim.read_text(encoding="utf-8-sig"))
                if not match:
                    raise ValueError("未対応のFFmpeg shim形式です")
                executable = configured_path(match.group(1))
            executable = executable.resolve(strict=True)
            if executable.name.lower() != name + ".exe":
                raise ValueError("FFmpeg/ffprobeの実体名が一致しません")
            paths.append(executable)
        if paths[0].parent != paths[1].parent:
            raise ValueError("FFmpegとffprobeの配置が一致しません")
        try:
            versions = [_tool_output([str(tool), "-version"], 5, stop, text=True).split()[2] for tool in paths]
            if versions[0] != versions[1]:
                raise ValueError("FFmpegとffprobeの版が一致しません")
            protocols = _tool_output([str(paths[0]), "-protocols"], 5, stop, text=True)
        except (IndexError, subprocess.SubprocessError) as exc:
            raise ValueError("FFmpeg／ffprobeのバージョンと機能を確認できません") from exc
        return cls(*paths, versions[0], "https" in protocols.split(), stop)

    def probe(self, path: Path, timeout: float | FinalizationBudget, *, require_audio: bool = False) -> tuple[str, str, int | None]:
        command = [
            str(self.ffprobe), "-v", "error", "-protocol_whitelist", "file,pipe",
            "-show_entries", "format=format_name,duration:stream=codec_name,codec_type,width,height,bit_rate",
            "-of", "json", str(path),
        ]
        if isinstance(timeout, FinalizationBudget):
            result = timeout.run(command)
            result.check_returncode()
            output = result.stdout
        else:
            output = subprocess.check_output(command, stderr=subprocess.DEVNULL, timeout=timeout)
        details = json.loads(output)
        def _codec(kind: str) -> str | None:
            for stream in details.get("streams", []):
                if stream.get("codec_type") != kind:
                    continue
                value = stream.get("codec_name")
                if value and value not in {"unknown", "none"}:
                    return value
            return None

        if require_audio and not _codec("audio"):
            raise ValueError("音声ストリームのコーデックを確認できません")
        codec = _codec("video")
        if not codec:
            raise ValueError("映像ストリームのコーデックを確認できません")
        file_format = details["format"]["format_name"]
        if isinstance(timeout, FinalizationBudget) and timeout.segment_id and "mp4" in file_format.split(","):
            video = next(s for s in details["streams"] if s.get("codec_type") == "video")
            values = [str(video.get(k, "")) for k in ("width", "height", "bit_rate")]
            logger.info(
                "録画MP4の映像情報 session=%s segment=%s codec=%s size=%sx%s bit_rate=%s",
                timeout.segment_id.partition("_")[0], timeout.segment_id,
                codec if re.fullmatch("[a-z0-9_]{1,24}", codec) else "-",
                *(v if v.isdecimal() else "-" for v in values),
            )
        seconds = float(details["format"].get("duration", "nan"))
        return codec, file_format, round(seconds * 1000) if math.isfinite(seconds) and seconds > 0 else None

    def remux(self, source: Path, destination: Path, budget: FinalizationBudget, log_level: str, *,
              trim: float = 0, reserved_output: bool = False) -> int:
        source = checked_local_path(source)
        destination = checked_local_path(destination)
        codec, _, _ = self.probe(source, budget)
        parameters = [] if codec != "hevc" else ["-tag:v", "hvc1"]
        streams = ["-map", "0:v:0", "-map", "0:a:0?"]
        seek = ["-ss", str(trim)] if trim else []
        command = [
            str(self.ffmpeg), "-hide_banner", "-loglevel", log_level, "-nostdin", "-y" if reserved_output else "-n",
            "-protocol_whitelist", "file,pipe", *seek, "-i", str(source), *streams,
            "-c", "copy", *parameters, "-movflags", "+faststart", "-f", "mp4", str(destination),
        ]
        result = budget.run(command)
        if result.returncode != 0:
            detail = _summarize_stderr(result.stderr) or f"exit {result.returncode}"
            logger.warning("ffmpeg remux failed exit=%s detail=%s", result.returncode, detail)
            raise RuntimeError(f"ffmpeg確定に失敗しました ({detail})")
        final_codec, file_format, duration = self.probe(destination, budget)
        if codec != final_codec or "mp4" not in file_format.split(",") or not duration:
            raise ValueError("確定候補のMP4を検証できません")
        return duration

    def detect_timeline_shifts(
        self, raw_path: Path, mp4_path: Path, budget: FinalizationBudget, *,
        duration_ms: int, trim_seconds: float = 0.0,
        checkpoints: list[tuple[int, int]] | None = None,
        write_delta_ms: int | None = None,
    ) -> list[TimelineShift]:
        """確定前のrawと確定MP4のパケットPTSを突合し、MP4側で実際に詰まったPTS不連続点を返す。

        解析不能・ffprobe失敗時は空リストを返し、録画確定自体は失敗させない（MediaInterruptedは伝播）。
        """
        if duration_ms <= 0:
            return []
        packets = self._probe_timeline_packets(raw_path, mp4_path, budget)
        if packets is None:
            return []
        raw_packets, mp4_packets = packets
        return _detect_shifts_from_packets(
            raw_packets, mp4_packets, duration_ms=duration_ms,
            trim_seconds=trim_seconds, checkpoints=checkpoints, write_delta_ms=write_delta_ms,
        )

    def analyse_timeline(
        self, raw_path: Path, mp4_path: Path, budget: FinalizationBudget, *,
        duration_ms: int, trim_seconds: float = 0.0,
        checkpoints: list[tuple[int, int]] | None = None,
        first_wall_ms: int | None = None,
        last_write_ms: int | None = None,
        gaps_out: list[MediaGap] | None = None,
    ) -> tuple[list[TimelineShift], int]:
        """区分補正点と、録画先頭のまとめ取得量（head lead、ミリ秒）を同じパケット列から求める。

        head lead は書込チェックポイントとrawパケットのPTSで実測できたときだけ正の値になる。
        区分補正の書込差判定は、head lead を差し引いた開始時刻で計算し直してから行う。
        `gaps_out` には、確定MP4内の前方のPTS飛びと映像・音声の両端の差による欠落を足す。
        """
        if duration_ms <= 0:
            return [], 0
        packets = self._probe_timeline_packets(raw_path, mp4_path, budget, duration_ms=duration_ms, gaps_out=gaps_out)
        if packets is None:
            return [], 0
        raw_packets, mp4_packets = packets
        head_lead = 0
        if first_wall_ms is not None and checkpoints:
            head_lead = _head_lead_from_packets(_trim_raw_packets(raw_packets, trim_seconds), checkpoints, first_wall_ms)
        write_delta_ms = None
        if first_wall_ms is not None and last_write_ms is not None:
            write_delta_ms = (last_write_ms - (first_wall_ms - head_lead)) - int(duration_ms)
        shifts = _detect_shifts_from_packets(
            raw_packets, mp4_packets, duration_ms=duration_ms,
            trim_seconds=trim_seconds, checkpoints=checkpoints, write_delta_ms=write_delta_ms,
        )
        return shifts, head_lead

    def _probe_timeline_packets(
        self, raw_path: Path, mp4_path: Path, budget: FinalizationBudget,
        *, duration_ms: int = 0, gaps_out: list[MediaGap] | None = None,
    ) -> tuple[list[tuple[float, int | None]], list[tuple[float, int | None]]] | None:
        """rawと確定MP4の同じストリームのパケット列。解析不能ならNone（MediaInterruptedは伝播）。"""
        try:
            _, _, has_audio = self.probe_geometry(mp4_path, budget)
            selector = "a:0" if has_audio else "v:0"
            raw_packets = self._probe_packet_timeline(raw_path, selector, budget)
            # MP4にはremuxで選んだ映像・音声が各1本まで。字幕補正用の列には別のストリームを混ぜない。
            video_stamps = [] if has_audio and gaps_out is not None else None
            audio_sizes = bytearray()
            mp4_packets = self._probe_packet_timeline(
                mp4_path, selector, budget, video_stamps=video_stamps, audio_sizes=audio_sizes,
            )
            if gaps_out is not None:
                if video_stamps is None:
                    gaps_out.extend(_detect_media_gaps(mp4_packets, duration_ms=duration_ms, track="video"))
                else:
                    gaps_out.extend(_av_media_gaps(video_stamps, mp4_packets, audio_sizes, duration_ms))
        except MediaInterrupted:
            raise
        except Exception as exc:
            logger.warning("timeline shift detection skipped detail=%s", exc)
            return None
        return raw_packets, mp4_packets

    def _probe_packet_timeline(
        self, path: Path, selector: str, budget: FinalizationBudget,
        *, video_stamps: list[float] | None = None, audio_sizes: bytearray | None = None,
    ) -> list[tuple[float, int | None]]:
        """指定ストリームの各パケットの (時刻秒, rawバイト位置) を compact 形式で高速取得する。"""
        command = [
            str(self.ffprobe), "-v", "error", "-protocol_whitelist", "file,pipe",
            *([] if video_stamps is not None else ["-select_streams", selector]),
            "-show_entries", "packet=codec_type,pts_time,dts_time,size" if video_stamps is not None else "packet=pts_time,dts_time,pos",
            "-of", "compact=p=0:nk=0", str(checked_local_path(path)),
        ]
        result = budget.run(command)
        if result.returncode != 0:
            raise RuntimeError(f"ffprobe packet scan failed (exit {result.returncode})")
        packets: list[tuple[float, int | None]] = []
        for index, raw_line in enumerate(io.BytesIO(result.stdout)):
            if index and index % 65536 == 0:
                budget.remaining(command)
            line = raw_line.decode("utf-8", errors="replace").rstrip()
            codec_type = None
            pts = dts = None
            pos: int | None = None
            size = 0
            for token in line.split("|"):
                if "=" not in token:
                    continue
                key, value = token.split("=", 1)
                if key == "codec_type":
                    codec_type = value
                elif key == "pts_time":
                    pts = finite_seconds(value)
                elif key == "dts_time":
                    dts = finite_seconds(value)
                elif key == "size" and value.isdecimal() and len(value) <= 10:
                    size = min(255, int(value))  # 判定に必要な範囲だけ1バイトで保持。0は不明。
                elif key == "pos":
                    try:
                        parsed_pos = int(value)
                        if parsed_pos >= 0:
                            pos = parsed_pos
                    except ValueError:
                        pass
            stamp = pts if pts is not None else dts
            if stamp is None:
                continue
            if video_stamps is not None and codec_type == "video":
                video_stamps.append(stamp)
            elif video_stamps is None or codec_type == "audio":
                packets.append((stamp, pos))
                if video_stamps is not None and audio_sizes is not None:
                    audio_sizes.append(size)
        return packets


    def probe_geometry(self, path: Path, timeout: float | FinalizationBudget) -> tuple[int, int, bool]:
        """動画の回転後表示幅・高さと音声ストリーム有無を返す。"""
        command = [
            str(self.ffprobe), "-v", "error", "-protocol_whitelist", "file,pipe",
            "-show_entries", "stream=codec_type,width,height:stream_tags=rotate:stream_side_data=rotation",
            "-of", "json", str(path),
        ]
        if isinstance(timeout, FinalizationBudget):
            result = replace(timeout, deadline=min(timeout.deadline, time.monotonic() + 10)).run(command)
            result.check_returncode()
            details = json.loads(result.stdout)
        else:
            details = json.loads(_tool_output(command, timeout, self.stop))
        width, height, has_audio = 1920, 1080, False
        for stream in details.get("streams", []):
            if stream.get("codec_type") == "audio":
                has_audio = True
            elif stream.get("codec_type") == "video":
                w = int(stream.get("width") or 1920)
                h = int(stream.get("height") or 1080)
                rot = 0
                tags = stream.get("tags") or {}
                if "rotate" in tags:
                    try:
                        rot = int(tags["rotate"])
                    except ValueError:
                        rot = 0
                for sd in stream.get("side_data_list") or []:
                    if "rotation" in sd:
                        try:
                            rot = int(sd["rotation"])
                        except ValueError:
                            pass
                if abs(rot) % 180 == 90:
                    width, height = h, w
                else:
                    width, height = w, h
        return width, height, has_audio

    def _extract_audio(self, command, destination, deadline, stop):
        # 検査終了後の停止も起動前に確認し、抽出・試聴用の子も同じ所有条件で回収する。
        result = FinalizationBudget(deadline, interrupt=stop or self.stop).run(command)
        if result.returncode:
            detail = _summarize_stderr(result.stderr) or f"ffmpeg が終了コード {result.returncode} で失敗しました"
            raise RuntimeError(detail)
        return destination

    def extract_wav(
        self, source: Path, destination: Path, timeout: float, log_level: str = "warning", *,
        stop: threading.Event | None = None,
    ) -> Path:
        """確定動画から0秒基準の16kHzモノラルWAVを抽出する（音声推論入力用）。"""
        source = checked_local_path(source)
        destination = checked_local_path(destination)
        if stop is not None and stop.is_set():
            raise MediaInterrupted("停止要求により音声抽出を中断しました")
        skew_ms = self._av_skew_ms(source, timeout)
        audio_filter = speech_audio_filter(skew_ms)
        command = [
            str(self.ffmpeg), "-hide_banner", "-loglevel", log_level, "-nostdin", "-y",
            "-protocol_whitelist", "file,pipe", "-dts_delta_threshold", "86400", "-i", str(source),
            "-map", "0:a:0", "-vn", "-af", audio_filter, "-ac", "1", "-ar", "16000",
            "-c:a", "pcm_s16le", str(destination),
        ]
        return self._extract_audio(command, destination, time.monotonic() + timeout, stop)

    def extract_wav_slice(
        self, source: Path, destination: Path, start_ms: int, end_ms: int, timeout: float,
        log_level: str = "warning", *, stop: threading.Event | None = None,
    ) -> Path:
        """確定動画の指定範囲だけを音声字幕と同じ0秒基準で16kHzモノラルWAVへ抽出する。

        2段シーク（目標5秒前までの高速シーク＋入力後の精密トリム）により、長尺動画から
        参照サンプル数秒だけを切り出す際の全編デコードを回避する。
        """
        source = checked_local_path(source)
        destination = checked_local_path(destination)
        if end_ms <= start_ms or start_ms < 0:
            raise ValueError("抽出範囲が不正です")
        if stop is not None and stop.is_set():
            raise MediaInterrupted("停止要求により音声抽出を中断しました")
        end = time.monotonic() + timeout
        origin, file_start = self._clip_origin(source, timeout)
        seek = max(0.0, origin + start_ms / 1000 - file_start)
        pre_seek = max(0.0, seek - 5.0) if seek > 5.0 else 0.0
        post_seek = max(0.0, seek - pre_seek)
        command = [
            str(self.ffmpeg), "-hide_banner", "-loglevel", log_level, "-nostdin", "-y",
            "-protocol_whitelist", "file,pipe", "-dts_delta_threshold", "86400",
        ]
        if pre_seek > 0.0:
            command.extend(["-ss", f"{pre_seek:.3f}"])
        command.extend(["-i", str(source), "-map", "0:a:0", "-vn"])
        if post_seek > 0.0:
            command.extend(["-ss", f"{post_seek:.3f}"])
        command.extend([
            "-t", f"{(end_ms - start_ms) / 1000:.3f}",
            "-af", "aresample=async=1:first_pts=0:osr=16000", "-ac", "1", "-ar", "16000",
            "-c:a", "pcm_s16le", "-f", "wav", str(destination),
        ])
        return self._extract_audio(command, destination, end, stop)

    def extract_clip(self, source: Path, destination: Path, start_ms: int, end_ms: int, timeout: float) -> Path:
        """発話試聴用に、音声字幕と同じ時刻基準の範囲だけを48kHzステレオWAVへ切り出す。

        `extract_wav` は映像の先頭パケットを0秒とし、音声のずれを詰めるか空白で埋める
        （ずれが20ms以下なら音声の先頭が0秒）。同じ原点を求め、入力側の -ss で目的の
        位置へ直接シークして全編のデコードを避ける。
        """
        source = checked_local_path(source)
        destination = checked_local_path(destination)
        if end_ms <= start_ms or start_ms < 0:
            raise ValueError("試聴範囲が不正です")
        deadline = time.monotonic() + timeout
        origin, file_start = self._clip_origin(source, timeout)
        seek = max(0.0, origin + start_ms / 1000 - file_start)
        pre_seek = max(0.0, seek - 5.0) if seek > 5.0 else 0.0
        post_seek = max(0.0, seek - pre_seek)
        command = [
            str(self.ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-protocol_whitelist", "file,pipe", "-dts_delta_threshold", "86400",
        ]
        if pre_seek > 0.0:
            command.extend(["-ss", f"{pre_seek:.3f}"])
        command.extend(["-i", str(source), "-map", "0:a:0", "-vn"])
        if post_seek > 0.0:
            command.extend(["-ss", f"{post_seek:.3f}"])
        command.extend([
            "-t", f"{(end_ms - start_ms) / 1000:.3f}",
            # 範囲の先頭が音声開始より前なら、0秒から無音で埋めて時刻を揃える
            "-af", "aresample=async=1:first_pts=0:osr=48000", "-ac", "2",
            "-c:a", "pcm_s16le", "-f", "wav", str(destination),
        ])
        return self._extract_audio(command, destination, deadline, self.stop)

    def _clip_origin(self, source: Path, timeout: float) -> tuple[float, float]:
        """音声字幕の0秒に当たる媒体時刻と、ファイルの開始時刻（-ss の基準）を秒で返す。"""
        video_packet = self._packet_start(source, "v:0", timeout)
        audio_packet = self._packet_start(source, "a:0", timeout)
        video_declared, audio_declared = self._declared_starts(source, timeout)
        video = video_packet if video_packet is not None else video_declared
        audio = audio_packet if audio_packet is not None else audio_declared
        payload = self._probe_json(source, ["-show_entries", "format=start_time"], timeout)
        file_start = finite_seconds((payload.get("format") or {}).get("start_time"))
        if file_start is None:
            known = [value for value in (video, audio) if value is not None]
            file_start = min(known) if known else 0.0
        if audio is None:
            return file_start, file_start
        if video is None or abs(av_skew_ms(video, audio)) <= 20:
            return audio, file_start
        return video, file_start

    def _av_skew_ms(self, source: Path, timeout: float) -> int:
        """先頭パケットPTSから音声が映像よりどれだけ遅れるか（ミリ秒、音声先行は負）。"""
        video_packet = self._packet_start(source, "v:0", timeout)
        audio_packet = self._packet_start(source, "a:0", timeout)
        video_declared, audio_declared = self._declared_starts(source, timeout)
        return av_skew_ms(
            video_packet if video_packet is not None else video_declared,
            audio_packet if audio_packet is not None else audio_declared,
        )

    def _packet_start(self, source: Path, selector: str, timeout: float) -> float | None:
        # Bフレームを含む映像では復号順の先頭パケットが表示順の最小PTSとは限らないため先頭16パケットの最小PTSを採る。
        payload = self._probe_json(source, [
            "-select_streams", selector,
            "-show_entries", "packet=pts_time",
            "-read_intervals", "%+#16",
        ], timeout)
        packets = payload.get("packets") if isinstance(payload, dict) else None
        if not packets:
            return None
        pts_values = [
            value for packet in packets if isinstance(packet, dict)
            if (value := finite_seconds(packet.get("pts_time"))) is not None
        ]
        return min(pts_values) if pts_values else None

    def _declared_starts(self, source: Path, timeout: float) -> tuple[float | None, float | None]:
        payload = self._probe_json(source, ["-show_entries", "stream=codec_type,start_time"], timeout)
        video_start = audio_start = None
        streams = payload.get("streams") if isinstance(payload, dict) else None
        for stream in streams or []:
            if not isinstance(stream, dict):
                continue
            start = finite_seconds(stream.get("start_time"))
            if start is None:
                continue
            kind = stream.get("codec_type")
            if kind == "video" and video_start is None:
                video_start = start
            elif kind == "audio" and audio_start is None:
                audio_start = start
        return video_start, audio_start

    def _probe_json(self, source: Path, entries: list[str], timeout: float) -> dict:
        try:
            raw = _tool_output([
                str(self.ffprobe), "-v", "error", "-protocol_whitelist", "file,pipe",
                *entries, "-of", "json", str(source),
            ], max(0.2, min(timeout, 8)), self.stop)
            payload = json.loads(raw)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}


def speech_audio_filter(skew_ms: int) -> str:
    """16kHzへ揃える。モノラル化は -ac 1 の1回に任せ、等パワー変換による約3dB増とクリップを避ける。"""
    resample = "aresample=async=1:osr=16000"
    if skew_ms > 20:
        return f"adelay={skew_ms}:all=1,{resample}"
    if skew_ms < -20:
        # 入力音声の初期PTSが0以外でも正しく先頭から切り詰められるよう、atrim の前後で PTS を0基準へ揃える。
        return f"asetpts=PTS-STARTPTS,atrim=start={(-skew_ms) / 1000:.3f},asetpts=PTS-STARTPTS,{resample}"
    return resample


def finite_seconds(raw: object) -> float | None:
    if raw in (None, "N/A"):
        return None
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def av_skew_ms(video_start: float | None, audio_start: float | None) -> int:
    """音声が映像より遅れるミリ秒。どちらかが無ければ補正しない。先行は負。"""
    if video_start is None or audio_start is None:
        return 0
    return int(round((audio_start - video_start) * 1000))


_CHECKPOINT_INTERVAL_SECONDS = 1.0
_CHECKPOINT_MAX_ITEMS = 20_000
_PTS_DISCONT_THRESHOLD_SECONDS = 0.5
_MIN_TIMELINE_SHIFT_MS = 1_000
# 通常のパケット間隔に上乗せして、これ以上空いた箇所を欠落として記録する（暫定値）。
_MIN_MEDIA_GAP_SECONDS = 1.0
_MEDIA_GAP_THRESHOLD = _MIN_MEDIA_GAP_SECONDS - 1e-6 - 1e-9
# 同じHLS断片が抜けても、音声と映像のパケット境界は数フレームずれる。
_AV_GAP_EDGE_TOLERANCE_MS = 100
_MIN_HEAD_LEAD_MS = 1_000
_MAX_HEAD_LEAD_MS = 120_000
# 上限より長く見ることで、上限を超える一括書込を上限値として誤採用しない。
_HEAD_LEAD_WINDOW_MS = 180_000
_HEAD_LEAD_MIN_SAMPLES = 10
_HEAD_LEAD_CONFIRM_MS = 5_000


def _append_checkpoint(checkpoints: list[tuple[int, int]], byte_offset: int, wall_ms: int) -> None:
    if byte_offset <= 0:
        return
    if checkpoints and checkpoints[-1][0] == byte_offset:
        return
    checkpoints.append((byte_offset, wall_ms))
    if len(checkpoints) > _CHECKPOINT_MAX_ITEMS:
        # 先頭と末尾を保ちながら偶数点を間引いてメモリ上限を維持する。
        last = checkpoints[-1]
        checkpoints[:] = checkpoints[::2]
        if checkpoints[-1] != last:
            checkpoints.append(last)


def _wall_ms_at_pos(checkpoints: list[tuple[int, int]], byte_pos: int) -> int | None:
    """指定バイト位置がディスクへ書き込まれた観測壁時計（ミリ秒）を返す。"""
    if not checkpoints or byte_pos < 0:
        return None
    lo, hi = 0, len(checkpoints) - 1
    if byte_pos <= checkpoints[0][0]:
        return checkpoints[0][1]
    if byte_pos > checkpoints[hi][0]:
        return checkpoints[hi][1]
    while lo < hi:
        mid = (lo + hi) // 2
        if checkpoints[mid][0] < byte_pos:
            lo = mid + 1
        else:
            hi = mid
    return checkpoints[lo][1]


def _trim_raw_packets(
    raw_packets: list[tuple[float, int | None]], trim_seconds: float,
) -> list[tuple[float, int | None]]:
    """プリロール除去後の確定媒体0秒に対応するrawパケット以降を返す。"""
    if trim_seconds <= 0.0 or not raw_packets:
        return raw_packets
    cutoff = raw_packets[0][0] + trim_seconds - 0.05
    start_idx = next((idx for idx, (pts, _) in enumerate(raw_packets) if pts >= cutoff), len(raw_packets))
    return raw_packets[start_idx:]


def _head_lead_from_packets(
    raw_packets: list[tuple[float, int | None]],
    checkpoints: list[tuple[int, int]] | None,
    first_wall_ms: int,
) -> int:
    """録画先頭でまとめて書き込まれた媒体の長さ（ミリ秒）を実測する。

    各パケットについて「書込を確認した壁時計 − 媒体時刻」を求め、その最小値を媒体0秒の壁時計とする。
    実時間配信はlive edgeより先を書けないため、停滞後の追いつきではこの最小値は小さくならない。
    チェックポイントは書込確認の上限時刻なので、誤差は補正不足側に寄る。
    実測できない・閾値外のときは0（最初の書込時刻を基準のまま使う）。
    """
    if not checkpoints or len(raw_packets) < _HEAD_LEAD_MIN_SAMPLES:
        return 0
    origin = raw_packets[0][0]
    previous = origin
    best: int | None = None
    best_media = 0
    last_media = 0
    samples = 0
    for pts, pos in raw_packets:
        if abs(pts - previous) >= _PTS_DISCONT_THRESHOLD_SECONDS:
            break
        previous = pts
        media_ms = round((pts - origin) * 1000)
        if media_ms > _HEAD_LEAD_WINDOW_MS:
            break
        if pos is None:
            continue
        wall_ms = _wall_ms_at_pos(checkpoints, pos)
        if wall_ms is None:
            continue
        anchor = wall_ms - media_ms
        if best is None or anchor < best:
            best, best_media = anchor, media_ms
        last_media = media_ms
        samples += 1
    # 一括書込の後に実時間の書込が続いた裏付けが無ければ（録画が一括書込の途中で終わった等）採用しない。
    if best is None or samples < _HEAD_LEAD_MIN_SAMPLES or last_media - best_media < _HEAD_LEAD_CONFIRM_MS:
        return 0
    lead = int(first_wall_ms) - best
    if lead < _MIN_HEAD_LEAD_MS or lead > _MAX_HEAD_LEAD_MS:
        return 0
    return lead


def _detect_shifts_from_packets(
    raw_packets: list[tuple[float, int | None]],
    mp4_packets: list[tuple[float, int | None]],
    *,
    duration_ms: int,
    trim_seconds: float = 0.0,
    checkpoints: list[tuple[int, int]] | None = None,
    write_delta_ms: int | None = None,
) -> list[TimelineShift]:
    """rawと確定MP4のパケット時刻列から、MP4側で実際に詰まったPTS不連続点だけを抽出する。"""
    if len(raw_packets) < 2 or len(mp4_packets) < 2 or duration_ms <= 0:
        return []
    raw_trimmed = _trim_raw_packets(raw_packets, trim_seconds)
    if len(raw_trimmed) < 2:
        return []

    mp4_origin = mp4_packets[0][0]
    mp4_len = len(mp4_packets)
    idx_offset = mp4_len - len(raw_trimmed)
    raw_shifts: list[TimelineShift] = []
    reset_total_ms = 0

    for i in range(1, len(raw_trimmed)):
        prev_raw, prev_pos = raw_trimmed[i - 1]
        curr_raw, curr_pos = raw_trimmed[i]
        raw_delta = curr_raw - prev_raw
        if -_PTS_DISCONT_THRESHOLD_SECONDS < raw_delta < _PTS_DISCONT_THRESHOLD_SECONDS:
            continue
        # -c copy では末尾基準のインデックス対応が最も安定する（プリロール境界差を吸収）。
        j = max(1, min(mp4_len - 1, i + idx_offset))
        mp4_delta = mp4_packets[j][0] - mp4_packets[j - 1][0]
        media_ms = round((mp4_packets[j][0] - mp4_origin) * 1000)
        if media_ms <= 0 or media_ms >= duration_ms:
            continue

        if raw_delta >= _PTS_DISCONT_THRESHOLD_SECONDS:
            # 正のPTSジャンプがMP4側で保持されているなら mp4_delta ≒ raw_delta となり誤補正しない。
            # 途中パケット落ちで添字がずれても拾えるよう近傍±8パケットの最大ジャンプを確認する。
            window_max = max(
                mp4_packets[k][0] - mp4_packets[k - 1][0]
                for k in range(max(1, j - 8), min(mp4_len, j + 9))
            )
            effective_mp4_delta = window_max if window_max >= _PTS_DISCONT_THRESHOLD_SECONDS else mp4_delta
            compressed_ms = round((raw_delta - effective_mp4_delta) * 1000)
            if compressed_ms >= _MIN_TIMELINE_SHIFT_MS:
                raw_shifts.append(TimelineShift(media_ms=media_ms, wall_gap_ms=compressed_ms, kind="pts_compressed"))
        else:
            # PTSリセット／逆行がMP4で連続化された場合のみ、録画中壁時計チェックポイント＋全体書込差で裏付ける。
            if (
                abs(mp4_delta) >= _PTS_DISCONT_THRESHOLD_SECONDS
                or not checkpoints
                or prev_pos is None
                or curr_pos is None
                or write_delta_ms is None
                or write_delta_ms < _MIN_TIMELINE_SHIFT_MS
            ):
                continue
            wall_before = _wall_ms_at_pos(checkpoints, prev_pos)
            wall_after = _wall_ms_at_pos(checkpoints, curr_pos)
            if wall_before is None or wall_after is None:
                continue
            gap_ms = (wall_after - wall_before) - round(max(0.0, mp4_delta) * 1000)
            if gap_ms >= _MIN_TIMELINE_SHIFT_MS and reset_total_ms + gap_ms <= write_delta_ms + 2_000:
                raw_shifts.append(TimelineShift(media_ms=media_ms, wall_gap_ms=gap_ms, kind="pts_reset_wall"))
                reset_total_ms += gap_ms

    if not raw_shifts:
        return []
    raw_shifts.sort(key=lambda item: (item.media_ms, item.wall_gap_ms, item.kind))
    merged: list[TimelineShift] = []
    for item in raw_shifts:
        if merged and abs(item.media_ms - merged[-1].media_ms) <= 100 and item.kind == merged[-1].kind:
            prev = merged[-1]
            merged[-1] = TimelineShift(media_ms=prev.media_ms, wall_gap_ms=prev.wall_gap_ms + item.wall_gap_ms, kind=prev.kind)
        else:
            merged.append(item)
    return merged


def _detect_media_gaps(
    packets: list[tuple[float, int | None]], *, duration_ms: int, track: str | None = None,
) -> list[MediaGap]:
    # 補正用のパケット列はデコード順のまま保持する。
    gaps, _ = _track_gaps([stamp for stamp, _ in packets], duration_ms, track)
    return gaps


def _append_media_gap(gaps, start, end, duration_ms, track, edge=None):
    # pts_time は小数6桁。再生範囲内の長さを秒のまま判定し、端点を別々に
    # 丸めてちょうど1秒の欠落を999msにしない。末尾も再生範囲を越えない。
    start = max(0.0, start)
    end = min(duration_ms / 1000, end)
    if end - start >= _MEDIA_GAP_THRESHOLD:
        length = round((end - start) * 1000)
        start_ms = min(round(start * 1000), duration_ms - length)
        gaps.append(MediaGap(start_ms, start_ms + length, track, edge))


def _track_gaps(
    stamps: list[float], duration_ms: int, track: str | None,
) -> tuple[list[MediaGap], tuple[float, float] | None]:
    """確定MP4のパケット時刻列から、前方へ飛んで媒体が欠けている区間を返す。

    PTS順に並べ、隣り合う間隔が通常の間隔（中央値）より `_MIN_MEDIA_GAP_SECONDS` 以上長い箇所を採る。
    開始は直前のパケットに通常の間隔を足した位置、終了は次のパケットの位置。
    位置は確定MP4のPTS（再生位置）そのもので、0秒より前の捨てパケットは範囲外とする。
    """
    stamps.sort()
    try:
        spacing = statistics.median(after - before for before, after in pairwise(stamps) if after > before)
    except statistics.StatisticsError:
        return [], None
    gaps = []
    for before, after in pairwise(stamps):
        if after - before >= _MEDIA_GAP_THRESHOLD:
            _append_media_gap(gaps, before + spacing, after, duration_ms, track)
    # コンテナの長さに引き延ばされた最終パケットの継続時間は使わない。
    start = max(0.0, stamps[0])
    end = min(duration_ms / 1000, stamps[-1] + spacing)
    return gaps, (start, end) if end > start else None


def _av_media_gaps(
    video_stamps: list[float], audio_packets: list[tuple[float, int | None]], sizes: bytearray, duration_ms: int,
) -> list[MediaGap]:
    video, v_bounds = _track_gaps(video_stamps, duration_ms, "video")
    audio_stamps = [stamp for stamp, _ in audio_packets]
    audio, a_bounds = _track_gaps(audio_stamps, duration_ms, "audio")
    if v_bounds and a_bounds:
        # 両方ともデータがない余白は対象外。片方の実在する範囲に限る。
        for gaps, track, own, other in ((video, "video", v_bounds, a_bounds), (audio, "audio", a_bounds, v_bounds)):
            head_end = min(own[0], other[1])
            tail_start = max(own[1], other[0])
            _append_media_gap(gaps, other[0], head_end, duration_ms, track, "head")
            _append_media_gap(gaps, tail_start, other[1], duration_ms, track, "tail")

    merged = _merge_media_gaps(video, audio)
    # 無音の配信や低ビットレートの音声を一律に異常としない。通常サイズの音声がある場合だけ比較する。
    if not video or sum(size >= 64 for size in sizes) < 10:
        return merged
    tiny = sorted(stamp for (stamp, _), size in zip(audio_packets, sizes, strict=True) if 0 < size <= 32)
    for index, gap in enumerate(merged):
        if gap.track != "video" or gap.end_ms - gap.start_ms < 1000:
            continue
        start, end = gap.start_ms / 1000, gap.end_ms / 1000
        count = bisect_left(audio_stamps, end) - bisect_left(audio_stamps, start)
        first, last = bisect_left(tiny, start), bisect_left(tiny, end)
        if last - first >= max(10, 0.8 * count) and tiny[last - 1] - tiny[first] >= 0.8 * (end - start):
            merged[index] = replace(gap, audio_suspect=True)
    return merged


def _merge_media_gaps(video: list[MediaGap], audio: list[MediaGap]) -> list[MediaGap]:
    """重なる部分だけを両方の欠落とし、フレーム境界の微差で細かく分割しない。"""
    result: list[MediaGap] = []
    for gap in sorted(video + audio, key=lambda g: g.start_ms):
        if not result or result[-1].end_ms <= gap.start_ms:
            result.append(gap)
            continue
        previous = result.pop()
        # 各ストリーム内の欠落は互いに重ならないので、重なるのは直前の異種の区間だけ。
        start = previous.start_ms
        if gap.start_ms - start > _AV_GAP_EDGE_TOLERANCE_MS:
            result.append(replace(previous, end_ms=gap.start_ms))
            start = gap.start_ms
        shorter, longer = sorted((previous, gap), key=lambda g: g.end_ms)
        edge = previous.edge or gap.edge
        if longer.end_ms - shorter.end_ms > _AV_GAP_EDGE_TOLERANCE_MS:
            result.append(MediaGap(start, shorter.end_ms, "both", edge))
            result.append(replace(longer, start_ms=shorter.end_ms))
        else:
            result.append(MediaGap(start, longer.end_ms, "both", edge))
    return result


def child_environment() -> dict[str, str]:
    allowed = {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "SYSTEMDRIVE", "COMSPEC", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}
    return {key: value for key, value in os.environ.items() if key.upper() in allowed}


_STDERR_MARKERS = (
    ("no allowed streamlink quality", "streamlink_quality_unavailable"),
    ("no plugin can handle", "streamlink_plugin_unavailable"),
    ("certificate verify failed", "tls_certificate_error"),
    ("timed out", "streamlink_timeout"),
    ("unable to open url", "streamlink_open_failed"),
)
_SECRET_WORD_RE = re.compile(
    r"(?i)[\w.+/=-]{0,80}(?:secret|token|password|cookie|authorization|api[_-]?key)[\w.+/=-]*",
)
# urllib3 の失敗文はスキームの無いパス（`url: /...?sign=...`）を出すため、URL置換とは別に伏せる。
_RELATIVE_URL_RE = re.compile(r"(?i)(url:\s*)/\S+")
_QUERY_STRING_RE = re.compile(r"\?[^\s\"'<>()]*=[^\s\"'<>()]*")
# streamlink子（streamlink_child._configure_logging）が付ける行頭の時刻と出力元。
_CHILD_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4} ", re.MULTILINE)
_CHILD_WARNING_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4}) \[([\w.]+)\]\[(?:warning|error|critical)\] (.*)",
)
# 1回の取得で残す行数の上限。最初の症状と終了直前の症状を両方残す。
_CHILD_WARNING_HEAD = 20
_CHILD_WARNING_TAIL = 20
_CHILD_WARNING_CHARS = 300


_DASH_EXITS = {
    41: "instagram_expired", 43: "instagram_restricted", 44: "instagram_budget", 45: "rate_limited_429",
    46: "dash_suspended", 47: "dash_ledger_unavailable", 48: "dash_deadline_or_clock",
    49: "dash_owner_or_generation", 50: "dash_invalid_request_or_response", 51: "dash_stopped",
    52: "dash_broadcast_mismatch", 53: "dash_local_budget_held",
}


def _mask_diagnostic(text: str) -> str:
    from .logs import redact_diagnostic

    masked = _RELATIVE_URL_RE.sub(r"\1[REDACTED URL]", redact_diagnostic(text))
    return _SECRET_WORD_RE.sub("[REDACTED]", _QUERY_STRING_RE.sub("?[REDACTED]", masked))


def _child_warnings(handle, diagnostics: dict | None = None) -> tuple[list[dict], int]:
    """子の stderr にある streamlink の警告・エラー行を、秘匿して件数を限って返す。

    戻り値は（発生時刻・出力元・本文の一覧、上限で省いた行数）。
    """
    handle.seek(0)
    head: list[tuple[str, ...]] = []
    tail: deque[tuple[str, ...]] = deque(maxlen=_CHILD_WARNING_TAIL)
    total = 0
    while line := handle.readline(8192):
        text = line.decode("utf-8", errors="replace").rstrip()
        if diagnostics is not None and re.fullmatch(r"DASH_START=[0-9]{10}\.\d{6}", text):
            diagnostics["dash_start"] = float(text.partition("=")[2])
            continue
        if diagnostics is not None and text.startswith(QUALITY_MARKER):
            selected = text.removeprefix(QUALITY_MARKER)
            if selected in QUALITY_NAMES:
                diagnostics["selected_quality"] = selected
            continue
        match = _CHILD_WARNING_RE.match(text)
        if match is None:
            continue
        total += 1
        if len(head) < _CHILD_WARNING_HEAD:
            head.append(match.groups())
        else:
            tail.append(match.groups())
    kept = [
        {"at": at, "source": source, "message": _mask_diagnostic(message)[:_CHILD_WARNING_CHARS]}
        for at, source, message in (*head, *tail)
    ]
    return kept, total - len(kept)


def _stderr_tail(handle, limit: int = 16384) -> bytes:
    """子プロセス出力の末尾だけ読む。先頭に出る接続ログより、最後の失敗文を残す。"""
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(max(0, size - limit))
    return handle.read(limit)


def _summarize_stderr(raw: bytes) -> str:
    # 生のURLと認証情報は残さない。判別できる失敗文は、伏せたうえで残す。
    text = _CHILD_TIMESTAMP_RE.sub("", raw.decode("utf-8", errors="replace"))
    text = "\n".join(line for line in text.splitlines() if not line.startswith(QUALITY_MARKER))
    lowered = text.lower()
    prefix = ""
    statuses = re.findall(r"\b([45]\d\d)\s+((?:Client|Server) Error)\b", text, flags=re.IGNORECASE)
    if statuses:
        code, kind = statuses[-1]
        prefix = f"{code} {kind.title()}"
    else:
        for marker, summary in _STDERR_MARKERS:
            if marker in lowered:
                prefix = summary
                break
    masked = _mask_diagnostic(text)
    lines = [line.strip() for line in masked.splitlines() if line.strip()]
    detail = lines[-1][:240] if lines else ""
    if not prefix:
        return detail or ("unclassified_streamlink_stderr" if text.strip() else "")
    if not detail:
        return prefix
    for marker, summary in _STDERR_MARKERS:
        if summary == prefix and detail.casefold().strip(" .:") == marker:
            return prefix
    if prefix.casefold() in detail.casefold() and len(detail) <= len(prefix) + 24:
        return prefix
    return f"{prefix}: {detail}"[:240]


@dataclass
class LocalDash:
    broadcast_id: str
    port: int | None
    ffmpeg: Path
    budget: Budget
    maximum: int
    expires: float
    deny: Callable[[str], None]
    generation: str | None = None
    manifest: str | None = field(default=None, repr=False)
    hosts: tuple[str, ...] = ()

    def parameters(self) -> bytes:
        lock = str(self.budget.lock_path) if self.budget.lock_path else None
        return json.dumps([self.broadcast_id, self.port, str(self.budget.path), lock,
                           self.maximum, self.expires, self.generation, self.manifest, self.hosts]).encode("ascii")


def capture_stream(
    url: str | LocalDash, quality: str, target: Path, settings: dict, end: float, stop,
    movie_id: str | None, check_capacity, *, platform: str | None = None,
    diagnostics_out: dict | None = None, tiktok_identity: tuple[str | None, str | None] | None = None, on_raw_ready=None,
    recheck_stall=None,
) -> tuple[float | None, float | None]:
    startup = settings["startup_timeout_seconds"]
    stall = settings["stall_timeout_seconds"]
    trampoline = "import sys; sys.stdin.buffer.read(1) == b'1' or sys.exit(1); "
    is_external = False
    if platform == "instagram":
        # 専用環境の内部入力。経路情報は Job 登録後に標準入力で渡す。
        if not isinstance(url, LocalDash):
            raise ValueError("Instagram Liveの外部取得は無効です")
        trampoline += ("from live_recorder_windows.streamlink_child import copy_instagram; "
                       "copy_instagram(sys.stdin.buffer.read(), int(sys.argv[1]), sys.argv[2])")
        args = [str(stall), str(url.ffmpeg)]
    elif platform == "tiktok":
        is_external = True
        trampoline += ("from live_recorder_windows.streamlink_child import copy_tiktok; "
                       "copy_tiktok(sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4], sys.argv[5])")
        stream_id, room_id = tiktok_identity or (None, None)
        args = [url, quality, str(stall), stream_id or "", room_id or ""]
    elif movie_id:
        is_external = True
        trampoline += ("from live_recorder_windows.streamlink_child import copy_twitcasting; "
                       "copy_twitcasting(sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]))")
        args = [url, movie_id, quality, str(stall)]
    else:
        parts = urlsplit(url.removeprefix("hls://"))
        if (not url.startswith("hls://") or parts.scheme != "http" or parts.hostname != "127.0.0.1"
                or not parts.port or parts.username or parts.password or parts.query or parts.fragment):
            raise ValueError("ローカル試験入力は専用loopback HLSに限定します")
        trampoline += ("from live_recorder_windows.streamlink_child import copy_local_fixture; "
                       "copy_local_fixture(sys.argv[1], int(sys.argv[2]))")
        args = [url.removeprefix("hls://"), str(stall)]
    job = Job()
    try:
        with (
            target.open("xb", buffering=0) as output,
            tempfile.TemporaryFile(dir=target.parent) as diagnostics,
            ExitStack() as readers,
        ):
            info = os.fstat(output.fileno())
            raw_identity = (info.st_dev, info.st_ino)
            if diagnostics_out is not None:
                diagnostics_out["raw_identity"] = raw_identity
            if on_raw_ready is not None:
                on_raw_ready(raw_identity)
            stop.track_wait = None
            monitor = None
            if is_external:
                try:
                    source = readers.enter_context(target.open("rb"))
                    stat = os.fstat(source.fileno())
                    if (stat.st_dev, stat.st_ino) == raw_identity:
                        diag = diagnostics_out or {}
                        monitor = FlvMonitor(source, diag.get("session", "-"), diag.get("attempt", "-"), stall, recheck_stall)
                except OSError:
                    logger.info("個別監視を開始できないため書込量の監視を継続")
            process = job.spawn_suspended(
                [sys.executable, "-I", "-c", trampoline, *args], stdin=subprocess.PIPE,
                stdout=output, stderr=diagnostics,
                env=child_environment(), cwd=target.parent,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            first = None
            last_write = None
            previous_size = 0
            last_progress = time.monotonic()
            last_checkpoint_mono: float | None = None
            checkpoints: list[tuple[int, int]] = []
            return_code = None
            timed_out = None
            try:
                job.attach(process)
                if stop.is_set() or time.monotonic() >= end:
                    return None, None
                process.stdin.write(b"1" + (url.parameters() if platform == "instagram" else b""))
                process.stdin.close()
                while True:
                    now = time.monotonic()
                    size = os.fstat(output.fileno()).st_size
                    if size > previous_size:
                        written_at = time.time()
                        written_ms = int(round(written_at * 1000))
                        # 停滞明けの書込では、停滞直前の書込位置・時刻もチェックポイントへ残す。
                        if last_write is not None and now - last_progress >= _CHECKPOINT_INTERVAL_SECONDS:
                            _append_checkpoint(checkpoints, previous_size, int(round(last_write * 1000)))
                            _append_checkpoint(checkpoints, size, written_ms)
                            last_checkpoint_mono = now
                        elif last_checkpoint_mono is None or now - last_checkpoint_mono >= _CHECKPOINT_INTERVAL_SECONDS:
                            _append_checkpoint(checkpoints, size, written_ms)
                            last_checkpoint_mono = now
                        first = first or written_at
                        last_write = written_at
                        previous_size, last_progress = size, now
                        # 表示も子プロセスの出力増加を根拠にする。時計変更で停滞と誤認しない。
                        stop.media_progress = (now, written_at)
                        stop.recording_phase = "receiving"
                        check_capacity(size)
                    return_code = process.poll()
                    if platform == "instagram" and return_code in _DASH_EXITS:
                        reason = _DASH_EXITS[return_code]
                        logger.info("Instagram DASH rc=%s reason=%s", return_code, reason)
                        if reason != "dash_suspended":
                            url.deny(reason)
                    if return_code and first is None and not is_external and platform != "instagram":
                        summary = _summarize_stderr(_stderr_tail(diagnostics))
                        raise RuntimeError(f"Streamlink failed (exit {return_code}, {summary or 'no_stderr'})")
                    if return_code is not None or stop.is_set() or now >= end:
                        if return_code is not None:
                            size = os.fstat(output.fileno()).st_size
                            if size > previous_size:
                                written_at = time.time()
                                first = first or written_at
                                last_write = written_at
                                previous_size = size
                        if last_write is not None and previous_size > 0:
                            _append_checkpoint(checkpoints, previous_size, int(round(last_write * 1000)))
                        return first, last_write
                    if monitor is not None and last_write is not None:
                        timed_out = monitor.poll(size, now, last_write, stop)
                    if now - last_progress >= (startup if first is None else stall):
                        timed_out = "startup_timeout" if first is None else "stall_timeout"
                    if timed_out:
                        if last_write is not None and previous_size > 0:
                            _append_checkpoint(checkpoints, previous_size, int(round(last_write * 1000)))
                        return first, last_write
                    stop.wait(min(0.10, max(0, end - now)))
            finally:
                if monitor is not None:
                    monitor.cancel_probe()
                stop.track_wait = None
                job.close_capture(process, stop)
                if diagnostics_out is not None:
                    diagnostics_out["child_ended_at"] = datetime.now(UTC).isoformat()
                if return_code is None:
                    return_code = process.poll()
                stderr_summary = _summarize_stderr(_stderr_tail(diagnostics))
                if diagnostics_out is not None:
                    warnings, omitted = _child_warnings(diagnostics, diagnostics_out)
                    if monitor is not None and monitor.enabled:
                        diagnostics_out["av_progress"] = monitor.av_progress and monitor.missing is None
                        if timed_out in ("video_stall_timeout", "audio_stall_timeout"):
                            diagnostics_out["stall_ms"] = round((now - monitor.started) * 1000)
                    diagnostics_out.update({
                        "warnings": warnings,
                        "warnings_omitted": omitted,
                        "return_code": return_code,
                        "bytes_written": previous_size,
                        "timed_out": timed_out,
                        "stderr": stderr_summary,
                        "write_checkpoints": checkpoints,
                    })
                if is_external and (return_code not in (None, 0) or previous_size == 0 or timed_out):
                    logger.warning(
                        "streamlink attempt ended platform=%s session=%s attempt=%s return_code=%s bytes=%d timed_out=%s detail=%s",
                        platform or "twitcasting", (diagnostics_out or {}).get("session", "-"),
                        (diagnostics_out or {}).get("attempt", "-"), return_code, previous_size, timed_out or "none",
                        stderr_summary or "none",
                    )
    finally:
        if job.handle and not getattr(stop, "reap_child", None):
            job.api.CloseHandle(job.handle)


def media_write_delta_ms(started_at: str | None, last_write_at: str | None, duration_ms: int | None) -> int | None:
    """最初の媒体時刻から最後の書込までの壁時計と、確定媒体長との差（ミリ秒）。

    正の値は媒体の方が短い。確定処理の待ちは含まない。コメント時刻の補正には使わない。
    """
    if not started_at or not last_write_at or not duration_ms or duration_ms <= 0:
        return None
    try:
        span_ms = round((datetime.fromisoformat(last_write_at) - datetime.fromisoformat(started_at)).total_seconds() * 1000)
    except ValueError:
        return None
    return span_ms - int(duration_ms)


def format_write_delta(delta_ms: int | None) -> str | None:
    if delta_ms is None:
        return None
    if delta_ms == 0:
        return "媒体と書込期間の長さは一致"
    magnitude = abs(delta_ms)
    amount = f"{magnitude / 1000:.1f}秒" if magnitude >= 1000 else f"{magnitude}ミリ秒"
    relation = "短い" if delta_ms > 0 else "長い"
    return f"媒体は書込期間より{amount}{relation}"


def segment_label(segment_no: int) -> str:
    """ファイル名末尾の区間番号。最低3桁で、1000以上も切らない。"""
    return f"seg{segment_no:03d}"


UNTITLED = "無題"


def safe_title_component(title: str | None, prefix: str, *, segment_no: int = 1, folder: Path | None = None) -> str:
    """ファイル名のタイトル部分。禁止文字を置き換え、パス長に収まるよう切り詰める。空なら「無題」。"""
    normalized = unicodedata.normalize("NFC", title or "")
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", normalized).strip(" .")
    tail = f"_{segment_label(segment_no)}"
    limit = 70
    if folder is not None:
        # 最長の字幕名（_extended.ass）と衝突回避の接尾辞が MAX_PATH の手前に収まる長さ。
        room = 240 - len(str(folder)) - 1 - len(prefix) - len(tail) - len("_extended.ass")
        if room < 8:
            raise ValueError("保存先のパスが長すぎてファイル名を作れません")
        limit = min(70, room)
    return safe[:limit].rstrip(" .") or UNTITLED


def media_filename(
    platform: str, account: str, stamp: str, title: str, *, segment_no: int = 1, folder: Path | None = None,
) -> str:
    prefix = f"{account}_{stamp}_{platform}_"
    safe = safe_title_component(title, prefix, segment_no=segment_no, folder=folder)
    return f"{prefix}{safe}_{segment_label(segment_no)}.mp4"


def publish_media(candidate: Path, final: Path, identity: tuple[int, int]) -> None:
    publish_new(candidate, final, expected_id=identity)
    if file_identity(final) != identity:
        raise ValueError("確定後の媒体実体が一致しません")
