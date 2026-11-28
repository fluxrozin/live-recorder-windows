import asyncio
import json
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

from .capture import Broadcast, Comment, run_capture
from .configuration import configured_path
from .database import comments, open_database, sessions
from .external import Budget, ExternalHeld
from .files import checked_local_path, overlaps
from .media import TWITCASTING_QUALITY
from .retry_budget import record_gap
from .runtime import Target, exclusive, integrate_shared_control, read_json
from .streamers import StreamerError, validate_account

API_LIMIT = 60
API_WINDOW_SECONDS = 60
DECIMAL_ID = re.compile(r"[1-9][0-9]{0,31}")
SHARED_ANON_ID_RE = re.compile(r"c:tw\d+", re.ASCII)
PUBSUB_RESOLVE_URL = "https://twitcasting.tv/eventpubsuburl.php"
API_SCOPE = "twitcasting:official-api"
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


class TwitCasting:
    def __init__(self, http: httpx.Client, budget: Budget, grant: LiveGrant, settings: dict):
        self.http = http
        self.budget = budget
        self.grant = grant
        self.settings = settings
        self.requests = 0

    def _get(self, path: str, *, deadline: float, params: dict | None = None):
        if self.requests >= self.grant.api_requests or deadline <= time.monotonic():
            raise ExternalHeld("許可された試行上限または期限に達しました")
        self.budget.reserve(API_SCOPE, maximum=API_LIMIT, seconds=API_WINDOW_SECONDS, expires=self.grant.expires)
        min_gap = float(self.settings.get("monitoring", {}).get("twitcasting_min_gap_seconds", 1.0))
        wait_twitcasting_api_gap(min_gap)
        self.requests += 1
        policy = self.settings["monitoring"]["http"]
        remaining = min(deadline - time.monotonic(), self.grant.expires - time.time())
        if remaining <= 0:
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
            raise ExternalHeld(f"公式API応答: HTTP {response.status_code}")
        if len(response.content) > 1_000_000 or "json" not in response.headers.get("Content-Type", "").lower():
            raise ExternalHeld("公式APIの応答形式を確認できません")
        return response.json()

    def current(self, deadline: float) -> Broadcast:
        account = quote(self.grant.account, safe="")
        payload = self._get(f"/users/{account}/current_live", deadline=deadline)
        return parse_current_live(self.grant.account, payload)

    def collect(
        self, movie: Broadcast, save, started: datetime, deadline: float, stop: threading.Event, *,
        engine=None, session_id: str | None = None,
    ) -> str:
        policy = self.settings["comments"]["twitcasting"]
        max_errors = int(self.settings["recording"]["reconnect_max_attempts"])
        cursor = None
        confirmed = False
        had_gap = False
        consecutive_errors = 0
        polls = 0
        backoff = float(policy["twitcasting_comment_poll_seconds"])
        while not stop.is_set() and time.monotonic() < deadline:
            try:
                polls += 1
                if polls == 1 or polls % 4 == 0:
                    if self.current(deadline).external_id != movie.external_id:
                        if hasattr(stop, "stop_session"):
                            stop.stop_session("broadcast_ended")
                        else:
                            stop.set()
                        return "changed_broadcast"
                new_cursor, reached = self._comment_pages(movie, save, started, cursor, deadline, stop, policy["page_size"])
                consecutive_errors = 0
                backoff = float(policy["twitcasting_comment_poll_seconds"])
                if reached:
                    cursor = new_cursor
                    confirmed = True
                    if engine is not None and session_id is not None and cursor is not None:
                        with engine.begin() as conn:
                            conn.execute(sessions.update().where(sessions.c.id == session_id).values(comment_cursor=cursor))
                else:
                    had_gap = True
                    if engine is not None and session_id is not None:
                        record_gap(
                            engine, session_id=session_id, job_kind="comment", gap_kind="confirmed",
                            reason="twitcasting_page_limit_unreached", started_at=datetime.now(UTC).isoformat(),
                        )
            except Restricted:
                if hasattr(stop, "stop_session"):
                    stop.stop_session("restricted")
                else:
                    stop.set()
                return "restricted"
            except (ExternalHeld, ValueError, TypeError, KeyError, httpx.HTTPError, OverflowError) as exc:
                consecutive_errors += 1
                had_gap = True
                if engine is not None and session_id is not None:
                    record_gap(
                        engine, session_id=session_id, job_kind="comment", gap_kind="confirmed",
                        reason=f"twitcasting_poll_error:{str(exc)[:120]}", started_at=datetime.now(UTC).isoformat(),
                    )
                if consecutive_errors > max_errors:
                    return "partial" if confirmed else "failed"
                stop.wait(max(0.0, min(backoff, deadline - time.monotonic())))
                backoff = min(120.0, backoff * 2.0)
                continue
            stop.wait(max(0, min(policy["twitcasting_comment_poll_seconds"], deadline - time.monotonic())))
        if not confirmed:
            return "failed" if had_gap else "partial"
        return "partial" if had_gap else "complete"

    def _comment_pages(self, movie, save, started, cursor, deadline, stop, limit):
        path = f"/movies/{movie.external_id}/comments"
        params = {"slice_id": int(cursor), "limit": limit} if cursor else {"offset": 0, "limit": limit}
        highest = int(cursor or 0)
        offset = 0
        seen = set()
        for _ in range(40):
            if stop.is_set() or time.monotonic() >= deadline:
                break
            payload = self._get(path, params=params, deadline=deadline)
            if str(payload.get("movie_id")) != movie.external_id or type(payload.get("all_count")) is not int:
                raise ExternalHeld("コメントの配信同一性またはページ境界が不明です")
            items = payload.get("comments")
            if not isinstance(items, list) or len(items) > limit:
                raise ExternalHeld("コメント応答の形式を確認できません")
            events = []
            boundary = False
            new_ids = set()
            for item in items:
                event = parse_comment(item)
                number = int(event.event_id)
                new_ids.add(number)
                highest = max(highest, number)
                if (cursor and number <= int(cursor)) or _posted_before_start(event.posted_at, started):
                    boundary = True
                else:
                    events.append(event)
            save(events)
            if boundary or (cursor and "slice_id" in params and not items):
                return str(highest) if highest else None, True
            if "slice_id" in params:
                # A short page alone does not prove the saved boundary was reached.
                params = {"offset": 0, "limit": limit}
                continue
            if offset + len(items) >= payload["all_count"]:
                return str(highest) if highest else None, True
            if not new_ids - seen:
                break
            seen.update(new_ids)
            offset += len(items)
            params = {"offset": offset, "limit": limit}
        return cursor, False


