"""状態の判定（R1：web.py の判定を意味のまま移植）。

返すのは状態のコード・表示名・理由のコードだけで、CSSクラスや記号は返さない（QML への配慮 Q-2）。
見た目（色・記号・アイコン）への対応はテンプレートの部品が持つ。
旧実装と同じ入力で同じ判定になることは tests/test_webui_status.py の比較試験で確かめる。
"""

from __future__ import annotations

from ..comment_srt import COMMENT_DONE_STATES
from ..tiktok import USER_NOT_FOUND_REASON

# ------------------------------------------------------------------ 表示名

SRT_LABEL = {
    "unexported": "未出力", "valid": "完了", "none": "対象なし", "held": "保留", "pending": "待機中",
    "running": "処理中", "failed": "失敗", None: "—",
}
SPEECH_LABEL = {
    "needs_transcription": "再文字起こしが必要", "pending": "待機中", "running": "処理中", "completed": "完了",
    "empty": "発話なし", "failed": "失敗", "blocked": "保留", None: "—",
}
ASS_LABEL = {
    "pending": "待機中", "running": "処理中", "completed": "完了", "partial": "部分結果", "empty": "対象なし",
    "failed": "失敗", "blocked": "保留", "needs_regen": "再生成必要", None: "—",
}
COMMENT_LABEL = {
    "complete": "収集完了", "partial": "一部のみ", "failed": "収集失敗", "active": "収集中",
    "restricted": "アクセス制限", "changed_broadcast": "配信変更", "unsynced": "同期未確定",
}
COMMENT_SEGMENT_LABEL = {
    "active": "収集中", "assigned": "完了", "empty": "対象なし", "failed": "収集失敗", "partial": "一部のみ",
    "restricted": "アクセス制限", "changed_broadcast": "配信変更", "unsynced": "同期不能", "unknown": "状態不明",
    None: "—",
}
MONITOR_LABEL = {"LIVE": "配信中", "OFFLINE": "オフライン", "UNKNOWN": "状態不明", "ERROR": "エラー", "DISABLED": "監視OFF"}
# 配信状態の色調（live／idle／error／warn）。表示の分類で、CSSクラスではない。
MONITOR_TONE = {"LIVE": "live", "OFFLINE": "idle", "DISABLED": "idle", "ERROR": "err"}
VIDEO_LABEL = {
    "saved": "保存済み", "partial": "一部のみ", "held": "保留", "failed": "録画失敗", "comment_only": "コメントのみ",
    "none": "録画なし", "interrupted": "中断",
}
RECORDED_LABEL = "収録済み"
NOT_GENERATED_LABEL = "未生成"
AUTO_HOLD_LABEL = {
    "end_state_unpersisted": "終了未保存",
    "max_concurrent_recordings": "録画枠待ち",
    "media_unavailable": "保存先未成立",
    "twitcasting_auth": "認証未設定",
    "scheduler_disabled": "保守モード",
}
SUPPRESS_BADGE = {"manual_stop": "手動停止で自動録画停止", "ended_unconfirmed": "終了未確認で自動録画停止"}
SUPPRESS_NOTICE = {
    "ended_unconfirmed": "終了を確認できないため、この配信の自動録画は止めています。続きは手動録画で開始できます。",
    "manual_stop": "手動停止により、この配信の自動録画は止めています。確定後は手動録画で開始できます。",
}

# ------------------------------------------------------------------ 字幕の状態（区間ごと → 1つ）

SUBTITLE_KINDS = (
    ("comment_list", "コメント", COMMENT_SEGMENT_LABEL),
    ("speech_list", "文字起こし", SPEECH_LABEL),
    ("ass_list", "ASS", ASS_LABEL),
)
_KIND_LABELS = {"srt_list": SRT_LABEL, **{column: labels for column, _, labels in SUBTITLE_KINDS}}
_DONE = {"valid", "completed", "empty", "assigned"}
_NONE = {"none", None}
_PRIORITY = (
    ("fail", {"failed"}),
    ("part", {"held", "blocked", "partial", "needs_transcription", "needs_regen", "restricted", "changed_broadcast", "unsynced", "unknown"}),
    ("run", {"running", "pending", "active"}),
    ("none", {"unexported"}),
)


