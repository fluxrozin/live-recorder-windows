"""録画の行（ホームの「最近の録画」・統合詳細パネルの「録画」）。処理の流れは status.pipeline。"""

from __future__ import annotations

import sqlalchemy as sa

from ...database import segments, streamers
from ...recorder import MODE_LABEL, SERVICE_LABEL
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


def quality(row: dict) -> dict:
    """録画品質（UI§9.1.1）：長さの印のツールチップと読み上げ。ファイル内の欠落・再接続・その他の欠損・時間の飛び。
    web._history_for_table が付けた quality_notes・has_shift・bar を使う。表示項目がなければ text は空。"""
    notes = row.get("quality_notes") or []
    items = [text + ("（注意）" if warn else "") for text, warn in notes]
    if row.get("has_shift"):
        items.append("時間の飛び")
    return {"text": "録画品質：" + "・".join(items) if items else "", "warn": any(warn for _, warn in notes),
            "bar": row.get("bar"), "parts": row.get("segment_count") or 0}


def _rows(web, rows: list[dict], started_fmt: str = "%m/%d %H:%M") -> list[dict]:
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
            "started": web.dt(row.get("started_at"), started_fmt) if row.get("started_at") else "—",
            "mode": MODE_LABEL.get(row.get("mode"), row.get("mode") or ""),
            "duration": web.hms(row["duration_ms"], ms=True) if row.get("duration_ms") else "—",
            "size": web.size(row.get("size_bytes")), "comments": f"{row.get('comments') or 0:,}", "live": live,
            "voice_activity": voice["label"] if voice and voice.get("session_id") == row["id"] else "",
            "pipeline": status.pipeline(row, act, parts.get(row["id"], [])), "quality": quality(row),
        })
    return out


def recent(web, limit: int = 5, platform: str | None = None, account: str | None = None) -> list[dict]:
    """新しい順の録画（録画一覧と同じ recorder.history）。"""
    kwargs = {"account": account} if account else {}
    rows, _ = web._history_for_table(1, limit, platform, None, **kwargs)
    return _rows(web, rows)


VIEWS = (("", "すべて"), ("attention", "問題あり"), ("active", "処理中"))
MODES = (("", "すべて"), ("auto", "自動"), ("instant", "手動"))
STATES = (("", "すべての状態"), ("valid", "保存済み"), ("held", "保留・録画なし"))
PAGE_SIZES = (50, 100, 200)


def list_model(web, request) -> dict:
    """録画一覧（UI§11.4）。絞り込みの検証（不正なら 422）と件数は web._recordings_model のまま使う。"""
    m = web._recordings_model(request)
    rows = {row["id"]: row for row in _rows(web, m["rows"], "%H:%M")}
    days = [{
        "label": day["label"], "count": len(day["rows"]), "live": day["live"],
        "duration": web.hms(day["duration_ms"], ms=True) if day["duration_ms"] else "",
        "size": web.size(day["size_bytes"]) if day["size_bytes"] else "",
        "rows": [rows[r["id"]] for r in day["rows"]],
    } for day in m["days"]]
    params = {key: m[key] for key in ("q", "platform", "mode", "account", "state", "quality", "need", "date_from", "date_to")}
    extra = sum(1 for key in ("state", "quality", "date_from", "date_to") if m[key]) - (1 if m["date_from"] and m["date_to"] else 0)
    return {
        "days": days, "total": m["total"], "counts": m["need_counts"], "params": params, "page": m["page"],
        "pages": m["pages"], "size": m["size"], "filtered": m["filtered"], "extra": extra,
        "broadcasters": m["broadcasters"], "quality_filters": m["quality_filters"],
        "platforms": [(p, SERVICE_LABEL.get(p, p)) for p in web._filter_platforms()],
        "views": VIEWS, "modes": MODES, "states": STATES, "page_sizes": PAGE_SIZES,
        "running": len(web.recorder.active_rows()),
    }


def recent_for_accounts(web, accounts: list[tuple[str, str]], limit: int = 5) -> list[dict]:
    if not accounts:
        return []
    rows, _ = web.recorder.history(1, limit, None, None, accounts=accounts)
    return _rows(web, rows)
