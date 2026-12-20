"""録画中のFLVのタグを追跡する。保存・確定や字幕時刻の計算とは独立。"""

import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import BinaryIO

logger = logging.getLogger("live_recorder_windows")

DIAGNOSE_SECONDS = 5
DISPLAY_SECONDS = 10
RECHECK_SECONDS = 20


@dataclass
class _Track:
    timestamp: int | None = None
    tick: float = 0
    wall: float = 0
    elapsed_ms: int = 0
    regular: int = 0

    def advance(self, timestamp: int, now: float, wall: float) -> None:
        if timestamp == self.timestamp:
            return
        # 頻度が分からないうちや低フレームレート、時刻リセットの直後は判定しない。
        delta = (timestamp - self.timestamp) % (1 << 32) if self.timestamp is not None else 0
        if not 0 < delta <= 1000:
            self.regular = 0
            # 正方向の飛びは加算しない。逆行・初期化では以前の時刻を根拠にしない。
            if self.timestamp is None or timestamp < self.timestamp:
                self.elapsed_ms = 0
        else:
            self.regular = min(5, self.regular + 1)
            self.elapsed_ms += delta
        self.timestamp, self.tick, self.wall = timestamp, now, wall


def _frame(kind: int, prefix: bytes, length: int) -> bool:
    """初期化情報、終了通知、メタデータを進捗に数えない。"""
    if not length:
        return False
    if kind == 8:
        if prefix[0] >> 4 != 10:
            raise ValueError
        return length > 2 and prefix[1] == 1  # AAC
    if kind != 9 or length <= 5 or prefix[0] & 0x70 == 0x50:
        return False
    if prefix[0] & 0x80:  # Enhanced FLV。CodedFrames / CodedFramesX
        if prefix[1:5] not in (b"hvc1", b"avc1"):
            raise ValueError
        return prefix[0] & 15 in (1, 3)
    if prefix[0] & 15 not in (7, 12):
        raise ValueError
    return prefix[1] == 1  # AVC / HEVC


