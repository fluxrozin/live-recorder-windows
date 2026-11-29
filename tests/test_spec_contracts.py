"""要求§7.8・§7.9・§7.10と設計§18.5の結果を、外部通信なしで確認する。"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows.capture import Broadcast, Comment, run_capture
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.maintenance import delete_archive
from live_recorder_windows.recorder import Events
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service
from live_recorder_windows.streamers import create_streamer
from live_recorder_windows.subtitles import SubtitlePipeline


def _settings() -> dict:
    return copy.deepcopy(read_toml(Path("config.toml"))[1])


def _service(tmp_path: Path, port: int):
    root = tmp_path.resolve() / f"dedicated-{port}"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    for path in (data, state, recording):
        path.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
    return service, engine, recording


def _video(folder: Path, name: str, *, playable: bool = False) -> tuple[Path, tuple[int, int]]:
    path = folder / name
    if playable:
        import subprocess

        from live_recorder_windows.media import MediaTools

        tools = MediaTools.resolve()
        subprocess.run([
            str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=10",
            "-t", "0.4", "-c:v", "libx264", str(path),
        ], check=True, timeout=20)
    else:
        path.write_bytes(b"spec-media")
    return path, file_identity(path)


def test_open_session_does_not_generate_subtitles_or_change_saved_comments(tmp_path):
    service, engine, recording = _service(tmp_path, 18190)
    try:
        video, identity = _video(recording, "open.mp4")
        original = video.read_bytes()
        started = datetime(2026, 11, 29, 1, 0, tzinfo=UTC).isoformat()
        sid = "a" * 32
        body = "収束前の原文\x00"
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:open", account="open", title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=started, recording_state="active",
                comment_state="active", mode="auto",
            ))
            conn.execute(segments.insert().values(
                id="open-seg", session_id=sid, segment_no=1, state="valid",
                temporary_path=str(recording / "open.part"), path=str(video),
                volume_id=str(identity[0]), file_id=str(identity[1]),
                started_at=started, duration_ms=4000, size_bytes=len(original),
                srt_state="none", speech_state="none", ass_state="none",
            ))
            conn.execute(comments.insert().values(
                session_id=sid, event_id="c1", posted_at=started, received_at=started,
                author="視聴者", author_name="視聴者", author_id="viewer", body=body,
            ))
        pipe = service.subtitles
        with pytest.raises(ValueError, match="収束"):
            pipe.regenerate_comment_srt("open-seg")
        with pytest.raises(RuntimeError, match="収束"):
            pipe.request_speech_regen("open-seg")
        assert pipe.run_speech_for_segment("open-seg")["speech_state"] == "pending"
        assert pipe.run_ass_for_segment("open-seg")["ass_state"] == "pending"
        assert video.read_bytes() == original
        assert not video.with_name("open_comment.srt").exists()
        with engine.connect() as conn:
            stored = conn.scalar(sa.select(comments.c.body).where(comments.c.session_id == sid))
        assert stored == body
    finally:
        engine.dispose()


def test_failed_collection_publishes_only_comments_inside_the_recording(tmp_path):
    engine = open_database(tmp_path / "failed-collection.sqlite3", 5000)
    try:
        video, identity = _video(tmp_path, "inside.mp4", playable=True)
        start = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
        sid = "b" * 32
        kept = "本編のコメント 🎁"
        early = "開始前の履歴"
        raw_body = "00:00:01,000 --> 00:00:02,000\n" + kept
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:inside", account="inside", title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=start.isoformat(), ended_at=start.isoformat(),
                recording_state="valid", comment_state="failed", mode="auto",
            ))
            conn.execute(segments.insert().values(
                id="inside-seg", session_id=sid, segment_no=1, state="valid",
                temporary_path=str(tmp_path / "inside.part"), path=str(video),
                volume_id=str(identity[0]), file_id=str(identity[1]),
                started_at=start.isoformat(), duration_ms=10_000, size_bytes=video.stat().st_size,
                speech_state="empty", srt_state="none", ass_state="none",
            ))
            conn.execute(comments.insert().values(
                session_id=sid, event_id="early", posted_at=(start - timedelta(seconds=2)).isoformat(),
                received_at=(start - timedelta(seconds=2)).isoformat(), author="視聴者",
                author_name="視聴者", author_id="viewer", body=early,
            ))
            conn.execute(comments.insert().values(
                session_id=sid, event_id="kept", posted_at=(start + timedelta(seconds=1)).isoformat(),
                received_at=(start + timedelta(seconds=1)).isoformat(), author="視聴者",
                author_name="視聴者", author_id="viewer", body=raw_body,
            ))
        pipe = SubtitlePipeline(engine, _settings(), None, Events())
        result = pipe.regenerate_comment_srt("inside-seg")
        assert result["srt_state"] == "valid"
        assert result["excluded"] == 1
        srt = video.with_name("inside_comment.srt").read_text(encoding="utf-8")
        assert "00:00:01,000 --> 00:00:05,000" in srt
        assert "本編のコメント 🎁 (視聴者 | @viewer)" in srt
        assert "-->" not in srt.split("本編のコメント")[0].splitlines()[-1]
        assert early not in srt
        with engine.connect() as conn:
            stored = set(conn.scalars(sa.select(comments.c.body).where(comments.c.session_id == sid)))
        assert stored == {early, raw_body}
    finally:
        engine.dispose()


def test_failed_recording_keeps_the_comment_already_saved(tmp_path, monkeypatch):
    from live_recorder_windows import capture as capture_mod

    def _fail(*_args, **_kwargs):
        raise ValueError("stall")

    monkeypatch.setattr(capture_mod, "record", _fail)
    settings = _settings()
    settings["storage"]["min_free_gib"] = 0
    settings["storage"]["max_recording_gib"] = 0
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    engine = open_database(tmp_path / "failed-recording.sqlite3", 5000)
    body = "映像がなくても残すコメント"
    try:
        def collect(save, _deadline, _stop):
            save([Comment("evt-1", body, "視聴者", datetime.now(UTC))])
            return "failed"

        with pytest.raises(ValueError, match="書込済み映像データがありません"):
            run_capture(
                engine, settings, recordings, Broadcast("fixture", "loopback", "1", "短時間"),
                "hls://http://127.0.0.1/unused.m3u8", "best", 5, collect, __import__("threading").Event(),
            )
        with engine.connect() as conn:
            stored = conn.scalars(sa.select(comments.c.body)).all()
        assert stored == [body]
        assert list(recordings.rglob("*.mp4")) == []
    finally:
        engine.dispose()


def test_identity_stays_fixed_and_media_is_not_served_or_fetched(tmp_path, monkeypatch):
    def _refuse_download(*_args, **_kwargs):
        raise AssertionError("モデルを取得しました")

    monkeypatch.setattr("live_recorder_windows.models._default_hf_download", _refuse_download)
    service, engine, recording = _service(tmp_path, 18191)
    try:
        created = create_streamer(engine, platform="tiktok", identifier="@spec_cov", display_name="表示")
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{service.settings['server']['web_port']}")
        headers = {
            "X-CSRF-Token": service.csrf,
            "Origin": f"http://127.0.0.1:{service.settings['server']['web_port']}",
        }
        streamer_id = created["id"]
        rejected = client.patch(
            f"/api/v1/streamers/{streamer_id}",
            json={"platform": "twitcasting", "normalized_id": "other"},
            headers=headers,
        )
        assert rejected.status_code == 422
        assert client.patch(
            f"/api/v1/streamers/{streamer_id}", json={"monitoring_enabled": False}, headers=headers,
        ).status_code == 200
        blocked = client.patch(
            f"/api/v1/streamers/{streamer_id}", json={"recording_enabled": False}, headers=headers,
        )
        assert blocked.status_code == 409
        renamed = client.patch(
            f"/api/v1/streamers/{streamer_id}", json={"display_name": "新しい表示"}, headers=headers,
        )
        assert renamed.status_code == 200
        assert renamed.json()["platform"] == "tiktok"
        assert renamed.json()["normalized_id"] == created["normalized_id"]
        assert renamed.json()["recording_enabled"] is True

        video, identity = _video(recording, "kept.mp4")
        original = video.read_bytes()
        sid = "c" * 32
        started = datetime(2026, 11, 29, 2, 0, tzinfo=UTC).isoformat()
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:kept", account=created["normalized_id"], title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=started, ended_at=started,
                recording_state="valid", comment_state="complete", mode="auto",
            ))
            conn.execute(segments.insert().values(
                id="kept-seg", session_id=sid, segment_no=1, state="valid",
                temporary_path=str(recording / "kept.part"), path=str(video),
                volume_id=str(identity[0]), file_id=str(identity[1]), size_bytes=len(original),
                speech_state="running", srt_state="none", ass_state="none",
            ))
        detail = client.get(f"/api/v1/sessions/{sid}", headers=headers)
        assert detail.status_code == 200
        payload = detail.json()
        assert "external_id" not in payload
        assert all(not key.endswith("_path") and key != "path" for part in payload["segments"] for key in part)
        assert client.get(f"/recordings/{video.name}", headers=headers).status_code == 404
        assert client.get(f"/api/v1/sessions/{sid}/media", headers=headers).status_code == 404
        download = client.post("/api/v1/models/large-v3/download", headers=headers)
        assert download.status_code == 409
        with pytest.raises(RuntimeError, match="進行中"):
            delete_archive(engine, service.target.control, sid, active_session_ids=set())
        assert video.read_bytes() == original
    finally:
        engine.dispose()
