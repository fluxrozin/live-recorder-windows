import hashlib
import logging
import math
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import insert

from .comment_srt import MediaGap, dump_timeline_shifts, media_gap_reason, media_to_wall_offset
from .database import app_state, broadcasts, comments, segments, sessions, streamers
from .external import ExternalHeld
from .files import (
    checked_local_path,
    file_identity,
    pin_media_input,
    remove_owned,
    require_ntfs,
    reserve_media_output,
    session_work_lock,
    volume_mounted,
)
from .logs import redact_diagnostic
from .media import (
    FinalizationBudget,
    LocalDash,
    MediaInterrupted,
    MediaTools,
    capture_stream,
    format_write_delta,
    media_filename,
    media_write_delta_ms,
    publish_media,
    segment_label,
)
from .retry_budget import (
    budget_owner_key,
    get_budget,
    insert_gap,
    is_auto_recording_blocked,
    record_backoff,
    record_gap,
    reserve_attempt,
    suppress_broadcast_auto,
)
from .stream_quality import STALL_TRACK, StreamRecovery
from .streamers import validate_account
from .twitcasting_preroll import PrerollOnly
from .workers import OwnedExecutor

logger = logging.getLogger("live_recorder_windows")

WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)
STREAMER_DIR_PREFIX = "streamer_dir:"


class _LinkedStop:
    """Propagates either outer stop or local comment-convergence stop."""

    def __init__(self, outer: threading.Event, local: threading.Event):
        self._outer = outer
        self._local = local

    def is_set(self) -> bool:
        if self._local.is_set() or hasattr(self._outer, "comment_shutdown_deadline"):
            return True
        if not self._outer.is_set():
            return False
        # 配信終了の遅着は、アプリ停止が入るまで既存接続の排出を続ける。
        reason = getattr(self._outer, "end_reason", None)
        if reason == "broadcast_ended" and not getattr(self._outer, "shutdown_deadline", None):
            return False
        return True

    @property
    def comment_shutdown_deadline(self):
        return getattr(self._outer, "comment_shutdown_deadline", float("inf"))

    @property
    def end_reason(self) -> str | None:
        return getattr(self._outer, "end_reason", None)

    def set(self) -> None:
        self._local.set()

    def stop_session(self, reason: str) -> None:
        """コメント側で判明した終了・制限を録画を含むセッション全体へ伝える。"""
        if not getattr(self._outer, "end_reason", None):
            self._outer.end_reason = reason
        self._outer.set()
        self._local.set()

    def note_comment_progress(self, state: str) -> None:
        """接続確認など、保存前でも外側の稼働表示へ収集状態を伝える。"""
        self._outer.comment_progress = state

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if timeout is None:
            while not self.is_set():
                self._local.wait(0.05)
            return True
        end = time.monotonic() + max(0.0, timeout)
        while not self.is_set():
            remaining = end - time.monotonic()
            if remaining <= 0:
                return self.is_set()
            self._local.wait(min(0.05, remaining))
        return True


def safe_streamer_dir(engine, normalized_id: str) -> str:
    """要求§10.2: サービス横断の配信者フォルダ名を安定決定し、予約名・衝突時は永続マッピングへ固定する。"""
    canonical = unicodedata.normalize("NFKC", normalized_id.strip()).lower()
    state_key = STREAMER_DIR_PREFIX + canonical
    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        existing = connection.scalar(sa.select(app_state.c.value).where(app_state.c.key == state_key))
        if existing:
            return existing
        base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", canonical).strip(" .")
        stem = base.split(".", 1)[0].upper()
        needs_suffix = (not base) or (base != canonical) or (stem in WINDOWS_RESERVED_NAMES)
        used = {
            row.casefold()
            for row in connection.scalars(
                sa.select(app_state.c.value).where(app_state.c.key.like(f"{STREAMER_DIR_PREFIX}%"))
            ).all()
        }
        candidate = base or "streamer"
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if needs_suffix or candidate.casefold() in used:
            for length in (8, 12, 16, 32):
                proposed = f"{candidate}_{digest[:length]}"
                if proposed.casefold() not in used and proposed.split(".", 1)[0].upper() not in WINDOWS_RESERVED_NAMES:
                    candidate = proposed
                    break
        connection.execute(app_state.insert().values(key=state_key, value=candidate))
        return candidate


@dataclass(frozen=True)
class Broadcast:
    platform: str
    account: str
    external_id: str
    title: str
    room_id: str | None = None
    streamer_id: int | None = None
    platform_started_at: str | None = None
    id_kind: str | None = None

    @property
    def stream_id(self) -> str | None:
        return self.external_id if self.id_kind != "room" else None


class BroadcastIdentityConflict(ValueError):
    """配信の同一性を安全に確認できない。"""


def stored_broadcast(row) -> Broadcast:
    external_id = row["external_id"]
    platform = row["platform"]
    room_id = row["room_id"]
    kind = None
    if platform == "tiktok":
        prefix, separator, value = external_id.partition(":")
        if separator and prefix in {"stream", "room"}:
            kind, external_id = prefix, value
        else:
            # 旧形式はRoom IDを代用して保存していた。等値だけからStream IDを推定しない。
            kind = "room" if external_id == room_id else "stream"
    mapping = getattr(row, "_mapping", row)
    keys = mapping.keys()
    started_at = mapping["platform_started_at"] if "platform_started_at" in keys else None
    return Broadcast(
        platform, row["account"], external_id, row["title"], room_id,
        platform_started_at=started_at, id_kind=kind,
    )


def live_recheck_decision(state: str, same_live: bool) -> bool | None:
    """同一LIVEだけ再接続する。終了・別配信は止める。UNKNOWN/ERRORは追加接続せず保留する。"""
    if state == "LIVE" and same_live:
        return True
    if state in {"OFFLINE", "RESTRICTED"} or (state == "LIVE" and not same_live):
        return False
    return None


def recheck_stop_log_level(state: str) -> int:
    """確認できた配信終了は通常の完了。制限と別配信は警告。"""
    return logging.INFO if state == "OFFLINE" else logging.WARNING


def mark_platform_ended(connection, broadcast_id: int | None, ended_at: str) -> None:
    """確認できた配信終了時刻を一度だけ残す。未確認のまま上書きせず、空のIDは無視する。"""
    if not broadcast_id:
        return
    connection.execute(
        broadcasts.update()
        .where(broadcasts.c.id == int(broadcast_id), broadcasts.c.platform_ended_at.is_(None))
        .values(platform_ended_at=ended_at)
    )


def is_twitcasting_placeholder(platform: str, external_id: str, title: str) -> bool:
    return platform == "twitcasting" and title.strip() in (f"Radio #{external_id}", f"Live #{external_id}")


def _fill_title(connection, row, title: str) -> None:
    if row.title.strip():
        if not is_twitcasting_placeholder(row.platform, row.external_id, row.title):
            return
        if is_twitcasting_placeholder(row.platform, row.external_id, title):
            return
    connection.execute(
        broadcasts.update()
        .where(broadcasts.c.id == row.id, broadcasts.c.title == row.title)
        .values(title=title)
    )


def note_live_observation(connection, broadcast_id: int | None, title: str | None, seen_at: str | None) -> None:
    """同一配信の空欄・ツイキャスの暫定タイトルを補完する。固定済みのファイル名は変えない。"""
    if not broadcast_id:
        return
    cleaned = (title or "").strip()
    if cleaned:
        row = connection.execute(
            sa.select(broadcasts.c.id, broadcasts.c.platform, broadcasts.c.external_id, broadcasts.c.title)
            .where(broadcasts.c.id == int(broadcast_id))
        ).first()
        if row is not None:
            _fill_title(connection, row, cleaned)
    if seen_at:
        connection.execute(broadcasts.update().where(broadcasts.c.id == int(broadcast_id)).values(last_seen_live_at=seen_at))


def compare_tiktok_live(stream_id, room_id, observed_stream_id, observed_room_id) -> bool | None:
    if room_id and observed_room_id and room_id != observed_room_id:
        return False
    if stream_id and observed_stream_id:
        return stream_id == observed_stream_id
    return True if room_id and room_id == observed_room_id else None


def same_tiktok_live(stream_id, room_id, observed_stream_id, observed_room_id) -> bool:
    return compare_tiktok_live(stream_id, room_id, observed_stream_id, observed_room_id) is True


def tiktok_identity(external_id: str | None, room_id: str | None) -> tuple[str | None, str | None]:
    """保存形 `stream:`/`room:` と生IDのどちらからでも Stream ID と Room ID を取り出す。"""
    if not external_id:
        return None, room_id
    known = stored_broadcast({
        "platform": "tiktok", "external_id": external_id, "account": "",
        "room_id": room_id, "title": "",
    })
    resolved_room = known.room_id or (known.external_id if known.id_kind == "room" else None)
    return known.stream_id, resolved_room


