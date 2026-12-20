"""サービス別の取得健全性（監視・録画・コメント）を再起動後も残す小さな記録。

app_state に `health:<platform>:<kind>` を1行ずつ上書きする。最終成功・最終失敗・理由・連続失敗数だけを
持つので肥大しない。連続失敗が閾値に達した録画経路は、Streamlink 側の仕様変更などを疑う目安として
ダッシュボードとシステム状態に出す（経路の自動切替はしない）。
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from .database import app_state, streamers

KEY_PREFIX = "health:"
PLATFORMS = ("tiktok", "twitcasting", "instagram")
KINDS = ("monitor", "recording", "comment", "signing")
KIND_LABEL = {"monitor": "監視", "recording": "録画", "comment": "コメント", "signing": "署名"}
# 連続してこの回数失敗したら、経路の異常を疑う表示にする。
DEGRADED_STREAK = {"monitor": 10, "recording": 3, "comment": 3, "signing": 3}
# 成功が続く間はこの間隔より頻繁に書き込まない（監視は毎分数回あるため）。
_SUCCESS_WRITE_INTERVAL = timedelta(minutes=5)
_LOCK = threading.Lock()


def _key(platform: str, kind: str) -> str:
    return f"{KEY_PREFIX}{platform}:{kind}"


def _supported(platform: str, kind: str) -> bool:
    return platform in PLATFORMS and kind in KINDS and (kind != "signing" or platform == "tiktok")


def _load(raw: str | None) -> dict:
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def record(engine, platform: str, kind: str, ok: bool, reason: str | None = None, *, now: datetime | None = None) -> None:
    """成功／失敗を1件反映する。記録の失敗は本処理を止めない（呼び出し側で握る）。"""
    if not _supported(platform, kind):
        return
    moment = now or datetime.now(UTC)
    key = _key(platform, kind)
    with _LOCK, engine.begin() as connection:
        raw = connection.scalar(sa.select(app_state.c.value).where(app_state.c.key == key))
        data = _load(raw)
        if ok:
            last = data.get("last_success_at")
            if data.get("streak", 0) == 0 and last:
                try:
                    if moment - datetime.fromisoformat(last) < _SUCCESS_WRITE_INTERVAL:
                        return
                except (TypeError, ValueError):
                    pass
            data["last_success_at"] = moment.isoformat()
            data["streak"] = 0
        else:
            data["last_failure_at"] = moment.isoformat()
            data["last_reason"] = (reason or "")[:200]
            data["streak"] = int(data.get("streak", 0)) + 1
            data["failures"] = int(data.get("failures", 0)) + 1
        value = json.dumps(data, ensure_ascii=False, sort_keys=True)
        if raw is None:
            connection.execute(app_state.insert().values(key=key, value=value))
        else:
            connection.execute(app_state.update().where(app_state.c.key == key).values(value=value))


def snapshot(engine) -> list[dict]:
    """全サービス×種別の行（未記録も含む）を表示順で返す。"""
    with engine.connect() as connection:
        rows = dict(connection.execute(
            sa.select(app_state.c.key, app_state.c.value).where(app_state.c.key.like(f"{KEY_PREFIX}%"))
        ).all())
        registered = connection.scalar(sa.select(sa.exists().where(
            streamers.c.platform == "instagram", streamers.c.registered.is_(True), streamers.c.archived_at.is_(None),
        )))
    result = []
    for platform in PLATFORMS:
        if platform == "instagram" and not registered and not any(_key(platform, k) in rows for k in KINDS):
            continue
        for kind in KINDS:
            if not _supported(platform, kind):
                continue
            data = _load(rows.get(_key(platform, kind)))
            streak = int(data.get("streak", 0) or 0)
            result.append({
                "platform": platform, "kind": kind, "kind_label": KIND_LABEL[kind],
                "last_success_at": data.get("last_success_at"), "last_failure_at": data.get("last_failure_at"),
                "last_reason": data.get("last_reason") or None, "streak": streak,
                "failures": int(data.get("failures", 0) or 0), "recorded": bool(data),
                "degraded": streak >= DEGRADED_STREAK[kind],
            })
    return result


def degraded(engine) -> list[dict]:
    return [row for row in snapshot(engine) if row["degraded"]]
