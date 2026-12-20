import asyncio
import json
import logging
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
import sqlalchemy as sa

from .capture import Broadcast, Comment, check_comment_deadline, run_capture, save_comments
from .configuration import configured_path
from .database import comments, open_database, sessions
from .external import Budget, ExternalHeld
from .files import checked_local_path, overlaps
from .media import TWITCASTING_QUALITY
from .retry_budget import budget_owner_key, get_budget, record_backoff, record_gap, reserve_attempt
from .runtime import Target, exclusive, integrate_shared_control, read_json
from .streamers import StreamerError, validate_account
from .workers import ServiceSelectorLoop

logger = logging.getLogger("live_recorder_windows")

API_LIMIT = 60
API_WINDOW_SECONDS = 60
_MAX_COMMENT_PAGES = 40
DECIMAL_ID = re.compile(r"[1-9][0-9]{0,31}")
SHARED_ANON_ID_RE = re.compile(r"c:tw\d+", re.ASCII)
PUBSUB_RESOLVE_URL = "https://twitcasting.tv/eventpubsuburl.php"
API_SCOPE = "twitcasting:official-api"
PUBSUB_SCOPE = "twitcasting:anonymous-pubsub"
MEDIA_SCOPE = "twitcasting:streamlink"
_TC_API_GAP_LOCK = threading.Lock()
_LAST_TC_API_REQUEST_AT = 0.0


def wait_twitcasting_api_gap(min_gap_seconds: float, stop: threading.Event | None = None) -> None:
    """ツイキャス公式APIの瞬間バーストを抑えるためプロセス内で最小間隔を直列化する。"""
    global _LAST_TC_API_REQUEST_AT
    gap = max(0.0, float(min_gap_seconds))
    with _TC_API_GAP_LOCK:
        now = time.monotonic()
        if gap > 0 and _LAST_TC_API_REQUEST_AT > 0:
            wait = (_LAST_TC_API_REQUEST_AT + gap) - now
            if wait > 0:
                if stop is not None:
                    stop.wait(wait)
                else:
                    time.sleep(wait)
        _LAST_TC_API_REQUEST_AT = time.monotonic()


@dataclass(frozen=True)
class LiveGrant:
    account: str
    expires: float
    api_requests: int
    duration: int
    shared_budget_confirmed: bool


class _FinalPollStop:
    """手動停止・配信終了後の最終取得でも、サービス停止だけは即時に反映する。"""

    def __init__(self, stop):
        self.stop = stop

    def is_set(self):
        return getattr(self.stop, "comment_shutdown_deadline", math.inf) < math.inf


