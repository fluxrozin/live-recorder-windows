import hashlib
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

from .comment_srt import render_srt
from .database import app_state, broadcasts, comments, segments, sessions
from .files import checked_local_path, file_identity, remove_owned, require_ntfs, write_new
from .logs import redact_diagnostic
from .media import MediaTools, capture_stream, media_filename, publish_media
from .retry_budget import (
    budget_owner_key,
    get_budget,
    is_auto_recording_blocked,
    record_backoff,
    record_gap,
    reserve_attempt,
)
from .streamers import validate_account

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
    return Broadcast(platform, row["account"], external_id, row["title"], room_id, id_kind=kind)


def same_tiktok_live(stream_id, room_id, observed_stream_id, observed_room_id) -> bool:
    if room_id and observed_room_id and room_id != observed_room_id:
        return False
    if stream_id and observed_stream_id:
        return stream_id == observed_stream_id
    return bool(room_id and room_id == observed_room_id)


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
                "stream_offset_ms": event.stream_offset_ms, "recording_offset_ms": event.recording_offset_ms,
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


def run_capture(
    engine, settings: dict, root: Path, broadcast: Broadcast, url: str, quality: str,
    duration: float, collect_comments, stop: threading.Event, *,
    identifier: str | None = None, mode: str = "instant",
    recheck_live=None, on_converged=None, on_broadcast_ready=None,
) -> tuple[str, Path | None]:
    """Run bounded recording (with finite reconnect/segments) and independent comment collection."""
    deadline = time.monotonic() + duration
    if (broadcast.platform == "fixture" and broadcast.account != "loopback"
            or broadcast.platform != "fixture" and validate_account(broadcast.platform, broadcast.account) != broadcast.account):
        raise ValueError("不正な配信者識別子です")
    root = checked_local_path(root)
    require_ntfs(root)
    if not root.is_dir() or not settings["paths"]["existing_roots_confirmed"] or duration <= 0:
        raise ValueError("録画ルートの保護条件が未確認です")
    tools = MediaTools.resolve(settings["paths"]["ffmpeg_bin"])
    started = datetime.now(UTC)
    naming_dt = started
    if mode == "auto" and broadcast.platform_started_at:
        try:
            naming_dt = datetime.fromisoformat(broadcast.platform_started_at)
        except ValueError:
            naming_dt = started
    local = naming_dt.astimezone(ZoneInfo(settings["web"]["display_timezone"]))
    account = broadcast.account.lower().replace(":", "_")
    streamer_dir = safe_streamer_dir(engine, broadcast.account)
    folder = checked_local_path(root / streamer_dir / local.strftime("%Y-%m-%d"))
    folder.mkdir(parents=True, exist_ok=True)
    identifier = identifier or uuid4().hex

    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        broadcast_row = ensure_broadcast(connection, broadcast)
        broadcast_id = broadcast_row.id
        if mode == "auto":
            blocked, reason = is_auto_recording_blocked(engine, broadcast_id, connection=connection)
            if broadcast_row.auto_suppressed_at is not None or blocked:
                raise ValueError(f"自動録画は保留中です（{reason or 'manual_stop'}）")
        if connection.scalar(sa.select(sessions.c.id).where(
            sessions.c.broadcast_id == broadcast_id, sessions.c.ended_at.is_(None),
        )):
            raise ValueError("対象配信の取得がすでに存在します")
        connection.execute(sessions.insert().values(
            id=identifier, broadcast_id=broadcast_id, started_at=started.isoformat(),
            recording_state="active", comment_state="active", mode=mode,
        ))
    if on_broadcast_ready is not None:
        on_broadcast_ready(int(broadcast_id))

    last_result: Path | None = None
    valid_segments = 0
    comment_state = "failed"
    last_attempt_detail = ""
    rec_budget_key = budget_owner_key(mode, broadcast_id, identifier, "recording")
    max_reconnects = settings["recording"]["reconnect_max_attempts"]
    retry_policy = settings["recording"]["streamlink"]
    delay = retry_policy["retry_initial_delay_seconds"]
    reconnects = 0

    def _recording_loop() -> tuple[Path | None, int, int]:
        nonlocal reconnects, delay, last_attempt_detail
        seg_no = 1
        final_path = None
        valid_count = 0
        while not stop.is_set() and time.monotonic() < deadline:
            allowed, attempt_id, denied = reserve_attempt(
                engine, owner_key=rec_budget_key, job_kind="recording", max_attempts=max_reconnects,
            )
            if not allowed:
                record_gap(engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                           reason=f"retry_denied:{denied}", started_at=datetime.now(UTC).isoformat())
                break
            seg_id = identifier if seg_no == 1 else f"{identifier}_s{seg_no:03d}_{uuid4().hex[:6]}"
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
                first = record(engine, settings, url, quality, raw, deadline, stop,
                               broadcast.external_id if broadcast.platform == "twitcasting" else None,
                               platform=broadcast.platform, diagnostics_out=diag)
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
                break
            wall_end = datetime.now(UTC).isoformat()
            if first is not None and raw.is_file() and raw.stat().st_size > 0:
                try:
                    final_path = finalize_segment_media(
                        engine, settings, seg_id, folder, raw, candidate, filename, first, tools,
                        broadcast.platform, wall_end,
                    )
                    valid_count += 1
                    seg_no += 1
                    delay = retry_policy["retry_initial_delay_seconds"]
                except Exception as exc:
                    record_gap(engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                               reason=f"finalize_failed:{exc}", started_at=wall_start, ended_at=wall_end)
                    with engine.begin() as connection:
                        connection.execute(segments.update().where(segments.c.id == seg_id).values(
                            state="held", wall_ended_at=wall_end,
                        ))
            elif raw.is_file() and raw.stat().st_size > 0:
                # A child can leave media without a trusted start timestamp.
                with engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        state="held", wall_ended_at=wall_end,
                    ))
                record_gap(engine, session_id=identifier, job_kind="recording", gap_kind="confirmed",
                           reason="written_media_start_unconfirmed", started_at=wall_start, ended_at=wall_end)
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
            if stop.is_set() or time.monotonic() >= deadline or recheck_live is None:
                break
            remaining_budget = get_budget(engine, rec_budget_key)
            if remaining_budget is None or remaining_budget["consumed"] >= remaining_budget["max_attempts"]:
                break
            record_backoff(engine, owner_key=rec_budget_key, delay_seconds=delay)
            if stop.wait(min(delay, max(0.0, deadline - time.monotonic()))) or time.monotonic() >= deadline:
                break
            # 待機中に配信が切り替わることがある。新しい試行の直前に同一LIVEを確認する。
            if not recheck_live():
                break
            reconnects += 1
            delay = min(retry_policy["retry_max_delay_seconds"], delay * 2)
        return final_path, valid_count, reconnects

    comment_local_stop = threading.Event()
    comment_stop = _LinkedStop(stop, comment_local_stop)
    late_wait = float(settings["comments"]["collection"]["late_receive_wait_seconds"])
    batch_size = int(settings["comments"]["collection"]["queue_batch_size"])
    try:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="capture") as pool:
            recording_future = pool.submit(_recording_loop)
            collection_future = pool.submit(
                collect_comments,
                lambda events: save_comments(engine, identifier, events, batch_size=batch_size),
                deadline,
                comment_stop,
            )
            try:
                last_result, valid_segments, reconnects = recording_future.result()
            finally:
                if not collection_future.done():
                    if not stop.is_set() and late_wait > 0 and valid_segments > 0:
                        wait_end = min(deadline, time.monotonic() + late_wait)
                        while not collection_future.done() and not stop.is_set() and time.monotonic() < wait_end:
                            stop.wait(min(0.05, max(0.0, wait_end - time.monotonic())))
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
        with engine.begin() as connection:
            rec_state = "valid" if valid_segments > 0 else "held"
            connection.execute(sessions.update().where(sessions.c.id == identifier).values(
                ended_at=now_iso, converged_at=now_iso, recording_state=rec_state,
                comment_state=comment_state, recording_reconnects=reconnects,
            ))
        if valid_segments > 0 and on_converged is not None:
            on_converged(identifier)


