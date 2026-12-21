"""配信者一覧（pWide）と統合詳細パネル（UI §8.1.3・§8.1.4）。"""

from __future__ import annotations

from urllib.parse import urlencode

from ... import comment_stats
from ...recorder import SERVICE_LABEL
from ...streamers import avatar_mark
from ...web import watch_url
from .. import status
from . import recordings

PANEL_SAMPLE_HEAD = 5


def avatar(label: str | None, identity: str) -> dict:
    mark = avatar_mark(label, identity)
    return {"mark": mark["mark"], "color": mark["color_index"]}


def check_reason(web, row: dict) -> str:
    """確認の失敗・配信不可・状態不明の短い理由（例「タイムアウト · 3回連続」）。"""
    if not (row.get("monitoring_enabled") and row.get("monitor_state") in ("ERROR", "UNKNOWN") and row.get("last_error")):
        return ""
    text = web.probe_reason(row["last_error"])
    if (row.get("consecutive_failures") or 0) > 1:
        text += f" · {row['consecutive_failures']}回連続"
    return text


def _when(web, value, fmt="%Y/%m/%d %H:%M", empty="記録なし") -> str:
    return web.dt(value, fmt) if value else empty


def last_checked(web, row: dict) -> dict:
    value = row.get("last_checked_at")
    if not value:
        return {"iso": "", "text": "未確認", "title": "", "stale": False}
    rel = web.ago(value)
    return {"iso": value, "text": rel or web.dt(value, "%Y/%m/%d %H:%M"),
            "title": "最終確認 " + web.dt(value, "%Y/%m/%d %H:%M:%S"), "stale": bool(row.get("check_stale"))}


def state(row: dict) -> dict:
    """状態の1語。進行中のセッションがあればそれを優先し（停止処理中・録画中・待機の語）、次に自動録画の保留、最後に配信状態。"""
    act = row.get("active_session")
    if act:
        if act["stopping"]:
            return {"code": "stopping", "tone": "warn", "label": "停止処理中"}
        if act.get("receiving", act.get("recording")):
            return {"code": "recording", "tone": "rec", "label": "録画中"}
        if act.get("recording_phase") == "finished" and act.get("comment_state") == "active":
            return {"code": "collecting", "tone": "cmt", "label": "コメント収集中"}
        return {"code": "waiting", "tone": "idle", "label": act.get("recording_label") or "待機中"}
    if row.get("auto_hold"):
        return {"code": "hold", "tone": "warn", "label": row["auto_hold"]}
    found = status.streamer_status(row)
    return {"code": found["code"], "tone": found["tone"], "label": found["label"]}


def history_url(platform: str, account: str) -> str:
    return "/recordings?" + urlencode({"platform": platform, "account": f"{platform}/{account}"})


def list_row(web, row: dict) -> dict:
    return {
        "id": row["id"], "name": row["display_name"], "platform": row["platform"],
        "service": SERVICE_LABEL.get(row["platform"], row["platform"]), "nid": row["normalized_id"],
        "avatar": avatar(row["display_name"], f"{row['platform']}:{row['normalized_id']}"),
        "profile": {"id": row["speaker_profile_id"], "name": row["profile_name"]} if row.get("profile_name") else None,
        "state": state(row), "reason": check_reason(web, row), "checked": last_checked(web, row),
        "last_live": "—" if row["monitor_state"] == "LIVE" and row["monitoring_enabled"] else _when(web, row.get("last_live_at")),
        "recordings": row.get("recordings") or 0,
        "monitoring": bool(row["monitoring_enabled"]), "recording": bool(row["recording_enabled"]),
        "auto_open": bool(row.get("auto_open")), "group": status.streamer_group(row),
        "history_url": history_url(row["platform"], row["normalized_id"]),
    }


def _error_reasons(web, rows: list[dict]) -> list[dict]:
    counts: dict[str, int] = {}
    for row in rows:
        reason = web.probe_reason(row.get("last_error")) or "不明"
        counts[reason] = counts.get(reason, 0) + 1
    return [{"label": label, "count": count} for label, count in sorted(counts.items(), key=lambda item: -item[1])]