class TwitCasting:
    def __init__(self, http: httpx.Client, budget: Budget, grant: LiveGrant, settings: dict):
        self.http = http
        self.budget = budget
        self.grant = grant
        self.settings = settings
        self.requests = 0

    def _get(self, path: str, *, deadline: float, params: dict | None = None, cancel: threading.Event | None = None):
        if (self.requests >= self.grant.api_requests or deadline <= time.monotonic()
                or (cancel is not None and cancel.is_set())):
            raise ExternalHeld("許可された試行上限または期限に達しました")
        self.budget.reserve(API_SCOPE, maximum=API_LIMIT, seconds=API_WINDOW_SECONDS, expires=self.grant.expires)
        min_gap = float(self.settings.get("monitoring", {}).get("twitcasting_min_gap_seconds", 1.0))
        wait_twitcasting_api_gap(min_gap)
        self.requests += 1
        policy = self.settings["monitoring"]["http"]
        remaining = min(deadline - time.monotonic(), self.grant.expires - time.time())
        if remaining <= 0 or (cancel is not None and cancel.is_set()):
            raise ExternalHeld("許可期限に達しました")
        response = self.http.get(
            path, params=params,
            timeout=httpx.Timeout(
                min(remaining, policy["read_timeout_seconds"]),
                connect=min(remaining, policy["connect_timeout_seconds"]),
            ),
        )
        remaining_header = response.headers.get("X-RateLimit-Remaining")
        remaining_low = remaining_header is not None and remaining_header.isdecimal() and int(remaining_header) <= 2
        if response.status_code == 429 or remaining_header == "0" or remaining_low:
            until = time.time() + API_WINDOW_SECONDS
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 10:
                until = max(until, time.time() + int(retry_after))
            reset = response.headers.get("X-RateLimit-Reset", "")
            if reset.isascii() and reset.isdecimal() and len(reset) <= 12:
                until = max(until, int(reset))
            self.budget.cooldown(API_SCOPE, until)
        if response.status_code == 401:
            raise ExternalHeld("公式APIの認証に失敗しました")
        if response.status_code == 403:
            raise ExternalHeld("公式APIの利用制限またはアクセス制限を確認しました")
        if response.status_code != 200:
            payload = None
            if response.status_code == 404 and len(response.content) <= 1_000_000:
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
            raise ApiResponse(response.status_code, payload)
        if len(response.content) > 1_000_000 or "json" not in response.headers.get("Content-Type", "").lower():
            raise ExternalHeld("公式APIの応答形式を確認できません")
        return response.json()

    def current(self, deadline: float, *, cancel: threading.Event | None = None) -> Broadcast:
        account = quote(self.grant.account, safe="")
        payload = self._get(f"/users/{account}/current_live", deadline=deadline, cancel=cancel)
        return parse_current_live(self.grant.account, payload)

    def collect(
        self, movie: Broadcast, save, started: datetime, deadline: float, stop: threading.Event, *,
        engine=None, session_id: str | None = None, mode: str | None = None, broadcast_id: int | None = None,
    ) -> str:
        policy = self.settings["comments"]["twitcasting"]
        max_errors = int(self.settings["recording"]["reconnect_max_attempts"])

        def closed_state() -> str:
            if not confirmed:
                return "failed" if had_gap else "partial"
            return "partial" if had_gap else "complete"

        def note_retry(delay: float) -> None:
            nonlocal reconnects
            reconnects += 1
            if engine is None or session_id is None or broadcast_id is None or mode not in {"auto", "instant"}:
                return
            record_backoff(
                engine,
                owner_key=budget_owner_key(mode, int(broadcast_id), session_id, "comment"),
                delay_seconds=delay,
            )

        def note_comment_end() -> None:
            """コメント収集の終了は記録する。録画の終了猶予は監視側に残す。"""
            if hasattr(stop, "stop_session"):
                return
            stop.set()

        cursor = None
        if engine is not None and session_id is not None:
            with engine.connect() as connection:
                stored = connection.execute(
                    sa.select(sessions.c.comment_cursor).where(sessions.c.id == session_id)
                ).scalar()
            if isinstance(stored, str) and DECIMAL_ID.fullmatch(stored):
                cursor = stored
        confirmed = False
        had_gap = False
        pending_page = None
        interruption_at = None

        def commit_pending_page() -> None:
            nonlocal had_gap, pending_page
            if pending_page is None:
                return
            had_gap = True
            if engine is not None and session_id is not None:
                record_gap(
                    engine, session_id=session_id, job_kind="comment", gap_kind="boundary_unknown",
                    reason=pending_page["reason"], started_at=pending_page["started_at"],
                    ended_at=datetime.now(UTC).isoformat(),
                )
            pending_page = None
        consecutive_errors = 0
        reconnects = 0
        polls = 0
        need_reserve = True
        backoff = float(policy["twitcasting_comment_poll_seconds"])
        end_grace = float(self.settings["monitoring"]["end_grace_seconds"])
        offline_since = None

        def stop_restricted() -> str:
            if hasattr(stop, "stop_session"):
                stop.stop_session("restricted")
            else:
                if not getattr(stop, "end_reason", None):
                    stop.end_reason = "restricted"
                stop.set()
            return "restricted"

        def offline_grace(ended: bool | None) -> str | None:
            """配信終了の最初の1回ではコメントを止めない。猶予後だけ break。"""
            nonlocal offline_since
            if ended is False:
                offline_since = None
                return None
            if ended is not True:
                return None
            now = time.monotonic()
            if offline_since is None:
                offline_since = now
            if now - offline_since >= end_grace:
                return "break"
            return "wait"
        while not stop.is_set() and time.monotonic() < deadline:
            if need_reserve and engine is not None and session_id:
                if broadcast_id is None or mode is None:
                    row = None
                    with engine.connect() as connection:
                        row = connection.execute(sa.select(sessions).where(sessions.c.id == session_id)).first()
                    if row is not None:
                        broadcast_id = broadcast_id or row.broadcast_id
                        mode = mode or row.mode
                if broadcast_id and mode:
                    allowed, _, denied = reserve_attempt(
                        engine, owner_key=budget_owner_key(mode, broadcast_id, session_id, "comment"),
                        job_kind="comment", max_attempts=max_errors,
                    )
                    if not allowed:
                        if denied == "backoff_waiting":
                            info = get_budget(engine, budget_owner_key(mode, broadcast_id, session_id, "comment"))
                            remain = 0.0
                            if info and info.get("next_allowed_at"):
                                remain = (datetime.fromisoformat(info["next_allowed_at"]) - datetime.now(UTC)).total_seconds()
                            stop.wait(max(0.0, min(remain, deadline - time.monotonic())))
                            continue
                        commit_pending_page()
                        return "partial" if confirmed else "failed"
            try:
                polls += 1
                # 終了を一度見たあと（猶予中）は毎回確かめ、LIVE へ戻ったことを見逃さない。
                checked_live = polls == 1 or polls % 4 == 0 or offline_since is not None
                if checked_live:
                    ended = self._broadcast_ended(movie, deadline, cancel=stop)
                else:
                    ended = True if offline_since is not None else False
                new_cursor, reached, gap_reason = self._comment_pages(
                    movie, save, started, cursor, deadline, stop, policy["page_size"],
                )
                consecutive_errors = 0
                need_reserve = False
                backoff = float(policy["twitcasting_comment_poll_seconds"])
                if reached and gap_reason is None:
                    confirmed = True
                    pending_page = None
                    interruption_at = None
                    if new_cursor and new_cursor != cursor:
                        cursor = new_cursor
                        if engine is not None and session_id is not None:
                            save_comments(engine, session_id, [], cursor=cursor, stop=stop)
                elif gap_reason and pending_page is None:
                    pending_page = {"reason": gap_reason, "started_at": datetime.now(UTC).isoformat()}
                action = offline_grace(True if ended is True else ended)
                if action == "break":
                    note_comment_end()
                    break
                if action == "wait":
                    stop.wait(max(0.0, min(backoff, deadline - time.monotonic())))
                    continue
            except Restricted:
                return stop_restricted()
            except (ExternalHeld, ValueError, TypeError, KeyError, httpx.HTTPError, OverflowError) as exc:
                if stop.is_set():
                    break
                if isinstance(exc, ApiResponse) and exc.status == 404:
                    try:
                        ended = self._broadcast_ended(movie, deadline, cancel=stop)
                    except Restricted:
                        return stop_restricted()
                    action = offline_grace(True if ended is True else ended)
                    if action == "break":
                        note_comment_end()
                        break
                    if action == "wait" or ended is None:
                        stop.wait(max(0.0, min(backoff, deadline - time.monotonic())))
                        backoff = min(120.0, backoff * 2.0)
                        continue
                if getattr(exc, "transient", False):
                    need_reserve = False
                    delay = max(0.0, min(backoff, deadline - time.monotonic()))
                    note_retry(delay)
                    before_wait = time.monotonic()
                    stop.wait(delay)
                    logger.info("コメント取得枠の待機 session=%s wait_ms=%d", session_id, round((time.monotonic() - before_wait) * 1000))
                    backoff = min(120.0, backoff * 2.0)
                    continue
                consecutive_errors += 1
                logger.warning("twitcasting comment attempt failed session=%s error=%s", session_id, type(exc).__name__)
                need_reserve = True
                if interruption_at is None:
                    interruption_at = datetime.now(UTC).isoformat()
                if engine is None or session_id is None:
                    if consecutive_errors > max_errors:
                        break
                delay = max(0.0, min(backoff, deadline - time.monotonic()))
                note_retry(delay)
                stop.wait(delay)
                backoff = min(120.0, backoff * 2.0)
                continue
            stop.wait(max(0, min(policy["twitcasting_comment_poll_seconds"], deadline - time.monotonic())))
        reason = getattr(stop, "end_reason", None)
        final_stop = _FinalPollStop(stop)
        if (stop.is_set() and reason in {"manual_stop", "broadcast_ended"}
                and not final_stop.is_set() and time.monotonic() < deadline):
            final_deadline = min(deadline, time.monotonic() + min(5.0, self.settings["runtime"]["comment_shutdown_timeout_seconds"]))
            try:
                new_cursor, reached, final_gap = self._comment_pages(
                    movie, save, started, cursor, final_deadline, final_stop, policy["page_size"],
                )
                if reached:
                    confirmed, interruption_at = True, None
                    pending_page = None
                    if new_cursor and engine is not None and session_id is not None:
                        save_comments(engine, session_id, [], cursor=new_cursor, stop=stop)
                elif final_gap and pending_page is None:
                    pending_page = {"reason": final_gap, "started_at": datetime.now(UTC).isoformat()}
            except (ExternalHeld, Restricted, ValueError, httpx.HTTPError):
                pass
        if interruption_at:
            had_gap = True
        if engine is not None and session_id is not None:
            if interruption_at:
                record_gap(
                    engine, session_id=session_id, job_kind="comment", gap_kind="boundary_unknown",
                    reason="twitcasting_comment:boundary_unknown",
                    started_at=interruption_at, ended_at=datetime.now(UTC).isoformat(),
                )
            commit_pending_page()
            with engine.begin() as conn:
                conn.execute(sessions.update().where(sessions.c.id == session_id).values(
                    comment_reconnects=reconnects,
                    comment_failed=consecutive_errors,
                    comment_end_reason=reason or closed_state(),
                ))
        else:
            commit_pending_page()
        return closed_state()

    def same_live(self, movie: Broadcast, deadline: float, *, cancel: threading.Event | None = None) -> bool | None:
        """True は同じ配信の継続。False は終了または別配信。None は終了と断定できない。"""
        try:
            live = self.current(deadline) if cancel is None else self.current(deadline, cancel=cancel)
        except Restricted:
            raise
        except ApiResponse as exc:
            if exc.status == 429:
                raise ExternalHeld("rate_limited_429", transient=True) from exc
            if exc.status != 404:
                return None
            kind, _, _ = probe_current_live_response(self.grant.account, exc.status, exc.payload)
            return False if kind == "OFFLINE" else None
        except ExternalHeld as exc:
            if exc.transient:
                raise
            if "配信中であることを確認できません" in str(exc):
                return False
            return None
        return live.external_id == movie.external_id

    def _broadcast_ended(self, movie: Broadcast, deadline: float, *, cancel=None) -> bool | None:
        """True は配信終了。False は同じ配信の継続。None は終了と断定できない。"""
        try:
            live = self.current(deadline, cancel=cancel) if cancel is not None else self.current(deadline)
        except Restricted:
            raise
        except ApiResponse as exc:
            if exc.status != 404:
                raise
            kind, _, _ = probe_current_live_response(self.grant.account, exc.status, exc.payload)
            return True if kind == "OFFLINE" else None
        except ExternalHeld as exc:
            if "配信中であることを確認できません" in str(exc):
                return True
            raise
        return live.external_id != movie.external_id

    def _comment_pages(self, movie, save, started, cursor, deadline, stop, limit):
        """公式コメントは新しい順。IDの欠番は欠損にしない。

        カーソルがなければ offset を要求 limit ずつ遡る。短いページだけでは終えず、
        取得数が all_count 以上か、保存カーソル以下のIDに届いたときだけ境界を確定する。
        件数だけ残っている空ページは欠損とし、カーソルを進めない。
        既出IDだけのページは1回まで次の offset へ進める。連続して新しいIDが無いときは欠損とし、カーソルを進めない。
        カーソルがあれば slice_id を先に見る。空、または保存カーソル以下のIDに届いたら完了する。
        全件だと確認できるまで offset で保存カーソルまでつなぐ。つながらない上限はカーソルを進めない。
        """
        limit = max(1, min(50, int(limit)))
        path = f"/movies/{movie.external_id}/comments"
        seen: set[int] = set()
        cursor_n = int(cursor) if cursor else None

        def timed_out() -> bool:
            return stop.is_set() or time.monotonic() >= deadline

        if cursor_n is not None:
            if timed_out():
                return cursor, False, None
            all_count, items = self._read_comment_page(
                path, movie, deadline, limit, {"slice_id": cursor_n, "limit": limit}, stop,
            )
            if not items:
                return cursor, True, None
            _, saw_boundary = self._store_new_comments(items, cursor_n, started, save, seen, movie.account)
            if saw_boundary or (all_count > 0 and len(seen) >= all_count):
                return str(max(seen)), True, None
        return self._offset_comment_walk(
            path, movie, save, started, cursor, cursor_n, deadline, stop, limit, seen, timed_out,
        )

    def _offset_comment_walk(self, path, movie, save, started, cursor, cursor_n, deadline, stop, limit, seen, timed_out):
        offset = 0
        exhausted = False
        stalled = False
        contradictory = False
        interrupted = False
        duplicate_pages = 0
        for _ in range(_MAX_COMMENT_PAGES):
            if timed_out():
                interrupted = True
                break
            all_count, items = self._read_comment_page(
                path, movie, deadline, limit, {"offset": offset, "limit": limit}, stop,
            )
            if not items:
                covered = all_count == 0 or (seen and len(seen) >= all_count)
                if covered:
                    exhausted = True
                else:
                    contradictory = True
                break
            fresh, saw_boundary = self._store_new_comments(items, cursor_n, started, save, seen, movie.account)
            if saw_boundary or (all_count > 0 and len(seen) >= all_count):
                exhausted = True
                break
            if fresh:
                duplicate_pages = 0
            else:
                duplicate_pages += 1
                if duplicate_pages >= 2:
                    stalled = True
                    break
            offset += limit
        if contradictory:
            return cursor, False, "twitcasting_comment_gap"
        if interrupted:
            return cursor, False, None
        if exhausted:
            return (str(max(seen)) if seen else cursor), True, None
        if stalled:
            return cursor, False, "twitcasting_comment_gap"
        return cursor, False, "twitcasting_page_limit_unreached"

    def _read_comment_page(self, path, movie, deadline, limit, params, stop) -> tuple[int, list]:
        payload = self._get(path, params=params, deadline=deadline, cancel=stop)
        if str(payload.get("movie_id")) != movie.external_id or type(payload.get("all_count")) is not int:
            raise ExternalHeld("コメントの配信同一性またはページ境界が不明です")
        items = payload.get("comments")
        if not isinstance(items, list) or len(items) > limit:
            raise ExternalHeld("コメント応答の形式を確認できません")
        return payload["all_count"], items

    @staticmethod
    def _store_new_comments(items, cursor_n, started, save, seen: set[int], account: str | None = None) -> tuple[bool, bool]:
        events = []
        fresh = False
        saw_boundary = False
        for item in items:
            event = parse_comment(item)
            number = int(event.event_id)
            at_boundary = cursor_n is not None and number <= cursor_n
            if at_boundary:
                saw_boundary = True
            if number in seen:
                continue
            seen.add(number)
            fresh = True
            if at_boundary:
                continue
            if _posted_before_start(event.posted_at, started, author_id=event.author_id, account=account):
                continue
            events.append(event)
        if events:
            save(events)
        return fresh, saw_boundary


