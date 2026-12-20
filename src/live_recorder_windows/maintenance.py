"""M6 保全・保守・診断の共通Python処理（アーカイブ削除・ストレージ照合・バックアップ・停止中復元・診断JSON）。"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import tomllib
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa

from .capture import ensure_broadcast, stored_broadcast
from .comment_srt import assign_comments, render_assigned, segment_clock_from_row
from .database import (
    EXTERNAL_ORIGIN,
    KNOWN_PRIOR_REVISIONS,
    SCHEMA_REVISION,
    STORAGE_REFERENCE,
    app_state,
    broadcasts,
    collection_gaps,
    comments,
    open_database,
    retry_budgets,
    segments,
    sessions,
    speaker_profile_samples,
    speaker_profiles,
    streamers,
    verify_existing_schema,
)
from .files import (
    busy_media_sessions,
    checked_local_path,
    file_failure_reason,
    file_identity,
    open_owned_for_update,
    overlaps,
    pin_media_input,
    publish_new,
    read_owned_for_check,
    remove_owned,
    session_work_lock,
    volume_mounted,
    write_new,
)
from .media import MediaTools
from .media_ops import PREFIX as REPLACEMENT_PREFIX
from .media_ops import legacy_ass_files, reconcile_subtitle_replacements, subtitle_hold_message
from .reasons import LOG_HINT, media_tools_reason
from .retry_budget import budget_owner_key
from .runtime import MAINT_REQUEST, RESTORE_MARKER, Target, exclusive, json_bytes, read_json, status

logger = logging.getLogger("live_recorder_windows")

PRESERVATION_DB = "preservation.sqlite3"


def compute_code_revision() -> str:
    """実行中ソース内容から決定的なコード識別子を算出する（診断契約：設計§17.3）。"""
    pkg = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(pkg.glob("*.py")):
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


# ------------------------------------------------------------ 共有保全ストア（復元対象外）
def _preservation_path(control_dir: Path) -> Path:
    return checked_local_path(control_dir / PRESERVATION_DB)


def _ensure_deleted_archive_table(db) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS deleted_archives("
        "session_id TEXT PRIMARY KEY, platform TEXT NOT NULL, account TEXT NOT NULL, "
        "deleted_at TEXT NOT NULL, reason TEXT NOT NULL)"
    )
    columns = {row[1] for row in db.execute("PRAGMA table_info(deleted_archives)")}
    if "external_id" not in columns:
        db.execute("ALTER TABLE deleted_archives ADD COLUMN external_id TEXT")
    if "phase" not in columns:
        db.execute("ALTER TABLE deleted_archives ADD COLUMN phase TEXT NOT NULL DEFAULT 'completed'")
    if "db_identity" not in columns:
        db.execute("ALTER TABLE deleted_archives ADD COLUMN db_identity TEXT")
    if "legacy_source" not in columns:
        db.execute("ALTER TABLE deleted_archives ADD COLUMN legacy_source TEXT")


def record_deleted_archive(
    control_dir: Path, session_id: str, platform: str, account: str, reason: str = "user_delete",
    *, external_id: str | None = None, phase: str = "completed", db_identity: tuple[int, int] | None = None,
) -> None:
    path = _preservation_path(control_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        _ensure_deleted_archive_table(db)
        db.execute(
            "INSERT INTO deleted_archives(session_id, platform, account, external_id, deleted_at, reason, phase, db_identity) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET external_id=excluded.external_id, phase=excluded.phase, "
            "deleted_at=excluded.deleted_at, reason=excluded.reason, db_identity=excluded.db_identity, legacy_source=NULL",
            (session_id, platform, account, external_id, datetime.now(UTC).isoformat(), reason, phase,
             f"{db_identity[0]}:{db_identity[1]}" if db_identity else None),
        )


def list_deleted_archive_ids(control_dir: Path, *, phase: str = "completed") -> set[str]:
    path = _preservation_path(control_dir)
    if not path.is_file():
        return set()
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(deleted_archives)")}
        if not columns:
            return set()
        if "phase" in columns:
            return {row[0] for row in db.execute("SELECT session_id FROM deleted_archives WHERE phase = ?", (phase,))}
        return {row[0] for row in db.execute("SELECT session_id FROM deleted_archives")} if phase == "completed" else set()


def archive_delete_phase(control_dir: Path, session_id: str) -> str | None:
    path = _preservation_path(control_dir)
    if not path.is_file():
        return None
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(deleted_archives)")}
        if not columns:
            return None
        phase = "phase" if "phase" in columns else "'completed'"
        row = db.execute(f"SELECT {phase} FROM deleted_archives WHERE session_id = ?", (session_id,)).fetchone()
        return row[0] if row else None


def _ensure_deleted_voice_table(db) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS deleted_voice_data("
        "kind TEXT NOT NULL, id TEXT NOT NULL, deleted_at TEXT NOT NULL, PRIMARY KEY (kind, id))"
    )


def record_deleted_voice(control_dir: Path, kind: str, ids: list[str]) -> None:
    """削除した配信者プロファイル・声のサンプルのIDだけを残し、DBの復元で戻らないようにする。"""
    if kind not in ("profile", "sample"):
        raise ValueError("unknown voice data kind")
    path = _preservation_path(control_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC).isoformat()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        _ensure_deleted_voice_table(db)
        db.executemany(
            "INSERT OR IGNORE INTO deleted_voice_data(kind, id, deleted_at) VALUES (?, ?, ?)",
            [(kind, item, now) for item in ids],
        )


def list_deleted_voice(control_dir: Path, kind: str) -> set[str]:
    path = _preservation_path(control_dir)
    if not path.is_file():
        return set()
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'deleted_voice_data'").fetchone():
            return set()
        return {row[0] for row in db.execute("SELECT id FROM deleted_voice_data WHERE kind = ?", (kind,))}


def purge_deleted_voice(connection, control_dir: Path) -> int:
    """復元したDBから、削除済みの配信者プロファイルと声のサンプルを除く。"""
    connection.exec_driver_sql("PRAGMA secure_delete=ON")
    purged = 0
    samples = list_deleted_voice(control_dir, "sample")
    if samples:
        purged += connection.execute(
            speaker_profile_samples.delete().where(speaker_profile_samples.c.id.in_(samples))
        ).rowcount
    profiles = list_deleted_voice(control_dir, "profile")
    if profiles:
        connection.execute(
            streamers.update().where(streamers.c.speaker_profile_id.in_(profiles)).values(speaker_profile_id=None)
        )
        # 削除の記録より後に登録されたサンプルも、配信者の記録で除く
        purged += connection.execute(
            speaker_profile_samples.delete().where(speaker_profile_samples.c.profile_id.in_(profiles))
        ).rowcount
        purged += connection.execute(speaker_profiles.delete().where(speaker_profiles.c.id.in_(profiles))).rowcount
    return purged


def is_retention_expansion(
    old_enabled: bool, old_days: int, new_enabled: bool, new_days: int,
    *, old_min: float | None = None, new_min: float | None = None,
) -> bool:
    """自動削除の有効化、保持日数の短縮、最低空き容量の引き上げ（削除範囲拡大）かを判定する。"""
    if new_enabled and not old_enabled:
        return True
    days_expand = False
    if new_enabled and new_days > 0:
        days_expand = (not old_enabled or old_days <= 0) or new_days < old_days
    capacity_expand = False
    if new_enabled and old_min is not None and new_min is not None and (new_min > old_min or (not old_enabled and new_min > 0)):
        capacity_expand = True
    return days_expand or capacity_expand


RETENTION_KEYS = frozenset({
    "storage.auto_delete_enabled", "storage.archive_retention_days", "storage.min_free_gib",
})


def save_operating_config(target: Target, content: bytes, settings: dict, *, retention_changed: bool) -> None:
    from .recovery import save_last_good

    checked_local_path(target.control).mkdir(parents=True, exist_ok=True)
    if retention_changed:
        with closing(sqlite3.connect(_preservation_path(target.control))) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("CREATE TABLE IF NOT EXISTS retention_update (id INTEGER PRIMARY KEY CHECK (id = 1))")
            db.execute("INSERT OR IGNORE INTO retention_update VALUES (1)")
    previous_port = None
    if target.config.is_file():
        try:
            previous_port = tomllib.loads(target.config.read_bytes().decode("utf-8"))["server"]["web_port"]
        except (OSError, UnicodeError, tomllib.TOMLDecodeError, KeyError, TypeError):
            previous_port = None
    handle, tmp_name = tempfile.mkstemp(dir=target.config.parent, prefix=".config-pending-")
    temporary = Path(tmp_name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target.config)
        new_port = settings.get("server", {}).get("web_port")
        if previous_port is None or previous_port == new_port:
            save_last_good(target, content)
        if retention_changed:
            storage = settings["storage"]
            record_retention_approval(
                target.control, storage["auto_delete_enabled"], storage["archive_retention_days"],
                min_gib=float(storage["min_free_gib"]),
            )
    finally:
        temporary.unlink(missing_ok=True)


def record_retention_approval(
    control_dir: Path, enabled: bool, days: int, *, max_gib: float | None = None, min_gib: float | None = None,
) -> None:
    path = _preservation_path(control_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute(
            "CREATE TABLE IF NOT EXISTS retention_approval("
            "id INTEGER PRIMARY KEY CHECK (id = 1), enabled INTEGER NOT NULL, days INTEGER NOT NULL, updated_at TEXT NOT NULL)"
        )
        columns = {row[1] for row in db.execute("PRAGMA table_info(retention_approval)")}
        if "max_gib" not in columns:
            db.execute("ALTER TABLE retention_approval ADD COLUMN max_gib REAL")
        if "min_gib" not in columns:
            db.execute("ALTER TABLE retention_approval ADD COLUMN min_gib REAL")
        db.execute(
            "INSERT INTO retention_approval(id, enabled, days, updated_at, max_gib, min_gib) VALUES (1, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled, days=excluded.days, updated_at=excluded.updated_at, "
            "max_gib=excluded.max_gib, min_gib=excluded.min_gib",
            (1 if enabled else 0, int(days), datetime.now(UTC).isoformat(), max_gib, min_gib),
        )
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='retention_update'").fetchone():
            db.execute("DELETE FROM retention_update WHERE id=1")


def check_retention_approval(control_dir: Path, settings: dict) -> tuple[bool, str]:
    """直接TOML編集による無承認の削除範囲拡大を検出し、未承認なら自動削除を保留する。"""
    enabled = bool(settings["storage"]["auto_delete_enabled"])
    days = int(settings["storage"]["archive_retention_days"])
    new_min = float(settings["storage"]["min_free_gib"])
    if not enabled:
        return True, ""
    path = _preservation_path(control_dir)
    if not path.is_file():
        return False, "自動削除の承認記録がないため保留しています（設定画面で明示確認してください）"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        pending_table = db.execute("SELECT 1 FROM sqlite_master WHERE name='retention_update'").fetchone()
        if pending_table and db.execute("SELECT 1 FROM retention_update WHERE id=1").fetchone():
            return False, "自動削除条件の保存が中断されました。設定画面で条件を確認してください"
        has = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='retention_approval'").fetchall()
        if not has:
            return False, "自動削除の承認記録がないため保留しています（設定画面で明示確認してください）"
        columns = {row[1] for row in db.execute("PRAGMA table_info(retention_approval)")}
        row = db.execute("SELECT * FROM retention_approval WHERE id = 1").fetchone()
        names = [item[1] for item in db.execute("PRAGMA table_info(retention_approval)")] if row else []
    if row is None:
        return False, "自動削除の承認記録がないため保留しています"
    stored = dict(zip(names, row, strict=True))
    old_min = stored.get("min_gib") if "min_gib" in columns else None
    if is_retention_expansion(
        bool(stored["enabled"]), int(stored["days"]), enabled, days,
        old_min=old_min if old_min is not None else 0, new_min=new_min,
    ):
        return False, "直接編集により削除範囲が前回承認より拡大されたため自動削除を保留しています"
    return True, ""


def run_retention_sweep(engine, control_dir: Path, settings: dict, *, active_session_ids: set[str], now: datetime | None = None) -> dict:
    """期限超過、または最低空き容量を下回った確定アーカイブを安全条件確認の上で削除する。"""
    if not settings["storage"]["auto_delete_enabled"]:
        return {"state": "disabled", "deleted": 0, "deferred": 0}
    if (control_dir / RESTORE_MARKER).exists() or (control_dir / "restore.json").exists():
        return {"state": "held", "reason": "restore_pending", "deleted": 0, "deferred": 0}
    approved, reason = check_retention_approval(control_dir, settings)
    if not approved:
        return {"state": "held", "reason": reason, "deleted": 0, "deferred": 0}
    days = int(settings["storage"]["archive_retention_days"])
    deleted = deferred = 0
    # 外部動画（利用者のHDD上の動画）は保持期間・容量の自動削除の対象にしない。
    eligible = sa.and_(sessions.c.ended_at.is_not(None), sessions.c.origin != EXTERNAL_ORIGIN)
    try:
        _capacity_pressure(engine, settings)
    except (OSError, ValueError):
        return {"state": "held", "reason": "disk_usage_unavailable", "deleted": 0, "deferred": 0}
    if days > 0:
        cutoff = ((now or datetime.now(UTC)) - timedelta(days=days)).isoformat()
        with engine.connect() as conn:
            candidates = conn.scalars(sa.select(sessions.c.id).where(eligible, sessions.c.ended_at <= cutoff)).all()
        for sid in candidates:
            if sid in active_session_ids:
                deferred += 1
                continue
            try:
                delete_archive(engine, control_dir, sid, active_session_ids=active_session_ids)
                deleted += 1
            except (RuntimeError, LookupError, ValueError, OSError):
                deferred += 1
    try:
        if _capacity_pressure(engine, settings)[0]:
            with engine.connect() as conn:
                oldest = conn.scalars(
                    sa.select(sessions.c.id).where(eligible).order_by(sessions.c.ended_at.asc())
                ).all()
            for sid in oldest:
                pressure, volume_id = _capacity_pressure(engine, settings)
                if not pressure:
                    break
                if sid in active_session_ids or _comment_only_session(engine, sid):
                    deferred += 1
                    continue
                if pressure == "free" and not _archive_has_video_on_volume(engine, sid, volume_id):
                    continue
                try:
                    delete_archive(
                        engine, control_dir, sid, active_session_ids=active_session_ids,
                        capacity_volume_id=volume_id if pressure == "free" else None,
                    )
                    deleted += 1
                except (RuntimeError, LookupError, ValueError, OSError):
                    deferred += 1
    except (OSError, ValueError):
        return {"state": "held", "reason": "disk_usage_unavailable", "deleted": deleted, "deferred": deferred}
    try:
        remaining, _ = _capacity_pressure(engine, settings)
    except (OSError, ValueError):
        return {"state": "held", "reason": "disk_usage_unavailable", "deleted": deleted, "deferred": deferred}
    if remaining:
        return {"state": "held", "reason": "capacity_not_released", "deleted": deleted, "deferred": deferred}
    if days <= 0 and not settings["storage"]["min_free_gib"]:
        return {"state": "unlimited", "deleted": 0, "deferred": deferred}
    return {"state": "completed", "deleted": deleted, "deferred": deferred}


def _comment_only_session(engine, session_id: str) -> bool:
    with engine.connect() as conn:
        video = conn.scalar(
            sa.select(sa.func.coalesce(sa.func.sum(segments.c.size_bytes), 0)).where(
                segments.c.session_id == session_id, segments.c.state == "valid",
            )
        )
    return not video


def _archive_has_video_on_volume(engine, session_id: str, volume_id: int | None) -> bool:
    with engine.connect() as conn:
        parts = conn.execute(sa.select(segments.c.path, segments.c.file_id).where(
            segments.c.session_id == session_id, segments.c.state == "valid",
            segments.c.volume_id == str(volume_id), segments.c.size_bytes > 0,
        )).all()
    for path, file_id in parts:
        if not path or not file_id:
            continue
        try:
            if file_identity(Path(path)) == (volume_id, int(file_id)):
                return True
        except (OSError, ValueError):
            continue
    return False


def _capacity_pressure(engine, settings: dict) -> tuple[str | None, int | None]:
    del engine
    minimum = math.ceil(float(settings["storage"]["min_free_gib"]) * 1024**3)
    if minimum <= 0:
        return None, None
    from .configuration import configured_path

    root = checked_local_path(configured_path(settings["paths"]["recording_root"]))
    free = shutil.disk_usage(root).free
    if free < minimum:
        return "free", root.stat().st_dev
    return None, None


# ------------------------------------------------------------ アーカイブ全体削除（設計§18.1）
def _archive_delete_block_reason(control_dir: Path, active: bool, ended_at: str | None, parts: list) -> str | None:
    if (control_dir / RESTORE_MARKER).exists() or (control_dir / "restore.json").exists():
        return "未完了の復元処理があるため削除できません"
    if active:
        return "稼働中の録画セッションは削除できません"
    if ended_at is None:
        return "取得が確定終了していないセッションは削除できません"
    busy_states = {"pending", "running", "publishing"}
    if any(part.get(column) in busy_states for part in parts for column in ("state", "srt_state", "ass_state")):
        return "字幕生成または確定処理が進行中のため削除できません"
    if any(part.get("speech_state") in {"running", "publishing"} for part in parts):
        return "字幕生成または確定処理が進行中のため削除できません"
    return None


def _check_archive_media(part: dict) -> str:
    if not part["path"]:
        return "none"
    try:
        path = checked_local_path(Path(part["path"]))
        if not volume_mounted(path):
            return "unknown"
        identity = file_identity(path)
        if not part.get("volume_id") or not part.get("file_id"):
            return "unknown"
        return "verified" if identity == (int(part["volume_id"]), int(part["file_id"])) else "unknown"
    except FileNotFoundError:
        return "absent"
    except (OSError, ValueError):
        return "unknown"


def archive_delete_status(control_dir: Path, detail: dict) -> dict:
    session_id = detail["id"]
    parts = detail["segments"]
    try:
        phase = archive_delete_phase(control_dir, session_id)
    except (OSError, sqlite3.Error, ValueError):
        return {"state": "unknown", "allowed": False, "reason": "アーカイブの削除記録を確認できません"}
    lock = session_work_lock(session_id)
    if not lock.acquire(blocking=False):
        if phase == "started":
            return {"state": "running", "allowed": False, "reason": "アーカイブの削除結果を確認しています"}
        return {"state": "blocked", "allowed": False, "reason": "対象セッションの処理中は削除できません"}
    try:
        if phase == "completed":
            return {"state": "deleted", "allowed": False, "reason": "アーカイブは削除済みです"}
        reason = _archive_delete_block_reason(control_dir, detail["active"], detail["ended_at"], parts)
        if phase == "started":
            for part in parts:
                part["deletion_media"] = _check_archive_media(part)
            return {
                "state": "incomplete", "allowed": reason is None,
                "reason": reason or "前回の削除は完了を確認できませんでした。残っている管理ファイルを確認して再試行できます。",
            }
        return {"state": "blocked" if reason else "available", "allowed": reason is None, "reason": reason}
    finally:
        lock.release()


_DATE_DIR_NAME = re.compile(r"\d{4}-\d{2}-\d{2}\Z")


def _is_drive_root(path: Path) -> bool:
    return path.parent == path


def _rmdir_if_empty(path: Path) -> bool:
    """エントリが無いディレクトリだけを外す。ドライブルート、リンク、使用中は残す。"""
    if _is_drive_root(path):
        return False
    try:
        checked = checked_local_path(path)
    except (OSError, ValueError):
        return False
    if not checked.is_dir() or _is_drive_root(checked):
        return False
    try:
        checked.rmdir()
    except OSError:
        return False
    return True


def _remove_empty_archive_dirs(removed_files: list[Path]) -> int:
    """今回消したファイルの空の日付フォルダと、その結果空になった配信者フォルダだけを外す。

    録画ルートは配信者フォルダの親であり、削除対象にしない。親がドライブルートの
    フォルダも残す。録画ルートを配信者フォルダと誤認して消さないためである。
    """
    removed = 0
    seen: set[str] = set()
    for file_path in removed_files:
        date_dir = file_path.parent
        marker = str(date_dir).casefold()
        if marker in seen or _DATE_DIR_NAME.fullmatch(date_dir.name) is None:
            continue
        seen.add(marker)
        if _rmdir_if_empty(date_dir):
            removed += 1
        if date_dir.exists():
            continue
        streamer_dir = date_dir.parent
        if _is_drive_root(streamer_dir) or _is_drive_root(streamer_dir.parent):
            continue
        if _rmdir_if_empty(streamer_dir):
            removed += 1
    return removed


_ARCHIVE_MEDIA = (
    ("path", "volume_id", "file_id"),
    ("srt_path", "srt_volume_id", "srt_file_id"),
    ("speech_path", "speech_volume_id", "speech_file_id"),
    ("ass_path", "ass_volume_id", "ass_file_id"),
)


def delete_archive(
    engine, control_dir: Path, session_id: str, *, active_session_ids: set[str], capacity_volume_id: int | None = None,
) -> dict:
    """確定終了済みアーカイブの管理ファイルを所有・世代照合して全削除し、確認後にDBを削除・最小記録を保持する。"""
    if (control_dir / RESTORE_MARKER).exists() or (control_dir / "restore.json").exists():
        raise RuntimeError("未完了の復元処理があるため削除できません")
    if session_id in active_session_ids:
        raise RuntimeError("稼働中の録画セッションは削除できません")
    with session_work_lock(session_id):
        if not reconcile_subtitle_replacements(engine, session_id):
            raise RuntimeError(subtitle_hold_message(
                engine, session_id, "字幕置換の状態を照合できないため削除を保留しています",
            ))
        with engine.connect() as conn:
            sess = conn.execute(sa.select(sessions).where(sessions.c.id == session_id)).first()
            if sess is None:
                raise LookupError("対象のセッションが見つかりません")
            if sess.origin == EXTERNAL_ORIGIN:
                raise RuntimeError("外部動画は録画の削除では消せません（登録解除または管理コピーの削除を使います）")
            segs = conn.execute(sa.select(segments).where(segments.c.session_id == session_id)).all()
            reason = _archive_delete_block_reason(control_dir, session_id in active_session_ids, sess.ended_at, [seg._mapping for seg in segs])
            if reason:
                raise RuntimeError(reason)
            b_row = conn.execute(
                sa.text("SELECT platform, account, external_id FROM broadcasts WHERE id = :bid"),
                {"bid": sess.broadcast_id},
            ).first()
            platform = b_row.platform if b_row else "unknown"
            account = b_row.account if b_row else "unknown"
            external_id = b_row.external_id if b_row else None

        targets: list[tuple[Path, tuple[int, int]]] = []
        for seg in segs:
            for path_col, vol_col, fid_col in _ARCHIVE_MEDIA:
                raw_path = getattr(seg, path_col, None)
                if not raw_path:
                    continue
                p = checked_local_path(Path(raw_path))
                if not volume_mounted(p):
                    raise RuntimeError("保存先ボリュームが未マウントのため削除できません")
                vol, fid = getattr(seg, vol_col, None), getattr(seg, fid_col, None)
                try:
                    actual_id = file_identity(p)
                except FileNotFoundError:
                    continue
                if not vol or not fid or actual_id != (int(vol), int(fid)):
                    raise ValueError(f"管理ファイルの所有世代を確認できないため削除を拒否しました: {p.name}")
                targets.append((p, actual_id))
            for temp_col in ("temporary_path", "candidate_path"):
                raw_temp = getattr(seg, temp_col, None)
                if not raw_temp:
                    continue
                temp = checked_local_path(Path(raw_temp))
                if not volume_mounted(temp):
                    raise RuntimeError("保存先ボリュームが未マウントのため削除できません")
                try:
                    temp.lstat()
                except FileNotFoundError:
                    continue
                if temp_col == "temporary_path" and seg.raw_volume_id and seg.raw_file_id:
                    expected = int(seg.raw_volume_id), int(seg.raw_file_id)
                    if file_identity(temp) == expected and temp.name == f".{seg.id}.recording.part":
                        targets.append((temp, expected))
                        continue
                raise ValueError(f"一時ファイルの所有世代を確認できないため削除を保留しました: {temp.name}")

        if capacity_volume_id is not None:
            if not any(identity[0] == capacity_volume_id for _, identity in targets):
                raise ValueError("空き容量の不足しているボリュームに削除可能な管理媒体がありません")
            targets.sort(key=lambda item: item[1][0] != capacity_volume_id)

        record_deleted_archive(
            control_dir, session_id, platform, account, external_id=external_id, phase="started",
            db_identity=file_identity(Path(engine.url.database)),
        )
        removed_files = 0
        removed_paths: list[Path] = []
        for p, expected_id in targets:
            remove_owned(p, expected_id)
            removed_paths.append(p)
            removed_files += 1
        removed_directories = _remove_empty_archive_dirs(removed_paths)

        with engine.begin() as conn:
            conn.execute(collection_gaps.delete().where(collection_gaps.c.session_id == session_id))
            conn.execute(comments.delete().where(comments.c.session_id == session_id))
            conn.execute(segments.delete().where(segments.c.session_id == session_id))
            conn.execute(sessions.delete().where(sessions.c.id == session_id))
        record_deleted_archive(
            control_dir, session_id, platform, account, external_id=external_id, phase="completed",
        )
        return {
            "session_id": session_id,
            "deleted": True,
            "removed_files": removed_files,
            "removed_directories": removed_directories,
        }


# ------------------------------------------------------------ 非同期読取専用ストレージ照合（設計§15.6）
@dataclass(frozen=True)
class _StorageFile:
    session_id: str
    path: Path
    volume: str | None
    file_id: str | None
    size: int | None = None
    duration_ms: int | None = None
    export_state: str | None = None
    source: tuple = ()


def _storage_snapshot(engine):
    """ファイル単位の世代と予約を取得。発話本文やASSのスナップショットは全件ロードしない。"""
    c = segments.c
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        rows = conn.execute(sa.select(
            c.id, c.session_id, c.state, c.temporary_path, c.candidate_path,
            c.path, c.volume_id, c.file_id, c.size_bytes, c.duration_ms,
            c.srt_path, c.srt_volume_id, c.srt_file_id, c.srt_state, c.sync_offset_ms, c.timeline_shift_enabled,
            c.speech_path, c.speech_volume_id, c.speech_file_id, c.speech_export_state, c.transcript_generation,
            c.ass_path, c.ass_volume_id, c.ass_file_id,
        ).where(
            # 原本を参照する外部動画は録画先の外にあるため、保存先の照合対象にしない。
            c.session_id.not_in(sa.select(sessions.c.id).where(sessions.c.storage_mode == STORAGE_REFERENCE)),
        ).order_by(c.session_id, c.segment_no)).all()
        operations = conn.execute(sa.select(app_state).where(
            app_state.c.key.startswith(REPLACEMENT_PREFIX, autoescape=True),
        )).all()
    items = {}
    reserved = set()
    changing = set()
    owners = {}
    for row in rows:
        reserved.update(Path(p) for p in (row.temporary_path, row.candidate_path) if p)
        if row.state == "pending":
            items[row.id, "video"] = _StorageFile(row.session_id, Path(row.temporary_path), None, None)
            changing.add((row.id, "video"))
        if row.state not in ("valid", "publishing"):
            continue
        owners[row.id] = row.session_id
        if row.path:
            items[row.id, "video"] = _StorageFile(
                row.session_id, Path(row.path), row.volume_id, row.file_id, row.size_bytes,
            )
            if row.state == "publishing":
                changing.add((row.id, "video"))
        if row.srt_path:
            items[row.id, "comment_srt"] = _StorageFile(
                row.session_id, Path(row.srt_path), row.srt_volume_id, row.srt_file_id,
                duration_ms=row.duration_ms, export_state=row.srt_state,
                source=(row.sync_offset_ms, row.timeline_shift_enabled),
            )
        if row.speech_path:
            items[row.id, "speech_srt"] = _StorageFile(
                row.session_id, Path(row.speech_path), row.speech_volume_id, row.speech_file_id,
                duration_ms=row.duration_ms, export_state=row.speech_export_state, source=(row.transcript_generation,),
            )
        if row.ass_path:
            items[row.id, "ass"] = _StorageFile(row.session_id, Path(row.ass_path), row.ass_volume_id, row.ass_file_id)
    for seg_id, path, identity in legacy_ass_files(engine):
        if seg_id in owners:
            items[seg_id, "legacy_ass"] = _StorageFile(owners[seg_id], path, str(identity[0]), str(identity[1]))
    for op in operations:
        seg_id, kind = op.key.removeprefix(REPLACEMENT_PREFIX).rsplit(":", 1)
        if seg_id not in owners:
            continue
        entry = json.loads(op.value)
        key = seg_id, {"srt": "comment_srt", "speech": "speech_srt", "ass": "ass"}[kind]
        changing.add(key)
        reserved.update(Path(entry[name]) for name in ("temporary", "parked", "target") if name in entry)
        items.setdefault(key, _StorageFile(owners[seg_id], Path(entry["target"]), None, None))
    busy = busy_media_sessions()
    changing.update(key for key, item in items.items() if item.session_id in busy)
    return items, reserved, changing


def _storage_comments(engine, session_id):
    c = segments.c
    with engine.connect() as conn:
        peers = conn.execute(sa.select(
            c.id, c.segment_no, c.duration_ms, c.started_at, c.sync_offset_ms, c.timeline_shifts_json, c.timeline_shift_enabled,
        ).where(c.session_id == session_id, c.state == "valid", c.path.is_not(None))).all()
        rows = conn.execute(sa.select(comments).where(comments.c.session_id == session_id).order_by(comments.c.id)).all()
    clocks = [clock for peer in peers if (clock := segment_clock_from_row(peer)) is not None]
    return assign_comments(rows, clocks).cues


def _check_srt_contents(engine, key, item, identity, session_comments, display_ms):
    # subtitles は削除台帳を参照するため、公開時と同じ描画関数を実行時に取り込む。
    from .subtitles import SRT_TIME_RE, _parse_tc, render_speech_srt

    seg_id, kind = key
    if kind == "speech_srt":
        with engine.connect() as conn:
            payload = conn.scalar(sa.select(segments.c.transcript_json).where(segments.c.id == seg_id))
        if not payload:
            return "source_unknown"
        expected = render_speech_srt(json.loads(payload), item.duration_ms)
    else:
        cues = session_comments(item.session_id).get(seg_id)
        if cues is None:
            return "source_unknown"
        expected = render_assigned(cues, item.duration_ms, display_ms)
    # BOM と CRLF を許容し、想定サイズを大幅に超える外部編集ファイルを読み込まない。
    data = read_owned_for_check(item.path, identity, len(expected) + expected.count(b"\n") + 4)
    actual = data.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")
    if kind == "comment_srt" and actual != expected and expected:
        # 出力後に表示秒数が変わっても、先頭cueの長さで全件を再現できれば正常。
        head = actual.split(b"\n", 2)
        match = SRT_TIME_RE.fullmatch(head[1].decode("ascii", "replace")) if len(head) > 1 else None
        if match:
            duration = _parse_tc(*match.groups()[4:]) - _parse_tc(*match.groups()[:4])
            if 0 < duration <= 60_000:
                expected = render_assigned(cues, item.duration_ms, max(100, duration))
    return None if expected and actual == expected else "content_mismatch"


class StorageReconciler:
    def __init__(self, engine, settings: dict, recording_root: Path, instance_id: str, recorder, events):
        self.engine = engine
        self.settings = settings
        self.recording_root = checked_local_path(recording_root)
        self.instance_id = instance_id
        self.recorder = recorder
        self.events = events
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._running = False
        self._latest: dict | None = None

    def latest(self) -> dict | None:
        with self._lock:
            return dict(self._latest) if self._latest else None

    def cancel(self, run_id: str | None = None) -> dict:
        with self._lock:
            current = self._latest
            if not self._running or current is None or (run_id is not None and current["run_id"] != run_id):
                return {"cancelling": False, "result": dict(current) if current else None}
            self._cancel.set()
            return {"cancelling": True, "result": dict(current)}

    def start(self) -> dict:
        with self._lock:
            if self._running and self._latest:
                return dict(self._latest)
            self._running = True
            self._cancel.clear()
            run_id = uuid4().hex
            self._latest = {
                "run_id": run_id,
                "instance_id": self.instance_id,
                "state": "running",
                "started_at": datetime.now(UTC).isoformat(),
                "finished_at": None,
                "checked": 0,
                "target_count": None,
                "ok": 0,
                "anomaly_total": 0,
                "unconfirmed": 0,
                "unconfirmed_counts": {},
                "anomalies": [],
                "issue_counts": {},
                "truncated": False,
            }
        threading.Thread(target=self._run, args=(run_id,), name="storage-reconcile", daemon=True).start()
        self.events.notify("system")
        return self.latest()

    def _run(self, run_id: str) -> None:
        recording_root = self.recording_root
        policy = self.settings["storage"]["reconciliation"]
        batch_size = int(policy["batch_size"])
        timeout = float(policy["timeout_seconds"])
        display_limit = int(policy["display_limit"])
        deadline = time.monotonic() + timeout
        checked = ok = anomaly_total = unconfirmed = 0
        anomalies: list[dict] = []
        issue_counts: dict[str, int] = {}
        unconfirmed_counts: dict[str, int] = {}
        final_state = "completed"
        target_count = None

        def add_anomaly(issue, kind, path, segment_id=None):
            nonlocal anomaly_total
            anomaly_total += 1
            issue_counts[issue] = issue_counts.get(issue, 0) + 1
            if len(anomalies) < display_limit:
                filename = str(path.relative_to(recording_root)) if path.is_relative_to(recording_root) else path.name
                anomalies.append({"segment_id": segment_id, "kind": kind, "file": filename, "issue": issue})

        def stop():
            nonlocal final_state
            if self._cancel.is_set():
                final_state = "cancelled"
            elif time.monotonic() >= deadline:
                final_state = "partial"
            return final_state != "completed"

        @lru_cache(maxsize=1)
        def session_comments(session_id):
            return _storage_comments(self.engine, session_id)

        def inspect(key, item):
            try:
                p = checked_local_path(item.path)
                if not p.is_relative_to(recording_root):
                    return "outside_root"
                if not volume_mounted(p):
                    return "offline"
                try:
                    before = p.stat()
                except FileNotFoundError:
                    return "missing" if volume_mounted(p) else "offline"
                if not item.volume or not item.file_id:
                    return "unknown"
                identity = int(item.volume), int(item.file_id)
                observed = file_identity(p)
                if observed != (before.st_dev, before.st_ino):
                    return "changed"
                if observed != identity:
                    return "identity_mismatch"
                if item.size is not None and before.st_size != item.size:
                    return "size_mismatch"
                issue = None
                if key[1] in ("speech_srt", "comment_srt") and item.export_state == "valid":
                    if not item.duration_ms:
                        return "source_unknown"
                    display_ms = round(self.settings["subtitles"]["comments"]["comment_srt_duration_seconds"] * 1000)
                    issue = _check_srt_contents(self.engine, key, item, identity, session_comments, display_ms)
                after = p.stat()
                if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                    return "changed"
                return issue
            except (OSError, ValueError, KeyError, TypeError):
                return "unknown"

        try:
            initial, reserved, changing = _storage_snapshot(self.engine)
            target_count = len(initial)
            known = {item.path for item in initial.values()}
            results = {}
            for key, item in initial.items():
                if stop():
                    break
                results[key] = "changed" if key in changing else inspect(key, item)
                checked += 1
                if checked % batch_size == 0:
                    with self._lock:
                        if self._latest and self._latest["run_id"] == run_id:
                            self._latest.update(checked=checked, target_count=target_count)
                    self.events.notify("system")
                    time.sleep(0.05 if self.recorder.active else 0.005)

            # 未登録候補の確定は走査後。字幕の置換台帳や録画の公開予約も突き合わせる。
            candidates = {}
            scanned = 0
            def scan_error(_err):
                nonlocal final_state
                final_state = "partial"

            if not stop() and volume_mounted(recording_root) and checked_local_path(recording_root).is_dir():
                for folder, dirs, names in os.walk(recording_root, onerror=scan_error):
                    if stop():
                        break
                    parent = Path(folder)
                    dirs[:] = [d for d in dirs if not (parent / d).is_junction() and not (parent / d).is_symlink()]
                    scanned += len(dirs)
                    for name in names:
                        if stop():
                            break
                        scanned += 1
                        if scanned > 2000:
                            final_state = "partial"
                            break
                        path = parent / name
                        if path in known or path in reserved or path.is_symlink():
                            continue
                        if ".part" in name:
                            candidates[path] = "orphan_temp"
                        elif path.suffix.lower() in {".mp4", ".ts", ".flv", ".srt", ".ass"}:
                            candidates[path] = "unregistered"
                    if scanned > 2000:
                        final_state = "partial"
                        break

            # 消えた一時ファイルや参照できないパスを未登録と断定しない。
            stable = {}
            for path, issue in candidates.items():
                if self._cancel.is_set() or time.monotonic() >= deadline:
                    stop()
                    break
                try:
                    if volume_mounted(path) and checked_local_path(path).is_file():
                        stable[path] = issue
                except (OSError, ValueError):
                    final_state = "partial"

            # 全件のI/O後に世代を再読込。途中で正常に完了した公開も、次回の照合まで未確認。
            latest, active_temps, in_progress = _storage_snapshot(self.engine)
            mounted = volume_mounted(recording_root)
            known.update(item.path for item in latest.values())
            writing = {latest[key].path.parent for key in in_progress}
            target_count = len(initial.keys() | latest.keys())
            if final_state == "completed":
                for key in latest.keys() - initial.keys():
                    results[key] = "changed"
            checked = len(results)
            for key, issue in results.items():
                item = initial.get(key) or latest[key]
                if key in in_progress or initial.get(key) != latest.get(key):
                    issue = "changed"
                elif not mounted and item.path.is_relative_to(recording_root):
                    issue = "offline"
                if issue is None:
                    ok += 1
                elif issue in ("changed", "offline", "unknown", "source_unknown"):
                    unconfirmed += 1
                    unconfirmed_counts[issue] = unconfirmed_counts.get(issue, 0) + 1
                else:
                    kind = "ass" if key[1] == "legacy_ass" else key[1]
                    add_anomaly(issue, kind, item.path, key[0])
            for path, issue in stable.items():
                if not mounted or path in known or path in active_temps:
                    continue
                # 一時ファイル作成から置換台帳登録までの間も、書込み中の字幕を残骸扱いしない。
                if issue == "orphan_temp" and path.parent in writing and path.name.startswith("."):
                    continue
                add_anomaly(issue, "disk", path)
        except Exception:
            final_state = "failed"
        finally:
            with self._lock:
                self._running = False
                if self._latest and self._latest["run_id"] == run_id:
                    self._latest.update({
                        "state": final_state,
                        "finished_at": datetime.now(UTC).isoformat(),
                        "checked": checked,
                        "target_count": target_count,
                        "ok": ok,
                        "anomaly_total": anomaly_total,
                        "unconfirmed": unconfirmed,
                        "unconfirmed_counts": unconfirmed_counts,
                        "anomalies": anomalies,
                        "issue_counts": issue_counts,
                        "truncated": anomaly_total > display_limit,
                    })
            self.events.notify("system")


# ------------------------------------------------------------ SQLite Online Backup・停止中DB復元
_BACKUP_WARNING = "バックアップには過去のコメント本文や投稿者情報が含まれます。保管場所を管理し、不要時は安全に削除してください。"


def _copy_snapshot(source: Path, staging: Path, *, standalone: bool = False) -> None:
    uri = f"{source.as_uri()}?mode=ro" + ("&immutable=1" if standalone else "")
    with closing(sqlite3.connect(uri, uri=True)) as src, closing(sqlite3.connect(staging)) as dst:
        # 未公開の専用出力。コピー中断時のジャーナルに本文を残さない。
        dst.execute("PRAGMA journal_mode=MEMORY")
        src.backup(dst)


def backup_database(db_path: Path, destination: Path, *, standalone: bool = False) -> dict:
    """SQLite Online Backup API で一貫したスナップショットを非上書き保存する。"""
    source = checked_local_path(db_path)
    dest = checked_local_path(destination)
    if not source.is_file():
        raise FileNotFoundError("業務DBが見つかりません")
    if dest.exists():
        raise FileExistsError("指定したバックアップ先はすでに存在します。別名を指定してください")
    dest.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".backup-", suffix=".sqlite3")
    os.close(handle)
    tmp_path = checked_local_path(Path(tmp_name))
    try:
        _copy_snapshot(source, tmp_path, standalone=standalone)
        identity = file_identity(tmp_path)
        publish_new(tmp_path, dest, expected_id=identity)
        return {
            "path": str(dest),
            "identity": identity,
            "size_bytes": dest.stat().st_size,
            "created_at": datetime.now(UTC).isoformat(),
            "warning": _BACKUP_WARNING,
        }
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def inspect_restore_candidate(candidate_path: Path) -> dict:
    """復元候補DBを読取専用で検査する（PRAGMA integrity_check・Alembic版・件数）。"""
    path = checked_local_path(candidate_path)
    if not path.is_file():
        raise FileNotFoundError("復元候補ファイルが見つかりません")
    identity = file_identity(path)
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        integrity = [r[0] for r in db.execute("PRAGMA integrity_check").fetchall()]
        if integrity != ["ok"]:
            raise ValueError(f"候補DBの整合性検査に失敗しました: {integrity[:3]}")
        versions = [r[0] for r in db.execute("SELECT version_num FROM alembic_version").fetchall()]
        if versions != [SCHEMA_REVISION]:
            raise ValueError(f"候補DBのAlembic版が一致しません（検出: {versions} / 期待: {SCHEMA_REVISION}）")
        session_count = db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        streamer_count = db.execute("SELECT COUNT(*) FROM streamers WHERE registered = 1 AND archived_at IS NULL").fetchone()[0]
    return {
        "candidate_path": str(path),
        "volume_id": str(identity[0]),
        "file_id": str(identity[1]),
        "size_bytes": path.stat().st_size,
        "schema_revision": SCHEMA_REVISION,
        "sessions": session_count,
        "streamers": streamer_count,
        "valid": True,
    }


def stage_restore_request(target: Target, *, instance_id: str, config_revision: str, candidate_path: Path) -> dict:
    """Web確認済みの復元要求を所有者限定control領域へ保存する（Qt/CLI保守入口が実行）。"""
    info = inspect_restore_candidate(candidate_path)
    req_path = target.control / MAINT_REQUEST
    req_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "restore",
        "project_root": str(target.root),
        "instance_id": instance_id,
        "config_revision": config_revision,
        "candidate_path": info["candidate_path"],
        "volume_id": info["volume_id"],
        "file_id": info["file_id"],
        "staged_at": datetime.now(UTC).isoformat(),
    }
    if req_path.exists():
        req_path.unlink()
    write_new(req_path, json_bytes(payload))
    return payload


def read_maintenance_request(target: Target) -> dict | None:
    req_path = target.control / MAINT_REQUEST
    if not req_path.is_file():
        return None
    try:
        payload = read_json(req_path)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("project_root") != str(target.root) or payload.get("kind") not in {"restore", "restart"}:
        return None
    return payload


def _preserve_capture_guards(connection, live_broadcasts, live_budgets) -> tuple[int, int]:
    """Carry stop suppression and budgets over by broadcast identity, never by another DB's row number."""
    auto_owners = {}
    for budget in live_budgets:
        mode, owner, kind = budget["owner_key"].split(":")
        if mode == "auto":
            if kind != budget["job_kind"] or not owner.isdecimal() or int(owner) not in live_broadcasts:
                raise ValueError("自動取得予算の対象配信を確認できません")
            auto_owners[budget["owner_key"]] = int(owner)

    protected = set(auto_owners.values())
    protected.update(row["id"] for row in live_broadcasts.values() if row["auto_suppressed_at"] is not None)
    mapped = {}
    matched_ids = set()
    preserved_suppressions = preserved_budgets = 0
    for old_id in sorted(protected):
        source = live_broadcasts[old_id]
        match = ensure_broadcast(connection, stored_broadcast(source))
        if match.id in matched_ids:
            raise ValueError("複数の保全対象が同じ配信に対応しています")
        matched_ids.add(match.id)
        mapped[old_id] = match.id
        if source["auto_suppressed_at"] is not None and match.auto_suppressed_at is None:
            connection.execute(broadcasts.update().where(broadcasts.c.id == match.id).values(
                auto_suppressed_at=source["auto_suppressed_at"], auto_suppressed_reason=source["auto_suppressed_reason"],
            ))
            preserved_suppressions += 1

    for budget in live_budgets:
        owner = budget["owner_key"]
        if owner in auto_owners:
            owner = budget_owner_key("auto", mapped[auto_owners[owner]], "", budget["job_kind"])
        existing = connection.execute(sa.select(retry_budgets).where(retry_budgets.c.owner_key == owner)).first()
        if existing is None:
            connection.execute(retry_budgets.insert().values({**budget, "owner_key": owner}))
            preserved_budgets += 1
            continue
        deadlines = [value for value in (existing.next_allowed_at, budget["next_allowed_at"]) if value is not None]
        update = {
            "initial_used": bool(existing.initial_used or budget["initial_used"]),
            "consumed": max(existing.consumed, budget["consumed"]),
            "max_attempts": min(existing.max_attempts, budget["max_attempts"]),
            "suppression_reason": existing.suppression_reason or budget["suppression_reason"],
            "next_allowed_at": max(deadlines, key=datetime.fromisoformat) if deadlines else None,
        }
        if any(getattr(existing, key) != value for key, value in update.items()):
            update["updated_at"] = max(existing.updated_at, budget["updated_at"], key=datetime.fromisoformat)
            connection.execute(retry_budgets.update().where(retry_budgets.c.owner_key == owner).values(**update))
            preserved_budgets += 1
    return preserved_suppressions, preserved_budgets


