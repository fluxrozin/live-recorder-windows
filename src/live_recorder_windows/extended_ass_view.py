"""区間ビューワー向けに、管理済み拡張ASSを読み取り専用で解析する（拡張ASS仕様「ビューワー表示」）。

`extended_ass_render.render_extended_ass` の出力形式だけを対象にする。ファイルは変更しない。
"""

from __future__ import annotations

import re

from .comment_srt import TimelineShift, timeline_gaps

_TIME_RE = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{2})$")
_OTHER_SPEAKER_RE = re.compile(r"^S\d{2}$")
_BUCKET_RE = re.compile(r"(T01|S0x|UNK)\(n=(\d+),dur=([\d.]+%)\)")
# `cue#N:理由; segM:cue#N:理由` の1件分（理由の中の `;` は次の識別子が続かなければ理由に含める）
_SAMPLE_ISSUE_RE = re.compile(r"(?:seg(\d+):)?cue#(\d+):(.*?)(?=; (?:seg\d+:)?cue#\d+:|$)")
_SPEECH_OPS = {"split": "split", "comp": "partial_complement", "new": "new", "ovl": "overlap"}
EVENT_KINDS = ("all", "comment", "speech", "gap")
EVENT_SPEAKERS = ("all", "target", "target_sample", "target_candidate", "other", "unknown")
EVENT_TAGS = (
    "all",
    "edited",
    "standard",
    "split",
    "partial_complement",
    "new",
    "overlap_op",
    "uncertain",
    "target_sample",
    "sample_flagged",
    "speaker_short",
    "speaker_uncertain",
    "overlap",
    "ambiguous",
    "review",
    "asr_uncertain",
    "low_confidence",
    "unaligned",
    "no_speech",
    "anomaly",
    "received_fallback",
)


def is_valid_speaker_filter(value: str) -> bool:
    """拡張ASSビューの話者フィルタ値として妥当か（固定分類または S01/S02 等の個別ID）。"""
    return value in EVENT_SPEAKERS or bool(_OTHER_SPEAKER_RE.fullmatch(value))


def _ass_ms(value: str) -> int | None:
    match = _TIME_RE.match(value.strip())
    if not match:
        return None
    h, m, s, cs = (int(part) for part in match.groups())
    return ((h * 60 + m) * 60 + s) * 1000 + cs * 10


