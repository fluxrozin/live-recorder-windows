"""Instagram Live の通知・個別確認と視聴者経路。通信は専用ローカル入力に限定する。"""

import math
import queue
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

from .capture import Broadcast, Comment, run_capture, same_known_live
from .database import sessions
from .external import Budget, ExternalHeld
from .instagram_trial import LedgerUnavailable, ReauthRequired, TrialHalt
from .media import LocalDash, MediaTools
from .monitor import ProbeResult
from .retry_budget import budget_owner_key, get_budget, record_backoff, record_gap, reserve_attempt
from .streamers import validate_account

LOCAL_REF = "instagram_local"
LOCAL_NAME = "LIVE_RECORDER_INSTAGRAM_SYNTHETIC"
DISABLED = "Instagram Liveの実接続は無効です。接続条件と試験許可を確認してください"
AUTH = {"instagram_expired", "instagram_unset"}
DENIED = AUTH | {"instagram_restricted", "instagram_revoked"}


@dataclass(frozen=True)
class Live:
    host: str
    host_id: str
    broadcast_id: str
    public: bool
    port: int | None
    title: str = ""
    started_at: datetime | None = None
    manifest: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Page:
    broadcast_id: str
    comments: tuple[Comment, ...]
    cursor: str | None = None
    ended: bool = False


class ViewerError(Exception):
    """視聴経路からは既知の理由コードだけを受け取る。"""

    def __init__(self, reason: str, retry_after: float = 60):
        self.reason = reason if reason in DENIED | {
            "rate_limited_429", "identity_unconfirmed", "instagram_follow_unknown",
            "instagram_poll_unset", "instagram_disconnected", "instagram_detail_pending",
            "instagram_detail_unavailable", "instagram_budget",
        } else "instagram_unknown"
        self.retry_after = retry_after
        super().__init__(self.reason)


class HybridWatch:
    """ログインした視聴者から見た関係を、許可済みのアカウントIDと照合する。"""

    def __init__(self, hosts: dict[str, str], poll_seconds: float | None):
        if poll_seconds is not None and (
            type(poll_seconds) not in (int, float) or not 0 < poll_seconds <= 86400
        ):
            raise ValueError("個別確認間隔は試験枠内の正の秒数で指定してください")
        self.hosts = hosts
        self.poll_seconds = poll_seconds
        self.following: dict[str, bool] = {}
        self.pending: dict[str, list[str]] = {}
        self.notifications = queue.Queue()
        self.disconnected = False

    def read_relationship(self, account: str, user: dict) -> bool | None:
        """プロフィール応答の user。欠落、矛盾、ID変更を未フォローと解釈しない。"""
        if not self.hosts.get(account):
            return
        if not isinstance(user, dict):
            user = {}
        relation = user.get("friendship_status")
        flags = []
        if "followed_by_viewer" in user:
            flags.append(user["followed_by_viewer"])
        if isinstance(relation, dict) and "following" in relation:
            flags.append(relation["following"])
        ids = [str(user[k]) for k in ("pk", "id") if k in user]
        if (ids and all(uid == self.hosts[account] for uid in ids)
                and str(user.get("username", "")).lower() == account
                and flags and type(flags[0]) is bool and all(f is flags[0] for f in flags)):
            return flags[0]
        return None

    def profile(self, account: str, user: dict, *, notify=True) -> None:
        previous = self.following.get(account)
        relation = self.read_relationship(account, user)
        if relation is None:
            self.following.pop(account, None)
        else:
            self.following[account] = relation
        if notify and previous is not self.following.get(account):
            self.pending.pop(account, None)
            self.notifications.put(("relationship", account))

    def push(self, payload: dict, *, seen=None, registering=False) -> None:
        """FBNS は再照合の合図。通知に含まれる URL は開かない。"""
        if not isinstance(payload, dict) or (self.disconnected and not registering) or "live_broadcast" not in f"{payload.get('collapse_key')} {payload.get('c')}":
            return
        try:
            query = parse_qs(urlsplit(str(payload.get("ig", ""))).query, max_num_fields=64)
        except ValueError:
            return
        ids = query.get("reel_id", [str(payload.get("s", ""))])
        bids = query.get("id", [])
        if len(ids) != 1 or len(bids) != 1 or not re.fullmatch(r"[0-9]{1,128}", bids[0]):
            return
        for account, uid in self.hosts.items():
            if uid == ids[0] and self.following.get(account) is True:
                self.enqueue(account, bids[0], seen)
                return

    def enqueue(self, account, bid, seen=None):
        pending = self.pending.setdefault(account, [])
        if bid in pending or len(pending) >= 16 or (seen is not None and (bid in seen or len(seen) >= 200)):
            return
        if seen is not None:
            seen.add(bid)
        pending.append(bid)
        if len(pending) == 1 and not self.disconnected:
            self.notifications.put(("push", account))

    def take(self, account):
        pending = self.pending.get(account)
        if not pending:
            return None
        bid = pending.pop(0)
        if not pending:
            self.pending.pop(account, None)
        return bid