def subtitle_state(states: list[str | None], labels: dict) -> dict:
    """1種類の字幕の区間ごとの状態から、代表の状態コードと表示語を返す。

    code は ok（完了）・part（要確認）・fail（失敗）・run（処理中・待機中）・none（なし・未生成）。
    waiting は代表が待機中（pending）のとき真。"""
    total = len(states)
    if not total:
        return {"code": "none", "label": "対象の動画なし", "waiting": False}
    if labels is COMMENT_SEGMENT_LABEL or labels is SPEECH_LABEL:
        recorded = states.count("assigned" if labels is COMMENT_SEGMENT_LABEL else "completed")
        empty = states.count("empty")
        if empty == total:
            return {"code": "none", "label": labels["empty"], "waiting": False}
        if recorded + empty == total:
            text = f"{RECORDED_LABEL} {recorded}/{total}" if total > 1 else RECORDED_LABEL
            if empty:
                text += f"（{labels['empty']} {empty}）"
            return {"code": "ok", "label": text, "waiting": False}
    if labels is SRT_LABEL and all(state == "none" for state in states):
        return {"code": "none", "label": labels["none"], "waiting": False}
    if all(state in _NONE for state in states) and not (labels is SRT_LABEL and "none" in states):
        return {"code": "none", "label": NOT_GENERATED_LABEL, "waiting": False}
    done_states = _DONE | {"none"} if labels is SRT_LABEL else _DONE
    done = sum(state in done_states for state in states)
    worst = None
    for code, members in _PRIORITY:
        hit = next((state for state in states if state in members), None)
        if hit:
            worst = (code, labels.get(hit, hit), hit)
            break
    if worst is None:
        code, label, hit = ("ok", "完了", None) if done == total else ("none", "一部未生成", None)
    else:
        code, label, hit = worst
    text = f"{label} {done}/{total}" if total > 1 else (labels.get(states[0], states[0]) if worst is None and done else label)
    return {"code": code, "label": text, "waiting": hit == "pending"}


def subtitle_kind_state(state: str | None, key: str) -> dict:
    """区間1つ・字幕1種の状態。key は "srt_list" か SUBTITLE_KINDS の列名。"""
    return subtitle_state([state], _KIND_LABELS[key])


def _split(raw) -> list[str | None]:
    # 未生成は recorder.history が "-" で返す（"" は旧形式・試験用）。
    return [None if part in {"", "-"} else part for part in raw.split(",")] if raw else []


def subtitle_states(row: dict) -> list[dict]:
    """録画1件の字幕3種（コメント・文字起こし・ASS）。"""
    out = []
    ass_kinds = _split(row.get("ass_kind_list"))
    for key, name, labels in SUBTITLE_KINDS:
        cell = subtitle_state(_split(row.get(key)), labels)
        if key == "ass_list" and ass_kinds and cell["code"] in ("ok", "part"):
            ext = sum(kind == "extended" for kind in ass_kinds)
            std = sum(kind == "standard" for kind in ass_kinds)
            if ext == len(ass_kinds):
                cell["label"] += "（拡張）"
                cell["extended"] = True
            elif ext:
                cell["label"] += f"（拡張 {ext}/{len(ass_kinds)}）"
            elif std:
                cell["label"] += "（標準）"
        out.append({**cell, "name": name})
    return out


# ------------------------------------------------------------------ 録画の処理の流れ

