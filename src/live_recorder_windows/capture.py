import hashlib
import logging
import math
import re
import shutil
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import insert

from .comment_srt import SegmentClock, assign_comments, render_assigned
from .database import app_state, broadcasts, comments, segments, sessions
from .files import checked_local_path, file_identity, remove_owned, require_ntfs, write_new
from .logs import redact_diagnostic
from .media import MediaTools, capture_stream, format_write_delta, media_filename, media_write_delta_ms, publish_media
from .retry_budget import (
    budget_owner_key,
    get_budget,
    is_auto_recording_blocked,
    record_backoff,
    record_gap,
    reserve_attempt,
    suppress_broadcast_auto,
)
from .streamers import validate_account
from .twitcasting_preroll import PrerollOnly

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
        return self._outer.is_set() or self._local.is_set()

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


def same_tiktok_live(stream_id, room_id, observed_stream_id, observed_room_id) -> bool:
    if room_id and observed_room_id and room_id != observed_room_id:
        return False
    if stream_id and observed_stream_id:
        return stream_id == observed_stream_id
    return bool(room_id and room_id == observed_room_id)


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
    if platform != "tiktok":
        if not known_external or not observed.external_id:
            return True
        return known_external == observed.external_id
    if not known_external and not known_room:
        return True
    known_stream, known_room_id = tiktok_identity(known_external, known_room)
    if not known_stream and not known_room_id:
        return True
    return same_tiktok_live(known_stream, known_room_id, observed.stream_id, observed.room_id)


def find_broadcast(connection, broadcast: Broadcast):
    query = sa.select(broadcasts).where(
        broadcasts.c.platform == broadcast.platform, broadcasts.c.account == broadcast.account,
    )
    if broadcast.platform != "tiktok":
        return connection.execute(query.where(broadcasts.c.external_id == broadcast.external_id)).first()
    keys = {broadcast.external_id, f"stream:{broadcast.external_id}", f"room:{broadcast.external_id}"}
    related = broadcasts.c.external_id.in_(keys)
    if broadcast.room_id:
        related = sa.or_(related, broadcasts.c.room_id == broadcast.room_id)
    rows = connection.execute(query.where(related)).all()
    matches = []
    for row in rows:
        known = stored_broadcast(row._mapping)
        if same_tiktok_live(known.stream_id, known.room_id, broadcast.stream_id, broadcast.room_id):
            matches.append(row)
    if len(matches) > 1 or (rows and not matches):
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


def save_comments(engine, session_id: str, events: list[Comment], *, batch_size: int = 100) -> int:
    if not events:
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
    for start in range(0, len(events), step):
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
            result = connection.execute(statement, rows)
            inserted = max(0, result.rowcount)
            duplicates = max(0, len(rows) - inserted)
            latest = max(event.received_at for event in chunk).isoformat()
            connection.execute(
                sessions.update().where(sessions.c.id == session_id).values(
                    comment_received=sessions.c.comment_received + len(rows),
                    comment_saved=sessions.c.comment_saved + inserted,
                    comment_duplicates=sessions.c.comment_duplicates + duplicates,
                    comment_last_received_at=latest,
                )
            )
        total_inserted += inserted
    return total_inserted


def _finish_open_session(connection, row, *, reason: str, unconfirmed: bool) -> None:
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
    if not (getattr(row, "comment_saved", 0) or 0):
        values["comment_state"] = "failed"
    connection.execute(sessions.update().where(
        sessions.c.id == row.id, sessions.c.ended_at.is_(None),
    ).values(**values))
    connection.execute(segments.update().where(
        segments.c.session_id == row.id, segments.c.state.in_(("pending", "publishing")),
    ).values(state="held", wall_ended_at=now_iso))