def same_known_live(platform: str, known_external: str | None, known_room: str | None, observed: Broadcast) -> bool:
    """稼働中セッションと今回のLIVEが同一か。識別子が無い側だけでは別配信にしない。"""
    if platform == "instagram":
        return bool(known_external and known_room and observed.platform == platform
                    and known_external == observed.external_id and known_room == observed.room_id)
    if platform != "tiktok":
        if not known_external or not observed.external_id:
            return True
        return known_external == observed.external_id
    if not known_external and not known_room:
        return True
    known_stream, known_room_id = tiktok_identity(known_external, known_room)
    if not known_stream and not known_room_id:
        return True
    observed_room = observed.room_id or (observed.external_id if observed.id_kind == "room" else None)
    return compare_tiktok_live(known_stream, known_room_id, observed.stream_id, observed_room) is not False


def find_broadcast(connection, broadcast: Broadcast):
    if broadcast.platform == "instagram":
        if not broadcast.external_id or not broadcast.room_id:
            raise BroadcastIdentityConflict("ホストまたは配信IDが未確認です")
        row = connection.execute(sa.select(broadcasts).where(
            broadcasts.c.platform == "instagram", broadcasts.c.external_id == broadcast.external_id,
        )).first()
        if row and (row.account != broadcast.account or row.room_id != broadcast.room_id):
            raise BroadcastIdentityConflict("配信のホストが一致しません")
        return row
    query = sa.select(broadcasts).where(
        broadcasts.c.platform == broadcast.platform, broadcasts.c.account == broadcast.account,
    )
    if broadcast.platform != "tiktok":
        return connection.execute(query.where(broadcasts.c.external_id == broadcast.external_id)).first()
    observed_stream = broadcast.stream_id
    observed_room = broadcast.room_id or (broadcast.external_id if broadcast.id_kind == "room" else None)
    keys = set()
    if observed_stream:
        keys.update((observed_stream, f"stream:{observed_stream}"))
    if observed_room:
        keys.update((observed_room, f"room:{observed_room}"))
    related = broadcasts.c.external_id.in_(keys)
    if observed_room:
        related = sa.or_(related, broadcasts.c.room_id == observed_room)
    rows = connection.execute(query.where(related)).all()
    matches = []
    conflicting = False
    for row in rows:
        known = stored_broadcast(row._mapping)
        known_room = known.room_id or (known.external_id if known.id_kind == "room" else None)
        if same_tiktok_live(known.stream_id, known_room, observed_stream, observed_room):
            matches.append(row)
        elif (observed_stream and known.stream_id == observed_stream) or (observed_room and known_room == observed_room):
            conflicting = True
    if len(matches) > 1 or conflicting:
        raise BroadcastIdentityConflict("TikTok配信の同一性を確認できません")
    return matches[0] if matches else None


def ensure_broadcast(connection, broadcast: Broadcast):
    existing = find_broadcast(connection, broadcast)
    if broadcast.platform == "tiktok":
        kind = broadcast.id_kind or "stream"
        external_id = f"{kind}:{broadcast.external_id}"
    else:
        external_id = broadcast.external_id
    if existing is not None:
        updates = {}
        if broadcast.streamer_id is not None and existing.streamer_id is None:
            updates["streamer_id"] = broadcast.streamer_id
        if broadcast.platform == "tiktok":
            known = stored_broadcast(existing._mapping)
            if broadcast.stream_id and known.stream_id is None:
                updates["external_id"] = external_id
            if broadcast.room_id and known.room_id is None:
                updates["room_id"] = broadcast.room_id
        if updates:
            connection.execute(broadcasts.update().where(broadcasts.c.id == existing.id).values(**updates))
        if cleaned := (broadcast.title or "").strip():
            _fill_title(connection, existing, cleaned)
        return existing

    statement = insert(broadcasts).values(
        platform=broadcast.platform, account=broadcast.account, external_id=external_id,
        streamer_id=broadcast.streamer_id, room_id=broadcast.room_id, title=broadcast.title,
        platform_started_at=broadcast.platform_started_at,
    ).on_conflict_do_nothing(index_elements=["platform", "external_id"])
    connection.execute(statement)
    existing = find_broadcast(connection, broadcast)
    if existing is None:
        raise BroadcastIdentityConflict("配信識別子に対応する対象を確認できません")
    return existing


@dataclass(frozen=True)
class Comment:
    event_id: str
    body: str
    author: str
    received_at: datetime
    posted_at: datetime | None = None
    author_id: str | None = None
    author_name: str | None = None
    is_anonymous: bool = False
    anonymous_number: int | None = None
    stream_offset_ms: int | None = None
    recording_offset_ms: int | None = None


def check_comment_deadline(stop):
    if time.monotonic() >= getattr(stop, "comment_shutdown_deadline", float("inf")):
        raise TimeoutError("コメントの書込期限を超えました")


