"""「無題」で命名が固定された確定済みセッションのファイル名を、後から分かった配信タイトルへ付け直す。

利用者の明示操作だけで行い、1セッションにつき「無題」→タイトルの1回に限る（storage-spec 命名規則）。
同じフォルダ内の改名だけで、動画・字幕の実体・フォルダ・日時・区間番号・衝突回避子は変えない。

手順（session_work_lock 内）：
1. 計画：全確定区間の管理ファイル（動画・コメントSRT・音声SRT・通常ASS・拡張ASS）を所有照合し、
   旧名→新名を決める。新名・同じ語幹の字幕名が既にあれば中止する（非上書き）
2. 途中経過（control/retitle.json）に計画を書く
3. 照合済みハンドルで1件ずつ非上書きで改名する（実体IDは変わらない）
4. DBを1トランザクションで付け替える（各パス・前回正常版・命名の語幹）
5. 途中経過を消す
失敗時はDB更新前なので新名を旧名へ戻す。起動時は recover_retitle が途中経過を読み、
DB更新後なら途中経過を消すだけ、DB更新前なら新名を旧名へ戻す。
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa

from .database import broadcasts, segments, sessions
from .files import checked_local_path, file_identity, move_owned, session_work_lock, volume_mounted
from .media import UNTITLED, safe_title_component
from .media_ops import reconcile_subtitle_replacements
from .runtime import json_bytes, read_json

logger = logging.getLogger("live_recorder_windows")

JOURNAL = "retitle.json"
# 途中経過は全セッション共通の1ファイルなので、プロセス内では付け直しを直列化する。
_RETITLE_LOCK = threading.Lock()
FILE_COLUMNS = (
    ("path", "volume_id", "file_id"),
    ("srt_path", "srt_volume_id", "srt_file_id"),
    ("speech_path", "speech_volume_id", "speech_file_id"),
    ("ass_path", "ass_volume_id", "ass_file_id"),
    ("extended_ass_path", "extended_ass_volume_id", "extended_ass_file_id"),
)
LAST_GOOD_COLUMNS = ("speech_last_good_path", "ass_last_good_path")
_BUSY = {"pending", "running", "publishing"}
_SUBTITLE_STATES = ("srt_state", "speech_state", "ass_state", "extended_ass_state")


class RetitleRefused(ValueError):
    """付け直しできない（理由は利用者向けの文）。code が not_applicable なら付け直しの対象外（表示しない）。"""

    def __init__(self, message: str, code: str = "blocked"):
        super().__init__(message)
        self.code = code


def _journal_path(control: Path) -> Path:
    return checked_local_path(control / JOURNAL)


def _write_journal(control: Path, value: dict | None) -> None:
    path = _journal_path(control)
    if value is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{uuid4().hex[:12]}.pending")
    with temporary.open("wb") as stream:
        stream.write(json_bytes(value))
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _untitled_prefix(stem: str | None, platform: str) -> str | None:
    """命名の語幹がタイトル部分「無題」で終わるときだけ、その前（タイトル直前まで）を返す。"""
    marker = f"_{platform}_{UNTITLED}"
    if not stem or not stem.endswith(marker):
        return None
    return stem[: -len(UNTITLED)]


def plan_retitle(engine, session_id: str, *, active_ids: set[str], busy: bool = False) -> dict:
    """付け直しの計画を作る（ファイルは変えない）。できなければ RetitleRefused。"""
    with engine.connect() as connection:
        row = connection.execute(
            sa.select(sessions, broadcasts.c.platform, broadcasts.c.title.label("broadcast_title"))
            .select_from(sessions.join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
            .where(sessions.c.id == session_id)
        ).mappings().first()
        if row is None:
            raise LookupError("対象のセッションが見つかりません")
        parts = connection.execute(
            sa.select(segments).where(segments.c.session_id == session_id).order_by(segments.c.segment_no)
        ).mappings().all()
    if session_id in active_ids or row["ended_at"] is None or row["converged_at"] is None:
        raise RetitleRefused("取得が終わって確定したセッションだけ付け直せます")
    if busy:
        raise RetitleRefused("保存先の移行などの保守処理が動いているため、終わってから操作してください")
    prefix = _untitled_prefix(row["naming_stem"], row["platform"])
    if prefix is None:
        raise RetitleRefused("ファイル名が「無題」で決まったセッションではありません", "not_applicable")
    title = (row["broadcast_title"] or "").strip()
    if not title:
        raise RetitleRefused("配信タイトルがまだ分かっていません", "not_applicable")
    folder = checked_local_path(Path(row["naming_directory"])) if row["naming_directory"] else None
    if folder is None or not volume_mounted(folder):
        raise RetitleRefused("保存先のフォルダを確認できません（ドライブ未接続など）")
    safe = safe_title_component(title, prefix, folder=folder)
    if safe == UNTITLED:
        raise RetitleRefused("配信タイトルにファイル名へ使える文字がありません")
    old_stem, new_stem = row["naming_stem"], prefix + safe
    files: list[dict] = []
    for part in parts:
        if part["state"] in _BUSY:
            raise RetitleRefused("確定処理中の区間があるため、終わってから操作してください")
        if any(part[column] in _BUSY for column in _SUBTITLE_STATES):
            raise RetitleRefused("字幕を処理中の区間があるため、終わってから操作してください")
        if part["state"] != "valid" or not part["path"]:
            continue
        video = checked_local_path(Path(part["path"]))
        if not video.stem.startswith(old_stem):
            raise RetitleRefused(f"動画の名前が命名と一致しません（{video.name}）")
        new_video_stem = new_stem + video.stem[len(old_stem):]
        for path_col, vol_col, fid_col in FILE_COLUMNS:
            raw = part[path_col]
            if not raw:
                continue
            source = checked_local_path(Path(raw))
            if source.parent != video.parent or not source.name.startswith(video.stem):
                raise RetitleRefused(f"管理ファイルの置き場所が想定と違います（{source.name}）")
            if not part[vol_col] or not part[fid_col]:
                raise RetitleRefused(f"管理ファイルの所有を確認できません（{source.name}）")
            expected = (int(part[vol_col]), int(part[fid_col]))
            try:
                if file_identity(source) != expected:
                    raise RetitleRefused(f"管理ファイルが外部で置き換えられています（{source.name}）")
            except FileNotFoundError:
                raise RetitleRefused(f"管理ファイルが見つかりません（{source.name}）") from None
            destination = source.with_name(new_video_stem + source.name[len(video.stem):])
            files.append({
                "segment_id": part["id"], "column": path_col, "src": str(source), "dst": str(destination),
                "id": list(expected),
            })
        # 同じ語幹の字幕名（管理外の残置を含む）が新名側に一つでもあれば、上書きの恐れがあるため中止する。
        for suffix in (video.suffix, "_comment.srt", "_speech.srt", ".ass", "_normal.ass", "_extended.ass"):
            candidate = video.with_name(new_video_stem + suffix)
            if candidate.exists():
                raise RetitleRefused(f"新しい名前のファイルが既にあります（{candidate.name}）")
    if not files:
        raise RetitleRefused("付け直す確定済みのファイルがありません")
    if len({item["dst"].casefold() for item in files}) != len(files):
        raise RetitleRefused("新しい名前が重複します")
    return {
        "session_id": session_id, "old_stem": old_stem, "new_stem": new_stem, "title": title,
        "folder": str(folder), "files": files,
    }


def _commit(engine, plan: dict) -> None:
    renamed = {item["src"]: item["dst"] for item in plan["files"]}
    with engine.begin() as connection:
        by_segment: dict[str, list[dict]] = {}
        for item in plan["files"]:
            by_segment.setdefault(item["segment_id"], []).append(item)
        for segment_id, items in by_segment.items():
            row = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).first()
            if row is None:
                raise RuntimeError("付け直し中に区間の記録が削除されました")
            values: dict = {}
            for item in items:
                if getattr(row, item["column"]) != item["src"]:
                    raise RuntimeError("付け直し中に区間の記録が変更されました")
                values[item["column"]] = item["dst"]
            for column in LAST_GOOD_COLUMNS:
                current = getattr(row, column)
                if current in renamed:
                    values[column] = renamed[current]
            connection.execute(segments.update().where(segments.c.id == segment_id).values(**values))
        updated = connection.execute(
            sessions.update().where(sessions.c.id == plan["session_id"], sessions.c.naming_stem == plan["old_stem"])
            .values(naming_stem=plan["new_stem"])
        )
        if updated.rowcount != 1:
            raise RuntimeError("付け直し中にセッションの命名が変更されました")


def _rollback(plan: dict) -> list[str]:
    """DB更新前の状態へ戻す。戻せなかったファイル名を返す（照合できない物は動かさない）。"""
    stuck: list[str] = []
    for item in reversed(plan["files"]):
        source, destination, expected = Path(item["src"]), Path(item["dst"]), tuple(item["id"])
        try:
            if not source.exists() and destination.exists() and file_identity(destination) == expected:
                move_owned(destination, source, expected)
        except (OSError, ValueError) as exc:
            stuck.append(destination.name)
            logger.warning("retitle rollback incomplete session=%s file=%s: %s", plan["session_id"], destination.name, exc)
    return stuck


def _committed_in_db(engine, plan: dict) -> bool:
    with engine.connect() as connection:
        stem = connection.scalar(sa.select(sessions.c.naming_stem).where(sessions.c.id == plan["session_id"]))
    return stem == plan["new_stem"]


def retitle_session(engine, control: Path, session_id: str, *, active_ids: set[str], busy: bool = False) -> dict:
    """付け直しを実行し、結果（新旧の語幹と改名したファイル数）を返す。"""
    with _RETITLE_LOCK, session_work_lock(session_id):
        if not reconcile_subtitle_replacements(engine, session_id):
            raise RetitleRefused("字幕の置き換えが途中のまま残っているため、照合が終わってから操作してください")
        if _journal_path(control).exists():
            raise RetitleRefused("前回の付け直しの途中経過が残っています。再起動して復旧してから操作してください")
        plan = plan_retitle(engine, session_id, active_ids=active_ids, busy=busy)
        plan["phase"] = "renaming"
        _write_journal(control, plan)
        try:
            for item in plan["files"]:
                move_owned(Path(item["src"]), Path(item["dst"]), tuple(item["id"]))
            _commit(engine, plan)
        except BaseException as exc:
            stuck = _rollback(plan)
            if stuck:
                # 途中経過は残す（起動時復旧が続きを試す）。呼び出し側が文言を変えられるよう印を付ける。
                exc.retitle_rollback_incomplete = True  # type: ignore[attr-defined]
            else:
                _write_journal(control, None)
            raise
        _write_journal(control, None)
    logger.info(
        "session retitled session_id=%s files=%d", session_id, len(plan["files"]),
    )
    return {"session_id": session_id, "old_stem": plan["old_stem"], "new_stem": plan["new_stem"],
            "renamed_files": len(plan["files"])}


def recover_retitle(engine, control: Path) -> str | None:
    """起動時に前回の途中経過を片付ける。行った処理（completed / rolled_back）を返す。"""
    try:
        path = _journal_path(control)
        if not path.is_file():
            return None
        plan = read_json(path)
    except (OSError, ValueError) as exc:
        logger.warning("retitle journal unreadable: %s", exc)
        return None
    if not isinstance(plan, dict) or not plan.get("files"):
        _write_journal(control, None)
        return None
    if _committed_in_db(engine, plan):
        _write_journal(control, None)
        logger.info("retitle completed after restart session=%s", plan.get("session_id"))
        return "completed"
    if _rollback(plan):
        return None  # 照合できない物が残る。途中経過を残して次回も試す
    _write_journal(control, None)
    logger.info("retitle rolled back after restart session=%s", plan.get("session_id"))
    return "rolled_back"
