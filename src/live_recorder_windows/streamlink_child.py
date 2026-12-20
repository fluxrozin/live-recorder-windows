"""Restricted Streamlink subprocess entry."""

import logging
import os
import shutil
import sqlite3
import sys
import threading
import time
from contextlib import ExitStack, nullcontext
from urllib.parse import urlsplit

from requests.adapters import HTTPAdapter
from streamlink import Streamlink
from streamlink import logger as sl_logger
from streamlink.stream.hls import HLSStream

from .stream_quality import QUALITY_MARKER, select_stream


class LoopbackAdapter(HTTPAdapter):
    def __init__(self, port: int):
        super().__init__()
        self.port = port

    def send(self, request, **kwargs):
        parts = urlsplit(request.url)
        if (parts.scheme != "http" or parts.hostname != "127.0.0.1" or parts.port != self.port
                or parts.username or parts.password):
            raise ValueError("Local fixture attempted an external connection")
        return super().send(request, **kwargs)


def _dash_exit(exc):
    from .instagram_trial import DenialPending, LedgerUnavailable, ReauthRequired, TrialHalt

    if isinstance(exc, TrialHalt):
        return exc.code
    if isinstance(exc, ReauthRequired):
        return 41
    if isinstance(exc, LedgerUnavailable):
        reason = "ledger_unavailable"
        if isinstance(exc, DenialPending):
            reason = "denial_pending"
        elif isinstance(exc.__cause__, sqlite3.Error):
            code = getattr(exc.__cause__, "sqlite_errorcode", 0) & 255
            reason = "ledger_busy" if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) else "ledger_sqlite"
        sl_logger.root.error(reason)
        return 47
    return 50


def _mux_eof(process):
    # close() は FFmpeg を強制終了するため、自然な出力終端を観測した時点だけで分類する。
    code = process.poll() if process is not None else None
    return "mux_eof_pending" if code is None else "mux_failed" if code else "mux_eof"