def run_capture(
    engine, settings: dict, root: Path, broadcast: Broadcast, url: str, quality: str,
    duration: float, collect_comments, stop: threading.Event, *,
    identifier: str | None = None, mode: str = "instant",
    recheck_live=None, on_converged=None, on_broadcast_ready=None, on_session_id=None,
    session_id_box: list | None = None,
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
    folder.mkdir(parents=True, exist_ok=True)
    resuming = False

    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        broadcast_row = ensure_broadcast(connection, broadcast)
        broadcast_id = broadcast_row.id
        if mode == "auto":
            blocked, reason = is_auto_recording_blocked(engine, broadcast_id, connection=connection)
            if broadcast_row.auto_suppressed_at is not None or blocked:
                raise ValueError(f"自動録画は保留中です（{reason or 'manual_stop'}）")
        original_id = identifier
        open_rows = connection.execute(
            sa.select(sessions.c.id, sessions.c.mode, sessions.c.broadcast_id, sessions.c.comment_saved)
            .select_from(sessions.join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
            .where(
                sessions.c.ended_at.is_(None),
                broadcasts.c.platform == broadcast.platform,
                broadcasts.c.account == broadcast.account,
            )
        ).all()
        same = next((row for row in open_rows if row.broadcast_id == broadcast_id and row.mode == mode), None)
        for row in open_rows:
            if same is not None and row.id == same.id:
                continue
            _finish_open_session(connection, row, reason="ended_unconfirmed", unconfirmed=True)
        if same is not None:
            identifier = same.id
            resuming = True
            connection.execute(sessions.update().where(sessions.c.id == identifier).values(
                recording_state="active", comment_state="active", end_reason=None,
            ))
        else:
            occupied = connection.execute(sa.select(sessions.c.id).where(sessions.c.id == identifier)).first()
            if occupied is not None:
                raise ValueError("中断中の別配信が残っているため、このセッションでは再開できません")
            connection.execute(sessions.insert().values(
                id=identifier, broadcast_id=broadcast_id, started_at=started.isoformat(),
                recording_state="active", comment_state="active", mode=mode,
            ))
    if identifier != original_id:
        if session_id_box is not None:
            session_id_box[0] = identifier
        if on_session_id is not None:
            on_session_id(identifier)
        with engine.connect() as connection:
            stored_start = connection.scalar(sa.select(sessions.c.started_at).where(sessions.c.id == identifier))
        if stored_start:
            try:
                started = datetime.fromisoformat(stored_start)
            except ValueError:
                started = datetime.now(UTC)
        local = started.astimezone(ZoneInfo(settings["web"]["display_timezone"]))
        folder = checked_local_path(root / streamer_dir / local.strftime("%Y-%m-%d"))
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
    loop_end = "completed"
    rec_budget_key = budget_owner_key(mode, broadcast_id, identifier, "recording")
    max_reconnects = settings["recording"]["reconnect_max_attempts"]
    retry_policy = settings["recording"]["streamlink"]
    delay = retry_policy["retry_initial_delay_seconds"]

    def _recording_loop() -> tuple[Path | None, int, int, str]:
        nonlocal reconnects, delay, last_attempt_detail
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
        if prior_valid:
            with engine.connect() as connection:
                previous_valid_end = connection.scalar(sa.select(sa.func.max(segments.c.wall_ended_at)).where(
                    segments.c.session_id == identifier, segments.c.state == "valid",
                ))
        loop_end = "completed"
        while not stop.is_set() and time.monotonic() < deadline:
            allowed, attempt_id, denied = reserve_attempt(
                engine, owner_key=rec_budget_key, job_kind="recording", max_attempts=max_reconnects,
            )
            if not allowed:
                if denied == "backoff_waiting":
                    info = get_budget(engine, rec_budget_key)
                    remain = 0.0
                    if info and info.get("next_allowed_at"):
                        remain = (datetime.fromisoformat(info["next_allowed_at"]) - datetime.now(UTC)).total_seconds()
                    if stop.wait(max(0.0, remain) + 0.05) or time.monotonic() >= deadline:
                        loop_end = "stopped" if stop.is_set() else "deadline"
                        break
                    continue
                record_gap(engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                           reason=f"retry_denied:{denied}", started_at=datetime.now(UTC).isoformat())
                loop_end = "recording_failed"
                break
            folder.mkdir(parents=True, exist_ok=True)
            seg_id = f"{identifier}_{attempt_id}"
            raw = folder / f".{seg_id}.recording.part"
            candidate = folder / f".{seg_id}.remux.part"
            filename = media_filename(broadcast.platform, account, local.strftime("%Y%m%d_%H%M%S"), broadcast.title, segment_no=seg_no)
            wall_start = datetime.now(UTC).isoformat()
            with engine.begin() as connection:
                connection.execute(segments.insert().values(
                    id=seg_id, session_id=identifier, state="pending", temporary_path=str(raw),
                    segment_no=seg_no, attempt_id=attempt_id, wall_started_at=wall_start,
                ))
            diag: dict = {}
            try:
                first, last_write = record(
                    engine, settings, url, quality, raw, deadline, stop,
                    broadcast.external_id if broadcast.platform == "twitcasting" else None,
                    platform=broadcast.platform, diagnostics_out=diag,
                ) or (None, None)
            except ValueError as exc:
                wall_end = datetime.now(UTC).isoformat()
                record_gap(engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                           reason=f"capacity_exceeded:{exc}", started_at=wall_start, ended_at=wall_end)
                if raw.is_file() and raw.stat().st_size > 0:
                    with engine.begin() as connection:
                        connection.execute(segments.update().where(segments.c.id == seg_id).values(
                            state="held", wall_ended_at=wall_end,
                        ))
                else:
                    with engine.begin() as connection:
                        connection.execute(segments.delete().where(segments.c.id == seg_id))
                    raw.unlink(missing_ok=True)
                loop_end = "recording_failed"
                break
            wall_end = datetime.now(UTC).isoformat()
            if first is not None and raw.is_file() and raw.stat().st_size > 0:
                try:
                    limit = float(settings["recording"]["ffmpeg"]["finalize_timeout_seconds"])
                    shut = getattr(stop, "shutdown_deadline", None)
                    if stop.is_set() and isinstance(shut, int | float):
                        limit = min(limit, max(0.05, float(shut) - time.monotonic()))
                    final_path = finalize_segment_media(
                        engine, settings, seg_id, folder, raw, candidate, filename, first, last_write, tools,
                        broadcast.platform, wall_end, timeout=limit,
                    )
                    if previous_valid_end:
                        record_gap(
                            engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                            reason="recording_reconnect", started_at=previous_valid_end, ended_at=wall_start,
                        )
                    previous_valid_end = wall_end
                    valid_count += 1
                    seg_no += 1
                    delay = retry_policy["retry_initial_delay_seconds"]
                except PrerollOnly:
                    with engine.begin() as connection:
                        connection.execute(segments.delete().where(segments.c.id == seg_id))
                    raw.unlink(missing_ok=True)
                    candidate.unlink(missing_ok=True)
                    record_gap(
                        engine, session_id=identifier, job_kind="recording",
                        gap_kind="tail_candidate" if valid_count else "confirmed",
                        reason="preroll_only", started_at=wall_start, ended_at=wall_end,
                    )
                except Exception as exc:
                    record_gap(engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                               reason=f"finalize_failed:{exc}", started_at=wall_start, ended_at=wall_end)
                    with engine.begin() as connection:
                        connection.execute(segments.update().where(segments.c.id == seg_id).values(
                            state="held", wall_ended_at=wall_end,
                        ))
                    seg_no += 1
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
                # 空試行はセグメント連番を消費せず、欠損・試行履歴として記録する（要求§6.5）
                with engine.begin() as connection:
                    connection.execute(segments.delete().where(segments.c.id == seg_id))
                raw.unlink(missing_ok=True)
                gap_reason = "empty_recording_attempt"
                if diag:
                    summary = redact_diagnostic(str(diag.get("stderr") or ""))
                    details = [str(diag["timed_out"])] if diag.get("timed_out") else []
                    if diag.get("return_code") is not None:
                        details.append(f"rc={diag['return_code']}")
                    if diag.get("bytes_written") is not None:
                        details.append(f"bytes={diag['bytes_written']}")
                    gap_reason = ":".join(filter(None, (gap_reason, *details, summary)))
                    last_attempt_detail = (summary or ":".join(details))[:160]
                record_gap(engine, session_id=identifier, job_kind="recording",
                           gap_kind="tail_candidate" if valid_count > 0 else "confirmed",
                           reason=gap_reason[:200], started_at=wall_start, ended_at=wall_end)
            if stop.is_set():
                loop_end = "stopped"
                break
            if time.monotonic() >= deadline:
                loop_end = "deadline"
                break
            if recheck_live is None:
                loop_end = "completed"
                break
            remaining_budget = get_budget(engine, rec_budget_key)
            if remaining_budget is None or remaining_budget["consumed"] >= remaining_budget["max_attempts"]:
                loop_end = "recording_failed"
                break
            record_backoff(engine, owner_key=rec_budget_key, delay_seconds=delay)
            if stop.wait(min(delay + 0.05, max(0.0, deadline - time.monotonic()))) or time.monotonic() >= deadline:
                loop_end = "stopped" if stop.is_set() else "deadline"
                break
            # 同一LIVEを確認できるまで新しい接続を予約しない。UNKNOWNは同じ試行の確認を待つ。
            while True:
                try:
                    decision = recheck_live()
                except Exception:
                    decision = None
                if decision is True:
                    break
                if decision is False:
                    loop_end = "broadcast_check_ended"
                    break
                hold = min(max(delay, 0.05), max(0.0, deadline - time.monotonic()))
                if stop.wait(hold) or time.monotonic() >= deadline:
                    loop_end = "stopped" if stop.is_set() else "deadline"
                    break
            if loop_end != "completed":
                break
            reconnects += 1
            delay = min(retry_policy["retry_max_delay_seconds"], delay * 2)
        else:
            loop_end = "stopped" if stop.is_set() else "deadline"
        return final_path, valid_count, reconnects, loop_end

    comment_local_stop = threading.Event()
    comment_stop = _LinkedStop(stop, comment_local_stop)
    late_wait = float(settings["comments"]["collection"]["late_receive_wait_seconds"])
    batch_size = int(settings["comments"]["collection"]["queue_batch_size"])

    def collect():
        def save(events):
            count = save_comments(engine, identifier, events, batch_size=batch_size)
            if events:
                stop.comment_progress = "active"
            return count

        try:
            result = collect_comments(save, deadline, comment_stop)
        except Exception:
            stop.comment_progress = "failed"
            raise
        stop.comment_progress = result
        return result

    try:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="capture") as pool:
            recording_future = pool.submit(_recording_loop)
            collection_future = pool.submit(collect)
            loop_end = "completed"
            try:
                last_result, valid_segments, reconnects, loop_end = recording_future.result()
            finally:
                stop.recording_complete = True
                if not collection_future.done():
                    reason = getattr(stop, "end_reason", None)
                    # 録画だけの失敗では、配信終了・利用者停止・期限までコメントを続ける。
                    if (
                        loop_end == "recording_failed"
                        and not stop.is_set()
                        and reason not in {"broadcast_ended", "manual_stop", "shutdown", "restricted"}
                        and time.monotonic() < deadline
                    ):
                        while not collection_future.done() and not stop.is_set() and time.monotonic() < deadline:
                            time.sleep(0.05)
                    # 映像が無い失敗では遅延待ちでエラー返却を止めない。配信終了時だけ、停止済みでも遅着を待つ。
                    elif valid_segments > 0 and late_wait > 0 and (reason == "broadcast_ended" or not stop.is_set()):
                        wait_end = time.monotonic() + late_wait
                        while not collection_future.done() and time.monotonic() < wait_end:
                            if reason != "broadcast_ended" and stop.is_set():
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
                raise ValueError(f"書込済み映像データがありません（{last_attempt_detail}）")
            raise ValueError("書込済み映像データがありません")
        # 収集収束後に確定セグメントのコメントSRTを生成する（要求§7.8）
        generate_session_comment_srts(engine, settings, identifier, comment_state)
        return identifier, last_result
    finally:
        now_iso = datetime.now(UTC).isoformat()
        reason = getattr(stop, "end_reason", None)
        # 再確認が終了または別配信と判定し、制限や手動停止でなければ配信終了として残す。
        if loop_end == "broadcast_check_ended" and reason not in {
            "restricted", "manual_stop", "shutdown", "config_disabled", "ended_unconfirmed",
        }:
            if not reason:
                stop.end_reason = "broadcast_ended"
            reason = "broadcast_ended"
        with engine.begin() as connection:
            rec_state = "valid" if valid_segments > 0 else "held"
            connection.execute(sessions.update().where(sessions.c.id == identifier).values(
                ended_at=now_iso, converged_at=now_iso, recording_state=rec_state,
                comment_state=comment_state, recording_reconnects=reconnects,
            ))
            if reason == "broadcast_ended":
                mark_platform_ended(connection, broadcast_id, now_iso)
            if reason != "manual_stop":
                suppress_broadcast_auto(engine, broadcast_id, "converged", connection=connection)
        if valid_segments > 0 and on_converged is not None:
            on_converged(identifier)


def finalize_segment_media(
    engine, settings, seg_id, folder, raw, candidate, filename, first, last_write, tools, platform, wall_end: str,
    timeout: float | None = None,
) -> Path:
    policy = settings["recording"]["ffmpeg"]
    check_capacity(engine, settings, folder, raw.stat().st_size, remux=True)
    raw_identity = file_identity(raw)
    budget = policy["finalize_timeout_seconds"] if timeout is None else timeout
    deadline = time.monotonic() + max(0.05, float(budget))
    trim = 0.0
    if platform == "twitcasting":
        from .twitcasting_preroll import analyse_head

        trim = analyse_head(tools, raw, deadline)
    try:
        duration_ms = tools.remux(raw, candidate, max(0.001, deadline - time.monotonic()), policy["log_level"], trim=trim)
        publish_from = candidate
    except Exception as exc:
        candidate.unlink(missing_ok=True)
        if trim > 0:
            raise ValueError("確認済みプリロールを除去できなかったため正式公開しません") from exc
        codec, _, duration_ms = tools.probe(raw, max(0.001, deadline - time.monotonic()))
        if not codec or not duration_ms:
            raise
        publish_from = raw
        raw_identity = file_identity(raw)
        filename = filename[:-4] + ".ts" if filename.endswith(".mp4") else filename + ".ts"
    identity = file_identity(publish_from)
    destination = folder / filename
    if destination.exists():
        destination = folder / re.sub(r"(_s\d{3}\.mp4)$", rf"_{seg_id[:12]}\1", filename)
    first_media = datetime.fromtimestamp(first + trim, UTC)
    last_write_at = datetime.fromtimestamp(last_write, UTC).isoformat() if last_write else None
    delta_ms = media_write_delta_ms(first_media.isoformat(), last_write_at, duration_ms)
    logger.info(
        "segment timeline seg_id=%s duration_ms=%s write_delta_ms=%s detail=%s",
        seg_id, duration_ms, delta_ms if delta_ms is not None else "unknown", format_write_delta(delta_ms) or "unknown",
    )
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == seg_id).values(
            state="publishing", candidate_path=str(publish_from), path=str(destination), volume_id=str(identity[0]),
            file_id=str(identity[1]), started_at=first_media.isoformat(), duration_ms=duration_ms,
            last_write_at=last_write_at,
            sync_method="first_write_plus_preroll_trim" if trim else "first_write_observed",
            size_bytes=publish_from.stat().st_size, wall_ended_at=wall_end,
        ))
    publish_media(publish_from, destination, identity)
    raw_retained = False
    if publish_from != raw:
        try:
            remove_owned(raw, raw_identity)
        except (OSError, ValueError):
            raw_retained = True
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == seg_id).values(
            state="valid", srt_state="pending", speech_state="pending", ass_state="pending",
            raw_retained=raw_retained,
        ))
    return destination