def _session_rows_absent(db: sqlite3.Connection, sid: str) -> bool:
    return db.execute(
        "SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM sessions WHERE id=?1) "
        "AND NOT EXISTS (SELECT 1 FROM segments WHERE session_id=?1) "
        "AND NOT EXISTS (SELECT 1 FROM comments WHERE session_id=?1) "
        "AND NOT EXISTS (SELECT 1 FROM collection_gaps WHERE session_id=?1)", (sid,),
    ).fetchone() is not None


def _session_removed_from_broadcast(db: sqlite3.Connection, sid: str, platform: str, account: str, external_id: str) -> bool:
    return db.execute(
        "SELECT 1 FROM broadcasts WHERE platform=? AND account=? AND external_id=?", (platform, account, external_id),
    ).fetchone() is not None and _session_rows_absent(db, sid)


def reconcile_committed_deletions(control: Path, db_path: Path) -> None:
    """起動・停止中復元の排他下で、削除元DBのコミットが済んだ台帳のみ確定する。"""
    if not list_deleted_archive_ids(control, phase="started"):
        return
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as live:
        # Windows の SQLite ハンドルが改名・削除を拒む間にDBの実体を取得する。
        identity = file_identity(db_path)
        with closing(sqlite3.connect(_preservation_path(control))) as ledger, ledger:
            if "db_identity" not in {row[1] for row in ledger.execute("PRAGMA table_info(deleted_archives)")}:
                return
            generation = f"{identity[0]}:{identity[1]}"
            pending = ledger.execute(
                "SELECT session_id, platform, account, external_id FROM deleted_archives "
                "WHERE phase='started' AND db_identity=?", (generation,),
            ).fetchall()
            for sid, platform, account, external_id in pending:
                if _session_removed_from_broadcast(live, sid, platform, account, external_id):
                    ledger.execute(
                        "UPDATE deleted_archives SET phase='completed' WHERE session_id=? AND phase='started' AND db_identity=?",
                        (sid, generation),
                    )