class Restricted(ExternalHeld):
    pass


class ApiResponse(ExternalHeld):
    """公式APIの非成功応答。404本文は配信終了判定に使う。"""

    def __init__(self, status: int, payload):
        super().__init__(f"公式API応答: HTTP {status}")
        self.status = status
        self.payload = payload if isinstance(payload, dict) else None


def parse_current_live(account: str, payload: dict) -> Broadcast:
    movie = payload.get("movie")
    if not isinstance(movie, dict):
        raise ExternalHeld("配信情報の形式が不明です")
    if movie.get("is_live") is not True:
        raise ExternalHeld("対象が配信中であることを確認できません")
    protection = [movie.get(key) for key in ("is_protected", "is_membership", "is_premier")]
    if any(value is True for value in protection):
        raise Restricted("アクセス制限を確認しました")
    if any(value is not False for value in protection):
        raise ExternalHeld("アクセス可否を確認できません")
    identifier = str(movie.get("id"))
    if not DECIMAL_ID.fullmatch(identifier):
        raise ExternalHeld("Movie IDが不明です")
    title = movie.get("title")
    created = movie.get("created")
    started_at = datetime.fromtimestamp(created, UTC).isoformat() if type(created) is int and created > 0 else None
    return Broadcast(
        "twitcasting", account, identifier, title if isinstance(title, str) else "",
        platform_started_at=started_at,
    )