# 段：key・短い名前・ツールチップの名前。SRT は Z3 で加えた5段目（コメントSRT・音声SRTの出力）。
PIPELINE_STAGES = (
    ("video", "録画", "動画"), ("comment", "コメント", "コメント"), ("speech", "文字起こし", "音声"),
    ("ass", "ASS", "ASS"), ("srt", "SRT", "SRT"),
)


STALL_SINCE = {"waiting_video": "最終映像から", "waiting_audio": "最終音声から"}


def stall(active: dict | None) -> dict | None:
    """受信待ちの経過（UI§5.5）：全体の書込停止は「最終書込から」、片側の停滞は該当側の最終受信から。無ければ None。"""
    since = (active or {}).get("stalled_since")
    if not since or (active or {}).get("stopping"):
        return None
    return {"label": STALL_SINCE.get(active.get("recording_phase"), "最終書込から"),
            "since": since.isoformat() if hasattr(since, "isoformat") else str(since)}


def video_state(row: dict, active: dict | None) -> dict:
    """動画の段（保存結果）。録画中・取得中の行は進行中。code の rec は取得中。"""
    if active and not row.get("ended_at"):
        if active.get("stopping"):
            return {"code": "run", "label": "停止処理中"}
        if active.get("receiving", active.get("recording")):
            return {"code": "rec", "label": "取得中"}
        return {"code": "run", "label": active.get("recording_label") or "取得中"}
    if not row.get("ended_at"):
        return {"code": "part", "label": VIDEO_LABEL["interrupted"]}
    if row.get("recording_failed"):
        return {"code": "fail", "label": VIDEO_LABEL["failed"]}
    if row.get("held_count") and not row.get("file_count"):
        return {"code": "part", "label": VIDEO_LABEL["held"]}
    if row.get("unverified_count") and row.get("file_count"):
        return {"code": "part", "label": VIDEO_LABEL["partial"]}
    if row.get("file_count"):
        return {"code": "ok", "label": VIDEO_LABEL["saved"]}
    if row.get("comments"):
        return {"code": "none", "label": VIDEO_LABEL["comment_only"]}
    return {"code": "part", "label": VIDEO_LABEL["none"]}


def _breakdown(numbers, states, key, kinds=None) -> str:
    parts = []
    for index, (number, state) in enumerate(zip(numbers, states)):
        text = subtitle_kind_state(state, key)["label"]
        if key == "ass_list" and kinds and kinds[index] == "extended":
            text += "（拡張）"
        parts.append(f"区間{number} {text}")
    return "・".join(parts)


def _comment_state(row: dict, cell: dict, states: list) -> dict:
    """確定動画がない間も、セッションの収集状態と確定欠損を示す。"""
    state = row.get("comment_state")
    if row.get("origin") == "external" and state == "unsynced":
        # 取り込んだコメントの時刻の基準が未確定（通常録画の「同期不能」とは別。利用者が確定すると解消する）
        return {"code": "part", "label": COMMENT_LABEL["unsynced"], "waiting": False}
    if not states and state:
        if state in COMMENT_DONE_STATES:
            cell = ({"code": "ok", "label": "収集完了", "waiting": False} if row.get("comments")
                    else {"code": "none", "label": "対象なし", "waiting": False})
        else:
            cell = subtitle_state([state if state in COMMENT_SEGMENT_LABEL else "unknown"], COMMENT_SEGMENT_LABEL)
    if row.get("comment_gap") or state == "partial":
        if cell["code"] in ("ok", "none"):
            return {"code": "part", "label": COMMENT_LABEL["partial"], "waiting": False}
        if cell["code"] == "part":
            primary = states[0] if states else state
            if primary != "partial":
                cell["note"] = COMMENT_LABEL["partial"]
            elif "unsynced" in states:
                cell["note"] = COMMENT_SEGMENT_LABEL["unsynced"]
    return cell


def _get(seg, name):
    return seg[name] if isinstance(seg, dict) else getattr(seg, name, None)