def save_comments(engine, session_id: str, events: list[Comment], *, batch_size: int = 100,
                  cursor: str | None = None, stop: threading.Event | None = None) -> int:
    check_comment_deadline(stop)
    if not events:
        if cursor is not None:
            with engine.begin() as connection:
                connection.execute(sessions.update().where(
                    sessions.c.id == session_id, sessions.c.ended_at.is_(None), sessions.c.converged_at.is_(None),
                    sessions.c.comment_cursor.is_distinct_from(cursor),
                ).values(comment_cursor=cursor))
                check_comment_deadline(stop)
        return 0
    step = max(1, int(batch_size))
    now_iso = datetime.now(UTC).isoformat()
    statement = insert(comments).on_conflict_do_nothing(index_elements=["session_id", "event_id"])
    origin = None
    with engine.connect() as connection:
        raw_start = connection.scalar(
            sa.select(broadcasts.c.platform_started_at)
            .select_from(sessions.join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
            .where(sessions.c.id == session_id)
        )
    if isinstance(raw_start, str) and raw_start:
        origin = datetime.fromisoformat(raw_start)
    total_inserted = 0
    dropped = 0
    for start in range(0, len(events), step):
        check_comment_deadline(stop)
        chunk = events[start:start + step]
        rows = [
            {
                "session_id": session_id, "event_id": event.event_id, "body": event.body, "author": event.author,
                "posted_at": event.posted_at.isoformat() if event.posted_at else None,
                "received_at": event.received_at.isoformat(),
                "author_id": event.author_id, "author_name": event.author_name,
                "is_anonymous": event.is_anonymous, "anonymous_number": event.anonymous_number,
                "stream_offset_ms": event.stream_offset_ms if event.stream_offset_ms is not None or origin is None or event.posted_at is None else max(0, int((event.posted_at - origin).total_seconds() * 1000)),
                "recording_offset_ms": event.recording_offset_ms,
                "saved_at": now_iso,
            }
            for event in chunk
        ]
        with engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            check_comment_deadline(stop)
            closed = connection.execute(
                sa.select(sessions.c.converged_at, sessions.c.ended_at).where(sessions.c.id == session_id)
            ).first()
            if closed is None or closed.converged_at is not None or closed.ended_at is not None:
                # 期限超過で置き去りにした収集の後着書込みは、収束済みセッションへ入れない（受信境界）。
                dropped += len(rows)
                continue
            result = connection.execute(statement, rows)
            inserted = max(0, result.rowcount)
            duplicates = max(0, len(rows) - inserted)
            latest = max(event.received_at for event in chunk).isoformat()
            # 全バッチの保存が揃う最終取引だけで境界を進める。中断時の再受信はIDで除く。
            boundary = {"comment_cursor": cursor} if cursor is not None and start + step >= len(events) else {}
            connection.execute(
                sessions.update().where(sessions.c.id == session_id).values(
                    comment_received=sessions.c.comment_received + len(rows),
                    comment_saved=sessions.c.comment_saved + inserted,
                    comment_duplicates=sessions.c.comment_duplicates + duplicates,
                    comment_last_received_at=latest,
                    **boundary,
                )
            )
            check_comment_deadline(stop)
        total_inserted += inserted
    if dropped:
        logger.warning("late comments rejected after convergence session=%s count=%d", session_id, dropped)
    return total_inserted


_TERMINAL_COMMENT = {"complete", "partial", "failed", "restricted", "empty"}


def converge_comment_state(row) -> str | None:
    """未終了のコメント状態だけを、保存件数に応じて partial か failed へ寄せる。"""
    state = getattr(row, "comment_state", None)
    if state in _TERMINAL_COMMENT:
        return None
    saved = getattr(row, "comment_saved", 0) or 0
    return "partial" if saved else "failed"


def _finish_open_session(connection, row, *, reason: str, unconfirmed: bool, suppress: bool = True) -> None:
    """未終了セッションを確定終了する。有効な区間が残っていれば録画状態は保持済みにする。"""
    now_iso = datetime.now(UTC).isoformat()
    valid_parts = connection.scalar(sa.select(sa.func.count()).select_from(segments).where(
        segments.c.session_id == row.id, segments.c.state == "valid",
    ))
    values = {
        "ended_at": now_iso,
        "recording_state": "valid" if valid_parts else "held",
        "end_reason": reason,
        "ended_unconfirmed": unconfirmed,
    }
    next_comment = converge_comment_state(row)
    if next_comment is not None:
        values["comment_state"] = next_comment
    connection.execute(sessions.update().where(
        sessions.c.id == row.id, sessions.c.ended_at.is_(None),
    ).values(**values))
    connection.execute(segments.update().where(
        segments.c.session_id == row.id, segments.c.state == "pending",
    ).values(state="held", wall_ended_at=now_iso))
    if suppress and unconfirmed and (row.mode == "auto" or connection.scalar(
        sa.select(broadcasts.c.platform).where(broadcasts.c.id == row.broadcast_id)
    ) == "instagram"):
        suppress_broadcast_auto(connection.engine, row.broadcast_id, "ended_unconfirmed", connection=connection)


def _hold_or_discard_raw(engine, seg_id: str, raw: Path, identity, ended_at: str, *, discard_content=False) -> bool:
    """Return whether a row with unverified or retained bytes still occupies this number."""
    retained = False
    try:
        if not volume_mounted(raw):
            raise ValueError("録画先ボリュームを確認できません")
        actual = file_identity(raw)
        if identity != actual or (not discard_content and raw.stat().st_size):
            retained = True
        else:
            remove_owned(raw, identity, require_empty=not discard_content)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        retained = True
    with engine.begin() as connection:
        if retained:
            connection.execute(segments.update().where(segments.c.id == seg_id).values(
                state="held", wall_ended_at=ended_at,
            ))
        else:
            connection.execute(segments.delete().where(segments.c.id == seg_id))
    return retained


def run_capture(
    engine, settings: dict, root: Path, broadcast: Broadcast, url: str | LocalDash, quality: str,
    duration: float, collect_comments, stop: threading.Event, *,
    identifier: str | None = None, mode: str = "instant",
    recheck_live=None, on_converged=None, on_broadcast_ready=None, on_session_id=None,
    session_id_box: list | None = None, recheck_progress=None,
) -> tuple[str, Path | None]:
    """Run bounded recording (with finite reconnect/segments) and independent comment collection."""
    deadline = time.monotonic() + duration
    if (broadcast.platform == "fixture" and broadcast.account != "loopback"
            or broadcast.platform != "fixture" and validate_account(broadcast.platform, broadcast.account) != broadcast.account):
        raise ValueError("不正な配信者識別子です")
    root = checked_local_path(root)
    require_ntfs(root)
    if not root.is_dir() or duration <= 0:
        raise ValueError("録画先が使えないか、録画時間が不正です")
    tools = MediaTools.resolve(settings["paths"]["ffmpeg_bin"])
    identifier = identifier or uuid4().hex
    started = datetime.now(UTC)
    with engine.connect() as connection:
        prior = connection.execute(
            sa.select(sessions.c.started_at, sessions.c.ended_at).where(sessions.c.id == identifier)
        ).first()
    if prior is not None and prior.ended_at is None and prior.started_at:
        try:
            started = datetime.fromisoformat(prior.started_at)
        except ValueError:
            started = datetime.now(UTC)
    naming_dt = started
    if not (prior is not None and prior.ended_at is None) and mode == "auto" and broadcast.platform_started_at:
        try:
            naming_dt = datetime.fromisoformat(broadcast.platform_started_at)
        except ValueError:
            naming_dt = started
    local = naming_dt.astimezone(ZoneInfo(settings["web"]["display_timezone"]))
    account = broadcast.account.lower().replace(":", "_")
    streamer_dir = safe_streamer_dir(engine, broadcast.account)
    folder = checked_local_path(root / streamer_dir / local.strftime("%Y-%m-%d"))
    naming_stem = media_filename(
        broadcast.platform, account, local.strftime("%Y%m%d_%H%M%S"), broadcast.title, folder=folder,
    ).removesuffix(f"_{segment_label(1)}.mp4")
    resuming = False

    # Keep the DB session and its active identity together during retargeting.
    with getattr(stop, "capture_admission_lock", nullcontext()):
        with engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            if stop.is_set():
                raise ValueError("取得開始前に停止しました")
            broadcast_row = ensure_broadcast(connection, broadcast)
            broadcast_id = broadcast_row.id
            if mode == "auto":
                if broadcast.streamer_id is not None:
                    enabled = connection.scalar(sa.select(streamers.c.id).where(
                        streamers.c.id == broadcast.streamer_id, streamers.c.registered.is_(True),
                        streamers.c.archived_at.is_(None), streamers.c.monitoring_enabled.is_(True),
                        streamers.c.recording_enabled.is_(True),
                    ))
                    if enabled is None:
                        raise ValueError("配信者の設定により自動録画を開始できません")
                blocked, reason = is_auto_recording_blocked(engine, broadcast_id, connection=connection)
                held_reason = broadcast_row.auto_suppressed_reason or reason
                if broadcast_row.auto_suppressed_at is not None or blocked or broadcast_row.platform_ended_at:
                    raise ValueError(f"自動録画は保留中です（{held_reason or 'broadcast_ended'}）")
            original_id = identifier
            open_rows = connection.execute(
                sa.select(sessions)
                .select_from(sessions.join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
                .where(
                    sessions.c.ended_at.is_(None),
                    broadcasts.c.platform == broadcast.platform,
                    broadcasts.c.account == broadcast.account,
                ).order_by(sessions.c.started_at.desc(), sessions.c.id.desc())
            ).all()
            same = next((row for row in open_rows if row.broadcast_id == broadcast_id and row.mode == mode), None)
            for row in open_rows:
                if same is not None and row.id == same.id:
                    continue
                _finish_open_session(connection, row, reason="ended_unconfirmed", unconfirmed=True,
                                     suppress=row.broadcast_id != broadcast_id or same is None)
            if same is not None:
                identifier = same.id
                resuming = True
                if same.naming_directory and same.naming_stem:
                    folder, naming_stem = checked_local_path(Path(same.naming_directory)), same.naming_stem
                else:
                    old_path = connection.scalar(sa.select(segments.c.path).where(
                        segments.c.session_id == identifier, segments.c.path.is_not(None),
                    ).order_by(segments.c.segment_no).limit(1))
                    if old_path:
                        path = checked_local_path(Path(old_path))
                        folder = path.parent
                        naming_stem = re.sub(r"_(?:seg|s)\d{3,}$", "", path.stem)
                connection.execute(sessions.update().where(sessions.c.id == identifier).values(
                    recording_state="active", comment_state="active", end_reason=None,
                    naming_stem=naming_stem, naming_directory=str(folder),
                ))
            else:
                occupied = connection.execute(sa.select(sessions.c.id).where(sessions.c.id == identifier)).first()
                if occupied is not None:
                    raise ValueError("中断中の別配信が残っているため、このセッションでは再開できません")
                connection.execute(sessions.insert().values(
                    id=identifier, broadcast_id=broadcast_id, started_at=started.isoformat(),
                    recording_state="active", comment_state="active", mode=mode,
                    naming_stem=naming_stem, naming_directory=str(folder),
                ))
        if identifier != original_id:
            if session_id_box is not None:
                session_id_box[0] = identifier
            if on_session_id is not None:
                on_session_id(identifier)
    if not volume_mounted(folder):
        raise ValueError("録画先ボリュームが未接続です")
    require_ntfs(folder)
    folder.mkdir(parents=True, exist_ok=True)
    if on_broadcast_ready is not None:
        on_broadcast_ready(int(broadcast_id))

    last_result: Path | None = None
    prior_valid = 0
    if resuming:
        with engine.connect() as connection:
            prior_valid = int(connection.scalar(sa.select(sa.func.count()).select_from(segments).where(
                segments.c.session_id == identifier, segments.c.state == "valid",
            )) or 0)
            reconnects = int(connection.scalar(
                sa.select(sessions.c.recording_reconnects).where(sessions.c.id == identifier)
            ) or 0)
    else:
        reconnects = 0
    valid_segments = prior_valid
    comment_state = "failed"
    last_attempt_detail = ""
    recoverable_segment_id = None
    loop_end = "completed"
    rec_budget_key = budget_owner_key(mode, broadcast_id, identifier, "recording")
    max_reconnects = settings["recording"]["reconnect_max_attempts"]
    retry_policy = settings["recording"]["streamlink"]
    delay = retry_policy["retry_initial_delay_seconds"]

    def _recording_loop() -> tuple[Path | None, int, int, str]:
        nonlocal reconnects, delay, last_attempt_detail, recoverable_segment_id
        stop.recording_phase = "starting"
        seg_no = 1
        if resuming:
            with engine.connect() as connection:
                current_no = connection.scalar(
                    sa.select(sa.func.max(segments.c.segment_no)).where(segments.c.session_id == identifier)
                )
            seg_no = int(current_no or 0) + 1
        final_path = None
        valid_count = prior_valid
        previous_valid_end = None
        previous_write = None
        recovery = StreamRecovery(quality)
        progress_check = threading.Lock()
        if prior_valid:
            with engine.connect() as connection:
                previous_valid_end = connection.scalar(sa.select(sa.func.max(segments.c.wall_ended_at)).where(
                    segments.c.session_id == identifier, segments.c.state == "valid",
                ))
        loop_end = "completed"
        tried = False
        pending_empty: dict | None = None

        def note_empty(reason: str, started_at: str, ended_at: str) -> None:
            nonlocal pending_empty
            if pending_empty is None:
                pending_empty = {"reason": reason, "started_at": started_at, "ended_at": ended_at}
                return
            pending_empty["ended_at"] = ended_at
            pending_empty["reason"] = reason

        def finish(path, count, reconnects_now, end):
            if recovery.stalled:
                logger.info("片側停止後の復旧未確認 session=%s track=%s quality=%s reason=%s",
                            identifier, recovery.stalled, recovery.previous or "-", end)
            # 後続で映像が確定した空振りは捨て済み。穴が残った終了だけ1件にする。手動停止は足さない。
            if pending_empty is not None and getattr(stop, "end_reason", None) != "manual_stop":
                record_gap(
                    engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                    reason=pending_empty["reason"], started_at=pending_empty["started_at"],
                    ended_at=pending_empty["ended_at"],
                )
            return path, count, reconnects_now, end

        def recheck_end(decision: bool | None) -> str:
            if stop.is_set():
                return "stopped"
            if time.monotonic() >= deadline:
                return "deadline"
            return "broadcast_check_ended" if decision is False else "recheck_unconfirmed"

        waited_for_budget = False
        while not stop.is_set() and time.monotonic() < deadline:
            waited_for_capacity = False
            while not stop.is_set():
                try:
                    check_capacity(engine, settings, folder, 0)
                    break
                except (OSError, ValueError):
                    stop.recording_phase = "capacity_wait"
                    waited_for_capacity = True
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return finish(final_path, valid_count, reconnects, "deadline")
                    stop.wait(min(delay, remaining))
            if stop.is_set():
                return finish(final_path, valid_count, reconnects, "stopped")
            if (waited_for_capacity or waited_for_budget) and recheck_live is not None:
                decision = _wait_for_live(
                    recheck_live, stop, deadline, delay, settings, identifier,
                    first_wait=0 if waited_for_budget else None,
                )
                if decision is not True:
                    return finish(final_path, valid_count, reconnects, recheck_end(decision))
            waited_for_budget = False
            with getattr(stop, "capture_admission_lock", nullcontext()):
                if stop.is_set() or time.monotonic() >= deadline:
                    loop_end = "stopped" if stop.is_set() else "deadline"
                    break
                allowed, attempt_id, denied = reserve_attempt(
                    engine, owner_key=rec_budget_key, job_kind="recording", max_attempts=max_reconnects,
                )
            if not allowed:
                if denied == "backoff_waiting":
                    stop.recording_phase = "reconnecting"
                    waited_for_budget = True
                    info = get_budget(engine, rec_budget_key)
                    remain = 0.0
                    if info and info.get("next_allowed_at"):
                        remain = (datetime.fromisoformat(info["next_allowed_at"]) - datetime.now(UTC)).total_seconds()
                    wait = min(max(0.0, remain) + 0.05, deadline - time.monotonic())
                    if stop.wait(max(0.0, wait)) or time.monotonic() >= deadline:
                        loop_end = "stopped" if stop.is_set() else "deadline"
                        break
                    continue
                record_gap(engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                           reason=f"retry_denied:{denied}", started_at=datetime.now(UTC).isoformat())
                loop_end = "recording_failed"
                break
            stop.recording_phase = "starting"
            if tried:
                reconnects += 1
            tried = True
            try:
                folder.mkdir(parents=True, exist_ok=True)
                seg_id = f"{identifier}_{attempt_id}"
                raw = folder / f".{seg_id}.recording.part"
                candidate = folder / f".{seg_id}.remux.part"
                filename = f"{naming_stem}_{segment_label(seg_no)}.mp4"
                wall_start = datetime.now(UTC).isoformat()
                with engine.begin() as connection:
                    connection.execute(segments.insert().values(
                        id=seg_id, session_id=identifier, state="pending", temporary_path=str(raw),
                        segment_no=seg_no, attempt_id=attempt_id, wall_started_at=wall_start,
                    ))
            except Exception as exc:
                loop_end = "recording_failed"
                last_attempt_detail = redact_diagnostic(str(exc))[:160]
                try:
                    record_gap(engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                               reason=f"recording_attempt_failed:{type(exc).__name__}",
                               started_at=datetime.now(UTC).isoformat())
                except Exception:
                    logger.exception("recording attempt gap failed")
                break
            diag: dict = {"session": identifier, "attempt": attempt_id}
            candidates = recovery.candidates()
            logger.info("録画取得開始 session=%s segment_no=%d attempt=%s reconnects=%d",
                        identifier, seg_no, attempt_id, reconnects)

            def remember_raw(identity: tuple[int, int]) -> None:
                volume, file_id = identity
                with engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        raw_volume_id=str(volume), raw_file_id=str(file_id),
                    ))

            def recheck_stall(cancel: threading.Event) -> bool | None:
                # 片方が受信できている区間は、再試行できる根拠があるときだけ確定に進める。
                if cancel.is_set() or stop.is_set() or time.monotonic() >= deadline:
                    return False
                # 前回の照合が通信中なら、重複させず受信を続ける。
                if not progress_check.acquire(blocking=False):
                    return None
                try:
                    budget = get_budget(engine, rec_budget_key)
                    if not budget or budget["suppression_reason"] or budget["consumed"] >= budget["max_attempts"]:
                        return False
                    if cancel.is_set() or stop.is_set() or time.monotonic() >= deadline:
                        return False
                    decision = recheck_progress(cancel) if recheck_progress else recheck_live()
                    return decision if not stop.is_set() and time.monotonic() < deadline else False
                finally:
                    progress_check.release()

            try:
                identity = None
                if broadcast.platform == "tiktok":
                    with engine.connect() as connection:
                        row = connection.execute(broadcasts.select().where(broadcasts.c.id == broadcast_id)).mappings().one()
                    observed = stored_broadcast(row)
                    identity = (observed.stream_id, observed.room_id)
                first, last_write = record(
                    engine, settings, url, candidates, raw, deadline, stop,
                    broadcast.external_id if broadcast.platform == "twitcasting" else None,
                    platform=broadcast.platform, diagnostics_out=diag,
                    expected_identity=identity, on_raw_ready=remember_raw,
                    recheck_stall=recheck_stall if recheck_live is not None else None,
                ) or (None, None)
            except Exception as exc:
                wall_end = datetime.now(UTC).isoformat()
                reason = "capacity_exceeded" if isinstance(exc, CapacityExceeded) else "recording_attempt_failed"
                record_gap(engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                           reason=f"{reason}:{type(exc).__name__}", started_at=wall_start, ended_at=wall_end)
                if getattr(stop, "reap_child", None):
                    # 未回収の子が出力を保持し得る。空でも残し、finally で held にする。
                    loop_end = "recording_failed"
                    break
                if _hold_or_discard_raw(engine, seg_id, raw, diag.get("raw_identity"), wall_end):
                    seg_no += 1
                loop_end = "capacity_wait" if isinstance(exc, CapacityExceeded) else "recording_failed"
                if loop_end == "capacity_wait" and recheck_live is not None:
                    # Same capture, same retry budget. Recheck LIVE before another reservation.
                    decision = _wait_for_live(recheck_live, stop, deadline, delay, settings, identifier)
                    if decision is True:
                        continue
                    if stop.is_set() or time.monotonic() >= deadline:
                        loop_end = recheck_end(decision)
                break
            finally:
                _log_stream_warnings(diag, identifier, seg_id)
            wall_end = diag.get("child_ended_at") or datetime.now(UTC).isoformat()
            selected = diag.get("selected_quality")
            stalled = STALL_TRACK.get(diag.get("timed_out"))
            if broadcast.platform in ("tiktok", "twitcasting"):
                selection = "設定順"
                if recovery.stalled:
                    selection = "同じ画質を優先"
                    if recovery.previous in recovery.failed:
                        selection = "同じ停滞の再発で別候補を優先"
                if selected and candidates.split(",")[0] not in ("best", selected):
                    selection += "・優先候補なし"
                logger.info(
                    "録画品質 session=%s attempt=%s requested=%s previous=%s selected=%s reason=%s stall_ms=%s",
                    identifier, attempt_id, settings["recording"]["recording_quality"], recovery.previous or "-",
                    selected or "不明", selection, diag.get("stall_ms", "-"),
                )
            logger.info(
                "録画取得終了 session=%s attempt=%s first_write=%s last_write=%s bytes=%s rc=%s timeout=%s",
                identifier, attempt_id, datetime.fromtimestamp(first, UTC).isoformat() if first is not None else "-",
                datetime.fromtimestamp(last_write, UTC).isoformat() if last_write is not None else "-",
                diag.get("bytes_written"), diag.get("return_code"), diag.get("timed_out"),
            )
            overlap = 0.0
            if first is not None and raw.is_file() and raw.stat().st_size > 0:
                stop.recording_phase = "saving"
                finalize_start = time.monotonic()
                try:
                    final_path = finalize_segment_media(
                        engine, settings, seg_id, folder, raw, candidate, filename, first, last_write, tools,
                        broadcast.platform, wall_end, expected_raw_id=diag.get("raw_identity"), capture_stop=stop,
                        write_checkpoints=diag.get("write_checkpoints"),
                        dash_start=diag.get("dash_start"),
                    )
                    if previous_valid_end:
                        reason = recovery.reconnect_reason(selected, stalled, diag.get("av_progress", False))
                        try:
                            pause = datetime.fromisoformat(wall_start) - datetime.fromisoformat(previous_valid_end)
                            pause_ms = round(pause.total_seconds() * 1000)
                        except (TypeError, ValueError):
                            pause_ms = None
                        write_gap = round((first - previous_write) * 1000) if previous_write is not None else None
                        logger.info("録画再接続後の区間確定 session=%s attempt=%s previous_end=%s attempt_start=%s "
                                    "pause_ms=%s write_gap_ms=%s result=%s",
                                    identifier, attempt_id, previous_valid_end, wall_start,
                                    pause_ms if pause_ms is not None else "-", write_gap if write_gap is not None else "-", reason)
                        record_gap(
                            engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                            reason=reason, started_at=previous_valid_end, ended_at=wall_start,
                        )
                    recovery.observe(selected, stalled)
                    previous_write = last_write
                    pending_empty = None
                    previous_valid_end = wall_end
                    valid_count += 1
                    seg_no += 1
                    delay = retry_policy["retry_initial_delay_seconds"]
                    # 確定できた区間だけ、保存中に経過した分を直後の待機に算入する。
                    overlap = min(delay, max(0.0, time.monotonic() - finalize_start))
                except MediaInterrupted:
                    # Job回収待ちの候補も所有世代と共に残す。起動時の復旧器だけが
                    # 変換途中の同一世代を照合し、検証できた生ファイルを再確定する。
                    recoverable = segments.c.candidate_path.is_(None)
                    if getattr(stop, "reap_child", None):
                        recoverable = sa.or_(recoverable, segments.c.candidate_path == str(candidate))
                    dash = _dash_origin(settings, broadcast.platform, first, diag.get("dash_start"))
                    with engine.begin() as connection:
                        saved = connection.execute(segments.update().where(
                            segments.c.id == seg_id, segments.c.state == "pending", recoverable,
                        ).values(
                            started_at=datetime.fromtimestamp(first if dash is None else dash, UTC).isoformat(),
                            sync_method="dash_segment_time" if dash is not None else None,
                            last_write_at=datetime.fromtimestamp(last_write, UTC).isoformat() if last_write else None,
                            wall_ended_at=wall_end,
                        ))
                        if saved.rowcount == 1:
                            recoverable_segment_id = seg_id
                    logger.warning("recording finalization interrupted session_id=%s segment_id=%s", identifier, seg_id)
                    loop_end = "stopped"
                    break
                except PrerollOnly:
                    if _hold_or_discard_raw(engine, seg_id, raw, diag.get("raw_identity"), wall_end, discard_content=True):
                        seg_no += 1
                    record_gap(
                        engine, session_id=identifier, job_kind="recording",
                        gap_kind="tail_candidate" if valid_count else "confirmed",
                        reason="preroll_only", started_at=wall_start, ended_at=wall_end,
                    )
                except Exception as exc:
                    record_gap(engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                               reason=f"finalize_failed:{exc}", started_at=wall_start, ended_at=wall_end)
                    with engine.begin() as connection:
                        connection.execute(segments.update().where(
                            segments.c.id == seg_id, segments.c.state == "pending",
                        ).values(state="held", wall_ended_at=wall_end,
                        ))
                    seg_no += 1
                finally:
                    logger.info("動画の確定処理終了 session=%s attempt=%s finalize_ms=%d",
                                identifier, attempt_id, round((time.monotonic() - finalize_start) * 1000))
            elif raw.is_file() and raw.stat().st_size > 0:
                # A child can leave media without a trusted start timestamp.
                with engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        state="held", wall_ended_at=wall_end,
                    ))
                record_gap(engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                           reason="written_media_start_unconfirmed", started_at=wall_start, ended_at=wall_end)
                loop_end = "recording_failed"
                break
            else:
                # An empty capture consumes a number only if an unverified file must be retained.
                if recovery.stalled and selected and selected != recovery.previous:
                    recovery.failed.add(selected)
                if _hold_or_discard_raw(engine, seg_id, raw, diag.get("raw_identity"), wall_end):
                    seg_no += 1
                gap_reason = "empty_recording_attempt"
                if "return_code" in diag or diag.get("timed_out") or diag.get("stderr") or "bytes_written" in diag:
                    summary = redact_diagnostic(str(diag.get("stderr") or ""))
                    details = [str(diag["timed_out"])] if diag.get("timed_out") else []
                    if diag.get("return_code") is not None:
                        details.append(f"rc={diag['return_code']}")
                    if diag.get("bytes_written") is not None:
                        details.append(f"bytes={diag['bytes_written']}")
                    gap_reason = ":".join(filter(None, (gap_reason, *details, summary)))
                    last_attempt_detail = (summary or ":".join(details))[:160]
                note_empty(gap_reason, wall_start, wall_end)
            if stop.is_set():
                loop_end = "stopped"
                break
            if time.monotonic() >= deadline:
                loop_end = "deadline"
                break
            if recheck_live is None:
                loop_end = "completed"
                break
            first_wait = delay - overlap
            with getattr(stop, "capture_admission_lock", nullcontext()):
                # 停止で確定した自動取得の抑止を待機時刻の更新で上書きしない。
                if stop.is_set():
                    loop_end = "stopped"
                    break
                record_backoff(engine, owner_key=rec_budget_key, delay_seconds=first_wait)
            logger.info("録画再接続待機 session=%s attempt=%s delay_ms=%d overlap_ms=%d",
                        identifier, attempt_id, round(delay * 1000), round(overlap * 1000))
            decision = _wait_for_live(recheck_live, stop, deadline, delay, settings, identifier, first_wait=first_wait)
            if decision is not True:
                loop_end = recheck_end(decision)
                break
            delay = min(retry_policy["retry_max_delay_seconds"], delay * 2)
        else:
            loop_end = "stopped" if stop.is_set() else "deadline"
        return finish(final_path, valid_count, reconnects, loop_end)

    comment_local_stop = threading.Event()
    comment_stop = _LinkedStop(stop, comment_local_stop)
    late_wait = float(settings["comments"]["collection"]["late_receive_wait_seconds"])
    batch_size = int(settings["comments"]["collection"]["queue_batch_size"])

    def collect():
        def save(events, *, cursor=None):
            count = save_comments(engine, identifier, events, batch_size=batch_size, cursor=cursor, stop=stop)
            if events:
                stop.comment_progress = "active"
            return count

        try:
            result = collect_comments(save, deadline, comment_stop)
        except Exception:
            stop.comment_progress = "failed"
            raise
        finally:
            stop.comment_finished_at = time.monotonic()
            stop.comment_timeout = stop.comment_finished_at >= getattr(stop, "comment_shutdown_deadline", float("inf"))
            if stop.comment_timeout:
                logger.warning("comment shutdown deadline exceeded session_id=%s", identifier)
        if stop.comment_timeout:
            result = "failed"
        stop.comment_progress = result
        return result

    try:
        # 録画自身はRecorderの管理スレッド。コメントが戻るまでactiveと試験所有権を残し、
        # サービス側は短縮可能な共通期限までこの録画だけを待つ。
        with OwnedExecutor("capture-comments", limit=1) as pool:
            collection_future = pool.submit(collect)
            loop_end = "completed"
            try:
                last_result, valid_segments, reconnects, loop_end = _recording_loop()
            except Exception as exc:
                loop_end = "recording_failed"
                last_attempt_detail = redact_diagnostic(str(exc))[:160]
                try:
                    with engine.connect() as connection:
                        valid_segments = int(connection.scalar(sa.select(sa.func.count()).select_from(segments).where(
                            segments.c.session_id == identifier, segments.c.state == "valid",
                        )) or prior_valid)
                except Exception:
                    valid_segments = prior_valid
            finally:
                stop.recording_complete = True
                if not collection_future.done():
                    reason = getattr(stop, "end_reason", None)
                    # 録画だけの失敗では、配信終了・利用者停止・期限までコメントを続ける。
                    if (
                        loop_end in {"recording_failed", "capacity_wait", "recheck_unconfirmed"}
                        and not stop.is_set()
                        and reason not in {"broadcast_ended", "manual_stop", "shutdown", "restricted"}
                        and time.monotonic() < deadline
                    ):
                        while not collection_future.done() and not stop.is_set() and time.monotonic() < deadline:
                            time.sleep(0.05)
                    # 映像が無い失敗では遅延待ちでエラー返却を止めない。配信終了時だけ、停止済みでも遅着を待つ。
                    elif valid_segments > 0 and late_wait > 0 and (reason == "broadcast_ended" or not stop.is_set()):
                        wait_end = time.monotonic() + late_wait
                        hard_stop = {"manual_stop", "shutdown", "restricted", "config_disabled"}
                        while not collection_future.done() and time.monotonic() < wait_end:
                            current = getattr(stop, "end_reason", None)
                            if current in hard_stop or getattr(stop, "shutdown_deadline", None):
                                break
                            if current != "broadcast_ended" and stop.is_set():
                                break
                            slice_s = min(0.05, max(0.0, wait_end - time.monotonic()))
                            if reason == "broadcast_ended":
                                time.sleep(slice_s)
                            elif stop.wait(slice_s):
                                break
                    comment_local_stop.set()
                try:
                    comment_state = collection_future.result()
                except Exception:
                    comment_state = "failed"
        if valid_segments == 0:
            if last_attempt_detail:
                logger.warning("no recorded media session_id=%s detail=%s", identifier, last_attempt_detail)
            raise ValueError("書込済み映像データがありません")
        return identifier, last_result
    finally:
        now_iso = datetime.now(UTC).isoformat()
        reason = getattr(stop, "end_reason", None)
        # 映像の再照合が先に尽きても、コメントが共通期限まで続けば孤立終了ではない。
        reached_deadline = loop_end == "deadline" or (
            loop_end in {"recheck_unconfirmed", "capacity_wait"} and time.monotonic() >= deadline
        )
        if not reason and reached_deadline:
            reason = stop.end_reason = "collection_deadline"
        if not reason and loop_end == "recheck_unconfirmed":
            reason = stop.end_reason = "ended_unconfirmed"
        if not reason and loop_end == "capacity_wait":
            reason = stop.end_reason = "capacity_wait"
        # 再確認が終了または別配信と判定し、制限や手動停止でなければ配信終了として残す。
        if loop_end == "broadcast_check_ended" and reason not in {
            "restricted", "manual_stop", "shutdown", "config_disabled", "ended_unconfirmed",
        }:
            if not reason:
                stop.end_reason = "broadcast_ended"
            reason = "broadcast_ended"
        with engine.begin() as connection:
            rec_state = "valid" if valid_segments > 0 else "held"
            if comment_state == "failed" and (broadcast.platform == "instagram" or getattr(stop, "comment_timeout", False)):
                # 停止期限超過・収集例外でも保存済みのバッチを最終状態へ反映。
                comment_state = sa.case((sessions.c.comment_saved > 0, "partial"), else_="failed")
            connection.execute(sessions.update().where(sessions.c.id == identifier).values(
                ended_at=now_iso, converged_at=now_iso, recording_state=rec_state,
                comment_state=comment_state, recording_reconnects=reconnects,
                end_reason=sa.case((sessions.c.manual_stop, "manual_stop"), else_=reason),
                ended_unconfirmed=sa.case((sessions.c.manual_stop, False), else_=reason == "ended_unconfirmed"),
            ))
            connection.execute(segments.update().where(
                segments.c.session_id == identifier, segments.c.state == "pending", segments.c.id != recoverable_segment_id,
            ).values(state="held", wall_ended_at=now_iso))
            if reason == "broadcast_ended":
                mark_platform_ended(connection, broadcast_id, now_iso)
            # Instagramの単発終了中に監視を有効にしても、同じ配信の自動取得には移らない。
            if reason == "ended_unconfirmed" and (mode == "auto" or broadcast.platform == "instagram"):
                suppress_broadcast_auto(engine, broadcast_id, reason, connection=connection)
        if valid_segments > 0 and on_converged is not None:
            on_converged(identifier)


