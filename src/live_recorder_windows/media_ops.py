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
    move_owned,
    publish_new,
    remove_owned,
    session_work_lock,
    volume_mounted,
)

logger = logging.getLogger("live_recorder_windows")
PREFIX = "subtitle_replace:"
LAYOUT_PREFIX = "ass_layout:"
# 動画と同名の `.ass` は、拡張ASSがあれば拡張ASS、無ければ標準ASSが使う。
# 拡張ASSがある間の標準ASSは `_normal.ass`。`_extended.ass` は旧名で、次の拡張ASS操作時に移行する。
SUFFIXES = {
    "srt": ("_comment.srt",), "speech": ("_speech.srt",),
    "ass": (".ass", "_normal.ass"), "extended_ass": (".ass", "_extended.ass"),
}


def ass_names(video: Path) -> tuple[Path, Path, Path]:
    """動画と同名のASS・拡張ASSがある間の標準ASS・旧名の拡張ASS。"""
    return (
        video.with_name(video.stem + ".ass"),
        video.with_name(video.stem + "_normal.ass"),
        video.with_name(video.stem + "_extended.ass"),
    )


def standard_ass_target(seg) -> Path:
    """標準ASSの書込先。既存の管理名を保ち、新規は拡張ASSが動画同名を使っていれば `_normal.ass`。"""
    main, normal, _ = ass_names(Path(seg.path))
    if seg.ass_path and Path(seg.ass_path) in (main, normal):
        return Path(seg.ass_path)
    if seg.extended_ass_path and Path(seg.extended_ass_path) == main:
        return normal
    return main


def mark_ass_layout(engine, segment_id: str) -> None:
    """2つのASSの名前を入れ替える前に記録し、中断時は次回照合で整える。"""
    key = LAYOUT_PREFIX + segment_id
    with engine.begin() as connection:
        if connection.scalar(sa.select(app_state.c.key).where(app_state.c.key == key)) is None:
            connection.execute(app_state.insert().values(key=key, value="1"))


def move_ass(engine, segment_id: str, kind: str, source: Path, destination: Path, identity: tuple[int, int]) -> None:
    """照合済みのASSを同じフォルダ内の別名へ移し、DBの管理パスを合わせる。"""
    move_owned(checked_local_path(source), checked_local_path(destination), identity)
    _record_ass_path(engine, segment_id, kind, source, destination)


def _record_ass_path(engine, segment_id: str, kind: str, source: Path, destination: Path) -> None:
    values = {kind + "_path": str(destination)}
    with engine.begin() as connection:
        if kind == "ass":
            last_good = connection.scalar(sa.select(segments.c.ass_last_good_path).where(segments.c.id == segment_id))
            if last_good and Path(last_good) == source:
                values["ass_last_good_path"] = str(destination)
        connection.execute(segments.update().where(segments.c.id == segment_id).values(**values))


def _settle_layout(engine, segment_id: str) -> None:
    """中断した名前入替えを、記録した所有世代から整える（見つからない物は動かさない）。"""
    with engine.connect() as connection:
        seg = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).first()
    if seg is None or not seg.path:
        return
    main, normal, legacy = ass_names(Path(seg.path))
    if not volume_mounted(main):
        raise ValueError("保存先ボリュームが未接続です")
    for kind, names in (("ass", (main, normal)), ("extended_ass", (main, legacy))):
        raw, volume, file_id = getattr(seg, kind + "_path"), getattr(seg, kind + "_volume_id"), getattr(seg, kind + "_file_id")
        if not raw or not volume or not file_id:
            continue
        recorded = (int(volume), int(file_id))
        if _identity_or_absent(checked_local_path(Path(raw))) == recorded:
            continue
        for candidate in names:
            if candidate != Path(raw) and _identity_or_absent(checked_local_path(candidate)) == recorded:
                _record_ass_path(engine, segment_id, kind, Path(raw), candidate)
                break
    with engine.connect() as connection:
        seg = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).one()
    extended_on_main = bool(seg.extended_ass_path) and Path(seg.extended_ass_path) == main
    if extended_on_main or not seg.ass_path or Path(seg.ass_path) != normal or not seg.ass_volume_id or not seg.ass_file_id:
        return
    recorded = (int(seg.ass_volume_id), int(seg.ass_file_id))
    if _identity_or_absent(checked_local_path(main)) is None and _identity_or_absent(checked_local_path(normal)) == recorded:
        move_ass(engine, segment_id, "ass", normal, main, recorded)


def settle_ass_layout(engine, session_id=None) -> bool:
    """記録が残る区間のASS配置を整える。置換の復旧が残る区間は先に置換側を解決する。"""
    query = sa.select(app_state.c.key, segments.c.id, segments.c.session_id).join(
        segments, app_state.c.key == LAYOUT_PREFIX + segments.c.id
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
                    pending_replace = connection.scalar(sa.select(sa.func.count()).where(
                        app_state.c.key.in_([f"{PREFIX}{row.id}:{kind}" for kind in SUFFIXES])
                    ))
                if pending_replace:
                    complete = False
                    continue
                _settle_layout(engine, row.id)
                with engine.begin() as connection:
                    connection.execute(app_state.delete().where(app_state.c.key == row.key))
            except (OSError, TypeError, ValueError):
                complete = False
                logger.warning("ASS layout held for segment %s", row.id)
    return complete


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
    return settle_ass_layout(engine, session_id) and complete