def srt_state(segs: list) -> dict:
    """5段目：コメントSRT・音声SRTの出力をまとめた状態。区間がなければ対象なし。

    失敗 > 保留 > 処理中・待機中 > 未出力 > 完了の順で代表を選び、対象なしは完了と同じに数える。"""
    states = []
    for seg in segs:
        # 出力状態が未記録でファイルがあれば完了（録画詳細の srt_output_cell と同じ扱い）。
        states.append(_get(seg, "srt_state") or ("valid" if _get(seg, "srt_path") else "unexported"))
        states.append(_get(seg, "speech_export_state") or ("valid" if _get(seg, "speech_path") else "unexported"))
    if not states:
        return {"code": "none", "label": "対象の動画なし", "waiting": False}
    if all(state == "none" for state in states):
        return {"code": "none", "label": SRT_LABEL["none"], "waiting": False}
    for code, members in _PRIORITY:
        hit = next((state for state in states if state in members), None)
        if hit:
            label = "未出力" if hit == "unexported" else f"{SRT_LABEL.get(hit, hit)}"
            return {"code": code, "label": label, "waiting": hit == "pending"}
    return {"code": "ok", "label": "完了", "waiting": False}


def pipeline(row: dict, active: dict | None, segs: list | None = None) -> list[dict]:
    """録画1件の処理の流れ（録画・コメント・文字起こし・ASS・SRT の5段）。

    各段：key・name（短い名前）・code・label・word（記号の横に出す語。完了は空）・tip（ツールチップと読み上げ）・notes。
    前の4段は旧 history_flow と同じ判定、SRT 段は両SRTの出力をまとめる。"""
    segs = segs or []
    ass_states = [
        "needs_regen" if _get(seg, "ass_needs_regen") and _get(seg, "ass_state") == "completed" else _get(seg, "ass_state")
        for seg in segs
    ]
    if "needs_regen" in ass_states:
        row = {**row, "ass_list": ",".join(state or "-" for state in ass_states)}
    cells = subtitle_states(row)
    comment_states = row["comment_list"].split(",") if row.get("comment_list") else []
    cells[0] = _comment_state(row, cells[0], comment_states)
    stages = [video_state(row, active), *cells, srt_state(segs)]
    breakdowns, missing = {}, []
    if len(segs) > 1:
        numbers = [_get(seg, "segment_no") for seg in segs]
        if any(_get(seg, "ass_path") and _get(seg, "ass_kind") == "extended" for seg in segs):
            missing = [
                _get(seg, "segment_no") for seg in segs
                if not (_get(seg, "ass_path") and _get(seg, "ass_kind") == "extended")
                and _get(seg, "speech_state") not in ("empty", "pending", "running")
            ]
        if len(comment_states) == len(segs):
            breakdowns["comment"] = _breakdown(numbers, comment_states, "comment_list")
        breakdowns["speech"] = _breakdown(numbers, [_get(seg, "speech_state") for seg in segs], "speech_list")
        breakdowns["ass"] = _breakdown(numbers, ass_states, "ass_list", [_get(seg, "ass_kind") for seg in segs])
    flow = []
    for (key, name, full), cell in zip(PIPELINE_STAGES, stages):
        code = cell["code"]
        if key == "ass" and code == "ok" and "拡張" in cell["label"]:
            code = "ext"
        tip = f"{full}：{cell['label']}"
        if key in breakdowns:
            tip += f"（{breakdowns[key]}）"
        notes = []
        if cell.get("note"):
            notes.append(("warn", cell["note"]))
        if key in ("comment", "speech"):
            found = {_get(seg, "srt_state") if key == "comment" else _get(seg, "speech_export_state") for seg in segs}
            for state, tone in (("failed", "err"), ("held", "warn")):
                if state in found:
                    notes.append((tone, f"SRT出力{SRT_LABEL[state]}"))
        if notes:
            tip += "・" + "・".join(text for _, text in notes)
        if key == "video" and row.get("uncertain_gap_count"):
            # 境界未照合などの未確認区間は保存結果を変えず、説明だけに添える（詳細の欠損の内訳で確認）
            tip += "・末尾など未確認の区間があります（詳細で確認）"
        if key == "ass" and missing:
            detail = "・".join(f"区間{no}" for no in missing) + "は拡張ASSなし"
            tip += f"・{detail}"
            notes.append(("muted", detail if len(missing) <= 2 else f"拡張ASSなし {len(missing)}区間"))
        flow.append({
            "key": key, "name": name, "code": code, "label": cell["label"], "notes": notes, "tip": tip,
            "waiting": bool(cell.get("waiting")),
            "word": "" if code in ("ok", "ext") or cell["label"] == "対象の動画なし" else cell["label"],
        })
    return flow


