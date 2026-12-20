"""設定：カテゴリ・主要19項目・認証情報・AI機能の準備。"""

from __future__ import annotations

from ... import settings_meta as meta
from ...secrets_env import LABELS, SPEECH_LABELS

SECRET_TEXT = {
    "unverified": "変更結果は未確認です。設定状態を再確認してください",
    "unset": "未登録", "stored": "登録済み（値は表示しません）",
    "environment": "環境変数で設定済み（画面からは変えられません）",
    "unreadable": "復号できません（別のWindowsユーザー・PCで保存された値です。再入力してください）",
}
SPEECH_SECRET_UNSET = "未登録（公開モデルは認証なしで取得できます）"
PACK_STATE = {
    "ready": ("ok", "準備済み"), "downloading": ("run", "準備中"), "waiting": ("wait", "待機中"),
    "failed": ("err", "失敗"), "update_available": ("warn", "更新あり"),
}
MODEL_STATE = {
    "ready": ("ok", "取得済み"), "downloading": ("run", "取得中"), "waiting": ("wait", "待機中"),
    "failed": ("err", "取得失敗"), "cancelled": ("idle", "中止済み"),
}
RUNTIME_STATE = {
    "ready": ("ok", "準備済み"), "downloading": ("run", "構築中"), "waiting": ("wait", "待機中"),
    "update_available": ("warn", "更新あり"), "failed": ("err", "構築失敗"), "cancelled": ("idle", "中止済み"),
}
PURPOSES = (("speech", "音声認識"), ("extended_ass", "拡張ASS（話者の推定）"), ("alignment", "字幕の時刻合わせ（任意）"))


def _show(value) -> str:
    return ("有効" if value else "無効") if isinstance(value, bool) else meta.display_token(value)


def _secret(item: dict, speech: bool) -> dict:
    text = SPEECH_SECRET_UNSET if speech and item["state"] == "unset" else SECRET_TEXT[item["state"]]
    return {"ref": item["ref"], "label": item["label"], "state": item["state"], "text": text,
            "stored": item["state"] in ("stored", "unreadable"), "locked": item["state"] == "environment"}


