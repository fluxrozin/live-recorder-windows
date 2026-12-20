"""サービス別独立監視スケジューラ（要求§5.2・§5.3・§5.4）。"""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import sqlalchemy as sa

from . import health
from .capture import (
    Broadcast,
    BroadcastIdentityConflict,
    ensure_broadcast,
    is_twitcasting_placeholder,
    mark_platform_ended,
    note_live_observation,
    same_known_live,
    same_tiktok_live,
)
from .database import broadcasts, sessions, streamers
from .logs import redact_diagnostic
from .reasons import capture_failure_reason
from .retry_budget import is_auto_recording_blocked, is_broadcast_auto_suppressed

logger = logging.getLogger("live_recorder_windows")


@dataclass
class ProbeResult:
    state: str  # LIVE / OFFLINE / UNKNOWN / ERROR / RESTRICTED
    broadcast: Broadcast | None = None
    reason: str = ""
    backoff: bool | None = None
    budget_wait: bool = False


@dataclass(frozen=True)
class InstagramWatchChange:
    account: str
    host_id: str
    generation: str
    start: bool
    deferred: bool = False


def patrol_attempt_seconds(rate: float) -> float:
    """持続レートから、確認1回の最短間隔（秒）を求める。"""
    return (60.0 / float(rate)) + 0.1


def max_patrol_interval_seconds(
    rate: float, per_streamer_seconds: float, monitored: int, *, halved: bool = False,
) -> float | None:
    """監視ONの人数で伸びる、1人あたりの確認間隔（秒）。対象が無ければ None。"""
    if monitored <= 0 or rate <= 0:
        return None
    spacing = patrol_attempt_seconds(rate) * (2.0 if halved else 1.0)
    return max(float(per_streamer_seconds), monitored * spacing)


def _should_backoff(probe: ProbeResult) -> bool:
    if probe.state in {"LIVE", "OFFLINE"}:
        return False
    if probe.backoff is not None:
        return probe.backoff
    return probe.state == "ERROR" or probe.reason in {"rate_limited_429", "http_403_unconfirmed"}


def _oldest_checked(rows: list[dict], checked: dict[int, float]) -> dict:
    """最終確認が最も古い対象を返す。未確認は 0.0、同時刻なら小さいIDを先にする。"""
    return min(rows, key=lambda row: (checked.get(row["id"], 0.0), row["id"]))


@dataclass
class EndingTrack:
    first_offline_monotonic: float
    broadcast_id: int


@dataclass
class ServiceMonitorStatus:
    platform: str
    configured_rate: float
    sent_count: int = 0
    skipped_internal: int = 0
    last_error: str | None = None
    next_allowed_at: str | None = None
    external_remaining: int | None = None
    last_cycle_at: str | None = None
    cycle_error: str | None = None