def _recorded_files_absent(candidate_rows: list[sqlite3.Row]) -> bool:
    paths = (("temporary_path", "raw_volume_id"), ("candidate_path", None),
             *((path, volume) for path, volume, _ in _ARCHIVE_MEDIA))
    for row in candidate_rows:
        for key, volume in paths:
            if not row[key]:
                continue
            try:
                path = checked_local_path(Path(row[key]))
                if not volume_mounted(path):
                    return False
                if volume and row[volume] and Path(path.anchor).stat().st_dev != int(row[volume]):
                    return False
            except (OSError, ValueError):
                return False
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                return False
            return False
    return True


def _legacy_restore_key(claim: sqlite3.Row) -> str:
    return f"restore:legacy-deletion:{claim['session_id']}:{claim['deleted_at']}"


def _verify_legacy_deletion_source(
    ledger: sqlite3.Connection, live_db: sqlite3.Connection, db_path: Path, db_id: tuple[int, int], claim: sqlite3.Row,
) -> bool:
    sid = claim["session_id"]
    broadcast = (claim["platform"], claim["account"], claim["external_id"])
    # 当該DB実体・削除試行・配信に結び付ける。候補の配信行から照合結果を作り直さない。
    evidence = json.dumps([db_id, sid, *broadcast, claim["deleted_at"]])
    observed = claim["legacy_source"]
    origin = live_db.execute("SELECT value FROM app_state WHERE key=?", (_legacy_restore_key(claim),)).fetchone()
    if origin is not None:
        # 復元で入った配信は初回の根拠にしない。元から照合済みの同じ復元先だけが再利用できる。
        return origin[0] == json.dumps(db_id) and observed == evidence
    if observed is not None and not observed.startswith("{"):
        # 旧版の一致記録は同じ実体だけに有効。旧版の空文字は照合先不明のため再利用できない。
        return observed == evidence

    checks = json.loads(observed) if observed is not None else {"unverified": [], "marked_copies": True}
    if not checks.get("marked_copies"):
        # パスと実体IDしか残さなかった版では、未識別のDBと過去の復元結果のコピーを区別できない。
        return False
    unverified = checks["unverified"]
    path_key, identity = os.path.normcase(db_path), list(db_id)
    if [path_key, identity] in unverified:
        return False
    # 同じ場所の差し替え、同じ実体の移動でも、候補から入った配信を根拠にしない。
    known = any(path == path_key or file_id == identity for path, file_id in unverified)
    matches = not known and _session_removed_from_broadcast(live_db, sid, *broadcast)
    if matches:
        observed = evidence
    else:
        unverified.append([path_key, identity])
        observed = json.dumps(checks)
    ledger.execute("UPDATE deleted_archives SET legacy_source=? WHERE session_id=?", (observed, sid))
    return matches


