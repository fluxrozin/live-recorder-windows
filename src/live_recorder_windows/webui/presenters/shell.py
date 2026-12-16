"""共通シェル：ナビ・ステータスドック・ページの設定値。"""

from __future__ import annotations

import time
from datetime import UTC, datetime

from ... import __version__

NAV = (
    ("/", "home", "ホーム"), ("/streamers", "users", "配信者"), ("/recordings", "film", "録画"),
    ("/search", "search", "検索"), ("/system", "pulse", "システム"), ("/settings", "gear", "設定"),
)
# 要対応の件数はホームの「要対応」と同じ判定。ドックは画面ごと・通知ごとに読むため短く使い回す。
_ATTENTION_TTL = 5.0
_attention_cache: dict[int, tuple[float, int]] = {}


def attention_count(web, summary=None, activity=None, cap=None) -> int:
    key = id(web)
    now = time.monotonic()
    cached = _attention_cache.get(key)
    if cached and now < cached[0]:
        return cached[1]
    attention = web.home_attention(summary, activity, cap)
    count = len(attention["entries"]) + sum(1 for step in attention["setup"] or () if not step["done"])
    _attention_cache[key] = (now + _ATTENTION_TTL, count)
    return count


def dock(web, activity: dict | None = None, attention: int | None = None) -> dict:
    """録画中・字幕を処理中・要対応の件数と、保存先の空き。"""
    activity = activity or web.dashboard_activity()
    kpi = activity["kpi"]
    cap = web.shell_capacity()
    processing_active, processing_label = web.service.processing_status()
    return {
        "recording": kpi["recording"],
        "stopping": any(row["stopping"] for row in activity["rows"]),
        "processing": kpi["speech_pending"] + kpi["speech_running"],
        "processing_active": processing_active,
        "processing_label": processing_label or "",
        "attention": attention if attention is not None else attention_count(web, None, activity, cap),
        "free": cap["free"] if cap else None,
        "low": bool(cap and cap["low"]),
        "percent": cap["percent"] if cap else None,
    }


def shell(web, active: str | None, title: str, *, page_title: str | None = None, dock_data: dict | None = None) -> dict:
    s = web.settings
    counts = web.nav_counts()
    active_rows = web.recorder.active_rows()
    receiving = sum(row["receiving"] for row in active_rows)
    return {
        "nav": [
            {"href": href, "key": key, "label": label, "current": key == active,
             "count": counts.get(key) if key in ("users", "film") else None}
            for href, key, label in NAV
        ],
        "title": title, "page_title": page_title or title,
        "csrf": web.service.csrf, "asset_v": web.asset_v, "font": s["web"]["display_font"],
        "config": {
            "slow": s["web"]["refresh_slow_ms"], "reconnect": s["web"]["sse"]["reconnect_interval_ms"],
            "timeout": s["web"]["sse"]["heartbeat_timeout_seconds"], "tz": s["web"]["display_timezone"],
        },
        "receiving": receiving,
        "observed": web.dt(datetime.now(UTC), "%H:%M:%S"),
        "version": __version__, "port": s["server"]["web_port"],
        "dock": dock_data or dock(web),
    }