def comment_collection_floor(mode: str, acquired_at: datetime, platform_started_at: str | None) -> datetime:
    """自動録画の下限は公式APIの配信開始時刻。検知時刻では開始直後のコメントを落とさない。"""
    if mode == "auto" and isinstance(platform_started_at, str) and platform_started_at:
        try:
            floor = datetime.fromisoformat(platform_started_at)
        except ValueError:
            return acquired_at
        if floor.tzinfo is None:
            floor = floor.replace(tzinfo=UTC)
        return floor.astimezone(UTC)
    return acquired_at


def _posted_before_start(
    posted: datetime | None, started: datetime, *, author_id: str | None = None, account: str | None = None,
) -> bool:
    """下限と同じ秒のコメントは残す。配信者の開始メッセージは開始1秒前まで残す。"""
    if posted is None:
        return False
    delta = int(started.timestamp()) - int(posted.timestamp())
    if delta <= 0:
        return False
    return not (account and author_id == account and delta <= 1)


def parse_comment(item: dict) -> Comment:
    identifier = str(item.get("id"))
    if not DECIMAL_ID.fullmatch(identifier) or not isinstance(item.get("message"), str):
        raise ValueError("コメントIDまたは本文が不正です")
    created = item.get("created")
    posted = datetime.fromtimestamp(created, UTC) if type(created) is int and created > 0 else None
    user = item.get("from_user")
    nickname = user.get("name") if isinstance(user, dict) and isinstance(user.get("name"), str) else None
    uid = user.get("screen_id") if isinstance(user, dict) and isinstance(user.get("screen_id"), str) else None
    is_anon = (nickname == "匿名コメント") or bool(uid and SHARED_ANON_ID_RE.fullmatch(uid))
    return Comment(
        identifier, item["message"], nickname or "", datetime.now(UTC), posted,
        author_id=uid, author_name=None if is_anon else nickname,
        is_anonymous=is_anon,
    )


