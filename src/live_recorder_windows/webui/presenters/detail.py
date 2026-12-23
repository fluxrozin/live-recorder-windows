"""録画の詳細（UI§11.4・I-2）：識別の見出し、工程のステッパーと次の操作1件、区間と成果物、取得の記録、コメント。
詳細の読取は web.py（recorder.detail と注記の連鎖）のまま。工程は一覧と同じ status.pipeline を使う。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from ... import maintenance as maint_svc
from ...database import EXTERNAL_ORIGIN
from ...recorder import MODE_LABEL, SERVICE_LABEL
from ...web import SESSION_ID, _recording_quality, watch_url
from .. import status
from .recordings import STORAGE_LABEL, display_names, external_who, profile_names, who

END_REASON = {"manual_stop": "利用者が停止", "config_disabled": "監視または自動録画を無効化", "broadcast_ended": "配信終了を確認",
              "ended_unconfirmed": "配信終了は未確認", "shutdown": "アプリを停止", "interrupted": "前回起動中に中断",
              "restricted": "サービスの制限", "failed": "録画処理に失敗", "completed": "録画処理を終了", "collection_deadline": "収集期限に到達"}
GAP_KIND = {"confirmed": "確定欠損", "tail_candidate": "終了間際の未確認区間", "manual_stop": "手動停止",
            "worker_restart": "ワーカー再起動", "boundary_unknown": "境界未照合"}
ARCHIVE_PENDING = ("running", "incomplete", "unknown", "deleted")


async def load(web, session_id: str, *, files: bool = True) -> dict | None:
    """詳細の読取（旧 recording_detail と同じ注記）。無ければ None。"""
    detail = await asyncio.to_thread(web.recorder.detail, session_id) if SESSION_ID.fullmatch(session_id) else None
    if detail is None:
        return None
    if detail.get("origin") == EXTERNAL_ORIGIN:
        # 外部動画の削除は登録解除／管理コピーの削除（アーカイブ削除の台帳は使わない）
        detail["archive"] = {"state": "available", "allowed": True, "reason": None}
    else:
        detail["archive"] = await asyncio.to_thread(maint_svc.archive_delete_status, web.service.target.control, detail)
    _recording_quality(detail)
    detail["retitle"] = await asyncio.to_thread(web.retitle_status, session_id)
    if files:
        await asyncio.to_thread(web._recording_files, detail)
        detail["activity"] = await asyncio.to_thread(web._comment_activity, detail)
        await asyncio.to_thread(web._annotate_voice_detail, detail)
    await web._recording_overview_extras(detail)
    return detail


def _history_row(web, s: dict) -> dict | None:
    """一覧と同じ集計の1行（工程の判定に使う）。外部動画はアカウントを持たないため、録画のIDで読む。"""
    rows, _ = web.recorder.history(1, 1, None, None, session_id=s["id"])
    return rows[0] if rows else None


def external_air(web, s: dict, total_ms: int) -> str:
    """外部動画の配信日時。終了は開始に動画の長さを足す（ended_at は取り込んだ時刻なので使わない）。"""
    if s.get("started_at_known") is False:
        return "日付不明"
    if (s.get("external_metadata") or {}).get("date_source") in ("filename-date", "manual-date"):
        return web.dt(s["started_at"], "%Y/%m/%d")
    started = datetime.fromisoformat(s["started_at"])
    ended = started + timedelta(milliseconds=total_ms)
    day, year = (web.dt(started, fmt) == web.dt(ended, fmt) for fmt in ("%Y%m%d", "%Y"))
    return f"{web.dt(started, '%Y/%m/%d %H:%M:%S')} – {web.dt(ended, '%H:%M:%S' if day else '%m/%d %H:%M:%S' if year else '%Y/%m/%d %H:%M:%S')}"


def head(web, s: dict) -> dict:
    names = display_names(web)
    valid = [p for p in s["segments"] if p["state"] == "valid"]
    live = s.get("live_activity")
    pending = s["archive"].get("state") in ARCHIVE_PENDING
    if live:
        st = ("warn", "停止処理中") if live.get("stopping") else (("rec", "録画中") if live.get("receiving", live.get("recording")) else ("warn", live.get("recording_label") or "取得中"))
    elif s.get("active"):
        st = ("warn", "取得状態を確認中")
    elif pending:
        st = ("warn", "アーカイブの状態を確認")
    elif not s.get("ended_at"):
        st = ("warn", "中断")
    elif s.get("recording_failed"):
        st = ("err", "録画失敗")
    elif not s["segments"]:
        st = ("idle", "コメントのみ" if s.get("comments") else "録画なし")
    elif any(p["state"] == "held" for p in s["segments"]):
        st = ("warn", "一部のみ" if valid else "保留")
    else:
        st = ("ok", "保存済み")
    started, ended = s.get("started_at"), s.get("ended_at")
    same_day = ended and web.dt(ended, "%Y%m%d") == web.dt(started, "%Y%m%d")
    span = f"{web.dt(started, '%Y/%m/%d %H:%M')}–" + (web.dt(ended, "%H:%M" if same_day else "%m/%d %H:%M") if ended else ("取得中" if live or s.get("active") else "終了未確認"))
    total_ms = sum(p.get("duration_ms") or 0 for p in valid)
    external = s.get("origin") == EXTERNAL_ORIGIN
    if external:
        profiles = profile_names(web)
        shown = external_who(profiles.get(s.get("speaker_profile_id") or ""))
        span = web.dt(started, "%Y/%m/%d") if s.get("started_at_known") is not False else "日付不明"
    return {
        "id": s["id"], "title": (s.get("title") or "").strip() or "無題", "who": shown if external else who(names, s["platform"], s["account"]),
        "external": external, "storage": STORAGE_LABEL.get(s.get("storage_mode") or "managed", ""), "reference": s.get("storage_mode") == "reference",
        "profiles": profiles if external else {}, "profile_id": s.get("speaker_profile_id"),
        "source_platform": (s.get("external_metadata") or {}).get("platform"),
        "source_path": s.get("source_path") or "",
        "account": s["account"], "service": SERVICE_LABEL.get(s["platform"], s["platform"]),
        "mode": MODE_LABEL.get(s.get("mode"), s.get("mode") or ""), "span": span,
        "air": external_air(web, s, total_ms) if external else "",
        "duration": web.hms(total_ms, ms=True) if valid else "", "parts": len(s["segments"]),
        "state": {"tone": st[0], "label": st[1]}, "live": bool(live), "started": (live or {}).get("started") or "", "active": bool(s.get("active") or live),
        "stopping": bool(s.get("stopping") or (live and live.get("stopping"))), "stall": status.stall(live),
        "watch": watch_url(s["platform"], s["account"]), "retitle": s.get("retitle"),
        "archive": s["archive"], "archive_pending": pending, "log_count": s.get("log_count"),
        "has_valid": bool(valid), "comments": s.get("comments") or 0,
    }


def stepper(web, s: dict) -> list[dict]:
    row = _history_row(web, s)
    if row is None:
        return []
    active = {r["id"]: r for r in web.recorder.active_rows()}.get(s["id"])
    segs = [p for p in s["segments"] if p["state"] == "valid"]
    return status.pipeline(row, active, segs)


async def overview(web, session_id: str) -> dict | None:
    s = await load(web, session_id)
    if s is None:
        return None
    flow = await asyncio.to_thread(stepper, web, s)
    return {"s": s, "h": await asyncio.to_thread(head, web, s), "flow": flow, "end_reasons": END_REASON, "gap_kinds": GAP_KIND}