class MonitorScheduler:
    """両サービスの独立監視ループ・終了猶予・孤立再照合・公平巡回を管理する。"""

    def __init__(self, settings: dict, engine, recorder, events, *, probe_fn=None):
        self.settings = settings
        self.engine = engine
        self.recorder = recorder
        self.events = events
        self.probe_fn = probe_fn  # None の場合は外部通信を行わず安全に保留（実接続許可時のみ注入）
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._ending: dict[str, EndingTrack] = {}  # session_id -> EndingTrack
        self._orphan_since: dict[str, float] = {}  # session_id -> monotonic
        self._backoff_until: dict[int, float] = {}  # streamer_id -> monotonic
        self._backoff_delay: dict[int, float] = {}  # streamer_id -> seconds
        self._last_checked_monotonic: dict[int, float] = {}  # streamer_id -> monotonic
        self._live_noted: dict[int, tuple[float, bool]] = {}  # 最終LIVE記録時刻とツイキャスの正式タイトル待ち
        self._twitcasting_yield_toggle = False
        self._active_streak: dict[str, int] = {"tiktok": 0, "twitcasting": 0}
        self._status: dict[str, ServiceMonitorStatus] = {
            "tiktok": ServiceMonitorStatus("tiktok", settings["monitoring"]["tiktok_monitor_rate"]),
            "twitcasting": ServiceMonitorStatus("twitcasting", settings["monitoring"]["twitcasting_monitor_rate"]),
        }
        self.instagram = getattr(recorder, "instagram", None)
        if getattr(self.instagram, "auth_only", False):
            self.instagram = None
        self._instagram_due: dict[str, float] = {}
        if self.instagram is not None:
            self._status["instagram"] = ServiceMonitorStatus("instagram", 0)
        self.warnings: list[dict] = []

    def start(self) -> None:
        if self.settings["runtime"]["disable_scheduler"]:
            return
        if self.instagram is not None:
            thread = threading.Thread(target=self._instagram_loop, name="monitor-instagram", daemon=True)
            thread.start()
            self._threads.append(thread)
        for platform in ("tiktok", "twitcasting"):
            thread = threading.Thread(target=self._loop, args=(platform,), name=f"monitor-{platform}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def _instagram_loop(self):
        event, account = "connected", None
        pump = getattr(self.instagram, "pump", None)
        while not self.stop_event.is_set():
            try:
                if event:
                    self.instagram_event(event, account)
                if pump is not None and not self.stop_event.is_set():
                    self._pump_instagram(pump)
                # 通知切断中も未フォローの個別確認は独立して進める。
                with self.lock:
                    now = time.monotonic()
                    due = [key for key, when in self._instagram_due.items() if when <= now]
                for key in due:
                    self.instagram_event("timer", key)
            except Exception as exc:
                logger.warning("Instagram monitor failed error=%s", type(exc).__name__)
            try:
                event, account = self.instagram.notifications.get(timeout=0.25)
            except queue.Empty:
                event = None

    def _pump_instagram(self, pump):
        # 専用SDKの試験対象は1ホスト。登録・関係照会の途中でも設定変更を検出する。
        generation = self.instagram.generation
        with self.engine.connect() as connection:
            rows = connection.execute(self._instagram_targets().where(
                streamers.c.normalized_id.in_(self.instagram.hosts))).mappings().all()

        def current():
            if (not rows or self.stop_event.is_set() or self.recorder.admission_closed
                    or self.settings["runtime"]["disable_scheduler"] or generation != self.instagram.generation):
                return False
            return all((latest := self._instagram_row(row["id"])) is not None
                       and latest["updated_at"] == row["updated_at"] for row in rows)

        pump([row["normalized_id"] for row in rows], current=current)

    @staticmethod
    def _instagram_targets():
        return sa.select(streamers).where(
            streamers.c.platform == "instagram", streamers.c.registered.is_(True),
            streamers.c.archived_at.is_(None), streamers.c.monitoring_enabled.is_(True),
        )

    def instagram_event(self, event: str,
                        account: str | InstagramWatchChange | tuple[int, str, Broadcast, bool | None] | None = None):
        """通知と個別確認を同じ照合・録画経路へ渡す。復旧で巡回を前倒ししない。"""
        if self.instagram is None or self.settings["runtime"]["disable_scheduler"] or self.stop_event.is_set():
            return
        if getattr(self.instagram, "web_required", False) and self.instagram.blocked:
            return
        watch = self.instagram.watch
        change = account if isinstance(account, InstagramWatchChange) else None
        if change:
            account = change.account
        if event == "released":
            sid, generation, expected, previous = account
            key = expected.account
            with self.instagram.admission:
                # 変更・通知・単発側が先に引き取っていれば、空の探索や二重開始をしない。
                row = self._instagram_row(sid)
                if (not row or row["normalized_id"] != key or self.recorder.admission_closed
                        or not self.instagram.still_current(expected, generation)
                        or key in self.instagram.pending_starts or self.recorder.find_active_for_account("instagram", key)):
                    return
                relation = self.instagram.relationship(key)
                if not self.instagram.pending_watch(key) and (previous is None or previous is relation):
                    return
                if relation is False:
                    with self.lock:
                        if key in self._instagram_due:
                            return
                self.check_streamer(dict(row))
            return
        if event in {"connected", "disconnected"}:
            watch.disconnected = event == "disconnected"
            account = None
        elif event not in {"changed", "relationship", "push", "timer"} or not account:
            return
        if event == "timer":
            with self.lock:
                if self._instagram_due.get(account, float("inf")) > time.monotonic():
                    return
                self._instagram_due.pop(account)
        query = self._instagram_targets()
        if account:
            query = query.where(streamers.c.normalized_id == account)
        with self.engine.connect() as connection:
            rows = connection.execute(query).mappings().all()
        if not rows and account:
            with self.instagram.admission:
                self.instagram.pending_starts.pop(account, None)
        for row in rows:
            if self.stop_event.is_set():
                break
            key = row["normalized_id"]
            followed = watch.following.get(key)
            if event == "push" and not watch.pending.get(key):
                continue
            if event in {"push", "disconnected"} and followed is not True:
                continue
            if followed is False and event in {"connected", "changed", "relationship"}:
                with self.lock:
                    if key in self._instagram_due:
                        continue
            # 通知復旧と未フォローの巡回も、録画予約中に見送れば次の契機がない。
            watch_start = event == "connected" or (event == "timer" and followed is False)
            self.check_streamer(dict(row), change=change, watch_start=watch_start)

    def stop(self) -> int:
        self.stop_event.set()
        for thread in self._threads:
            thread.join(timeout=2.0)
        return sum(thread.is_alive() for thread in self._threads)

    def _rate_for(self, platform: str) -> float:
        key = "tiktok_monitor_rate" if platform == "tiktok" else "twitcasting_monitor_rate"
        return float(self.settings["monitoring"][key])

    def diagnostics(self) -> dict[str, dict]:
        with self.lock:
            result = {}
            for platform, st in self._status.items():
                if platform == "instagram":
                    # 通知と個別確認の併用。初期2サービスの巡回間隔・送信枠を表示しない。
                    continue
                mon = self.settings["monitoring"]
                result[platform] = {
                    "platform": platform,
                    "configured_rate": self._rate_for(platform),
                    "min_gap_seconds": float(mon.get(f"{platform}_min_gap_seconds", 3.0 if platform == "tiktok" else 1.0)),
                    "per_streamer_interval_seconds": int(mon.get(f"{platform}_per_streamer_interval_seconds", 8 if platform == "tiktok" else 3)),
                    "sent_count": st.sent_count,
                    "skipped_internal": st.skipped_internal,
                    "last_error": st.last_error,
                    "next_allowed_at": st.next_allowed_at,
                    "external_remaining": st.external_remaining,
                    "last_cycle_at": st.last_cycle_at,
                    "cycle_error": st.cycle_error,
                    "external_enabled": self.probe_fn is not None,
                }
            return result

    def _loop(self, platform: str) -> None:
        next_allowed = 0.0
        while not self.stop_event.is_set():
            rate = self._rate_for(platform)
            interval = (60.0 / rate) + 0.1
            with self.lock:
                self._status[platform].configured_rate = rate
            if self.settings["runtime"]["disable_scheduler"] or self.probe_fn is None:
                if self.stop_event.wait(min(interval, 86_400)):
                    return
                continue
            delay = self._patrol_delay(platform, time.monotonic(), next_allowed, interval)
            if delay > 0:
                if self.stop_event.wait(min(delay, 86_400)):
                    return
                with self.lock:
                    if self._status[platform].cycle_error is None:
                        self._status[platform].last_cycle_at = datetime.now(UTC).isoformat()
                continue
            try:
                self._tick_once(platform)
            except Exception as exc:
                error = type(exc).__name__
                with self.lock:
                    previous = self._status[platform].cycle_error
                    self._status[platform].cycle_error = error
                if previous != error:
                    logger.warning("monitor cycle failed platform=%s error=%s", platform, error)
                    self.events.notify("dashboard", "system")
            else:
                with self.lock:
                    previous = self._status[platform].cycle_error
                    self._status[platform].last_cycle_at = datetime.now(UTC).isoformat()
                    self._status[platform].cycle_error = None
                if previous:
                    self.events.notify("dashboard", "system")
            next_allowed = time.monotonic() + interval

    def _patrol_delay(self, platform: str, now_m: float, next_allowed: float, interval: float) -> float:
        """次の確認まで待つ秒数。0なら今すぐ1人を確認する。間隔未了の待機は見送りに数えない。"""
        due_at = self._next_due_at(platform, now_m)
        if due_at is None:
            return interval
        return min(interval, max(0.0, max(due_at, next_allowed) - now_m))

    def _next_due_at(self, platform: str, now_m: float) -> float | None:
        """次に確認できる単調時刻。監視対象が無ければ None。既に期限なら now_m 以下。"""
        with self.recorder.lock:
            active_streamer_ids = [
                item.streamer_id for item in self.recorder.active.values()
                if item.platform == platform and item.streamer_id is not None
            ]
        with self.engine.connect() as connection:
            targets = connection.execute(
                sa.select(streamers).where(
                    streamers.c.platform == platform,
                    streamers.c.registered.is_(True),
                    streamers.c.archived_at.is_(None),
                    streamers.c.monitoring_enabled.is_(True),
                )
            ).all()
            active_rows = []
            if active_streamer_ids:
                active_rows = connection.execute(
                    sa.select(streamers).where(streamers.c.id.in_(active_streamer_ids))
                ).all()
        if not targets and not active_rows:
            return None
        per_streamer_gap = (
            float(self.settings["monitoring"].get("tiktok_per_streamer_interval_seconds", 8))
            if platform == "tiktok"
            else float(self.settings["monitoring"].get("twitcasting_per_streamer_interval_seconds", 3))
        )
        with self.lock:
            backoffs = self._backoff_until.copy()
            checked = self._last_checked_monotonic.copy()
        earliest: float | None = None
        seen: set[int] = set()
        for row in (*active_rows, *targets):
            candidate = dict(row._mapping)
            if candidate["id"] in seen:
                continue
            seen.add(candidate["id"])
            running = self.recorder.find_active_for_account(platform, candidate["normalized_id"])
            if running is None and backoffs.get(candidate["id"], 0.0) > now_m:
                ready = backoffs[candidate["id"]]
            else:
                last = checked.get(candidate["id"])
                ready = now_m if last is None or per_streamer_gap <= 0 else last + per_streamer_gap
            if earliest is None or ready < earliest:
                earliest = ready
        return earliest

    def _tick_once(self, platform: str, *, now_monotonic: float | None = None) -> None:
        if platform == "twitcasting":
            # ツイキャス録画・コメント収集中は共有60req/60s枠でコメント収集を優先するため監視を間引く
            with self.recorder.lock:
                tc_active = any(a.platform == "twitcasting" for a in self.recorder.active.values())
            if tc_active:
                self._twitcasting_yield_toggle = not self._twitcasting_yield_toggle
                if self._twitcasting_yield_toggle:
                    with self.lock:
                        self._status[platform].skipped_internal += 1
                    return
        with self.recorder.lock:
            active_streamer_ids = [
                item.streamer_id for item in self.recorder.active.values()
                if item.platform == platform and item.streamer_id is not None
            ]
        with self.engine.connect() as connection:
            targets = connection.execute(
                sa.select(streamers).where(
                    streamers.c.platform == platform,
                    streamers.c.registered.is_(True),
                    streamers.c.archived_at.is_(None),
                    streamers.c.monitoring_enabled.is_(True),
                ).order_by(streamers.c.id.asc())
            ).all()
            active_rows = []
            if active_streamer_ids:
                active_rows = connection.execute(
                    sa.select(streamers).where(streamers.c.id.in_(active_streamer_ids))
                ).all()
        if not targets and not active_rows:
            return
        now_m = time.monotonic() if now_monotonic is None else now_monotonic
        per_streamer_gap = (
            float(self.settings["monitoring"].get("tiktok_per_streamer_interval_seconds", 8))
            if platform == "tiktok"
            else float(self.settings["monitoring"].get("twitcasting_per_streamer_interval_seconds", 3))
        )
        with self.lock:
            backoffs = self._backoff_until.copy()
            checked = self._last_checked_monotonic.copy()

        def _due(candidate) -> bool:
            running = self.recorder.find_active_for_account(platform, candidate["normalized_id"])
            if running is None and backoffs.get(candidate["id"], 0.0) > now_m:
                return False
            if per_streamer_gap > 0 and candidate["id"] in checked:
                if now_m - checked[candidate["id"]] < per_streamer_gap:
                    return False
            return True

        due_active = [dict(row._mapping) for row in active_rows if _due(dict(row._mapping))]
        active_ids = {dict(row._mapping)["id"] for row in active_rows}
        due_idle = []
        for row in targets:
            candidate = dict(row._mapping)
            if candidate["id"] in active_ids or not _due(candidate):
                continue
            if self.recorder.find_active_for_account(platform, candidate["normalized_id"]) is not None:
                continue
            due_idle.append(candidate)
        # 稼働中を優先しても、未稼働の対象から確認機会を奪い続けない。連続2回まで。
        streak = self._active_streak.get(platform, 0)
        if due_active and not (streak >= 2 and due_idle):
            chosen_active = _oldest_checked(due_active, checked)
            self._active_streak[platform] = streak + 1
            self.check_streamer(chosen_active, now_monotonic=now_m)
            return
        if due_idle:
            chosen_idle = _oldest_checked(due_idle, checked)
            self._active_streak[platform] = 0
            self.check_streamer(chosen_idle, now_monotonic=now_m)
            return
        self._active_streak[platform] = 0
        if not targets:
            with self.lock:
                self._status[platform].skipped_internal += 1
            return
        eligible = []
        for row in targets:
            candidate = dict(row._mapping)
            active = self.recorder.find_active_for_account(platform, candidate["normalized_id"])
            if active is None and backoffs.get(candidate["id"], 0.0) > now_m:
                continue
            if per_streamer_gap > 0 and candidate["id"] in checked:
                if now_m - checked[candidate["id"]] < per_streamer_gap:
                    continue
            eligible.append(candidate)
        if not eligible:
            with self.lock:
                self._status[platform].skipped_internal += 1
            return
        self.check_streamer(_oldest_checked(eligible, checked), now_monotonic=now_m)

    def check_streamer(self, streamer_row: dict, *, now_monotonic: float | None = None,
                       change: InstagramWatchChange | None = None, watch_start=False) -> ProbeResult:
        """単一配信者の状態を確認し、監視状態・終了猶予・自動録画起動を反映する。"""
        platform = streamer_row["platform"]
        if platform == "instagram":
            if self.instagram is None or not streamer_row["monitoring_enabled"] or self.settings["runtime"]["disable_scheduler"]:
                return ProbeResult("UNKNOWN", reason="external_probe_not_enabled")
            with self.instagram.admission:
                # 予約の有無と見送りの記録を、設定変更・予約解放と同じ排他で確定する。
                with self.recorder.lock:
                    row = self._instagram_row(streamer_row["id"])
                    if not row or self.stop_event.is_set() or self.recorder.admission_closed:
                        return ProbeResult("UNKNOWN")
                    generation = self.instagram.generation
                    account = row["normalized_id"]
                    request = self.instagram.current_change(account) if generation else None
                    if change and request is not change:
                        return ProbeResult("UNKNOWN", reason="instagram_revoked")
                    if generation and account in self.instagram.hosts:
                        watch_start = watch_start or bool(request and request.start)
                        active = self.recorder.find_active_for_account(platform, account)
                        if active and (active.broadcast_id is None or active.stopping):
                            if (watch_start and active.instagram_generation == generation
                                    and self.instagram.still_current(active.initial_broadcast, generation)):
                                self.instagram.watch_change = InstagramWatchChange(
                                    account, active.room_id, generation, start=True, deferred=True)
                            return ProbeResult("UNKNOWN", reason="instagram_detail_pending")
                        self.instagram.watch_change = None

                def current():
                    latest = self._instagram_row(row["id"])
                    return (not self.stop_event.is_set() and not self.recorder.admission_closed
                            and not self.settings["runtime"]["disable_scheduler"] and generation == self.instagram.generation
                            and latest is not None and latest["updated_at"] == row["updated_at"])

                pending = self.instagram.pending_starts.pop(account, None)
                if pending:
                    sid, version, owner, followed, verified = pending
                    if ((sid, version, owner) != (row["id"], row["updated_at"], generation)
                            or not self.instagram.still_current(verified.broadcast, owner)):
                        self.instagram.release_response(verified.broadcast)
                        # 旧版の待機復帰を新しい配信の探索に転用しない。
                        if not watch_start:
                            if generation == owner and self.instagram.watch.pending.get(account):
                                self.instagram.notifications.put(("push", account))
                            return ProbeResult("UNKNOWN", reason="instagram_revoked")
                        pending = None
                if pending:
                    relation = self.instagram.relationship(account)
                    if relation is None:
                        # 関係の再確認はpumpが担当。ここから個別照会や録画へ進まない。
                        self.instagram.pending_starts[account] = pending
                        with self.lock:
                            self._instagram_due[account] = time.monotonic() + 1
                        return ProbeResult("UNKNOWN", reason="instagram_follow_unknown")
                    if relation == followed:
                        # 後続のpushでも先頭の台帳確認を優先する。関係変更時は新しい方式で照合する。
                        result = self._apply_instagram(row, verified, generation)
                        if account not in self.instagram.pending_starts and self.instagram.watch.pending.get(account):
                            self.instagram.notifications.put(("push", account))
                        return result
                probe, _ = self.instagram.resolve(account, monitoring=True, current=current)
                if probe.broadcast and probe.broadcast.account != row["normalized_id"]:
                    # ゲストの結果でホストを予約せず、ホストの設定と世代も照合する。
                    with self.engine.connect() as connection:
                        host = connection.execute(self._instagram_targets().where(
                            streamers.c.normalized_id == probe.broadcast.account)).mappings().first()
                    if host and self.instagram.watch.following.get(host["normalized_id"]) is True:
                        verified, _ = self.instagram.resolve(host["normalized_id"], monitoring=True)
                        if self.instagram.matches(probe.broadcast, verified.broadcast):
                            self._apply_instagram(host, verified, generation)
                    probe = ProbeResult("UNKNOWN", reason="instagram_guest")
                return self._apply_instagram(row, probe, generation)
        if self.probe_fn is None:
            with self.lock:
                self._status[platform].skipped_internal += 1
            return ProbeResult("UNKNOWN", reason="external_probe_not_enabled")
        now_m = time.monotonic() if now_monotonic is None else now_monotonic
        now_iso = datetime.now(UTC).isoformat()
        try:
            probe = self.probe_fn(platform, streamer_row["normalized_id"])
            with self.lock:
                if probe.budget_wait:
                    self._status[platform].skipped_internal += 1
                else:
                    self._status[platform].sent_count += 1
        except Exception as exc:
            logger.warning(
                "probe failed platform=%s account=%s error=%s",
                platform, streamer_row["normalized_id"], redact_diagnostic(f"{type(exc).__name__}: {exc}")[:200],
            )
            probe = ProbeResult("ERROR", reason=capture_failure_reason(exc))

        if probe.budget_wait:
            # 共有枠の一時待機中は配信者の状態・連続失敗・バックオフを汚さずに見送る
            return probe

        with self.lock:
            if now_m < self._last_checked_monotonic.get(streamer_row["id"], float("-inf")):
                return probe
            return self._apply_probe(streamer_row, probe, platform, now_m, now_iso)

    def _instagram_row(self, sid):
        with self.engine.connect() as connection:
            return connection.execute(self._instagram_targets().where(streamers.c.id == sid)).mappings().first()

    def _apply_instagram(self, row, probe, generation):
        if probe.broadcast:
            permitted = self.instagram.can_start(probe.broadcast, generation)
            if permitted is False:
                self.instagram.release_response(probe.broadcast)
                return ProbeResult("UNKNOWN", reason="instagram_revoked")
        # 設定変更と予約を同じ順序で直列化。ここから先でSDKを待たない。
        with self.lock, self.recorder.lock:
            current = self._instagram_row(row["id"])
            if (not current or self.stop_event.is_set() or self.recorder.admission_closed
                    or self.settings["runtime"]["disable_scheduler"] or generation != self.instagram.generation
                    or current["updated_at"] != row["updated_at"]
                    or (probe.state != "RESTRICTED" and self.instagram.blocked)
                    or (probe.broadcast and not self.instagram.still_current(probe.broadcast, generation))):
                return ProbeResult("UNKNOWN", reason="instagram_revoked")
            if probe.broadcast and (permitted is None or self.instagram.relationship(row["normalized_id"]) is None):
                account = row["normalized_id"]
                followed = self.instagram.watch.following.get(account)
                if followed is None:
                    return ProbeResult("UNKNOWN", reason="instagram_follow_unknown")
                self.instagram.pending_starts[account] = (row["id"], row["updated_at"], generation, followed, probe)
                self._instagram_due[account] = time.monotonic() + 1
                return ProbeResult("UNKNOWN", reason="instagram_unknown", budget_wait=True)
            return self._apply_probe(dict(current), probe, "instagram", time.monotonic(), datetime.now(UTC).isoformat(),
                                     instagram_generation=generation)

    def _apply_probe(self, streamer_row: dict, probe: ProbeResult, platform: str, now_m: float, now_iso: str,
                     *, instagram_generation=None) -> ProbeResult:
        try:
            self._handle_state(streamer_row, probe, now_m, instagram_generation=instagram_generation)
        except BroadcastIdentityConflict:
            probe = ProbeResult("UNKNOWN", reason="identity_unconfirmed", backoff=False)

        warn_threshold = self.settings["monitoring"]["warning_consecutive_failures"]
        is_failure = _should_backoff(probe)
        sid = streamer_row["id"]
        if not is_failure:
            self._backoff_until.pop(sid, None)
            self._backoff_delay.pop(sid, None)
        else:
            http_cfg = self.settings["monitoring"]["http"]
            init_delay = max(1.0, float(http_cfg["retry_initial_delay_seconds"]))
            max_delay = max(init_delay, float(http_cfg["retry_max_delay_seconds"]))
            prev = self._backoff_delay.get(sid)
            delay = init_delay if prev is None else min(max_delay, prev * 2.0)
            self._backoff_delay[sid] = delay
            self._backoff_until[sid] = now_m + delay
        update_values: dict = {
            "monitor_state": "ERROR" if probe.state == "RESTRICTED" else probe.state,
            "last_checked_at": now_iso,
            "consecutive_failures": (streamers.c.consecutive_failures + 1) if is_failure else 0,
            "last_error": None if probe.state in {"LIVE", "OFFLINE"} else (probe.reason or probe.state),
            "updated_at": now_iso,
        }
        if platform == "instagram":
            account = streamer_row["normalized_id"]
            self._instagram_due.pop(account, None)
            if probe.state not in {"LIVE", "OFFLINE"}:
                update_values.pop("last_checked_at")
            watch = self.instagram.watch
            terminal = self.instagram.trial and probe.reason in {"rate_limited_429", "instagram_budget"}
            if not terminal and probe.state != "RESTRICTED" and time.time() < self.instagram.expires:
                if probe.reason == "instagram_detail_pending":
                    from .instagram_trial import DETAIL_DELAY

                    retry = getattr(self.instagram, "_detail_retry", {}).get(account)
                    self._instagram_due[account] = retry[1] if retry else now_m + DETAIL_DELAY
                elif watch.following.get(account) is False and watch.poll_seconds is not None:
                    delay = max(watch.poll_seconds, self._backoff_delay.get(sid, 0))
                    self._instagram_due[account] = now_m + delay
                elif probe.state == "OFFLINE" and self._ending:
                    self._instagram_due[account] = now_m + max(1, self.settings["monitoring"]["end_grace_seconds"])
                elif probe.reason in {"rate_limited_429", "instagram_budget", "instagram_unknown", "identity_unconfirmed"}:
                    self._instagram_due[account] = now_m + self.settings["monitoring"]["http"]["retry_initial_delay_seconds"]
        if probe.state == "LIVE":
            update_values["last_live_at"] = now_iso
        with self.engine.begin() as connection:
            update = streamers.update().where(streamers.c.id == sid)
            if platform == "instagram":
                update = update.where(streamers.c.monitoring_enabled.is_(True), streamers.c.archived_at.is_(None))
            consecutive = connection.scalar(
                update.values(**update_values)
                .returning(streamers.c.consecutive_failures)
            )
        self._last_checked_monotonic[sid] = now_m
        self._status[platform].last_error = update_values["last_error"]
        self._record_health(platform, probe, is_failure)
        if consecutive == warn_threshold:
            self.warnings.append({
                "at": now_iso, "platform": platform, "account": streamer_row["normalized_id"],
                "reason": probe.reason or probe.state,
            })
            self.warnings = self.warnings[-50:]

        self.events.notify("streamers", "dashboard", "system")
        return probe

    LIVE_NOTE_INTERVAL = 60.0  # 秒。最終LIVE確認は分単位で足りるため、毎回の確認では書き込まない

    def _note_live(self, broadcast_id: int | None, broadcast, now_m: float) -> None:
        """最終LIVE確認の書き込みを間引いても、ツイキャスの正式タイトルは届いた時点で反映する。"""
        if not broadcast_id:
            return
        title = (getattr(broadcast, "title", None) or "").strip()
        waiting = getattr(broadcast, "platform", None) == "twitcasting" and (
            not title or is_twitcasting_placeholder(broadcast.platform, broadcast.external_id, title)
        )
        last, was_waiting = self._live_noted.get(int(broadcast_id), (None, False))
        due = last is None or now_m - last >= self.LIVE_NOTE_INTERVAL
        if not due and not (was_waiting and title and not waiting):
            return
        try:
            with self.engine.begin() as connection:
                note_live_observation(connection, broadcast_id, title, datetime.now(UTC).isoformat() if due else None)
            self._live_noted[int(broadcast_id)] = (now_m if due else last, waiting)
        except Exception:
            logger.debug("live observation note failed", exc_info=True)

    def _record_health(self, platform: str, probe: ProbeResult, is_failure: bool) -> None:
        """サービス側の健全性だけを残す。配信者IDの誤り（未検出）や制限は経路の障害に数えない。"""
        if probe.state in {"LIVE", "OFFLINE"}:
            ok = True
        elif is_failure and probe.state != "RESTRICTED" and "not_found" not in (probe.reason or ""):
            ok = False
        else:
            return
        try:
            health.record(self.engine, platform, "monitor", ok, probe.reason or probe.state)
        except Exception:
            logger.debug("monitor health record failed", exc_info=True)

    def _stamp_platform_end(self, broadcast_id: int | None) -> None:
        if not broadcast_id:
            return
        with self.engine.begin() as connection:
            mark_platform_ended(connection, broadcast_id, datetime.now(UTC).isoformat())

    def _broadcast_id_for_session(self, session_id: str) -> int:
        with self.engine.connect() as connection:
            bid = connection.scalar(sa.select(sessions.c.broadcast_id).where(sessions.c.id == session_id))
        return int(bid or 0)

    def _seal_offline_tracks(self, platform: str, account: str, now_m: float, grace: float) -> None:
        """稼働中の取得が先に閉じても、猶予を満たした終了確認の時刻を配信へ残す。"""
        if not self._ending:
            return
        with self.engine.connect() as connection:
            rows = connection.execute(
                sa.select(sessions.c.id, sessions.c.broadcast_id, broadcasts.c.platform, broadcasts.c.account)
                .select_from(sessions.join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
                .where(sessions.c.id.in_(list(self._ending)))
            ).all()
        for row in rows:
            if row.platform != platform or row.account != account:
                continue
            track = self._ending.get(row.id)
            if track is None or now_m - track.first_offline_monotonic < grace:
                continue
            self._ending.pop(row.id, None)
            self._stamp_platform_end(track.broadcast_id or row.broadcast_id)

    def _handle_state(self, streamer_row: dict, probe: ProbeResult, now_m: float, *, instagram_generation=None) -> None:
        platform = streamer_row["platform"]
        account = streamer_row["normalized_id"]
        if probe.state != "LIVE" or probe.broadcast is None:
            clear_auto_hold = getattr(self.recorder, "clear_auto_hold", None)
            if clear_auto_hold is not None:
                clear_auto_hold(platform, account)
        active = self.recorder.find_active_for_account(platform, account)

        if probe.state == "RESTRICTED":
            if active is not None:
                initial = getattr(active, "initial_broadcast", None)
                broadcast = probe.broadcast
                if (
                    platform == "tiktok" and initial is not None and broadcast is not None
                    and not same_tiktok_live(
                        initial.stream_id, initial.room_id, broadcast.stream_id, broadcast.room_id,
                    )
                ):
                    raise BroadcastIdentityConflict("稼働中のTikTok配信と一致しません")
                self.recorder.stop_internal(active.id, reason="restricted")
            else:
                parked = self.recorder.open_session_id(platform, account)
                if parked:
                    self.recorder.close_open_session(parked, reason="restricted")
            return

        if probe.state == "LIVE" and probe.broadcast is not None:
            options = {"instagram_generation": instagram_generation} if instagram_generation else {}
            if instagram_generation:
                options["instagram_watch"] = (streamer_row["display_name"], self.instagram.watch.following[account])
            if active is None:
                parked_same = self.recorder.open_session_id(platform, account, probe.broadcast)
                parked_any = self.recorder.open_session_id(platform, account)
                if parked_any and parked_any != parked_same:
                    if platform == "tiktok" and parked_same is None:
                        with self.engine.connect() as connection:
                            known = connection.execute(broadcasts.select().where(
                                broadcasts.c.id == sa.select(sessions.c.broadcast_id).where(
                                    sessions.c.id == parked_any,
                                ).scalar_subquery(),
                            )).mappings().first()
                        if known and same_known_live(
                            platform, known["external_id"], known["room_id"], probe.broadcast,
                        ):
                            self._recheck_parked(parked_any, now_m)
                            return
                    self._ending.pop(parked_any, None)
                    self._orphan_since.pop(parked_any, None)
                    self.recorder.close_open_session(parked_any, reason="broadcast_ended")
                if parked_same:
                    self._ending.pop(parked_same, None)
                    self._orphan_since.pop(parked_same, None)
                    with self.engine.connect() as connection:
                        mode = connection.scalar(sa.select(sessions.c.mode).where(sessions.c.id == parked_same))
                    if mode == "instant":
                        if streamer_row["monitoring_enabled"]:
                            self.recorder.start_auto(probe.broadcast, streamer_row["id"], resume_instant=True, **options)
                        return
                    if not (streamer_row["monitoring_enabled"] and streamer_row["recording_enabled"]):
                        return
                    with self.engine.begin() as connection:
                        connection.exec_driver_sql("BEGIN IMMEDIATE")
                        existing_bid = ensure_broadcast(connection, replace(probe.broadcast, streamer_id=streamer_row["id"])).id
                    self._note_live(existing_bid, probe.broadcast, now_m)
                    suppressed, reason = is_broadcast_auto_suppressed(self.engine, existing_bid)
                    if suppressed:
                        self.recorder.close_open_session(
                            parked_same, reason=reason or "interrupted", unconfirmed=reason == "ended_unconfirmed",
                        )
                        return
                    blocked, block_reason = is_auto_recording_blocked(self.engine, existing_bid)
                    if blocked and block_reason != "backoff_waiting":
                        self.recorder.close_open_session(parked_same, reason="interrupted")
                        return
                    if blocked:
                        return
                    self.recorder.start_auto(probe.broadcast, streamer_row["id"], **options)
                    return
            if active is not None:
                if not same_known_live(
                    platform, getattr(active, "external_id", None), getattr(active, "room_id", None), probe.broadcast,
                ):
                    self.recorder.stop_internal(active.id, reason="broadcast_ended")
                    return
                # 終了猶予中または孤立候補からのLIVE復帰は元のセッションを維持する
                self._ending.pop(active.id, None)
                self._orphan_since.pop(active.id, None)
                self._note_live(getattr(active, "broadcast_id", None), probe.broadcast, now_m)
                return
            if not (streamer_row["monitoring_enabled"] and streamer_row["recording_enabled"]):
                return
            # 外部配信を登録・照合し、自動録画抑止がなければ自動開始する
            with self.engine.begin() as connection:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                existing_bid = ensure_broadcast(connection, replace(probe.broadcast, streamer_id=streamer_row["id"])).id
            self._note_live(existing_bid, probe.broadcast, now_m)
            suppressed, _ = is_broadcast_auto_suppressed(self.engine, existing_bid)
            if suppressed:
                return
            blocked, _ = is_auto_recording_blocked(self.engine, existing_bid)
            if blocked:
                return
            self.recorder.start_auto(probe.broadcast, streamer_row["id"], **options)
            return

        if probe.state == "OFFLINE":
            grace = self.settings["monitoring"]["end_grace_seconds"]
            session_id = active.id if active is not None else self.recorder.open_session_id(platform, account)
            if session_id is None:
                # 録画スレッドが猶予中に先へ収束しても、確認済み終了時刻は残す。
                self._seal_offline_tracks(platform, account, now_m, grace)
                return
            track = self._ending.get(session_id)
            if track is None:
                bid = (active.broadcast_id or 0) if active is not None else self._broadcast_id_for_session(session_id)
                self._ending[session_id] = EndingTrack(first_offline_monotonic=now_m, broadcast_id=bid)
                return
            if now_m - track.first_offline_monotonic < grace:
                return
            self._ending.pop(session_id, None)
            bid = track.broadcast_id or (
                active.broadcast_id if active is not None else self._broadcast_id_for_session(session_id)
            )
            self._stamp_platform_end(bid)
            if active is not None:
                self.recorder.stop_internal(active.id, reason="broadcast_ended")
            else:
                self.recorder.close_open_session(session_id, reason="broadcast_ended")
            return

        # UNKNOWN / ERROR: 単発・継続的なUNKNOWN/ERRORだけでは確認済みENDEDにしない。
        # 孤立セッション（両ジョブ停止＋確認不能）のみ有限再照合期限後に終了未確認として収束させる。
        if active is not None:
            if active.thread is not None and not active.thread.is_alive():
                active.orphan_candidate = True
            if active.orphan_candidate:
                since = self._orphan_since.setdefault(active.id, now_m)
                if now_m - since >= self.settings["monitoring"]["orphan_recheck_seconds"]:
                    self._orphan_since.pop(active.id, None)
                    self.recorder.stop_internal(active.id, reason="ended_unconfirmed", unconfirmed=True)
            return
        parked = self.recorder.open_session_id(platform, account)
        if parked is None:
            return
        self._recheck_parked(parked, now_m)

    def _recheck_parked(self, parked: str, now_m: float) -> None:
        since = self._orphan_since.setdefault(parked, now_m)
        if now_m - since >= self.settings["monitoring"]["orphan_recheck_seconds"]:
            self._orphan_since.pop(parked, None)
            self.recorder.close_open_session(parked, reason="ended_unconfirmed", unconfirmed=True)


def make_probe_fn(target, settings: dict, secrets, *, http_client=None, tiktok_http_client=None):
    """TikTok公開room APIおよびツイキャス公式APIへ接続する共通監視プローブを生成する。"""
    from urllib.parse import quote

    import httpx

    from .external import Budget, ExternalHeld
    from .files import checked_local_path
    from .tiktok import probe_room
    from .twitcasting import (
        API_LIMIT,
        API_SCOPE,
        API_WINDOW_SECONDS,
        probe_current_live_response,
        wait_twitcasting_api_gap,
    )

    shared = checked_local_path(target.control)
    budget = Budget(shared / "external-budget.sqlite3", lock_path=shared / "external.lock")
    shared_tt_client = tiktok_http_client or http_client or httpx.Client(trust_env=False, follow_redirects=False)

    def _probe(platform: str, normalized_id: str) -> ProbeResult:
        policy = settings["monitoring"]["http"]
        timeout = httpx.Timeout(policy["read_timeout_seconds"], connect=policy["connect_timeout_seconds"])
        expires = time.time() + 3600.0
        if platform == "tiktok":
            try:
                res = probe_room(shared_tt_client, budget, normalized_id, settings, expires=expires)
                broadcast = res.as_broadcast(normalized_id)
                return ProbeResult(res.state, broadcast, res.reason, backoff=res.backoff)
            except ExternalHeld as exc:
                return ProbeResult("UNKNOWN", None, str(exc), backoff=False, budget_wait=True)

        if platform == "twitcasting":
            names = settings["credentials"]
            cid = secrets.get(names["twitcasting_client_id_env"])
            csec = secrets.get(names["twitcasting_client_secret_env"])
            if not cid or not csec:
                return ProbeResult("UNKNOWN", None, "twitcasting_credentials_unset")
            try:
                budget.reserve(API_SCOPE, maximum=API_LIMIT, seconds=API_WINDOW_SECONDS, expires=expires, headroom=10)
            except ExternalHeld as exc:
                return ProbeResult("UNKNOWN", None, str(exc), backoff=False, budget_wait=True)
            owned = http_client is None
            client = http_client or httpx.Client(
                base_url="https://apiv2.twitcasting.tv", auth=httpx.BasicAuth(cid, csec),
                trust_env=False, follow_redirects=False,
                headers={"Accept": "application/json", "X-Api-Version": "2.0"},
            )
            try:
                min_gap = float(settings.get("monitoring", {}).get("twitcasting_min_gap_seconds", 1.0))
                wait_twitcasting_api_gap(min_gap)
                resp = client.get(f"https://apiv2.twitcasting.tv/users/{quote(normalized_id, safe='')}/current_live", timeout=timeout)
                remaining_header = resp.headers.get("X-RateLimit-Remaining")
                remaining_low = (
                    remaining_header is not None and remaining_header.isdecimal() and int(remaining_header) <= 8
                )
                if resp.status_code == 429 or remaining_header == "0" or remaining_low:
                    until = time.time() + API_WINDOW_SECONDS
                    ra = resp.headers.get("Retry-After", "")
                    if ra.isascii() and ra.isdecimal() and len(ra) <= 10:
                        until = max(until, time.time() + int(ra))
                    reset = resp.headers.get("X-RateLimit-Reset", "")
                    if reset.isascii() and reset.isdecimal() and len(reset) <= 12:
                        until = max(until, int(reset))
                    budget.cooldown(API_SCOPE, until)
                payload = None
                if resp.content and "json" in resp.headers.get("Content-Type", "").lower():
                    try:
                        payload = resp.json()
                    except ValueError:
                        payload = None
                state, broadcast, reason = probe_current_live_response(normalized_id, resp.status_code, payload)
                return ProbeResult(state, broadcast, reason, backoff=state not in {"LIVE", "OFFLINE"})
            finally:
                if owned:
                    client.close()

        return ProbeResult("UNKNOWN", None, f"unsupported_platform:{platform}")

    return _probe