class DashAdapter(LoopbackAdapter):
    def __init__(self, port, prefix, budget, maximum, expires, *, trial=None, hosts=(), abort=None):
        super().__init__(port)
        self.prefix = prefix
        self.budget = budget
        self.maximum = maximum
        self.expires = expires
        self.trial = trial
        self.hosts = hosts
        self.abort = abort
        if trial:
            # アダプター専用のプール。接続取得・応答待ちは共有DBを占有しない。
            from http.client import HTTPResponse

            from urllib3.connection import HTTPConnection, HTTPSConnection
            from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

            generation = trial.generation
            bid = prefix.strip("/")
            # urllib3 の応答変換・Requests の Cookie 処理より前。映像と音声は別スレッド。
            callbacks = self._callbacks = threading.local()

            class CheckedResponse(HTTPResponse):
                def begin(self):
                    super().begin()
                    callbacks.received(self.status, self.getheader("Retry-After", ""))

            class CheckedSend:
                response_class = CheckedResponse

                def send(self, data):
                    if self.sock is None:
                        self.connect()
                    with ExitStack() as cleanup:
                        def prepare():
                            if port is None:
                                check_media_url_for_send()
                            sock = self.sock
                            previous = sock.gettimeout()
                            cleanup.callback(lambda: sock.settimeout(previous) if self.sock is sock else None)
                            sock.settimeout(1)

                        # ソケット準備後に拒否・共有許可・両時計を一緒に最終照合する。
                        with trial.sending(generation, bid, validate=prepare):
                            super().send(data)

            def check_media_url_for_send():
                # _send で照合済みのURLを使用。直前の世代・配信ID・期限は trial.sending が再確認する。
                if not getattr(callbacks, "sample", False):
                    from .instagram_trial import require_live

                    require_live()

            class LocalConnection(CheckedSend, HTTPConnection):
                pass

            class MediaConnection(CheckedSend, HTTPSConnection):
                pass

            class LocalPool(HTTPConnectionPool):
                ConnectionCls = LocalConnection

            class MediaPool(HTTPSConnectionPool):
                ConnectionCls = MediaConnection

            self.poolmanager.pool_classes_by_scheme = {"http": LocalPool, "https": MediaPool}

    def send(self, request, **kwargs):
        from .external import ExternalHeld
        from .instagram_trial import DenialPending

        try:
            return self._send(request, **kwargs)
        except DenialPending:
            # 別トラックが拒否を確定中。子全体を先に終了させない。
            raise
        except (ExternalHeld, ValueError) as exc:
            code = _dash_exit(exc)
            if self.trial and code in (50, 52):
                self.trial.stop()
            if self.abort:
                self.abort(code)
            raise

    def _send(self, request, **kwargs):
        from .external import ExternalHeld
        from .instagram_trial import (
            LedgerUnavailable,
            TrialHalt,
            check_media_url,
            denial_reason,
            require_live,
            retry_delay,
        )

        parts = urlsplit(request.url)
        if request.method != "GET" or request.body is not None:
            raise ExternalHeld("媒体要求が許可範囲外です")
        if self.port is None:
            if not self.trial:
                require_live()
            self.trial.check_sample(self.prefix.strip("/"), self.hosts)
            check_media_url(request.url, self.hosts)
        elif (parts.netloc != f"127.0.0.1:{self.port}" or parts.scheme != "http" or parts.query or parts.fragment
              or not parts.path.startswith(self.prefix) or "%" in parts.path or ".." in parts.path):
            raise ValueError("Unapproved DASH origin")
        for header in ("Cookie", "Authorization", "Proxy-Authorization", "Referer", "Host"):
            request.headers.pop(header, None)
        request.headers["Accept-Encoding"] = "identity"
        kwargs.update(verify=True, proxies={})
        response = None
        try:
            if self.trial:
                started = self.trial.charge("dash", bid=self.prefix.strip("/"))
                self.trial.check(self.prefix.strip("/"))
            else:
                try:
                    self.budget.reserve("instagram", maximum=self.maximum, seconds=86400, expires=self.expires)
                except ExternalHeld as exc:
                    if exc.budget_reason in {"lock", "expired", "cooldown", "clock", "limit"}:
                        sl_logger.root.error("local_budget_" + exc.budget_reason)
                    raise TrialHalt("ローカル試験枠を利用できません", 53) from None
            with self.trial.response_headers(started, dash=True) if self.trial else nullcontext() as received:
                if received:
                    self._callbacks.received = received
                    self._callbacks.sample = self.port is None
                try:
                    response = HTTPAdapter.send(self, request, **kwargs)
                finally:
                    if received:
                        self._callbacks.sample = False
                        del self._callbacks.received
                status = response.status_code
                if self.port is None and not (200 <= status < 300 or status in (401, 403, 429)):
                    raise TrialHalt("媒体要求が拒否されました", 43)
                length = response.headers.get("Content-Length", "")
                bounded = ("Transfer-Encoding" not in response.headers and length.isascii() and length.isdecimal()
                           and len(length) <= 10 and response.headers.get("Content-Encoding", "identity").lower() == "identity")
                inspect_body = bounded and 0 < int(length) <= 65536
                if received and (denial := received(status, response.headers.get("Retry-After", ""))):
                    # エラー本文も媒体予算内で読む。429 は本文を待たず、DASH の403は解除しない。
                    if status == 401 and inspect_body:
                        try:
                            self.trial.charge("media_bytes", int(length))
                            denial.reason = denial_reason(response.json()) or denial.reason
                        except (LedgerUnavailable, ValueError, OSError):
                            pass
                        if denial.reason == "rate_limited_429":
                            denial.delay = retry_delay(response.headers.get("Retry-After", ""))
                    code = {"instagram_expired": 41, "instagram_restricted": 43, "rate_limited_429": 45}[denial.reason]
                    raise TrialHalt("媒体取得を停止しました", code)
            if (self.trial and inspect_body
                    and (status >= 400 or "json" in response.headers.get("Content-Type", "").lower())):
                self.trial.charge("media_bytes", int(length))
                try:
                    reason = denial_reason(response.json())
                except (ValueError, OSError):
                    reason = None
                if reason == "rate_limited_429":
                    status = 429
                elif reason == "instagram_restricted":
                    status = 403
                elif reason == "instagram_expired":
                    status = 401
                if status not in (401, 403, 429):
                    return response
            if status in (401, 403, 429):
                code = {401: 41, 403: 43, 429: 45}[status]
                pause = retry_delay(response.headers.get("Retry-After", ""))
                if self.trial:
                    if code == 41:
                        self.trial.expire_media()
                    elif code == 45:
                        self.trial.rate_limited(pause)
                    else:
                        self.trial.restrict(started, require_commit=False)
                elif code == 45:
                    self.budget.cooldown("instagram", time.time() + pause)
                raise TrialHalt("媒体取得を停止しました", code)
            if self.trial:
                if not bounded:
                    raise ExternalHeld("媒体サイズを確認できません")
                self.trial.charge("media_bytes", int(length))
            return response
        except (ExternalHeld, ValueError):
            if response is not None:
                response.close()
            raise


