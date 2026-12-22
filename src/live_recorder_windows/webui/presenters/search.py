"""横断検索（UI§11.5 末尾・§10.2）。検索と検証（不正なら 422）は web._search_comments のまま使い、
結果を録画ごとのまとまり（ページ内で続く同じ録画）にして、各件から字幕の「読む」の該当位置へ進める。"""

from __future__ import annotations

import sqlalchemy as sa

from ...comment_srt import EXTERNAL_RAW_AUTHOR
from ...database import broadcasts, sessions
from ...recorder import SERVICE_LABEL
from .recordings import display_names, who

KINDS = (("all", "すべて"), ("comment", "コメント"), ("speech", "発話"))
ORDERS = (("desc", "新しい順"), ("asc", "古い順"))


def _author(c) -> dict:
    if getattr(c, "is_anonymous", False):
        number = getattr(c, "anonymous_number", None)
        return {"name": f"匿名コメント#{number}" if number else "匿名コメント", "id": ""}
    name = getattr(c, "author_name", None) or getattr(c, "author", None)
    uid = getattr(c, "author_id", None) or ""
    if name == EXTERNAL_RAW_AUTHOR and not uid:
        return {"name": "", "id": ""}
    if not name and uid:
        return {"name": f"@{uid}", "id": ""}
    return {"name": name or "投稿者不明", "id": uid}


def _hit(web, c, placements: dict) -> dict:
    if isinstance(c, dict):  # 発話（配信者の表示名を投稿者とする。話者の同定ではない）
        return {
            "kind": "speech", "key": f"s{c['segment_id']}:{c['cue_index']}", "session_id": c["session_id"],
            "pos": web.cue_clock(c["start_ms"]), "when": web.dt(c["posted_at"], "%Y/%m/%d %H:%M:%S"),
            "href": f"/recordings/{c['session_id']}/timeline?seg={c['segment_id']}&at={c['start_ms']}#at",
            "body": c.get("body") or c.get("text") or "", "author": {"name": "", "id": ""},
            "platform": c["platform"], "account": c["account"], "where": "",
        }
    at = c.posted_at or c.received_at
    if getattr(c, "comment_state", None) == "unsynced":
        # 同期未確定の外部動画のコメント：時刻は確定していない（内部は1970年の印）ので、取り込んだ元の時刻を示して分ける
        return {
            "kind": "comment", "key": f"c{c.id}", "session_id": c.session_id, "where": "同期未確定",
            "pos": web.cue_clock(c.recording_offset_ms or 0), "when": "同期未確定（取り込んだ元の時刻）",
            "href": f"/recordings/{c.session_id}/timeline?seg=all", "body": c.body or "", "author": _author(c),
            "platform": c.platform, "account": c.account,
        }
    place = placements.get(c.id)
    if place and place.in_file:
        href = f"/recordings/{c.session_id}/timeline?seg={place.segment_id}&at={place.start_ms}#at"
        pos, where = web.cue_clock(place.start_ms), ""
    elif place:
        href, pos = f"/recordings/{c.session_id}/timeline?seg={place.segment_id}&kind=comment", ""
        where = "時間が飛んだ区間" if place.in_gap else "範囲外"
    else:
        href, pos, where = f"/recordings/{c.session_id}/timeline?seg=all", "", "動画なし"
    return {
        "kind": "comment", "key": f"c{c.id}", "session_id": c.session_id, "pos": pos, "where": where,
        "when": web.dt(at, "%Y/%m/%d %H:%M:%S") + ("（受信時刻）" if not c.posted_at else ""),
        "href": href, "body": c.body or "", "author": _author(c), "platform": c.platform, "account": c.account,
    }


def model(web, request) -> dict:
    m = web._search_comments(request)
    hits = [_hit(web, c, m["placements"]) for c in m["rows"]]
    ids = tuple({h["session_id"] for h in hits})
    info = {}
    if ids:
        with web.service.engine.connect() as connection:
            for row in connection.execute(sa.select(
                sessions.c.id, sessions.c.started_at, sa.func.coalesce(broadcasts.c.title, sessions.c.external_title).label("title"),
            ).select_from(sessions.outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)).where(sessions.c.id.in_(ids))):
                info[row.id] = row
    names = display_names(web)
    groups: list[dict] = []
    for h in hits:
        if h["kind"] == "speech":
            # 発話の投稿者欄はその配信の登録表示名と account（UI§11.5。話者の同定ではない）
            name = who(names, h["platform"], h["account"])["name"]
            h["author"] = {"name": name, "id": h["account"] if name != h["account"] else ""}
        if not groups or groups[-1]["session_id"] != h["session_id"]:
            row = info.get(h["session_id"])
            groups.append({
                "session_id": h["session_id"], "title": ((row.title if row else "") or "").strip() or "無題",
                "who": who(names, h["platform"], h["account"]), "service": SERVICE_LABEL.get(h["platform"], h["platform"]),
                "started": web.dt(row.started_at, "%Y/%m/%d %H:%M") if row and row.started_at else "", "hits": [],
            })
        groups[-1]["hits"].append(h)
    params = {key: m[key] for key in ("q", "author", "author_mode", "platform", "account", "session_id", "date_from", "date_to", "order")}
    params["kind"] = "" if m["kind"] == "all" else m["kind"]
    filtered = any(v for k, v in params.items() if k != "order") or m["order"] != "desc"
    return {
        "groups": groups, "total": m["total"], "page": m["page"], "pages": m["pages"], "size": m["size"],
        "kind": m["kind"], "params": params, "filtered": filtered,
        "profiles": web.profile_choices(), "broadcasters": m["broadcasters"],
        "platforms": [(p, SERVICE_LABEL.get(p, p)) for p in web._filter_platforms()] + [("unknown", "外部・不明")],
        "kinds": KINDS, "orders": ORDERS, "author_modes": tuple(_author_modes().items()),
        "sessions": len(groups),
    }


def _author_modes():
    from ...web import SEARCH_AUTHOR_MODES
    return SEARCH_AUTHOR_MODES