ANONYMOUS_NAME_RE = re.compile(r"^匿名コメント#([1-9][0-9]{0,6})$")


def parse_ws_anonymous_number(payload: dict, expected_movie_id: str) -> tuple[str, int] | None:
    """視聴用WebSocketイベントから共通コメントIDの匿名番号を抽出する（要求§4.2.2）。

    接続は eventpubsuburl.php で対象 Movie に限定される。実測イベントは
    ``{"type":"comment","id":<共通コメントID>,"author":{"name":"匿名コメント#989"},"isAnonymous":true}``
    で Movie ID を含まない。含まれる Movie ID が対象と違うときだけ捨てる。
    """
    if not isinstance(payload, dict):
        return None
    kind = payload.get("type")
    if kind is not None and kind != "comment":
        return None
    raw_movie = payload["movie_id"] if "movie_id" in payload else payload.get("movieId")
    if raw_movie is not None and str(raw_movie) != expected_movie_id:
        return None
    comment_id = str(payload.get("id") or "")
    if not DECIMAL_ID.fullmatch(comment_id):
        return None
    author = payload.get("author")
    if not isinstance(author, dict) or payload.get("isAnonymous") is not True:
        return None
    name = author.get("name")
    if not isinstance(name, str):
        return None
    match = ANONYMOUS_NAME_RE.fullmatch(name.strip())
    if not match:
        return None
    return comment_id, int(match.group(1))