def generate_session_comment_srts(engine, settings, session_id: str, comment_state: str) -> None:
    """収束済みセッションの全確定セグメントについてコメントSRTを生成する。"""
    display_ms = round(settings["subtitles"]["comments"]["comment_srt_duration_seconds"] * 1000)
    with engine.connect() as connection:
        segs = connection.execute(
            sa.select(segments).where(segments.c.session_id == session_id, segments.c.state == "valid")
            .order_by(segments.c.segment_no.asc())
        ).all()
        rows = connection.execute(
            sa.select(comments).where(comments.c.session_id == session_id).order_by(comments.c.id.asc())
        ).all()
    clocks: list[SegmentClock] = []
    usable = []
    for seg in segs:
        now_iso = datetime.now(UTC).isoformat()
        if not seg.started_at or not seg.duration_ms or not seg.path:
            with engine.begin() as connection:
                connection.execute(segments.update().where(segments.c.id == seg.id).values(
                    srt_state="held", srt_error="同期基準が不足しています", srt_updated_at=now_iso,
                ))
            continue
        clocks.append(SegmentClock(
            seg.id, seg.segment_no, datetime.fromisoformat(seg.started_at), seg.duration_ms, seg.sync_offset_ms or 0,
        ))
        usable.append(seg)
    assignment = assign_comments(rows, clocks)
    logger.info(
        "comment srt session=%s excluded=%s received_fallback=%s",
        session_id, assignment.excluded,
        {key: value for key, value in assignment.received_fallback.items() if value},
    )
    for seg in usable:
        now_iso = datetime.now(UTC).isoformat()
        subtitle = render_assigned(assignment.cues.get(seg.id, []), seg.duration_ms, display_ms)
        subtitle_result: dict = {
            "srt_state": "none" if comment_state == "complete" else "held",
            "srt_error": None if comment_state == "complete" else f"コメント収集状態: {comment_state}",
            "srt_updated_at": now_iso,
        }
        if subtitle:
            try:
                destination = Path(seg.path)
                expected = (int(seg.volume_id), int(seg.file_id))
                if file_identity(destination) != expected:
                    raise ValueError("動画の所有を確認できません")
                subtitle_path = destination.with_name(destination.stem + "_comment.srt")
                write_new(subtitle_path, subtitle)
                volume, file_id = file_identity(subtitle_path)
                subtitle_result = {
                    "srt_state": "valid", "srt_path": str(subtitle_path),
                    "srt_volume_id": str(volume), "srt_file_id": str(file_id),
                    "srt_error": None, "srt_updated_at": now_iso,
                }
            except (OSError, ValueError) as exc:
                subtitle_result = {"srt_state": "held", "srt_error": str(exc)[:200], "srt_updated_at": now_iso}
        with engine.begin() as connection:
            connection.execute(segments.update().where(segments.c.id == seg.id).values(**subtitle_result))


