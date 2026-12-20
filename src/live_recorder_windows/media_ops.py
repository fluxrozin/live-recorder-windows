"""Durable subtitle replacement records in the existing SQLite operation state."""

import hashlib
import json
import logging
import os
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa

from .database import app_state, segments
from .files import (
    checked_local_path,
    file_failure_reason,
    file_identity,
    move_owned,
    owned_content_id,
    pin_media_directory,
    pin_media_input,
    publish_new,
    remove_owned,
    session_work_lock,
    volume_mounted,
)

logger = logging.getLogger("live_recorder_windows")
PREFIX = "subtitle_replace:"
# 移行0011が残した旧2ファイル構成の情報。照合が済むまで残す。
LEGACY_PREFIX = "ass_legacy:"  # 旧標準ASSの [パス, volume_id, file_id]
LAYOUT_PREFIX = "ass_layout:"  # 名前の入れ替えが途中だった区間
# 旧ASSの片付けを保留している原因（区間ID → 利用者向けの短い説明）。直近の照合の結果だけを持つ。
_legacy_holds: dict[str, str] = {}
LEGACY_HOLD_NOTE = "旧ASSの片付け待ちです"  # 区間のエラー欄に残す文言の先頭。片付いたら消す
# 動画と同名の `.ass` は単一ASS成果物（標準＝フォールバック／拡張）で共用する。
# `_extended.ass` は旧名からの移行用としてのみ置換照合で許可する。
SUFFIXES = {
    "srt": ("_comment.srt",), "speech": ("_speech.srt",),
    "ass": (".ass", "_extended.ass"),
}


def ass_target(video: Path) -> Path:
    """動画と同名の単一ASS出力先（`.ass`）。"""
    return video.with_name(video.stem + ".ass")


def subtitle_content_id(content: bytes) -> tuple[int, str]:
    """書込後のパスから取り直さず、生成時のバイト列を照合元にする。"""
    return len(content), hashlib.sha256(content).hexdigest()


def reserve_subtitle_replacement(
    engine, segment_id, kind, target, temporary, old_id, new_id, *, content: bytes, missing_id=None, parked=None,
) -> Path:
    old_content = None
    if old_id is not None:
        try:
            old_content = owned_content_id(parked or target, old_id)
        except FileNotFoundError:
            if parked is None:  # 旧名の拡張ASSは既に不在でも再出力できる。
                raise
    if parked is None:
        parked = target.with_name(f".{uuid4().hex}.replaced")
    with engine.begin() as connection:
        connection.execute(app_state.insert().values(
            key=f"{PREFIX}{segment_id}:{kind}",
            value=json.dumps({
                "target": str(target), "temporary": str(temporary), "parked": str(parked),
                "old": old_id, "new": new_id, "missing": missing_id,
                "old_content": old_content, "new_content": subtitle_content_id(content),
            }),
        ))
    return parked


def publish_initial_subtitle(
    engine, segment_id, kind, target: Path, content: bytes, *, missing_id=None, legacy_id=None,
) -> tuple[int, int]:
    target = checked_local_path(target)
    parked = target.with_name(target.stem + "_extended.ass") if legacy_id else None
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
        # 再出力で元ファイルが消えていた場合は、退避する実体とDBに残る世代を区別する。
        # 旧名の拡張ASSは動かさず、その場所を退避先として確定後の照合まで追跡する。
        reserve_subtitle_replacement(
            engine, segment_id, kind, target, temporary, legacy_id, identity, content=content, missing_id=missing_id, parked=parked,
        )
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


def pin_subtitle_source(seg, target: Path, *, allow_legacy=False):
    """動画IDのない旧記録に限り、保存先を固定して字幕の実体で照合する。"""
    if not seg.path:
        raise ValueError("元の動画の所有情報を確認できません")
    video = checked_local_path(Path(seg.path))
    if target.parent != video.parent or not volume_mounted(video):
        raise ValueError("元の動画と保存先を確認できません")
    if seg.volume_id and seg.file_id:
        return pin_media_input(video, (int(seg.volume_id), int(seg.file_id)))
    if allow_legacy and not seg.volume_id and not seg.file_id:
        return pin_media_directory(video.parent)
    raise ValueError("元の動画の所有情報を確認できません")