def _check_interrupted_deletions(
    control: Path, live_db: sqlite3.Connection, db_path: Path, db_id: tuple[int, int], candidate: Path,
) -> tuple[set[str], dict[str, str]]:
    pending = list_deleted_archive_ids(control, phase="started")
    if not pending:
        return set(), {}
    columns = ", ".join(column for media in _ARCHIVE_MEDIA for column in media)
    query = (
        "SELECT b.platform, b.account, b.external_id, s.ended_at, g.id, temporary_path, "
        f"candidate_path, raw_volume_id, raw_file_id, {columns} "
        "FROM sessions s LEFT JOIN broadcasts b ON b.id=s.broadcast_id "
        "LEFT JOIN segments g ON g.session_id=s.id WHERE s.id=? ORDER BY g.id"
    )
    excluded = set()
    legacy_sources = {}
    with (closing(sqlite3.connect(f"{candidate.as_uri()}?mode=ro", uri=True)) as saved,
          closing(sqlite3.connect(_preservation_path(control))) as ledger, ledger):
        saved.row_factory = ledger.row_factory = sqlite3.Row
        _ensure_deleted_archive_table(ledger)
        for sid in pending:
            current = [tuple(row) for row in live_db.execute(query, (sid,))]
            candidate_rows = saved.execute(query, (sid,)).fetchall()
            claim = ledger.execute("SELECT * FROM deleted_archives WHERE session_id=?", (sid,)).fetchone()
            if claim["db_identity"] is None:
                broadcast = (claim["platform"], claim["account"], claim["external_id"])
                source_matches = not current and _verify_legacy_deletion_source(ledger, live_db, db_path, db_id, claim)
                legacy_sources[_legacy_restore_key(claim)] = json.dumps(db_id) if source_matches else "unverified"
                if (candidate_rows and source_matches and tuple(candidate_rows[0][:3]) == broadcast
                        and _session_rows_absent(live_db, sid) and _recorded_files_absent(candidate_rows)):
                    excluded.add(sid)
                    continue
            if current == [tuple(row) for row in candidate_rows]:
                continue
            raise ValueError("削除が中断したアーカイブの管理情報が復元候補と異なります。削除を再試行してください")
    return excluded, legacy_sources