def _copy_muxed_ts(content, output) -> None:
    """FFmpeg が連続出力する PES の途中を、停止時のファイル末尾にしない。"""
    packet_size = 188
    pending = bytearray()
    offset = 0
    while block := content.read(packet_size * 64):
        pending.extend(block)
        boundary = 0
        while offset + packet_size <= len(pending):
            if pending[offset] != 0x47:
                raise ValueError("Invalid MPEG-TS packet")
            # payload_unit_start_indicator。次の単位を確認するまで末尾を保留する。
            if pending[offset + 1] & 0x40:
                boundary = offset
            offset += packet_size
        if boundary:
            output.write(pending[:boundary])
            output.flush()
            del pending[:boundary]
            offset -= boundary
        if len(pending) > 16 * 1024 * 1024:
            raise ValueError("Missing MPEG-TS payload boundary")
    # 途中で切れた入力の最後の単位は完全性を確認できない。


class _DashWarnings(logging.Handler):
    """標準エラーへの書込前に固定語彙へ変換。例外・URL・要求情報は転送しない。"""

    def __init__(self, output):
        super().__init__(logging.WARNING)
        self.output = output

    def emit(self, record):
        try:
            text = record.getMessage()
        except Exception:
            text = ""
        track = "video" if text.startswith("video/") else "audio" if text.startswith("audio/") else "stream"
        reason = "warning"
        if " segment " in text and ": failed (" in text:
            reason = "segment_failed"
        elif " segment " in text and ": aborted" in text:
            reason = "segment_aborted"
        elif text.startswith("Sequence gap"):
            reason = "sequence_gap"
        elif text.startswith("No new segments"):
            reason = "no_new_segments"
        elif text.startswith("Failed to find matching DASH"):
            reason = "representation_missing"
        elif text.endswith(" manifest_reload_failed"):
            reason = "manifest_reload_failed"
        elif text in ("worker_failed", "denial_pending", "ledger_busy", "ledger_sqlite", "ledger_unavailable",
                      "local_budget_lock", "local_budget_expired", "local_budget_cooldown", "local_budget_clock",
                      "local_budget_limit",
                      "mux_eof_pending", "mux_eof", "mux_failed"):
            reason = text
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(record.created))
        level = "error" if record.levelno >= logging.ERROR else "warning"
        print(f"{stamp} [dash.{track}][{level}] {reason}", file=self.output, flush=True)


def copy_instagram(parameters: bytes, timeout: int, ffmpeg: str) -> None:
    # この子の診断専用出力は固定メッセージと開始時刻に限定する。
    diagnostics = sys.stderr
    sys.stderr = open(os.devnull, "w")
    sl_logger.root.handlers.clear()
    sl_logger.root.propagate = False
    sl_logger.root.setLevel(logging.WARNING)
    sl_logger.root.addHandler(_DashWarnings(diagnostics))
    threading.excepthook = lambda args: sl_logger.root.error("worker_failed")
    try:
        _copy_instagram(parameters, timeout, ffmpeg, diagnostics)
    except Exception:
        sl_logger.root.error("worker_failed")
        sys.exit(1)


