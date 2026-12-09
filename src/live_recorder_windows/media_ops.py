"""Durable subtitle replacement records in the existing SQLite operation state."""

import json
import logging
import os
import tempfile
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa

from .database import app_state, segments
from .files import (
    checked_local_path,
    file_identity,
    publish_new,
    remove_owned,
    session_work_lock,
    volume_mounted,
)

logger = logging.getLogger("live_recorder_windows")
PREFIX = "subtitle_replace:"
# 動画と同名の `.ass` は単一ASS成果物（標準＝フォールバック／拡張）で共用する。
# `_extended.ass` は旧名からの移行用としてのみ置換照合で許可する。
SUFFIXES = {
    "srt": ("_comment.srt",), "speech": ("_speech.srt",),
    "ass": (".ass", "_extended.ass"),
}


def ass_target(video: Path) -> Path:
    """動画と同名の単一ASS出力先（`.ass`）。"""
    return video.with_name(video.stem + ".ass")


def reserve_subtitle_replacement(engine, segment_id, kind, target, temporary, old_id, new_id) -> Path:
    parked = target.with_name(f".{uuid4().hex}.replaced")
    with engine.begin() as connection:
        connection.execute(app_state.insert().values(
            key=f"{PREFIX}{segment_id}:{kind}",
            value=json.dumps({
                "target": str(target), "temporary": str(temporary), "parked": str(parked),
                "old": old_id, "new": new_id,
            }),
        ))
    return parked


def publish_initial_subtitle(engine, segment_id, kind, target: Path, content: bytes) -> tuple[int, int]:
    target = checked_local_path(target)
    handle, name = tempfile.mkstemp(dir=target.parent, prefix=".subtitle-", suffix=".part")
    temporary = Path(name)
    reserved = False
    identity = None
    try:
        with os.fdopen(handle, "wb") as stream:
            info = os.fstat(stream.fileno())
            identity = (info.st_dev, info.st_ino)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        reserve_subtitle_replacement(engine, segment_id, kind, target, temporary, None, identity)
        reserved = True
        publish_new(temporary, target, expected_id=identity)
        return identity
    finally:
        if not reserved and identity:
            try:
                remove_owned(temporary, identity)
            except (OSError, ValueError):
                pass


def _identity_or_absent(path):
    try:
        return file_identity(path)
    except FileNotFoundError:
        return None


def reconcile_subtitle_replacements(engine, session_id=None) -> bool:
    """Keep the DB-committed generation, or restore the old one without replacing an unknown file."""
    query = sa.select(app_state, segments).join(
        segments, app_state.c.key.in_([PREFIX + segments.c.id + ":" + kind for kind in SUFFIXES])
    )
    if session_id is not None:
        query = query.where(segments.c.session_id == session_id)
    with engine.connect() as connection:
        rows = connection.execute(query).all()
    complete = True
    for row in rows:
        with session_work_lock(row.session_id):
            try:
                with engine.connect() as connection:
                    raw = connection.scalar(sa.select(app_state.c.value).where(app_state.c.key == row.key))
                    seg = connection.execute(sa.select(segments).where(segments.c.id == row.id)).one()
                if raw is None:
                    continue
                kind = row.key.rsplit(":", 1)[-1]
                op = json.loads(raw)
                target, temporary, parked = (checked_local_path(Path(op[key])) for key in ("target", "temporary", "parked"))
                video = checked_local_path(Path(seg.path))
                expected_names = {video.stem + suffix for suffix in SUFFIXES[kind]}
                if kind == "srt" and getattr(seg, "srt_path") == str(target):
                    expected_names.add(target.name)
                if (target.parent != video.parent or target.name not in expected_names
                        or temporary.parent != target.parent or parked.parent != target.parent
                        or len({target, temporary, parked}) != 3 or not volume_mounted(target)):
                    raise ValueError("字幕置換の保存先を確認できません")
                old, new = tuple(op["old"]) if op["old"] else None, tuple(op["new"])
                volume, file_id = getattr(seg, kind + "_volume_id"), getattr(seg, kind + "_file_id")
                recorded = (int(volume), int(file_id)) if volume and file_id else None
                current = _identity_or_absent(target)
                previous = _identity_or_absent(parked)
                candidate = _identity_or_absent(temporary)
                if recorded == new and current == new:
                    if previous is not None:
                        if old is None:
                            raise ValueError("字幕の退避先に管理外ファイルがあります")
                        remove_owned(parked, old)
                elif old is None and recorded is None and previous is None:
                    if current == new:
                        remove_owned(target, new)
                elif recorded == old:
                    if current != old and previous == old and current in (None, new):
                        if current == new:
                            publish_new(target, temporary, expected_id=new)
                            candidate = new
                        publish_new(parked, target, expected_id=old)
                    elif current != old or previous is not None:
                        raise ValueError("字幕を復旧するための所有世代を確認できません")
                else:
                    raise ValueError("公開済み字幕の所有世代を確認できません")
                if candidate is not None:
                    remove_owned(temporary, new)
                with engine.begin() as connection:
                    connection.execute(app_state.delete().where(app_state.c.key == row.key))
            except (OSError, TypeError, ValueError):
                complete = False
                logger.warning("subtitle replacement held for segment %s", row.id)
    return complete
