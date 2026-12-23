"""録画一覧の工程ごとの絞り込み（UI§11.4、2026-12-24 利用者判断）。

状態名と判定は一覧の「処理の流れ」（status）を使う。「収録済み」「完了」は全区間が済んだ録画だけ
（対象なし・発話なしの区間は済みに数え、全区間がそれだけなら「対象なし」「発話なし」）、
ほかの状態は1区間でも当てはまれば一致する。コメント本文は読まず、「収録済み」と「対象なし」は
録画全体のコメントが0件かで分ける。
"""

from __future__ import annotations

import sqlalchemy as sa

from ..comment_srt import segment_clock_from_row, segment_comment_state
from ..database import EXTERNAL_ORIGIN, broadcasts, comments, segments, sessions
from ..recorder import confirmed_gap, id_list, recording_failed
from . import status

ASS_KINDS = (("extended", "（拡張）"), ("standard", "（標準）"))
_ASS_BY_KIND = ("completed", "partial", "blocked", "needs_regen")


def _ass_options() -> dict[str, str]:
    out = {}
    for state in (*_ASS_BY_KIND, "failed", "pending", "running", "empty"):
        label = status.ASS_LABEL[state]
        if state in _ASS_BY_KIND:
            out.update({f"{state}_{kind}": label + suffix for kind, suffix in ASS_KINDS})
            out[state] = label  # 種類の記録がない区間は、一覧と同じく素の状態名
        else:
            out[state] = label
    out["none"] = status.NOT_GENERATED_LABEL
    return out


_SPEECH = status.SPEECH_LABEL
# 工程 → {値: 表示名}。順序は選択欄の並び順。
OPTIONS: dict[str, dict[str, str]] = {
    "video": status.VIDEO_LABEL,
    "comment": {
        "recorded": status.RECORDED_LABEL,
        **{key: status.COMMENT_SEGMENT_LABEL[key]
           for key in ("partial", "failed", "active", "restricted", "changed_broadcast", "unsynced")},
        "unconfirmed": status.COMMENT_LABEL["unsynced"],
        "empty": status.COMMENT_SEGMENT_LABEL["empty"],
        "unknown": status.COMMENT_SEGMENT_LABEL["unknown"],
    },
    "speech": {
        "recorded": status.RECORDED_LABEL,
        **{key: _SPEECH[key] for key in ("empty", "pending", "running", "failed", "blocked", "needs_transcription")},
        "none": status.NOT_GENERATED_LABEL,
    },
    "ass": _ass_options(),
    "srt": {
        "done": status.SRT_LABEL["valid"],
        **{key: status.SRT_LABEL[key] for key in ("unexported", "pending", "running", "failed", "held", "none")},
    },
}
STAGES = tuple((key, name) for key, name, _ in status.PIPELINE_STAGES)


def _comment_codes(row: dict, segs: list) -> set[str]:
    state = row["comment_state"]
    has = bool(row["comments"])
    tokens = [
        segment_comment_state(state, in_file=has, unsynced=has and segment_clock_from_row(seg) is None)
        for seg in segs
    ]
    cell = status._comment_state(row, status.subtitle_state(tokens, status.COMMENT_SEGMENT_LABEL), tokens)
    if row["origin"] == EXTERNAL_ORIGIN and state == "unsynced":
        return {"unconfirmed"}
    gap = row["comment_gap"] or state == "partial"
    codes = {token for token in tokens if token not in ("assigned", "empty")}
    if codes:
        if gap and cell["code"] == "part":
            codes.add("partial")
        return codes
    if cell["code"] == "ok":
        return {"recorded"}
    if cell["label"] == status.COMMENT_SEGMENT_LABEL["empty"]:
        return {"empty"}
    if cell["label"] == status.COMMENT_LABEL["partial"]:
        return {"partial"}
    if not segs and state:
        return {state if state in status.COMMENT_SEGMENT_LABEL else "unknown"}
    return set()


def _speech_codes(segs: list) -> set[str]:
    states = [seg["speech_state"] for seg in segs]
    if not states:
        return set()
    if all(state in ("completed", "empty") for state in states):
        return {"empty"} if all(state == "empty" for state in states) else {"recorded"}
    return {state or "none" for state in states if state not in ("completed", "empty")}


def _ass_codes(segs: list) -> set[str]:
    cells = [
        ("needs_regen" if seg["ass_needs_regen"] and seg["ass_state"] == "completed" else seg["ass_state"], seg["ass_kind"])
        for seg in segs
    ]
    if not cells:
        return set()

    def code(state: str | None, kind: str | None) -> str:
        if not state:
            return "none"
        return f"{state}_{kind}" if state in _ASS_BY_KIND and kind in ("extended", "standard") else state

    if all(state in ("completed", "empty") for state, _ in cells):
        done = {code(state, kind) for state, kind in cells if state == "completed"}
        return done or {"empty"}
    return {code(state, kind) for state, kind in cells if state not in ("completed", "empty")}