def models(web) -> dict:
    """AI機能の準備（パック・ランタイム・モデル）。部分更新でも同じ形。"""
    setup = web.service.models.setup_status()
    env, active, rt = setup["environment"], setup["active"], setup["runtime"]
    gpu = (f"GPU：{env['gpu_name'] or 'NVIDIA GPU'}" + (f"（ドライバ {env['driver_version']}）" if env.get("driver_version") else "")
           if env["has_gpu"] else "GPU：未検出（CPU で動作）")
    parts = [gpu]
    if env.get("data_free_bytes") is not None:
        parts.append(f"保存先空き {web.size(env['data_free_bytes'])}")
    if env.get("metered_connection"):
        parts.append("従量制課金回線（自動準備は待機）")
    progress = None
    if active:
        detail = active.get("paused_reason") or (
            f"{web.size(active['downloaded_bytes'])} / {web.size(active['total_bytes'])}" if active.get("total_bytes") else "")
        progress = {"label": (active.get("label") or "AI機能を準備中") + (f" · {active['step']}" if active.get("step") else ""),
                    "pct": active.get("progress") or 0, "detail": detail}
    packs = []
    for pack in setup["packs"]:
        tone, label = PACK_STATE.get(pack["state"], ("idle", "未準備"))
        packs.append({"id": pack["id"], "label": pack["label"], "description": pack["description"],
                      "eligible": pack["eligible"], "checked": pack["default_checked"], "reason": pack.get("reason") or "",
                      "size": "準備済み" if pack["state"] == "ready" else f"目安 {web.size(pack['remaining_bytes'])}",
                      "tone": tone, "badge": label})
    rt_tone, rt_label = RUNTIME_STATE.get(rt["state"], ("idle", "未構築"))
    runtime = {
        "name": rt["name"], "label": rt["label"], "tone": rt_tone, "badge": rt_label, "error": rt.get("error") or "",
        "meta": ({"managed": "アプリ管理環境に構築済み", "legacy": "開発環境の既存ランタイムを利用中"}.get(
            rt.get("source"), "GPU対応機で「まとめて準備」または右のボタンから自動構築します")
            + (f" · {rt['step']}" if rt.get("step") and rt["state"] in ("downloading", "waiting") else "")),
        "busy": rt["state"] in ("downloading", "waiting"),
        "can_build": rt["state"] not in ("ready", "downloading", "waiting") and env.get("alignment_eligible", False),
        "action": "更新する" if rt["state"] == "update_available" else ("再試行" if rt["state"] in ("failed", "cancelled") else "ランタイムを構築"),
    }
    groups = []
    for purpose, title in PURPOSES:
        rows = []
        for m in setup["models"]:
            if m["purpose"] != purpose:
                continue
            tone, label = MODEL_STATE.get(m["state"], ("idle", "未取得"))
            busy = m["state"] in ("downloading", "waiting")
            rows.append({
                "name": m["name"], "label": m["label"], "in_use": bool(m["purpose"] == "speech" and m.get("in_use")),
                "note": meta.MODEL_NOTES.get(m["name"], ""), "tone": tone, "badge": label, "busy": busy,
                "progress": f"{m.get('progress') or 0}%" + (f" · {m['step']}" if m.get("step") else "") if busy else "",
                "env": ("別実行環境（align-env）：" + ("準備済み" if m.get("environment_ready") else "未構築")) if purpose == "alignment" else "",
                "error": m.get("error") or "",
                "can_get": m["state"] not in ("ready", "downloading", "waiting") and not (purpose == "alignment" and not env.get("alignment_eligible", False)),
                "action": "再開" if m["state"] == "cancelled" else ("再試行" if m["state"] == "failed" else "モデルを取得"),
            })
        groups.append({"title": title, "rows": rows})
    return {"env": " · ".join(parts), "progress": progress, "packs": packs, "runtime": runtime, "groups": groups}


def model(web) -> dict:
    found = web.settings_model()
    categories = []
    for index, name in enumerate(meta.CATEGORIES):
        rows = []
        for r in found["rows"]:
            if r["category"] != index:
                continue
            rows.append({
                "key": r["key"], "id": r["id"], "label": r["label"], "help": r["help"], "kind": r["kind"], "unit": r["unit"],
                "value": r["value"], "initial": ("true" if r["value"] else "false") if r["kind"] == "bool" else str(r["value"]),
                "choices": [{"value": v, "label": label} for v, label in r["choices"]],
                "range": r["range"], "ident": r["ident"],
                "when": "" if r["when"] in ("保存後", "保存直後") else r["when"],
                "pending": _show(r["effective"]) if r["pending"] else "",
                "default": _show(r["default"]) if r["default"] != r["value"] else "",
            })
        categories.append({"index": index, "id": f"cat-{index}", "name": name, "rows": rows})
    secrets = [_secret(item, False) for item in web.secret_states(LABELS)]
    trial = web.preparation.status() if getattr(web, "preparation", None) else None
    login_secrets = []
    if getattr(web, "instagram_credentials", None):
        entries = login_secrets if trial and trial["auth_only"] else secrets
        for ref, (name, label) in web.instagram_credentials.items():
            entries.append(_secret({"ref": ref, "label": f"Instagram Live（{label}）",
                                    "state": web.service.secrets.state(name)}, False))
    speech_secrets = [_secret(item, True) for item in web.secret_states(SPEECH_LABELS)]
    return {"revision": found["revision"], "categories": categories, "field_count": len(found["rows"]),
            "trial": trial, "login_secrets": login_secrets,
            "instagram_login": web.instagram_login.status() if getattr(web, "instagram_login", None) else None,
            "trial_targets": web.preparation.targets() if getattr(web, "preparation", None) else [],
            "secrets": secrets + speech_secrets}