def _effect(value: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in value.split(";"):
        key, sep, val = part.partition("=")
        if sep and key.strip():
            out[key.strip()] = val.strip()
    return out


def _text(value: str, wraps: str = "") -> str:
    """`\\N` を改行へ戻す。生成時に折返しで入れた `\\N`（`wr=`）は取り除く。strip はしない。"""
    auto = {int(i) for i in wraps.split(".") if i.isdigit()}
    segments = value.replace("\\n", "\\N").split("\\N")
    out = segments[0]
    for index, segment in enumerate(segments[1:]):
        out += ("" if index in auto else "\n") + segment
    return out


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def _speaker(name: str) -> tuple[str, str | None]:
    if name == "T01:sample":
        return "target_sample", "T01"
    if name == "T01:cand":
        return "target_candidate", "T01"
    if name.endswith(":cand"):
        return "other", name.split(":", 1)[0] or None
    return "unknown", None


def parse_attribution(summary: str) -> dict | None:
    """ヘッダーの話者集計行を表示用に分ける。形式が違えば None（呼び出し側は原文を示す）。"""
    buckets = {name: {"n": int(n), "share": share} for name, n, share in _BUCKET_RE.findall(summary)}
    if set(buckets) != {"T01", "S0x", "UNK"}:
        return None
    fields = dict(re.findall(r"(UNK_short|amb|other_ids)=(\S+)", summary))
    other_ids = fields.get("other_ids", "none")
    return {
        "target": buckets["T01"], "other": buckets["S0x"], "unknown": buckets["UNK"],
        "unknown_short": _int(fields.get("UNK_short")) or 0, "ambiguous": _int(fields.get("amb")) or 0,
        "other_ids": "" if other_ids == "none" else other_ids.replace(",", "・"),
    }


def _header(lines: list[str]) -> dict:
    header: dict = {}
    for line in lines:
        if not line.startswith(";"):
            continue
        body = line[1:].strip()
        # 録画情報の自由記述に含まれる「result_kind=…」などを生成結果として解釈しない。
        if re.match(r"^[A-Za-z-]+:", body):
            continue
        for key in ("result_kind", "speech_generation", "speech_from_last_good", "sync_offset_ms", "timeline_shift_enabled"):
            match = re.search(rf"(?:^|\s){key}=(\S+)", body)
            if match and key not in header:
                header[key] = match.group(1)
        if body.startswith("result_kind=") and "partial_reasons=" in body:
            header["partial_reasons"] = body.split("partial_reasons=", 1)[1].strip()
        elif body.startswith("reference_samples="):
            header["reference_samples"] = body.split("=", 1)[1].strip()
        elif body.startswith("sample_quality_issues=") and " handling=" in body:
            description, handling = body[len("sample_quality_issues="):].rsplit(" handling=", 1)
            excluded = handling.strip() == "excluded_from_reference"
            if excluded:
                # 品質異常のサンプルを参照から外して判定した完全版（除外したサンプルと理由）
                header["sample_excluded"] = description.strip()
            header["sample_issues"] = [
                {"segment_no": _int(match[1]), "cue_id": int(match[2]), "reason": match[3].strip(), "excluded": excluded}
                for match in _SAMPLE_ISSUE_RE.finditer(description.strip())
            ]
        elif body.startswith("attribution_summary "):
            header["attribution_summary"] = body[len("attribution_summary "):].strip()
    return header


def _legacy_gaps(lines: list[str], header: dict) -> list[dict]:
    """旧版はファイル自身に残る時刻だけを使う。再接続の録画試行境界は復元しない。"""
    records = []
    shifts = []
    number = duration = zero = None
    for line in lines:
        if line.startswith("; session_id="):
            number = _int(line.partition(" segment_no=")[2])
        elif line.startswith("; duration_ms="):
            duration = _int(line.removeprefix("; duration_ms=").partition(" ")[0])
            zero = line.partition(" media_zero_utc=")[2].partition(" ")[0]
        elif line.startswith("; timeline_shifts="):
            for ms, length, source in re.findall(r"(\d{1,10})ms:\+(\d{1,10})ms\((pts_compressed|pts_reset_wall)\)", line):
                shifts.append(TimelineShift(int(ms), int(length), source))
        elif line.startswith("; collection_gap "):
            match = re.fullmatch(r"; collection_gap job=(recording|comment) kind=confirmed started_at=(\S+) ended_at=(\S+) reason=(.*)", line)
            if match:
                records.append({"job_kind": match[1], "gap_kind": "confirmed", "started_at": match[2],
                                "ended_at": match[3], "reason": match[4]})
    if not number or not duration or not (records or shifts):
        return []
    return timeline_gaps(
        records, segment_no=number, duration_ms=duration, started_at=zero, shifts=shifts,
        use_shifts=header.get("timeline_shift_enabled") == "true", sync_offset_ms=_int(header.get("sync_offset_ms")) or 0,
    )


def parse_extended_ass(content: str) -> dict:
    """拡張ASSの本文を、表示用の発話・コメント・注記イベントへ分解する。

    戻り値の events は時刻順（ファイル順）。ORIG/NOTE 注記は同じ標準cueの発話へ `notes` として添え、
    対応する発話が無い注記だけを単独の `note` 行として残す。
    """
    lines = content.lstrip("﻿").splitlines()
    header_lines: list[str] = []
    events: list[dict] = []
    notes: list[dict] = []
    parts: dict[str, dict] = {}
    part_seen: dict[str, set[int]] = {}
    part_expected: dict[str, int] = {}
    part_issues: list[str] = []
    in_events = False
    for raw in lines:
        line = raw.rstrip("\r")
        if line.startswith("["):
            in_events = line.strip() == "[Events]"
            continue
        if not in_events:
            header_lines.append(line)
            continue
        kind, sep, rest = line.partition(":")
        if not sep or kind not in ("Dialogue", "Comment"):
            continue
        fields = rest.lstrip().split(",", 9)
        if len(fields) < 10:
            continue
        _layer, start, end, style, name, _ml, _mr, _mv, effect_raw, text_raw = fields
        start_ms, end_ms = _ass_ms(start), _ass_ms(end)
        if start_ms is None or end_ms is None:
            continue
        effect = _effect(effect_raw)
        text = _text(text_raw, effect.get("wr", ""))
        if kind == "Comment" and name == "GAP":
            # ASS時刻は10ms単位。元の範囲と媒体外の点はEffectで復元する。
            code = effect.get("gap")
            left, right, length = (_int(effect.get(key)) for key in ("start_ms", "end_ms", "duration_ms"))
            gap_id = effect.get("id", "")
            if (not re.fullmatch(r"G[0-9]+", gap_id) or left is None or right is None or not length or length < 0 or not 0 <= left <= right
                    or abs(left - start_ms) > 20 or abs(right - end_ms) > 20):
                continue
            if ((code in ("media", "comment") and right - left == length)
                    or (code in ("shift", "before", "after") and left == right)):
                events.append({"kind": "gap", "gap_type": code, "start_ms": left, "end_ms": right,
                               "gap_key": gap_id, "duration_ms": length, "body": text.strip()})
            continue
        if kind == "Comment":
            notes.append({
                "kind": "note",
                "note_kind": "orig" if name == "ORIG" else "amb",
                "start_ms": start_ms, "end_ms": end_ms,
                "cue_id": _int(effect.get("cue")), "body": text.strip(),
            })
            continue
        if style == "Comment":
            events.append({
                "kind": "comment",
                "start_ms": start_ms, "end_ms": end_ms,
                "comment_id": _int(effect.get("cid")),
                "received_fallback": effect.get("ts") == "recv",
                "body": text.strip(),
            })
            continue
        if effect.get("nl") == "1":
            text += "\n"
        # 表示用に分割した片は1発話へ戻す（本文を連結し、終端を延ばす）。重複・欠番も検査する（OUT-04）。
        event_id = effect.get("id") or ""
        part_raw = effect.get("part") or ""
        part_no = part_total = None
        if "/" in part_raw:
            left_p, right_p = part_raw.split("/", 1)
            part_no, part_total = _int(left_p), _int(right_p)
        if part_raw and event_id in parts:
            if part_no is not None:
                seen = part_seen.setdefault(event_id, set())
                if part_no in seen:
                    part_issues.append(f"{event_id}:duplicate_part={part_no}")
                    continue
                seen.add(part_no)
            first = parts[event_id]
            first["body"] += text
            first["end_ms"] = max(first["end_ms"], end_ms)
            continue
        role, speaker_id = _speaker(name)
        events.append({
            "kind": "speech",
            "start_ms": start_ms, "end_ms": end_ms,
            "event_id": effect.get("id") or "",
            "cue_id": _int(effect.get("cue")),
            "op": _SPEECH_OPS.get(effect.get("op", ""), "standard"),
            "role": role, "speaker_id": speaker_id,
            "sample_flagged": effect.get("sample") == "1",
            "speaker_uncertain": effect.get("sq") == "unc",
            "speaker_short": effect.get("short") == "1",
            "asr_uncertain": effect.get("aq") == "unc",
            "overlap": effect.get("ov") == "1",
            "ambiguous": effect.get("amb") == "1",
            "sim_target": _float(effect.get("st")),
            "sim_other": _float(effect.get("so")),
            "asr_logprob": _float(effect.get("asr_lp")),
            "body": text, "notes": [],
        })
        if part_raw and event_id:
            parts[event_id] = events[-1]
            if part_no is not None:
                part_seen.setdefault(event_id, set()).add(part_no)
            if part_total is not None and part_total > 0:
                part_expected[event_id] = part_total
    for event_id, expected in part_expected.items():
        seen = part_seen.get(event_id, set())
        if seen != set(range(1, expected + 1)):
            part_issues.append(f"{event_id}:parts={sorted(seen)}/{expected}")
    for event in events:
        event["body"] = event["body"].strip()
    by_cue: dict[int, dict] = {}
    for event in events:
        if event["kind"] == "speech" and event["cue_id"] is not None:
            by_cue.setdefault(event["cue_id"], event)
    orphan: list[dict] = []
    for note in notes:
        owner = by_cue.get(note["cue_id"]) if note["cue_id"] is not None else None
        if owner is not None:
            owner["notes"].append(note)
        else:
            orphan.append(note)
    header = _header(header_lines)
    if not any(line.startswith("; gap_events=") for line in header_lines) and not any(e["kind"] == "gap" for e in events):
        events.extend(_legacy_gaps(header_lines, header))
    if orphan or any(e["kind"] == "gap" for e in events):
        events.extend(orphan)
        events.sort(key=lambda item: (item["start_ms"], {"gap": -1, "note": 0}.get(item["kind"], 1)))
    return {"header": header, "events": events, "part_issues": part_issues}


def _matches_event_tag(event: dict, tag: str) -> bool:
    if tag == "all":
        return True
    kind = event["kind"]
    if kind == "speech":
        if tag == "edited":
            return event["op"] != "standard"
        if tag in ("standard", "split", "partial_complement", "new"):
            return event["op"] == tag
        if tag == "overlap_op":
            return event["op"] == "overlap"
        if tag == "uncertain":
            return bool(
                event["speaker_uncertain"] or event["asr_uncertain"] or event["overlap"]
                or event["ambiguous"] or event["sample_flagged"]
            )
        if tag == "target_sample":
            return event["role"] == "target_sample"
        if tag == "sample_flagged":
            return bool(event["sample_flagged"])
        if tag == "speaker_short":
            return bool(event["speaker_short"])
        if tag == "speaker_uncertain":
            return bool(event["speaker_uncertain"]) and not event["speaker_short"]
        if tag == "overlap":
            return bool(event["overlap"])
        if tag == "ambiguous":
            return bool(event["ambiguous"])
        # 要確認：認識の印（`review`。呼び出し側が付ける）か、ファイルの aq=unc がある発話
        if tag == "review":
            return bool(event.get("review") or event["asr_uncertain"])
        if tag == "asr_uncertain":
            return bool(event["asr_uncertain"])
        if tag in ("low_confidence", "unaligned", "no_speech", "anomaly"):
            return tag in (event.get("review") or ())
        return False
    if kind == "comment":
        if tag == "received_fallback":
            return bool(event.get("received_fallback"))
        return False
    return False


def filter_events(
    events: list[dict], *, kind: str = "all", speaker: str = "all", tag: str = "all", query: str = "",
) -> list[dict]:
    """種別・話者・タグ・本文のAND条件で表示イベントを絞り込む。"""
    needle = query.strip().casefold()
    out = []
    for event in events:
        ev_kind = event["kind"]
        if kind != "all" and ev_kind != kind:
            continue
        if speaker != "all":
            if ev_kind != "speech":
                continue
            role = event["role"]
            if speaker == "target" and role not in ("target_sample", "target_candidate"):
                continue
            if speaker == "target_sample" and role != "target_sample":
                continue
            if speaker == "target_candidate" and role != "target_candidate":
                continue
            if speaker == "other" and role != "other":
                continue
            if speaker == "unknown" and role != "unknown":
                continue
            if _OTHER_SPEAKER_RE.fullmatch(speaker) and not (role == "other" and event.get("speaker_id") == speaker):
                continue
        if tag != "all" and not _matches_event_tag(event, tag):
            continue
        if needle and needle not in str(event["body"]).casefold():
            continue
        out.append(event)
    return out
