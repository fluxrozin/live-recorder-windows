"""コメント統計（読取専用の集計）。

録画1件の盛り上がり（1分ごとの発話＋コメント件数）・コメントした人の内訳・コメント速度と、
配信者単位の配信回ごとの件数・常連を、保存済みのDBからページ表示時に数える。
新しい保存項目は持たない。
"""

from __future__ import annotations

import sqlalchemy as sa

from .comment_srt import EXTERNAL_RAW_AUTHOR, parse_timeline_shifts, place_comments, segment_clock_from_row
from .database import EXTERNAL_ORIGIN, broadcasts, comments, segments, sessions
from .subtitles import read_transcript

BIN_MS = 60_000
PEAK_LIMIT = 5
PEOPLE_LIMIT = 10
HEAT_LEVELS = 4


def person_key(*, normalize_id: bool = False):
    """匿名でないコメントの投稿者キー。IDがあればID、なければ表示名（旧データは author）。"""
    uid = comments.c.author_id
    if normalize_id:
        uid = sa.func.lower(sa.func.ltrim(uid, "@"))
    return sa.case(
        (sa.func.coalesce(uid, "") != "", sa.literal("i:") + uid),
        else_="n:" + sa.func.coalesce(sa.func.nullif(comments.c.author_name, ""), comments.c.author),
    )


def countable_author():
    """投稿者が分からない外部コメントも総件数には含め、人数・順位からだけ除く。"""
    return sa.and_(
        comments.c.is_anonymous.is_(False),
        sa.or_(comments.c.author != EXTERNAL_RAW_AUTHOR, comments.c.author_id != ""),
    )


def per_minute(count: int, duration_ms: int | None) -> float | None:
    """件数を1分あたりに直す。長さが取れなければ不明（None）とし、0にしない。"""
    if not duration_ms or duration_ms <= 0:
        return None
    return count * BIN_MS / duration_ms


def _speech_starts(seg) -> tuple[list[int], str]:
    transcript = read_transcript(seg)
    if transcript is None:
        return [], "ok" if seg.speech_state == "empty" else "missing"
    return [cue["start_ms"] for cue in transcript], "ok"