# ------------------------------------------------------------------ 配信者

STREAMER_VIEW_LABEL = {"": "登録", "monitored": "監視中", "live": "配信中", "error": "エラー", "off": "監視OFF"}
STREAMER_VIEWS = tuple(STREAMER_VIEW_LABEL)


def monitor_status(state: str, reason: str | None = None) -> dict:
    """配信状態。code は状態のコード（live・offline・off・error・unknown・unavailable）、tone は色調。

    LIVE資格のない応答だけ「配信不可」にする（通信障害や不明をオフラインへ置き換えない）。"""
    if state == "UNKNOWN" and reason == USER_NOT_FOUND_REASON:
        return {"code": "unavailable", "tone": "idle", "label": "配信不可"}
    code = {"LIVE": "live", "OFFLINE": "offline", "DISABLED": "off", "ERROR": "error", "UNKNOWN": "unknown"}.get(state, "unknown")
    return {"code": code, "tone": MONITOR_TONE.get(state, "warn"), "label": MONITOR_LABEL.get(state, "状態不明")}


def monitor_resolved(state: str, reason: str | None = None) -> bool:
    """配信中件数を未確認にしないでよいか。配信不可は配信していない事実として扱う。"""
    return state in {"LIVE", "OFFLINE"} or (state == "UNKNOWN" and reason == USER_NOT_FOUND_REASON)


def streamer_view_match(row: dict, view: str) -> bool:
    if view == "monitored":
        return bool(row["monitoring_enabled"])
    if view == "live":
        return bool(row["monitoring_enabled"]) and row["monitor_state"] == "LIVE"
    if view == "error":
        return bool(row["monitoring_enabled"]) and row["monitor_state"] in ("ERROR", "UNKNOWN") and bool(row.get("last_error"))
    if view == "off":
        return not row["monitoring_enabled"]
    return True


# 既定順のまとまり（Z3）：配信中・エラー・待機中・監視OFF。エラーは表示の切替「エラー」と同じ条件。
STREAMER_GROUPS = (("live", "配信中"), ("error", "エラー"), ("idle", "待機中"), ("off", "監視OFF"))


def streamer_group(row: dict) -> str:
    if not row["monitoring_enabled"]:
        return "off"
    if streamer_view_match(row, "live"):
        return "live"
    if streamer_view_match(row, "error"):
        return "error"
    return "idle"


def streamer_status(row: dict) -> dict:
    """一覧・パネルの状態の1語。録画中・停止処理中は配信状態より優先する。

    code：recording・stopping・live・offline・off・error・unknown・unavailable。hold は自動録画の保留の表示名。"""
    if row.get("recording_stopping"):
        status = {"code": "stopping", "tone": "warn", "label": "停止処理中"}
    elif row.get("recording_active"):
        status = {"code": "recording", "tone": "rec", "label": "録画中"}
    elif not row.get("monitoring_enabled"):
        status = {"code": "off", "tone": "idle", "label": "監視OFF"}
    else:
        status = monitor_status(row.get("monitor_state") or "UNKNOWN", row.get("last_error"))
    return {**status, "hold": row.get("auto_hold")}
