"""配信者管理・入力正規化・表示順の共通サービス（要求§5.1・§5.1.1・設計§15.2）。"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import UTC, datetime
from urllib.parse import unquote, urlsplit

import sqlalchemy as sa

from .database import app_state, streamers

MAX_INPUT_LEN = 2048
MAX_DISPLAY_NAME = 100
TIKTOK_ID = re.compile(r"[A-Za-z0-9_.]{2,24}", re.ASCII)
TWITCASTING_ID = re.compile(r"(?:[A-Za-z0-9_]{1,50}|[A-Za-z0-9_]{1,16}:[A-Za-z0-9_.-]{1,50})", re.ASCII)
FIXTURE_URL = re.compile(r"hls://http://127\.0\.0\.1:[1-9][0-9]{0,4}/[A-Za-z0-9_./-]{1,100}\.m3u8", re.ASCII)
TIKTOK_HOSTS = {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}
TWITCASTING_HOSTS = {"twitcasting.tv"}
ORDER_REV_KEY = "streamer_order_revision"
AVATAR_COLORS = ("#1f4b99", "#0f6b4c", "#7a3e12", "#6b1d4a", "#1d4e5f", "#3f3a8c", "#5c3b16", "#14362b")


def _first_grapheme(text: str) -> str:
    if not text:
        return ""
    index = 1
    while index < len(text):
        ch = text[index]
        previous = text[index - 1]
        category = unicodedata.category(ch)
        if category in {"Mn", "Me", "Mc"} or ch in {"\u200d", "\ufe0e", "\ufe0f"} or previous == "\u200d":
            index += 1
            continue
        if 0x1F3FB <= ord(ch) <= 0x1F3FF:
            index += 1
            continue
        if unicodedata.category(previous) == "So" and unicodedata.category(ch) == "So" and 0x1F1E6 <= ord(previous) <= 0x1F1FF:
            index += 1
            continue
        break
    return text[:index]


def avatar_mark(label: str | None, identity: str) -> dict[str, str]:
    """表示名の先頭書記素と、同一配信者で安定する高コントラスト色。"""
    source = (label or "").strip().lstrip("@")
    if not source:
        source = (identity or "").rsplit(":", 1)[-1].lstrip("@")
    mark = _first_grapheme(source) or "?"
    if len(mark) == 1 and mark.isascii() and mark.isalpha():
        mark = mark.upper()
    color_index = hashlib.sha256((identity or source).encode("utf-8")).digest()[0] % len(AVATAR_COLORS)
    return {"mark": mark, "color": AVATAR_COLORS[color_index], "color_index": str(color_index)}


class StreamerError(ValueError):
    def __init__(self, status: int, message: str, fields: dict[str, str] | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.fields = fields or {}


def _has_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _check_raw_input(raw: str) -> str:
    if not isinstance(raw, str):
        raise StreamerError(422, "入力が文字列ではありません")
    text = raw.strip()
    if not text or len(text) > MAX_INPUT_LEN or _has_control(text) or "\\" in text:
        raise StreamerError(422, "入力形式が不正です")
    if "%" in text:
        # Reject malformed percent-encoding or encoded path separators / traversal.
        if re.search(r"%(?![0-9A-Fa-f]{2})", text):
            raise StreamerError(422, "URLのエンコードが不正です")
        decoded = unquote(text)
        if any(tok in decoded.lower() for tok in ("/", "\\", "..")) and ("%" in text):
            # Only reject if percent-encoding itself hid a separator or traversal.
            for match in re.finditer(r"%[0-9A-Fa-f]{2}", text):
                ch = chr(int(match.group(0)[1:], 16))
                if ch in "/\\." or ord(ch) < 32:
                    raise StreamerError(422, "許可されていない文字のエンコードが含まれています")
    return text


def _validate_tiktok_id(candidate: str) -> str:
    if not TIKTOK_ID.fullmatch(candidate) or candidate in {".", ".."} or ".." in candidate:
        raise StreamerError(422, "TikTokユーザーIDの形式が不正です（2〜24文字の英数字・_・.、連続ドット不可）")
    return candidate.lower()


def _validate_twitcasting_id(candidate: str) -> str:
    if not TWITCASTING_ID.fullmatch(candidate) or ".." in candidate:
        raise StreamerError(422, "ツイキャスユーザーIDの形式が不正です（英数字・_、または c: / g: 等のプレフィックス付きID）")
    return candidate


def validate_account(platform: str, candidate: str) -> str:
    if platform == "tiktok":
        return _validate_tiktok_id(candidate)
    if platform == "twitcasting":
        return _validate_twitcasting_id(candidate)
    raise StreamerError(422, "未対応のサービスです")


def _parse_https_url(text: str, allowed_hosts: set[str]):
    parts = urlsplit(text)
    if parts.scheme != "https":
        raise StreamerError(422, "HTTPSの公式URLを指定してください")
    if parts.username or parts.password or parts.port is not None:
        raise StreamerError(422, "資格情報やポート指定付きURLは受け付けません")
    if parts.query or parts.fragment:
        raise StreamerError(422, "クエリやフラグメント付きURLは受け付けません")
    host = (parts.hostname or "").lower()
    if host not in allowed_hosts:
        raise StreamerError(422, "許可されていないホストです")
    if ".." in parts.path.split("/"):
        raise StreamerError(422, "不正なパスが含まれています")
    return host, parts.path


def parse_streamer_input(platform: str, raw: str) -> tuple[str, str]:
    """プラットフォーム指定＋IDまたはURLを検証し (platform, normalized_id) を返す。"""
    if platform not in {"tiktok", "twitcasting"}:
        raise StreamerError(422, "対応プラットフォームは tiktok または twitcasting です", {"platform": "未対応のサービスです"})
    text = _check_raw_input(raw)
    if "://" in text:
        host = (urlsplit(text).hostname or "").lower()
        other = {"tiktok": ("twitcasting", TWITCASTING_HOSTS, "ツイキャス"), "twitcasting": ("tiktok", TIKTOK_HOSTS, "TikTok")}[platform]
        if host in other[1]:
            message = f"{other[2]}のURLです。サービスを「{other[2]}」にしてください"
            raise StreamerError(422, message, {"platform": message})
        if platform == "tiktok":
            _, path = _parse_https_url(text, TIKTOK_HOSTS)
            match = re.fullmatch(r"/@([^/]+)(?:/live)?/?", path)
            if not match:
                raise StreamerError(422, "TikTok URLは https://www.tiktok.com/@ID または /@ID/live 形式のみ対応します")
            return "tiktok", validate_account(platform, match.group(1))
        _, path = _parse_https_url(text, TWITCASTING_HOSTS)
        match = re.fullmatch(r"/([^/]+)/?", path)
        if not match:
            raise StreamerError(422, "ツイキャスURLは https://twitcasting.tv/ID 形式のみ対応します")
        return "twitcasting", validate_account(platform, unquote(match.group(1)))
    if platform == "tiktok":
        candidate = text[1:] if text.startswith("@") else text
        return "tiktok", validate_account(platform, candidate)
    return "twitcasting", validate_account(platform, text)


def _drop_instant_query(text: str) -> str:
    """インスタント録画のHTTPS入力からクエリだけを除く。fragmentは拒否判定のため残す。"""
    if not text.startswith("https://"):
        return text
    parts = urlsplit(text)
    if not parts.query:
        return text
    return parts._replace(query="").geturl()


def parse_instant_url(raw: str, *, dedicated: bool) -> tuple[str, str, str]:
    """インスタント録画URLを検証し (platform, normalized_id, canonical_url) を返す。

    クエリは破棄し、検証済みIDから正規視聴URLを構成する。fragmentは拒否する。
    """
    if not isinstance(raw, str):
        raise StreamerError(422, "入力が文字列ではありません")
    original = raw.strip()
    if not original or len(original) > MAX_INPUT_LEN or _has_control(original) or "\\" in original:
        raise StreamerError(422, "入力形式が不正です")
    text = _check_raw_input(_drop_instant_query(original))
    if FIXTURE_URL.fullmatch(text):
        if not dedicated:
            raise StreamerError(422, "このURLは専用試験対象でのみ受け付けます")
        return "fixture", "loopback", text
    if not text.startswith("https://"):
        raise StreamerError(422, "対応するURLは TikTok LIVE または ツイキャス のHTTPS視聴URLです")
    parts = urlsplit(text)
    host = (parts.hostname or "").lower()
    if host in TIKTOK_HOSTS:
        _, nid = parse_streamer_input("tiktok", text)
        return "tiktok", nid, f"https://www.tiktok.com/@{nid}/live"
    if host in TWITCASTING_HOSTS:
        _, nid = parse_streamer_input("twitcasting", text)
        return "twitcasting", nid, f"https://twitcasting.tv/{nid}"
    raise StreamerError(422, "対応するURLは TikTok LIVE（tiktok.com/@ID/live）または ツイキャス（twitcasting.tv/ID）です")


def canonical_watch_url(platform: str, normalized_id: str) -> str:
    if platform == "tiktok":
        return f"https://www.tiktok.com/@{normalized_id}/live"
    if platform == "twitcasting":
        return f"https://twitcasting.tv/{normalized_id}"
    raise ValueError(f"unsupported platform: {platform}")


def validate_display_name(raw: str | None, fallback: str) -> str:
    if raw is None:
        return fallback
    if not isinstance(raw, str):
        raise StreamerError(422, "表示名が不正です", {"display_name": "文字列を指定してください"})
    text = raw.strip()
    if _has_control(text):
        raise StreamerError(422, "表示名に制御文字は使用できません", {"display_name": "制御文字は使用できません"})
    if len(text) > MAX_DISPLAY_NAME:
        raise StreamerError(422, f"表示名は{MAX_DISPLAY_NAME}文字以内で入力してください", {"display_name": f"{MAX_DISPLAY_NAME}文字以内で入力してください"})
    return text or fallback


def make_search_key(normalized_id: str, display_name: str) -> str:
    return unicodedata.normalize("NFKC", f"{normalized_id} {display_name}").casefold()


def get_order_revision(connection) -> int:
    value = connection.scalar(sa.select(app_state.c.value).where(app_state.c.key == ORDER_REV_KEY))
    return int(value) if value is not None else 0


def _bump_order_revision(connection) -> int:
    current = get_order_revision(connection) + 1
    existing = connection.scalar(sa.select(app_state.c.key).where(app_state.c.key == ORDER_REV_KEY))
    if existing is None:
        connection.execute(app_state.insert().values(key=ORDER_REV_KEY, value=str(current)))
    else:
        connection.execute(app_state.update().where(app_state.c.key == ORDER_REV_KEY).values(value=str(current)))
    return current


def _next_sort_order(connection) -> int:
    maximum = connection.scalar(
        sa.select(sa.func.max(streamers.c.sort_order)).where(
            streamers.c.registered.is_(True), streamers.c.archived_at.is_(None),
        )
    )
    if maximum is None:
        return 1
    if maximum >= 2_000_000_000:
        # Compact sort orders within the same transaction if approaching 32-bit int ceiling.
        ids = connection.scalars(
            sa.select(streamers.c.id).where(
                streamers.c.registered.is_(True), streamers.c.archived_at.is_(None),
            ).order_by(streamers.c.sort_order, streamers.c.id)
        ).all()
        for idx, sid in enumerate(ids, 1):
            connection.execute(streamers.update().where(streamers.c.id == sid).values(sort_order=-idx))
        for idx, sid in enumerate(ids, 1):
            connection.execute(streamers.update().where(streamers.c.id == sid).values(sort_order=idx))
        return len(ids) + 1
    return maximum + 1


def ensure_unregistered_streamer(engine, platform: str, normalized_id: str) -> int:
    """インスタント録画用：既存があればIDを返し（設定・順位不変）、無ければ未登録行を作成する。"""
    now = datetime.now(UTC).isoformat()
    with engine.begin() as connection:
        existing = connection.scalar(
            sa.select(streamers.c.id).where(
                streamers.c.platform == platform, streamers.c.normalized_id == normalized_id,
            )
        )
        if existing is not None:
            return existing
        result = connection.execute(streamers.insert().values(
            platform=platform, normalized_id=normalized_id, display_name=normalized_id,
            search_key=make_search_key(normalized_id, normalized_id),
            monitoring_enabled=False, recording_enabled=False, registered=False,
            archived_at=None, sort_order=None, monitor_state="DISABLED",
            created_at=now, updated_at=now,
        ))
        return int(result.inserted_primary_key[0])


def create_streamer(
    engine, *, platform: str, identifier: str, display_name: str | None = None,
    monitoring_enabled: bool = True, recording_enabled: bool = True,
) -> dict:
    if type(monitoring_enabled) is not bool or type(recording_enabled) is not bool:
        raise StreamerError(422, "監視・自動録画は真偽値で指定してください")
    plat, nid = parse_streamer_input(platform, identifier)
    name = validate_display_name(display_name, nid)
    key = make_search_key(nid, name)
    now = datetime.now(UTC).isoformat()
    state = "OFFLINE" if monitoring_enabled else "DISABLED"
    with engine.begin() as connection:
        existing = connection.execute(
            sa.select(streamers).where(streamers.c.platform == plat, streamers.c.normalized_id == nid)
        ).first()
        if existing is not None:
            if existing.registered and existing.archived_at is None:
                raise StreamerError(409, "この配信者はすでに登録されています")
            order = _next_sort_order(connection)
            connection.execute(streamers.update().where(streamers.c.id == existing.id).values(
                display_name=name, search_key=key, monitoring_enabled=monitoring_enabled,
                recording_enabled=recording_enabled, registered=True, archived_at=None,
                sort_order=order, monitor_state=state, updated_at=now,
            ))
            sid = existing.id
        else:
            order = _next_sort_order(connection)
            result = connection.execute(streamers.insert().values(
                platform=plat, normalized_id=nid, display_name=name, search_key=key,
                monitoring_enabled=monitoring_enabled, recording_enabled=recording_enabled,
                registered=True, archived_at=None, sort_order=order, monitor_state=state,
                created_at=now, updated_at=now,
            ))
            sid = int(result.inserted_primary_key[0])
        revision = _bump_order_revision(connection)
        row = connection.execute(sa.select(streamers).where(streamers.c.id == sid)).first()
    data = dict(row._mapping)
    data["order_revision"] = revision
    data["reactivated"] = existing is not None and existing.archived_at is not None
    return data


def update_streamer(
    engine, streamer_id: int, *, display_name: str | None = None,
    monitoring_enabled: bool | None = None, recording_enabled: bool | None = None,
) -> tuple[dict, bool]:
    """配信者を更新する。監視OFF時の自動録画単独変更を拒否する。戻り値: (row_dict, stop_auto_needed)。"""
    if monitoring_enabled is not None and type(monitoring_enabled) is not bool:
        raise StreamerError(422, "監視設定は真偽値で指定してください")
    if recording_enabled is not None and type(recording_enabled) is not bool:
        raise StreamerError(422, "自動録画設定は真偽値で指定してください")
    now = datetime.now(UTC).isoformat()
    with engine.begin() as connection:
        row = connection.execute(
            sa.select(streamers).where(
                streamers.c.id == streamer_id, streamers.c.registered.is_(True), streamers.c.archived_at.is_(None),
            )
        ).first()
        if row is None:
            raise StreamerError(404, "対象の配信者が見つかりません")
        final_monitoring = row.monitoring_enabled if monitoring_enabled is None else monitoring_enabled
        # 監視OFF時の自動録画単独変更を拒否（編集フォームで監視ONと同時に変更する場合は最終値で許可）
        if not final_monitoring and recording_enabled is not None and recording_enabled != row.recording_enabled:
            raise StreamerError(409, "監視がOFFの間は自動録画設定を変更できません（監視をONにしてから変更してください）")
        final_recording = row.recording_enabled if recording_enabled is None else recording_enabled
        final_name = row.display_name if display_name is None else validate_display_name(display_name, row.normalized_id)
        values = {
            "display_name": final_name,
            "search_key": make_search_key(row.normalized_id, final_name),
            "monitoring_enabled": final_monitoring,
            "recording_enabled": final_recording,
            "updated_at": now,
        }
        if not final_monitoring:
            values["monitor_state"] = "DISABLED"
        elif row.monitor_state == "DISABLED":
            values["monitor_state"] = "OFFLINE"
        connection.execute(streamers.update().where(streamers.c.id == streamer_id).values(**values))
        updated = connection.execute(sa.select(streamers).where(streamers.c.id == streamer_id)).first()
    stop_auto = (row.monitoring_enabled and row.recording_enabled) and not (final_monitoring and final_recording)
    return dict(updated._mapping), stop_auto


def archive_streamer(engine, streamer_id: int) -> tuple[dict, int]:
    """配信者を論理削除する（履歴保持・sort_order=NULL・監視OFF）。"""
    now = datetime.now(UTC).isoformat()
    with engine.begin() as connection:
        row = connection.execute(
            sa.select(streamers).where(
                streamers.c.id == streamer_id, streamers.c.registered.is_(True), streamers.c.archived_at.is_(None),
            )
        ).first()
        if row is None:
            raise StreamerError(404, "対象の配信者が見つかりません")
        connection.execute(streamers.update().where(streamers.c.id == streamer_id).values(
            monitoring_enabled=False, monitor_state="DISABLED", archived_at=now, sort_order=None, updated_at=now,
        ))
        revision = _bump_order_revision(connection)
        updated = connection.execute(sa.select(streamers).where(streamers.c.id == streamer_id)).first()
    return dict(updated._mapping), revision


def reorder_streamers(engine, ordered_ids: list[int], expected_revision: int) -> int:
    """全有効登録配信者のID順と版を照合し、単一取引で原子的に更新する（設計§15.2）。"""
    if not isinstance(ordered_ids, list) or not all(type(x) is int for x in ordered_ids) or type(expected_revision) is not int:
        raise StreamerError(422, "並び替え要求の形式が不正です")
    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        current_rev = get_order_revision(connection)
        if current_rev != expected_revision:
            raise StreamerError(409, "一覧が別の操作で更新されています。最新の並び順を確認してください")
        active_ids = connection.scalars(
            sa.select(streamers.c.id).where(
                streamers.c.registered.is_(True), streamers.c.archived_at.is_(None),
            )
        ).all()
        if len(ordered_ids) != len(active_ids) or set(ordered_ids) != set(active_ids):
            raise StreamerError(409, "並び替え対象の配信者一覧が最新状態と一致しません")
        # Two-phase update avoids transient unique index collisions on sort_order.
        for idx, sid in enumerate(ordered_ids, 1):
            connection.execute(streamers.update().where(streamers.c.id == sid).values(sort_order=-idx))
        for idx, sid in enumerate(ordered_ids, 1):
            connection.execute(streamers.update().where(streamers.c.id == sid).values(sort_order=idx))
        return _bump_order_revision(connection)


def list_streamers(
    engine, *, order_mode: str = "default", platform: str | None = None,
    monitoring: str | None = None, query: str | None = None,
) -> tuple[list[dict], int]:
    stmt = sa.select(streamers).where(streamers.c.registered.is_(True), streamers.c.archived_at.is_(None))
    if platform in {"tiktok", "twitcasting"}:
        stmt = stmt.where(streamers.c.platform == platform)
    if monitoring == "on":
        stmt = stmt.where(streamers.c.monitoring_enabled.is_(True))
    elif monitoring == "off":
        stmt = stmt.where(streamers.c.monitoring_enabled.is_(False))
    if query:
        needle = unicodedata.normalize("NFKC", query.strip()).casefold()
        if needle:
            escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            stmt = stmt.where(streamers.c.search_key.like(f"%{escaped}%", escape="\\"))
    if order_mode == "custom":
        stmt = stmt.order_by(streamers.c.sort_order.asc(), streamers.c.id.asc())
    else:
        # 既定順: 監視ON優先 → 配信中(LIVE)優先 → プラットフォーム → 表示名/ID昇順
        state_rank = sa.case((streamers.c.monitor_state == "LIVE", 0), else_=1)
        stmt = stmt.order_by(
            streamers.c.monitoring_enabled.desc(), state_rank.asc(),
            streamers.c.platform.asc(), streamers.c.search_key.asc(), streamers.c.id.asc(),
        )
    with engine.connect() as connection:
        revision = get_order_revision(connection)
        rows = [dict(row._mapping) for row in connection.execute(stmt).all()]
    return rows, revision