def _log_stream_warnings(diag: dict, session_id: str, seg_id: str) -> None:
    """録画が正常に終わっても、途中の streamlink の警告・エラーを区間と結び付けて残す。"""
    for item in diag.get("warnings") or ():
        logger.warning(
            "streamlink warning session=%s segment=%s at=%s source=%s detail=%s",
            session_id, seg_id, item["at"], item["source"], item["message"],
        )
    if diag.get("warnings_omitted"):
        logger.warning(
            "streamlink warnings omitted session=%s segment=%s count=%d",
            session_id, seg_id, diag["warnings_omitted"],
        )


def _output_occupied(folder: Path, filename: str) -> bool:
    """動画名に加え、同じ語幹の字幕（拡張ASS時の `_normal.ass`・旧名の `_extended.ass` を含む）があるときも衝突とみなす。"""
    stem = filename.rsplit(".", 1)[0]
    return any((folder / name).exists() for name in (
        filename, f"{stem}_comment.srt", f"{stem}_speech.srt", f"{stem}.ass", f"{stem}_normal.ass",
        f"{stem}_extended.ass",
    ))


def _dash_origin(settings, platform, first, dash_start):
    if (platform == "instagram" and dash_start is not None
            and 0 <= first - dash_start <= settings["recording"]["streamlink"]["startup_timeout_seconds"]):
        return dash_start
    return None