@contextmanager
def _stable_subtitles(seg, *paths: Path, allow_legacy=False):
    """退避中の不在と復帰後の動画を組み合わせない。確定まで同じ保存先を保持する。"""
    before = tuple(map(_identity_or_absent, paths))
    with pin_subtitle_source(seg, paths[0], allow_legacy=allow_legacy):
        if tuple(map(_identity_or_absent, paths)) != before:
            raise ValueError("照合中に字幕の保存先または実体が変わりました")
        yield before


@contextmanager
def deleting_owned_ass(seg):
    """セッション排他内で標準・拡張ASSを削除する。既に不在でも元動画の照合を要する。"""
    if not seg.ass_path:
        yield
        return
    if not seg.ass_volume_id or not seg.ass_file_id or not seg.path:
        raise ValueError("ASSの所有情報を確認できません")
    target = checked_local_path(Path(seg.ass_path))
    if target.name not in {Path(seg.path).stem + suffix for suffix in SUFFIXES["ass"]}:
        raise ValueError("録画に対応するASSの保存先を確認できません")
    with _stable_subtitles(seg, target) as (current,):
        if current is not None:
            expected = (int(seg.ass_volume_id), int(seg.ass_file_id))
            if current != expected:
                raise ValueError("ASSファイルの所有・世代を確認できないため削除しません")
            remove_owned(target, expected)
        yield


def srt_generation(segment, kind: str) -> str | None:
    """確認した区間・種別・保存先・ファイル世代を照合する。パスは画面に渡さない。"""
    if kind not in ("srt", "speech"):
        raise ValueError("SRTの種別が不正です")
    row = getattr(segment, "_mapping", segment)
    identity = [row[kind + suffix] for suffix in ("_path", "_volume_id", "_file_id")]
    if not all(identity):
        return None
    saved = row["srt_saved_at" if kind == "srt" else "speech_srt_saved_at"]
    return hashlib.sha256(json.dumps([row["id"], kind, *identity, saved]).encode()).hexdigest()


def _finish_srt_delete(engine, seg, kind, generation):
    """中断後は削除を再実行せず、同じ世代の不在が確定したときだけ出力情報を消す。"""
    if not generation or generation != srt_generation(seg, kind):
        raise ValueError("削除対象の字幕が変更されました")
    path = checked_local_path(Path(getattr(seg, kind + "_path")))
    with _stable_subtitles(seg, path) as (current,), engine.begin() as conn:
        absent = current is None
        if absent:
            if kind == "srt":
                values = dict(srt_path=None, srt_volume_id=None, srt_file_id=None, srt_saved_at=None,
                              srt_state="unexported", srt_updated_at=None, srt_error=None)
            else:
                values = dict(speech_path=None, speech_volume_id=None, speech_file_id=None, speech_srt_saved_at=None,
                              speech_export_state="unexported", speech_last_good_path=None)
            conn.execute(segments.update().where(segments.c.id == seg.id).values(**values))
        conn.execute(app_state.delete().where(app_state.c.key == f"{PREFIX}{seg.id}:{kind}"))
    return absent


def delete_owned_srt(engine, seg, kind: str, generation: str, root: Path) -> bool:
    """セッション排他内で呼ぶ。戻り値はファイルを今回削除したかどうか。"""
    if not generation or generation != srt_generation(seg, kind):
        raise ValueError("SRTの出力状態が変わりました。最新の表示で確認してください")
    video = checked_local_path(Path(seg.path))
    target = checked_local_path(Path(getattr(seg, kind + "_path")))
    if not video.is_relative_to(checked_local_path(root)) or target != video.with_name(video.stem + SUFFIXES[kind][0]):
        raise ValueError("録画に対応するSRTの保存先を確認できません")
    with _stable_subtitles(seg, target) as (current,):
        return _delete_srt(engine, seg, kind, generation, target, current)


