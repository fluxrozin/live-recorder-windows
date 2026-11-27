"""コメントSRT生成（要求§7.7・§7.8）。"""

from __future__ import annotations

import re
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


def render_srt(
    rows, first_media: datetime, duration_ms: int, display_ms: int, *, sync_offset_ms: int = 0,
) -> bytes:
    if duration_ms <= 0 or display_ms < 1:
        return b""
    cues = []
    for row in rows:
        raw_ts = row.posted_at or row.received_at
        if not raw_ts:
            continue
        instant = datetime.fromisoformat(raw_ts)
        offset = round((instant - first_media).total_seconds() * 1000) + sync_offset_ms
        if not 0 <= offset < duration_ms:
            continue
        text = format_comment_line(row)
        if text:
            cues.append((offset, row.id, text))
    result = []
    for index, (start, _, text) in enumerate(sorted(cues), 1):
        end = min(duration_ms, start + display_ms)
        if end <= start:
            continue
        result.append(f"{index}\n{_timecode(start)} --> {_timecode(end)}\n{text}")
    return ("\n\n".join(result) + "\n").encode("utf-8") if result else b""
