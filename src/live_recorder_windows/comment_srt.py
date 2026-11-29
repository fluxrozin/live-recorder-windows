"""コメントSRT生成（要求§7.7・§7.8）。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
TIMECODE_LINE_RE = re.compile(r"^\s*\d{1,2}:\d{2}:\d{2}[,\.]\d{3}\s*-->")


def _timecode(milliseconds: int) -> str:
    seconds, milliseconds = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{milliseconds:03}"


def _clean_single_line(text: str | None) -> str:
    if not text:
        return ""
    cleaned = CONTROL_RE.sub("", text)
    return " ".join(cleaned.split())


def format_author_suffix(row) -> str:
    """要求§7.7の投稿者表記を返す（本文末尾に半角空白＋括弧で付す）。"""
    is_anon = bool(getattr(row, "is_anonymous", False))
    anon_num = getattr(row, "anonymous_number", None)
    uid = _clean_single_line(getattr(row, "author_id", None))
    if uid:
        uid = "@" + uid.lstrip("@")
    if is_anon:
        label = f"匿名コメント#{anon_num}" if anon_num is not None else "匿名コメント"
        return f"({label} | {uid})" if uid else f"({label})"
    name = _clean_single_line(getattr(row, "author_name", None))
    if not name and not uid:
        legacy = _clean_single_line(getattr(row, "author", None))
        if legacy:
            name = legacy
    if name and uid:
        return f"({name} | {uid})"
    if name:
        return f"({name})"
    if uid:
        return f"({uid})"
    return "(投稿者不明)"


def clean_comment_body(body: str | None) -> str:
    """CRLF/CR→LF、空行除去、制御文字除去、SRTタイムコード風本文の安全化。"""
    if not body:
        return ""
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    normalized = CONTROL_RE.sub("", normalized)
    lines = []
    for raw_line in normalized.split("\n"):
        if not raw_line.strip():
            continue
        safe = raw_line
        if TIMECODE_LINE_RE.match(safe):
            safe = safe.replace("-->", "->")
        lines.append(safe)
    return "\n".join(lines)


def format_comment_line(row) -> str:
    body = clean_comment_body(getattr(row, "body", ""))
    suffix = format_author_suffix(row)
    return f"{body} {suffix}" if body else suffix


@dataclass(frozen=True)
class SegmentClock:
    segment_id: str
    segment_no: int
    started_at: datetime
    duration_ms: int
    sync_offset_ms: int


@dataclass(frozen=True)
class AssignedCue:
    comment_id: int
    start_ms: int
    text: str
    used_received: bool


@dataclass(frozen=True)
class CommentAssignment:
    cues: dict[str, list[AssignedCue]]
    excluded: int
    received_fallback: dict[str, int]


def _comment_instant(row) -> tuple[datetime, bool] | None:
    posted = getattr(row, "posted_at", None)
    if posted:
        return datetime.fromisoformat(posted), False
    received = getattr(row, "received_at", None)
    if received:
        return datetime.fromisoformat(received), True
    return None


def assign_comments(rows, clocks: list[SegmentClock]) -> CommentAssignment:
    """補正後の時刻が範囲内の区間へ、1コメントにつき1区間だけ割り当てる。

    複数区間に入るときは、補正前の時刻がその媒体範囲に入る区間のうち最小の区間番号を優先する。
    それが無ければ、補正後に入る区間のうち最小の区間番号とする。範囲外は除外し、0秒へ丸めない。
    """
    cues: dict[str, list[AssignedCue]] = {clock.segment_id: [] for clock in clocks}
    received = {clock.segment_id: 0 for clock in clocks}
    excluded = 0
    for row in rows:
        parsed = _comment_instant(row)
        if parsed is None:
            continue
        instant, used_received = parsed
        text = format_comment_line(row)
        if not text:
            continue
        matches: list[tuple[SegmentClock, int, bool]] = []
        for clock in clocks:
            if clock.duration_ms <= 0:
                continue
            start = round((instant - clock.started_at).total_seconds() * 1000) + clock.sync_offset_ms
            if 0 <= start < clock.duration_ms:
                uncorrected = start - clock.sync_offset_ms
                matches.append((clock, start, 0 <= uncorrected < clock.duration_ms))
        if not matches:
            excluded += 1
            continue
        natural = [item for item in matches if item[2]]
        pool = natural or matches
        clock, start, _ = min(pool, key=lambda item: (item[0].segment_no, item[0].segment_id))
        cues[clock.segment_id].append(AssignedCue(getattr(row, "id", 0), start, text, used_received))
        if used_received:
            received[clock.segment_id] += 1
    return CommentAssignment(cues, excluded, received)


def render_assigned(cues: list[AssignedCue], duration_ms: int, display_ms: int) -> bytes:
    if duration_ms <= 0 or display_ms < 1 or not cues:
        return b""
    result = []
    for index, cue in enumerate(sorted(cues, key=lambda item: (item.start_ms, item.comment_id)), 1):
        end = min(duration_ms, cue.start_ms + display_ms)
        if end <= cue.start_ms:
            continue
        result.append(f"{index}\n{_timecode(cue.start_ms)} --> {_timecode(end)}\n{cue.text}")
    return ("\n\n".join(result) + "\n").encode("utf-8") if result else b""


def render_srt(
    rows, first_media: datetime, duration_ms: int, display_ms: int, *, sync_offset_ms: int = 0,
) -> bytes:
    clock = SegmentClock("segment", 1, first_media, duration_ms, sync_offset_ms)
    assignment = assign_comments(rows, [clock])
    return render_assigned(assignment.cues["segment"], duration_ms, display_ms)