def _delete_srt(engine, seg, kind, generation, target, current):
    expected = (int(getattr(seg, kind + "_volume_id")), int(getattr(seg, kind + "_file_id")))
    if current is not None and current != expected:
        raise ValueError("別のファイルに差し替わっているため削除できません")
    with engine.begin() as conn:
        conn.execute(app_state.insert().values(
            key=f"{PREFIX}{seg.id}:{kind}",
            value=json.dumps({"delete": generation, "target": str(target)}),
        ))
    if current is not None:
        try:
            remove_owned(target, expected)
        except (OSError, ValueError):
            # 使用中などの通常の失敗では、残存を確認して操作記録だけ解除する。
            if not _finish_srt_delete(engine, seg, kind, generation):
                raise
            return False
    if not _finish_srt_delete(engine, seg, kind, generation):
        raise ValueError("SRTの削除を確認できません。最新の表示で確認してください")
    return current is not None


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
        with session_work_lock(row.session_id), ExitStack() as pins:
            try:
                with engine.connect() as connection:
                    raw = connection.scalar(sa.select(app_state.c.value).where(app_state.c.key == row.key))
                    seg = connection.execute(sa.select(segments).where(segments.c.id == row.id)).first()
                if raw is None:
                    continue
                if seg is None:  # 一覧を読んだ後に区間が削除された
                    with engine.begin() as connection:
                        connection.execute(app_state.delete().where(app_state.c.key == row.key))
                    continue
                kind = row.key.rsplit(":", 1)[-1]
                op = json.loads(raw)
                if "delete" in op:
                    _finish_srt_delete(engine, seg, kind, op["delete"])
                    continue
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
                old_content = tuple(op["old_content"]) if op.get("old_content") is not None else None
                new_content = tuple(op["new_content"]) if op.get("new_content") is not None else None
                missing = tuple(op["missing"]) if op.get("missing") else None
                volume, file_id = getattr(seg, kind + "_volume_id"), getattr(seg, kind + "_file_id")
                recorded = (int(volume), int(file_id)) if volume and file_id else None
                current, previous, candidate = pins.enter_context(
                    _stable_subtitles(seg, target, parked, temporary, allow_legacy=True)
                )
                migrating = kind == "ass" and target == ass_target(video) and parked == video.with_name(video.stem + "_extended.ass")
                if migrating and (not old or previous not in (None, old)):
                    raise ValueError("旧名の拡張ASSの所有世代を確認できません")
                # 旧形式の記録で内容を推測して改名・削除しない。
                if new_content is None and (current == new or candidate is not None):
                    raise ValueError("新版の字幕の内容を確認できません")
                if previous is not None and old_content is None:
                    raise ValueError("退避した字幕の内容を確認できません")
                if recorded == new and current == new:
                    if Path(getattr(seg, kind + "_path")) != target or candidate is not None:
                        raise ValueError("公開済み字幕の保存先を確認できません")
                    pins.enter_context(pin_media_input(target, new, expected_content=new_content))
                    if previous is not None:
                        if old is None:
                            raise ValueError("字幕の退避先に管理外ファイルがあります")
                        remove_owned(parked, old, expected_content=old_content)
                elif migrating:
                    # 旧名は移動しない。予約時から不在と記録できた場合だけ固定を省く。
                    if recorded != old or Path(seg.ass_path) != parked:
                        raise ValueError("拡張ASSの名前移行を確認できません")
                    if "old_content" not in op:
                        raise ValueError("旧名の拡張ASSの予約時の状態を確認できません")
                    if old_content is not None:
                        pins.enter_context(pin_media_input(parked, old, expected_content=old_content))
                    if current == new:
                        remove_owned(target, new, expected_content=new_content)
                elif old is None and recorded == missing and previous is None:
                    if missing and Path(getattr(seg, kind + "_path")) != target:
                        raise ValueError("再出力前の字幕の保存先を確認できません")
                    if current == new:
                        remove_owned(target, new, expected_content=new_content)
                    elif not seg.volume_id or not seg.file_id:
                        raise ValueError("元の動画の所有情報を確認できません")
                elif old is not None and recorded == old:
                    if old_content is None or Path(getattr(seg, kind + "_path")) != target:
                        raise ValueError("置換前の字幕の保存先または内容を確認できません")
                    if current != old and previous == old and current in (None, new):
                        if current == new:
                            publish_new(target, temporary, expected_id=new, expected_content=new_content)
                            candidate = new
                        publish_new(parked, target, expected_id=old, expected_content=old_content)
                    elif current != old or previous is not None:
                        raise ValueError("字幕を復旧するための所有世代を確認できません")
                    # 退避前の中断でも復元後でも、新版の回収と記録解除まで旧版を保持する。
                    pins.enter_context(pin_media_input(target, old, expected_content=old_content))
                else:
                    raise ValueError("公開済み字幕の所有世代を確認できません")
                if candidate is not None:
                    remove_owned(temporary, new, expected_content=new_content)
                with engine.begin() as connection:
                    connection.execute(app_state.delete().where(app_state.c.key == row.key))
            except (OSError, TypeError, ValueError):
                complete = False
                logger.warning("subtitle replacement held for segment %s", row.id)
    return settle_legacy_ass(engine, session_id) and complete