def finalize_segment_media(
    engine, settings, seg_id, folder, raw, candidate, filename, first, last_write, tools, platform, wall_end: str,
    *, expected_raw_id: tuple[int, int] | None = None,
    capture_stop: threading.Event | None = None,
    write_checkpoints: list[tuple[int, int]] | None = None,
    dash_start: float | None = None,
) -> Path:
    dash_start = _dash_origin(settings, platform, first, dash_start)
    if dash_start is not None:
        first = dash_start
    policy = settings["recording"]["ffmpeg"]
    check_capacity(engine, settings, folder, raw.stat().st_size, remux=True)
    raw_identity = file_identity(raw)
    if expected_raw_id is not None and raw_identity != expected_raw_id:
        raise ValueError("録画一時ファイルの所有世代が変わりました")
    budget = FinalizationBudget(time.monotonic() + float(policy["finalize_timeout_seconds"]), capture_stop, seg_id, cwd=folder if platform == "instagram" else None)
    timeline_shifts = []
    media_gaps: list[MediaGap] = []
    head_lead_ms = 0
    with pin_media_input(raw, raw_identity):
        # 強制終了では例外処理も走らない。最初の子処理より先に復旧用の時刻を確定する。
        with engine.begin() as connection:
            connection.execute(segments.update().where(segments.c.id == seg_id).values(
                started_at=datetime.fromtimestamp(first, UTC).isoformat(),
                sync_method="dash_segment_time" if dash_start is not None else None,
                last_write_at=datetime.fromtimestamp(last_write, UTC).isoformat() if last_write else None,
                wall_ended_at=wall_end, raw_volume_id=str(raw_identity[0]), raw_file_id=str(raw_identity[1]),
            ))
        trim = 0.0
        if platform == "twitcasting":
            from .twitcasting_preroll import analyse_head

            trim = analyse_head(tools, raw, budget)
        candidate_identity = None
        with engine.begin() as connection:
            connection.execute(segments.update().where(segments.c.id == seg_id).values(candidate_path=str(candidate)))
        try:
            with reserve_media_output(candidate) as candidate_identity:
                # 強制終了後の再起動で、この世代の変換途中ファイルだけを照合・削除できるよう記録する。
                with engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        volume_id=str(candidate_identity[0]), file_id=str(candidate_identity[1]),
                    ))
                duration_ms = tools.remux(
                    raw, candidate, budget, policy["log_level"], trim=trim, reserved_output=True,
                )
                verified_size = candidate.stat().st_size
            if platform == "instagram":
                tools.probe(candidate, budget, require_audio=True)
            publish_from, identity = candidate, candidate_identity
            first_media_iso = datetime.fromtimestamp(first + trim, UTC).isoformat()
            last_write_iso = datetime.fromtimestamp(last_write, UTC).isoformat() if last_write else None
            delta_for_shifts = media_write_delta_ms(first_media_iso, last_write_iso, duration_ms)
            if hasattr(tools, "analyse_timeline"):
                timeline_shifts, head_lead_ms = tools.analyse_timeline(
                    raw, candidate, budget,
                    duration_ms=duration_ms, trim_seconds=trim, checkpoints=write_checkpoints,
                    first_wall_ms=int(round((first + trim) * 1000)),
                    last_write_ms=int(round(last_write * 1000)) if last_write else None,
                    gaps_out=media_gaps,
                )
            elif hasattr(tools, "detect_timeline_shifts"):
                timeline_shifts = tools.detect_timeline_shifts(
                    raw, candidate, budget,
                    duration_ms=duration_ms, trim_seconds=trim,
                    checkpoints=write_checkpoints, write_delta_ms=delta_for_shifts,
                )
        except Exception as exc:
            interrupted = isinstance(exc, MediaInterrupted)
            if getattr(capture_stop, "reap_child", None) or (capture_stop is None and interrupted):
                # 起動復旧中の回収期限超過も、原本と候補の世代を残して上位へ伝える。
                raise
            candidate_removed = False
            if candidate_identity:
                try:
                    remove_owned(candidate, candidate_identity)
                    candidate_removed = True
                except FileNotFoundError:
                    candidate_removed = True
                except (OSError, ValueError):
                    pass
            if interrupted:
                if candidate_removed:
                    with engine.begin() as connection:
                        connection.execute(segments.update().where(segments.c.id == seg_id).values(
                            candidate_path=None, volume_id=None, file_id=None,
                        ))
                raise
            if trim > 0:
                raise ValueError("確認済みプリロールを除去できなかったため正式公開しません") from exc
            if platform == "instagram":
                codec, file_format, duration_ms = tools.probe(raw, budget, require_audio=True)
                if file_format != "mpegts":
                    raise ValueError("DASHの元媒体形式を確認できません")
            else:
                codec, file_format, duration_ms = tools.probe(raw, budget)
            if not codec or not duration_ms or file_identity(raw) != raw_identity:
                raise
            publish_from, identity = raw, raw_identity
            verified_size = raw.stat().st_size
            media_gaps.clear()  # 調べたのは公開しない変換候補なので、欠落の記録には使わない。
            kind = {part.strip().lower() for part in (file_format or "").split(",")}
            ext = ".flv" if "flv" in kind else ".ts"
            filename = filename[:-4] + ext if filename.endswith(".mp4") else filename + ext
    destination = folder / filename
    # 録画先頭でまとめて書き込まれた分（実測できた場合のみ）だけ媒体0秒を最初の書込より前へ戻す。
    first_media = datetime.fromtimestamp(first + trim - head_lead_ms / 1000, UTC)
    last_write_at = datetime.fromtimestamp(last_write, UTC).isoformat() if last_write else None
    delta_ms = media_write_delta_ms(first_media.isoformat(), last_write_at, duration_ms)
    shifts_json = dump_timeline_shifts(timeline_shifts)
    sync_method = "first_write_plus_preroll_trim" if trim else "first_write_observed"
    if dash_start is not None:
        sync_method = "dash_segment_time"
    if head_lead_ms:
        sync_method += "_head_burst_measured"
    logger.info(
        "segment timeline seg_id=%s duration_ms=%s head_lead_ms=%d write_delta_ms=%s shifts=%d shift_total_ms=%d "
        "media_gaps=%d media_gap_total_ms=%d detail=%s",
        seg_id, duration_ms, head_lead_ms, delta_ms if delta_ms is not None else "unknown",
        len(timeline_shifts), sum(item.wall_gap_ms for item in timeline_shifts),
        len(media_gaps), sum(item.end_ms - item.start_ms for item in media_gaps),
        format_write_delta(delta_ms) or "unknown",
    )
    with engine.connect() as connection:
        session_id = connection.scalar(sa.select(segments.c.session_id).where(segments.c.id == seg_id))
    with session_work_lock(session_id):
        with engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            fixed = connection.scalar(sa.select(sessions.c.filename_disambiguator).where(sessions.c.id == session_id))
            if fixed is None:
                fixed = ""
                if _output_occupied(folder, destination.name):
                    clean_id = re.sub("[^a-zA-Z0-9]", "", session_id)
                    for length in range(12, len(clean_id) + 12, 4):
                        fixed = "_q" + (clean_id + hashlib.sha256(session_id.encode()).hexdigest())[:length]
                        proposed = re.sub(r"(_(?:seg|s)\d{3,}(?:\.[^.]+)+)$", lambda m: fixed + m[0], filename)
                        if not _output_occupied(folder, proposed):
                            break
                    else:
                        raise FileExistsError("録画ファイル名の衝突を解決できません")
                connection.execute(sessions.update().where(sessions.c.id == session_id).values(filename_disambiguator=fixed))
            if fixed:
                destination = folder / re.sub(r"(_(?:seg|s)\d{3,}(?:\.[^.]+)+)$", lambda m: fixed + m[0], filename)
            connection.execute(segments.update().where(segments.c.id == seg_id).values(
                state="publishing", candidate_path=str(publish_from), path=str(destination), volume_id=str(identity[0]),
                file_id=str(identity[1]), started_at=first_media.isoformat(), duration_ms=duration_ms,
                raw_volume_id=str(raw_identity[0]), raw_file_id=str(raw_identity[1]),
                last_write_at=last_write_at,
                timeline_shifts_json=shifts_json,
                timeline_shift_enabled=True,
                sync_method=sync_method, head_lead_ms=head_lead_ms or None,
                size_bytes=verified_size, wall_ended_at=wall_end,
            ))
            # 公開状態への移行と同じ取引で残す。公開だけ後で回復した場合も欠落が失われない。
            if media_gaps:
                segment_no = connection.scalar(sa.select(segments.c.segment_no).where(segments.c.id == seg_id))
                for gap in media_gaps:
                    started_at, ended_at = (
                        (first_media + timedelta(milliseconds=media_to_wall_offset(value, timeline_shifts))).isoformat()
                        for value in (gap.start_ms, gap.end_ms)
                    )
                    insert_gap(
                        connection, session_id=session_id, job_kind="recording", gap_kind="confirmed",
                        reason=media_gap_reason(int(segment_no or 1), gap), started_at=started_at, ended_at=ended_at,
                    )
            row = connection.execute(sa.select(segments, sa.literal(platform).label("platform")).where(
                segments.c.id == seg_id,
            )).one()
        _finish_publication(engine, tools, row, raw, raw_identity, publish_from, destination, identity, budget)
    return destination


