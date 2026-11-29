"""コメント字幕の区間割当、補正の公開時保存、録画詳細の補正入力。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows.comment_srt import SegmentClock, assign_comments
from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service


def _row(i, at, body, *, posted=True):
    row = type("Row", (), {})()
    row.id = i
    row.posted_at = at.isoformat() if posted else None
    row.received_at = at.isoformat()
    row.body = body
    row.author = ""
    row.author_id = "viewer"
    row.author_name = "視聴者"
    row.is_anonymous = False
    row.anonymous_number = None
    return row


def test_comment_is_assigned_to_one_segment_and_not_clamped():
    start = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    early = _row(1, start - timedelta(milliseconds=500), "開始前")
    inside = _row(2, start + timedelta(seconds=1), "本編", posted=False)
    clocks = [
        SegmentClock("a", 1, start, 10_000, 2_000),
        SegmentClock("b", 2, start - timedelta(seconds=1), 10_000, 0),
    ]
    assigned = assign_comments([early, inside], clocks)
    assert assigned.excluded == 0
    assert assigned.cues["b"][0].start_ms == 500
    assert "開始前" in assigned.cues["b"][0].text
    assert assigned.cues["a"][0].start_ms == 3_000
    assert "本編" in assigned.cues["a"][0].text
    assert assigned.received_fallback == {"a": 1, "b": 0}


def test_overlapping_windows_keep_the_lower_segment_number():
    start = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    comment = _row(7, start + timedelta(seconds=9), "重なり")
    clocks = [
        SegmentClock("later", 2, start, 20_000, 0),
        SegmentClock("earlier", 1, start, 20_000, 0),
    ]
    assigned = assign_comments([comment], clocks)
    assert assigned.cues["earlier"] and not assigned.cues["later"]


def test_offset_persists_only_after_publish_and_detail_shows_editor(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18094)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    recording.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        start = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
        session_id = "a" * 32
        first_id, second_id = "b" * 32, "c" * 32
        first = recording / "s001.mp4"
        second = recording / "s002.mp4"
        first.write_bytes(b"video-a")
        second.write_bytes(b"video-b")
        first_identity = file_identity(first)
        second_identity = file_identity(second)
        with engine.begin() as connection:
            broadcast_id = int(connection.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="ext", account="demo", title="live",
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id=session_id, broadcast_id=broadcast_id, started_at=start.isoformat(),
                ended_at=(start + timedelta(seconds=20)).isoformat(),
                converged_at=(start + timedelta(seconds=20)).isoformat(),
                recording_state="valid", comment_state="complete", mode="instant",
            ))
            for seg_id, path, identity, number in (
                (first_id, first, first_identity, 1),
                (second_id, second, second_identity, 2),
            ):
                connection.execute(segments.insert().values(
                    id=seg_id, session_id=session_id, state="valid", temporary_path=str(path.with_suffix(".part")),
                    path=str(path), volume_id=str(identity[0]), file_id=str(identity[1]),
                    duration_ms=20_000, started_at=start.isoformat(), sync_method="first_write_observed",
                    size_bytes=path.stat().st_size, raw_retained=False, segment_no=number,
                    srt_state="pending", speech_state="pending", ass_state="pending",
                    last_write_at=(start + timedelta(seconds=30)).isoformat() if seg_id == first_id else None,
                ))
            connection.execute(comments.insert().values(
                session_id=session_id, event_id="early", posted_at=(start - timedelta(seconds=8)).isoformat(),
                received_at=start.isoformat(), author="視聴者", author_name="視聴者", author_id="viewer",
                body="開始前", saved_at=start.isoformat(),
            ))
            connection.execute(comments.insert().values(
                session_id=session_id, event_id="inside", posted_at=None,
                received_at=(start + timedelta(seconds=1)).isoformat(), author="視聴者", author_name="視聴者",
                author_id="viewer", body="本編", saved_at=start.isoformat(),
            ))

        result = service.subtitles.regenerate_comment_srt(second_id, sync_offset_ms=0)
        assert result["srt_state"] == "none"
        assert result["excluded"] == 1
        assert result["received_fallback"] == 0
        first_srt = first.with_name(first.stem + "_comment.srt")
        assert first_srt.is_file()
        assert "本編" in first_srt.read_text(encoding="utf-8")
        assert not second.with_name(second.stem + "_comment.srt").exists()

        original = first_srt.read_bytes()
        def _fail_publish(*_args, **_kwargs):
            raise OSError("publish failed")
        monkeypatch.setattr("live_recorder_windows.subtitles._publish_or_replace", _fail_publish)
        try:
            service.subtitles.regenerate_comment_srt(first_id, sync_offset_ms=5_000)
        except OSError:
            pass
        else:
            raise AssertionError("公開失敗が伝わっていません")
        with engine.connect() as connection:
            offset = connection.execute(sa.select(segments.c.sync_offset_ms).where(segments.c.id == first_id)).scalar_one()
        assert offset == 0
        assert first_srt.read_bytes() == original

        monkeypatch.undo()
        updated = service.subtitles.regenerate_comment_srt(first_id, sync_offset_ms=5_000)
        assert updated["srt_state"] == "valid"
        assert b"00:00:06,000" in first_srt.read_bytes()
        with engine.connect() as connection:
            offset = connection.execute(sa.select(segments.c.sync_offset_ms).where(segments.c.id == first_id)).scalar_one()
        assert offset == 5_000

        client = TestClient(service.app, base_url="http://127.0.0.1:18094")
        page = client.get(f"/partials/recordings/{session_id}")
        assert page.status_code == 200
        assert 'data-sync-offset="' + first_id + '"' in page.text
        assert 'value="5000"' in page.text
        assert "範囲外 1 件" in page.text
        assert "受信時刻 1 件" in page.text
        assert "ツイキャスの投稿時刻は秒単位です。" in page.text
        assert "媒体は書込期間より10.0秒短い" in page.text
        headers = {"X-CSRF-Token": service.csrf, "Origin": "http://127.0.0.1:18094"}
        response = client.post(
            f"/api/v1/segments/{first_id}/comment-srt", headers=headers, json={"sync_offset_ms": 1500},
        )
        assert response.status_code == 200
        assert response.json()["srt_state"] == "valid"
        assert b"00:00:02,500" in first_srt.read_bytes()
    finally:
        engine.dispose()