def legacy_ass_files(engine) -> list[tuple[str, Path, tuple[int, int]]]:
    """まだ片付いていない旧標準ASSの (区間ID, 記録したパス, 所有世代)。容量集計と読取照合に含める。"""
    with engine.connect() as connection:
        rows = connection.execute(
            sa.select(app_state.c.key, app_state.c.value).where(app_state.c.key.like(LEGACY_PREFIX + "%"))
        ).all()
    files = []
    for row in rows:
        path, volume, file_id = json.loads(row.value)
        files.append((row.key.removeprefix(LEGACY_PREFIX), Path(path), (int(volume), int(file_id))))
    return files


def settle_legacy_ass(engine, session_id=None) -> bool:
    """旧2ファイル構成の残りを整える。所有世代が一致する物だけを動かし・消し、照合できなければ記録を残す。"""
    _drop_orphan_legacy_records(engine)
    query = sa.select(segments.c.id, segments.c.session_id).where(sa.exists().where(
        app_state.c.key.in_([LEGACY_PREFIX + segments.c.id, LAYOUT_PREFIX + segments.c.id])
    ))
    if session_id is not None:
        query = query.where(segments.c.session_id == session_id)
    with engine.connect() as connection:
        rows = connection.execute(query).all()
    complete = True
    for row in rows:
        with session_work_lock(row.session_id):
            try:
                with engine.connect() as connection:
                    # 置換の復旧が残る区間は、そちらを先に解決する
                    pending = connection.scalar(sa.select(sa.func.count()).where(
                        app_state.c.key.in_([f"{PREFIX}{row.id}:{kind}" for kind in SUFFIXES])
                    ))
                if pending:
                    _legacy_holds.pop(row.id, None)  # 保留の原因は置換の側にある
                    complete = False
                    continue
                _settle_legacy_segment(engine, row.id)
                _legacy_holds.pop(row.id, None)
            except (OSError, TypeError, ValueError) as error:
                _legacy_holds[row.id] = _hold_cause(error)
                complete = False
                logger.warning("legacy ASS held for segment %s", row.id)
    _clear_resolved_hold_notes(engine, session_id)
    return complete


def _clear_resolved_hold_notes(engine, session_id=None) -> None:
    """旧ASSの記録が残っていないセッションから、片付け待ちの文言を消す（ほかの理由は残す）。"""
    held_sessions = sa.select(segments.c.session_id).where(sa.exists().where(
        app_state.c.key.in_([LEGACY_PREFIX + segments.c.id, LAYOUT_PREFIX + segments.c.id])
    ))
    for column in (segments.c.ass_error, segments.c.speech_error):
        stale = sa.and_(column.startswith(LEGACY_HOLD_NOTE), segments.c.session_id.not_in(held_sessions))
        if session_id is not None:
            stale = sa.and_(stale, segments.c.session_id == session_id)
        with engine.connect() as connection:
            ids = connection.scalars(sa.select(segments.c.id).where(stale)).all()
        if ids:
            with engine.begin() as connection:
                connection.execute(segments.update().where(segments.c.id.in_(ids), stale).values({column: None}))


def _drop_orphan_legacy_records(engine) -> None:
    """区間が無くなった旧ASSの記録を消す（ファイルには触れない）。"""
    orphaned = sa.or_(*(
        sa.and_(
            app_state.c.key.startswith(prefix, autoescape=True),
            sa.func.substr(app_state.c.key, len(prefix) + 1).not_in(sa.select(segments.c.id)),
        )
        for prefix in (LEGACY_PREFIX, LAYOUT_PREFIX)
    ))
    with engine.connect() as connection:
        keys = connection.scalars(sa.select(app_state.c.key).where(orphaned)).all()
    if keys:
        with engine.begin() as connection:
            connection.execute(app_state.delete().where(app_state.c.key.in_(keys)))