def _accept_published_segment(engine, seg_id, raw, raw_identity, source, *, saved_at=None):
    raw_retained = False
    if source != raw and raw_identity:
        try:
            remove_owned(raw, raw_identity)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            raw_retained = True
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == seg_id).values(
            state="valid", srt_state="unexported", speech_state="pending", ass_state="pending",
            video_saved_at=saved_at,
            raw_retained=raw_retained or (source != raw and raw.exists()),
            candidate_path=str(raw.parent / f".{seg_id}.remux.part")
            if source == raw and (raw.parent / f".{seg_id}.remux.part").exists() else None,
        ))
        connection.execute(sessions.update().where(
            sessions.c.id == sa.select(segments.c.session_id).where(segments.c.id == seg_id).scalar_subquery(),
            sessions.c.ended_at.is_not(None),
        ).values(recording_state="valid"))


def _verify_publication(tools, row, path, dest, budget, *, original):
    # ファイルIDは上書きでは変わらない。公開取引で保存した実測値も照合する。
    if not row.size_bytes or path.stat().st_size != row.size_bytes:
        raise ValueError("公開媒体のサイズが一致しません")
    instagram = row.platform == "instagram"
    codec, fmt, duration = tools.probe(path, budget, require_audio=True) if instagram else tools.probe(path, budget)
    expected = {".ts": "mpegts", ".flv": "flv"}.get(dest.suffix.lower()) if original else "mp4"
    if (not codec or not duration or duration != row.duration_ms or expected not in fmt.split(",")
            or (not original and dest.suffix.lower() != ".mp4")
            or (original and instagram and expected != "mpegts")):
        raise ValueError("公開媒体の形式または長さが一致しません")