def execute_stopped_restore(target: Target, candidate_path: Path, *, expected_identity: tuple[int, int] | None = None) -> dict:
    """停止中DB復元（排他→現行退避→DB外マーカー→WAL非混在交換→非巻戻り／削除記録／媒体照合→確定または差戻し）。"""
    target.check_owner(allow_pending_restore=True)
    with exclusive(target.run_lock, create=True):
        return _execute_stopped_restore_locked(target, candidate_path, expected_identity=expected_identity)


def _owned_restore_db(target: Target, data_dir: Path) -> tuple[Path, tuple[int, int]]:
    marker = checked_local_path(data_dir / ".live-recorder-owner.json")
    if read_json(marker) != {"project_root": str(target.root), "path": str(data_dir)}:
        raise ValueError("復元先DBの所有を確認できません")
    db_path = checked_local_path(data_dir / "live-recorder.sqlite3")
    return db_path, file_identity(db_path)


def _copy_restore_db(source: Path, destination: Path, expected_id: tuple[int, int] | None) -> None:
    # 宛先を開いて実体を照合してから、既存WALを除きDB本体を交換する。
    mode = open_owned_for_update(destination, expected_id) if expected_id else destination.open("xb")
    with source.open("rb") as current, mode as output:
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(destination) + suffix)
            try:
                remove_owned(sidecar, file_identity(sidecar))
            except FileNotFoundError:
                pass
        shutil.copyfileobj(current, output)
        output.truncate()
        output.flush()
        os.fsync(output.fileno())


def _clear_restore_marker(target: Target, marker: Path, identity: tuple[int, int]) -> None:
    # 旧版の中断では要求が残る。マーカーを外す前に同じ復元の再試行を止める。
    cancel_staged_restore(target)
    remove_owned(marker, identity)


def _install_restore_candidate(candidate: Path, destination: Path, db_id: tuple[int, int] | None,
                               control: Path, legacy_sources: dict[str, str]) -> None:
    if not legacy_sources:
        _copy_restore_db(candidate, destination, db_id)
        return
    # 交換後の追記では、中断時に由来のないDB本体が残る。単独で完結した専用コピーに記録してから交換する。
    with tempfile.TemporaryDirectory(dir=control) as directory:
        marked = Path(directory) / "candidate.sqlite3"
        shutil.copyfile(candidate, marked)
        with closing(sqlite3.connect(marked)) as db, db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.executemany("INSERT OR REPLACE INTO app_state(key,value) VALUES (?,?)", legacy_sources.items())
        _copy_restore_db(marked, destination, db_id)


