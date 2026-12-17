"""ホーム：見出しの件数・録画中・要対応・最近の録画。"""

from __future__ import annotations

from ...recorder import MODE_LABEL, SERVICE_LABEL
from ...web import watch_url
from .. import status
from ..status import COMMENT_LABEL
from . import recordings


def head(web, activity: dict) -> dict:
    """見出しの1行（監視中 n / 登録・配信中・字幕 待機・処理中）と、URL録画の可否。"""
    h = web.home_head(activity)
    kpi = h["kpi"]
    return {
        "monitored": kpi["monitored"], "registered": kpi["registered"], "live": kpi["live"],
        "speech_pending": kpi["speech_pending"], "speech_running": kpi["speech_running"],
        "available": h["available"], "reason": h["reason"] or "", "media_ready": h["media_ready"],
        "recording_root": h["recording_root"], "monitor_span": h["monitor_span"],
        "maintenance": bool(h["reason"] and "保守モード" in h["reason"]),
    }


def live_sessions(web, rows: list[dict]) -> list[dict]:
    names = recordings.display_names(web)
    return [live_session(row, names) for row in rows]


def live_session(row: dict, names: dict) -> dict:
    """録画中の1行。録画とコメントは独立した状態（U-K2）。旧 recording_status と同じ判定。"""
    if row["stopping"]:
        rec = {"code": "stopping", "label": "停止を受付中"}
    elif row.get("receiving", row.get("recording")):
        rec = {"code": "recording", "label": "録画中"}
    else:
        rec = {"code": "waiting", "label": row.get("recording_label") or "待機中"}
    state = row.get("comment_state")
    if row["stopping"]:
        cmt = {"code": "ending", "label": "終了中"}
    elif state == "active":
        cmt = {"code": "collecting", "label": "コメント収集中"}
    elif state:
        cmt = {"code": "failed" if state == "failed" else "other", "label": COMMENT_LABEL.get(state, state)}
    else:
        cmt = {"code": "unknown", "label": "未確認"}
    return {
        "id": row["id"], "platform": row["platform"], "account": row["account"], "registered": bool(row.get("registered")),
        "who": recordings.who(names, row["platform"], row["account"]),
        "service": SERVICE_LABEL.get(row["platform"], row["platform"]), "mode": MODE_LABEL.get(row.get("mode"), row.get("mode") or ""),
        "title": row.get("title") or "", "broadcast_ended": bool(row.get("broadcast_ended")),
        "recording": rec, "stall": status.stall(row), "comment": cmt, "receiving": bool(row.get("recording")),
        "started": row["started"].isoformat(), "elapsed": row.get("elapsed") or 0,
        "size_bytes": row.get("size_bytes"), "comments": row.get("comments"),
        "watch": watch_url(row["platform"], row["account"]), "stopping": bool(row["stopping"]),
    }


def attention(web, summary, activity, cap) -> dict:
    """要対応：深刻度（err・warn・info）順の項目と、初回の「はじめに」の手順。"""
    found = web.home_attention(summary, activity, cap)
    order = {"err": 0, "warn": 1, "info": 2}
    entries = sorted(found["entries"], key=lambda item: order.get(item["level"], 3))
    return {
        "setup": found["setup"],
        "entries": [
            {"level": item["level"], "title": item["title"], "detail": item.get("detail") or "",
             "links": [{"label": label, "href": href} for label, href, _ in item.get("links") or ()]}
            for item in entries
        ],
    }


def model(web, summary, activity, cap) -> dict:
    return {
        "head": head(web, activity),
        "live": live_sessions(web, activity["rows"]),
        "attention": attention(web, summary, activity, cap),
        "recent": recordings.recent(web, 5),
    }