def _finish_publication(engine, tools, row, raw, raw_id, source, dest, identity, budget, *, published=False):
    saved_at = None
    if not published:
        with pin_media_input(source, identity):
            _verify_publication(tools, row, source, dest, budget, original=source == raw)
        publish_media(source, dest, identity)
        saved_at = datetime.now(UTC).isoformat()
    # 公開時の入替・上書きも再照合し、原本整理とDB確定まで公開先を固定する。
    with pin_media_input(dest, identity):
        _verify_publication(tools, row, dest, dest, budget, original=source == raw)
        _accept_published_segment(engine, row.id, raw, raw_id, source, saved_at=saved_at)


def recover_publishing_segments(engine, settings: dict) -> None:
    with engine.connect() as connection:
        rows = connection.execute(sa.select(segments, sessions.c.naming_directory, broadcasts.c.platform).select_from(
            segments.join(sessions, sessions.c.id == segments.c.session_id)
            .join(broadcasts, broadcasts.c.id == sessions.c.broadcast_id)
        ).where(segments.c.state == "publishing")).all()
    if not rows:
        return
    try:
        tools = MediaTools.resolve(settings["paths"]["ffmpeg_bin"])
    except (OSError, ValueError, subprocess.SubprocessError, IndexError):
        return
    for row in rows:
        with session_work_lock(row.session_id):
            try:
                if not row.path or not row.candidate_path or not row.duration_ms or not row.volume_id or not row.file_id:
                    continue
                dest = checked_local_path(Path(row.path))
                source = checked_local_path(Path(row.candidate_path))
                raw = checked_local_path(Path(row.temporary_path))
                parent = checked_local_path(Path(row.naming_directory)) if row.naming_directory else raw.parent
                if dest.parent != parent or source.parent != parent or raw.parent != parent or not volume_mounted(dest):
                    continue
                if raw.name != f".{row.id}.recording.part" or source.name not in {raw.name, f".{row.id}.remux.part"}:
                    continue
                identity = int(row.volume_id), int(row.file_id)
                raw_id = (int(row.raw_volume_id), int(row.raw_file_id)) if row.raw_volume_id and row.raw_file_id else None
                if source == raw and raw_id != identity:
                    continue
                # 中断前に公開済みなら、復旧時刻を保存時刻にしない。
                try:
                    dest.lstat()
                    published = True
                except FileNotFoundError:
                    published = False
                _finish_publication(engine, tools, row, raw, raw_id, source, dest, identity, 10, published=published)
            except (OSError, ValueError, subprocess.SubprocessError, KeyError):
                logger.warning("media publication held for segment %s", row.id)


