"""録画が多いときの読取：segments の列順（revision 0017）と、検索語なしの発話検索の部分読取。"""

from __future__ import annotations

import json
import random
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from live_recorder_windows.database import open_database, segments, sessions
from live_recorder_windows.subtitles import SubtitlePipeline
from test_migration_0014 import _legacy_db, _state

LARGE = ["ass_published_snapshot_json", "ass_attempt_snapshot_json", "transcript_json"]


def _columns(path) -> list[str]:
    with closing(sqlite3.connect(path)) as raw:
        return [row[1] for row in raw.execute("PRAGMA table_info(segments)")]


def test_upgrade_moves_large_segment_text_to_the_end_of_the_row(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    _legacy_db(path)
    text = json.dumps([{"index": 1, "start_ms": 0, "end_ms": 1000, "text": "発話" * 200_000}], ensure_ascii=False)
    with closing(sqlite3.connect(path)) as raw:
        raw.execute("UPDATE segments SET transcript_json=?, transcript_generation='g', ass_state='completed', ass_attempt_snapshot_json='{}'", (text,))
        raw.commit()
    assert _columns(path)[-3:] != LARGE
    before = _state(path)
    open_database(path, 5000).dispose()
    assert _columns(path)[-3:] == LARGE
    after = _state(path)
    for old, new in zip(before["rows"]["segments"], after["rows"]["segments"], strict=True):
        assert {key: new[key] for key in old} == old
    assert before["indexes"]["segments"] <= after["indexes"]["segments"]
    with closing(sqlite3.connect(path)) as raw:
        # 作り直しで空いた本文分のページを残さない
        assert raw.execute("PRAGMA freelist_count").fetchone()[0] * 4 <= raw.execute("PRAGMA page_count").fetchone()[0]
        assert raw.execute("PRAGMA integrity_check").fetchone() == ("ok",)

    fresh = tmp_path / "fresh.sqlite3"
    open_database(fresh, 5000).dispose()
    assert _columns(fresh)[-3:] == LARGE


@pytest.fixture
def speech(tmp_path):
    engine = open_database(tmp_path / "db.sqlite3", 5000)
    rng = random.Random(7)
    base = datetime(2026, 12, 1, tzinfo=UTC)
    with engine.begin() as conn:
        for n in range(24):
            # 時間帯の重なる区間、同時刻の発話、発話なし、開始時刻の欠けた区間、時間の飛びを混ぜる
            started = (base + timedelta(minutes=rng.randrange(0, 90))).isoformat()
            conn.execute(sessions.insert().values(
                id=f"{n:032x}", origin="external", started_at=started, ended_at=started, recording_state="valid", comment_state="complete",
            ))
            starts = sorted(rng.randrange(0, 60) * 30_000 for _ in range(rng.randrange(0, 40)))
            conn.execute(segments.insert().values(
                id=f"{n + 100:032x}", session_id=f"{n:032x}", state="valid", segment_no=1, duration_ms=1_800_000,
                started_at=None if n == 5 else started,
                timeline_shifts_json='[{"media_ms": 600000, "wall_gap_ms": 300000, "kind": "pts_compressed"}]' if n % 4 == 0 else None,
                transcript_generation=None if n == 6 else f"g{n}",
                transcript_json=None if n == 7 else json.dumps([
                    {"index": i, "start_ms": start, "end_ms": start + 1000, "text": f"発話{n}-{i}"} for i, start in enumerate(starts, 1)
                ], ensure_ascii=False),
            ))
    service = SubtitlePipeline.__new__(SubtitlePipeline)
    service.engine, service._speech_extents = engine, {}
    yield service, engine
    engine.dispose()


TARGET = {"author": "", "platform": "", "account": "", "session_id": ""}


def _order(hit):
    return hit["sort_at"], hit["cue_index"], hit["segment_id"]


@pytest.mark.parametrize("newest", [True, False])
def test_speech_page_matches_the_full_search(speech, newest):
    service, _engine = speech
    full = service.search_speech_hits(query="", from_utc=None, to_utc=None, **TARGET)
    full.sort(key=_order, reverse=newest)
    assert len(full) > 200
    for limit in (1, 10, 50, 137, len(full), len(full) + 50):
        hits, total = service.search_speech_page(limit=limit, newest=newest, **TARGET)
        assert total == len(full)
        assert hits[:limit] == full[:limit]


def test_speech_page_reads_only_needed_transcripts_and_follows_regeneration(speech):
    service, engine = speech
    _, total = service.search_speech_page(limit=5, newest=True, **TARGET)
    reads = []
    sa.event.listen(engine, "before_cursor_execute", lambda c, cur, statement, *_: reads.append(statement))
    service.search_speech_page(limit=5, newest=True, **TARGET)
    bodies = [statement for statement in reads if statement.startswith("SELECT segments.transcript_json")]
    assert 0 < len(bodies) < 24
    target = f"{101:032x}"
    with engine.begin() as conn:
        old = len(json.loads(conn.scalar(sa.select(segments.c.transcript_json).where(segments.c.id == target))))
        conn.execute(segments.update().where(segments.c.id == target).values(
            transcript_generation="again", transcript_json=json.dumps([
                {"index": i, "start_ms": 1_700_000 + i, "end_ms": 1_700_500 + i, "text": "再生成"} for i in range(1, old + 4)
            ], ensure_ascii=False),
        ))
    assert service.search_speech_page(limit=5, newest=True, **TARGET)[1] == total + 3