def _srt_codes(segs: list) -> set[str]:
    if not segs:
        return set()
    states = []
    for seg in segs:
        states.append(seg["srt_state"] or ("valid" if seg["srt_path"] else "unexported"))
        states.append(seg["speech_export_state"] or ("valid" if seg["speech_path"] else "unexported"))
    if all(state in ("valid", "none") for state in states):
        return {"none"} if all(state == "none" for state in states) else {"done"}
    return {state for state in states if state not in ("valid", "none")}


def codes(row: dict, segs: list, active: bool = False) -> dict[str, set[str]]:
    """録画1件が各工程のどの選択肢に当てはまるか。segs は有効区間（区間番号順）。"""
    video = set()
    if not (active and not row["ended_at"]):
        label = status.video_state(row, None)["label"]
        video = {key for key, value in status.VIDEO_LABEL.items() if value == label}
    return {
        "video": video, "comment": _comment_codes(row, segs), "speech": _speech_codes(segs),
        "ass": _ass_codes(segs), "srt": _srt_codes(segs),
    }


def _listed(query, conditions: list):
    """録画一覧の対象（recorder.history と同じ）に conditions を掛ける。"""
    return query.select_from(sessions.outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)).where(
        sa.or_(sessions.c.ended_at.is_not(None), sessions.c.recording_state != "active"), *conditions,
    )


def session_ids(engine, conditions: list) -> set[str]:
    with engine.connect() as connection:
        return set(connection.scalars(_listed(sa.select(sessions.c.id), conditions)))


def classify(engine, conditions: list, active_ids: set[str]) -> dict[str, dict[str, set[str]]]:
    """conditions（recorder._history_conditions）に合う一覧対象の録画を、2回の問い合わせで分類する。"""
    s = segments.c
    query = _listed(sa.select(
        sessions.c.id, sessions.c.ended_at, sessions.c.comment_state, sessions.c.origin,
        sa.exists().where(comments.c.session_id == sessions.c.id).label("comments"),
        sa.exists().where(confirmed_gap("comment")).label("comment_gap"),
        recording_failed().label("recording_failed"),
    ), conditions)
    with engine.connect() as connection:
        rows = {row.id: dict(row._mapping) for row in connection.execute(query)}
        valid: dict[str, list] = {session_id: [] for session_id in rows}
        for row in rows.values():
            row.update(file_count=0, unverified_count=0, held_count=0)
        for seg in connection.execute(sa.select(
            s.id, s.session_id, s.segment_no, s.state, s.started_at, s.duration_ms, s.sync_offset_ms,
            s.timeline_shifts_json, s.timeline_shift_enabled, s.speech_state, s.ass_state, s.ass_kind,
            s.ass_needs_regen, s.srt_state, s.speech_export_state, s.srt_path, s.speech_path,
        ).where(s.session_id.in_(id_list(rows))).order_by(s.segment_no.asc(), s.id.asc())).mappings():
            row = rows[seg["session_id"]]
            if seg["state"] == "valid":
                row["file_count"] += 1
                valid[row["id"]].append(seg)
            elif seg["state"] in ("invalid", "pending", "held"):
                row["unverified_count"] += 1
                row["held_count"] += seg["state"] == "held"
    return {session_id: codes(row, valid[session_id], session_id in active_ids) for session_id, row in rows.items()}


def matches(found: dict[str, set[str]], selected: dict[str, str], skip: str = "") -> bool:
    return all(value in found[stage] for stage, value in selected.items() if value and stage != skip)


def options(classified: dict, ids, selected: dict[str, str]) -> list[dict]:
    """工程ごとの選択肢。件数はほかの条件をすべて掛けた値（選べばその件数になる）。
    0件の状態は出さないが、選択中の値は残す。"""
    counts: dict[str, dict[str, int]] = {stage: {} for stage in OPTIONS}
    for session_id in ids:
        found = classified[session_id]
        for stage in OPTIONS:
            if matches(found, selected, stage):
                for value in found[stage]:
                    counts[stage][value] = counts[stage].get(value, 0) + 1
    return [{
        "key": stage, "name": name, "value": selected.get(stage, ""),
        "items": [(value, label, counts[stage].get(value, 0)) for value, label in OPTIONS[stage].items()
                  if counts[stage].get(value) or selected.get(stage) == value],
    } for stage, name in STAGES]