def _query(q: str, platform: str, view: str, prefix: str = "") -> str:
    text = urlencode({k: v for k, v in (("q", q), ("platform", platform), ("view", view)) if v})
    return prefix + text if text else ""


def _profile_summary(profile: dict) -> dict:
    accounts = [
        f"{SERVICE_LABEL.get(a['platform'], a['platform'])} @{a['normalized_id']}"
        + ("（一覧から削除済み）" if a["archived_at"] else "")
        for a in profile["accounts"]
    ]
    return {
        "id": profile["id"], "name": profile["name"], "avatar": avatar(profile["name"], profile["id"]),
        "accounts": "・".join(accounts) or "アカウント未紐付け", "samples": profile["status"]["total"],
    }


def list_model(web, request) -> dict:
    """一覧：見出しの件数・絞り込み・まとまり（既定順）または1列の並び（カスタム順）。"""
    model = web.streamers_model(request)
    rows = model["rows"]
    counts = model["view_counts"]
    items = [list_row(web, row) for row in rows]
    groups = []
    if model["order_mode"] == "default":
        for key, label in status.STREAMER_GROUPS:
            members = [item for item in items if item["group"] == key]
            if not members:
                continue
            groups.append({
                "key": key, "label": label, "count": len(members), "rows": members,
                "reasons": _error_reasons(web, [row for row in rows if status.streamer_group(row) == key]) if key == "error" else [],
            })
    else:
        groups.append({"key": "all", "label": "", "count": len(items), "rows": items, "reasons": []})
    return {
        "groups": groups, "total": counts[model["view"]],
        "profiles": [_profile_summary(p) for p in model["profiles"]],
        "counts": counts,
        "views": [{"key": key, "label": label, "count": counts[key],
                   "href": "/streamers" + _query(model["q"], model["platform"], key, "?")}
                  for key, label in (status.STREAMER_VIEW_LABEL | {"profiles": "プロファイル"}).items()],
        "order_mode": model["order_mode"], "order_revision": model["order_revision"],
        "config_revision": model["config_revision"], "can_reorder": model["can_reorder"],
        "filtered": model["filtered"], "q": model["q"], "platform": model["platform"], "view": model["view"],
        "query": _query(model["q"], model["platform"], model["view"]),
        "ids": [item["id"] for item in items],
    }


# ------------------------------------------------------------------ 統合詳細パネル

def _account(web, row: dict, *, listed: bool = True) -> dict:
    stats = row.get("stats") or web.recorder.broadcaster_stats(row["platform"], row["normalized_id"])
    return {
        **list_row(web, row), "listed": listed and bool(row.get("registered", True)) and not row.get("archived_at"),
        "watch": watch_url(row["platform"], row["normalized_id"]), "sessions": stats["sessions"] or 0,
        "last_recorded": _when(web, row.get("last_recorded_at")), "created": _when(web, row.get("created_at"), "%Y/%m/%d"),
    }


def _stats(web, total: dict, last_live, samples: int | None) -> list[dict]:
    return [
        {"key": "sessions", "label": "録画", "value": f"{total['sessions'] or 0:,}"},
        {"key": "duration", "label": "合計時間", "value": web.hms(total["duration_ms"], ms=True)},
        {"key": "size", "label": "サイズ", "value": web.size(total["size_bytes"])},
        {"key": "comments", "label": "コメント", "value": f"{total['comments'] or 0:,}"},
        {"key": "last_live", "label": "最終配信", "value": _when(web, last_live, "%m/%d %H:%M")},
        {"key": "samples", "label": "声のサンプル", "value": "—" if samples is None else f"{samples:,}"},
    ]