def recover_recording_parts(engine, ended_at: str, settings: dict | None = None) -> None:
    """検証できた未確定の生ファイルだけ再確定し、根拠が足りないものは保留する。"""
    with engine.connect() as connection:
        pending = connection.execute(
            sa.select(segments, sessions.c.naming_directory, sessions.c.naming_stem, broadcasts.c.platform)
            .select_from(
                segments.join(sessions, sessions.c.id == segments.c.session_id)
                .join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)
            )
            .where(segments.c.state == "pending")
        ).all()
    tools = None
    if settings is not None and pending:
        try:
            tools = MediaTools.resolve(settings["paths"]["ffmpeg_bin"])
        except (OSError, ValueError, subprocess.SubprocessError, IndexError):
            tools = None
    for row in pending:
        if not row.raw_volume_id or not row.raw_file_id:
            continue
        try:
            raw = checked_local_path(Path(row.temporary_path))
            if raw.name != f".{row.id}.recording.part":
                continue
            raw_id = int(row.raw_volume_id), int(row.raw_file_id)
            with session_work_lock(row.session_id):
                finalized = False
                if tools is not None:
                    try:
                        finalized = _finalize_verified_raw(engine, settings, tools, row, raw, raw_id, ended_at)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        logger.warning("verified raw finalize held for segment %s", row.id)
                if not finalized and not row.candidate_path:
                    with engine.connect() as connection:
                        if not connection.scalar(sa.select(segments.c.id).where(
                            segments.c.id == row.id, segments.c.state == "pending", segments.c.candidate_path.is_(None),
                        )):
                            continue
                    _hold_or_discard_raw(engine, row.id, raw, raw_id, ended_at)
        except (OSError, ValueError, subprocess.SubprocessError):
            logger.warning("raw recording held for segment %s", row.id)


def _discard_interrupted_candidate(engine, row, raw: Path) -> bool:
    """変換中の強制終了で残った同一世代の変換途中ファイルだけを削除し、再確定できる状態へ戻す。"""
    candidate = checked_local_path(Path(row.candidate_path))
    if candidate != raw.parent / f".{row.id}.remux.part" or not volume_mounted(candidate):
        return False
    try:
        candidate.lstat()
    except FileNotFoundError:
        pass
    else:
        if not row.volume_id or not row.file_id:
            return False
        expected = int(row.volume_id), int(row.file_id)
        if file_identity(candidate) != expected:
            return False
        try:
            remove_owned(candidate, expected)
        except FileNotFoundError:
            pass
    with engine.begin() as connection:
        cleared = connection.execute(segments.update().where(
            segments.c.id == row.id, segments.c.state == "pending", segments.c.candidate_path == row.candidate_path,
        ).values(candidate_path=None, volume_id=None, file_id=None))
    return cleared.rowcount == 1


def _finalize_verified_raw(engine, settings, tools, row, raw: Path, raw_id: tuple[int, int], ended_at: str) -> bool:
    """所有世代・保存先・開始時刻・再生可能長が揃う生ファイルだけ既存の確定処理へ渡す。"""
    if not row.naming_directory or not row.naming_stem or not row.wall_started_at or not row.segment_no:
        return False
    folder = checked_local_path(Path(row.naming_directory))
    if raw.parent != folder or not volume_mounted(folder) or file_identity(raw) != raw_id or raw.stat().st_size <= 0:
        return False
    started = datetime.fromisoformat(row.started_at or row.wall_started_at)
    last_write = datetime.fromisoformat(row.last_write_at).timestamp() if row.last_write_at else raw.stat().st_mtime
    # 生ファイルを再確定できる根拠が揃うまでは、変換候補も空の出力も保全する。
    with pin_media_input(raw, raw_id):
        _codec, _fmt, duration = tools.probe(raw, 10, require_audio=True) if row.platform == "instagram" else tools.probe(raw, 10)
        if not duration or (row.candidate_path and not _discard_interrupted_candidate(engine, row, raw)):
            return False
    filename = f"{row.naming_stem}_{segment_label(int(row.segment_no))}.mp4"
    candidate = folder / f".{row.id}.remux.part"
    finalize_segment_media(
        engine, settings, row.id, folder, raw, candidate, filename,
        started.timestamp(), last_write, tools, row.platform, row.wall_ended_at or ended_at,
        expected_raw_id=raw_id,
        dash_start=started.timestamp() if row.started_at and row.sync_method == "dash_segment_time" else None,
    )
    return True


def record(
    engine, settings, url, quality, raw, deadline, stop, movie_id, *,
    platform: str | None = None, diagnostics_out: dict | None = None,
    expected_identity: tuple[str | None, str | None] | None = None, on_raw_ready=None,
    recheck_stall=None,
):
    check_capacity(engine, settings, raw.parent, 0)
    if stop.is_set() or time.monotonic() >= deadline:
        return None
    return capture_stream(
        url, quality, raw, settings["recording"]["streamlink"], deadline, stop, movie_id,
        lambda size: check_capacity(engine, settings, raw.parent, size), platform=platform,
        diagnostics_out=diagnostics_out, tiktok_identity=expected_identity, on_raw_ready=on_raw_ready,
        recheck_stall=recheck_stall,
    )


def _wait_for_live(
    recheck_live, stop, deadline: float, delay: float, settings: dict, session_id: str = "",
    *, first_wait: float | None = None,
) -> bool | None:
    cutoff = min(deadline, time.monotonic() + settings["monitoring"]["orphan_recheck_seconds"])
    max_delay = settings["recording"]["streamlink"]["retry_max_delay_seconds"]
    wait = delay if first_wait is None else first_wait
    phase = "reconnecting"
    while (remaining := cutoff - time.monotonic()) > 0:
        stop.recording_phase = phase
        before = time.monotonic()
        if stop.wait(min(wait + 0.05, remaining)) or stop.is_set() or time.monotonic() >= cutoff:
            logger.info("配信再確認の待機を中止 session=%s wait_ms=%d", session_id, round((time.monotonic() - before) * 1000))
            return None
        stop.recording_phase = "checking"
        checking = time.monotonic()
        phase = "reconnecting"
        try:
            decision = recheck_live()
        except ExternalHeld as exc:
            if exc.transient:
                phase = "budget_wait"
            decision = None
        except Exception:
            decision = None
        logger.info(
            "配信再確認 session=%s wait_ms=%d check_ms=%d result=%s", session_id,
            round((checking - before) * 1000), round((time.monotonic() - checking) * 1000),
            "通信枠待ち" if phase == "budget_wait" else (
                "同一配信" if decision else ("再接続終了" if decision is False else "未確認")
            ),
        )
        if stop.is_set() or time.monotonic() >= cutoff:
            return None
        if decision is not None:
            return decision
        delay = min(max_delay, max(0.05, delay * 2))
        wait = delay
    return None


class CapacityExceeded(ValueError):
    """録画先の空きが一時的に不足している。"""


def check_capacity(engine, settings, directory, incoming: int, *, remux=False):
    del engine
    minimum = math.ceil(settings["storage"]["min_free_gib"] * 1024**3)
    try:
        free = shutil.disk_usage(directory).free
    except (OSError, ValueError) as exc:
        raise CapacityExceeded("録画先の空き容量を確認できません") from exc
    if free < minimum + (incoming if remux else 0):
        raise CapacityExceeded("録画先の空き容量が不足しています")