class FlvMonitor:
    def __init__(
        self, source: BinaryIO, session: str, attempt: str, timeout: float,
        recheck: Callable[[threading.Event], bool | None] | None,
    ):
        self.source = source
        self.context = f"session={session} attempt={attempt}"
        self.timeout = max(RECHECK_SECONDS, timeout)
        self.recheck = recheck
        self.offset = 0
        self.enabled = True
        self.av_progress = False
        self.video = _Track()
        self.audio = _Track()
        self.missing: _Track | None = None
        self.probe: Future | None = None
        self.cancel = threading.Event()
        self.confirmed: bool | None = None
        self.final_check = False
        self.started = 0.0
        self.last_check = float("-inf")

    def cancel_probe(self) -> None:
        # 媒体確定・録画終了は応答を待たない。サービス停止時の回収は別に行う。
        self.cancel.set()
        self.probe = None

    def _start_probe(self, stop) -> None:
        check = self.recheck
        if check is None:
            return
        self.cancel = cancel = threading.Event()
        self.probe = future = Future()

        def run() -> None:
            try:
                result = None if cancel.is_set() else check(cancel)
            except Exception:
                result = None
            future.set_result(result)

        thread = threading.Thread(target=run, name="flv-check", daemon=True)
        start = getattr(stop, "start_flv_probe", None)
        if start is None:
            thread.start()
        elif not start(thread, cancel):
            self.cancel_probe()

    def _read(self, size: int, now: float, wall: float) -> None:
        # 子の出力ハンドルとは別の読み取り位置。末尾が書きかけのときは次回続きを確認する。
        if not self.offset:
            if size < 9:
                return
            self.source.seek(0)
            header = self.source.read(9)
            if header[:4] != b"FLV\x01" or header[4] & 5 != 5:
                self.enabled = False
                return
            start = int.from_bytes(header[5:9], "big")
            if not 9 <= start <= 65536:
                raise ValueError
            self.offset = start + 4
        # 急なまとめ書きや破損入力で、停止・容量の監視を占有しない。
        for _ in range(2048):
            if self.offset + 15 > size:
                return
            self.source.seek(self.offset)
            tag = self.source.read(16)
            length = int.from_bytes(tag[1:4], "big")
            end = self.offset + 15 + length
            if end > size:
                return
            self.source.seek(end - 4)
            if int.from_bytes(self.source.read(4), "big") != length + 11:
                raise ValueError
            self.offset = end
            if _frame(tag[0], tag[11:], length):
                timestamp = int.from_bytes(tag[4:7], "big") | tag[7] << 24
                track = self.video if tag[0] == 9 else self.audio
                track.advance(timestamp, now, wall)
        raise ValueError

    def poll(self, size: int, now: float, wall: float, stop) -> str | None:
        """片方だけが進む場合に限り診断。復旧の見込みが確認できた長時間停止だけを返す。"""
        if not self.enabled:
            return None
        try:
            self._read(size, now, wall)
        except (OSError, ValueError, IndexError):
            self.enabled = False
            logger.info("FLV個別監視を終了し書込量の監視を継続 %s", self.context)
        if not self.enabled:
            self.cancel_probe()
            stop.track_wait = None
            return None
        # 相手が進んだ時点からの増分だけを見る。低ビットレートのまとめ書きも許容する。
        if self.video.tick == now:
            self.audio.elapsed_ms = 0
        if self.audio.tick == now:
            self.video.elapsed_ms = 0
        if self.missing and self.missing.tick != self.started:
            name = "映像" if self.missing is self.video else "音声"
            logger.info("%s受信再開 %s 停止時間=%.1f秒", name, self.context, now - self.started)
            self.missing = None
            self.cancel_probe()
            self.confirmed = None
            self.final_check = False
        track, peer = (self.video, self.audio) if self.video.tick < self.audio.tick else (self.audio, self.video)
        if min(track.regular, peer.regular) >= 5 and peer.tick - track.tick < DIAGNOSE_SECONDS:
            self.av_progress = True
        age = min(now - track.tick, peer.elapsed_ms / 1000)
        if min(track.regular, peer.regular) < 5:
            # もう一方の時刻が飛んでも停止側は復帰していない。再び安定するまで照合は保留。
            if self.missing is not track or not peer.elapsed_ms:
                stop.track_wait = None
            return None
        if age < DIAGNOSE_SECONDS:
            stop.track_wait = None
            return None
        name = "映像" if track is self.video else "音声"
        if self.missing is None:
            self.missing = track
            self.started = track.tick
            logger.info("%s受信の停滞を検出 %s", name, self.context)
        phase = "waiting_video" if track is self.video else "waiting_audio"
        stop.track_wait = (phase, track.wall) if age >= DISPLAY_SECONDS else None
        if age < RECHECK_SECONDS or now - peer.tick > 3 or not self.recheck or stop.is_set():
            return None
        # 受信、停止、容量監視を続けたまま同じ配信か確認する。復帰した場合は結果を使わない。
        # 長い待機では期限時にも再照合する。各停止で最大2回、共有枠がない場合は受信を続ける。
        due = age >= self.timeout
        needs_check = self.confirmed is None or (due and not self.final_check)
        if self.probe is None and needs_check and now - self.last_check >= RECHECK_SECONDS:
            self.final_check = due
            self.confirmed = None
            try:
                self._start_probe(stop)
                if self.probe is None:
                    return None
            except RuntimeError:
                self.cancel_probe()
                self.recheck = None
                logger.info("配信再確認を開始できないため受信を継続 %s", self.context)
                return None
            self.last_check = now
            logger.info("%s受信待ちで配信再確認 %s 停滞=%.1f秒", name, self.context, age)
        if self.probe is not None and self.probe.done():
            result = self.probe.result()
            self.confirmed = result is True
            if result is False:
                self.final_check = True  # 終了・別配信・予算切れは同じ停滞中に再照合しない。
            self.probe = None
            logger.info("%s受信待ちの配信再確認 %s 復旧候補=%s", name, self.context, self.confirmed)
        if self.confirmed and due and now - self.last_check < RECHECK_SECONDS and not stop.is_set():
            return "video_stall_timeout" if track is self.video else "audio_stall_timeout"
        return None