def probe_current_live_response(account: str, status_code: int, payload: dict | None) -> tuple[str, Broadcast | None, str]:
    """公式API current_live 応答を LIVE/OFFLINE/UNKNOWN/ERROR/RESTRICTED に判定する（要求§4.2.1）。"""
    if status_code == 429:
        return "UNKNOWN", None, "rate_limited_429"
    if status_code >= 500:
        return "ERROR", None, f"http_{status_code}"
    if status_code == 404:
        # 要求§4.2.1: 単なる404だけで終了根拠にしない（公式エラーコード明示時のみOFFLINE）
        err = (payload or {}).get("error") if isinstance(payload, dict) else None
        if isinstance(err, dict) and err.get("code") == 404 and "not found" in str(err.get("message", "")).lower():
            return "OFFLINE", None, "official_404_not_live"
        return "UNKNOWN", None, "http_404_unconfirmed"
    if status_code != 200 or not isinstance(payload, dict):
        return "UNKNOWN", None, f"http_{status_code}"
    movie = payload.get("movie")
    if not isinstance(movie, dict):
        return "UNKNOWN", None, "missing_movie"
    if movie.get("is_live") is False:
        return "OFFLINE", None, "is_live_false"
    try:
        return "LIVE", parse_current_live(account, payload), "live"
    except Restricted as exc:
        return "RESTRICTED", None, str(exc)
    except ExternalHeld as exc:
        return "UNKNOWN", None, str(exc)


def apply_anonymous_number(engine, session_id: str, comment_id: str, anonymous_number: int, stop=None) -> int:
    """同一セッション・匿名コメント行へ視聴用WS由来の匿名番号を反映する。"""
    check_comment_deadline(stop)
    with engine.begin() as connection:
        res = connection.execute(
            comments.update()
            .where(
                comments.c.session_id == session_id,
                comments.c.event_id == comment_id,
                comments.c.is_anonymous.is_(True),
            )
            .values(anonymous_number=anonymous_number)
        )
        check_comment_deadline(stop)
        return max(0, res.rowcount)


