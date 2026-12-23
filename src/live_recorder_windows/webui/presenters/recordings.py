"""録画の行（ホームの「最近の録画」・統合詳細パネルの「録画」）。処理の流れは status.pipeline。"""

from __future__ import annotations

import shutil

import sqlalchemy as sa

from ...database import EXTERNAL_ORIGIN, STORAGE_REFERENCE, sessions, speaker_profiles, streamers
from ...recorder import MODE_LABEL, SERVICE_LABEL
from ...streamers import avatar_mark
from .. import stage_filters, status


def display_names(web) -> dict[tuple[str, str], str]:
    """（サービス, ID）→ 登録の表示名。一覧から外した配信者も含める。"""
    with web.service.engine.connect() as connection:
        return {(row.platform, row.normalized_id): (row.display_name or "").strip() for row in connection.execute(
            sa.select(streamers.c.platform, streamers.c.normalized_id, streamers.c.display_name))}


def profile_names(web) -> dict[str, str]:
    """配信者プロファイルID → 名前。外部動画は配信者プロファイルを直接指定する。"""
    with web.service.engine.connect() as connection:
        return {row.id: row.name for row in connection.execute(sa.select(speaker_profiles.c.id, speaker_profiles.c.name))}


def source_platforms(web, rows: list[dict]) -> dict[str, str]:
    """外部動画のセッションID → 元の配信サービス（不明なら空）。一括指定の照合に使う。"""
    ids = [row["id"] for row in rows if row.get("origin") == EXTERNAL_ORIGIN]
    if not ids:
        return {}
    with web.service.engine.connect() as connection:
        return {row.id: (row.external_metadata or {}).get("platform") or "" for row in connection.execute(
            sa.select(sessions.c.id, sessions.c.external_metadata).where(sessions.c.id.in_(ids)))}


def platform_choices(web) -> list[tuple[str, str]]:
    """サービスの絞り込みの選択肢（録画一覧・検索）。「外部・不明」は元サービスを指定していない外部動画。"""
    return [(p, SERVICE_LABEL.get(p, p)) for p in web._filter_platforms()] + [("unknown", "外部・不明")]


def _select_block(row: dict, active: bool) -> str:
    """一括処理の対象に選べない理由（録画詳細の削除と同じ文言）。受け付けるかどうかはサーバーが改めて判定する。"""
    if active:
        return "稼働中の録画セッションは削除できません"
    return "" if row.get("ended_at") else "取得が確定終了していないセッションは削除できません"


def external_who(name: str | None) -> dict:
    """外部動画の配信者の表示。アカウントを持たないため、指定したプロファイルの名前（無ければ未指定）。"""
    shown = name or "配信者未指定"
    mark = avatar_mark(shown, f"profile:{shown}")
    return {"name": shown, "full": shown, "avatar": {"mark": mark["mark"], "color": mark["color_index"]}}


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
    profiles = profile_names(web)
    # 区間は web.history_segments の1か所で読む。_history_for_table を通った行はその結果（_segments）を使う。
    missing = [row for row in rows if "_segments" not in row]
    parts = web.history_segments(missing) if missing else {}
    active = {row["id"]: row for row in web.recorder.active_rows()}
    voice = web._active_voice_job()
    out = []
    for row in rows:
        act = active.get(row["id"])
        live = bool(act and not row["ended_at"] and act.get("receiving", act.get("recording")))
        external = row.get("origin") == EXTERNAL_ORIGIN
        if external:
            started = "日付不明" if row.get("started_at_known") is False else (
                web.dt(row.get("started_at"), started_fmt) if row.get("started_at") else "—"
            )
        else:
            started = web.dt(row.get("started_at"), started_fmt) if row.get("started_at") else "—"
        out.append({
            "id": row["id"], "title": (row.get("title") or "").strip() or "無題", "platform": row["platform"],
            "account": row["account"], "external": external, "storage_mode": row.get("storage_mode"),
            "storage": STORAGE_LABEL.get(row.get("storage_mode") or "", ""),
            "service": "外部動画" if external else SERVICE_LABEL.get(row["platform"], row["platform"]),
            "who": external_who(profiles.get(row.get("speaker_profile_id"))) if external else who(names, row["platform"], row["account"]),
            "started": started,
            "mode": MODE_LABEL.get(row.get("mode"), row.get("mode") or ""),
            "duration": web.hms(row["duration_ms"], ms=True) if row.get("duration_ms") else "—",
            "size": web.size(row.get("size_bytes")), "comments": f"{row.get('comments') or 0:,}", "live": live,
            "voice_activity": voice["label"] if voice and voice.get("session_id") == row["id"] else "",
            "pipeline": status.pipeline(row, act, row["_segments"] if "_segments" in row else parts.get(row["id"], [])),
            "quality": quality(row),
            "profile_id": row.get("speaker_profile_id") or "",
            "kind": ("reference" if row.get("storage_mode") == STORAGE_REFERENCE else "managed") if external else "recording",
            "select_block": _select_block(row, act is not None),
        })
    return out


def recent(web, limit: int = 5, platform: str | None = None, account: str | None = None) -> list[dict]:
    """新しい順の録画（録画一覧と同じ recorder.history）。"""
    kwargs = {"account": account, "origin": "recording"} if account else {"origin": "recording"}
    rows, _ = web._history_for_table(1, limit, platform, None, **kwargs)
    return _rows(web, rows)