def _copy_instagram(parameters: bytes, timeout: int, ffmpeg: str, diagnostics) -> None:
    import json
    from pathlib import Path

    from streamlink.stream.dash import DASHStream, DASHStreamReader, DASHStreamWriter
    from streamlink.stream.ffmpegmux import FFMPEGMuxer

    from .external import Budget, ExternalHeld
    from .instagram_trial import Trial, check_media_url

    broadcast_id, port, path, lock, maximum, expires, generation, manifest, hosts = json.loads(parameters)
    if manifest is not None:
        if port is not None or not generation:
            raise ValueError("Invalid DASH trial")
        check_media_url(manifest, hosts)
    elif type(port) is not int or not 0 < port < 65536:
        raise ValueError("Invalid local DASH port")
    budget = Budget(Path(path), lock_path=Path(lock) if lock else None)
    trial = Trial(path, generation) if generation else None
    if trial:
        try:
            if manifest is not None:
                trial.check_sample(broadcast_id, hosts)
            trial.check(broadcast_id)
        except ExternalHeld as exc:
            code = _dash_exit(exc)
            if code == 52:
                trial.stop()
            sys.exit(code)
    prefix = f"/{broadcast_id}/"

    class Writer(DASHStreamWriter):
        marked = False

        def write(self, segment, result, *data):
            if not self.marked and not segment.init and self.reader.mime_type.startswith("video/"):
                # Streamlink の動的 SegmentTimeline では available_at は区間終端。
                start = segment.available_at.timestamp() - segment.duration
                print(f"DASH_START={start:.6f}", file=diagnostics, flush=True)
                self.marked = True
            super().write(segment, result, *data)

    class Worker(DASHStreamReader.__worker__):
        def reload(self):
            try:
                return super().reload()
            except Exception:
                sl_logger.root.error("%s manifest_reload_failed", self.reader.mime_type)
                raise

    class Reader(DASHStreamReader):
        __worker__ = Worker
        __writer__ = Writer

    # MPD、再読込、各トラック、リダイレクトはすべて同じ制限を通る。
    session = Streamlink({"stream-timeout": timeout, "stream-segment-attempts": 1, "http-timeout": timeout,
                          "ffmpeg-ffmpeg": ffmpeg, "ffmpeg-fout": "mpegts"})
    session.http.trust_env = False
    adapter = DashAdapter(port, prefix, budget, maximum, expires, trial=trial, hosts=hosts, abort=os._exit)
    session.http.mount("http://", adapter)
    session.http.mount("https://", adapter)
    available = DASHStream.parse_manifest(session, manifest or f"http://127.0.0.1:{port}{prefix}live.mpd")
    pairs = [s for s in available.values() if s.mpd.type == "dynamic" and s.video_representation and s.audio_representation]
    if not pairs or not FFMPEGMuxer.is_usable(session):
        raise ValueError()
    stream = max(pairs, key=lambda s: (s.video_representation.height or 0, s.video_representation.bandwidth,
                                      s.audio_representation.bandwidth))
    stream.__reader__ = Reader
    with stream.open() as content:
        _copy_muxed_ts(content, sys.stdout.buffer)
        sl_logger.root.warning(_mux_eof(content.process))


def _configure_logging(level: str) -> None:
    """stderr の各行へ発生時刻を付ける。親は警告・エラー行を録画の区間と結び付けてログへ残す。"""
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    sl_logger.basicConfig(
        stream=sys.stderr, level=level, format="{asctime} [{name}][{levelname}] {message}",
        datefmt="%Y-%m-%dT%H:%M:%S%z", style="{",
    )