def _hold_cause(error: Exception) -> str:
    if isinstance(error, OSError):
        return "ファイルを操作できません（使用中など）"
    if isinstance(error, json.JSONDecodeError) or not isinstance(error, ValueError):
        return "記録の状態を確認できません"
    cause = str(error).split(": ")[0]  # 後ろに付くパスは画面に出さない
    return file_failure_reason(ValueError(cause), fallback="記録の状態を確認できません")


def subtitle_hold_message(engine, session_id: str, default: str) -> str:
    """照合が保留になったときの理由。旧ASSの片付け待ちなら原因を示し、それ以外は呼び出し側の文言。"""
    with engine.connect() as connection:
        ids = connection.scalars(sa.select(segments.c.id).where(segments.c.session_id == session_id)).all()
    causes = sorted({_legacy_holds[item] for item in ids if item in _legacy_holds})
    return f"{LEGACY_HOLD_NOTE}（理由: {'、'.join(causes)}）" if causes else default


def _settle_legacy_segment(engine, segment_id: str) -> None:
    with engine.connect() as connection:
        seg = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).first()
        raw = connection.scalar(sa.select(app_state.c.value).where(app_state.c.key == LEGACY_PREFIX + segment_id))
    if seg is None:  # 一覧を読んだ後に区間が削除された
        with engine.begin() as connection:
            connection.execute(app_state.delete().where(
                app_state.c.key.in_([LEGACY_PREFIX + segment_id, LAYOUT_PREFIX + segment_id])
            ))
        return
    video = checked_local_path(Path(seg.path))
    if not volume_mounted(video):
        raise ValueError("保存先ボリュームが未接続です")
    main = ass_target(video)
    with pin_subtitle_source(seg, main, allow_legacy=True):
        _settle_pinned_ass(engine, seg, raw, video, main)


def _settle_pinned_ass(engine, seg, raw, video, main):
    segment_id = seg.id
    normal = video.with_name(video.stem + "_normal.ass")
    names = (main, normal, video.with_name(video.stem + "_extended.ass"))

    def current_identity(path: Path) -> tuple[int, int] | None:
        try:
            return _identity_or_absent(path)
        except ValueError:
            if path.stat().st_nlink > 1:
                raise ValueError("ファイルのリンク数が2以上です") from None
            raise

    def find(recorded: str, identity: tuple[int, int]) -> Path | None:
        for candidate in dict.fromkeys((Path(recorded), *names)):
            candidate = checked_local_path(candidate)
            if not volume_mounted(candidate):
                raise ValueError("保存先ボリュームが未接続です")
            if current_identity(candidate) == identity:
                return candidate
        return None

    published = None
    matched = False
    if seg.ass_path and seg.ass_volume_id and seg.ass_file_id:
        published = int(seg.ass_volume_id), int(seg.ass_file_id)
        found = find(seg.ass_path, published)
        if found is not None:
            matched = found.parent == video.parent
            # 公開中の標準ASSが旧退避名のまま残っていれば、動画と同じ名前へ戻す
            if seg.ass_kind == "standard" and found == normal and _identity_or_absent(main) is None:
                move_owned(found, main, published)
                found = main
            if str(found) != seg.ass_path:
                values = {"ass_path": str(found)}
                if seg.ass_last_good_path == seg.ass_path:
                    values["ass_last_good_path"] = str(found)
                with engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == segment_id).values(**values))
    if raw is not None:
        path, volume, file_id = json.loads(raw)
        identity = int(volume), int(file_id)
        if identity != published:
            found = find(path, identity)
            if found is not None:
                remove_owned(found, identity)
                matched = matched or found.parent == video.parent
    # 移行前の記録で動画IDが欠けていても、同じフォルダーで管理世代を確認できればよい。
    if not matched and (not seg.volume_id or not seg.file_id):
        raise ValueError("元の動画の所有情報を確認できません")
    with engine.begin() as connection:
        connection.execute(app_state.delete().where(
            app_state.c.key.in_([LEGACY_PREFIX + segment_id, LAYOUT_PREFIX + segment_id])
        ))
