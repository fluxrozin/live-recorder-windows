"""コメントSRT生成（要求§7.7・§7.8）。"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
TIMECODE_LINE_RE = re.compile(r"^\s*\d{1,2}:\d{2}:\d{2}[,\.]\d{3}\s*-->")
ALLOWED_SHIFT_KINDS = frozenset({"pts_compressed", "pts_reset_wall"})


@dataclass(frozen=True)
class TimelineShift:
    """確定媒体内で時間が詰まったPTS不連続点（4種字幕・ビューワー共通）。"""

    media_ms: int
    wall_gap_ms: int
    kind: str


MEDIA_GAP_REASON = "media_gap"
_MEDIA_GAP_REASON_RE = re.compile(
    MEDIA_GAP_REASON + r":segment_no=(\d+):media_ms=(\d+)-(\d+)"
    r"(?::track=(video|audio|both)(?::edge=(head|tail))?(:audio=small)?)?"
)


@dataclass(frozen=True)
class MediaGap:
    """確定媒体が時刻を保ったまま映像・音声を欠いている区間（媒体時刻、ミリ秒）。"""

    start_ms: int
    end_ms: int
    track: str | None = None  # 旧記録では欠落したストリームを特定できない。
    edge: str | None = None
    audio_suspect: bool = False

    @property
    def label(self) -> str:
        prefix = {"head": "冒頭の", "tail": "末尾の"}.get(self.edge, "")
        return prefix + {"video": "映像の欠落", "audio": "音声の欠落", "both": "映像・音声の欠落"}.get(
            self.track, "録画ファイル内の欠落（種別不明）",
        )

    def as_dict(self) -> dict:
        return {
            "start_ms": self.start_ms, "end_ms": self.end_ms, "track": self.track, "label": self.label,
            "edge": self.edge, "audio_suspect": self.audio_suspect,
        }


def media_gap_reason(segment_no: int, gap: MediaGap) -> str:
    """`collection_gaps.reason` に残す形。台帳に区間の列が無いため、区間番号と媒体時刻を理由へ含める。"""
    track = f":track={gap.track}" if gap.track else ""
    edge = f":edge={gap.edge}" if gap.edge else ""
    audio = ":audio=small" if gap.audio_suspect else ""
    return f"{MEDIA_GAP_REASON}:segment_no={segment_no}:media_ms={gap.start_ms}-{gap.end_ms}{track}{edge}{audio}"


def parse_media_gap_reason(reason: str | None) -> tuple[int, MediaGap] | None:
    match = _MEDIA_GAP_REASON_RE.fullmatch(reason or "")
    if match is None or (match[6] and match[4] != "video"):
        return None
    return int(match[1]), MediaGap(int(match[2]), int(match[3]), match[4], match[5], bool(match[6]))


def group_media_gaps(gaps: list[dict]) -> list[dict]:
    """表示だけをまとめる。再開中の時間は欠落の合計に含めない。"""
    groups: list[dict] = []
    for gap in sorted(gaps, key=lambda g: (g.get("segment_no", 0), g["start_ms"])):
        previous = groups[-1] if groups else None
        duration = gap["end_ms"] - gap["start_ms"]
        if (
            previous and gap["track"] and not gap.get("edge") and not previous.get("edge")
            and previous.get("segment_no") == gap.get("segment_no") and previous["track"] == gap["track"]
            and previous.get("audio_suspect") == gap.get("audio_suspect")
            and 0 <= gap["start_ms"] - previous["end_ms"] <= 3000
        ):
            previous["end_ms"] = gap["end_ms"]
            previous["duration_ms"] += duration
            previous["count"] += 1
        else:
            groups.append(dict(gap, count=1, duration_ms=duration))
    return groups


def parse_timeline_shifts(raw: str | None) -> tuple[TimelineShift, ...]:
    """DB保存JSONから妥当な区分補正点一覧を媒体時刻昇順で復元する。"""
    if not raw:
        return ()
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(items, list):
        return ()
    parsed: list[TimelineShift] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        media_ms = item.get("media_ms")
        wall_gap_ms = item.get("wall_gap_ms")
        kind = item.get("kind")
        if (
            type(media_ms) is not int
            or type(wall_gap_ms) is not int
            or not isinstance(kind, str)
            or media_ms <= 0
            or wall_gap_ms <= 0
            or kind not in ALLOWED_SHIFT_KINDS
        ):
            continue
        parsed.append(TimelineShift(media_ms=media_ms, wall_gap_ms=wall_gap_ms, kind=kind))
    parsed.sort(key=lambda item: (item.media_ms, item.wall_gap_ms, item.kind))
    return tuple(parsed)


def dump_timeline_shifts(shifts: Sequence[TimelineShift]) -> str | None:
    """区分補正点一覧を正規化JSON文字列へ変換する。空なら None。"""
    valid = [
        item for item in shifts
        if item.media_ms > 0 and item.wall_gap_ms > 0 and item.kind in ALLOWED_SHIFT_KINDS
    ]
    if not valid:
        return None
    valid.sort(key=lambda item: (item.media_ms, item.wall_gap_ms, item.kind))
    payload = [
        {"media_ms": int(item.media_ms), "wall_gap_ms": int(item.wall_gap_ms), "kind": item.kind}
        for item in valid
    ]
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def map_wall_offset_to_media(raw_ms: int, shifts: Sequence[TimelineShift]) -> tuple[int, bool]:
    """壁時計基準の相対時刻（ベース補正込み）を媒体相対時刻へ区分線形写像する。

    戻り値は (media_ms, in_gap)。欠落の穴の内側に入った場合は (shift.media_ms, True) を返す。
    """
    cumulative = 0
    for shift in shifts:
        gap_start = shift.media_ms + cumulative
        gap_end = gap_start + shift.wall_gap_ms
        if raw_ms < gap_start:
            return raw_ms - cumulative, False
        if raw_ms < gap_end:
            return shift.media_ms, True
        cumulative += shift.wall_gap_ms
    return raw_ms - cumulative, False


def media_to_wall_offset(media_ms: int, shifts: Sequence[TimelineShift]) -> int:
    """媒体相対時刻から、適用中の区分補正を加えた壁時計相対時刻（ミリ秒）を返す。"""
    cumulative = 0
    for shift in shifts:
        if shift.media_ms <= media_ms:
            cumulative += shift.wall_gap_ms
        else:
            break
    return media_ms + cumulative


def timeline_gaps(
    records: Sequence[dict], *, segment_no: int, duration_ms: int, started_at: str | None,
    shifts: Sequence[TimelineShift], use_shifts: bool, sync_offset_ms: int,
    wall_started_at: str | None = None, wall_ended_at: str | None = None,
) -> list[dict]:
    """統合表示と拡張ASSに共通の欠損位置。ファイル内の範囲と、時間を占めない点を区別する。"""
    rows = []

    def add(code: str, start: int, end: int, label: str, length: int, record_id: int | None = None):
        seconds = f"{length / 1000:.3f}".rstrip("0").rstrip(".")
        offset = media_to_wall_offset(start, active)
        rows.append({
            "kind": "gap", "gap_type": code, "start_ms": start, "end_ms": end, "duration_ms": length,
            "gap_key": f"{code}-{record_id if record_id is not None else start}",
            "body": f"{label}（{seconds}秒）",
            "absolute_at": (zero + timedelta(milliseconds=offset)).isoformat() if zero else None,
        })

    active = shifts if use_shifts else ()
    try:
        zero = datetime.fromisoformat(started_at) if started_at else None
    except ValueError:
        zero = None
    for shift in shifts:
        if 0 <= shift.media_ms <= duration_ms and shift.wall_gap_ms > 0:
            add("shift", shift.media_ms, shift.media_ms, "時間の飛び", shift.wall_gap_ms)
    for record in records:
        if record.get("gap_kind") != "confirmed":
            continue
        job = record.get("job_kind")
        reason = record.get("reason") or ""
        media = parse_media_gap_reason(reason) if job == "recording" else None
        if media:
            number, gap = media
            if number == segment_no and 0 <= gap.start_ms < gap.end_ms <= duration_ms:
                add("media", gap.start_ms, gap.end_ms, gap.label, gap.end_ms - gap.start_ms, record.get("id"))
                if gap.audio_suspect:
                    rows[-1]["body"] += " ・ 音声異常の疑い（未確定）"
            continue
        try:
            begin = datetime.fromisoformat(record["started_at"])
            finish = datetime.fromisoformat(record["ended_at"])
            length = round((finish - begin).total_seconds() * 1000)
        except (KeyError, TypeError, ValueError):
            continue
        if length <= 0:
            continue
        if job == "recording" and reason.partition(":")[0] == "recording_reconnect":
            # 再接続は媒体外。録画試行の壁時計境界が一致した側だけに付ける。
            if record["started_at"] == wall_ended_at:
                add("after", duration_ms, duration_ms, "区間終了後の録画中断", length, record.get("id"))
            if record["ended_at"] == wall_started_at:
                add("before", 0, 0, "区間開始前の録画中断", length, record.get("id"))
        elif job == "comment" and zero and zero.tzinfo and begin.tzinfo and finish.tzinfo:
            # コメントと同じ補正で媒体が存在する部分だけを残す。飛びの穴だけなら行を作らない。
            raw = round((begin - zero).total_seconds() * 1000) + sync_offset_ms
            start = max(0, map_wall_offset_to_media(raw, active)[0])
            end = min(duration_ms, map_wall_offset_to_media(raw + length, active)[0])
            if start < end:
                add("comment", start, end, "コメント収集の中断", end - start, record.get("id"))
    return rows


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


# 投稿者を分離していない外部コメント（SRT・ASSなど）は表示時に投稿者表記を足さない。
EXTERNAL_RAW_AUTHOR = "(外部取込)"
SHARED_ANON_ID_RE = re.compile(r"c:tw\d+", re.ASCII)
_EXTERNAL_ID = re.compile(r"@((?:[A-Za-z0-9_]+:)?[A-Za-z0-9_][A-Za-z0-9_.-]{0,99})")
_ANON_LABEL = re.compile(r"匿名コメント(?:#([0-9]{1,18}))?")
# 外部動画のコメントの時刻の基準が不明なとき、コメントの受信時刻に置く値。どの動画の範囲にも入らない。
UNSYNCED_INSTANT = "1970-01-01T00:00:00+00:00"


def _split_author_suffix(body: str) -> tuple[str, str | None, str | None]:
    """§7.7の末尾の括弧だけを読む。表示名の中にも括弧があり得る。"""
    if not body.endswith(")"):
        return body, None, None
    depth = 0
    for pos in range(len(body) - 1, -1, -1):
        if body[pos] == ")":
            depth += 1
        elif body[pos] == "(":
            depth -= 1
            if depth:
                continue
            if pos and body[pos - 1] != " ":
                break
            label = body[pos + 1:-1]
            text = body[:pos].removesuffix(" ")
            if _ANON_LABEL.fullmatch(label):
                return text, None, label
            display, sep, handle = label.rpartition(" | ")
            match = _EXTERNAL_ID.fullmatch(handle)
            if match and (not sep or display.strip()):
                return text, match[1], display or None
            break
    return body, None, None  # (笑) など表示名と区別できない括弧は本文に残す。


def external_comment_fields(body: str, uid: str | None = None, name: str | None = None) -> dict:
    """外部コメントの保存項目。TXTでIDが分離済みなら本文の括弧には触れない。"""
    if not uid:
        body, uid, name = _split_author_suffix(body)
    anon = _ANON_LABEL.fullmatch(name or "")
    anonymous = bool(anon or SHARED_ANON_ID_RE.fullmatch((uid or "").lower()))
    if anonymous:
        name = None
    return {
        "body": body, "author": (name or "") if uid or anonymous else EXTERNAL_RAW_AUTHOR,
        "author_id": uid, "author_name": name, "is_anonymous": anonymous,
        "anonymous_number": int(anon[1]) if anon and anon[1] else None,
    }


def format_author_suffix(row) -> str:
    """要求§7.7の投稿者表記を返す（本文末尾に半角空白＋括弧で付す）。"""
    if getattr(row, "author", None) == EXTERNAL_RAW_AUTHOR and not getattr(row, "author_id", None):
        return ""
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
    if not suffix:
        return body
    return f"{body} {suffix}" if body else suffix


@dataclass(frozen=True)
class SegmentClock:
    segment_id: str
    segment_no: int
    started_at: datetime
    duration_ms: int
    sync_offset_ms: int
    timeline_shifts: tuple[TimelineShift, ...] = ()
    timeline_shift_enabled: bool = True

    @property
    def active_shifts(self) -> tuple[TimelineShift, ...]:
        return self.timeline_shifts if self.timeline_shift_enabled else ()


def _row_field(row, key: str, default=None):
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def segment_clock_from_row(
    row, *, sync_offset_ms: int | None = None, timeline_shift_enabled: bool | None = None,
) -> SegmentClock | None:
    """DBのセグメント行／辞書から SegmentClock を組み立てる。基準不足なら None。"""
    started_raw = _row_field(row, "started_at")
    duration_ms = _row_field(row, "duration_ms")
    if not started_raw or not duration_ms or int(duration_ms) <= 0:
        return None
    try:
        started = datetime.fromisoformat(started_raw)
    except ValueError:
        return None
    offset = int(_row_field(row, "sync_offset_ms", 0) or 0) if sync_offset_ms is None else int(sync_offset_ms)
    shifts = parse_timeline_shifts(_row_field(row, "timeline_shifts_json"))
    raw_enabled = _row_field(row, "timeline_shift_enabled", True)
    enabled = (True if raw_enabled is None else bool(raw_enabled)) if timeline_shift_enabled is None else bool(timeline_shift_enabled)
    return SegmentClock(
        str(_row_field(row, "id")),
        int(_row_field(row, "segment_no", 1) or 1),
        started,
        int(duration_ms),
        offset,
        shifts,
        enabled,
    )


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
    gap_excluded: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class CommentPlacement:
    """ビューワー上の1コメント。ファイルへ書くコメントSRTとは別の配置。"""

    comment_id: int
    segment_id: str
    start_ms: int | None
    end_ms: int | None
    in_file: bool
    used_received: bool
    in_gap: bool = False


def _comment_instant(row) -> tuple[datetime, bool] | None:
    posted = getattr(row, "posted_at", None)
    if posted:
        return datetime.fromisoformat(posted), False
    received = getattr(row, "received_at", None)
    if received:
        return datetime.fromisoformat(received), True
    return None


def _mapped_media_start(instant: datetime, clock: SegmentClock, *, apply_sync_offset: bool = True) -> tuple[int, bool]:
    base_ms = round((instant - clock.started_at).total_seconds() * 1000)
    raw_ms = base_ms + clock.sync_offset_ms if apply_sync_offset else base_ms
    return map_wall_offset_to_media(raw_ms, clock.active_shifts)


def assign_comments(rows, clocks: list[SegmentClock]) -> CommentAssignment:
    """補正後の時刻が範囲内の区間へ、1コメントにつき1区間だけ割り当てる。

    複数区間に入るときは、ベース補正前の時刻がその媒体範囲に入る区間のうち最小の区間番号を優先する。
    それが無ければ、補正後に入る区間のうち最小の区間番号とする。範囲外・ファイル内欠落の穴は除外し、0秒や前後へ丸めない。
    """
    cues: dict[str, list[AssignedCue]] = {clock.segment_id: [] for clock in clocks}
    received = {clock.segment_id: 0 for clock in clocks}
    gap_excluded = {clock.segment_id: 0 for clock in clocks}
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
        gap_hits: list[SegmentClock] = []
        for clock in clocks:
            if clock.duration_ms <= 0:
                continue
            start, in_gap = _mapped_media_start(instant, clock, apply_sync_offset=True)
            if in_gap:
                gap_hits.append(clock)
                continue
            if 0 <= start < clock.duration_ms:
                uncorrected, unc_in_gap = _mapped_media_start(instant, clock, apply_sync_offset=False)
                matches.append((clock, start, (not unc_in_gap) and 0 <= uncorrected < clock.duration_ms))
        if not matches:
            excluded += 1
            if gap_hits:
                target = min(gap_hits, key=lambda item: (item.segment_no, item.segment_id))
                gap_excluded[target.segment_id] += 1
            continue
        natural = [item for item in matches if item[2]]
        pool = natural or matches
        clock, start, _ = min(pool, key=lambda item: (item[0].segment_no, item[0].segment_id))
        cues[clock.segment_id].append(AssignedCue(getattr(row, "id", 0), start, text, used_received))
        if used_received:
            received[clock.segment_id] += 1
    return CommentAssignment(cues, excluded, received, gap_excluded)


def _matching_segment(instant: datetime, clocks: list[SegmentClock]) -> tuple[SegmentClock, int] | None:
    """assign_comments と同じ区間選択。本文の有無では落とさない。"""
    matches: list[tuple[SegmentClock, int, bool]] = []
    for clock in clocks:
        if clock.duration_ms <= 0:
            continue
        start, in_gap = _mapped_media_start(instant, clock, apply_sync_offset=True)
        if in_gap:
            continue
        if 0 <= start < clock.duration_ms:
            uncorrected, unc_in_gap = _mapped_media_start(instant, clock, apply_sync_offset=False)
            matches.append((clock, start, (not unc_in_gap) and 0 <= uncorrected < clock.duration_ms))
    if not matches:
        return None
    natural = [item for item in matches if item[2]]
    pool = natural or matches
    clock, start, _ = min(pool, key=lambda item: (item[0].segment_no, item[0].segment_id))
    return clock, start


COMMENT_DONE_STATES = ("complete", "empty")


def segment_comment_state(state: str | None, *, in_file: bool, unsynced: bool = False) -> str:
    """録画一覧・詳細・タイムラインで共通の区間状態。SRT出力とは独立。"""
    if state in ("active", "failed", "unsynced"):
        return state
    if unsynced:
        return "unsynced"
    if state in COMMENT_DONE_STATES:
        return "assigned" if in_file else "empty"
    if state in ("partial", "restricted", "changed_broadcast"):
        return state
    return "unknown"


def segments_with_comments(rows, clocks: list[SegmentClock]) -> set[str]:
    """コメントが1件以上ファイル内に入る区間ID（区間の選び方は assign_comments と同じ）。

    録画一覧の「コメ」の列用。全区間が見つかった時点で読むのをやめる。
    """
    usable = [clock for clock in clocks if clock.duration_ms > 0]
    wanted = {clock.segment_id for clock in usable}
    found: set[str] = set()
    if not wanted:
        return found
    for row in rows:
        parsed = _comment_instant(row)
        if parsed is None:
            continue
        matched = _matching_segment(parsed[0], usable)
        if matched is not None:
            found.add(matched[0].segment_id)
            if found == wanted:
                break
    return found


def place_comments(rows, clocks: list[SegmentClock], display_ms: int) -> list[CommentPlacement]:
    """ビューワー用に、セッションの全コメントをどれか1区間へ置く。

    ファイルに入るコメントは assign_comments と同じ区間と開始時刻にする。
    ファイル内欠落の穴に入ったコメントは当該区間の欠落位置へ in_file=False, in_gap=True で置く。
    範囲外はファイルへ出さず、最初の区間より前と区間のあいだは次に来る区間へ負の相対時刻、
    最後の区間より後はその区間へ媒体長以上の相対時刻で置く。時刻が無いコメントは最初の区間の末尾へ置く。
    """
    usable = [clock for clock in clocks if clock.duration_ms > 0]
    if not usable:
        return []
    ordered = sorted(usable, key=lambda clock: (clock.segment_no, clock.segment_id))
    first, last = ordered[0], ordered[-1]
    span = display_ms if display_ms > 0 else 0
    placed: list[CommentPlacement] = []
    for row in rows:
        comment_id = int(getattr(row, "id", 0) or 0)
        parsed = _comment_instant(row)
        if parsed is None:
            placed.append(CommentPlacement(comment_id, first.segment_id, None, None, False, False))
            continue
        instant, used_received = parsed
        matched = _matching_segment(instant, ordered)
        if matched is not None:
            clock, start = matched
            end = min(clock.duration_ms, start + span)
            placed.append(CommentPlacement(comment_id, clock.segment_id, start, end, True, used_received))
            continue
        gap_matches: list[tuple[SegmentClock, int]] = []
        negative: list[tuple[SegmentClock, int]] = []
        for clock in ordered:
            start, in_gap = _mapped_media_start(instant, clock, apply_sync_offset=True)
            if in_gap:
                gap_matches.append((clock, start))
            elif start < 0:
                negative.append((clock, start))
        if gap_matches:
            clock, start = min(gap_matches, key=lambda item: (item[0].segment_no, item[0].segment_id))
            placed.append(CommentPlacement(comment_id, clock.segment_id, start, start, False, used_received, in_gap=True))
            continue
        if negative:
            clock, start = min(negative, key=lambda item: (item[0].segment_no, item[0].segment_id))
            placed.append(CommentPlacement(comment_id, clock.segment_id, start, start + span, False, used_received))
            continue
        start, _ = _mapped_media_start(instant, last, apply_sync_offset=True)
        placed.append(CommentPlacement(comment_id, last.segment_id, start, start + span, False, used_received))
    return placed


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
    rows, first_media: datetime, duration_ms: int, display_ms: int, *,
    sync_offset_ms: int = 0, timeline_shifts: Sequence[TimelineShift] = (), timeline_shift_enabled: bool = True,
) -> bytes:
    clock = SegmentClock(
        "segment", 1, first_media, duration_ms, sync_offset_ms,
        tuple(timeline_shifts), timeline_shift_enabled,
    )
    assignment = assign_comments(rows, [clock])
    return render_assigned(assignment.cues["segment"], duration_ms, display_ms)