def heatmap(web, heat: dict) -> dict | None:
    """曜日×時刻の濃淡。level は 0（空）〜4。録画が0件なら None。"""
    if not heat["max"]:
        return None
    days = "日月火水木金土"
    peak = (0, 0, -1)
    rows = []
    for d, counts in enumerate(heat["counts"]):
        cells = []
        for hour, n in enumerate(counts):
            if n > peak[2]:
                peak = (d, hour, n)
            cells.append({"n": n, "level": (n * 4 + heat["max"] - 1) // heat["max"], "label": f"{days[d]}曜 {hour}時台：{n:,}回"})
        rows.append({"day": days[d], "cells": cells})
    return {"rows": rows, "peak": f"最多 {days[peak[0]]}曜 {peak[1]}時台 · {peak[2]:,}回"}


def _regular(row: dict, platform: str, account: str) -> dict:
    query = {"kind": "comment", "platform": platform, "account": f"{platform}/{account}"}
    if row.get("author_id"):
        query.update(author=row["author_id"], author_mode="id_exact")
    else:
        query.update(author=row["name"], author_mode="name")
    return {"name": row["name"], "sessions": row["sessions"], "count": row["count"],
            "author_id": row.get("author_id") or "", "href": "/search?" + urlencode(query, safe="/")}


VOICE_STATE_LABEL = {"none": "未登録", "building": "構築中", "ready": "利用可能", "mismatch": "要確認（モデル不一致）"}


def voice_status(st: dict) -> dict:
    label = VOICE_STATE_LABEL.get(st["state"], st["state"])
    if st["state"] == "building":
        label = f"構築中 {st['usable']}/{st['required']}"
    tone = {"ready": "ok", "mismatch": "warn", "building": "acc"}.get(st["state"], "idle")
    return {"code": st["state"], "label": label, "tone": tone}


def _sample_source(web, sample: dict, *, missing: str = "録画なし") -> str:
    if not sample.get("external_title"):
        return web.dt(sample["recorded_at"], "%Y/%m/%d %H:%M") if sample["recorded_at"] else missing
    fmt = "%Y/%m/%d" if sample.get("date_only") else "%Y/%m/%d %H:%M:%S"
    when = web.dt(sample["recorded_at"], fmt) if sample["recorded_at"] else "日付不明"
    return f"{when}・外部動画・{sample['external_title']}"


def _sample(web, s: dict) -> dict:
    return {
        "id": s["id"], "available": s["available"], "current": s["current"],
        "when": _sample_source(web, s),
        "service": SERVICE_LABEL.get(s["platform"], s["platform"]) if s["platform"] else "",
        "where": f"区間{s['segment_no']} · cue#{s['cue']} · {(s['end_ms'] - s['start_ms']) / 1000:.1f}秒",
        "verified": web.dt(s["verified_at"], "%Y/%m/%d") if s["verified_at"] else "",
        "href": f"/recordings/{s['session_id']}/timeline?seg={s['segment_id']}" if s["available"] else "",
    }


def voice_map(web, p: dict) -> dict:
    """声のサンプル分布図。座標・類似度・件数だけ（特徴量は出さない）。"""
    d = p["distribution"]
    st = p["status"]
    badges = []
    if st["usable"] < st["required"]:
        badges.append({"tone": "warn", "text": f"照合に使える {st['usable']:,} / {st['required']:,}件"})
    elif st["stale"]:
        badges.append({"tone": "acc", "text": f"照合に使える {st['usable']:,}件"})
    if d["bias"] == "single":
        badges.append({"tone": "warn", "text": "偏り：1本の録画だけ"})
    elif d["bias"] == "dominant":
        badges.append({"tone": "warn", "text": f"偏り：1本の録画が{d['top_pct']}%"})
    if d["rare"]:
        badges.append({"tone": "idle", "text": f"珍しい声 {d['rare']:,}件"})
    out = {"ok": d["state"] == "ok", "badges": badges, "current": d["current"], "map_min": d["map_min"],
           "rare_min": d["rare_min"], "rare": d["rare"], "rare_judged": d["rare_judged"], "bias": d["bias"],
           "width": d["width"], "height": d["height"], "center": d["center"], "points": [], "band": [], "legend": []}
    if not out["ok"]:
        return out
    sources = len(d["sources"]) + (d["other"]["recordings"] if d["other"] else 0)
    out["summary"] = (f"現在のモデルのサンプル{d['current']}件を、声の似かたに応じて平面に並べた図です。出典の録画は{sources}本。"
                      + (f"珍しい声は{d['rare']}件。" if d["rare"] else "") + ("1本の録画に偏っています。" if d["bias"] else ""))
    for pt in d["points"]:
        when = _sample_source(web, pt)
        label = f"{when} cue#{pt['cue']}、中心との類似 {pt['center_sim']:.2f}"
        if pt["rare"]:
            label += f"、珍しい声（ほかのサンプルの重心との類似 {pt['loo_sim']:.2f}）"
        out["points"].append({"x": pt["x"], "y": pt["y"], "r": pt["r"], "ring": pt["r"] + 4, "rare": pt["rare"],
                              "cat": "other" if pt["color"] is None else str(pt["color"]), "label": label})
    x = 0.0
    for s in d["sources"]:
        out["band"].append({"cat": str(s["color"]), "x": f"{x:.3f}", "w": f"{s['share'] * 100:.3f}"})
        x += s["share"] * 100
        src = _sample_source(web, s, missing="出典の録画なし")
        if s["platform"]:
            src += f" · {SERVICE_LABEL.get(s['platform'], s['platform'])}"
        out["legend"].append({"cat": str(s["color"]), "source": src, "count": f"{s['count']:,}件 ({s['pct']}%)"})
    if d["other"]:
        out["band"].append({"cat": "other", "x": f"{x:.3f}", "w": f"{d['other']['share'] * 100:.3f}"})
        out["legend"].append({"cat": "other", "source": f"その他 {d['other']['recordings']:,}本の録画",
                              "count": f"{d['other']['count']:,}件 ({d['other']['pct']}%)"})
    c = d["center"]
    out["cross"] = f"M {c['x'] - 7} {c['y']} H {c['x'] + 7} M {c['x']} {c['y'] - 7} V {c['y'] + 7}"
    return out


def _toc(sections: list[tuple[str, str, int | None]]) -> list[dict]:
    return [{"id": key, "label": label + (f" {count:,}" if count is not None else "")} for key, label, count in sections]


def account_panel(web, streamer_id: str) -> dict | None:
    """結び付いた配信者のいないアカウント1件の対象。結び付いていれば配信者の対象を返す。"""
    model = web._streamer_detail_model(streamer_id)
    if model is None:
        return None
    r = model["r"]
    if r.get("speaker_profile_id"):
        found = profile_panel(web, r["speaker_profile_id"], selected=r["id"])
        if found is not None:
            # 行から開いたときは URL と部分更新の先をその行のままにする（同じ配信者の内容を返す）。
            return {**found, "url": f"/streamers/{r['id']}", "src": f"/partials/streamers/{r['id']}/panel"}
    stats = model["stats"]
    accounts = [_account(web, {**r, "stats": stats})]
    regulars = [_regular(item, r["platform"], r["normalized_id"]) for item in model["regulars"]]
    recent = recordings.recent(web, 5, r["platform"], r["normalized_id"])
    heat = heatmap(web, web.recorder.activity_heatmap([(r["platform"], r["normalized_id"])], web.zone()))
    live = any(a["state"]["code"] == "live" for a in accounts)
    rec = any(a["state"]["code"] == "recording" for a in accounts)
    toc = [("ov", "概要", None), ("acc", "アカウント", 1), ("rec", "録画", len(recent))]
    if regulars:
        toc.append(("reg", "常連", None))
    if heat:
        toc.append(("heat", "時間帯", None))
    toc.append(("voice", "声", None))
    return {
        "kind": "account", "id": r["id"], "key": f"s{r['id']}", "name": r["display_name"],
        "url": f"/streamers/{r['id']}", "src": f"/partials/streamers/{r['id']}/panel",
        "avatar": avatar(r["display_name"], f"{r['platform']}:{r['normalized_id']}"),
        "account_count": 1, "live": live, "recording": rec, "selected": r["id"],
        "history_url": history_url(r["platform"], r["normalized_id"]),
        "stats": _stats(web, stats, r.get("last_live_at"), None),
        "accounts": accounts, "toc": _toc(toc), "recent": recent,
        "regulars": regulars[:10], "regulars_of": "", "heat": heat, "profile": None,
        "profiles": [_profile_summary(item) for item in model["profiles"]],
        "hints": [{"id": item["id"], "name": item["name"]} for item in model["profile_hints"]],
        "linkable": [], "suggestions": [], "voice": None, "samples": [], "sample_head": PANEL_SAMPLE_HEAD,
        "delete": {"accounts": 1, "recordings": stats["sessions"] or 0, "samples": 0},
    }


def profile_panel(web, profile_id: str, *, selected: int | None = None) -> dict | None:
    model = web._profile_model(profile_id)
    if model is None:
        return None
    p, total = model["p"], model["total"]
    accounts = [_account(web, a) for a in p["accounts"]]
    listed = [a for a in accounts if a["listed"]]
    last_live = max((a.get("last_live_at") for a in p["accounts"] if a.get("last_live_at")), default=None)
    recent = recordings.recent_for_accounts(web, [(a["platform"], a["normalized_id"]) for a in p["accounts"]], 5, profile_id=p["id"])
    # 常連はアカウント単位の集計。選んだ行のアカウント（無ければ一覧に載る最初のアカウント）で示す。
    regulars, regulars_of = [], ""
    base = next((a for a in p["accounts"] if a["id"] == selected), None) or next(
        (a for a in p["accounts"] if a.get("registered", True) and not a.get("archived_at")), None)
    if base is not None:
        regulars = [_regular(item, base["platform"], base["normalized_id"])
                    for item in comment_stats.regulars(web.service.engine, base["platform"], base["normalized_id"])]
        if len(p["accounts"]) > 1:
            regulars_of = f"{base['display_name']}（{SERVICE_LABEL.get(base['platform'], base['platform'])}）"
    heat = heatmap(web, model["heatmap"])
    samples = [_sample(web, s) for s in p["samples"]]
    toc = [("ov", "概要", None), ("acc", "アカウント", len(accounts)), ("rec", "録画", len(recent))]
    if regulars:
        toc.append(("reg", "常連", None))
    if heat:
        toc.append(("heat", "時間帯", None))
    toc.append(("voice", "声", p["status"]["total"]))
    return {
        "kind": "profile", "id": p["id"], "key": f"p{p['id']}", "name": p["name"],
        "url": f"/streamers/profiles/{p['id']}", "src": f"/partials/streamers/profiles/{p['id']}/panel",
        "avatar": avatar(p["name"], f"profile:{p['id']}"), "account_count": len(accounts),
        "live": any(a["state"]["code"] == "live" for a in listed),
        "recording": any(a["state"]["code"] == "recording" for a in listed),
        "selected": selected, "history_url": "/recordings?" + urlencode({"account": f"profile/{p['id']}"}),
        "stats": _stats(web, total, last_live, p["status"]["total"]),
        "accounts": accounts, "toc": _toc(toc), "recent": recent, "regulars": regulars[:10], "regulars_of": regulars_of,
        "heat": heat, "profile": {"id": p["id"], "name": p["name"]}, "profiles": [], "hints": [],
        "linkable": [{"id": row["id"], "label": f"{row['display_name']}（{SERVICE_LABEL.get(row['platform'], row['platform'])} · @{row['normalized_id']}）"}
                     for row in model["linkable"]],
        "suggestions": [{"id": row["id"], "name": row["display_name"], "service": SERVICE_LABEL.get(row["platform"], row["platform"]),
                         "nid": row["normalized_id"]} for row in model["suggestions"]],
        "voice": {"status": voice_status(p["status"]), "total": p["status"]["total"], "stale": p["status"]["stale"],
                  "recordings": p["recording_count"], "speech": web.hms(p["speech_ms"], ms=True),
                  "needs_samples": not p["status"]["total"] or p["status"]["state"] == "building",
                  "map": voice_map(web, p) if p["status"]["total"] else None},
        "samples": samples, "sample_head": PANEL_SAMPLE_HEAD, "regen_pending": web.service.external.pending_regeneration_count(p["id"]),
        "delete": {"accounts": len(accounts), "recordings": total["sessions"] or 0, "samples": p["status"]["total"]},
    }