def copy_local_fixture(url: str, timeout: int) -> None:
    _configure_logging("warning")
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname != "127.0.0.1" or not parts.port:
        raise ValueError("Unsupported local fixture source")
    session = Streamlink({"stream-timeout": timeout, "stream-segment-attempts": 1, "http-timeout": timeout})
    session.http.trust_env = False
    session.http.mount("http://", LoopbackAdapter(parts.port))
    session.http.mount("https://", LoopbackAdapter(parts.port))
    with HLSStream(session, url).open() as content:
        shutil.copyfileobj(content, sys.stdout.buffer, length=65536)


def _copy_selected(available: dict, quality: str) -> None:
    stream, selected = select_stream(available, quality)
    if stream is None:
        raise ValueError("No allowed Streamlink quality")
    # stdout は媒体専用。親に渡すのは既知の品質名だけで、強制終了前にも読み取れるようにする。
    if selected:
        print(QUALITY_MARKER + selected, file=sys.stderr, flush=True)
    with stream.open() as content:
        shutil.copyfileobj(content, sys.stdout.buffer, length=65536)


def copy_twitcasting(url: str, movie_id: str, quality: str, timeout: int) -> None:
    _configure_logging("warning")
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "twitcasting.tv":
        raise ValueError("Unsupported source")
    session = Streamlink({
        "stream-timeout": timeout, "stream-segment-attempts": 1, "http-timeout": timeout,
    })
    session.http.trust_env = False
    name, plugin_type, canonical = session.resolve_url(url, follow_redirect=False)
    if name != "twitcasting" or canonical != url or not plugin_type.__module__.startswith("streamlink.plugins."):
        raise ValueError("Unexpected Streamlink plugin")
    plugin = plugin_type(session, canonical)
    available = plugin.streams()
    if str(plugin.id) != movie_id:
        raise ValueError("Streamlink Movie ID mismatch")
    _copy_selected(available, quality)


def copy_tiktok(url: str, quality: str, timeout: int, stream_id: str = "", room_id: str = "") -> None:
    from .capture import same_tiktok_live

    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "www.tiktok.com" or not parts.path.startswith("/@") or not parts.path.endswith("/live"):
        raise ValueError("Unsupported TikTok source")
    _configure_logging("info")
    session = Streamlink({
        "stream-timeout": timeout, "stream-segment-attempts": 1, "http-timeout": timeout,
    })
    session.http.trust_env = False
    session.http.headers.update({"Referer": "https://www.tiktok.com/"})
    observed_room = None
    observed_stream = None

    def observe_room(response, **_):
        nonlocal observed_room, observed_stream
        address = urlsplit(response.url)
        if (address.scheme, address.netloc, address.path) == ("https", "www.tiktok.com", "/api-live/user/room"):
            try:
                payload = response.json()
                live_room = payload["data"]["liveRoom"] if payload["statusCode"] == 0 else {}
                room = live_room.get("roomId") or live_room.get("room_id")
                stream = live_room.get("streamId")
                observed_room = str(room) if room else None
                observed_stream = str(stream) if stream else None
            except (ValueError, KeyError, TypeError, AttributeError):
                observed_room = observed_stream = None
        return response

    session.http.hooks["response"].append(observe_room)
    name, plugin_type, canonical = session.resolve_url(url, follow_redirect=False)
    if name != "tiktok" or canonical != url or not plugin_type.__module__.startswith("streamlink.plugins."):
        raise ValueError("Unexpected Streamlink plugin")
    plugin = plugin_type(session, canonical)
    available = plugin.streams()
    if not available:
        raise ValueError(f"No allowed Streamlink quality (available=[], requested={quality})")
    plugin_id = str(plugin.id) if getattr(plugin, "id", None) else None
    if observed_stream and plugin_id != observed_stream:
        raise ValueError("TikTok Streamlink identity mismatch")
    if not same_tiktok_live(stream_id or None, room_id or None, plugin_id, observed_room):
        raise ValueError("TikTok Streamlink identity unavailable or mismatched")
    _copy_selected(available, quality)