def finalize_segment_media(
    engine, settings, seg_id, folder, raw, candidate, filename, first, tools, platform, wall_end: str,
) -> Path:
    policy = settings["recording"]["ffmpeg"]
    check_capacity(engine, settings, folder, raw.stat().st_size, remux=True)
    raw_identity = file_identity(raw)
    deadline = time.monotonic() + policy["finalize_timeout_seconds"]
    trim = 0.0
    if platform == "twitcasting":
        from .twitcasting_preroll import analyse_head

        trim = analyse_head(tools, raw, deadline)
    duration_ms = tools.remux(raw, candidate, max(0.001, deadline - time.monotonic()), policy["log_level"], trim=trim)
    identity = file_identity(candidate)
    destination = folder / filename
    if destination.exists():
        destination = folder / re.sub(r"(_s\d{3}\.mp4)$", rf"_{seg_id[:12]}\1", filename)
    first_media = datetime.fromtimestamp(first + trim, UTC)
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == seg_id).values(
            state="publishing", candidate_path=str(candidate), path=str(destination), volume_id=str(identity[0]),
            file_id=str(identity[1]), started_at=first_media.isoformat(), duration_ms=duration_ms,
            sync_method="first_write_plus_preroll_trim" if trim else "first_write_observed",
            size_bytes=candidate.stat().st_size, wall_ended_at=wall_end,
        ))
    publish_media(candidate, destination, identity)
    try:
        remove_owned(raw, raw_identity)
    except (OSError, ValueError):
        raw_retained = True
    else:
        raw_retained = False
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
    for seg in segs:
        now_iso = datetime.now(UTC).isoformat()
        if not seg.started_at or not seg.duration_ms or not seg.path:
            with engine.begin() as connection:
                connection.execute(segments.update().where(segments.c.id == seg.id).values(
                    srt_state="held", srt_error="同期基準が不足しています", srt_updated_at=now_iso,
                ))
            continue
        first_media = datetime.fromisoformat(seg.started_at)
        subtitle = render_srt(rows, first_media, seg.duration_ms, display_ms, sync_offset_ms=seg.sync_offset_ms or 0)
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
        used = connection.scalar(sa.select(sa.func.coalesce(sa.func.sum(segments.c.size_bytes), 0)).where(segments.c.state == "valid"))
    if used + incoming > maximum:
        raise ValueError("管理対象の録画容量上限を超えています")