class Restricted(ExternalHeld):
    pass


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


def _posted_before_start(posted: datetime | None, started: datetime) -> bool:
    """開始秒と同じ秒のコメントは落とさない（秒未満の差だけで先頭を欠落させない）。"""
    if posted is None:
        return False
    return int(posted.timestamp()) < int(started.timestamp())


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
    """視聴用WebSocketイベントから同一Movie ID・共通コメントIDの匿名番号を抽出する（要求§4.2.2）。"""
    if not isinstance(payload, dict):
        return None
    movie_id = str(payload.get("movie_id") or payload.get("movieId") or "")
    if movie_id and movie_id != expected_movie_id:
        return None
    comment_id = str(payload.get("id") or "")
    if not DECIMAL_ID.fullmatch(comment_id):
        return None
    author = payload.get("author")
    if not isinstance(author, dict) or not payload.get("isAnonymous"):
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


def apply_anonymous_number(engine, session_id: str, comment_id: str, anonymous_number: int) -> int:
    """同一セッション・匿名コメント行へ視聴用WS由来の匿名番号を反映する。"""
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


def run_anonymous_ws_helper(
    engine, session_id: str, movie_id: str, ws_url: str | None, settings: dict, stop, *,
    pending_numbers: dict[str, int] | None = None, connect_fn=None, resolve_fn=None,
) -> None:
    """視聴用WebSocketから匿名コメント番号を補助受信する（失敗しても公式API収集を止めない）。"""
    base_delay = float(settings["comments"]["twitcasting"]["anonymous_ws_retry_seconds"])
    max_delay = min(600.0, base_delay * 8.0)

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
        while not stop.is_set():
            try:
                target_url = ws_url or await asyncio.to_thread(resolver, movie_id)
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
                            matched = parse_ws_anonymous_number(item, movie_id)
                            if matched is not None:
                                cid, num = matched
                                if pending_numbers is not None:
                                    pending_numbers[cid] = num
                                    if len(pending_numbers) > 2000:
                                        pending_numbers.pop(next(iter(pending_numbers)))
                                apply_anonymous_number(engine, session_id, cid, num)
            except Exception:
                if stop.is_set():
                    break
                # Backoff with finite ceiling up to min(600s, base * 8)
                wait_end = time.monotonic() + delay
                while not stop.is_set() and time.monotonic() < wait_end:
                    await asyncio.sleep(min(0.25, max(0.0, wait_end - time.monotonic())))
                delay = min(max_delay, delay * 2.0)

    try:
        asyncio.run(_loop())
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
    streamer_id: int | None = None, on_broadcast_ready=None,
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
        raw_movie = adapter.current(expiry)
        movie = Broadcast(
            raw_movie.platform, raw_movie.account, raw_movie.external_id, raw_movie.title,
            room_id=raw_movie.room_id, streamer_id=streamer_id, platform_started_at=raw_movie.platform_started_at,
        )
        started = datetime.now(UTC)

        def _recheck_same_movie() -> bool:
            try:
                return adapter.current(expiry).external_id == movie.external_id
            except Restricted:
                if hasattr(stop, "stop_session"):
                    stop.stop_session("restricted")
                else:
                    stop.set()
                return False
            except ExternalHeld as exc:
                text = str(exc)
                if "配信中であることを確認できません" in text:
                    return False
                return True
            except Exception:
                return True

        def _collect_with_anon(save, deadline, comment_stop) -> str:
            pending_anon: dict[str, int] = {}
            ws_thread = None
            if http_client is None or ws_url is not None:
                ws_thread = threading.Thread(
                    target=run_anonymous_ws_helper,
                    args=(engine, identifier, movie.external_id, ws_url, settings, comment_stop),
                    kwargs={"pending_numbers": pending_anon},
                    name=f"tc-anon-ws-{identifier[:8]}",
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
                return adapter.collect(movie, _save_enriched, started, deadline, comment_stop, engine=engine, session_id=identifier)
            finally:
                if ws_thread is not None:
                    ws_thread.join(timeout=2.0)

        return run_capture(
            engine, settings, recording, movie, f"https://twitcasting.tv/{account}",
            TWITCASTING_QUALITY[settings["recording"]["recording_quality"]], max(0.0, expiry - time.monotonic()),
            _collect_with_anon, stop, identifier=identifier, mode=mode,
            recheck_live=_recheck_same_movie, on_converged=on_converged,
            on_broadcast_ready=on_broadcast_ready,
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