VIEWS = (("", "すべて"), ("attention", "問題あり"), ("active", "処理中"))
MODES = (("", "すべて"), ("auto", "自動"), ("instant", "手動"))
ORIGINS = (("", "すべて"), ("recording", "通常録画"), ("external", "外部動画"))
STORAGE_MODES = (("", "すべて"), ("managed", "管理コピー"), ("reference", "原本を参照"))
STORAGE_LABEL = {"managed": "管理コピー", "reference": "原本を参照"}
STATES = (("", "すべての状態"), ("valid", "保存済み"), ("held", "保留・録画なし"))
PAGE_SIZES = (50, 100, 200)


def _applied(m: dict) -> list[dict]:
    """適用中の条件（検索・配信者・サービスはツールバーに見えるので除く）。key を外したURLで1件ずつ解除する。"""
    out = []

    def add(key: str, text: str) -> None:
        if m[key]:
            out.append({"key": key, "text": text})

    add("need", f"表示：{dict(VIEWS).get(m['need'], '')}")
    for stage, name in stage_filters.STAGES:
        add(stage, f"{name}：{stage_filters.OPTIONS[stage].get(m[stage], '')}")
    add("date_from", f"開始日（から）：{m['date_from'].replace('-', '/')}")
    add("date_to", f"開始日（まで）：{m['date_to'].replace('-', '/')}")
    add("mode", f"録画方式：{dict(MODES).get(m['mode'], '')}")
    loss = m["loss_filters"].get(m["quality"])
    add("quality", f"欠損：{loss}" if loss else m["quality_filters"].get(m["quality"], ""))
    add("origin", f"由来：{dict(ORIGINS).get(m['origin'], '')}")
    add("storage_mode", f"保存方式：{STORAGE_LABEL.get(m['storage_mode'], '')}")
    add("state", f"録画の状態：{dict(STATES).get(m['state'], '')}")
    return out


def list_model(web, request, *, facets: bool = True) -> dict:
    """録画一覧（UI§11.4）。絞り込みの検証（不正なら 422）と件数は web._recordings_model のまま使う。"""
    m = web._recordings_model(request, facets=facets)
    rows = {row["id"]: row for row in _rows(web, m["rows"], "%H:%M")}
    for session_id, platform in source_platforms(web, m["rows"]).items():
        rows[session_id]["source_platform"] = platform
        if platform:
            rows[session_id]["service"] += f"・{SERVICE_LABEL.get(platform, platform)}"
    days = [{
        "label": day["label"], "count": len(day["rows"]), "live": day["live"],
        "duration": web.hms(day["duration_ms"], ms=True) if day["duration_ms"] else "",
        "size": web.size(day["size_bytes"]) if day["size_bytes"] else "",
        "rows": [rows[r["id"]] for r in day["rows"]],
    } for day in m["days"]]
    params = {
        key: m[key] for key in (
            "q", "platform", "mode", "account", "state", "quality", "need", "origin", "storage_mode", "date_from", "date_to",
            *(stage for stage, _ in stage_filters.STAGES),
        )
    }
    # 「絞り込み」の中の条件の数（開始日は両方で1件）
    extra = sum(
        1 for key in (
            "mode", "state", "quality", "origin", "storage_mode", "date_from", "date_to",
            *(stage for stage, _ in stage_filters.STAGES),
        ) if m[key]
    ) - (1 if m["date_from"] and m["date_to"] else 0)
    return {
        "days": days, "total": m["total"], "counts": m["need_counts"], "params": params, "page": m["page"],
        "pages": m["pages"], "size": m["size"], "filtered": m["filtered"], "extra": extra,
        "broadcasters": m["broadcasters"], "loss_filters": m["loss_filters"], "stages": m["stages"], "applied": _applied(m),
        "platforms": platform_choices(web),
        "modes": MODES, "page_sizes": PAGE_SIZES,
        "origins": ORIGINS, "storage_modes": STORAGE_MODES,
        "running": len(web.recorder.active_rows()), "profiles": profile_names(web),
    }


def import_model(web) -> dict:
    """外部動画の取り込み画面：配信者の候補、録画先、空き容量（確認用）。"""
    external = web.service.external
    with web.service.engine.connect() as connection:
        profiles = [{"id": row.id, "name": row.name} for row in connection.execute(
            sa.select(speaker_profiles.c.id, speaker_profiles.c.name).order_by(speaker_profiles.c.name)
        )]
    try:
        free = shutil.disk_usage(web.service.external.recording_root).free
    except OSError:
        free = None
    return {
        "profiles": profiles, "recording_root": str(external.recording_root), "free_bytes": free,
        "reserve_bytes": int(float(web.settings["storage"]["min_free_gib"]) * 1024**3),
    }


def recent_for_accounts(web, accounts: list[tuple[str, str]], limit: int = 5, profile_id: str | None = None) -> list[dict]:
    """配信者の録画。アカウントを持たない外部動画も、配信者プロファイルの指定で時系列に並べる。"""
    if not accounts and not profile_id:
        return []
    rows, _ = web.recorder.history(1, limit, None, None, accounts=accounts, profile_id=profile_id)
    return _rows(web, rows)
