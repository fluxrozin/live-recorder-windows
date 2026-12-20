"""TikTok LIVE アダプター：公開room API監視・TikTokLive独立コメント・Streamlink品質写像（要求§4.1）。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import sqlalchemy as sa

from . import health
from .capture import (
    Broadcast,
    Comment,
    compare_tiktok_live,
    ensure_broadcast,
    live_recheck_decision,
    recheck_stop_log_level,
    same_tiktok_live,
    stored_broadcast,
)
from .database import broadcasts, comments, sessions
from .external import Budget, ExternalHeld
from .logs import redact_diagnostic
from .retry_budget import budget_owner_key, get_budget, record_backoff, record_gap, reserve_attempt
from .workers import ServiceSelectorLoop

logger = logging.getLogger("live_recorder_windows")

ROOM_API_URL = "https://www.tiktok.com/api-live/user/room"
ROOM_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:157.0) Gecko/20100101 Firefox/157.0"
USER_NOT_FOUND_REASON = "user_not_found"
USER_NOT_FOUND_CODE = 19881007
MONITOR_SCOPE = "tiktok:public-room-api"
EULER_SIGN_SCOPE = "tiktok:euler-sign"
MONITOR_MAX_PER_MIN = 10
EULER_WINDOW_SECONDS = 60
EULER_CONSERVATIVE_LIMIT = 10
MAX_PRE_VERIFY_BUFFER = 200
_ROOM_GAP_LOCK = threading.Lock()
_LAST_ROOM_REQUEST_AT = 0.0

# Streamlink 8.6.3 TikTok プラグインの実ストリーム名（ao 音声のみへ落下させない）
TIKTOK_QUALITY = {
    "best": "best",
    "high": "h264_hd,h265_hd,h264_sd,h265_sd,h264_ld,h265_ld",
    "medium": "h264_sd,h265_sd,h264_ld,h265_ld",
}


@dataclass(frozen=True)
class TikTokProbe:
    state: str  # LIVE / OFFLINE / UNKNOWN / ERROR / RESTRICTED
    stream_id: str | None = None
    room_id: str | None = None
    title: str = ""
    started_at: str | None = None
    reason: str = ""
    http_status: int | None = None
    retry_after: float | None = None
    backoff: bool = False

    def as_broadcast(self, account: str, streamer_id: int | None = None) -> Broadcast | None:
        identifier = self.stream_id or self.room_id
        if self.state != "LIVE" or identifier is None:
            return None
        return Broadcast(
            "tiktok", account, identifier, self.title, room_id=self.room_id, streamer_id=streamer_id,
            platform_started_at=self.started_at, id_kind="stream" if self.stream_id else "room",
        )


def _clean_id(value: Any) -> str | None:
    if type(value) not in {int, str} or (type(value) is int and value <= 0):
        return None
    text = str(value).strip()
    return text if text != "0" and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", text) else None


def _extract_stream_id(live_room: dict) -> str | None:
    """公開room APIのliveRoomから実在するStream IDのみ抽出する（roomIdは絶対に代用しない）。"""
    for key in ("streamId", "stream_id", "stream_id_str"):
        candidate = _clean_id(live_room.get(key))
        if candidate:
            return candidate
    for container_key in ("streamData", "hevcStreamData"):
        container = live_room.get(container_key)
        if not isinstance(container, dict):
            continue
        pull = container.get("pull_data")
        raw_stream_data = pull.get("stream_data") if isinstance(pull, dict) else None
        if isinstance(raw_stream_data, str) and raw_stream_data.strip().startswith("{"):
            try:
                parsed = json.loads(raw_stream_data)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                common = parsed.get("common")
                if isinstance(common, dict):
                    for key in ("stream_id", "stream_id_str", "streamId"):
                        candidate = _clean_id(common.get(key))
                        if candidate:
                            return candidate
    return None


def parse_room_response(account: str, status_code: int, content_type: str, raw_body: bytes) -> TikTokProbe:
    """公開room APIの応答を要求§4.1.2の契約で判定する（HTTPステータスを本文解析前に判定）。"""
    if status_code == 429:
        return TikTokProbe("UNKNOWN", reason="rate_limited_429", http_status=429, backoff=True)
    if status_code == 403:
        return TikTokProbe("UNKNOWN", reason="http_403_unconfirmed", http_status=403, backoff=True)
    if status_code >= 500:
        return TikTokProbe("ERROR", reason=f"http_{status_code}", http_status=status_code, backoff=True)
    if status_code != 200:
        return TikTokProbe("UNKNOWN", reason=f"http_{status_code}", http_status=status_code, backoff=True)
    if not raw_body or len(raw_body) > 2_000_000 or "json" not in (content_type or "").lower():
        return TikTokProbe("ERROR", reason="invalid_content_type_or_empty", http_status=200, backoff=True)
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return TikTokProbe("ERROR", reason="invalid_json", http_status=200, backoff=True)
    if not isinstance(payload, dict):
        return TikTokProbe("ERROR", reason="unexpected_payload_type", http_status=200, backoff=True)

    data = payload.get("data")
    if not isinstance(data, dict):
        # 不存在・未配信・配信資格なしをこのAPIは区別しない。data 欠落だけでは状態不明のまま。
        if payload.get("statusCode") == USER_NOT_FOUND_CODE and payload.get("message") == USER_NOT_FOUND_REASON:
            return TikTokProbe("UNKNOWN", reason=USER_NOT_FOUND_REASON, http_status=200, backoff=True)
        return TikTokProbe("UNKNOWN", reason="missing_data_object", http_status=200, backoff=True)
    live_room = data.get("liveRoom")
    if not isinstance(live_room, dict):
        user_info = data.get("user")
        if isinstance(user_info, dict) and user_info.get("roomId") in ("", "0", None):
            return TikTokProbe("OFFLINE", reason="no_active_room", http_status=200)
        return TikTokProbe("UNKNOWN", reason="missing_live_room", http_status=200, backoff=True)

    status = live_room.get("status")
    if type(status) is not int:
        return TikTokProbe("UNKNOWN", reason="invalid_room_status", http_status=200)
    stream_id_str = _extract_stream_id(live_room)
    user = data.get("user")
    room_id_str = _clean_id(live_room.get("roomId")) or _clean_id(live_room.get("id"))
    if room_id_str is None and isinstance(user, dict):
        room_id_str = _clean_id(user.get("roomId"))
    title = live_room.get("title") if isinstance(live_room.get("title"), str) else ""
    start_ts = live_room.get("startTime")
    started_at = None
    if type(start_ts) in {int, float} and 0 < start_ts < 253_402_300_800:
        try:
            started_at = datetime.fromtimestamp(start_ts, UTC).isoformat()
        except (OSError, OverflowError):
            pass

    if status == 2:
        # 要求§4.1.2（改定）: status==2 で Stream ID を優先し、欠落時は有効な roomId へフォールバックして LIVE とする。
        effective_id = stream_id_str or room_id_str
        if not effective_id:
            return TikTokProbe("UNKNOWN", title=title, reason="live_without_stream_id", http_status=200, backoff=False)
        has_stream_data = isinstance(live_room.get("streamData"), dict) or isinstance(live_room.get("hevcStreamData"), dict)
        if not stream_id_str or not has_stream_data:
            logger.info(
                "tiktok room status=2 structure account=%s has_stream_id=%s has_room_id=%s has_stream_data=%s",
                account, bool(stream_id_str), bool(room_id_str), has_stream_data,
            )
        return TikTokProbe("LIVE", stream_id=stream_id_str, room_id=room_id_str, title=title, started_at=started_at, http_status=200)
    if status == 4:
        return TikTokProbe("OFFLINE", stream_id=stream_id_str, room_id=room_id_str, reason="status_4_ended", http_status=200)
    if status in {1, 3}:
        # 要求§4.1.2: 1/3 は配信中にも終了にもしない（開いている録画を止めない）。正常遷移のためバックオフしない。
        return TikTokProbe("UNKNOWN", stream_id=stream_id_str, room_id=room_id_str, reason=f"status_{status}_ambiguous", http_status=200, backoff=False)
    return TikTokProbe("UNKNOWN", reason=f"unknown_status_{status}", http_status=200, backoff=False)


def _wait_room_gap(min_gap_seconds: float, stop: threading.Event | None = None) -> None:
    """TikTok公開room APIの連続バーストを防ぐためプロセス内で最小間隔を直列化する。"""
    global _LAST_ROOM_REQUEST_AT
    gap = max(0.0, float(min_gap_seconds))
    with _ROOM_GAP_LOCK:
        now = time.monotonic()
        if gap > 0 and _LAST_ROOM_REQUEST_AT > 0:
            wait = (_LAST_ROOM_REQUEST_AT + gap) - now
            if wait > 0:
                if stop is not None:
                    stop.wait(wait)
                else:
                    time.sleep(wait)
        _LAST_ROOM_REQUEST_AT = time.monotonic()


def probe_room(
    http: httpx.Client, budget: Budget, account: str, settings: dict, *, expires: float,
    stop: threading.Event | None = None, cancel: threading.Event | None = None,
) -> TikTokProbe:
    # 定期監視レートは MonitorScheduler._loop 側で tiktok_monitor_rate（既定8回/分）に従い、
    # 共有枠はサービス上限（MONITOR_MAX_PER_MIN=10回/分）で管理して手動確認・インスタント録画の余裕を確保する。
    budget.reserve(MONITOR_SCOPE, maximum=MONITOR_MAX_PER_MIN, seconds=60.0, expires=expires)
    min_gap = float(settings.get("monitoring", {}).get("tiktok_min_gap_seconds", 3.0))
    _wait_room_gap(min_gap, stop=cancel if cancel is not None else stop)
    if (stop is not None and stop.is_set()) or (cancel is not None and cancel.is_set()):
        raise ExternalHeld("TikTok配信確認は停止要求により中止されました")
    policy = settings["monitoring"]["http"]
    read, connect = policy["read_timeout_seconds"], policy["connect_timeout_seconds"]
    if cancel is not None:
        read, connect = min(read, 5), min(connect, 5)
    response = http.get(
        ROOM_API_URL,
        params={"aid": 1988, "sourceType": 54, "staleTime": 600000, "uniqueId": account.lower()},
        headers={"User-Agent": ROOM_UA, "Accept": "*/*", "Referer": f"https://www.tiktok.com/@{account.lower()}/live"},
        timeout=httpx.Timeout(read, connect=connect),
    )
    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After", "")
        wait = int(retry_after) if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 6 else 60
        budget.cooldown(MONITOR_SCOPE, time.time() + max(5, min(wait, 600)))
    elif response.status_code == 403:
        # 403は共有クールダウンで他タスクまで閉塞させず、汚染Cookieのみ破棄する（要求§4.1.2）。
        http.cookies.clear()
    return parse_room_response(account, response.status_code, response.headers.get("Content-Type", ""), response.content)


class TikTokCommentBuffer:
    """接続世代ごとの同一性確認前コメント一時保留（要求§4.1.3）。"""

    def __init__(self, expected_stream_id: str | None, expected_room_id: str | None = None, limit: int = MAX_PRE_VERIFY_BUFFER):
        self.expected_stream_id = expected_stream_id
        self.expected_room_id = expected_room_id
        self.limit = limit
        self.verified = False
        self.rejected = False
        self.dropped = 0
        self._buffer: list[Comment] = []

    def verify(self, observed_stream_id: str | None, observed_room_id: str | None = None) -> bool:
        """同種識別子で照合。両方が取得できた場合はいずれかの不一致を他方の一致で打ち消さない。"""
        if self.rejected:
            return False
        if same_tiktok_live(self.expected_stream_id, self.expected_room_id, observed_stream_id, observed_room_id):
            self.verified = True
            return True
        if ((self.expected_room_id and observed_room_id and observed_room_id != self.expected_room_id)
                or (self.expected_stream_id and observed_stream_id and observed_stream_id != self.expected_stream_id)):
            self.rejected = True
            self.dropped += len(self._buffer)
            self._buffer.clear()
        return False

    def push(self, comment: Comment) -> list[Comment]:
        if self.rejected:
            self.dropped += 1
            return []
        if self.verified:
            return [comment]
        if len(self._buffer) >= self.limit:
            self.dropped += 1
            return []
        self._buffer.append(comment)
        return []

    def flush_verified(self) -> list[Comment]:
        if not self.verified:
            return []
        items = list(self._buffer)
        self._buffer.clear()
        return items


def _parse_tiktok_timestamp(raw_ts: Any) -> datetime | None:
    if not isinstance(raw_ts, (int, float)) or raw_ts <= 1_500_000_000:
        return None
    ts = float(raw_ts)
    if ts > 10**14:
        ts /= 1_000_000.0
    elif ts > 10**11:
        ts /= 1000.0
    try:
        return datetime.fromtimestamp(ts, UTC)
    except (OSError, OverflowError, ValueError):
        return None


def _comment_from_event(event: Any) -> Comment:
    """TikTokLive 7.x CommentEvent（common / content / user）から存在する実在フィールドのみ抽出する。"""
    common = getattr(event, "common", None)
    user = getattr(event, "user", None)
    raw_msg_id = getattr(common, "msg_id", None) if common is not None else None
    msg_id = str(raw_msg_id) if raw_msg_id not in (None, "", 0, "0") else f"tt_{uuid4().hex}"
    posted_at = _parse_tiktok_timestamp(getattr(common, "create_time", None) if common is not None else None)
    uid = (
        getattr(user, "display_id", None)
        or getattr(user, "unique_id", None)
        or (str(getattr(user, "id", 0)) if getattr(user, "id", 0) else None)
    )
    nick = getattr(user, "nickname", None) or getattr(user, "nick_name", None)
    body = str(getattr(event, "content", None) or getattr(event, "comment", "") or "")
    return Comment(
        event_id=msg_id,
        body=body,
        author=nick or uid or "",
        received_at=datetime.now(UTC),
        posted_at=posted_at,
        author_id=uid,
        author_name=nick,
    )


@dataclass(frozen=True)
class CommentBoundary:
    """照合に使うコメントの識別子と時刻。"""

    event_id: str
    posted_at: datetime | None
    received_at: datetime


@dataclass(frozen=True)
class BoundaryVerdict:
    """切断区間の照合結果。none は欠損なし、confirmed は重なった区間、unknown は境界不足。"""

    result: str
    started_at: datetime | None = None
    ended_at: datetime | None = None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def assess_comment_disconnect(
    drop_at: datetime, resume_at: datetime, rows: list[CommentBoundary],
) -> BoundaryVerdict:
    """再接続後のコメントが、切断前の境界まで届いているかを照合する。

    同じコメントか、それ以前の投稿時刻が届いていれば欠損なし。
    前後の投稿時刻が切断中の区間と重なれば、その重なりだけを確定欠損にする。
    片側の投稿時刻が無ければ確定せず、未確認の区間として返す。
    切断の前後にコメントが無ければ欠損にしない。
    """
    drop_at = _as_utc(drop_at)
    resume_at = _as_utc(resume_at)
    if resume_at < drop_at:
        return BoundaryVerdict("unknown", drop_at, resume_at)
    normalized = [
        CommentBoundary(
            item.event_id,
            _as_utc(item.posted_at) if item.posted_at is not None else None,
            _as_utc(item.received_at),
        )
        for item in rows
    ]
    before = [item for item in normalized if item.received_at <= drop_at]
    arrived = [item for item in normalized if item.received_at >= resume_at]
    if not before and not arrived:
        return BoundaryVerdict("none")
    prev = max(before, key=lambda item: (item.posted_at or item.received_at, item.received_at), default=None)
    if prev is not None and any(item.event_id == prev.event_id for item in arrived):
        return BoundaryVerdict("none")
    posted = [item for item in arrived if item.posted_at is not None]
    if prev is None or prev.posted_at is None or not posted:
        return BoundaryVerdict("unknown", drop_at, resume_at)
    if any(item.posted_at <= prev.posted_at for item in posted):
        return BoundaryVerdict("none")
    earliest = min(item.posted_at for item in posted)
    start = max(prev.posted_at, drop_at)
    end = min(earliest, resume_at)
    if start < end:
        return BoundaryVerdict("confirmed", start, end)
    covering = [item.posted_at for item in posted if item.posted_at >= drop_at]
    if not covering:
        return BoundaryVerdict("unknown", drop_at, resume_at)
    cover_end = min(min(covering), resume_at)
    if drop_at < cover_end:
        return BoundaryVerdict("confirmed", drop_at, cover_end)
    return BoundaryVerdict("none")


def explicit_age_restriction(exc: BaseException) -> bool:
    """AgeRestrictedError の型名だけでは年齢制限にしない。応答の明示根拠があるときだけ真。"""
    if type(exc).__name__ != "AgeRestrictedError":
        return False
    message = str(exc).strip()
    lowered = message.lower()
    if not message or lowered in {"agerestrictederror", "age restricted", "age_restricted"} or "request params error" in lowered:
        return False
    structured = getattr(exc, "response", None)
    if isinstance(structured, dict):
        prompts = str(structured.get("prompts", "")).lower()
        if "request params error" in prompts:
            return False
        if structured.get("age_restricted") is True:
            return True
    return "age" in lowered and "restrict" in lowered


def collect_tiktok_comments(
    broadcast: Broadcast, save, deadline: float, stop: threading.Event, *,
    budget: Budget, expires: float, api_key: str | None, settings: dict,
    expected_room_id: str | None = None, client_factory=None,
    current_identity: Callable[[], Broadcast] | None = None,
    engine=None, session_id: str | None = None, mode: str | None = None,
    broadcast_id: int | None = None,
) -> dict[str, Any]:
    """TikTokLive 7.x による独立コメント収集（遅延import・同一性照合・Euler予算計上・有限指数バックオフ再接続）。"""
    stats: dict[str, Any] = {"state": "failed", "received": 0, "dropped": 0, "reconnects": 0, "reason": "unstarted"}
    tt_cfg = settings["comments"]["tiktok"]
    connect_timeout = float(tt_cfg["connect_timeout_seconds"])
    delay = float(tt_cfg["retry_initial_delay_seconds"])
    max_delay = float(tt_cfg["retry_max_delay_seconds"])
    max_reconnects = int(settings["recording"]["reconnect_max_attempts"])
    attempts = 0

    def _load_boundaries() -> list[CommentBoundary]:
        if engine is None or not session_id:
            return []
        with engine.connect() as connection:
            rows = connection.execute(
                sa.select(comments.c.event_id, comments.c.posted_at, comments.c.received_at)
                .where(comments.c.session_id == session_id)
            ).all()
        loaded: list[CommentBoundary] = []
        for row in rows:
            try:
                received = datetime.fromisoformat(row.received_at)
            except (TypeError, ValueError):
                continue
            posted = None
            if row.posted_at:
                try:
                    posted = datetime.fromisoformat(row.posted_at)
                except ValueError:
                    posted = None
            loaded.append(CommentBoundary(str(row.event_id), posted, received))
        return loaded

    def _span_key(started: datetime | None, ended: datetime | None) -> tuple[str, str]:
        def _iso(value: datetime | None) -> str:
            return value.isoformat() if isinstance(value, datetime) else ""
        return _iso(started), _iso(ended)

    def _remember_unknown(verdict: BoundaryVerdict, window: tuple[datetime | None, datetime | None]) -> None:
        key = _span_key(*window)
        started = verdict.started_at.isoformat() if verdict.started_at else (key[0] or datetime.now(UTC).isoformat())
        ended = verdict.ended_at.isoformat() if verdict.ended_at else (key[1] or started)
        spans = stats.get("open_unknown")
        if not isinstance(spans, dict):
            spans = {}
            stats["open_unknown"] = spans
        spans[key] = {"started_at": started, "ended_at": ended}

    def _drop_span(window: tuple[datetime | None, datetime | None]) -> None:
        spans = stats.get("open_unknown")
        if isinstance(spans, dict):
            spans.pop(_span_key(*window), None)

    def _apply_verdict(verdict: BoundaryVerdict, window: tuple[datetime | None, datetime | None]) -> None:
        if verdict.result == "confirmed":
            stats["state"] = "partial"
            stats["reason"] = "disconnected"
            _drop_span(window)
            if engine is None or session_id is None:
                return
            record_gap(
                engine, session_id=session_id, job_kind="comment", gap_kind="confirmed",
                reason="tiktok_comment:disconnect",
                started_at=verdict.started_at.isoformat() if verdict.started_at else None,
                ended_at=verdict.ended_at.isoformat() if verdict.ended_at else None,
            )
            return
        if verdict.result == "unknown":
            if stats["state"] != "partial":
                stats["state"] = "complete"
                stats["reason"] = "connected"
            _remember_unknown(verdict, window)
            return
        _drop_span(window)
        if stats["state"] != "partial":
            stats["state"] = "complete"
            stats["reason"] = "connected"

    def _settle_boundary(*, final: bool = False) -> None:
        """再接続後に保存済みのコメントと、切断前の最後のコメントを照合する。

        境界に届かないあいだは記憶だけ残し、同じ接続で後から届いたらその区間を捨てる。
        """
        if not stats.get("boundary_due"):
            return
        drop_raw = stats.get("drop_at")
        resume_raw = stats.get("resume_at")
        try:
            drop_at = datetime.fromisoformat(drop_raw) if isinstance(drop_raw, str) else None
            resume_at = datetime.fromisoformat(resume_raw) if isinstance(resume_raw, str) else None
        except ValueError:
            drop_at = resume_at = None
        window = (drop_at, resume_at)
        if drop_at is None or resume_at is None:
            verdict = BoundaryVerdict("unknown", drop_at, resume_at)
        else:
            verdict = assess_comment_disconnect(drop_at, resume_at, _load_boundaries())
        if verdict.result == "unknown" and not final:
            _remember_unknown(verdict, window)
            return
        stats["boundary_due"] = False
        stats.pop("pending_drop", None)
        stats.pop("drop_at", None)
        stats.pop("resume_at", None)
        _apply_verdict(verdict, window)

    def _signing_health(ok: bool, reason: str | None = None) -> None:
        if engine is not None:
            try:
                health.record(engine, "tiktok", "signing", ok, reason)
            except Exception:
                logger.debug("signature health record failed", exc_info=True)

    async def _run_once() -> bool:
        """1回の接続サイクルを実行する。再接続すべき一時切断なら True を返す。"""
        from TikTokLive import TikTokLiveClient
        from TikTokLive.events import CommentEvent, ConnectEvent, DisconnectEvent

        buf = TikTokCommentBuffer(broadcast.stream_id, expected_room_id or broadcast.room_id)
        web_kwargs = {"signer_kwargs": {"sign_api_key": api_key}} if api_key else None
        if client_factory is not None:
            client = client_factory(broadcast.account, web_kwargs)
        else:
            client = TikTokLiveClient(unique_id=broadcast.account, web_kwargs=web_kwargs)
        connected = asyncio.Event()
        disconnected = asyncio.Event()
        closing = False
        mismatch = False
        observed_stream = observed_room = None
        pending: list[Comment] = []
        batch_size = max(1, int(settings["comments"]["collection"]["queue_batch_size"]))
        queue_limit = max(batch_size, MAX_PRE_VERIFY_BUFFER)
        save_failures = 0
        save_after = 0.0

        def _queue(items: list[Comment]) -> None:
            count = min(len(items), queue_limit - len(pending))
            pending.extend(items[:count])
            if count < len(items):
                stats["dropped"] += len(items) - count
                stats["state"] = "partial"
                stats["reason"] = "comment_queue_overflow"

        def _flush(*, final: bool = False) -> None:
            nonlocal save_failures, save_after
            if not final and time.monotonic() < save_after:
                return
            # queue_batch_size は1回の保存上限。件数に達するまで画面とDBへ出さない待ちにはしない。
            while pending:
                batch = pending[:batch_size]
                try:
                    save(batch)
                except (OSError, sa.exc.SQLAlchemyError):
                    save_failures += 1
                    if final or save_failures >= 3:
                        stats["dropped"] += len(pending)
                        pending.clear()
                        stats["state"] = "partial"
                        stats["reason"] = "comment_save_failed"
                    else:
                        save_after = time.monotonic() + 0.2 * (2 ** save_failures)
                    return
                del pending[:len(batch)]
                save_failures = 0
                save_after = 0.0

        def _still_matches() -> bool:
            expected = current_identity() if current_identity is not None else broadcast
            return same_tiktok_live(
                expected.stream_id, expected.room_id or expected_room_id, observed_stream, observed_room,
            )

        async def _reject_connection() -> None:
            nonlocal mismatch, closing
            mismatch = True
            closing = True
            stats["state"] = "partial" if stats["state"] == "complete" else "failed"
            stats["reason"] = "identity_mismatch"
            await client.disconnect()

        @client.on(ConnectEvent)
        async def _on_connect(_event):
            nonlocal observed_stream, observed_room
            info = getattr(client, "room_info", None) or {}
            observed_stream = _clean_id(info.get("stream_id_str") or info.get("stream_id") or info.get("streamId"))
            observed_room = _clean_id(info.get("id_str") or info.get("id") or info.get("roomId") or info.get("room_id"))
            expected = current_identity() if current_identity is not None else broadcast
            buf.expected_stream_id = expected.stream_id
            buf.expected_room_id = expected.room_id or expected_room_id
            if buf.verify(observed_stream, observed_room):
                flushed = buf.flush_verified()
                if flushed:
                    _queue(flushed)
                    _flush()
                # 戻れた時点では確定しない。直後に届くコメントと切断前の境界を照合してから分ける。
                if stats.get("pending_drop"):
                    stats["end_notice"] = False
                    stats["boundary_due"] = True
                    stats["resume_at"] = datetime.now(UTC).isoformat()
                    stats["received_at_resume"] = int(stats.get("received") or 0)
                elif stats["state"] != "partial":
                    stats["state"] = "complete"
                    stats["reason"] = "connected"
                if hasattr(stop, "note_comment_progress"):
                    stop.note_comment_progress("active")
                logger.info("tiktok comment connected session=%s", session_id)
            else:
                logger.warning("tiktok comment identity mismatch session=%s", session_id)
                await _reject_connection()
            connected.set()

        @client.on(CommentEvent)
        async def _on_comment(event):
            if mismatch or (buf.verified and not _still_matches()):
                stats["dropped"] += 1
                if not mismatch:
                    await _reject_connection()
                return
            item = _comment_from_event(event)
            stats["received"] += 1
            ready = buf.push(item)
            if ready:
                _queue(ready)
                _flush()

        @client.on(DisconnectEvent)
        async def _on_disconnect(_event):
            connected.set()
            disconnected.set()
            # 停止処理と自分からの disconnect() は、収集中の切断ではない。
            if closing or stop.is_set():
                return
            if stats.get("boundary_due"):
                _settle_boundary(final=True)
            stats["pending_drop"] = True
            stats["drop_at"] = datetime.now(UTC).isoformat()

        ws_task = None
        try:
            # 監視で確認済みのRoom IDがあればHTMLスクレイプを避ける。TikTokLive 7.x の start はWSタスクを返す。
            start_kwargs: dict[str, Any] = {"fetch_room_info": True}
            known_room = _clean_id(buf.expected_room_id)
            if known_room and known_room.isdecimal():
                start_kwargs["room_id"] = int(known_room)
            from TikTokLive.client.errors import SignAPIError, SignatureRateLimitError

            try:
                ws_task = await asyncio.wait_for(client.start(**start_kwargs), timeout=connect_timeout)
            except SignAPIError as exc:
                reason = "signing_rate_limited" if isinstance(exc, SignatureRateLimitError) else "signing_" + exc.reason.name.lower()
                _signing_health(False, reason)
                raise
            _signing_health(True)
            connect_started = time.monotonic()
            while not stop.is_set() and time.monotonic() < deadline and not disconnected.is_set():
                if ws_task is not None and ws_task.done():
                    break
                if not connected.is_set() and (time.monotonic() - connect_started) > connect_timeout:
                    stats["reason"] = "connect_timeout"
                    logger.warning("tiktok comment connect timeout session=%s", session_id)
                    break
                _flush()
                await asyncio.sleep(0.2)
                # 再接続後のコメントが保存されてから照合する。まだ届かなければ記憶し、同じ接続で届いたら捨てる。
                if stats.get("boundary_due") and int(stats.get("received") or 0) > int(stats.get("received_at_resume") or 0):
                    _settle_boundary()
            if ws_task is not None and ws_task.done() and not ws_task.cancelled():
                exc = ws_task.exception()
                if exc is not None:
                    raise exc
        finally:
            closing = True
            close_budget = max(0.2, float(settings["runtime"]["comment_shutdown_timeout_seconds"]))
            try:
                await asyncio.wait_for(client.disconnect(), timeout=close_budget)
            except Exception:
                pass
            if ws_task is not None and not ws_task.done():
                ws_task.cancel()
                try:
                    await asyncio.wait_for(ws_task, timeout=min(2.0, close_budget))
                except BaseException:
                    pass
            web_client = getattr(client, "_web", None)
            if web_client is not None and hasattr(web_client, "close"):
                try:
                    await asyncio.wait_for(web_client.close(), timeout=min(2.0, close_budget))
                except Exception:
                    pass
            stats["dropped"] += buf.dropped
            _flush(final=True)
            if stats.get("boundary_due"):
                _settle_boundary(final=True)
        return not mismatch

    def _terminal_reason(exc: BaseException) -> str | None:
        name = type(exc).__name__
        if name in {"UserOfflineError", "LiveEndEvent"}:
            return "broadcast_ended"
        if explicit_age_restriction(exc):
            return "restricted"
        return None

    while not stop.is_set() and time.monotonic() < deadline:
        if broadcast_id is None and engine is not None and session_id:
            with engine.connect() as connection:
                broadcast_id = connection.scalar(sa.select(sessions.c.broadcast_id).where(sessions.c.id == session_id))
        owner_key = budget_owner_key(mode, broadcast_id, session_id, "comment") if engine is not None and session_id and mode and broadcast_id else None
        if owner_key:
            info = get_budget(engine, owner_key)
            waiting = False
            if info and info["next_allowed_at"]:
                remaining = (datetime.fromisoformat(info["next_allowed_at"]) - datetime.now(UTC)).total_seconds()
                if remaining > 0:
                    waiting = True
            if info and info.get("updated_at"):
                updated_at = datetime.fromisoformat(info["updated_at"])
                if updated_at > datetime.now(UTC) + timedelta(seconds=60):
                    waiting = True
            if info and (info["suppression_reason"] or (info["initial_used"] and info["consumed"] >= info["max_attempts"])):
                _, _, denied = reserve_attempt(engine, owner_key=owner_key, job_kind="comment", max_attempts=max_reconnects)
                stats["reason"] = denied or "comment_budget"
                break
            if waiting:
                # 署名枠もコメント再接続予算も、接続しない待機では消費しない。
                stop.wait(min(max(0.1, delay), max(0.0, deadline - time.monotonic())))
                continue
        try:
            budget.reserve(EULER_SIGN_SCOPE, maximum=EULER_CONSERVATIVE_LIMIT, seconds=EULER_WINDOW_SECONDS, expires=expires)
        except ExternalHeld as exc:
            stats["reason"] = redact_diagnostic(str(exc))
            remaining = min(deadline - time.monotonic(), expires - time.time())
            if remaining <= 0:
                break
            before_wait = time.monotonic()
            stop.wait(min(max(0.1, delay), remaining))
            logger.info("コメント署名枠の待機 session=%s wait_ms=%d", session_id, round((time.monotonic() - before_wait) * 1000))
            delay = min(max_delay, max(0.1, delay * 2))
            continue
        if owner_key:
            allowed, _, denied = reserve_attempt(engine, owner_key=owner_key, job_kind="comment", max_attempts=max_reconnects)
            if not allowed:
                if denied == "backoff_waiting":
                    info = get_budget(engine, owner_key)
                    remain = 0.0
                    if info and info.get("next_allowed_at"):
                        remain = (datetime.fromisoformat(info["next_allowed_at"]) - datetime.now(UTC)).total_seconds()
                    stop.wait(min(max(0.1, remain), max(0.0, deadline - time.monotonic())))
                    continue
                stats["reason"] = denied or "comment_budget"
                break
        if stop.is_set() or time.monotonic() >= deadline or time.time() >= expires:
            break
        try:
            # SDK内部の名前解決も収集スレッドが終了まで所有する。管理側の待機は共通期限まで。
            should_retry = asyncio.run(_run_once(), loop_factory=lambda: ServiceSelectorLoop("tiktok-sdk", join_on_close=True))
        except Exception as exc:
            stats.pop("disconnected", None)
            stats["reason"] = redact_diagnostic(str(exc))[:200]
            if type(exc).__name__ == "SignatureRateLimitError" or getattr(getattr(exc, "response", None), "status_code", None) == 429:
                budget.cooldown(EULER_SIGN_SCOPE, time.time() + EULER_WINDOW_SECONDS)
            terminal = _terminal_reason(exc)
            # 終了通知は配信の完了。接続失敗・制限は警告のまま残す。
            log = logger.info if terminal == "broadcast_ended" else logger.warning
            log("tiktok comment attempt failed session=%s error=%s", session_id, type(exc).__name__)
            if terminal == "broadcast_ended":
                # 終了通知は、同じ配信へ戻れたときだけ欠損にする。
                stats["end_notice"] = True
                if stats["state"] == "complete":
                    stats["pending_drop"] = True
            elif stats["state"] == "complete":
                stats["state"] = "partial"
            if terminal == "restricted":
                if hasattr(stop, "stop_session"):
                    stop.stop_session(terminal)
                else:
                    stop.set()
                should_retry = False
            else:
                # 終了通知の1回だけではセッションを止めない。監視の終了猶予が録画を続ける。
                should_retry = True
            if terminal is None:
                stats["pending_drop"] = True
                stats.setdefault("drop_at", datetime.now(UTC).isoformat())
        if stop.is_set() or time.monotonic() >= deadline or not should_retry:
            break
        if getattr(stop, "end_reason", None) == "broadcast_ended":
            break
        if attempts >= max_reconnects:
            break
        attempts += 1
        stats["reconnects"] = attempts
        if owner_key:
            record_backoff(engine, owner_key=owner_key, delay_seconds=delay)
        stop.wait(min(delay, max(0.0, deadline - time.monotonic())))
        delay = min(max_delay, delay * 2.0)
    # 停止・期限・配信終了で戻らなかった切断は、収集中の確定欠損にしない。
    deadline_reached = time.monotonic() >= deadline
    if deadline_reached and not stop.is_set() and not stats.get("end_notice") and not stats.get("reason"):
        stats["reason"] = "collection_deadline"
    natural_end = stop.is_set() or bool(stats.get("end_notice"))
    if stats.get("boundary_due"):
        _settle_boundary(final=True)
    unrecovered_drop = stats.pop("pending_drop", False) and not natural_end
    if unrecovered_drop:
        # 同じ配信へ戻る前に再試行が尽きた。右のコメント境界がないので確定しない。
        started = stats.pop("drop_at", None) or datetime.now(UTC).isoformat()
        try:
            drop_at = datetime.fromisoformat(started)
        except ValueError:
            drop_at = None
        ended = datetime.now(UTC)
        had_comment = drop_at is not None and any(
            item.received_at <= drop_at for item in _load_boundaries()
        )
        if had_comment:
            if stats.get("state") == "complete":
                stats["state"] = "partial"
            _remember_unknown(BoundaryVerdict("unknown", drop_at, ended), (drop_at, ended))
    open_unknown = stats.get("open_unknown")
    if isinstance(open_unknown, dict) and open_unknown and engine is not None and session_id is not None:
        started_values = [item["started_at"] for item in open_unknown.values() if item.get("started_at")]
        ended_values = [item["ended_at"] for item in open_unknown.values() if item.get("ended_at")]
        if started_values and ended_values:
            record_gap(
                engine, session_id=session_id, job_kind="comment", gap_kind="boundary_unknown",
                reason="tiktok_comment:boundary_unknown",
                started_at=min(started_values), ended_at=max(ended_values),
            )
    if engine is not None and session_id:
        with engine.begin() as connection:
            connection.execute(sessions.update().where(sessions.c.id == session_id).values(
                comment_dropped=int(stats.get("dropped") or 0),
                comment_reconnects=int(stats.get("reconnects") or 0),
                comment_failed=0 if stats.get("state") in {"complete", "partial"} else 1,
                comment_end_reason=str(stats.get("reason") or stats.get("state") or "")[:200],
            ))
    return stats


def record_tiktok_live(
    target, settings: dict, engine, recording, account: str, stop: threading.Event,
    identifier: str, mode: str, api_key: str | None, duration: float, *,
    on_converged=None, http_client: httpx.Client | None = None, collect_fn=None,
    streamer_id: int | None = None, on_broadcast_ready=None,
    initial_broadcast: Broadcast | None = None, on_session_id=None,
):
    """TikTok LIVE の製品取得経路：公開room API確認→Streamlink録画＋TikTokLive独立コメント→収束後字幕投入。"""
    from .capture import run_capture
    from .files import checked_local_path

    shared = checked_local_path(target.control)
    budget = Budget(shared / "external-budget.sqlite3", lock_path=shared / "external.lock")
    expires = time.time() + duration + 3600
    owned_client = http_client is None
    http = http_client or httpx.Client(trust_env=False, follow_redirects=False)
    try:
        if initial_broadcast is not None and initial_broadcast.external_id:
            if initial_broadcast.platform != "tiktok" or initial_broadcast.account != account:
                raise ExternalHeld("監視で確認した配信者が一致しません")
            broadcast = replace(initial_broadcast, streamer_id=streamer_id or initial_broadcast.streamer_id)
        else:
            probe = probe_room(http, budget, account, settings, expires=expires, stop=stop)
            if probe.reason == "http_403_unconfirmed" and not stop.is_set():
                # インスタント録画開始時の単発403はCookieリセット＋短い待機後に1回だけ自動再確認する。
                retry_wait = max(2.0, float(settings.get("monitoring", {}).get("tiktok_min_gap_seconds", 3.0)))
                stop.wait(min(retry_wait, max(0.0, duration)))
                if not stop.is_set():
                    probe = probe_room(http, budget, account, settings, expires=expires, stop=stop)
            broadcast = probe.as_broadcast(account, streamer_id)
            if broadcast is None:
                if probe.reason == USER_NOT_FOUND_REASON:
                    raise ExternalHeld("配信不可のため、TikTokの配信を開始できません")
                raise ExternalHeld(f"TikTok配信中を確認できません（{probe.state}: {probe.reason}）")
        quality = TIKTOK_QUALITY[settings["recording"]["recording_quality"]]
        verified = broadcast

        def _bind_broadcast(broadcast_id: int) -> None:
            nonlocal verified
            with engine.connect() as connection:
                row = connection.execute(broadcasts.select().where(broadcasts.c.id == broadcast_id)).mappings().one()
            stored = stored_broadcast(row)
            verified = replace(
                verified, external_id=stored.stream_id or verified.external_id,
                id_kind="stream" if stored.stream_id else verified.id_kind,
                room_id=verified.room_id or stored.room_id,
            )
            if on_broadcast_ready is not None:
                on_broadcast_ready(broadcast_id)

        def _recheck_same_stream(cancel: threading.Event | None = None) -> bool | None:
            nonlocal verified
            try:
                if cancel is not None and owned_client:
                    # 受信中の照合は、録画終了時に閉じる通常のクライアントを借りない。
                    with httpx.Client(trust_env=False, follow_redirects=False) as client:
                        again = probe_room(client, budget, account, settings, expires=expires, stop=stop, cancel=cancel)
                else:
                    again = probe_room(http, budget, account, settings, expires=expires, stop=stop, cancel=cancel)
                if cancel is not None and (cancel.is_set() or stop.is_set()):
                    return None
                if again.reason == "rate_limited_429":
                    raise ExternalHeld(again.reason, transient=True)
                same = compare_tiktok_live(
                    verified.stream_id, verified.room_id, again.stream_id, again.room_id,
                )
                if again.state == "RESTRICTED":
                    if not getattr(stop, "end_reason", None):
                        stop.end_reason = "restricted"
                    stop.set()
                if again.state == "LIVE" and same is None:
                    logger.info("tiktok recheck_live session=%s reason=identity_unconfirmed", active_id[0])
                    return None
                decision = live_recheck_decision(again.state, same)
                if decision is False:
                    logger.log(
                        recheck_stop_log_level(again.state),
                        "tiktok recheck_live stopped session=%s state=%s reason=%s",
                        active_id[0], again.state, redact_diagnostic(again.reason or "mismatch")[:160],
                    )
                    return False
                if decision is None:
                    logger.info("tiktok recheck_live session=%s state=%s reason=%s",
                                active_id[0], again.state, redact_diagnostic(again.reason or "unknown")[:160])
                    return None
                # 配信IDの補完・永続化は確定後の同期照合で行う。
                if cancel is not None:
                    return True
                if (verified.stream_id is None and again.stream_id) or (verified.room_id is None and again.room_id):
                    enriched = replace(
                        verified, external_id=again.stream_id or verified.external_id,
                        id_kind="stream" if again.stream_id else verified.id_kind,
                        room_id=verified.room_id or again.room_id,
                    )
                    with engine.begin() as connection:
                        connection.exec_driver_sql("BEGIN IMMEDIATE")
                        ensure_broadcast(connection, enriched)
                    verified = enriched
                return True
            except Exception as exc:
                if isinstance(exc, ExternalHeld) and exc.transient:
                    raise
                logger.warning(
                    "tiktok recheck_live failed session=%s reason=%s",
                    active_id[0], redact_diagnostic(str(exc) or type(exc).__name__)[:160],
                )
                return None

        active_id = [identifier]

        def _collect(save, deadline, comment_stop) -> str:
            if collect_fn is not None:
                return collect_fn(broadcast, save, deadline, comment_stop)
            res = collect_tiktok_comments(
                broadcast, save, deadline, comment_stop,
                budget=budget, expires=expires, api_key=api_key, settings=settings,
                expected_room_id=broadcast.room_id,
                current_identity=lambda: verified,
                engine=engine, session_id=active_id[0], mode=mode,
            )
            return str(res.get("state") or "failed")

        return run_capture(
            engine, settings, recording, broadcast, f"https://www.tiktok.com/@{account}/live",
            quality, duration, _collect, stop, identifier=identifier, mode=mode,
            recheck_live=_recheck_same_stream, recheck_progress=_recheck_same_stream, on_converged=on_converged,
            on_broadcast_ready=_bind_broadcast, on_session_id=on_session_id,
            session_id_box=active_id,
        )
    finally:
        if owned_client:
            http.close()