def resolve_pubsub_ws_url(movie_id: str, *, timeout: float = 15.0, http_client: httpx.Client | None = None) -> str:
    """要求§4.2.2: 視聴用 eventpubsuburl.php へ POST し、同一配信の動的 wss:// URL を取得する。"""
    owned = http_client is None
    client = http_client or httpx.Client(trust_env=False, follow_redirects=False)
    try:
        resp = client.post(
            PUBSUB_RESOLVE_URL,
            data={"movie_id": movie_id, "password": ""},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            raise ValueError(f"eventpubsuburl HTTP {resp.status_code}")
        url = str((resp.json() or {}).get("url") or "")
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "wss" or not (host == "twitcasting.tv" or host.endswith(".twitcasting.tv")):
            raise ValueError("許可されていないWebSocket URLです")
        return url
    finally:
        if owned:
            client.close()


class _HelperStop:
    """匿名番号補助専用の停止。収集全体の停止か、補助専用Eventのどちらかで止まる。"""

    def __init__(self, outer, local: threading.Event):
        self._outer, self._local = outer, local

    def is_set(self) -> bool:
        return self._local.is_set() or self._outer.is_set()

    @property
    def comment_shutdown_deadline(self):
        return getattr(self._outer, "comment_shutdown_deadline", math.inf)


def run_anonymous_ws_helper(
    engine, session_id: str, movie_id: str, ws_url: str | None, settings: dict, stop, *,
    pending_numbers: dict[str, int] | None = None, connect_fn=None, resolve_fn=None,
    budget=None, max_attempts: int | None = None,
) -> None:
    """視聴用WebSocketから匿名コメント番号を補助受信する（失敗しても公式API収集を止めない）。"""
    base_delay = float(settings["comments"]["twitcasting"]["anonymous_ws_retry_seconds"])
    max_delay = min(600.0, base_delay * 8.0)
    attempt_limit = int(settings["recording"]["reconnect_max_attempts"] if max_attempts is None else max_attempts)

    async def _loop() -> None:
        import websockets

        connector = connect_fn or (
            lambda url: websockets.connect(
                url, origin="https://twitcasting.tv", open_timeout=15, close_timeout=5,
                additional_headers={"User-Agent": "Mozilla/5.0"},
            )
        )
        resolver = resolve_fn or resolve_pubsub_ws_url
        delay = base_delay
        attempts = 0
        while not stop.is_set() and attempts <= attempt_limit:
            attempts += 1
            try:
                if budget is not None and ws_url is None:
                    await asyncio.to_thread(
                        budget.reserve, PUBSUB_SCOPE, maximum=API_LIMIT, seconds=float(API_WINDOW_SECONDS),
                        expires=time.time() + 3600,
                    )
                if stop.is_set():
                    break
                target_url = ws_url or await asyncio.to_thread(resolver, movie_id)
                if stop.is_set():
                    break
                async with connector(target_url) as ws:
                    delay = base_delay
                    while not stop.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except TimeoutError:
                            continue
                        try:
                            parsed = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                        except (ValueError, TypeError):
                            continue
                        items = parsed if isinstance(parsed, list) else [parsed]
                        for item in items:
                            if stop.is_set():
                                break
                            matched = parse_ws_anonymous_number(item, movie_id)
                            if matched is not None:
                                cid, num = matched
                                if pending_numbers is not None:
                                    pending_numbers[cid] = num
                                    if len(pending_numbers) > 2000:
                                        pending_numbers.pop(next(iter(pending_numbers)))
                                try:
                                    await asyncio.to_thread(apply_anonymous_number, engine, session_id, cid, num, stop)
                                except sa.exc.SQLAlchemyError:
                                    continue
            except Exception:
                if stop.is_set() or attempts > attempt_limit:
                    break
                # Backoff with finite ceiling up to min(600s, base * 8)
                wait_end = time.monotonic() + delay
                while not stop.is_set() and time.monotonic() < wait_end:
                    await asyncio.sleep(min(0.25, max(0.0, wait_end - time.monotonic())))
                delay = min(max_delay, delay * 2.0)

    try:
        asyncio.run(_loop(), loop_factory=lambda: ServiceSelectorLoop("tc-anon", join_on_close=True))
    except Exception:
        pass


def _budget_dir(target: Target) -> Path:
    if target.dedicated:
        return checked_local_path(target.control)
    shared = integrate_shared_control(checked_local_path(configured_path(os.environ["LOCALAPPDATA"])))
    if not shared.is_dir() or overlaps(target.root, shared) or not shared.joinpath("owner.json").is_file():
        raise ExternalHeld("固定共通領域の所有を確認できません")
    return shared


def record_live(
    target, settings, engine, recording, account, stop, identifier, mode, credentials, duration, *,
    on_converged=None, http_client: httpx.Client | None = None, ws_url: str | None = None,
    streamer_id: int | None = None, on_broadcast_ready=None, on_session_id=None,
):
    """製品の自動／インスタント録画：公式API確認→短期共有ロックで予算予約→Streamlink録画＋独立コメント＋匿名WS補助。"""
    client_id, secret = credentials
    try:
        validate_account("twitcasting", account)
    except StreamerError:
        raise ExternalHeld("対象アカウントを確認できません") from None
    if not client_id or not secret:
        raise ExternalHeld("対象アカウントまたは認証情報を確認できません")
    shared = _budget_dir(target)
    grant = LiveGrant(account, time.time() + duration + 3600, 1_000_000, int(duration), True)
    owned_client = http_client is None
    http = http_client or httpx.Client(
        base_url="https://apiv2.twitcasting.tv", auth=httpx.BasicAuth(client_id, secret),
        trust_env=False, follow_redirects=False, headers={"Accept": "application/json", "X-Api-Version": "2.0"},
    )
    try:
        budget = Budget(shared / "external-budget.sqlite3", lock_path=shared / "external.lock")
        adapter = TwitCasting(http, budget, grant, settings)
        expiry = time.monotonic() + duration
        acquired_at = datetime.now(UTC)
        raw_movie = adapter.current(expiry)
        active_id = [identifier]
        movie = Broadcast(
            raw_movie.platform, raw_movie.account, raw_movie.external_id, raw_movie.title,
            room_id=raw_movie.room_id, streamer_id=streamer_id, platform_started_at=raw_movie.platform_started_at,
        )
        started = comment_collection_floor(mode, acquired_at, movie.platform_started_at)

        def _recheck_same_movie(cancel: threading.Event | None = None) -> bool | None:
            try:
                if cancel is not None:
                    return adapter.same_live(movie, min(expiry, time.monotonic() + 5), cancel=cancel)
                return adapter.same_live(movie, expiry)
            except Restricted:
                if cancel is not None and (cancel.is_set() or stop.is_set()):
                    return None
                if hasattr(stop, "stop_session"):
                    stop.stop_session("restricted")
                else:
                    if not getattr(stop, "end_reason", None):
                        stop.end_reason = "restricted"
                    stop.set()
                return False
            except Exception as exc:
                if isinstance(exc, ExternalHeld) and exc.transient:
                    raise
                logger.warning("twitcasting recheck_live failed session=%s error=%s", active_id[0], type(exc).__name__)
                return None

        def _collect_with_anon(save, deadline, comment_stop) -> str:
            pending_anon: dict[str, int] = {}
            ws_thread = None
            session_key = active_id[0]
            helper_local_stop = threading.Event()
            helper_stop = _HelperStop(comment_stop, helper_local_stop)
            if http_client is None or ws_url is not None:
                ws_thread = threading.Thread(
                    target=run_anonymous_ws_helper,
                    args=(engine, session_key, movie.external_id, ws_url, settings, helper_stop),
                    kwargs={"pending_numbers": pending_anon, "budget": budget},
                    name=f"tc-anon-ws-{session_key[:8]}",
                    daemon=True,
                )
                ws_thread.start()

            def _save_enriched(events: list[Comment]) -> int:
                if pending_anon:
                    enriched = [
                        Comment(
                            e.event_id, e.body, e.author, e.received_at, e.posted_at,
                            author_id=e.author_id, author_name=e.author_name,
                            is_anonymous=e.is_anonymous,
                            anonymous_number=pending_anon.get(e.event_id, e.anonymous_number) if e.is_anonymous else e.anonymous_number,
                            stream_offset_ms=e.stream_offset_ms, recording_offset_ms=e.recording_offset_ms,
                        )
                        for e in events
                    ]
                    return save(enriched)
                return save(events)

            try:
                return adapter.collect(
                    movie, _save_enriched, started, deadline, comment_stop,
                    engine=engine, session_id=active_id[0],
                )
            finally:
                # 収集が自力で終わっても補助の接続・予算消費を続けさせない（専用Eventを先に立てる）。
                helper_local_stop.set()
                if ws_thread is not None:
                    # 回収まで録画側の所有を維持する。管理プロセスの待機期限はRecorderが管理する。
                    ws_thread.join()

        return run_capture(
            engine, settings, recording, movie, f"https://twitcasting.tv/{account}",
            TWITCASTING_QUALITY[settings["recording"]["recording_quality"]], max(0.0, expiry - time.monotonic()),
            _collect_with_anon, stop, identifier=identifier, mode=mode,
            recheck_live=_recheck_same_movie, recheck_progress=_recheck_same_movie, on_converged=on_converged,
            on_broadcast_ready=on_broadcast_ready, on_session_id=on_session_id,
            session_id_box=active_id,
        )
    finally:
        if owned_client:
            http.close()


def probe_live(target: Target, grant: LiveGrant) -> tuple[str, Path | None]:
    if (not target.dedicated or not isinstance(grant, LiveGrant) or not grant.shared_budget_confirmed
            or not math.isfinite(grant.expires)
            or not 1 <= grant.api_requests <= API_LIMIT or not 5 <= grant.duration <= API_WINDOW_SECONDS
            or time.time() + grant.duration >= grant.expires):
        raise ExternalHeld("対象・期間・共有枠を明示した短時間試験許可が必要です")
    try:
        validate_account("twitcasting", grant.account)
    except StreamerError:
        raise ExternalHeld("試験対象のアカウントを確認できません") from None
    target.check_owner()
    with exclusive(target.run_lock, create=True):
        _, settings = target.load()
        data, _, recording = target.directories(settings)
        if target.endpoint.exists() or target.stop_file.exists() or not target.media_ready(settings, recording):
            raise ExternalHeld("停止確認と録画先の分離が必要です")
        if read_json(data / ".live-recorder-owner.json") != {"project_root": str(target.root), "path": str(data)}:
            raise ExternalHeld("専用DBの所有を確認できません")
        client_id = os.environ.get(settings["credentials"]["twitcasting_client_id_env"])
        secret = os.environ.get(settings["credentials"]["twitcasting_client_secret_env"])
        if not client_id or not secret:
            raise ExternalHeld("許可対象の専用Basic認証が必要です")
        shared = integrate_shared_control(checked_local_path(configured_path(os.environ["LOCALAPPDATA"])))
        if not shared.is_dir() or overlaps(target.root, shared):
            raise ExternalHeld("Windowsユーザーの固定共通領域を確認できません")
        if not shared.joinpath("owner.json").is_file():
            raise ExternalHeld("固定共通領域の所有を確認できません")
        with exclusive(shared / "external.lock", create=True), httpx.Client(
            base_url="https://apiv2.twitcasting.tv", auth=httpx.BasicAuth(client_id, secret),
            trust_env=False, follow_redirects=False, headers={"Accept": "application/json", "X-Api-Version": "2.0"},
        ) as http:
            budget = Budget(shared / "external-budget.sqlite3")
            adapter = TwitCasting(http, budget, grant, settings)
            expiry = time.monotonic() + min(grant.duration, grant.expires - time.time())
            movie = adapter.current(expiry)
            budget.reserve(MEDIA_SCOPE, maximum=1, seconds=API_WINDOW_SECONDS, expires=grant.expires)
            started = datetime.now(UTC)
            engine = open_database(data / "live-recorder.sqlite3", settings["database"]["busy_timeout_ms"])
            try:
                return run_capture(
                    engine, settings, recording, movie, f"https://twitcasting.tv/{grant.account}",
                    TWITCASTING_QUALITY[settings["recording"]["recording_quality"]],
                    max(0, expiry - time.monotonic()),
                    lambda save, deadline, stop: adapter.collect(movie, save, started, deadline, stop),
                    threading.Event(),
                )
            finally:
                engine.dispose()
