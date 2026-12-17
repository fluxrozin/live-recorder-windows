"""録画の字幕（UI§11.5〜11.7・I-3）：読む／仕上げる。

時系列の読取は web.py（_timeline_model・_viewer_model・_voice_model）のまま使い、ここは画面の状態
（読む／仕上げる・手順）と、読むの右の列（コメントの密度・よく書き込む人・区間のファイル）だけを足す。
動画の再生は置かない（2026-12-17 利用者判断）。発話は既存の試聴で確かめる。
"""

from __future__ import annotations

import sqlalchemy as sa

from ...comment_srt import place_comments, segment_clock_from_row
from ...database import comments, segments

MODES = ("read", "finish")
STEPS = ("sync", "ext", "voice", "out")
STEP_LABEL = {"sync": "時刻補正", "ext": "拡張ASS", "voice": "声の登録", "out": "出力"}
PEOPLE_LIMIT = 3


def screen(request, model: dict) -> dict:
    """URL の mode・step を画面の状態に直す。保存前の補正を表示している間は「仕上げる・時刻補正」にする。"""
    params = request.query_params
    if model["mode"] != "segment":
        return {"mode": "read", "step": "", "finishable": False}
    mode = params.get("mode") if params.get("mode") in MODES else "read"
    step = params.get("step") if params.get("step") in STEPS else "ext"
    if model.get("previewing"):
        mode, step = "finish", "sync"
    if model.get("view") == "extended" and mode == "finish" and step == "sync":
        step = "ext"
    return {"mode": mode, "step": step, "finishable": True}


def load(web, session_id: str, request, *, rows: bool = True, counts: bool = False) -> dict | None:
    model = web._timeline_model(session_id, request, include_rows=rows, include_comment_count=counts)
    if model is None:
        return None
    scr = model["scr"] = screen(request, model)
    model.update(links(session_id, model, scr))
    return model


def links(session_id: str, m: dict, scr: dict) -> dict:
    """ページと部分更新で共通の URL 部品：lq は一覧の条件、mq は画面（仕上げると手順）、lmq はその和。"""
    if m["mode"] == "segment":
        lq = {"seg": m["segment_id"], "view": "extended" if m["view"] == "extended" else "", "q": m["q"],
              "kind": "" if m["kind"] == "all" else m["kind"], "speaker": "" if m["speaker"] == "all" else m["speaker"],
              "tag": "" if m["tag"] == "all" else m["tag"], "page_size": m["size"],
              "sync_offset_ms": m["preview_offset"] if m["previewing_offset"] else "",
              "use_timeline_shifts": ("1" if m["preview_use_shifts"] else "0") if m["previewing_shifts"] else ""}
    else:
        # 部分更新の URL は seg=all に固定する：あとで区間が確定しても、同じ画面に区間の cue 表を返さない
        lq = {"seg": m["seg"] or "all", "q": m["q"], "author": m["author"], "author_mode": m["author_mode"],
              "date_from": m["date_from"], "date_to": m["date_to"], "order": "" if m["order"] == "asc" else m["order"],
              "page_size": m["size"]}
    mq = {"mode": "finish", "step": scr["step"]} if scr["mode"] == "finish" else {}
    return {"tl": f"/recordings/{session_id}/timeline", "tlp": f"/partials/timeline/{session_id}",
            "lq": lq, "mq": mq, "lmq": {**lq, **mq}}


def segment_people(web, session_id: str, segment_id: str) -> list[dict]:
    """区間に置かれたコメント（ファイル内）を投稿者ごとに数えた上位。匿名は数えない。"""
    engine = web.service.engine
    with engine.connect() as connection:
        parts = connection.execute(
            sa.select(segments).where(segments.c.session_id == session_id, segments.c.state == "valid")
        ).all()
        rows = connection.execute(
            sa.select(comments.c.id, comments.c.posted_at, comments.c.received_at, comments.c.author_id,
                      comments.c.author_name, comments.c.author, comments.c.is_anonymous)
            .where(comments.c.session_id == session_id).order_by(comments.c.id.asc())
        ).all()
    clocks = [clock for clock in (segment_clock_from_row(row) for row in parts) if clock is not None]
    display_ms = round(web.service.subtitles.settings["subtitles"]["comments"]["comment_srt_duration_seconds"] * 1000)
    here = {item.comment_id for item in place_comments(rows, clocks, display_ms)
            if item.segment_id == segment_id and item.in_file}
    tally: dict[str, dict] = {}
    for row in rows:
        if row.id not in here or row.is_anonymous:
            continue
        key = f"i:{row.author_id}" if row.author_id else f"n:{row.author_name or row.author}"
        entry = tally.setdefault(key, {"name": row.author_name or row.author or "投稿者不明", "id": row.author_id or "", "count": 0})
        entry["count"] += 1
    return sorted(tally.values(), key=lambda e: (-e["count"], e["name"]))[:PEOPLE_LIMIT]


def segment_files(web, session_id: str, segment_id: str) -> dict | None:
    """区間のファイル（動画・コメントSRT・音声SRT・ASS）の状態と保存日時。録画の詳細と同じ照合を使う。"""
    detail = web.recorder.detail(session_id)
    if detail is None:
        return None
    web._recording_files(detail)
    return next((p for p in detail["segments"] if p["id"] == segment_id), None)


def read_side(web, session_id: str, segment_id: str) -> dict:
    return {"people": segment_people(web, session_id, segment_id), "part": segment_files(web, session_id, segment_id)}