def _execute_stopped_restore_locked(
    target: Target, candidate_path: Path, *, expected_identity: tuple[int, int] | None = None,
    expected_db_identity: tuple[int, int] | None = None,
) -> dict:
    if target.endpoint.exists() or target.stop_file.exists():
        raise RuntimeError("バックエンドの安全停止が確認できないため復元を実行できません")
    marker = target.control / RESTORE_MARKER
    if target.has_pending_restore():
        raise RuntimeError("前回の未完了復元マーカーが残っています。先に再照合または差戻しを行ってください")
    _, settings = target.load()
    data_dir, state_dir, rec_root = target.directories(settings)
    db_path = checked_local_path(data_dir / "live-recorder.sqlite3")
    if expected_db_identity is not None and _owned_restore_db(target, data_dir) != (db_path, expected_db_identity):
        raise ValueError("復元先DBの所有または実体が確認時点と一致しません")
    db_id = expected_db_identity or (file_identity(db_path) if db_path.is_file() else None)
    cand = checked_local_path(candidate_path)
    info = inspect_restore_candidate(cand)
    if expected_identity and (int(info["volume_id"]), int(info["file_id"])) != expected_identity:
        raise ValueError("復元候補ファイルの同一性が確認時点と一致しません")

    # 現行DBの非巻戻り情報（手動停止抑止・試行予算）を退避前に取得
    live_broadcasts: dict[int, sqlite3.Row] = {}
    live_budgets: list[dict] = []
    backup_dest = checked_local_path(target.control / f"restore-backup-{uuid4().hex}.sqlite3")
    backup_id = None
    excluded = set()
    legacy_sources = {}
    if db_id:
        with pin_media_input(db_path, db_id):
            reconcile_committed_deletions(target.control, db_path)
            with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as live_db:
                live_db.row_factory = sqlite3.Row
                excluded, legacy_sources = _check_interrupted_deletions(target.control, live_db, db_path, db_id, cand)
                live_broadcasts = {
                    row["id"]: row for row in live_db.execute(
                        "SELECT id, platform, account, external_id, title, room_id, auto_suppressed_at, auto_suppressed_reason "
                        "FROM broadcasts"
                    )
                }
                live_budgets = [dict(row) for row in live_db.execute("SELECT * FROM retry_budgets")]
            backup_id = backup_database(db_path, backup_dest)["identity"]
    elif list_deleted_archive_ids(target.control, phase="started"):
        raise ValueError("削除が中断したアーカイブの管理情報を現行DBから確認できません")

    # DB外マーカー作成
    write_new(marker, json_bytes({
        "project_root": str(target.root),
        "db_path": str(db_path),
        "backup_path": str(backup_dest),
        "candidate_path": str(cand),
        "db_identity": db_id,
        "backup_identity": backup_id,
        "started_at": datetime.now(UTC).isoformat(),
    }))
    marker_id = file_identity(marker)

    try:
        _install_restore_candidate(cand, db_path, db_id, target.control, legacy_sources)

        # 復元後検証＋削除済みアーカイブ非復活＋停止抑止／試行予算の非巻戻り＋媒体照合
        engine = open_database(db_path, settings["database"]["busy_timeout_ms"])
        try:
            deleted_ids = list_deleted_archive_ids(target.control) | excluded
            purged = 0
            media_held = 0
            with engine.begin() as conn:
                if deleted_ids:
                    existing = set(conn.scalars(sa.select(sessions.c.id).where(sessions.c.id.in_(deleted_ids))).all())
                    if existing:
                        conn.execute(collection_gaps.delete().where(collection_gaps.c.session_id.in_(existing)))
                        conn.execute(comments.delete().where(comments.c.session_id.in_(existing)))
                        conn.execute(segments.delete().where(segments.c.session_id.in_(existing)))
                        conn.execute(sessions.delete().where(sessions.c.id.in_(existing)))
                        purged = len(existing)

                preserved_suppressions, preserved_budgets = _preserve_capture_guards(conn, live_broadcasts, live_budgets)
                purge_deleted_voice(conn, target.control)

                # 設定変更前の媒体はセッションに固定されたフォルダに残る。
                # 固定フォルダを持たない旧レコードは現在の録画ルートの配下だけ確認する。
                checked_root = checked_local_path(rec_root)
                project_root = checked_local_path(target.root)
                protected = (data_dir, state_dir, checked_local_path(target.control))
                if not target.dedicated:
                    protected += (project_root,)
                valid_segments = sa.select(segments, sessions.c.naming_directory).join(
                    sessions, sessions.c.id == segments.c.session_id,
                ).where(segments.c.state == "valid")
                for seg in conn.execute(valid_segments).all():
                    directory = checked_local_path(Path(seg.naming_directory)) if seg.naming_directory else None
                    changes = {} if seg.path else {"state": "held"}
                    for pcol, vcol, fcol in _ARCHIVE_MEDIA:
                        raw_p = getattr(seg, pcol, None)
                        kind = pcol.removesuffix("_path")
                        if not raw_p:
                            if pcol == "path":
                                continue
                            state = seg.speech_export_state if kind == "speech" else getattr(seg, f"{kind}_state")
                            if state not in {"valid", "completed", "partial"}:
                                continue
                        else:
                            managed_path = checked_local_path(Path(raw_p))
                            in_session = managed_path.parent == directory if directory else checked_root in managed_path.parents
                            if (not in_session
                                    or any(overlaps(managed_path, root) for root in protected)
                                    or (target.dedicated and project_root not in managed_path.parents)):
                                raise ValueError(f"復元候補に管理録画ルート外のパスが含まれます: {managed_path.name}")
                            try:
                                if file_identity(managed_path) == (int(getattr(seg, vcol)), int(getattr(seg, fcol))):
                                    continue
                            except (OSError, TypeError, ValueError):
                                pass
                        if pcol == "path":
                            changes["state"] = "held"
                        elif kind == "speech":
                            # 文字起こしとそのエラーはDBに残る。照合できないのは出力ファイルだけ。
                            changes["speech_export_state"] = "failed"
                        else:
                            changes[f"{kind}_state"] = "held" if kind == "srt" else "blocked"
                            changes[f"{kind}_error"] = "復元時に字幕ファイルの実体を確認できませんでした"
                    if changes:
                        conn.execute(segments.update().where(segments.c.id == seg.id).values(**changes))
                        media_held += 1
                valid_video = sa.exists().where(segments.c.session_id == sessions.c.id, segments.c.state == "valid")
                held_video = sa.exists().where(segments.c.session_id == sessions.c.id, segments.c.state == "held")
                conn.execute(sessions.update().where(
                    sessions.c.recording_state == "valid", held_video, ~valid_video,
                ).values(recording_state="held"))
        finally:
            engine.dispose()

        _clear_restore_marker(target, marker, marker_id)
        return {
            "state": "restored",
            "backup_path": str(backup_dest),
            "purged_deleted_archives": purged,
            "preserved_suppressions": preserved_suppressions,
            "preserved_budgets": preserved_budgets,
            "media_held": media_held,
        }
    except Exception as exc:
        # 安全な差戻しを試行。差戻し不能ならマーカーを維持して停止中保留。
        if backup_id:
            try:
                with pin_media_input(backup_dest, backup_id):
                    _copy_restore_db(backup_dest, db_path, db_id)
                open_database(db_path, settings["database"]["busy_timeout_ms"]).dispose()
                _clear_restore_marker(target, marker, marker_id)
                return {"state": "rolled_back", "reason": str(exc)[:200], "backup_path": str(backup_dest)}
            except Exception as rb_exc:
                return {"state": "held_stopped", "reason": f"復元失敗・差戻し不能: {rb_exc}"[:200], "marker": str(marker)}
        return {"state": "held_stopped", "reason": str(exc)[:200], "marker": str(marker)}


def _verify_legacy_restore_db(target: Target, db_path: Path, timeout_ms: int) -> None:
    journals = [p for suffix in ("-wal", "-journal") if (p := Path(str(db_path) + suffix)).exists()]
    try:
        if not journals:
            # 停止排他・実体固定済み。空のWAL/SHMを作らず、現行形式なら複製も省く。
            uri = f"{db_path.as_uri()}?mode=ro&immutable=1"
            engine = sa.create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True))
            try:
                with engine.connect() as connection:
                    versions = connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all()
                    if len(versions) != 1 or versions[0] not in KNOWN_PRIOR_REVISIONS:
                        verify_existing_schema(connection)
                        return
            finally:
                engine.dispose()
        # 未反映のWALや旧スキーマは停止中の写しで開く。SHMは写し側で再生成される。
        with tempfile.TemporaryDirectory(dir=target.control) as directory:
            copy = Path(directory) / db_path.name
            shutil.copyfile(db_path, copy)
            for journal in journals:
                with pin_media_input(journal, file_identity(journal)):
                    shutil.copyfile(journal, copy.parent / journal.name)
            open_database(copy, timeout_ms).dispose()
    except (sa.exc.SQLAlchemyError, sqlite3.Error, ValueError) as exc:
        raise ValueError("現行DBの整合性または形式を確認できないため、復元記録を保持します") from exc


def rollback_pending_restore(target: Target) -> dict:
    """未完了復元マーカーが残っている場合に退避DBへ差し戻す（限定復旧入口）。"""
    target.check_owner(allow_pending_restore=True)
    with exclusive(target.run_lock, create=True):
        if target.endpoint.exists() or target.stop_file.exists():
            raise RuntimeError("停止未確認のため差戻しを実行できません")
        marker = target.control / RESTORE_MARKER
        legacy_marker = target.control / "restore.json"
        active_marker = marker if marker.exists() else (legacy_marker if legacy_marker.exists() else None)
        if active_marker is None:
            return {"state": "no_pending_restore"}
        marker_id = file_identity(active_marker)
        data = read_json(active_marker)
        if data.get("project_root") != str(target.root):
            raise ValueError("復元記録の所有を確認できません")
        _, settings = target.load()
        data_dir, _, _ = target.directories(settings)
        db_path, db_id = _owned_restore_db(target, data_dir)
        if "backup_path" not in data or "db_path" not in data:
            if active_marker != legacy_marker or "backup_path" in data or "db_path" in data:
                raise ValueError("復元記録の退避先または差戻し先を確認できません")
            with pin_media_input(db_path, db_id):
                _verify_legacy_restore_db(target, db_path, settings["database"]["busy_timeout_ms"])
                _clear_restore_marker(target, active_marker, marker_id)
            return {"state": "cleared_legacy_marker"}
        backup = checked_local_path(Path(data["backup_path"]))
        if backup.parent != target.control or not backup.name.startswith("restore-backup-") or backup.suffix != ".sqlite3":
            raise ValueError("退避DBの保管先を確認できません")
        if Path(data["db_path"]) != db_path or data.get("db_identity") != list(db_id):
            raise ValueError("差戻し先DBの所有または実体が復元時と一致しません")
        backup_id = file_identity(backup)
        if data.get("backup_identity") != list(backup_id):
            raise ValueError("退避DBの実体が復元時と一致しません")
        with pin_media_input(backup, backup_id):
            inspect_restore_candidate(backup)
            _copy_restore_db(backup, db_path, db_id)
            open_database(db_path, settings["database"]["busy_timeout_ms"]).dispose()
        _clear_restore_marker(target, active_marker, marker_id)
        return {"state": "rolled_back", "backup_path": str(backup)}


# ------------------------------------------------------------ 自動バックアップ・世代管理・復元要求
BACKUP_KEEP = 7
BACKUP_INTERVAL = timedelta(hours=24)
BACKUP_NAME = re.compile(r"^live-recorder-(\d{8}T\d{6}Z)\.sqlite3$")


def backup_directory(target: Target, settings: dict) -> Path:
    from .configuration import configured_path

    directory = checked_local_path(configured_path(settings["paths"]["backup_dir"]))
    if target.dedicated and target.root not in directory.parents:
        raise ValueError("専用対象のバックアップ先は専用プロジェクトルート内に限定します")
    protected = [target.control, target.config]
    if not target.dedicated:
        protected.extend((target.root, target.config.parent.parent / "live-recorder-windows-shared"))
    if any(overlaps(directory, path) for path in protected):
        raise ValueError("保護領域はバックアップ先にできません")
    if directory.exists() and not directory.is_dir():
        raise NotADirectoryError("DBのバックアップ先にはフォルダーを指定してください")
    return directory


