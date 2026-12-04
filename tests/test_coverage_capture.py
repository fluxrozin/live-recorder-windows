"""capture.py の未実行分岐テスト。"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa

from live_recorder_windows import capture
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.media import MediaInterrupted, MediaTools


def _settings() -> dict:
    return read_toml(Path("config.toml"))[1]


def _seed_session(engine, tmp_path: Path, *, session_id: str = "s1", seg_id: str = "seg1", state: str = "pending",
                  naming_directory: str | None = None, naming_stem: str | None = "stem"):
    now = datetime.now(UTC).isoformat()
    with engine.begin() as conn:
        bid = int(conn.execute(broadcasts.insert().values(
            platform="fixture", external_id=f"ext-{session_id}", account="loopback", title="live",
        )).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id=session_id, broadcast_id=bid, started_at=now, ended_at=now,
            recording_state="active", comment_state="complete", mode="instant",
            naming_directory=naming_directory or str(tmp_path), naming_stem=naming_stem,
        ))
        raw = tmp_path / f".{seg_id}.recording.part"
        conn.execute(segments.insert().values(
            id=seg_id, session_id=session_id, state=state, segment_no=1,
            temporary_path=str(raw), wall_started_at=now, raw_retained=False,
        ))
    return raw, now


def test_capture_hold_or_discard_and_helpers(tmp_path, monkeypatch):
    engine = open_database(tmp_path / "cap1.sqlite3", 5000)
    settings = _settings()
    try:
        # 1) Empty raw file with matching identity is removed and segment deleted
        raw1, now = _seed_session(engine, tmp_path, session_id="s1", seg_id="seg1")
        raw1.write_bytes(b"")
        id1 = file_identity(raw1)
        assert capture._hold_or_discard_raw(engine, "seg1", raw1, id1, now) is False
        assert not raw1.exists()

        # 2) Non-empty raw file is retained and marked held
        raw2, now = _seed_session(engine, tmp_path, session_id="s2", seg_id="seg2")
        raw2.write_bytes(b"bytes")
        id2 = file_identity(raw2)
        assert capture._hold_or_discard_raw(engine, "seg2", raw2, id2, now) is True
        with engine.connect() as conn:
            assert conn.scalar(sa.select(segments.c.state).where(segments.c.id == "seg2")) == "held"

        # 3) Unmounted volume retains and marks held
        raw3, now = _seed_session(engine, tmp_path, session_id="s3", seg_id="seg3")
        monkeypatch.setattr(capture, "volume_mounted", lambda _p: False)
        assert capture._hold_or_discard_raw(engine, "seg3", raw3, (1, 2), now) is True
        monkeypatch.undo()

        # 4) record() returns None immediately when stop is already set
        stop = threading.Event()
        stop.set()
        assert capture.record(engine, settings, "http://127.0.0.1:1/a.m3u8", "best", raw2, time.monotonic() + 5, stop, None) is None

        # 5) _wait_for_live handles exception, retry, stop, and timeout
        stop2 = threading.Event()
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient")
            return None

        settings["monitoring"]["orphan_recheck_seconds"] = 0.08
        assert capture._wait_for_live(flaky, stop2, time.monotonic() + 1.0, 0.01, settings) is None
        assert calls["n"] >= 1

        stop2.set()
        assert capture._wait_for_live(lambda: True, stop2, time.monotonic() + 1.0, 0.01, settings) is None

        # 6) check_capacity raises CapacityExceeded on disk_usage OSError
        monkeypatch.setattr(capture.shutil, "disk_usage", lambda _d: (_ for _ in ()).throw(OSError("no disk")))
        with pytest.raises(capture.CapacityExceeded):
            capture.check_capacity(engine, settings, tmp_path, 0)
    finally:
        engine.dispose()


def test_capture_finalize_fallback_collision_and_recovery(tmp_path, monkeypatch):
    engine = open_database(tmp_path / "cap2.sqlite3", 5000)
    settings = _settings()
    try:
        # 1) finalize_segment_media: expected_raw_id mismatch
        raw1, now = _seed_session(engine, tmp_path, session_id="s1", seg_id="seg1")
        raw1.write_bytes(b"rawdata")
        raw1_id = file_identity(raw1)
        cand1 = tmp_path / ".seg1.remux.part"

        class _FakeTools:
            def __init__(self, *, remux_exc=None, probe_result=("h264", "mpegts", 2000)):
                self.remux_exc = remux_exc
                self.probe_result = probe_result

            def remux(self, *_a, **_k):
                if self.remux_exc:
                    raise self.remux_exc
                cand1.write_bytes(b"mp4")
                return 2000

            def probe(self, *_a, **_k):
                return self.probe_result

        with pytest.raises(ValueError, match="所有世代が変わりました"):
            capture.finalize_segment_media(
                engine, settings, "seg1", tmp_path, raw1, cand1, "clip_s001.mp4",
                time.time() - 2, time.time(), _FakeTools(), "fixture", now,
                expected_raw_id=(raw1_id[0], raw1_id[1] + 1),
            )

        # 2) finalize_segment_media: remux raises MediaInterrupted -> propagates & clears candidate_path
        with pytest.raises(MediaInterrupted):
            capture.finalize_segment_media(
                engine, settings, "seg1", tmp_path, raw1, cand1, "clip_s001.mp4",
                time.time() - 2, time.time(), _FakeTools(remux_exc=MediaInterrupted("stop")), "fixture", now,
                expected_raw_id=raw1_id,
            )

        # 3) finalize_segment_media: remux fails with RuntimeError -> falls back to publishing raw (.ts) + disambiguator on name collision
        (tmp_path / "clip_s001.ts").write_bytes(b"existing")
        dest = capture.finalize_segment_media(
            engine, settings, "seg1", tmp_path, raw1, cand1, "clip_s001.mp4",
            time.time() - 2, time.time(), _FakeTools(remux_exc=RuntimeError("remux fail")), "fixture", now,
            expected_raw_id=raw1_id,
        )
        assert dest.suffix == ".ts" and "_q" in dest.name and dest.exists()

        # 4) _accept_published_segment handles FileNotFoundError and OSError on raw removal
        missing_raw = tmp_path / "missing.part"
        capture._accept_published_segment(engine, "seg1", missing_raw, (1, 2), dest)

        bad_raw = tmp_path / "bad.part"
        bad_raw.write_bytes(b"x")
        capture._accept_published_segment(engine, "seg1", bad_raw, (1, 2), dest)
        with engine.connect() as conn:
            assert conn.scalar(sa.select(segments.c.raw_retained).where(segments.c.id == "seg1")) is True

        # 5) recover_publishing_segments: MediaTools.resolve failure + skipped invalid rows
        raw_p, now_p = _seed_session(engine, tmp_path, session_id="sp1", seg_id="segp1", state="publishing")
        monkeypatch.setattr(MediaTools, "resolve", lambda *_a, **_k: (_ for _ in ()).throw(ValueError("no ffmpeg")))
        capture.recover_publishing_segments(engine, settings)
        monkeypatch.undo()

        # Row with missing path/volume_id is skipped, row with bad parent/name is skipped, probe=0 is skipped
        monkeypatch.setattr(MediaTools, "resolve", lambda *_a, **_k: _FakeTools(probe_result=("h264", "mp4", 0)))
        capture.recover_publishing_segments(engine, settings)
        other_dir = tmp_path / "other"
        other_dir.mkdir()
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "segp1").values(
                path=str(other_dir / "x.mp4"), candidate_path=str(raw_p),
                duration_ms=1000, volume_id="1", file_id="2",
            ))
        capture.recover_publishing_segments(engine, settings)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "segp1").values(
                path=str(tmp_path / "x.mp4"), candidate_path=str(tmp_path / "wrong.part"),
            ))
        capture.recover_publishing_segments(engine, settings)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "segp1").values(
                candidate_path=str(raw_p),
            ))
        raw_p.write_bytes(b"data")
        capture.recover_publishing_segments(engine, settings)
        monkeypatch.undo()

        # 6) recover_recording_parts & _finalize_verified_raw guard branches
        raw_r, now_r = _seed_session(engine, tmp_path, session_id="sr1", seg_id="segr1", state="pending")
        raw_r.write_bytes(b"data")
        rid = file_identity(raw_r)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "segr1").values(
                raw_volume_id=str(rid[0]), raw_file_id=str(rid[1]),
            ))
        monkeypatch.setattr(MediaTools, "resolve", lambda *_a, **_k: _FakeTools(probe_result=("h264", "mpegts", 0)))
        capture.recover_recording_parts(engine, now_r, settings=settings)
        with engine.connect() as conn:
            assert conn.scalar(sa.select(segments.c.state).where(segments.c.id == "segr1")) == "held"
        monkeypatch.undo()

        # 7) generate_session_comment_srts: missing clock -> held; mismatched video identity -> held
        raw_c, now_c = _seed_session(engine, tmp_path, session_id="sc1", seg_id="segc1", state="valid")
        vid = tmp_path / "v.mp4"
        vid.write_bytes(b"mp4")
        with engine.begin() as conn:
            # segc1 has no started_at/duration_ms -> clock is None -> held
            conn.execute(segments.insert().values(
                id="segc2", session_id="sc1", state="valid", segment_no=2,
                temporary_path=str(tmp_path / "v2.part"), path=str(vid),
                started_at=now_c, duration_ms=5000, volume_id="1", file_id="999999",
                raw_retained=False,
            ))
            conn.execute(comments.insert().values(
                session_id="sc1", event_id="c1",
                author="u", body="hello",
                posted_at=now_c, received_at=now_c,
            ))
        capture.generate_session_comment_srts(engine, settings, "sc1", "complete")
        with engine.connect() as conn:
            s1_state = conn.scalar(sa.select(segments.c.srt_state).where(segments.c.id == "segc1"))
            s2_state = conn.scalar(sa.select(segments.c.srt_state).where(segments.c.id == "segc2"))
        assert s1_state == "held" and s2_state == "held"
    finally:
        engine.dispose()


def test_finalize_applies_measured_head_lead(tmp_path):
    """実測した録画先頭のまとめ取得分だけ started_at を最初の書込より前へ戻し、根拠を保存する。"""
    engine = open_database(tmp_path / "cap-head.sqlite3", 5000)
    settings = _settings()
    try:
        for seg_id, lead, expected_method in (
            ("segh1", 12_000, "first_write_observed_head_burst_measured"),
            ("segh2", 0, "first_write_observed"),
        ):
            raw, now = _seed_session(engine, tmp_path, session_id=f"s-{seg_id}", seg_id=seg_id)
            raw.write_bytes(b"rawdata")
            cand = tmp_path / f".{seg_id}.remux.part"
            seen: dict = {}

            class _Tools:
                def remux(self, *_a, **_k):
                    cand.write_bytes(b"mp4")
                    return 60_000

                def analyse_timeline(self, *_a, **kwargs):
                    seen.update(kwargs)
                    return [], lead

            first = 1_764_756_000.0
            last_write = first + 50.0
            capture.finalize_segment_media(
                engine, settings, seg_id, tmp_path, raw, cand, f"{seg_id}_s001.mp4",
                first, last_write, _Tools(), "fixture", now, expected_raw_id=file_identity(raw),
                write_checkpoints=[(1, 1)],
            )
            assert seen["first_wall_ms"] == 1_764_756_000_000
            assert seen["last_write_ms"] == 1_764_756_050_000
            with engine.connect() as conn:
                row = conn.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
            started = datetime.fromisoformat(row.started_at)
            assert started == datetime.fromtimestamp(first - lead / 1000, UTC)
            assert row.sync_method == expected_method
            assert row.head_lead_ms == (lead or None)
    finally:
        engine.dispose()
