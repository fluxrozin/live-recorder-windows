"""録画の行（ホームの「最近の録画」・統合詳細パネルの「録画」）。処理の流れは status.pipeline。"""

from __future__ import annotations

import sqlalchemy as sa

from ...database import segments, streamers
from ...recorder import SERVICE_LABEL
from ...streamers import avatar_mark
from .. import status


def display_names(web) -> dict[tuple[str, str], str]:
    """（サービス, ID）→ 登録の表示名。一覧から外した配信者も含める。"""
    with web.service.engine.connect() as connection:
        return {(row.platform, row.normalized_id): (row.display_name or "").strip() for row in connection.execute(
            sa.select(streamers.c.platform, streamers.c.normalized_id, streamers.c.display_name))}


def who(names: dict, platform: str, account: str) -> dict:
    """配信者の表示：名前（無ければID）、「名前 @ID」、頭文字アバター。"""
    name = names.get((platform, account)) or ""
    shown = account if not name or name == account else name
    mark = avatar_mark(shown, f"{platform}:{account}")
    return {"name": shown, "full": shown if shown == account else f"{shown} @{account}",
            "avatar": {"mark": mark["mark"], "color": mark["color_index"]}}


def _rows(web, rows: list[dict]) -> list[dict]:
    names = display_names(web)
    ids = tuple(row["id"] for row in rows if row["file_count"])
    parts: dict[str, list] = {row["id"]: [] for row in rows}
    if ids:
        s = segments.c
        with web.service.engine.connect() as connection:
            for seg in connection.execute(sa.select(
                s.session_id, s.segment_no, s.speech_state, s.ass_state, s.ass_kind, s.ass_path, s.ass_needs_regen,
                s.srt_state, s.speech_export_state, s.srt_path, s.speech_path,
            ).where(s.session_id.in_(ids), s.state == "valid").order_by(s.segment_no.asc(), s.id.asc())):
                parts[seg.session_id].append(seg)
    active = {row["id"]: row for row in web.recorder.active_rows()}
    voice = web._active_voice_job()
    out = []
    for row in rows:
        act = active.get(row["id"])
        live = bool(act and not row["ended_at"] and act.get("receiving", act.get("recording")))
        out.append({
            "id": row["id"], "title": (row.get("title") or "").strip() or "無題", "platform": row["platform"],
            "account": row["account"], "service": SERVICE_LABEL.get(row["platform"], row["platform"]),
            "who": who(names, row["platform"], row["account"]),
            "started": web.dt(row.get("started_at"), "%m/%d %H:%M") if row.get("started_at") else "—",
            "duration": web.hms(row["duration_ms"], ms=True) if row.get("duration_ms") else "—",
            "size": web.size(row.get("size_bytes")), "comments": f"{row.get('comments') or 0:,}", "live": live,
            "voice_activity": voice["label"] if voice and voice.get("session_id") == row["id"] else "",
            "pipeline": status.pipeline(row, act, parts.get(row["id"], [])),
        })
    return out


def recent(web, limit: int = 5, platform: str | None = None, account: str | None = None) -> list[dict]:
    """新しい順の録画（録画一覧と同じ recorder.history）。"""
    kwargs = {"account": account} if account else {}
    rows, _ = web.recorder.history(1, limit, platform, None, **kwargs)
    return _rows(web, rows)


def recent_for_accounts(web, accounts: list[tuple[str, str]], limit: int = 5) -> list[dict]:
    if not accounts:
        return []
    rows, _ = web.recorder.history(1, limit, None, None, accounts=accounts)
    return _rows(web, rows)