class _BackupSidecarError(ValueError):
    """The selected file is not a standalone snapshot."""


def _require_standalone_backup(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            Path(str(path) + suffix).lstat()
        except FileNotFoundError:
            continue
        # 横に -wal / -shm / -journal があるファイルは、書き込み途中で中身がそろっていないおそれがある
        raise _BackupSidecarError("書き込み途中の可能性があるため、戻せません")


def _backup_selection(path: Path, identity: tuple[int, int], revision: str) -> str:
    _require_standalone_backup(path)
    # 呼出し元は、要約の取得または復元用の複製が終わるまでこの実体の書込み・改名を禁止する。
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    stat = path.stat()
    return hashlib.sha256(json_bytes({
        "standalone": True, "sha256": digest,
        "path": str(path), "identity": identity, "mtime": stat.st_mtime_ns, "size": stat.st_size, "revision": revision,
    })).hexdigest()


@lru_cache(maxsize=128)
def _backup_summary(path: Path, selection: str) -> dict:
    """内容照合済みの選択ごとに一覧の要約を再利用する。"""
    summary: dict = {"schema_revision": None, "sessions": None, "streamers": None, "restorable": False, "reason": None}
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
            versions = [r[0] for r in db.execute("SELECT version_num FROM alembic_version").fetchall()]
            summary["schema_revision"] = versions[0] if len(versions) == 1 else None
            summary["sessions"] = db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            summary["streamers"] = db.execute(
                "SELECT COUNT(*) FROM streamers WHERE registered = 1 AND archived_at IS NULL"
            ).fetchone()[0]
    except sqlite3.Error:
        summary["reason"] = "ファイルを読み取れません"
    if summary["reason"] is None:
        if summary["schema_revision"] == SCHEMA_REVISION or summary["schema_revision"] in KNOWN_PRIOR_REVISIONS:
            summary["restorable"] = True
        else:
            summary["reason"] = "このアプリより新しい、または不明な形式です"
    return summary


def list_backups(directory: Path, *, summarize: bool = False, config_revision: str = "") -> list[dict]:
    """旧版を含む復元候補を新しい順に返す。世代整理には別途所有確認が必要。"""
    if not directory.is_dir():
        return []
    items = []
    for path in directory.iterdir():
        match = BACKUP_NAME.match(path.name)
        if not match:
            continue
        try:
            created = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            path = checked_local_path(path)
            if not path.is_file():
                continue
            size = path.stat().st_size
        except (OSError, ValueError):
            continue
        item = {"name": path.name, "path": path, "created_at": created.isoformat(), "size_bytes": size}
        if summarize:
            try:
                identity = file_identity(path)
                with pin_media_input(path, identity):
                    item["selection"] = _backup_selection(path, identity, config_revision)
                    item.update(_backup_summary(path, item["selection"]))
            except _BackupSidecarError as exc:
                item.update(restorable=False, sessions=None, streamers=None, reason=str(exc))
            except (OSError, ValueError):
                item.update(restorable=False, sessions=None, streamers=None, reason="ファイルの実体を確認できません")
        items.append(item)
    return sorted(items, key=lambda item: item["name"], reverse=True)


def _managed_backups(directory: Path, owner: Path):
    for item in list_backups(directory):
        path = item["path"]
        receipt = path.with_suffix(".owner.json")
        try:
            receipt_id = file_identity(receipt)
            recorded = read_json(receipt)
            identity = file_identity(path)
            if recorded == {"owner": str(owner), "identity": list(identity)} and file_identity(receipt) == receipt_id:
                yield item, identity, receipt, receipt_id
        except (OSError, ValueError):
            continue


def backup_due(directory: Path, now: datetime | None = None, *, owner: Path | None = None) -> bool:
    latest = list_backups(directory) if owner is None else [row[0] for row in _managed_backups(directory, owner)]
    if not latest:
        return True
    return (now or datetime.now(UTC)) - datetime.fromisoformat(latest[0]["created_at"]) >= BACKUP_INTERVAL


def _prune_generations(excess) -> tuple[int, int]:
    removed = failed = 0
    for old, identity, receipt, receipt_id in excess:
        try:
            remove_owned(old["path"], identity)
            removed += 1
            remove_owned(receipt, receipt_id)
        except (OSError, ValueError):
            failed += 1
    return removed, failed


class BackupNameCollision(FileExistsError):
    """保存先で同じ秒の世代名が使用中。"""


def resume_backup_publications(directory: Path, owner: Path) -> int:
    """中断された世代ごとに回収し、I/Oエラーで再試行が必要な件数を返す。"""
    failed = 0
    if not directory.is_dir():
        return failed
    for staged in directory.glob(".live-recorder-*.sqlite3.*"):
        if staged.suffix not in {".copying", ".pending"}:
            continue
        path = directory / staged.stem[1:]
        if not BACKUP_NAME.fullmatch(path.name):
            continue
        receipt = path.with_suffix(".owner.json")
        try:
            receipt_id = file_identity(receipt)
            with pin_media_input(receipt, receipt_id):
                identity = file_identity(staged)
                if read_json(receipt) != {"owner": str(owner), "identity": list(identity)}:
                    continue
                if staged.suffix == ".pending" and not path.exists():
                    try:
                        publish_new(staged, path, expected_id=identity)
                        continue
                    except FileExistsError:
                        pass
                # 未完了コピー、または利用者が先に確定名を使用した場合。所有実体だけを片付ける。
                remove_owned(staged, identity)
            remove_owned(receipt, receipt_id)
        except (FileNotFoundError, ValueError):
            continue
        except OSError:
            failed += 1
    return failed


def run_scheduled_backup(db_path: Path, directory: Path, owner: Path) -> dict | None:
    managed = list(_managed_backups(directory, owner))
    if managed:
        latest = managed[0][0]
        if datetime.now(UTC) - datetime.fromisoformat(latest["created_at"]) < BACKUP_INTERVAL:
            if len(managed) <= BACKUP_KEEP:
                return None
            removed, failed = _prune_generations(managed[BACKUP_KEEP:])
            return {"created_at": latest["created_at"], "name": latest["name"], "removed": removed, "prune_failed": failed}
    return create_backup(db_path, directory, owner=owner)


def create_backup(
    db_path: Path, directory: Path, *, keep: int = BACKUP_KEEP, now: datetime | None = None,
    owner: Path | None = None,
) -> dict:
    """バックアップを作成し、同じ所有者の照合済み世代だけを整理する。"""
    now = now or datetime.now(UTC)
    owner = owner or db_path
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"live-recorder-{now:%Y%m%dT%H%M%SZ}.sqlite3"
    receipt = path.with_suffix(".owner.json")
    staged = directory / f".{path.name}.pending"
    copying = directory / f".{path.name}.copying"
    if path.exists() or receipt.exists() or staged.exists() or copying.exists():
        raise BackupNameCollision("指定時刻のバックアップ名はすでに使われています")
    try:
        with checked_local_path(copying).open("xb"):
            identity = file_identity(copying)
    except FileExistsError as exc:
        raise BackupNameCollision("指定時刻のバックアップ名はすでに使われています") from exc
    with open_owned_for_update(copying, identity) as stream:
        write_new(receipt, json_bytes({"owner": str(owner), "identity": identity}))
        _copy_snapshot(checked_local_path(db_path), copying)
        os.fsync(stream.fileno())
        size = os.fstat(stream.fileno()).st_size
    # コピー完了を同一実体の改名で記録してから、復元候補一覧に公開する。
    publish_new(copying, staged, expected_id=identity)
    try:
        publish_new(staged, path, expected_id=identity)
    except FileExistsError as exc:
        raise BackupNameCollision("指定時刻のバックアップ名はすでに使われています") from exc
    removed, prune_failed = _prune_generations(list(_managed_backups(directory, owner))[keep:])
    return {"created_at": now.isoformat(), "size_bytes": size, "warning": _BACKUP_WARNING,
            "path": str(path), "name": path.name, "removed": removed, "prune_failed": prune_failed}


def resolve_backup(directory: Path, name: str) -> Path:
    """一覧の名前だけを受け付け、バックアップ先の中の実在ファイルへ解決する（任意パスは受け付けない）。"""
    if type(name) is not str or not BACKUP_NAME.match(name):
        raise ValueError("バックアップの指定が不正です")
    path = checked_local_path(directory / name)
    if path.parent != directory or not path.is_file():
        raise FileNotFoundError("指定したバックアップが見つかりません")
    return path


def stage_backup_restore(
    target: Target, settings: dict, *, instance_id: str, config_revision: str, name: str,
    active_data_dir: Path | None = None, selection: str | None = None,
) -> dict:
    """Webで選んだバックアップの復元要求を保存する。実行はトレイがバックエンドを止めてから行う。"""
    raw, current = target.load()
    current_dir, _, _ = target.directories(current)
    data_dir, _, _ = target.directories(settings)
    if hashlib.sha256(raw).hexdigest() != config_revision or data_dir != current_dir or (
        active_data_dir is not None and data_dir != active_data_dir
    ):
        raise RuntimeError("設定または稼働中のデータ先が変更されています。再起動後に再確認してください")
    db_path, db_id = _owned_restore_db(target, data_dir)
    directory = backup_directory(target, current)
    if directory != backup_directory(target, settings):
        raise RuntimeError("稼働中のバックアップ先が現在の設定と一致しません")
    path = resolve_backup(directory, name)
    identity = file_identity(path)
    with pin_media_input(path, identity):
        current_selection = _backup_selection(path, identity, config_revision)
        if selection is not None and selection != current_selection:
            raise RuntimeError("選択後に設定またはバックアップが変更されました。一覧から選び直してください")
        summary = _backup_summary(path, current_selection)
    if not summary["restorable"]:
        raise ValueError(f"このバックアップは復元できません（{summary['reason']}）")
    if target.has_pending_restore():
        raise RuntimeError("未完了の復元処理があります。トレイの「復旧・保守」で差し戻してください")
    req_path = target.control / MAINT_REQUEST
    req_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "restore",
        "project_root": str(target.root),
        "instance_id": instance_id,
        "config_revision": config_revision,
        "candidate_path": str(path),
        "backup_name": name,
        "selection": current_selection,
        "db_path": str(db_path),
        "db_identity": db_id,
        "volume_id": str(identity[0]),
        "file_id": str(identity[1]),
        "staged_at": datetime.now(UTC).isoformat(),
    }
    try:
        write_new(req_path, json_bytes(payload))
    except FileExistsError as exc:
        raise RuntimeError("保守要求がすでにあります。先に取り消すか完了を待ってください") from exc
    return payload


def cancel_staged_restore(target: Target) -> bool:
    try:
        identity = file_identity(target.maint_request_file)
    except FileNotFoundError:
        return False
    req = read_maintenance_request(target)
    if not req or req.get("kind") != "restore":
        return False
    try:
        remove_owned(target.maint_request_file, identity)
    except FileNotFoundError:
        return False
    return True