def _level(total: int, top: int) -> int:
    if total <= 0 or top <= 0:
        return 0
    return max(1, min(HEAT_LEVELS, -(-total * HEAT_LEVELS // top)))


def comment_density(starts: list[int], duration_ms: int) -> list[dict]:
    """区間のコメント件数を1分ごとに数え、その区間の最大を基準にした濃さを付ける。"""
    if duration_ms <= 0:
        return []
    counts = [0] * -(-duration_ms // BIN_MS)
    for start in starts:
        counts[min(len(counts) - 1, max(0, start // BIN_MS))] += 1
    top = max(counts)
    return [
        {"start_ms": index * BIN_MS, "end_ms": min(duration_ms, (index + 1) * BIN_MS),
         "comment": count, "level": _level(count, top)}
        for index, count in enumerate(counts)
    ]


def _people(connection, where) -> dict:
    key = person_key()
    anonymous = connection.scalar(sa.select(sa.func.count()).select_from(comments).where(
        where, comments.c.is_anonymous.is_(True),
    )) or 0
    people = connection.scalar(sa.select(sa.func.count(sa.distinct(key))).select_from(comments).where(
        where, countable_author(),
    )) or 0
    top = connection.execute(
        sa.select(
            key.label("key"), sa.func.count().label("n"),
            sa.func.max(comments.c.author_id).label("author_id"),
            sa.func.max(sa.func.coalesce(sa.func.nullif(comments.c.author_name, ""), comments.c.author)).label("name"),
        ).where(where, countable_author()).group_by(key).order_by(sa.desc("n"), sa.asc("key")).limit(PEOPLE_LIMIT)
    ).all()
    return {
        "people": people, "anonymous": anonymous,
        "top": [{"name": row.name or "投稿者不明", "author_id": row.author_id or None, "count": row.n} for row in top],
    }


def session_activity(engine, settings: dict, session_id: str) -> dict:
    """録画1件のコメント統計。区間ごとのヒートマップ・上位ピーク・人の内訳・速度を返す。"""
    with engine.connect() as connection:
        rows = connection.execute(
            sa.select(segments).where(segments.c.session_id == session_id, segments.c.state == "valid")
            .order_by(segments.c.segment_no.asc(), segments.c.id.asc())
        ).all()
        comment_rows = connection.execute(
            sa.select(comments.c.id, comments.c.posted_at, comments.c.received_at)
            .where(comments.c.session_id == session_id).order_by(comments.c.id.asc())
        ).all()
        people = _people(connection, comments.c.session_id == session_id)
    clocks = [clock for clock in (segment_clock_from_row(row) for row in rows) if clock is not None]
    display_ms = round(settings["subtitles"]["comments"]["comment_srt_duration_seconds"] * 1000)
    placed: dict[str, list[int]] = {}
    for item in place_comments(comment_rows, clocks, display_ms):
        if item.in_file and item.start_ms is not None:
            placed.setdefault(item.segment_id, []).append(item.start_ms)
    parts = []
    for row in rows:
        duration = int(row.duration_ms or 0)
        if duration <= 0:
            continue
        count = -(-duration // BIN_MS)
        speech, comment = [0] * count, [0] * count
        starts, speech_reason = _speech_starts(row)
        for start in starts:
            speech[min(count - 1, max(0, start // BIN_MS))] += 1
        for start in placed.get(row.id, []):
            comment[min(count - 1, max(0, start // BIN_MS))] += 1
        enabled = True if row.timeline_shift_enabled is None else bool(row.timeline_shift_enabled)
        shifts = [item.media_ms for item in parse_timeline_shifts(row.timeline_shifts_json)] if enabled else []
        parts.append({
            "segment_id": row.id, "segment_no": row.segment_no, "duration_ms": duration,
            "speech_reason": speech_reason,
            "shifts": [ms for ms in shifts if 0 <= ms <= duration],
            "bins": [
                {"start_ms": index * BIN_MS, "end_ms": min(duration, (index + 1) * BIN_MS),
                 "speech": speech[index], "comment": comment[index], "total": speech[index] + comment[index]}
                for index in range(count)
            ],
        })
    top = max((b["total"] for part in parts for b in part["bins"]), default=0)
    for part in parts:
        for b in part["bins"]:
            b["level"] = _level(b["total"], top)
    peaks = sorted(
        ({**b, "segment_id": part["segment_id"], "segment_no": part["segment_no"]} for part in parts for b in part["bins"] if b["total"]),
        key=lambda b: (-b["total"], b["segment_no"], b["start_ms"]),
    )[:PEAK_LIMIT]
    duration_total = sum(part["duration_ms"] for part in parts)
    total_comments = len(comment_rows)
    return {
        "parts": parts, "peaks": peaks, "multi": len(parts) > 1,
        "speech_missing": any(part["speech_reason"] != "ok" for part in parts),
        "comments": total_comments, **people,
        "speed_avg": per_minute(total_comments, duration_total),
        "speed_max": max((b["comment"] for part in parts for b in part["bins"]), default=None) if parts else None,
    }


def session_people_counts(engine, session_ids: list[str]) -> dict[str, int]:
    """配信回ごとのコメントした人数（匿名を除く）。"""
    if not session_ids:
        return {}
    with engine.connect() as connection:
        return {
            row.session_id: int(row.n) for row in connection.execute(
                sa.select(comments.c.session_id, sa.func.count(sa.distinct(person_key())).label("n"))
                .where(comments.c.session_id.in_(session_ids), countable_author())
                .group_by(comments.c.session_id)
            ).all()
        }


def source_platform():
    """元サービスが不明な外部動画を独立した集計にする。検索にも同じ条件を使う。"""
    return sa.case(
        (sessions.c.origin == EXTERNAL_ORIGIN, sa.func.coalesce(sessions.c.external_metadata["platform"].as_string(), "unknown")),
        else_=broadcasts.c.platform,
    )


def regulars(engine, platform: str, account: str) -> list[dict]:
    """配信者の全期間で、コメントした配信回数の多い上位10人（匿名を除く）。"""
    return regulars_for_sessions(engine, sa.and_(broadcasts.c.platform == platform, broadcasts.c.account == account))


def regulars_for_sessions(engine, scope) -> list[dict]:
    service = source_platform()
    key = person_key(normalize_id=True)
    joined = comments.join(sessions, comments.c.session_id == sessions.c.id).outerjoin(
        broadcasts, sessions.c.broadcast_id == broadcasts.c.id,
    )
    with engine.connect() as connection:
        rows = connection.execute(
            sa.select(
                service.label("platform"), key.label("key"), sa.func.count(sa.distinct(comments.c.session_id)).label("sessions"),
                sa.func.count().label("n"), sa.func.max(comments.c.author_id).label("author_id"),
                sa.func.max(sa.func.coalesce(sa.func.nullif(comments.c.author_name, ""), comments.c.author)).label("name"),
            ).select_from(joined).where(
                scope, countable_author(), key != "n:",
            ).group_by(service, key).order_by(sa.desc("sessions"), sa.desc("n"), service, sa.asc("key")).limit(PEOPLE_LIMIT)
        ).all()
    return [
        {"name": row.name or f"@{row.author_id}", "author_id": row.author_id or None,
         "platform": row.platform, "sessions": row.sessions, "count": row.n}
        for row in rows
    ]