def record(
    engine, settings, url, quality, raw, deadline, stop, movie_id, *,
    platform: str | None = None, diagnostics_out: dict | None = None,
):
    check_capacity(engine, settings, raw.parent, 0)
    if stop.is_set() or time.monotonic() >= deadline:
        return None
    return capture_stream(
        url, quality, raw, settings["recording"]["streamlink"], deadline, stop, movie_id,
        lambda size: check_capacity(engine, settings, raw.parent, size), platform=platform,
        diagnostics_out=diagnostics_out,
    )


def check_capacity(engine, settings, directory, incoming: int, *, remux=False):
    policy = settings["storage"]
    minimum = math.ceil(policy["min_free_gib"] * 1024**3)
    if shutil.disk_usage(directory).free < minimum + (incoming if remux else 0):
        raise ValueError("録画先の空き容量が不足しています")
    maximum = math.floor(policy["max_recording_gib"] * 1024**3)
    if not policy["max_recording_gib"]:
        return
    with engine.connect() as connection:
        used = connection.scalar(sa.select(sa.func.coalesce(sa.func.sum(segments.c.size_bytes), 0)).where(segments.c.state == "valid")) or 0
        subtitle_paths = connection.execute(
            sa.select(segments.c.srt_path, segments.c.speech_path, segments.c.ass_path).where(segments.c.state == "valid")
        ).all()
    for row in subtitle_paths:
        for raw_path in row:
            if not raw_path:
                continue
            try:
                used += Path(raw_path).stat().st_size
            except OSError:
                continue
    if used + incoming > maximum:
        raise ValueError("管理対象の録画容量上限を超えています")