def _prepare_restore_candidate(target: Target, source: Path) -> Path:
    """候補を制御領域へ写し、旧い形式なら写しだけを今の形式へ上げる（元のバックアップは変えない）。"""
    copy = checked_local_path(target.control / f"restore-candidate-{uuid4().hex}.sqlite3")
    backup_database(source, copy, standalone=True)
    try:
        with closing(sqlite3.connect(copy)) as db:
            versions = [r[0] for r in db.execute("SELECT version_num FROM alembic_version").fetchall()]
        if len(versions) == 1 and versions[0] in KNOWN_PRIOR_REVISIONS:
            _, settings = target.load()
            open_database(copy, settings["database"]["busy_timeout_ms"]).dispose()
        # 交換は本体ファイルだけを写すため、WALの中身を本体へ戻して単独で完結させる
        with closing(sqlite3.connect(copy)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.execute("PRAGMA journal_mode=DELETE")
        for suffix in ("-wal", "-shm"):
            Path(str(copy) + suffix).unlink(missing_ok=True)
        return copy
    except BaseException:
        _remove_candidate_copy(copy)
        raise


def _remove_candidate_copy(copy: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(str(copy) + suffix).unlink(missing_ok=True)


def execute_staged_restore(target: Target) -> dict:
    """保存済みの復元要求を停止中に実行する（トレイ／CLIの保守入口）。要求は結果にかかわらず使い切る。"""
    target.check_owner(allow_pending_restore=True)
    with exclusive(target.run_lock, create=True):
        if target.endpoint.exists() or target.stop_file.exists():
            raise RuntimeError("バックエンドの安全停止が確認できないため復元を実行できません")
        if target.has_pending_restore() or target.recovery_marker.exists():
            raise RuntimeError("未完了の復旧または復元があります")
        req = read_maintenance_request(target)
        if not req or req.get("kind") != "restore" or not cancel_staged_restore(target):
            raise ValueError("実行待ちの復元要求がありません")
        # 停止と要求の消費を同じ排他で確定し、設定と候補を処理中に差し替えさせない。
        with pin_media_input(target.config, file_identity(target.config)):
            raw, settings = target.load()
            if hashlib.sha256(raw).hexdigest() != req.get("config_revision") or not req.get("db_identity"):
                raise ValueError("復元先を確認できません。起動後にバックアップを選び直してください")
            db_path, db_id = _owned_restore_db(target, target.directories(settings)[0])
            if str(db_path) != req.get("db_path") or list(db_id) != req["db_identity"]:
                raise ValueError("復元先DBの所有または実体が確認時点と一致しません")
            source = resolve_backup(backup_directory(target, settings), req.get("backup_name"))
            if str(source) != req.get("candidate_path"):
                raise ValueError("復元候補が確認時点の保存先と一致しません")
            expected = (int(req["volume_id"]), int(req["file_id"]))
            with pin_media_input(source, expected):
                if req.get("selection") != _backup_selection(source, expected, req["config_revision"]):
                    raise ValueError("復元要求後に候補が変更されました。バックアップを選び直してください")
                prepared = _prepare_restore_candidate(target, source)
                try:
                    _require_standalone_backup(source)
                except (OSError, ValueError):
                    _remove_candidate_copy(prepared)
                    raise
            try:
                prepared_id = file_identity(prepared)
                with pin_media_input(prepared, prepared_id):
                    result = _execute_stopped_restore_locked(
                        target, prepared, expected_identity=prepared_id, expected_db_identity=db_id,
                    )
            finally:
                _remove_candidate_copy(prepared)
        return {**result, "backup_name": req.get("backup_name")}


# ------------------------------------------------------------ 読取専用診断JSON（設計§17.3）
def _read_hkcu_run_entry() -> dict:
    if os.name != "nt":
        return {"supported": False, "registered": False, "value": None}
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, "LiveRecorderWindowsTray")
            return {"supported": True, "registered": True, "value": str(val)}
    except FileNotFoundError:
        return {"supported": True, "registered": False, "value": None}
    except OSError as exc:
        logger.warning("autostart entry check failed", exc_info=True)
        return {"supported": True, "registered": None, "error": file_failure_reason(exc)}


def _diagnosis_reason(part: str, exc: Exception, fallback: str) -> str:
    """診断に載せる理由。例外の詳細はログに残す。"""
    logger.warning("diagnose %s failed", part, exc_info=True)
    return file_failure_reason(exc, fallback=f"{fallback}。{LOG_HINT}")


def diagnose(target: Target) -> tuple[dict, int]:
    """読取専用診断（DB作成・Alembic移行・設定初期化・外部通信を行わない）。

    終了コード: ok=0, partial=1, unavailable=2, target_mismatch=3
    """
    observed = datetime.now(UTC).isoformat()
    warnings: list[dict] = []
    errors: list[dict] = []
    components: dict = {}

    # 1) 所有・対象確認
    try:
        if target.control.joinpath("owner.json").exists():
            target.check_owner(allow_pending_restore=True)
    except ValueError as exc:
        errors.append({"code": "TARGET_MISMATCH", "message": _diagnosis_reason("target", exc, "対象を確認できません")})
        return {
            "schema_version": 1, "instance_id": None, "code_revision": None, "started_at": None,
            "observed_at": observed, "status": "target_mismatch", "components": components,
            "warnings": warnings, "errors": errors,
        }, 3

    st, endpoint_data = status(target)
    if st["state"] == "conflict":
        errors.append({"code": "TARGET_MISMATCH", "message": "別対象または競合するリスナーが検出されました"})
        return {
            "schema_version": 1, "instance_id": st.get("instance_id"), "code_revision": None, "started_at": None,
            "observed_at": observed, "status": "target_mismatch", "components": {"backend": st},
            "warnings": warnings, "errors": errors,
        }, 3

    components["backend"] = {"state": st["state"], "url": st.get("url"), "observed_at": observed}
    instance_id = st.get("instance_id") if st["state"] == "running" else None
    code_rev = (endpoint_data or {}).get("code_revision") if st["state"] == "running" else None
    started_at = (endpoint_data or {}).get("started_at") if st["state"] == "running" else None

    # 2) 設定（読取専用、未初期化は初期化せず報告）
    settings = None
    if target.config.is_file():
        try:
            _, settings = target.load()
            components["config"] = {"state": "ok", "web_port": settings["server"]["web_port"], "observed_at": observed}
        except (OSError, ValueError) as exc:
            reason = _diagnosis_reason("config", exc, "運用config.tomlを読み込めません")
            errors.append({"code": "CONFIG_INVALID", "message": reason})
            components["config"] = {"state": "error", "reason": reason, "observed_at": observed}
    else:
        warnings.append({"code": "CONFIG_UNINITIALIZED", "message": "運用config.tomlはまだ作成されていません"})
        components["config"] = {"state": "uninitialized", "observed_at": observed}

    # 3) DB・保存先（読取専用のみ）
    if settings is not None:
        try:
            data_dir, state_dir, rec_root = target.directories(settings)
        except (OSError, ValueError) as exc:
            reason = _diagnosis_reason("directories", exc, "保存先フォルダを確認できません")
            errors.append({"code": "DIRECTORY_INVALID", "message": reason})
            components["directories"] = {"state": "error", "reason": reason, "observed_at": observed}
            components["tray"] = {"state": "unknown", "autostart": _read_hkcu_run_entry(), "observed_at": observed}
            data_dir = state_dir = rec_root = None
        if data_dir is not None and state_dir is not None and rec_root is not None:
            db_file = data_dir / "live-recorder.sqlite3"
            if db_file.is_file():
                try:
                    with closing(sqlite3.connect(f"{db_file.as_uri()}?mode=ro", uri=True)) as db:
                        qc = [r[0] for r in db.execute("PRAGMA quick_check").fetchall()]
                        ver = [r[0] for r in db.execute("SELECT version_num FROM alembic_version").fetchall()]
                    if qc == ["ok"]:
                        components["database"] = {"state": "ok", "schema_revision": ver[0] if ver else None, "observed_at": observed}
                    else:
                        detail = "、".join(str(item) for item in qc[:3])[:200]
                        errors.append({"code": "DB_QUICK_CHECK", "message": f"SQLite quick_check が正常ではありません: {detail}"})
                        components["database"] = {"state": "error", "schema_revision": ver[0] if ver else None, "observed_at": observed}
                except sqlite3.Error as exc:
                    reason = _diagnosis_reason("database", exc, "データベースを読み取れません")
                    errors.append({"code": "DB_UNREADABLE", "message": reason})
                    components["database"] = {"state": "error", "reason": reason, "observed_at": observed}
            else:
                components["database"] = {"state": "uninitialized", "observed_at": observed}
            media_ok = target.media_ready(settings, rec_root)
            components["media_root"] = {"state": "ok" if media_ok else "held", "observed_at": observed}
            if not media_ok:
                warnings.append({"code": "MEDIA_ROOT_HELD", "message": "保存先が未成立です"})
            # トレイ診断（tray.log＋HKCU Run）
            tray_log = state_dir / "logs" / "tray.log"
            last_tray_line = None
            if tray_log.is_file():
                try:
                    lines = tray_log.read_text(encoding="utf-8", errors="replace").splitlines()
                    last_tray_line = lines[-1][:200] if lines else None
                except OSError:
                    pass
            run_reg = _read_hkcu_run_entry()
            components["tray"] = {
                "state": "absent_ok",
                "autostart": run_reg,
                "target_match": bool(run_reg.get("value") and str(target.root) in str(run_reg.get("value"))),
                "last_log": last_tray_line,
                "observed_at": observed,
            }
    else:
        components["tray"] = {"state": "unknown", "autostart": _read_hkcu_run_entry(), "observed_at": observed}

    # 4) FFmpeg/ffprobe
    try:
        tools = MediaTools.resolve(settings["paths"]["ffmpeg_bin"] if settings else "")
        components["media_tools"] = {"state": "ok", "release": tools.release, "https": tools.https, "observed_at": observed}
    except Exception as exc:
        logger.warning("diagnose media tools unavailable", exc_info=True)
        reason = media_tools_reason(exc)
        warnings.append({"code": "MEDIA_TOOLS_UNAVAILABLE", "message": reason})
        components["media_tools"] = {"state": "unavailable", "reason": reason, "observed_at": observed}

    # 5) 復旧・復元マーカー
    pending_restore = target.has_pending_restore()
    pending_recovery = target.recovery_marker.exists()
    components["maintenance"] = {
        "restore_pending": pending_restore,
        "recovery_pending": pending_recovery,
        "staged_request": read_maintenance_request(target),
        "observed_at": observed,
    }
    if pending_restore or pending_recovery:
        errors.append({"code": "MAINTENANCE_PENDING", "message": "未完了の復旧または復元マーカーがあります"})

    if errors:
        database_unreadable = any(item.get("code") == "DB_UNREADABLE" for item in errors)
        unavailable_hit = (
            st["state"] == "unknown"
            or components.get("config", {}).get("state") == "error"
            or components.get("directories", {}).get("state") == "error"
            or pending_restore
            or database_unreadable
        )
        overall, code = ("unavailable", 2) if unavailable_hit else ("partial", 1)
    elif warnings:
        overall, code = "partial", 1
    else:
        overall, code = "ok", 0

    return {
        "schema_version": 1,
        "instance_id": instance_id,
        "code_revision": code_rev,
        "started_at": started_at,
        "observed_at": observed,
        "status": overall,
        "components": components,
        "warnings": warnings,
        "errors": errors,
    }, code
