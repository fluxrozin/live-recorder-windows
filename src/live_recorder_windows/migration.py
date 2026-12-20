"""保存先の明示的な移行。確定済み録画を1件ずつ新しい保存先へ移し、DBの参照を付け替える。

手順（録画1件ごと、session_work_lock 内）：
1. 途中経過（control/storage-migration.json）に「copying」と対象ファイルを書く
2. 同一ボリュームは照合済みハンドルで rename、別ボリュームは一時名へコピー・fsync・
   サイズとSHA-256を照合してから正式名で公開する
3. DBを1トランザクションで付け替え、途中経過を「committed」にする
4. 別ボリュームの元ファイルを所有照合して削除し、空になった日付・配信者フォルダを外す

起動時は recover_migration が途中経過を読み、DB更新前なら移行先を片付けて元へ戻し、
DB更新後なら元ファイルの削除を完了する。
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import shutil
import threading
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa

from .database import EXTERNAL_ORIGIN, segments, sessions
from .files import (
    checked_local_path,
    file_failure_reason,
    file_identity,
    move_owned,
    publish_new,
    remove_owned,
    session_work_lock,
    volume_mounted,
)
from .media_ops import reconcile_subtitle_replacements, subtitle_hold_message
from .reasons import LOG_HINT
from .runtime import RESTORE_MARKER, json_bytes, read_json

logger = logging.getLogger("live_recorder_windows")

MIGRATION_JOURNAL = "storage-migration.json"
FILE_COLUMNS = (
    ("path", "volume_id", "file_id"),
    ("srt_path", "srt_volume_id", "srt_file_id"),
    ("speech_path", "speech_volume_id", "speech_file_id"),
    ("ass_path", "ass_volume_id", "ass_file_id"),
)
LAST_GOOD_COLUMNS = ("speech_last_good_path", "ass_last_good_path")
_BUSY = {"pending", "running", "publishing"}
_CHUNK = 4 * 1024 * 1024


class Skip(Exception):
    """この録画は移行せず、理由を結果に残す。"""


def _migration_reason(exc: BaseException) -> str:
    """移行結果に出す理由。例外の詳細は呼び出し側がログに残す。"""
    return file_failure_reason(exc, action="移動でき", fallback=f"移行を完了できませんでした。{LOG_HINT}")


class RollbackIncomplete(RuntimeError):
    """戻せなかった控えが残っている。上書きしないよう、この実行を止める。"""


# ------------------------------------------------------------ 途中経過
def _journal_path(control: Path) -> Path:
    return checked_local_path(control / MIGRATION_JOURNAL)


def _write_journal(control: Path, value: dict | None) -> None:
    path = _journal_path(control)
    if value is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    with temporary.open("xb") as stream:
        stream.write(json_bytes(value))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _read_journal(control: Path) -> dict | None:
    path = _journal_path(control)
    return read_json(path) if path.is_file() else None


# ------------------------------------------------------------ 対象の判定
def _outside(raw: str | None, root: Path) -> bool:
    return bool(raw) and not Path(raw).is_relative_to(root)


def pending_count(engine, root: Path) -> int:
    """保存先の外に管理ファイルがある確定済み録画の件数（ファイルには触れない）。"""
    with engine.connect() as conn:
        rows = conn.execute(
            sa.select(segments.c.session_id, *(segments.c[c] for c, _, _ in FILE_COLUMNS))
            .join(sessions, sessions.c.id == segments.c.session_id)
            .where(sessions.c.ended_at.is_not(None), sessions.c.origin != EXTERNAL_ORIGIN)
        ).all()
    return len({row[0] for row in rows if any(_outside(value, root) for value in row[1:])})


def _same_volume(source_id: tuple[int, int], root_volume: int) -> bool:
    return source_id[0] == root_volume


def _plan(engine, control: Path, root: Path, root_volume: int, session_id: str, active: set[str]) -> dict | None:
    """移す対象を照合して計画を返す。移す物が無ければ None、移せなければ Skip。"""
    if session_id in active:
        raise Skip("録画中です")
    with engine.connect() as conn:
        sess = conn.execute(sa.select(sessions).where(sessions.c.id == session_id)).first()
        segs = conn.execute(sa.select(segments).where(segments.c.session_id == session_id)).all()
    if sess is None:
        return None
    if sess.ended_at is None:
        raise Skip("取得が確定終了していません")
    if any(getattr(seg, col) in _BUSY for seg in segs for col in ("state", "srt_state", "ass_state")) or any(
        seg.speech_state in {"running", "publishing"} for seg in segs
    ):
        raise Skip("字幕生成または確定処理が進行中です")
    if not sess.naming_directory:
        raise Skip("保存フォルダの記録がありません")
    folder = checked_local_path(Path(sess.naming_directory))
    if len(folder.parents) < 3:
        raise Skip("保存フォルダの構成を確認できません")
    source_root = folder.parents[1]
    files: list[dict] = []
    for seg in segs:
        for temp_col in ("temporary_path", "candidate_path"):
            raw = getattr(seg, temp_col)
            if raw and _outside(raw, root):
                try:
                    Path(raw).lstat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise Skip("一時ファイルを確認できません") from exc
                raise Skip("一時ファイルが残っています")
        for path_col, vol_col, fid_col in FILE_COLUMNS:
            raw = getattr(seg, path_col)
            if not raw or not _outside(raw, root):
                continue
            source = checked_local_path(Path(raw))
            if not source.is_relative_to(source_root):
                raise Skip("保存フォルダの構成を確認できません")
            if not volume_mounted(source):
                raise Skip("旧保存先のドライブが接続されていません")
            vol, fid = getattr(seg, vol_col), getattr(seg, fid_col)
            try:
                identity = file_identity(source)
            except FileNotFoundError as exc:
                raise Skip(f"ファイルがありません: {source.name}") from exc
            if not vol or not fid or identity != (int(vol), int(fid)):
                raise Skip(f"ファイルの実体が記録と一致しません: {source.name}")
            destination = root / source.relative_to(source_root)
            if destination.exists():
                raise Skip(f"移行先に同じ名前があります: {destination.name}")
            files.append({
                "segment_id": seg.id, "column": path_col, "src": str(source), "dst": str(destination),
                "src_id": list(identity), "dst_id": None, "tmp": None, "tmp_id": None,
                "same_volume": _same_volume(identity, root_volume), "size": source.stat().st_size,
            })
    if not files:
        return None
    return {
        "session_id": session_id, "phase": "copying", "source_root": str(source_root), "dest_root": str(root),
        "naming_directory": str(folder), "files": files,
    }


# ------------------------------------------------------------ ファイル操作
def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_verified(source: Path, expected: tuple[int, int], temporary: Path, on_tmp) -> tuple[int, int]:
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as reader, temporary.open("xb") as writer:
        on_tmp(file_identity(temporary))
        while chunk := reader.read(_CHUNK):
            digest.update(chunk)
            writer.write(chunk)
            size += len(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    if file_identity(source) != expected or source.stat().st_size != size:
        raise ValueError(f"コピー中に元ファイルが変更されました: {source.name}")
    if temporary.stat().st_size != size or _sha256(temporary) != digest.hexdigest():
        raise ValueError(f"コピー結果が元ファイルと一致しません: {source.name}")
    return file_identity(temporary)


def _remove_empty_dirs(files: list[Path], stop: Path) -> None:
    for folder in sorted({f.parent for f in files}, key=lambda p: len(p.parts), reverse=True):
        for current in (folder, folder.parent):
            if current == stop or not current.is_relative_to(stop) or current.parent == current:
                break
            try:
                checked_local_path(current).rmdir()
            except OSError:
                break


def _move(plan: dict, control: Path, progress) -> None:
    for item in plan["files"]:
        source, destination = Path(item["src"]), Path(item["dst"])
        expected = tuple(item["src_id"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        if item["same_volume"]:
            move_owned(source, destination, expected)
            item["dst_id"] = list(expected)
        else:
            temporary = destination.with_name(f".{destination.name}.{uuid4().hex[:16]}.migrating")
            item["tmp"] = str(temporary)
            _write_journal(control, plan)

            def remember(identity, item=item):
                item["tmp_id"] = list(identity)
                _write_journal(control, plan)

            identity = _copy_verified(source, expected, temporary, remember)
            item["dst_id"] = list(identity)
            _write_journal(control, plan)
            publish_new(temporary, destination, expected_id=identity)
            item["tmp"] = item["tmp_id"] = None
        _write_journal(control, plan)
        progress(item["size"])


def _commit(engine, plan: dict) -> None:
    source_root, dest_root = Path(plan["source_root"]), Path(plan["dest_root"])

    def moved(raw: str | None) -> str | None:
        if raw and Path(raw).is_relative_to(source_root):
            return str(dest_root / Path(raw).relative_to(source_root))
        return raw

    with engine.begin() as conn:
        by_segment: dict[str, list[dict]] = {}
        for item in plan["files"]:
            by_segment.setdefault(item["segment_id"], []).append(item)
        for segment_id, items in by_segment.items():
            row = conn.execute(sa.select(segments).where(segments.c.id == segment_id)).first()
            if row is None:
                raise RuntimeError("移行中に録画の記録が削除されました")
            values: dict = {}
            for item in items:
                path_col, vol_col, fid_col = next(c for c in FILE_COLUMNS if c[0] == item["column"])
                if getattr(row, path_col) != item["src"]:
                    raise RuntimeError("移行中に録画の記録が変更されました")
                values[path_col] = item["dst"]
                values[vol_col] = str(item["dst_id"][0])
                values[fid_col] = str(item["dst_id"][1])
            for column in LAST_GOOD_COLUMNS:
                if moved(getattr(row, column)) != getattr(row, column):
                    values[column] = moved(getattr(row, column))
            conn.execute(segments.update().where(segments.c.id == segment_id).values(**values))
        conn.execute(
            sessions.update().where(sessions.c.id == plan["session_id"])
            .values(naming_directory=moved(plan["naming_directory"]))
        )


def _finish(plan: dict, control: Path) -> None:
    sources = []
    for item in plan["files"]:
        source = Path(item["src"])
        sources.append(source)
        if item["same_volume"]:
            continue
        try:
            remove_owned(source, tuple(item["src_id"]))
        except FileNotFoundError:
            pass
    _remove_empty_dirs(sources, Path(plan["source_root"]))
    _write_journal(control, None)


def migrate_session(engine, control: Path, root: Path, session_id: str, *, active: set[str], progress=lambda _n: None) -> dict | None:
    """1件を移す。移した計画を返し、移す物が無ければ None。移せない理由は Skip。"""
    root = checked_local_path(root)
    with session_work_lock(session_id):
        if _journal_path(control).exists():  # 前回の控えを新しい計画で上書きしない
            raise RollbackIncomplete("前回の移行の後始末が残っています。再起動後に再試行してください")
        # 字幕の置換と旧ASSの記録は今の保存先を指すので、移す前に片付ける
        settled = reconcile_subtitle_replacements(engine, session_id)
        plan = _plan(engine, control, root, root.stat().st_dev, session_id, active)
        if plan is None:
            return None
        if not settled:
            raise Skip(subtitle_hold_message(engine, session_id, "字幕置換の状態を照合できません"))
        _write_journal(control, plan)
        try:
            _move(plan, control, progress)
            _commit(engine, plan)  # 1トランザクション。失敗時はDBが変わらないので戻してよい
        except BaseException as exc:
            stuck = _rollback(plan)
            if not stuck:
                _write_journal(control, None)
                raise
            # 戻せなかった物があれば控えを残し、次回起動で再試行する。同じ実行も止める
            raise RollbackIncomplete(f"移行を戻せなかったファイルがあります: {', '.join(stuck)}") from exc
        plan["phase"] = "committed"
        _write_journal(control, plan)
        _finish(plan, control)
        return plan


# ------------------------------------------------------------ 復旧
def _rollback(plan: dict) -> list[str]:
    """DB更新前の状態へ戻す。元ファイルは別ボリュームなら無傷、同一ボリュームなら戻す。戻せなかったファイル名を返す。"""
    created = []
    stuck: list[str] = []
    for item in plan["files"]:
        source, destination = Path(item["src"]), Path(item["dst"])
        try:
            if item["same_volume"]:
                expected = tuple(item["src_id"])
                if not source.exists() and destination.exists() and file_identity(destination) == expected:
                    move_owned(destination, source, expected)
                    created.append(destination)
                continue
            if item.get("tmp") and item.get("tmp_id"):
                temporary = Path(item["tmp"])
                if temporary.exists() and file_identity(temporary) == tuple(item["tmp_id"]):
                    remove_owned(temporary, tuple(item["tmp_id"]))
                created.append(temporary)
            if item.get("dst_id") and destination.exists() and file_identity(destination) == tuple(item["dst_id"]):
                remove_owned(destination, tuple(item["dst_id"]))
                created.append(destination)
        except (OSError, ValueError) as exc:
            stuck.append(destination.name)
            logger.warning("storage migration rollback incomplete session=%s file=%s: %s",
                           plan["session_id"], destination.name, exc)
    _remove_empty_dirs(created, Path(plan["dest_root"]))
    return stuck


def _committed_in_db(engine, plan: dict) -> bool:
    with engine.connect() as conn:
        for item in plan["files"]:
            value = conn.scalar(sa.select(segments.c[item["column"]]).where(segments.c.id == item["segment_id"]))
            if value != item["dst"]:
                return False
    return True


def recover_migration(engine, control: Path) -> str | None:
    """起動時に前回の途中経過を片付ける。行った処理（rolled_back / completed）を返す。"""
    try:
        plan = _read_journal(control)
    except (OSError, ValueError) as exc:
        logger.warning("storage migration journal unreadable: %s", exc)
        return None
    if plan is None:
        return None
    if plan.get("phase") == "committed" or _committed_in_db(engine, plan):
        _finish(plan, control)
        logger.info("storage migration completed after restart session=%s", plan["session_id"])
        return "completed"
    if _rollback(plan):
        return None  # 戻せない物が残る。控えを残して次回も試す
    _write_journal(control, None)
    logger.info("storage migration rolled back after restart session=%s", plan["session_id"])
    return "rolled_back"


# ------------------------------------------------------------ バックグラウンド実行
class StorageMigrator:
    def __init__(self, engine, control: Path, settings: dict, recorder, events, root_getter):
        self.engine = engine
        self.control = control
        self.settings = settings
        self.recorder = recorder
        self.events = events
        self.root_getter = root_getter
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._running = False
        self._latest: dict | None = None

    @property
    def running(self) -> bool:
        return self._running

    def latest(self) -> dict | None:
        with self._lock:
            return dict(self._latest) if self._latest else None

    def pending(self) -> int:
        try:
            return pending_count(self.engine, Path(self.root_getter()))
        except (OSError, ValueError, sa.exc.SQLAlchemyError):
            return 0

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
            self._latest = {
                "run_id": uuid4().hex, "state": "running", "reason": None,
                "started_at": datetime.now(UTC).isoformat(), "finished_at": None,
                "target_count": None, "migrated": 0, "skipped": 0,
                "bytes_total": None, "bytes_done": 0, "skipped_items": [],
            }
            run_id = self._latest["run_id"]
        threading.Thread(target=self._run, args=(run_id,), name="storage-migration", daemon=True).start()
        self.events.notify("system")
        return self.latest()

    def _update(self, **values) -> None:
        with self._lock:
            if self._latest:
                self._latest.update(values)
        self.events.notify("system")

    def _candidates(self, root: Path) -> tuple[list[str], int]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                sa.select(segments.c.session_id, sessions.c.ended_at, segments.c.size_bytes,
                          *(segments.c[c] for c, _, _ in FILE_COLUMNS))
                .join(sessions, sessions.c.id == segments.c.session_id)
                .where(sessions.c.ended_at.is_not(None), sessions.c.origin != EXTERNAL_ORIGIN)
                .order_by(sessions.c.ended_at.asc())
            ).all()
        order: list[str] = []
        total = 0
        for row in rows:
            outside = [value for value in row[3:] if _outside(value, root)]
            if not outside:
                continue
            if row[0] not in order:
                order.append(row[0])
            for value in outside:
                try:
                    total += Path(value).stat().st_size
                except OSError:
                    pass
        return order, total

    def _run(self, run_id: str) -> None:
        state, reason = "completed", None
        try:
            if (self.control / RESTORE_MARKER).exists() or (self.control / "restore.json").exists():
                raise Skip("未完了の復元処理があるため移行できません")
            root = checked_local_path(Path(self.root_getter()))
            if not root.is_dir() or not volume_mounted(root):
                raise Skip("新しい保存先を使用できません")
            order, total = self._candidates(root)
            minimum = math.ceil(float(self.settings["storage"]["min_free_gib"]) * 1024**3)
            root_volume = root.stat().st_dev
            cross = 0
            for raw in self._source_files(order, root):
                try:
                    if file_identity(raw)[0] != root_volume:
                        cross += raw.stat().st_size
                except (OSError, ValueError):
                    pass
            if cross and shutil.disk_usage(root).free < cross + minimum:
                raise Skip("新しい保存先の空き容量が足りません")
            self._update(target_count=len(order), bytes_total=total)
            for session_id in order:
                if self._cancel.is_set():
                    state = "cancelled"
                    break
                try:
                    migrate_session(
                        self.engine, self.control, root, session_id,
                        active=set(self.recorder.active), progress=self._progress,
                    )
                    with self._lock:
                        self._latest["migrated"] += 1
                except RollbackIncomplete as exc:
                    logger.warning("storage migration stopped session=%s: %s", session_id, exc)
                    state, reason = "failed", _migration_reason(exc)
                    break
                except (Skip, OSError, ValueError, RuntimeError) as exc:
                    logger.warning("storage migration skipped session=%s: %s", session_id, exc)
                    with self._lock:
                        self._latest["skipped"] += 1
                        if len(self._latest["skipped_items"]) < 50:
                            self._latest["skipped_items"].append(
                                {"session_id": session_id, "reason": _migration_reason(exc)},
                            )
                self.events.notify("system", "history")
        except Skip as exc:
            state, reason = "failed", _migration_reason(exc)
        except Exception as exc:  # 予期しない失敗も結果に残し、スレッドを落とさない
            logger.exception("storage migration failed")
            state, reason = "failed", _migration_reason(exc)
        finally:
            with self._lock:
                if self._latest and self._latest["run_id"] == run_id:
                    self._latest.update(state=state, reason=reason, finished_at=datetime.now(UTC).isoformat())
                self._running = False
            self.events.notify("system", "history")

    def _source_files(self, order: list[str], root: Path):
        if not order:
            return []
        with self.engine.connect() as conn:
            rows = conn.execute(
                sa.select(*(segments.c[c] for c, _, _ in FILE_COLUMNS)).where(segments.c.session_id.in_(order))
            ).all()
        return [Path(value) for row in rows for value in row if _outside(value, root)]

    def _progress(self, size: int) -> None:
        with self._lock:
            if self._latest:
                self._latest["bytes_done"] += size
        self.events.notify("system")