class LocalViewer:
    """専用試験で注入する正規化済みの観測。URL、秘密、接続先を Web から受け取らない。"""

    credentials = {LOCAL_REF: (LOCAL_NAME, "ローカル試験専用・架空の値")}
    comment_seconds = 0.5
    charge_at_transport = False
    trial = None
    grant = None
    shutting_down = False

    def stopping(self):
        return False

    def __init__(self, *, hosts: dict[str, str], expires: float, maximum: int,
                 lookup: Callable[[str], Live | None], read_page: Callable[[str, str | None], Page],
                 poll_seconds: float | None = None, read_profile: Callable[[str], dict] | None = None):
        self.admission = threading.RLock()
        # 監視と単発の共通排他で管理する、まだ録画スレッドへ渡していないLIVE。
        self.pending_starts: dict[str, tuple[int, str, str, bool, ProbeResult]] = {}
        self._retry_live: tuple[Broadcast, Live, str] | None = None
        self.hosts = dict(hosts)
        self.expires = expires
        self.maximum = maximum
        self.lookup = lookup
        self.read_page = read_page
        self.watch = HybridWatch(self.hosts, poll_seconds)
        self.read_profile = read_profile
        self.blocked = None
        self.denied = set()

    @property
    def notifications(self):
        return self.watch.notifications

    def bind(self, target, secrets, on_denied, *, engine=None):
        self.on_denied = on_denied
        target.check_owner()
        if not target.dedicated or not math.isfinite(self.expires) or type(self.maximum) is not int or self.maximum < 1:
            raise ValueError(DISABLED)
        self.secrets = secrets
        self.budget = Budget(target.control / "instagram-local.sqlite3", lock_path=target.control / "instagram-local.lock")

    @property
    def generation(self):
        return trial.generation if (trial := self.trial) else None

    def can_start(self, broadcast, generation):
        # 台帳・送信排他を待つのは監視・録画共通ロックの外に限定する。
        try:
            if (trial := self.trial) and trial.check() not in (None, broadcast.external_id):
                return False
        except LedgerUnavailable:
            # 単発は開始不可、監視では確認済みのLIVEを保持して台帳だけを再確認する。
            return None
        except ExternalHeld:
            return False
        return self.still_current(broadcast, generation)

    def still_current(self, broadcast, generation):
        try:
            self._check(broadcast.account)
            if trial := self.trial:
                trial.ensure_permitted()
                if time.monotonic() >= trial.until_mono or self.cancelled.is_set():
                    return False
            return (not self.shutting_down and not self.stopping() and self.generation == generation
                    and self.hosts[broadcast.account] == broadcast.room_id)
        except (ViewerError, ExternalHeld):
            return False

    def _check(self, account):
        if self.blocked:
            raise ViewerError(self.blocked)
        if account in self.denied or not self.hosts.get(account) or time.time() >= self.expires:
            raise ViewerError("instagram_revoked")
        if not all(self.secrets.stored.get(name) for name, _ in self.credentials.values()):
            raise ViewerError("instagram_unset")

    def _reserve(self, account, *, monitoring=False, discovery=False):
        self._check(account)
        followed = self.watch.following.get(account)
        if monitoring:
            if followed is None:
                raise ViewerError("instagram_follow_unknown")
            if followed and self.watch.disconnected:
                raise ViewerError("instagram_disconnected")
        # 単発・監視で個別確認の間隔を共有する。SDKでは関係不明時も短縮しない。
        if discovery and (followed is False or (self.charge_at_transport and followed is None)):
            if self.watch.poll_seconds is None:
                raise ViewerError("instagram_poll_unset")
            self.budget.reserve("instagram-poll:" + self.hosts[account], maximum=1,
                                seconds=self.watch.poll_seconds, expires=self.expires)
        if not self.charge_at_transport:
            self.budget.reserve("instagram", maximum=self.maximum, seconds=86400, expires=self.expires)

    def _failure(self, exc, account):
        if self.shutting_down or self.stopping():
            return "shutdown"
        if isinstance(exc, LedgerUnavailable):
            return "instagram_unknown"
        if isinstance(exc, TrialHalt) and exc.code != 44:
            return "instagram_revoked"
        if isinstance(exc, ReauthRequired):
            exc = ViewerError("instagram_expired")
        if isinstance(exc, ExternalHeld):
            if self.trial and not exc.transient and not self.blocked:
                self.on_denied(None, "instagram_budget")
            return "instagram_budget"
        if isinstance(exc, ViewerError):
            if self.trial and exc.reason in DENIED and account in self.hosts:
                if exc.reason == "instagram_expired" and getattr(self, "web_required", False):
                    if self.blocked != exc.reason:
                        self.blocked = exc.reason
                        try:
                            self.trial.expire_media()
                        except ExternalHeld:
                            # DASH側ですでに台帳が停止していても親の両収集を止める。
                            self.on_denied(None, exc.reason)
                            return exc.reason
                else:
                    self.trial.stop()
            if self.trial and exc.reason in {"rate_limited_429", "instagram_budget"}:
                if exc.reason == "rate_limited_429":
                    self.trial.rate_limited(exc.retry_after)
                else:
                    self.trial.stop()
                self.on_denied(None, exc.reason)
            if exc.reason in AUTH:
                self.blocked = exc.reason
                self.on_denied(None, exc.reason)
            elif exc.reason in DENIED and account in self.hosts:
                self.denied.add(account)
                self.on_denied(account, exc.reason)
            if exc.reason == "rate_limited_429" and not self.trial:
                self.budget.cooldown("instagram", time.time() + max(1, exc.retry_after))
            return exc.reason
        return "instagram_unknown"

    def _observe(self, account, bid):
        return self.lookup(account)

    def relationship(self, account):
        return self.watch.following.get(account)

    def release_response(self, expected):
        if (cached := self._retry_live) and cached[0] is expected:
            self._retry_live = None

    def release_recording(self, item, reason):
        if reason == "broadcast_ended":
            self.notifications.put(("changed", item.account))
        elif reason == "failed" and self.watch.pending.get(item.account):
            self.notifications.put(("push", item.account))

    def check_relationship(self, account, followed):
        relation = self.relationship(account)
        if relation is None:
            raise ViewerError("instagram_follow_unknown", 1)
        if relation != followed:
            raise ViewerError("identity_unconfirmed")

    def resolve(self, account, *, monitoring=False, expected_id=None, current=None):
        self._notice_handled = not self.charge_at_transport
        try:
            if self.blocked:
                return ProbeResult("RESTRICTED", reason=self.blocked), None
            if monitoring and account not in self.watch.following and self.read_profile is not None:
                self._reserve(account)
                self.watch.profile(account, self.read_profile(account), notify=False)
            if current and not current():
                return ProbeResult("UNKNOWN"), None
            # 録画直前・再接続の配信ID照合は、対象を探す個別確認とは別。
            self._reserve(account, monitoring=monitoring, discovery=expected_id is None)
            retry = getattr(self, "_detail_retry", {}).get(account)
            pending = self.watch.pending.get(account)
            notice = pending[0] if monitoring and pending and not retry else None
            bid = (retry[0] if retry else notice) if monitoring else expected_id
            try:
                live = self._observe(account, bid)
            except LedgerUnavailable:
                if notice and not self._notice_handled:
                    # 通知を取り直さず、監視の通常の再確認タイマーで先頭から再開する。
                    return ProbeResult("UNKNOWN", reason="instagram_unknown", budget_wait=True), None
                raise
            finally:
                # 送信前の失敗で未照合の通知を取り除いたり即時再投入したりしない。
                followed = self.watch.following.get(account) is True
                if notice and self._notice_handled and followed and (not current or current()) and self.watch.pending.get(account) is pending:
                    self.watch.take(account)
                if (monitoring and (not notice or self._notice_handled) and followed and self.watch.pending.get(account)
                        and account not in getattr(self, "_detail_retry", {}) and not self.blocked):
                    self.notifications.put(("push", account))
            if live is None:
                return ProbeResult("OFFLINE"), None
            if monitoring and bid and live.broadcast_id != bid:
                raise ViewerError("identity_unconfirmed")
            if not live.host or not live.host_id or not live.broadcast_id:
                raise ViewerError("identity_unconfirmed")
            if (live.public is not True or live.host in self.denied
                    or not self.hosts.get(live.host) or self.hosts[live.host] != live.host_id):
                raise ViewerError("instagram_restricted")
            if (not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", live.broadcast_id)
                    or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", live.host_id)
                    or validate_account("instagram", live.host) != live.host
                    or (self.grant is None and (type(live.port) is not int or not 0 < live.port < 65536))
                    or (self.grant is not None and (live.port is not None or not live.manifest))):
                raise ViewerError("identity_unconfirmed")
            # room_id は Instagram では照合済みホストのアカウント ID。
            broadcast = Broadcast("instagram", live.host, live.broadcast_id, live.title, live.host_id,
                                  platform_started_at=live.started_at.isoformat() if live.started_at else None)
            return ProbeResult("LIVE", broadcast), live
        except ReauthRequired as exc:
            return ProbeResult("RESTRICTED", reason=self._failure(exc, account)), None
        except ExternalHeld as exc:
            if isinstance(exc, LedgerUnavailable) and expected_id and current and not self._notice_handled:
                # 録画直前の送信前。予約スレッドへ返して同じIDを維持する。
                raise
            if isinstance(exc, LedgerUnavailable) and expected_id and getattr(
                self, "_detail_retry", {}
            ).get(account, (None,))[0] == expected_id:
                return ProbeResult("UNKNOWN", reason="instagram_detail_pending", budget_wait=True), None
            reason = "instagram_poll_wait" if self.trial and exc.transient else self._failure(exc, account)
            return ProbeResult("UNKNOWN", reason=reason, budget_wait=True), None
        except Exception as exc:
            reason = self._failure(exc, account)
            return ProbeResult("RESTRICTED" if reason in DENIED else "UNKNOWN", reason=reason), None

    def preflight(self, expected, current=None, followed=None):
        probe, live = self.resolve(expected.account, expected_id=expected.external_id, current=current)
        if followed is not None and probe.reason == "instagram_follow_unknown":
            raise ViewerError(probe.reason, 1)
        if probe.reason == "instagram_detail_pending":
            raise ViewerError(probe.reason, 1 if probe.budget_wait else 0)
        return live if self.matches(expected, probe.broadcast) else None

    def record(self, recorder, item, max_seconds: float):
        expected = item.initial_broadcast
        generation = getattr(item, "instagram_generation", None) or self.generation
        watch = getattr(item, "instagram_watch", None)
        followed = watch[1] if watch and item.mode == "auto" else None

        def current():
            if item.stop.is_set() or recorder.admission_closed or not self.still_current(expected, generation):
                return False
            if item.mode != "auto":
                return True
            if followed is not None and self.relationship(item.account) not in (None, followed):
                return False
            target = recorder._instagram_target(item.account)
            return bool(target and target.id == item.streamer_id and target.registered and not target.archived_at
                        and target.monitoring_enabled and target.recording_enabled
                        and (not watch or target.display_name == watch[0]))

        while current():
            try:
                live = self.preflight(expected, current, followed)
                break
            except (ViewerError, LedgerUnavailable) as exc:
                retry = getattr(self, "_detail_retry", {}).get(item.account)
                reserved = retry and retry[0] == expected.external_id
                if not self.trial:
                    raise
                if isinstance(exc, ViewerError) and exc.reason not in {"instagram_detail_pending", "instagram_follow_unknown"}:
                    raise
                # 待機から戻っても両時計の期限前なら予約を維持する。送信は台帳で一度に限る。
                due = retry[1] if reserved else time.monotonic()
                delay = 1 if isinstance(exc, LedgerUnavailable) else max(0.01, exc.retry_after)
                remaining = self.expires - time.time()
                if remaining <= 0 or item.stop.wait(min(remaining, max(delay, due - time.monotonic()))):
                    return
        else:
            return
        if not current():
            return
        if not live:
            raise ValueError("Instagram Liveのホスト・配信ID・許可を再確認できません")
        tools = MediaTools.resolve(recorder.settings["paths"]["ffmpeg_bin"])

        def deny(reason):
            if self.trial and source.generation != self.trial.generation:
                return
            if reason.startswith("dash_"):
                # 台帳の停止理由・手動停止・終了処理を維持する。
                with recorder.lock:
                    if not item.stop.is_set() and not self.shutting_down:
                        restricted = reason == "dash_stopped"
                        recorder.stop_internal(item.id, reason="restricted" if restricted else "ended_unconfirmed",
                                               unconfirmed=not restricted)
                return
            self._failure(ViewerError(reason, retry_after=1), item.account)

        trial = self.trial
        # 取得済みの映像情報を保持し、配信固定の取引だけを再開する。
        def ready():
            if not current():
                return False
            if followed is not None:
                self.check_relationship(item.account, followed)
            return True

        while current():
            try:
                expires = trial.record(live.broadcast_id, current=ready) if trial else self.expires
                if expires is None or not ready():
                    return
                break
            except ViewerError as exc:
                if exc.reason != "instagram_follow_unknown":
                    raise
            except LedgerUnavailable:
                pass
            if item.stop.wait(1):
                return
        else:
            return
        source = LocalDash(live.broadcast_id, live.port, tools.ffmpeg, self.budget, self.maximum, expires, deny,
                           generation=generation, manifest=live.manifest,
                           hosts=tuple(self.grant.cdn_hosts) if self.grant else ())

        def recheck():
            result, current = self.resolve(item.account, expected_id=expected.external_id)
            if result.state == "RESTRICTED":
                with recorder.lock:
                    if not item.stop.is_set() and not self.shutting_down and not self.stopping():
                        recorder.stop_internal(item.id, reason="restricted")
                return False
            if result.state == "UNKNOWN":
                return None
            if not current or not self.matches(expected, result.broadcast):
                return False
            source.port = current.port
            source.manifest = current.manifest
            return True

        def collect(save, deadline, stop):
            return self.collect(recorder, item, save, deadline, stop)

        run_capture(
            recorder.engine, recorder.settings, recorder.recording, replace(expected, streamer_id=item.streamer_id),
            source, "best", min(max_seconds, expires - time.time()), collect, item.stop, identifier=item.id, mode=item.mode,
            recheck_live=recheck, on_converged=recorder.on_converged,
            on_broadcast_ready=lambda bid: recorder._bind_broadcast(item, bid),
            on_session_id=lambda sid: recorder._retarget(item, sid),
        )

    @staticmethod
    def matches(expected, observed):
        return bool(observed and observed.account == expected.account and
                    same_known_live("instagram", expected.external_id, expected.room_id, observed))

    def check_end(self, bid):
        return False

    def collect(self, recorder, item, save, deadline, stop):
        engine, session_id, broadcast = recorder.engine, item.id, item.initial_broadcast
        owner = budget_owner_key(item.mode, item.broadcast_id, session_id, "comment")
        settings = recorder.settings["recording"]
        limit = settings["reconnect_max_attempts"]
        delay = settings["streamlink"]["retry_initial_delay_seconds"]
        attempts = 0
        previous = get_budget(engine, owner)
        resuming = previous and previous["initial_used"]
        connecting = True
        with engine.connect() as db:
            cursor, received, started, page_start = db.execute(sessions.select().with_only_columns(
                sessions.c.comment_cursor, sessions.c.comment_saved, sessions.c.started_at, sessions.c.comment_received,
            ).where(sessions.c.id == session_id, sessions.c.broadcast_id == item.broadcast_id,
                    sessions.c.ended_at.is_(None), sessions.c.converged_at.is_(None))).one()
        end_reason = None

        def persist(**values):
            with engine.begin() as db:
                db.execute(sessions.update().where(
                    sessions.c.id == session_id, sessions.c.ended_at.is_(None), sessions.c.converged_at.is_(None),
                ).values(**values))

        def finish(result):
            persist(comment_end_reason=end_reason or result)
            return result

        def store(events, boundary):
            nonlocal received, end_reason, page_start
            try:
                received += save(events, cursor=boundary)
                page_start += len(events)
            except Exception:
                # 先行バッチは既に commit 済み。失敗分だけを数え、取得位置は進めない。
                with engine.connect() as db:
                    received, committed = db.execute(sessions.select().with_only_columns(
                        sessions.c.comment_saved, sessions.c.comment_received,
                    ).where(sessions.c.id == session_id)).one()
                end_reason = "comment_save_failed"
                missing = max(0, len(events) - (committed - page_start))
                page_start = committed + missing
                stats = {}
                if missing:
                    stats["comment_last_received_at"] = max(event.received_at for event in events).isoformat()
                persist(comment_received=page_start, comment_failed=sessions.c.comment_failed + missing,
                        comment_end_reason=end_reason, **stats)
                raise

        initialize = self.trial and cursor is None
        if initialize:
            # 初回ページの保存途中で落ちても、復旧時に現在時刻まで飛ばさない。
            cursor = str(int(datetime.fromisoformat(started).timestamp()) - 1)
        connected = interrupted = False

        def heartbeat():
            if stop.is_set() or time.monotonic() >= deadline:
                return
            try:
                if self.check_end(broadcast.external_id):
                    stop.stop_session("broadcast_ended")
            except Exception as exc:
                if isinstance(exc, ExternalHeld) and exc.transient:
                    return
                reason = self._failure(exc, broadcast.account)
                if reason in DENIED or reason in {"rate_limited_429", "instagram_budget"}:
                    stop.stop_session("restricted")

        def wait(seconds):
            # コメントのバックオフ中も状態確認の期限を独立に進める。
            until = min(deadline, time.monotonic() + seconds)
            while not stop.is_set():
                heartbeat()
                remaining = until - time.monotonic()
                if remaining <= 0 or stop.is_set():
                    return
                if self.trial:
                    remaining = min(remaining, self.heartbeat_seconds)
                if stop.wait(remaining) or time.monotonic() >= until:
                    return

        def failed():
            result = finish("partial" if received else "failed")
            if self.trial and not stop.is_set():
                stop.note_comment_progress(result)
                wait(max(0, deadline - time.monotonic()))
            return result

        while time.monotonic() < deadline and not stop.is_set():
            try:
                if connecting:
                    allowed, _, denied = reserve_attempt(engine, owner_key=owner, job_kind="comment", max_attempts=limit)
                    if not allowed:
                        if denied == "backoff_waiting":
                            wait(self.comment_seconds)
                            continue
                        record_gap(engine, session_id=session_id, job_kind="comment", gap_kind="boundary_unknown",
                                   reason="retry_denied:" + denied)
                        return failed()
                    if attempts or resuming:
                        persist(comment_reconnects=sessions.c.comment_reconnects + 1)
                    if attempts:
                        probe, _ = self.resolve(broadcast.account, expected_id=broadcast.external_id)
                        if not self.matches(broadcast, probe.broadcast):
                            if self.trial and probe.state == "OFFLINE":
                                stop.stop_session("broadcast_ended")
                            return failed()
                    connecting = False
                if initialize:
                    store([], cursor)
                    initialize = False
                self._reserve(broadcast.account)
                page = self.read_page(broadcast.external_id, cursor)
                if page.broadcast_id != broadcast.external_id or any(
                    not c.event_id.strip() or c.received_at.tzinfo is None or (c.posted_at and c.posted_at.tzinfo is None)
                    for c in page.comments
                ):
                    raise ViewerError("identity_unconfirmed")
                store(list(page.comments), page.cursor)
                connected = True
                if page.cursor is not None:
                    cursor = page.cursor
                if page.ended:
                    stop.stop_session("broadcast_ended")
                    break
            except Exception as exc:
                if isinstance(exc, ExternalHeld) and exc.transient:
                    # OS時計と待機タイマーの差、再起動後の残り待機。未送信のまま再待機する。
                    wait(self.comment_seconds)
                    continue
                reason = self._failure(exc, broadcast.account)
                if end_reason != "comment_save_failed":
                    end_reason = reason
                if self.trial and reason in {"rate_limited_429", "instagram_budget"}:
                    stop.stop_session("restricted")
                elif reason in DENIED:
                    stop.stop_session("restricted")
                record_gap(engine, session_id=session_id, job_kind="comment", gap_kind="boundary_unknown",
                           reason="instagram_comment:" + end_reason, started_at=datetime.now(UTC).isoformat())
                if reason in {"rate_limited_429", "instagram_unknown"} and attempts < limit and not stop.is_set():
                    pause = max(delay, exc.retry_after) if reason == "rate_limited_429" else delay
                    if self.trial:
                        pause = max(pause, self.comment_seconds)
                    record_backoff(engine, owner_key=owner, delay_seconds=pause)
                    interrupted = connecting = True
                    attempts += 1
                    delay = min(delay * 2, settings["streamlink"]["retry_max_delay_seconds"])
                    wait(pause + 0.05)
                    continue
                return failed()
            wait(self.comment_seconds + 0.025)
        if interrupted or not connected:
            return finish("partial" if received else "failed")
        return finish("complete")
