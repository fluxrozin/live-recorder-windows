"""自動・インスタント録画の共通サービス（UI・API・監視が同じ業務処理を呼ぶ）と変更通知。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import subprocess
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa

from . import health
from .capture import (
    Broadcast,
    BroadcastIdentityConflict,
    Comment,
    _finish_open_session,
    converge_comment_state,
    ensure_broadcast,
    find_broadcast,
    recover_publishing_segments,
    recover_recording_parts,
    run_capture,
    same_tiktok_live,
    tiktok_identity,
)
from .comment_srt import (
    COMMENT_DONE_STATES,
    SegmentClock,
    assign_comments,
    parse_media_gap_reason,
    segment_clock_from_row,
    segment_comment_state,
    segments_with_comments,
)
from .database import (
    EXTERNAL_ORIGIN,
    SESSION_ACCOUNT,
    SESSION_PLATFORM,
    SESSION_TITLE,
    STORAGE_REFERENCE,
    broadcasts,
    collection_gaps,
    comments,
    segments,
    sessions,
    source_platform,
    streamers,
)
from .logs import redact_diagnostic
from .media_ops import legacy_ass_files
from .reasons import capture_failure_reason, stored_reason_label
from .retry_budget import is_auto_recording_blocked, record_gap, suppress_broadcast_auto
from .streamers import StreamerError, canonical_watch_url, ensure_unregistered_streamer, parse_instant_url

logger = logging.getLogger("live_recorder_windows")

# 録画メトリクスの内部確認。ブラウザの取得周期や外部監視枠とは独立し、設定では変えない。
METRICS_INTERVAL_MS = 250


# 短いバッファリングは表示を切り替えない。取得を打ち切る期限とは独立。
MEDIA_WAIT_DISPLAY_SECONDS = 10
RECORDING_LABELS = {
    "preparing": "開始準備中", "starting": "録画開始待ち", "receiving": "録画中", "waiting_data": "データ受信待ち",
    "waiting_video": "映像受信待ち", "waiting_audio": "音声受信待ち",
    "saving": "動画を保存中", "reconnecting": "再接続待ち", "checking": "配信状態を再確認中",
    "budget_wait": "通信枠の回復待ち", "capacity_wait": "空き容量待ち", "finished": "録画終了", "stopping": "停止処理中",
}


def recording_activity_label(rows: list[dict]) -> str | None:
    """実録画が0件のとき、進行中の処理をサイドバーに示す。"""
    if not rows or any(row["receiving"] for row in rows):
        return None
    labels = {
        "コメント収集中" if row.get("recording_phase") == "finished" and row.get("comment_state") == "active"
        else row.get("recording_label", "取得状態を確認中")
        for row in rows
    }
    return labels.pop() if len(labels) == 1 else "録画・収集の処理中"


def confirmed_gap(job: str):
    return sa.and_(
        collection_gaps.c.session_id == sessions.c.id,
        collection_gaps.c.job_kind == job, collection_gaps.c.gap_kind == "confirmed",
    )


def recording_failed():
    # 取得失敗の根拠がある終了だけ。現物の確認が必要な区間は「保留」を優先する。
    attempt = sa.exists().where(
        confirmed_gap("recording"),
        sa.or_(*(collection_gaps.c.reason.startswith(code, autoescape=True) for code in (
            "empty_recording_attempt", "recording_attempt_failed", "finalize_failed", "capacity_exceeded",
        ))),
    )
    return sa.and_(
        sessions.c.ended_at.is_not(None),
        ~sa.exists().where(segments.c.session_id == sessions.c.id),
        sa.or_(sa.func.coalesce(sessions.c.end_reason, "") == "failed", attempt),
    )


def id_list(ids):
    """ID の一覧を1つの値（JSON）で渡す。件数が多くても SQLite の引数上限に掛からない。"""
    values = sa.func.json_each(json.dumps(list(ids))).table_valued("value")
    return sa.select(values.c.value)


def _has_shift():
    # dump_timeline_shifts は補正点がなければ NULL を保存する。補正を無効にしても検出履歴は残る。
    return sa.exists().where(
        segments.c.session_id == sessions.c.id, segments.c.state == "valid",
        segments.c.timeline_shifts_json.not_in(("", "[]")),
    )


def _external_matches(platform: str, stored_external: str | None, stored_room: str | None, observed: str) -> bool:
    if platform != "tiktok":
        return stored_external == observed
    known_stream, known_room = tiktok_identity(stored_external, stored_room)
    observed_stream, observed_room = tiktok_identity(observed, None)
    if observed_room and not observed_stream:
        return same_tiktok_live(known_stream, known_room, None, observed_room)
    # 照会側が生のRoom IDだけのときも、保存済みStream IDを別配信にしない。
    if observed_stream and known_room == observed_stream and known_stream != observed_stream:
        return same_tiktok_live(known_stream, known_room, None, observed_stream)
    return same_tiktok_live(known_stream, known_room, observed_stream, observed_room)

# 覚えておくセッション数。録画一覧の1ページ（最大200件）とホームの直近分が押し出し合わない数。
COMMENT_SEGMENT_CACHE_SIZE = 512


class CommentSegmentCache:
    """収集完了のセッションの「コメントが入る区間ID」をプロセス内で覚える（上限付きLRU・スレッド安全）。

    キーは判定の入力すべて（収集状態、コメントの件数と最大id、有効な区間）。コメントは追加とセッションごとの
    削除だけで時刻を書き換えないため、コメント側の変化は件数と最大idに表れる。
    """

    def __init__(self, size: int = COMMENT_SEGMENT_CACHE_SIZE):
        self._size = size
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple, frozenset[str]] = OrderedDict()

    def get(self, key: tuple) -> frozenset[str] | None:
        with self._lock:
            found = self._entries.get(key)
            if found is not None:
                self._entries.move_to_end(key)
            return found

    def put(self, key: tuple, found: frozenset[str]) -> None:
        with self._lock:
            self._entries[key] = found
            self._entries.move_to_end(key)
            while len(self._entries) > self._size:
                self._entries.popitem(last=False)


INSTANT_SECONDS = 24 * 3600
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{8,64}", re.ASCII)
SERVICE_LABEL = {"instagram": "Instagram Live", "twitcasting": "ツイキャス", "tiktok": "TikTok", "fixture": "ローカル試験入力"}
MODE_LABEL = {"instant": "手動", "auto": "自動", "external": "外部動画"}
# 外部動画の配信日時の根拠（external_metadata.date_source）のうち、時刻まで分かるもの
TIMED_DATE_SOURCES = ("filename", "manual", "mtime-duration")


def heatmap_counts(spans, zone: tzinfo) -> dict:
    """録画の(開始, 終了)から、曜日（0=日〜6=土）×時刻（0〜23時台）の回数と最大値を返す。

    1本の録画が1分以上かかった時間帯を数える。同じ日・同じ時間帯に重なる録画（再接続の分割、
    複数アカウントの同時配信）は1回にまとめる。
    """
    slots = set()
    for started, ended in spans:
        # 夏時間などでも実時間で進むよう、UTCで区切る
        cursor, end = started.astimezone(UTC), ended.astimezone(UTC)
        while cursor < end:
            local = cursor.astimezone(zone)
            next_hour = cursor + timedelta(hours=1) - timedelta(
                minutes=local.minute, seconds=local.second, microseconds=local.microsecond,
            )
            if min(next_hour, end) - cursor >= timedelta(minutes=1):
                slots.add((local.date(), local.hour))
            cursor = next_hour
    counts = [[0] * 24 for _ in range(7)]
    for day, hour in slots:
        counts[day.isoweekday() % 7][hour] += 1
    return {"counts": counts, "max": max(map(max, counts))}


class Rejected(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


class Events:
    """変更領域の通知（状態確定後に呼ぶ）。購読者数・キューに上限を持ち、溢れたら再同期を促す。"""

    MAX_SUBSCRIBERS = 16

    def __init__(self):
        self.loop: asyncio.AbstractEventLoop | None = None
        self.subscribers: set[asyncio.Queue] = set()

    def notify(self, *regions: str) -> None:
        loop = self.loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._publish, regions)

    def _publish(self, regions) -> None:
        for queue in list(self.subscribers):
            payload = regions
            if queue.full():
                while not queue.empty():
                    queue.get_nowait()
                payload = ("*",)
            queue.put_nowait(payload)

    def subscribe(self) -> asyncio.Queue:
        if len(self.subscribers) >= self.MAX_SUBSCRIBERS:
            raise Rejected(503, "通知購読の上限に達しています")
        queue = asyncio.Queue(maxsize=32)
        self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self.subscribers.discard(queue)


@dataclass
class Active:
    id: str
    platform: str
    account: str
    mode: str
    started: datetime
    stop: threading.Event
    broadcast_id: int | None = None
    streamer_id: int | None = None
    external_id: str | None = None
    room_id: str | None = None
    thread: threading.Thread | None = None
    stopping: bool = False
    manual_stop: bool = False
    end_reason: str | None = None
    ended_unconfirmed: bool = False
    orphan_candidate: bool = False
    initial_broadcast: Broadcast | None = None
    instagram_generation: str | None = None
    instagram_watch: tuple[str, bool] | None = None


class Recorder:
    def __init__(
        self, target, settings, engine, recording: Path, secrets, events: Events, *,
        on_converged=None, allow_external: bool = False, tiktok_http_client=None, instagram=None,
    ):
        self.target, self.settings, self.engine = target, settings, engine
        self.recording, self.secrets, self.events = recording, secrets, events
        self.on_converged = on_converged
        self.on_activity_changed = None
        self.allow_external = allow_external
        self.instagram = instagram
        if instagram is not None:
            if allow_external or not target.dedicated:
                raise ValueError("Instagramの試験は外部接続を無効にした専用環境に限ります")
            instagram.bind(target, secrets, self._instagram_denied, engine=engine)
        self.tiktok_http_client = tiktok_http_client
        self.active: dict[str, Active] = {}
        # 予約を解放しても健全性記録・通知中のスレッドは停止時の回収対象。
        self._finishing: dict[threading.Thread, threading.Event] = {}
        self._finishing_instagram = 0
        self._flv_lock = threading.Lock()
        self._flv_probes: dict[threading.Thread, threading.Event] = {}
        self.requests: dict[str, dict] = {}
        self.failures: deque[dict] = deque(maxlen=20)
        self.lock = threading.RLock()
        self.ready_media = False
        self._uncertain: dict[tuple[str, str], dict] = {}
        self.auto_holds: dict[tuple[str, str], str] = {}
        self.ticker_stop = threading.Event()
        self.ticker_thread = None
        self._deadline_lock = threading.Lock()
        self._stop_deadline = float("inf")
        self._comment_deadline = float("inf")
        self._stop_signals = set()
        self._late_comments = set()
        self.admission_closed = False
        self._close_after_recording = False
        self.notices = None  # トレイ通知（server が Notices を渡す）
        self._started_noticed: set[str] = set()
        self._comment_segments = CommentSegmentCache()
        self._reset_live_changes()

    # ------------------------------------------------------------ 起動・終了
    def recover_interrupted(self) -> int:
        """未確定の取得は閉じない。held のまま同一LIVEの再確認で同じセッションへ戻せるようにする。"""
        now_iso = datetime.now(UTC).isoformat()
        settings = self.settings if hasattr(self, "settings") else None
        if settings is not None:
            recover_publishing_segments(self.engine, settings)
        recover_recording_parts(self.engine, now_iso, settings)
        with self.engine.begin() as connection:
            rows = connection.execute(sa.select(sessions, streamers.c.monitoring_enabled, streamers.c.registered,
                                               streamers.c.archived_at).select_from(
                sessions.join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id).outerjoin(
                    streamers, broadcasts.c.streamer_id == streamers.c.id,
                )
            ).where(sessions.c.ended_at.is_(None))).all()
            for row in rows:
                unmonitored_instant = row.mode == "instant" and not (
                    row.registered and row.monitoring_enabled and row.archived_at is None
                )
                if row.manual_stop or unmonitored_instant:
                    _finish_open_session(
                        connection, row, reason="manual_stop" if row.manual_stop else "ended_unconfirmed",
                        unconfirmed=not row.manual_stop,
                    )
                    continue
                values = {"recording_state": "held", "end_reason": "interrupted"}
                next_comment = converge_comment_state(row)
                if next_comment is not None:
                    values["comment_state"] = next_comment
                connection.execute(sessions.update().where(sessions.c.id == row.id, sessions.c.ended_at.is_(None)).values(**values))
            if rows:
                connection.execute(segments.update().where(
                    segments.c.session_id.in_([row.id for row in rows]),
                    segments.c.state == "pending",
                ).values(state="held", wall_ended_at=now_iso))
        for row in rows:
            record_gap(
                self.engine, session_id=row.id, job_kind="recording",
                gap_kind="worker_restart", reason="worker_restart",
            )
        return len(rows)

    def open_session_id(
        self, platform: str, account: str, external_id: Broadcast | str | None = None, mode: str | None = None,
    ) -> str | None:
        """同一アカウントの未終了セッション。配信IDと方式を渡したときはその組だけを返す。"""
        with self.engine.connect() as connection:
            expected_id = None
            if isinstance(external_id, Broadcast):
                match = find_broadcast(connection, external_id)
                if match is None:
                    return None
                expected_id = match.id
            rows = connection.execute(
                sa.select(
                    sessions.c.id, sessions.c.mode, sessions.c.broadcast_id, broadcasts.c.external_id, broadcasts.c.room_id,
                )
                .select_from(sessions.join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
                .where(
                    sessions.c.ended_at.is_(None),
                    broadcasts.c.platform == platform,
                    broadcasts.c.account == account,
                ).order_by(sessions.c.started_at.desc(), sessions.c.id.desc())
            ).all()
        matched = [
            row.id for row in rows
            if (external_id is None or row.broadcast_id == expected_id
                or (isinstance(external_id, str) and _external_matches(platform, row.external_id, row.room_id, external_id)))
            and (mode is None or row.mode == mode)
        ]
        return next(iter(matched), None)

    def close_open_session(self, session_id: str, *, reason: str, unconfirmed: bool = False) -> bool:
        """再開しないと分かった未終了セッションだけを確定終了する。保存済みコメントは失敗で上書きしない。"""
        with self.lock, self.engine.begin() as connection:
            if session_id in self.active:
                return False
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            row = connection.execute(
                sa.select(sessions).where(sessions.c.id == session_id, sessions.c.ended_at.is_(None))
            ).first()
            if row is None:
                return False
            _finish_open_session(connection, row, reason=reason, unconfirmed=unconfirmed)
        return True

    def start_ticker(self) -> None:
        self.ticker_thread = threading.Thread(target=self._tick, name="metrics", daemon=True)
        self.ticker_thread.start()

    def _reset_live_changes(self) -> None:
        self._live_badges: set[tuple] = set()
        self._live_labels: set[tuple] = set()
        self._live_sizes = None
        self._live_comments = None
        self._live_breakdown = None

    def _notify_live_changes(self, rows: list[dict]) -> None:
        """バッジや見出しが変わるときだけ一覧を作り直す。サイズと件数は数値更新に分ける。

        コメントの内訳（受信・重複除外・最終受信）は、重複だけを受けると保存件数が増えずに変わるため、
        数値更新（metrics）の対象に含める。コメントの一覧（comments）は保存件数が変わったときだけ読み直す。"""
        badges = {
            (row["id"], row["registered"], row["recording"], row["comment_state"], row["stopping"],
             row.get("recording_phase"), row.get("stalled_since"))
            for row in rows
        }
        labels = {(row["id"], row["broadcast_id"], row["broadcast_ended"], row["title"]) for row in rows}
        sizes = tuple(sorted((row["id"], row["size_bytes"]) for row in rows))
        comments = tuple(sorted((row["id"], row["comments"]) for row in rows))
        breakdown = tuple(sorted(
            (row["id"], row.get("comment_received"), row.get("comment_duplicates"), row.get("comment_saved"),
             row.get("comment_last_received_at") or "")
            for row in rows
        ))
        if badges != self._live_badges or labels != self._live_labels:
            regions = ["sessions"]
            if badges != self._live_badges:
                regions.append("streamers")
            self.events.notify(*regions)
        else:
            regions = []
            if sizes != self._live_sizes or comments != self._live_comments or breakdown != self._live_breakdown:
                regions.append("metrics")
            if comments != self._live_comments:
                regions.append("comments")
            if regions:
                self.events.notify(*regions)
        self._live_badges = badges
        self._live_labels = labels
        self._live_sizes = sizes
        self._live_comments = comments
        self._live_breakdown = breakdown

    def _tick(self) -> None:
        while not self.ticker_stop.wait(METRICS_INTERVAL_MS / 1000):
            if not self.active:
                self._reset_live_changes()
                continue
            try:
                rows = self.active_rows()
                self._notify_live_changes(rows)
                self._notice_recording_started(rows)
            except Exception as exc:
                logger.warning("metrics refresh failed: %s", type(exc).__name__)

    # ------------------------------------------------------------ トレイ通知（要求§18.3）
    def _notice_label(self, platform: str, account: str, title: str | None = None) -> str:
        name = account
        try:
            with self.engine.connect() as connection:
                display = connection.scalar(sa.select(streamers.c.display_name).where(
                    streamers.c.platform == platform, streamers.c.normalized_id == account,
                ).limit(1))
            if display:
                name = display
        except Exception:
            logger.debug("notice label read failed", exc_info=True)
        label = f"{name}（{SERVICE_LABEL.get(platform, platform)}）"
        return f"{label}：{title}" if title else label

    def _notice_recording_started(self, rows: list[dict]) -> None:
        """映像の書込が始まったセッションを1回だけ通知する（受付ではなく実開始）。"""
        if self.notices is None:
            return
        for row in rows:
            if row["recording"] and row["id"] not in self._started_noticed:
                self._started_noticed.add(row["id"])
                self.notices.add(
                    "recording_started", "録画を開始しました",
                    self._notice_label(row["platform"], row["account"], row.get("title")),
                    key=f"recording_started:{row['id']}",
                )
        self._started_noticed &= {row["id"] for row in rows}

    def _notice_end(self, item: Active, row, recording_failed: bool, reason: str | None) -> None:
        """終わった取得の失敗を通知する。利用者・設定・停止による終了は通知しない。"""
        if self.notices is None or row.end_reason in self._HEALTH_NEUTRAL_END:
            return
        label = self._notice_label(item.platform, item.account)
        if recording_failed:
            detail = stored_reason_label(redact_diagnostic(reason or "failed"))[:120]
            self.notices.add("recording_failed", "録画できませんでした", f"{label}　{detail}", key=f"recording_failed:{item.id}")
        if row.comment_state == "failed" or (row.comment_failed and not row.comment_saved):
            detail = stored_reason_label(redact_diagnostic(row.comment_end_reason or "comment_failed"))[:120]
            self.notices.add("comment_failed", "コメントを取得できませんでした", f"{label}　{detail}", key=f"comment_failed:{item.id}")

    def _start_flv_probe(self, thread: threading.Thread, cancel: threading.Event) -> bool:
        # 起動と停止時の一覧確定を直列化する。録画のDB待ちや停止通知とは排他を分ける。
        with self._flv_lock:
            if self.admission_closed:
                return False
            self._flv_probes = {t: event for t, event in self._flv_probes.items() if t.is_alive()}
            thread.start()
            self._flv_probes[thread] = cancel
            return True

    def cancel_flv_probes(self) -> list[threading.Thread]:
        # 受付閉鎖後。録画の予約や媒体の解放後も、通信から戻るまで管理プロセスが回収する。
        with self._flv_lock:
            for cancel in self._flv_probes.values():
                cancel.set()
            return list(self._flv_probes)

    def _signal_shutdown(self, signal: threading.Event) -> None:
        # _deadline_lock 内。手動停止などがDBを待っていても、取得側を先に起こす。
        signal.shutdown_deadline = self._stop_deadline
        signal.comment_shutdown_deadline = self._comment_deadline
        if not signal.is_set():
            vars(signal).setdefault("end_reason", "shutdown")
            signal.set()

    def begin_shutdown(self, deadline: float) -> None:
        # イベントループでは排他・DBを待たない。進行中の予約は下のロック内で回収する。
        self.admission_closed = True
        if begin := getattr(self.instagram, "begin_shutdown", None):
            begin(deadline)
        # 通常停止の途中でログオフを検出した場合も、確定中の子へ短い期限を伝える。
        with self._deadline_lock:
            self._stop_deadline = min(self._stop_deadline, deadline)
            self._comment_deadline = min(
                self._comment_deadline, self._stop_deadline,
                time.monotonic() + float(self.settings["runtime"]["comment_shutdown_timeout_seconds"]),
            )
            for signal in self._stop_signals:
                self._signal_shutdown(signal)

    def close_admission(self) -> None:
        self.begin_shutdown(time.monotonic() + 5)
        with self.lock:
            for item in self.active.values():
                if item.platform == "instagram" and not item.stopping and (
                    not item.stop.is_set() or getattr(item.stop, "end_reason", None) == "shutdown"
                ):
                    self.stop_internal(item.id, reason="shutdown")
        if suspend := getattr(self.instagram, "suspend", None):
            suspend(shutdown=True)

    def _instagram_busy_locked(self) -> bool:
        return bool(self._finishing_instagram) or any(
            item.platform == "instagram"
            and (getattr(item.stop, "reap_child", None) or (item.thread and item.thread.is_alive()))
            for item in self.active.values()
        )

    def _release_locked(self, item: Active) -> None:
        # shutdown のスナップショットと同じ排他で移す。セッションIDは再開時に再利用され得る。
        self.active.pop(item.id, None)
        self._finishing = {t: signal for t, signal in self._finishing.items() if t.is_alive()}
        if item.thread:
            self._finishing[item.thread] = item.stop
        if item.platform == "instagram":
            self._finishing_instagram += 1

    def shutdown(self, timeout: float | None = None) -> int:
        """停止対象を確定して終了させる。期限内に終わらなかったスレッド数を返す。"""
        self.ticker_stop.set()
        runtime_cfg = self.settings["runtime"]
        allowance = min(
            float(runtime_cfg["recording_shutdown_timeout_seconds"]),
            float(runtime_cfg["force_stop_boundary_seconds"]),
        )
        if timeout is not None:
            allowance = min(allowance, timeout)
        deadline = time.monotonic() + max(0.0, allowance)
        self.begin_shutdown(deadline)
        if getattr(self.instagram, "trial", None):
            self.instagram.blocked = "instagram_revoked"
        with self.lock:
            items = list(self.active.values())
            finishing = list(self._finishing.items())
            with self._deadline_lock:
                for item in items:
                    self._stop_signals.add(item.stop)
                    item.stopping = True
                    item.end_reason = item.end_reason or getattr(item.stop, "end_reason", None) or "shutdown"
                    item.stop.end_reason = item.end_reason
                    self._signal_shutdown(item.stop)
        if suspend := getattr(self.instagram, "suspend", None):
            suspend(shutdown=True)
        missed = set()
        for item in items:
            while item.thread and item.thread.is_alive() and (left := self._stop_deadline - time.monotonic()) > 0:
                if getattr(item.stop, "recording_complete", False) and not hasattr(item.stop, "comment_finished_at"):
                    left = min(left, self._comment_deadline - time.monotonic())
                    if left <= 0:
                        break
                item.thread.join(min(0.05, left))
            if getattr(item.stop, "reap_child", None) or (item.thread and item.thread.is_alive()):
                missed.add(item.stop)
        # 確定済みの停止理由は変えず、短縮も含めて同じ期限の残りだけ待つ。
        for thread, signal in finishing:
            while thread.is_alive() and (left := self._stop_deadline - time.monotonic()) > 0:
                thread.join(min(0.05, left))
            if thread.is_alive():
                missed.add(signal)
        with self._deadline_lock:
            self._stop_signals.difference_update(item.stop for item in items if item.stop not in missed)
            missed.update(self._late_comments)
            self._late_comments.clear()
        unreclaimed = len(missed)
        close = getattr(self.instagram, "close", None)
        if close is not None:
            if unreclaimed:
                with self.lock:
                    if self._instagram_busy_locked():
                        self._close_after_recording = True
                        return unreclaimed
            if not close(timeout=max(0, self._stop_deadline - time.monotonic())):
                unreclaimed += 1
        return unreclaimed

    # ------------------------------------------------------------ 開始（共通経路）
    def availability(self) -> tuple[bool, str]:
        if self.admission_closed:
            return False, "停止処理中のため新規録画の開始を受け付けません"
        media_ready = getattr(self.target, "media_ready", None)
        if callable(media_ready):
            self.ready_media = bool(media_ready(self.settings, self.recording))
        if self.settings["runtime"]["disable_scheduler"]:
            # 文言の disable_scheduler は理由コードの判定（scheduler_disabled）にも使う。
            return False, "保守モードのため新規録画の開始を止めています（設定 runtime.disable_scheduler）"
        if not self.ready_media:
            return False, "保存先が使えないため録画を開始できません"
        return True, ""

    def clear_auto_hold(self, platform: str, account: str) -> None:
        """自動録画を見送る理由が消えたとき、一覧の表示も消す。"""
        self._set_auto_hold(platform, account, None)

    def auto_hold(self, platform: str, account: str) -> str | None:
        with self.lock:
            return self.auto_holds.get((platform, account))

    def _set_auto_hold(self, platform: str, account: str, code: str | None) -> None:
        key = (platform, account)
        with self.lock:
            previous = self.auto_holds.get(key)
            if code is None:
                self.auto_holds.pop(key, None)
            else:
                self.auto_holds[key] = code
            changed = self.auto_holds.get(key) != previous
        if changed:
            self.events.notify("streamers")

    def _retarget(self, item: Active, session_id: str) -> None:
        """同一LIVEの未終了セッションへ、開始時に発行したIDを付け替える。"""
        if session_id == item.id:
            return
        old = item.id
        with self.lock:
            self.active.pop(old, None)
            item.id = session_id
            self.active[session_id] = item
            for payload in self.requests.values():
                if payload.get("session_id") == old:
                    payload["session_id"] = session_id

    def find_active_for_account(self, platform: str, account: str) -> Active | None:
        with self.lock:
            for item in self.active.values():
                if item.platform == platform and item.account == account:
                    return item
        return None

    def start_instant(self, url: str, request_id: str) -> dict:
        if not isinstance(url, str) or not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise Rejected(422, "URLまたは要求IDが不正です")
        try:
            platform, account, canonical = parse_instant_url(url, dedicated=self.target.dedicated)
        except StreamerError as exc:
            raise Rejected(exc.status, exc.message) from None

        if platform == "instagram":
            from .instagram import DISABLED

            if self.instagram is None or getattr(self.instagram, "auth_only", False):
                raise Rejected(409, DISABLED)
            with self.instagram.admission:
                with self.lock:
                    if request_id in self.requests:
                        return self.requests[request_id]
                    ok, reason = self.availability()
                    if not ok:
                        raise Rejected(409, reason)
                    generation = self.instagram.generation
                    existing = self.find_active_for_account(platform, account)
                    if generation and existing:
                        raise Rejected(409, "この配信はすでに録画中です", session_id=existing.id)
                    target = self._instagram_target(account)
                    pending = self.instagram.pending_starts.get(account)
                    if (pending and target and target.recording_enabled
                            and pending[:3] == (target.id, target.updated_at, generation)):
                        raise Rejected(409, "この配信者の自動録画を確認中です")
                probe, _ = self.instagram.resolve(account)
                if probe.state == "OFFLINE":
                    raise Rejected(409, "現在配信していません")
                if not probe.broadcast:
                    raise Rejected(409, stored_reason_label(probe.reason, "配信を確認できません"))
                initial = probe.broadcast
                if account != initial.account:
                    verified, _ = self.instagram.resolve(initial.account)
                    if not self.instagram.matches(initial, verified.broadcast):
                        raise Rejected(409, "ホストの配信を確認できません")
                    initial = verified.broadcast
                if not self.instagram.can_start(initial, generation):
                    raise Rejected(409, "対象または試験許可が変更されました")
                with self.lock:
                    if target != self._instagram_target(account) or not self.instagram.still_current(initial, generation):
                        raise Rejected(409, "対象または試験許可が変更されました")
                    return self._reserve_instant(platform, initial.account, canonical, request_id, initial, generation)
        return self._reserve_instant(platform, account, canonical, request_id)

    def _instagram_target(self, account):
        with self.engine.connect() as connection:
            return connection.execute(sa.select(streamers.c.id, streamers.c.registered, streamers.c.archived_at,
                                                streamers.c.monitoring_enabled, streamers.c.recording_enabled,
                                                streamers.c.display_name, streamers.c.updated_at).where(
                streamers.c.platform == "instagram", streamers.c.normalized_id == account)).first()

    def _reserve_instant(self, platform, account, canonical, request_id, initial=None, instagram_generation=None):
        with self.lock:
            if request_id in self.requests:
                return self.requests[request_id]
            if initial:
                with self.engine.connect() as connection:
                    try:
                        prior = find_broadcast(connection, initial)
                    except BroadcastIdentityConflict:
                        raise Rejected(409, "ホストの確認が必要です") from None
                    if prior and prior.platform_ended_at:
                        raise Rejected(409, "この配信は終了しています")
            if not self._flush_uncertain(platform, account):
                raise Rejected(409, "前回の終了記録が保存できていません。データベースの復旧後に再試行してください")
            ok, reason = self.availability()
            if not ok:
                raise Rejected(409, reason)
            if len(self.active) >= self.settings["recording"]["max_concurrent_recordings"]:
                raise Rejected(409, "同時録画上限に達しています")
            # 同一アカウントの取得予約・稼働・停止収束中の並列取得を禁止（要求§6.1.1）
            for existing in self.active.values():
                if existing.platform == platform and (
                    existing.account == account or (initial and existing.external_id == initial.external_id)
                ):
                    if existing.stopping:
                        raise Rejected(409, "対象の停止収束が完了するまで新規開始できません", session_id=existing.id)
                    raise Rejected(409, "この配信はすでに録画中です", session_id=existing.id)
            if platform == "twitcasting":
                self._require_twitcasting()
                runner = self._run_twitcasting
            elif platform == "tiktok":
                runner = self._run_tiktok
            elif platform == "instagram":
                runner = self._run_instagram
            else:
                runner = self._run_fixture

            sid = ensure_unregistered_streamer(self.engine, platform, account) if platform != "fixture" else None
            item = Active(uuid4().hex, platform, account, "instant", datetime.now(UTC), threading.Event(), streamer_id=sid,
                          initial_broadcast=initial, external_id=initial.external_id if initial else None,
                          room_id=initial.room_id if initial else None, instagram_generation=instagram_generation)
            item.thread = threading.Thread(
                target=self._guard, args=(item, runner, canonical), name="capture-" + item.id[:8], daemon=True,
            )
            self.active[item.id] = item
            result = {"session_id": item.id, "state": "accepted", "platform": platform, "mode": "instant"}
            self.requests[request_id] = result
            if len(self.requests) > 64:
                self.requests.pop(next(iter(self.requests)))
            item.thread.start()
        self.events.notify("sessions", "dashboard")
        return result

    def start_auto(self, broadcast: Broadcast, streamer_id: int, *, resume_instant: bool = False,
                   instagram_generation: str | None = None, instagram_watch: tuple[str, bool] | None = None) -> dict | None:
        """監視検知からの自動録画開始（インスタントと同じ共通予約・排他経路）。"""
        with self.lock:
            if self.admission_closed:
                return None
            if not self._flush_uncertain(broadcast.platform, broadcast.account):
                logger.warning(
                    "auto recording skipped platform=%s account=%s reason=end_state_unpersisted",
                    broadcast.platform, broadcast.account,
                )
                self._set_auto_hold(broadcast.platform, broadcast.account, "end_state_unpersisted")
                return None
            ok, reason = self.availability()
            if not ok:
                code = "scheduler_disabled" if "disable_scheduler" in reason else "media_unavailable"
                logger.warning("auto recording skipped platform=%s account=%s reason=%s", broadcast.platform, broadcast.account, reason)
                self._set_auto_hold(broadcast.platform, broadcast.account, code)
                return None
            if len(self.active) >= self.settings["recording"]["max_concurrent_recordings"]:
                logger.warning("auto recording skipped platform=%s account=%s reason=max_concurrent_recordings", broadcast.platform, broadcast.account)
                self._set_auto_hold(broadcast.platform, broadcast.account, "max_concurrent_recordings")
                return None
            for existing in self.active.values():
                if existing.platform == broadcast.platform and (
                    existing.account == broadcast.account
                    or (broadcast.platform == "instagram" and existing.external_id == broadcast.external_id)
                ):
                    self._set_auto_hold(broadcast.platform, broadcast.account, None)
                    return None
            if broadcast.platform == "twitcasting":
                try:
                    self._require_twitcasting()
                except Rejected as exc:
                    logger.warning("auto recording skipped platform=twitcasting account=%s reason=%s", broadcast.account, exc.message)
                    self._set_auto_hold(broadcast.platform, broadcast.account, "twitcasting_auth")
                    return None
                runner = self._run_twitcasting
            elif broadcast.platform == "instagram" and self.instagram is not None:
                if (not broadcast.external_id or not broadcast.room_id
                        or not self.instagram.still_current(broadcast, instagram_generation)):
                    return None
                runner = self._run_instagram
            elif broadcast.platform == "tiktok":
                runner = self._run_tiktok
            else:
                self._set_auto_hold(broadcast.platform, broadcast.account, None)
                return None
            with self.engine.connect() as connection:
                registered = connection.execute(sa.select(streamers.c.recording_enabled).where(
                    streamers.c.id == streamer_id, streamers.c.platform == broadcast.platform,
                    streamers.c.normalized_id == broadcast.account, streamers.c.registered.is_(True),
                    streamers.c.archived_at.is_(None), streamers.c.monitoring_enabled.is_(True),
                )).first()
                if registered is None or not (registered.recording_enabled or resume_instant):
                    self._set_auto_hold(broadcast.platform, broadcast.account, None)
                    return None
                row = find_broadcast(connection, broadcast)
                if row and (row.platform_ended_at or (not resume_instant and (
                    row.auto_suppressed_at or is_auto_recording_blocked(self.engine, row.id, connection=connection)[0]
                ))):
                    self._set_auto_hold(broadcast.platform, broadcast.account, None)
                    return None
            url = canonical_watch_url(broadcast.platform, broadcast.account)
            mode = "instant" if resume_instant else "auto"
            parked = self.open_session_id(broadcast.platform, broadcast.account, broadcast, mode=mode)
            if resume_instant and not parked:
                self._set_auto_hold(broadcast.platform, broadcast.account, None)
                return None
            item = Active(
                parked or uuid4().hex, broadcast.platform, broadcast.account, mode,
                datetime.now(UTC), threading.Event(), streamer_id=streamer_id,
                external_id=broadcast.external_id, room_id=broadcast.room_id, initial_broadcast=broadcast,
                instagram_generation=instagram_generation, instagram_watch=instagram_watch,
            )
            item.thread = threading.Thread(
                target=self._guard, args=(item, runner, url), name="capture-" + item.id[:8], daemon=True,
            )
            self.active[item.id] = item
            self._set_auto_hold(broadcast.platform, broadcast.account, None)
            item.thread.start()
        self.events.notify("sessions", "dashboard", "streamers")
        return {"session_id": item.id, "state": "accepted", "platform": broadcast.platform, "mode": mode}

    def _bind_broadcast(self, item: Active, broadcast_id: int) -> None:
        item.broadcast_id = broadcast_id
        with self.engine.connect() as connection:
            row = connection.execute(sa.select(broadcasts).where(broadcasts.c.id == broadcast_id)).mappings().first()
        if row is None:
            return
        if row["platform"] == "tiktok":
            stream_id, room_id = tiktok_identity(row["external_id"], row["room_id"])
            item.external_id = stream_id or room_id
            item.room_id = room_id or item.room_id
            return
        item.external_id = row["external_id"]

    def _require_twitcasting(self) -> None:
        names = self.settings["credentials"]
        if not (self.secrets.get(names["twitcasting_client_id_env"]) and self.secrets.get(names["twitcasting_client_secret_env"])):
            raise Rejected(409, "ツイキャスの認証情報が未設定です（設定の認証情報で登録し、再起動してください）")

    def _guard(self, item: Active, runner, url: str) -> None:
        error, shown = None, None
        with self._deadline_lock:
            self._stop_signals.add(item.stop)
            if self.admission_closed:
                self._signal_shutdown(item.stop)
        item.stop.capture_admission_lock = self.lock
        item.stop.start_flv_probe = self._start_flv_probe
        if item.platform == "instagram" and hasattr(self.instagram, "begin_shutdown"):
            item.stop.revoke_child = lambda: self.instagram.begin_shutdown(time.monotonic())
        try:
            if not item.stop.is_set():
                runner(item, url)
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            shown = redact_diagnostic(capture_failure_reason(exc))[:200]
        finally:
            # Jobの終了が未確認なら録画をactiveに残す。サービスは共通期限までしか
            # joinしない。以降の照会はこの録画の所有ハンドルだけを使う。
            if reap := getattr(item.stop, "reap_child", None):
                if item.platform == "instagram" and hasattr(self.instagram, "close"):
                    with self.lock:
                        self._close_after_recording = True
                while True:
                    try:
                        reap(time.monotonic() + 0.2)
                        item.stop.reap_child = None
                        logger.info("capture process tree reclaimed session_id=%s", item.id)
                        break
                    except (OSError, subprocess.TimeoutExpired):
                        time.sleep(0.2)
            with self._deadline_lock:
                self._stop_signals.discard(item.stop)
                if getattr(item.stop, "comment_finished_at", 0) >= self._comment_deadline:
                    self._late_comments.add(item.stop)
            pending = None
            try:
                with self.lock:
                    # 終了理由は手動停止などの状態変更と同じロック内で確定する（同時停止を completed で上書きしない）。
                    reason = item.end_reason or getattr(item.stop, "end_reason", None) or (
                        "manual_stop" if item.manual_stop else ("failed" if error else "completed")
                    )
                    pending = {
                        "item_id": item.id, "manual_stop": item.manual_stop, "end_reason": reason,
                        "ended_unconfirmed": reason == "ended_unconfirmed", "error": error,
                    }
                    self._write_end_locked(**pending)
                    self._release_locked(item)
                    self._uncertain.pop((item.platform, item.account), None)
            except Exception:
                logger.exception(
                    "capture end persist failed platform=%s account=%s", item.platform, item.account,
                )
                with self.lock:
                    self._release_locked(item)
                    if pending is not None:
                        self._uncertain[(item.platform, item.account)] = pending
            try:
                if error:
                    logger.warning(
                        "capture failed platform=%s session=%s mode=%s reason=%s",
                        item.platform, item.id, item.mode, redact_diagnostic(error)[:200],
                    )
                    self.failures.appendleft({
                        "at": datetime.now(UTC), "platform": item.platform, "account": item.account, "reason": shown,
                    })
                if item.platform == "instagram" and pending:
                    self.instagram.release_recording(item, pending["end_reason"])
                self._record_health(item, shown)
                self.events.notify("sessions", "dashboard", "history", "system", "streamers", "speech")
                if self.on_activity_changed is not None:
                    self.on_activity_changed()
            finally:
                if item.platform == "instagram":
                    with self.lock:
                        self._finishing_instagram -= 1
                        close = self._close_after_recording and not self._instagram_busy_locked()
                        if close:
                            self._close_after_recording = False
                    if close:
                        self.instagram.close(timeout=0)

    # 録画経路の異常に数えない終了。利用者・設定・停止・配信側の制限や終了は経路の健全性と無関係。
    _HEALTH_NEUTRAL_END = {"manual_stop", "config_disabled", "shutdown", "interrupted", "restricted"}

    def _record_health(self, item: Active, error: str | None) -> None:
        """終わった取得の結果を、サービス別の健全性記録（再起動後も保持）へ反映する。"""
        try:
            with self.engine.connect() as connection:
                row = connection.execute(sa.select(
                    sessions.c.recording_state, sessions.c.comment_state, sessions.c.end_reason,
                    sessions.c.comment_saved, sessions.c.comment_failed, sessions.c.comment_end_reason,
                ).where(sessions.c.id == item.id)).first()
            if row is None:
                return
            recording_failed, failed_reason = False, None
            if row.recording_state == "valid":
                health.record(self.engine, item.platform, "recording", True)
            elif row.end_reason not in self._HEALTH_NEUTRAL_END:
                # 動画が無い終了のうち、例外か、取得を試みて失敗した記録（録画の欠損）があるものだけを数える。
                # 取得を試す前に配信が終わっただけの場合は経路の失敗にしない（誤った異常表示を避ける）。
                with self.engine.connect() as connection:
                    attempt_gap = connection.scalar(sa.select(collection_gaps.c.reason).where(
                        collection_gaps.c.session_id == item.id, collection_gaps.c.job_kind == "recording",
                    ).order_by(collection_gaps.c.id.desc()).limit(1))
                if error or row.end_reason == "failed" or attempt_gap:
                    reason = error or attempt_gap or "failed"
                    recording_failed, failed_reason = True, reason
                    health.record(self.engine, item.platform, "recording", False, redact_diagnostic(reason)[:200])
            if row.comment_state == "failed" or (row.comment_failed and not row.comment_saved):
                reason = redact_diagnostic(row.comment_end_reason or "comment_failed")[:200]
                health.record(self.engine, item.platform, "comment", False, reason)
            elif row.comment_state in {"complete", "partial"}:
                health.record(self.engine, item.platform, "comment", True)
            self._notice_end(item, row, recording_failed, failed_reason)
        except Exception:
            logger.debug("capture health record failed", exc_info=True)

    def _instagram_denied(self, account, reason):
        # 認証失効は同じ認証を使う全取得、個別の制限は該当ホストだけを停止する。
        with self.lock:
            if self.admission_closed or getattr(self.instagram, "shutting_down", False):
                return
            for item in list(self.active.values()):
                if item.platform == "instagram" and (account is None or item.account == account):
                    self.stop_internal(item.id, reason="restricted")
        query = streamers.update().where(streamers.c.platform == "instagram", streamers.c.monitoring_enabled.is_(True))
        if account is not None:
            query = query.where(streamers.c.normalized_id == account)
        with self.engine.begin() as connection:
            connection.execute(query.values(monitor_state="ERROR", last_error=reason))
        self.events.notify("streamers", "dashboard")

    def _run_instagram(self, item: Active, url: str) -> None:
        try:
            self.instagram.record(self, item, INSTANT_SECONDS)
        finally:
            self.instagram.release_response(item.initial_broadcast)

    def _run_fixture(self, item: Active, url: str) -> None:
        broadcast = Broadcast("fixture", "loopback", uuid4().hex, "ローカル試験入力", streamer_id=item.streamer_id)
        run_capture(
            self.engine, self.settings, self.recording, broadcast, url, "best", INSTANT_SECONDS,
            lambda save, deadline, stop: _fixture_comments(self.recording, save, deadline, stop),
            item.stop, identifier=item.id, mode=item.mode,
            on_converged=self.on_converged,
            on_broadcast_ready=lambda bid: self._bind_broadcast(item, bid),
            on_session_id=lambda new_id: self._retarget(item, new_id),
        )

    def _run_twitcasting(self, item: Active, url: str) -> None:
        if not self.allow_external:
            raise Rejected(409, "専用試験対象では外部通信が既定で抑止されています")
        from .twitcasting import record_live

        record_live(
            self.target, self.settings, self.engine, self.recording, item.account, item.stop, item.id, item.mode,
            (self.secrets.get(self.settings["credentials"]["twitcasting_client_id_env"]),
             self.secrets.get(self.settings["credentials"]["twitcasting_client_secret_env"])),
            INSTANT_SECONDS, streamer_id=item.streamer_id, on_converged=self.on_converged,
            on_broadcast_ready=lambda bid: self._bind_broadcast(item, bid),
            on_session_id=lambda new_id: self._retarget(item, new_id),
        )

    def _run_tiktok(self, item: Active, url: str) -> None:
        if not self.allow_external:
            raise Rejected(409, "専用試験対象では外部通信が既定で抑止されています")
        from .tiktok import record_tiktok_live

        api_key = self.secrets.get(self.settings["credentials"]["sign_api_key_env"])
        record_tiktok_live(
            self.target, self.settings, self.engine, self.recording, item.account, item.stop, item.id, item.mode,
            api_key, INSTANT_SECONDS, streamer_id=item.streamer_id, on_converged=self.on_converged,
            on_broadcast_ready=lambda bid: self._bind_broadcast(item, bid),
            initial_broadcast=item.initial_broadcast, http_client=self.tiktok_http_client,
            on_session_id=lambda new_id: self._retarget(item, new_id),
        )

    # ------------------------------------------------------------ 停止（手動／設定／監視）
    def stop(self, session_id: str) -> dict:
        """利用者による手動停止：現セッション確定終了＋同一外部配信の自動録画抑止を永続化。"""
        with self.lock:
            item = self.active.get(session_id)
            with self.engine.begin() as connection:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                row = connection.execute(sa.select(sessions).where(sessions.c.id == session_id)).first()
                if item is None:
                    if row is None:
                        if any(r["session_id"] == session_id for r in self.requests.values()):
                            return {"session_id": session_id, "state": "finished"}
                        raise Rejected(404, "対象のセッションが見つかりません")
                    if row.ended_at is None:
                        raise Rejected(409, "対象の取得は復旧確認中です")
                    return {"session_id": session_id, "state": "finished"}
                broadcast_id = row.broadcast_id if row else item.broadcast_id
                if broadcast_id is None and item.initial_broadcast is not None:
                    broadcast_id = ensure_broadcast(connection, item.initial_broadcast).id
                if broadcast_id is not None:
                    suppress_broadcast_auto(self.engine, broadcast_id, "manual_stop", connection=connection)
                if row and not row.manual_stop:
                    connection.execute(sessions.update().where(sessions.c.id == session_id).values(
                        manual_stop=True, end_reason="manual_stop", ended_unconfirmed=False,
                    ))
                    now = datetime.now(UTC).isoformat()
                    connection.execute(collection_gaps.insert(), [
                        {"session_id": session_id, "job_kind": kind, "gap_kind": "manual_stop",
                         "reason": "manual_stop", "created_at": now}
                        for kind in ("recording", "comment")
                    ])
                if row is None:
                    # Unstarted admission checks this event inside its own write transaction.
                    item.stop.set()
            item.stopping = True
            item.manual_stop = True
            item.end_reason = item.stop.end_reason = "manual_stop"
            item.ended_unconfirmed = False
            item.stop.set()
        self.events.notify("sessions", "dashboard")
        return {"session_id": session_id, "state": "stopping"}

    def stop_internal(self, session_id: str, *, reason: str, unconfirmed: bool = False) -> bool:
        """監視・設定変更・制限による内部停止。手動停止の確定を優先する。"""
        with self.lock:
            item = self.active.get(session_id)
            if item is None:
                return False
            if item.manual_stop:
                return True
            # 回収中の設定変更で終了未確認などの停止理由と同一配信の自動抑止を消さない。
            if item.platform == "instagram" and reason == "config_disabled" and (prior := getattr(item.stop, "end_reason", None)):
                reason = prior
                unconfirmed = prior == "ended_unconfirmed"
            item.stopping = True
            item.end_reason = item.stop.end_reason = reason
            item.ended_unconfirmed = unconfirmed
            item.stop.set()
        self.events.notify("sessions", "dashboard")
        return True

    def _write_end_locked(
        self, item_id: str, manual_stop: bool, end_reason: str, ended_unconfirmed: bool, error: str | None,
    ) -> None:
        """停止理由を書く。呼び出し側がロックを持っている。"""
        with self.engine.begin() as connection:
            row = connection.execute(
                sa.select(sessions.c.id, sessions.c.broadcast_id, sessions.c.ended_at).where(sessions.c.id == item_id)
            ).first()
            if row is None:
                return
            reason = end_reason or ("manual_stop" if manual_stop else ("failed" if error else "completed"))
            connection.execute(sessions.update().where(sessions.c.id == item_id).values(
                end_reason=reason, manual_stop=manual_stop, ended_unconfirmed=ended_unconfirmed,
            ))
            if manual_stop and row.broadcast_id is not None:
                suppress_broadcast_auto(self.engine, row.broadcast_id, "manual_stop", connection=connection)
            if row.ended_at is None and (manual_stop or error):
                full = connection.execute(sa.select(sessions).where(sessions.c.id == item_id)).one()
                _finish_open_session(connection, full, reason=reason, unconfirmed=ended_unconfirmed)
            bid = row.broadcast_id
            sid = connection.scalar(sa.select(broadcasts.c.streamer_id).where(broadcasts.c.id == bid))
            if sid is not None:
                connection.execute(streamers.update().where(streamers.c.id == sid).values(
                    last_recorded_at=datetime.now(UTC).isoformat(),
                ))

    def _flush_uncertain(self, platform: str, account: str) -> bool:
        pending = self._uncertain.get((platform, account))
        if pending is None:
            return True
        try:
            self._write_end_locked(**pending)
        except Exception:
            logger.exception("capture end retry failed platform=%s account=%s", platform, account)
            return False
        self._uncertain.pop((platform, account), None)
        return True

    def stop_auto_for_streamer(self, platform: str, account: str) -> bool:
        """監視OFF／自動録画OFF時の自動セッションのみ確定終了（インスタント非干渉・手動停止抑止なし）。"""
        with self.lock:
            target = next(
                (item for item in self.active.values()
                 if item.platform == platform and item.account == account and item.mode == "auto"),
                None,
            )
            with self.engine.connect() as connection:
                parked = connection.scalars(sa.select(sessions.c.id).join(
                    broadcasts, broadcasts.c.id == sessions.c.broadcast_id,
                ).where(
                    broadcasts.c.platform == platform, broadcasts.c.account == account,
                    sessions.c.mode == "auto", sessions.c.ended_at.is_(None),
                )).all()
        stopped = self.stop_internal(target.id, reason="config_disabled") if target is not None else False
        for session_id in parked:
            if self.close_open_session(session_id, reason="config_disabled"):
                stopped = True
        return stopped

    def close_unmonitored_instant(self, platform: str, account: str) -> None:
        """監視対象から外れた復旧待ちのインスタント取得を収束させる。"""
        with self.lock:
            with self.engine.connect() as connection:
                parked = connection.scalars(sa.select(sessions.c.id).join(
                    broadcasts, broadcasts.c.id == sessions.c.broadcast_id,
                ).where(
                    broadcasts.c.platform == platform, broadcasts.c.account == account,
                    sessions.c.mode == "instant", sessions.c.ended_at.is_(None),
                )).all()
            for session_id in parked:
                self.close_open_session(session_id, reason="ended_unconfirmed", unconfirmed=True)

    # ------------------------------------------------------------ 読取
    def active_rows(self) -> list[dict]:
        with self.lock:
            items = list(self.active.values())
        rows = []
        with self.engine.connect() as connection:
            for item in items:
                size = None
                path = connection.scalar(
                    sa.select(segments.c.temporary_path).where(segments.c.session_id == item.id)
                    .order_by(segments.c.segment_no.desc()).limit(1)
                )
                if path:
                    try:
                        size = Path(path).stat().st_size
                    except OSError:
                        size = None
                saved = connection.execute(sa.select(
                    sessions.c.started_at, sessions.c.comment_state, broadcasts.c.title, broadcasts.c.platform_ended_at,
                    sessions.c.comment_received, sessions.c.comment_duplicates, sessions.c.comment_saved,
                    sessions.c.comment_last_received_at,
                ).join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id).where(sessions.c.id == item.id)).first()
                count = connection.scalar(sa.select(sa.func.count()).select_from(comments).where(comments.c.session_id == item.id))
                phase = getattr(item.stop, "recording_phase", None)
                stalled_since = None
                if item.stopping:
                    phase = "stopping"
                elif getattr(item.stop, "recording_complete", False):
                    phase = "finished"
                elif phase == "receiving":
                    last_tick, last_write = item.stop.media_progress
                    if time.monotonic() - last_tick >= MEDIA_WAIT_DISPLAY_SECONDS:
                        phase = "waiting_data"
                        stalled_since = datetime.fromtimestamp(last_write, UTC)
                    elif wait := getattr(item.stop, "track_wait", None):
                        phase, last_frame = wait
                        stalled_since = datetime.fromtimestamp(last_frame, UTC)
                elif phase is None:
                    phase = "receiving" if size else ("starting" if saved else "preparing")
                # トレイの停止確認用の録画稼働判定は、受信待ち・確定処理の表示から独立させる。
                recording = bool(size and phase not in {"finished", "stopping"})
                comment_state = getattr(item.stop, "comment_progress", None)
                if comment_state is None and saved is not None and saved.comment_state != "active":
                    comment_state = saved.comment_state
                rows.append({
                    "id": item.id, "platform": item.platform, "account": item.account, "mode": item.mode,
                    "started": datetime.fromisoformat(saved.started_at) if saved else item.started,
                    "stopping": item.stopping, "size_bytes": size, "comments": count,
                    "registered": saved is not None, "recording": recording, "comment_state": comment_state,
                    "receiving": phase == "receiving", "recording_phase": phase,
                    "recording_label": RECORDING_LABELS[phase], "stalled_since": stalled_since,
                    "title": saved.title if saved else "", "broadcast_id": item.broadcast_id,
                    "broadcast_ended": bool(saved and saved.platform_ended_at),
                    "comment_received": saved.comment_received if saved else 0,
                    "comment_duplicates": saved.comment_duplicates if saved else 0,
                    "comment_saved": saved.comment_saved if saved else 0,
                    "comment_last_received_at": saved.comment_last_received_at if saved else None,
                })
        return sorted(rows, key=lambda row: row["started"], reverse=True)

    def history(
        self, page: int, size: int, platform: str | None, mode: str | None,
        *, account: str | None = None, state: str | None = None, q: str | None = None, need: str | None = None,
        quality: str | None = None, origin: str | None = None, storage_mode: str | None = None,
        profile_id: str | None = None,
        date_from: str | None = None, date_to: str | None = None,
        date_from_utc: str | None = None, date_to_utc: str | None = None,
        accounts: list[tuple[str, str]] | None = None, session_id: str | None = None,
        session_ids: list[str] | None = None,
        extra_active_sessions: set[str] | tuple[str, ...] = (),
    ) -> tuple[list[dict], int]:
        seg_agg = (
            sa.select(
                segments.c.session_id,
                sa.func.count(segments.c.id).label("segment_count"),
                sa.func.count(sa.case((segments.c.state == "valid", 1))).label("file_count"),
                sa.func.count(sa.case((segments.c.state.in_(("invalid", "pending", "held")), 1))).label("unverified_count"),
                sa.func.count(sa.case((segments.c.state == "held", 1))).label("held_count"),
                sa.func.sum(sa.case((segments.c.state == "valid", segments.c.duration_ms))).label("duration_ms"),
                sa.func.sum(sa.case((segments.c.state == "valid", segments.c.size_bytes))).label("size_bytes"),
                sa.func.max(segments.c.srt_state).label("srt_state"),
                sa.func.max(segments.c.speech_state).label("speech_state"),
                sa.func.max(segments.c.ass_state).label("ass_state"),
                sa.func.max(segments.c.state).label("segment_state"),
                sa.func.group_concat(sa.distinct(segments.c.srt_state)).label("srt_states"),
                sa.func.group_concat(sa.distinct(segments.c.speech_state)).label("speech_states"),
                sa.func.group_concat(sa.distinct(segments.c.ass_state)).label("ass_states"),
                # 字幕3種のマトリクス用：有効な区間ごとの状態（重複を残す。最も悪い状態と完了数を出す）
                # 未生成（NULL）は group_concat で落ちないよう "-" にし、web.subtitle_matrix が None に戻す。
                # 「コメ」の列（comment_list）は _attach_comment_lists がコメントの処理状態から作る。
                *(
                    sa.func.group_concat(sa.case((segments.c.state == "valid", sa.func.coalesce(column, "-")))).label(label)
                    for column, label in (
                        (segments.c.speech_state, "speech_list"),
                        (segments.c.ass_state, "ass_list"), (segments.c.ass_kind, "ass_kind_list"),
                    )
                ),
            ).group_by(segments.c.session_id).subquery()
        )
        gap_count = sa.select(sa.func.count()).select_from(collection_gaps).where(
            collection_gaps.c.session_id == sessions.c.id, collection_gaps.c.gap_kind == "confirmed",
        ).scalar_subquery()
        uncertain_gaps = sa.select(sa.func.count()).select_from(collection_gaps).where(
            collection_gaps.c.session_id == sessions.c.id,
            collection_gaps.c.gap_kind.not_in(("confirmed", "manual_stop")),
        ).scalar_subquery()
        cmt_count = sa.select(sa.func.count()).select_from(comments).where(comments.c.session_id == sessions.c.id).scalar_subquery()
        query = (
            sa.select(
                sessions.c.id, sessions.c.started_at, sessions.c.ended_at, sessions.c.recording_state,
                sessions.c.comment_state, sessions.c.mode, sessions.c.end_reason, sessions.c.ended_unconfirmed,
                sessions.c.origin, sessions.c.storage_mode, sessions.c.started_at_known, sessions.c.speaker_profile_id,
                SESSION_PLATFORM, SESSION_ACCOUNT, SESSION_TITLE,
                broadcasts.c.platform_started_at, broadcasts.c.platform_ended_at,
                seg_agg.c.segment_count, seg_agg.c.file_count, seg_agg.c.unverified_count, seg_agg.c.held_count,
                seg_agg.c.duration_ms, seg_agg.c.size_bytes,
                seg_agg.c.srt_state, seg_agg.c.speech_state, seg_agg.c.ass_state, seg_agg.c.segment_state,
                seg_agg.c.srt_states, seg_agg.c.speech_states, seg_agg.c.ass_states,
                seg_agg.c.speech_list, seg_agg.c.ass_list, seg_agg.c.ass_kind_list,
                cmt_count.label("comments"), gap_count.label("gap_count"), uncertain_gaps.label("uncertain_gap_count"),
                sa.exists().where(confirmed_gap("recording")).label("recording_gap"),
                sa.exists().where(confirmed_gap("comment")).label("comment_gap"),
                recording_failed().label("recording_failed"), _has_shift().label("has_shift"),
            )
            .select_from(sessions.outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id).outerjoin(seg_agg, seg_agg.c.session_id == sessions.c.id))
            .where(sa.or_(sessions.c.ended_at.is_not(None), sessions.c.recording_state != "active"))
        )
        count = self._history_count_query()
        conditions = self._history_conditions(
            platform, mode, account=account, state=state, q=q, need=need, accounts=accounts, quality=quality,
            origin=origin, storage_mode=storage_mode, profile_id=profile_id, date_from=date_from, date_to=date_to, date_from_utc=date_from_utc, date_to_utc=date_to_utc,
            extra_active_sessions=extra_active_sessions, session_ids=session_ids,
        )
        if session_id:
            conditions.append(sessions.c.id == session_id)
        for cond in conditions:
            query, count = query.where(cond), count.where(cond)
        with self.engine.connect() as connection:
            total = connection.scalar(count) or 0
            rows = connection.execute(query.order_by(sessions.c.started_at_known.desc(), sessions.c.started_at.desc(), sessions.c.id.desc()).limit(size).offset((page - 1) * size))
            items = [dict(row._mapping) for row in rows]
            self._attach_comment_lists(connection, items)
            return items, total

    def _attach_comment_lists(self, connection, items: list[dict]) -> None:
        """字幕3種のマトリクスの「コメ」用に、有効な区間ごとのコメントの処理状態を comment_list へ入れる。

        コメントSRTを出力したか（srt_state）ではなく、収集状態（sessions.comment_state）と、
        その区間にコメントが入るか・同期基準があるかで決める（2026-12-13 利用者決定）。
        区間の判定はコメントを全件読むことがあるため、収集完了のセッションは結果を覚えておく
        （ホームの直近の録画は変更通知のたびに描き直す）。
        """
        targets = {item["id"]: item for item in items if item.get("file_count")}
        for item in items:
            item["comment_list"] = None
        if not targets:
            return
        by_session: dict[str, list] = {session_id: [] for session_id in targets}
        for seg in connection.execute(
            sa.select(
                segments.c.id, segments.c.session_id, segments.c.segment_no, segments.c.started_at,
                segments.c.duration_ms, segments.c.sync_offset_ms, segments.c.timeline_shifts_json,
                segments.c.timeline_shift_enabled,
            ).where(segments.c.session_id.in_(tuple(targets)), segments.c.state == "valid")
            .order_by(segments.c.segment_no.asc(), segments.c.id.asc())
        ):
            by_session[seg.session_id].append(seg)
        done = [
            session_id for session_id, item in targets.items()
            if item.get("comment_state") in COMMENT_DONE_STATES and item.get("comments")
        ]
        last_ids = dict(connection.execute(
            sa.select(comments.c.session_id, sa.func.max(comments.c.id))
            .where(comments.c.session_id.in_(done)).group_by(comments.c.session_id)
        ).all()) if done else {}
        for session_id, segs in by_session.items():
            item = targets[session_id]
            state = item.get("comment_state")
            clocks = {seg.id: segment_clock_from_row(seg) for seg in segs}
            found: frozenset[str] = frozenset()
            if session_id in last_ids and any(clocks.values()):
                key = (
                    session_id, state, item["comments"], last_ids[session_id],
                    tuple(
                        (seg.id, seg.segment_no, seg.started_at, seg.duration_ms, seg.sync_offset_ms,
                         seg.timeline_shifts_json, seg.timeline_shift_enabled)
                        for seg in segs
                    ),
                )
                cached = self._comment_segments.get(key)
                if cached is None:
                    # 時刻順に近い id 順で読み、全区間が見つかれば打ち切る
                    cached = frozenset(segments_with_comments(
                        connection.execute(
                            sa.select(comments.c.posted_at, comments.c.received_at)
                            .where(comments.c.session_id == session_id).order_by(comments.c.id.asc())
                        ),
                        [clock for clock in clocks.values() if clock is not None],
                    ))
                    self._comment_segments.put(key, cached)
                found = cached
            tokens = [
                segment_comment_state(state, in_file=seg.id in found, unsynced=clocks[seg.id] is None and bool(item.get("comments")))
                for seg in segs
            ]
            item["comment_list"] = ",".join(tokens) if tokens else None

    @staticmethod
    def _history_count_query():
        return sa.select(sa.func.count()).select_from(
            sessions.outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)
        ).where(sa.or_(sessions.c.ended_at.is_not(None), sessions.c.recording_state != "active"))

    @staticmethod
    def _history_conditions(
        platform: str | None, mode: str | None, *, account: str | None = None, state: str | None = None,
        q: str | None = None, need: str | None = None, quality: str | None = None,
        origin: str | None = None, storage_mode: str | None = None, profile_id: str | None = None,
        date_from: str | None = None, date_to: str | None = None,
        date_from_utc: str | None = None, date_to_utc: str | None = None,
        accounts: list[tuple[str, str]] | None = None,
        session_ids: list[str] | None = None,
        extra_active_sessions: set[str] | tuple[str, ...] = (),
    ) -> list:
        conditions = []
        if session_ids is not None:
            conditions.append(sessions.c.id.in_(id_list(session_ids)))
        if origin:
            conditions.append(sessions.c.origin == origin)
        if storage_mode:
            conditions.append(sessions.c.storage_mode == storage_mode)
        if platform:
            conditions.append(source_platform() == platform)
        if mode:
            conditions.append(sessions.c.mode == mode)
        if account:
            conditions.append(broadcasts.c.account == account)
        if accounts is not None:
            # 配信者で絞り込む：結び付いたアカウントのいずれかの録画（0件なら何も出さない）
            conditions.append(sa.or_(sa.false(), *(
                sa.and_(broadcasts.c.platform == item_platform, broadcasts.c.account == item_account)
                for item_platform, item_account in accounts
            ), *(
                # 外部動画は配信者プロファイルを直接指定する（アカウントを持たない）。
                (sessions.c.speaker_profile_id == profile_id,) if profile_id else ()
            )))
        if state:
            conditions.append(sessions.c.recording_state == state)
        if quality == "failed":
            conditions.append(recording_failed())
        elif quality == "video":
            conditions.append(sa.and_(
                sa.exists().where(segments.c.session_id == sessions.c.id, segments.c.state == "valid"),
                sa.exists().where(confirmed_gap("recording")),
            ))
        elif quality == "comment":
            conditions.append(sa.exists().where(confirmed_gap("comment")))
        elif quality == "shift":
            conditions.append(_has_shift())
        if quality == "subtitle" or need == "attention":
            subtitle_issue = sa.or_(
                *(col.in_(("failed", "blocked", "held", "partial", "needs_transcription"))
                  for col in (segments.c.speech_state, segments.c.ass_state)),
                segments.c.srt_state.in_(("failed", "held")),
                segments.c.speech_export_state == "failed", segments.c.ass_needs_regen.is_(True),
            )
            if quality == "subtitle":
                conditions.append(sa.exists().where(
                    segments.c.session_id == sessions.c.id, segments.c.state == "valid", subtitle_issue,
                ))
        if q:
            pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            conditions.append(sa.or_(
                broadcasts.c.title.ilike(pattern, escape="\\"), broadcasts.c.account.ilike(pattern, escape="\\"),
                sessions.c.external_title.ilike(pattern, escape="\\"),
            ))
        if need:
            # 問題あり：字幕3種のマトリクスの失敗・保留・部分（文字起こし・ASSの状態、再生成待ち、
            # コメントの収集失敗・一部のみ・同期不能）か、録画の保留。処理中：文字起こし・ASSの待機・処理中か、コメント収集中。
            # SRT出力の問題は元データの状態とは独立に「問題あり」に含め、一覧では対応する段に補足する。
            state_cols = (segments.c.speech_state, segments.c.ass_state)
            if need == "attention":
                has_comment = sa.exists().where(comments.c.session_id == sessions.c.id)
                unsynced = sa.or_(
                    segments.c.started_at.is_(None), segments.c.started_at == "",
                    segments.c.duration_ms.is_(None), segments.c.duration_ms <= 0,
                )
                hit = sa.or_(
                    subtitle_issue,
                    # 想定外の値も含む（列の「状態不明」と同じ）。列は NOT NULL のため NULL の条件は要らない。
                    sessions.c.comment_state.not_in(("active", *COMMENT_DONE_STATES)),
                    sa.and_(sessions.c.comment_state.in_(COMMENT_DONE_STATES), unsynced, has_comment),
                )
            else:
                hit = sa.or_(
                    *(col.in_(("pending", "running")) for col in state_cols),
                    sessions.c.comment_state == "active",
                )
            segment_hit = sa.and_(segments.c.state == "valid", hit)
            if need == "attention":
                segment_hit = sa.or_(segments.c.state == "held", segment_hit)
            exists = sa.exists().where(segments.c.session_id == sessions.c.id, segment_hit)
            if need == "attention":
                conditions.append(sa.or_(exists, sessions.c.recording_state == "held"))
            elif extra_active_sessions:
                conditions.append(sa.or_(exists, sessions.c.id.in_(tuple(extra_active_sessions))))
            else:
                conditions.append(exists)
        if date_from_utc:
            conditions.append(sessions.c.started_at >= date_from_utc)
        elif date_from:
            conditions.append(sessions.c.started_at >= date_from)
        if date_to_utc:
            conditions.append(sessions.c.started_at < date_to_utc)
        elif date_to:
            conditions.append(sessions.c.started_at <= date_to + "T23:59:59+00:00")
        return conditions

    def history_need_counts(
        self, platform: str | None, mode: str | None, *, extra_active_sessions: set[str] | tuple[str, ...] = (), **filters,
    ) -> dict[str, int]:
        """録画一覧の表示切替（すべて／問題あり／処理中）ごとの件数。ほかの絞り込みはそのまま掛ける。"""
        filters.pop("need", None)
        base = self._history_conditions(platform, mode, **filters)
        # 問題あり・処理中の条件は need を付けたときに末尾へ足される1件。3つを1回の集計で数える。
        extra = {
            "attention": self._history_conditions(None, None, need="attention")[-1],
            "active": self._history_conditions(None, None, need="active", extra_active_sessions=extra_active_sessions)[-1],
        }
        query = sa.select(
            sa.func.count(),
            *(sa.func.coalesce(sa.func.sum(sa.case((cond, 1), else_=0)), 0) for cond in extra.values()),
        ).select_from(sessions.outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)).where(
            sa.or_(sessions.c.ended_at.is_not(None), sessions.c.recording_state != "active"), *base,
        )
        with self.engine.connect() as connection:
            total, attention, active = connection.execute(query).one()
        return {"": total or 0, "attention": attention or 0, "active": active or 0}

    @staticmethod
    def _account_scope(platform: str, account: str) -> tuple:
        """1アカウントの録画の条件と、その条件に要る結合。"""
        return (
            sa.and_(broadcasts.c.platform == platform, broadcasts.c.account == account),
            sessions.join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id),
        )

    def broadcaster_stats(self, platform: str, account: str) -> dict:
        """配信者（サービス＋ID）単位の取得実績。進行中を含み、録画時間とサイズは確定した動画だけを足す。"""
        return self.session_stats(*self._account_scope(platform, account))

    def broadcaster_heatmap(self, platform: str, account: str, zone: tzinfo) -> dict:
        return self.activity_heatmap(zone, *self._account_scope(platform, account))

    def session_stats(self, owned, joined=sessions) -> dict:
        """取得・確定動画・コメントを別々に集計し、区間数による重複を避ける。"""
        valid = joined.join(segments, sa.and_(segments.c.session_id == sessions.c.id, segments.c.state == "valid"))
        with self.engine.connect() as connection:
            known = sa.case((sessions.c.started_at_known.is_(True), sessions.c.started_at))
            date_only = sessions.c.external_metadata["date_source"].as_string().in_(("filename-date", "manual-date"))
            total, first, latest, latest_with_time = connection.execute(sa.select(
                sa.func.count(), sa.func.min(known), sa.func.max(known),
                sa.func.max(sa.case((date_only, None), else_=known)),
            ).select_from(joined).where(owned)).one()
            recorded, duration, size = connection.execute(sa.select(
                sa.func.count(sa.distinct(sessions.c.id)), sa.func.sum(segments.c.duration_ms),
                sa.func.sum(segments.c.size_bytes),
            ).select_from(valid).where(owned)).one()
            saved = connection.scalar(sa.select(sa.func.count()).select_from(
                joined.join(comments, comments.c.session_id == sessions.c.id),
            ).where(owned)) or 0
        return {
            "sessions": total, "recorded": recorded, "duration_ms": duration, "size_bytes": size,
            "average_ms": duration // recorded if recorded and duration is not None else None,
            "comments": saved, "first_started_at": first, "latest_started_at": latest,
            "latest_date_only": latest != latest_with_time,
        }

    def activity_heatmap(self, zone: tzinfo, owned, joined=sessions) -> dict:
        """条件に合う終了した録画と外部動画を、曜日×時刻の回数にまとめる。全期間。

        外部動画の ended_at は取り込み時刻のため、開始日時に動画の長さを足して終了とする。
        開始時刻まで分かるものだけを数える（日付だけの動画は0時開始で保存されている）。
        """
        external = sa.select(sessions.c.started_at, segments.c.duration_ms).select_from(
            joined.join(segments, segments.c.session_id == sessions.c.id),
        ).where(
            owned, sessions.c.origin == EXTERNAL_ORIGIN, sessions.c.started_at_known.is_(True),
            sessions.c.external_metadata["date_source"].as_string().in_(TIMED_DATE_SOURCES),
            segments.c.state == "valid", segments.c.duration_ms.is_not(None),
        )
        with self.engine.connect() as connection:
            rows = connection.execute(sa.select(sessions.c.started_at, sessions.c.ended_at).select_from(joined).where(
                owned, sessions.c.origin != EXTERNAL_ORIGIN, sessions.c.ended_at.is_not(None),
            )).all()
            videos = connection.execute(external).all()
        spans = [(datetime.fromisoformat(started), datetime.fromisoformat(ended)) for started, ended in rows]
        for started, duration_ms in videos:
            start = datetime.fromisoformat(started)
            spans.append((start, start + timedelta(milliseconds=duration_ms)))
        return heatmap_counts(spans, zone)

    def detail(self, session_id: str) -> dict | None:
        with self.engine.connect() as connection:
            row = connection.execute(sa.select(
                sessions, recording_failed().label("recording_failed"),
                SESSION_PLATFORM, SESSION_ACCOUNT, broadcasts.c.external_id,
                broadcasts.c.room_id, SESSION_TITLE, broadcasts.c.auto_suppressed_at,
                broadcasts.c.auto_suppressed_reason,
                broadcasts.c.platform_started_at, broadcasts.c.platform_ended_at, broadcasts.c.last_seen_live_at,
            ).select_from(sessions.outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)).where(sessions.c.id == session_id)).first()
            if row is None:
                return None
            parts = connection.execute(
                sa.select(*(col for col in segments.c if col.name != "transcript_json"))
                .where(segments.c.session_id == session_id).order_by(segments.c.segment_no.asc())
            ).all()
            gaps = connection.execute(sa.select(collection_gaps).where(collection_gaps.c.session_id == session_id).order_by(collection_gaps.c.id.asc())).all()
            total = connection.scalar(sa.select(sa.func.count()).select_from(comments).where(comments.c.session_id == session_id))
            comment_rows = connection.execute(
                sa.select(comments).where(comments.c.session_id == session_id).order_by(comments.c.id.asc())
            ).all()
        value = dict(row._mapping)
        value["segments"] = [dict(part._mapping) for part in parts]
        clocks: list[SegmentClock] = []
        for part in value["segments"]:
            if part["state"] != "valid":
                continue
            clock = segment_clock_from_row(part)
            if clock is not None:
                clocks.append(clock)
        assignment = assign_comments(comment_rows, clocks)
        saved_by_id = {row.id: row.saved_at for row in comment_rows if row.saved_at}
        for part in value["segments"]:
            if part["state"] == "valid":
                cues = assignment.cues.get(part["id"])
                part["segment_comment_saved_at"] = max(
                    (saved_by_id[cue.comment_id] for cue in cues or () if cue.comment_id in saved_by_id),
                    default=None,
                )
                part["segment_comment_state"] = segment_comment_state(
                    row.comment_state, in_file=bool(cues), unsynced=cues is None and bool(comment_rows),
                )
        value["comment_excluded"] = assignment.excluded
        value["gaps"] = [dict(g._mapping) for g in gaps]
        for gap in value["gaps"]:
            parsed = parse_media_gap_reason(gap["reason"])
            gap["media"] = None if parsed is None else {
                "segment_no": parsed[0], **parsed[1].as_dict(),
            }
        value["comments"] = total
        with self.lock:
            active = self.active.get(session_id)
            value["active"] = active is not None
            value["stopping"] = bool(active and active.stopping)
        value["live_activity"] = next((row for row in self.active_rows() if row["id"] == session_id), None) if active else None
        return value

    def has_active_recordings(self) -> bool:
        """現在進行中の録画セッションが1件以上あるかを返す。"""
        with self.lock:
            return bool(self.active)

    def processing_active(self) -> bool:
        """字幕・拡張ASSの処理中件数だけを見る軽量判定（health用。ファイルstatは行わない）。"""
        with self.engine.connect() as connection:
            return bool(connection.scalar(
                sa.select(sa.func.count()).select_from(segments).where(
                    segments.c.state == "valid",
                    sa.or_(segments.c.speech_state == "running", segments.c.ass_state == "running"),
                ).limit(1)
            ))

    def totals(self) -> dict:
        with self.engine.connect() as connection:
            # 原本を参照する外部動画は録画先の外にあるため、管理領域の使用量に数えない。外部動画は録画の件数にも入れない。
            managed = sa.or_(sessions.c.storage_mode.is_(None), sessions.c.storage_mode != STORAGE_REFERENCE)
            joined = segments.join(sessions, segments.c.session_id == sessions.c.id)
            used, srt = connection.execute(sa.select(
                sa.func.coalesce(sa.func.sum(segments.c.size_bytes), 0), sa.func.count(segments.c.srt_path),
            ).select_from(joined).where(segments.c.state == "valid", managed)).one()
            sub_paths = connection.execute(
                sa.select(
                    segments.c.srt_path, segments.c.speech_path, segments.c.ass_path,
                ).select_from(joined).where(segments.c.state == "valid", managed)
            ).all()
            finished = connection.scalar(sa.select(sa.func.count()).select_from(sessions).where(
                sessions.c.ended_at.is_not(None), sessions.c.origin != EXTERNAL_ORIGIN,
            ))
            pending_srt = connection.scalar(sa.select(sa.func.count()).select_from(segments).where(segments.c.srt_state == "held"))
            speech_counts = dict(connection.execute(
                sa.select(segments.c.speech_state, sa.func.count()).where(segments.c.state == "valid").group_by(segments.c.speech_state)
            ).all())
            ext_counts = dict(connection.execute(
                sa.select(segments.c.ass_state, sa.func.count())
                .where(segments.c.state == "valid", segments.c.ass_attempt_kind == "extended")
                .group_by(segments.c.ass_state)
            ).all())
        counted = set()  # 数えた字幕ファイルの所有世代
        for row in sub_paths:
            for path in row:
                if path:
                    try:
                        info = Path(path).stat()
                    except OSError:
                        continue
                    used += info.st_size
                    counted.add((info.st_dev, info.st_ino))
        # 旧2ファイル構成の片付け待ちASSも、記録した所有世代がまだ別に残っていれば使用量に数える
        for _, path, identity in legacy_ass_files(self.engine):
            try:
                info = path.stat()
            except OSError:
                continue
            if (info.st_dev, info.st_ino) == identity and identity not in counted:
                used += info.st_size
                counted.add(identity)
        free = None
        if self.recording.is_dir():
            try:
                free = shutil.disk_usage(self.recording).free
            except OSError:
                pass
        return {
            "managed_bytes": used, "free_bytes": free, "finished": finished, "srt": srt, "pending_srt": pending_srt,
            "speech_pending": speech_counts.get("pending", 0),
            "speech_running": speech_counts.get("running", 0),
            "speech_failed": speech_counts.get("failed", 0) + speech_counts.get("blocked", 0),
            "extended_ass_pending": ext_counts.get("pending", 0),
            "extended_ass_running": ext_counts.get("running", 0),
            "extended_ass_failed": ext_counts.get("failed", 0) + ext_counts.get("blocked", 0),
        }


def _fixture_comments(recording_root: Path, save, deadline: float, stop: threading.Event) -> str:
    """ローカル試験入力のコメント送信（外部通信なし）。媒体書込確認後に送信する。"""
    while not stop.is_set() and time.monotonic() < deadline:
        if any(p.stat().st_size > 0 for p in recording_root.rglob("*.recording.part")):
            stop.wait(min(0.25, max(0.0, deadline - time.monotonic())))
            break
        stop.wait(0.1)
    index = 1
    while not stop.is_set() and time.monotonic() < deadline:
        save([Comment(f"fixture-{index}", f"ローカル試験コメント {index}", "試験投稿者", datetime.now(UTC), author_id="tester", author_name="試験投稿者")])
        index += 1
        stop.wait(min(0.4, max(0.0, deadline - time.monotonic())))
    return "complete"
