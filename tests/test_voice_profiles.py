"""配信者プロファイル（段階1：候補の提示）の検証。推論と音声切り出しは差し替え、実音声・実モデルは使わない。"""

from __future__ import annotations

import sqlite3
import time
import wave
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows import cli
from live_recorder_windows.database import (
    SCHEMA_REVISION,
    open_database,
    speaker_profile_samples,
    speaker_profiles,
    streamers,
)
from live_recorder_windows.extended_ass_audio import evaluate_sample_quality
from live_recorder_windows.maintenance import (
    create_backup,
    list_deleted_voice,
    record_deleted_voice,
    stage_backup_restore,
)
from live_recorder_windows.profile_worker import decode_vector, encode_vector, run_overlap, run_rank
from live_recorder_windows.voice_profiles import MIN_SAMPLES, OVERLAP_LIMIT, VoiceError
from test_db_backup import _revision, _root
from test_extended_ass_stage2 import _make_service, _seed_segment

SEGMENT = "b" * 32
SRT = "".join(
    f"{i}\n00:00:{i * 4:02d},000 --> 00:00:{i * 4 + 3:02d},000\n発話{i}\n\n" for i in range(1, 15)
)


def _vector(seed: int, *, own: bool = True) -> np.ndarray:
    """本人の声は1軸の近く、別の声は直交する軸にする。"""
    vector = np.zeros(256, dtype=np.float32)
    vector[0 if own else 1] = 1.0
    vector[2 + seed % 200] = 0.3
    return vector / np.linalg.norm(vector)


def _write_wav(path: Path, duration_ms: int) -> None:
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16_000)
        writer.writeframes(bytes(duration_ms * 32))


class _Tools:
    def extract_wav_slice(self, source, destination, start_ms, end_ms, timeout, log_level="warning", *, stop=None):
        Path(destination).write_bytes(b"wav")

    def extract_wav(self, source, destination, timeout, log_level="warning", *, stop=None):
        _write_wav(Path(destination), 60_000)


class _Worker:
    def __init__(self):
        self.requests: list[dict] = []
        self.other: set[int] = set()
        self.overlap: set[int] = set()
        self.ranking: list[int] = []

    def __call__(self, request: dict):
        self.requests.append(request)
        if request["op"] == "rank":
            return "ok", {"cue_ids": self.ranking}, ""
        if request["op"] == "overlap":
            return "ok", {"items": [
                {"key": clip["key"], "overlap_ratio": 0.57 if clip["key"] in self.overlap else 0.0}
                for clip in request["clips"]
            ]}, ""
        items = []
        for clip in request["clips"]:
            key = int(clip["key"])
            vector = _vector(key, own=key not in self.other)
            items.append({
                "key": key, "speech_ms": 2500, "overlap_ratio": 0.8 if key in self.overlap else 0.0,
                "embedding": encode_vector(vector), "halves": None,
            })
        return "ok", {"items": items}, ""


def _add_streamer(engine, *, platform="twitcasting", account="streamer-s2", name="配信者A") -> int:
    with engine.begin() as connection:
        return int(connection.execute(streamers.insert().values(
            platform=platform, normalized_id=account, display_name=name, search_key=account,
            registered=True, created_at="2026-12-01T00:00:00+00:00", updated_at="2026-12-01T00:00:00+00:00",
        )).inserted_primary_key[0])


@pytest.fixture
def env(tmp_path, monkeypatch):
    service, engine, recording = _make_service(tmp_path, 18261)
    _video, generation, _ = _seed_segment(engine, recording, srt_text=SRT)
    streamer_id = _add_streamer(engine)
    worker = _Worker()
    service.voices.worker_fn = worker
    service.voices.tools_fn = _Tools
    monkeypatch.setattr(service.models, "is_ready", lambda name: True)
    try:
        yield service, engine, streamer_id, generation, worker
    finally:
        service.voices.stop()
        engine.dispose()


def _wait_candidates(voices, generation) -> dict:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        state = voices.candidate_state(SEGMENT, generation)
        if state and state["state"] != "running":
            return state
        time.sleep(0.02)
    raise AssertionError("candidate search did not finish")


def _sample_count(engine) -> int:
    with engine.connect() as connection:
        return connection.scalar(sa.select(sa.func.count()).select_from(speaker_profile_samples))


def test_registration_requires_link_and_checks_quality(env):
    service, engine, streamer_id, generation, worker = env
    voices = service.voices
    with pytest.raises(VoiceError) as unlinked:
        voices.register(SEGMENT, generation, [1])
    assert unlinked.value.status == 409

    profile_id = voices.create(None, streamer_id)
    assert voices.profile(profile_id)["name"] == "配信者A"
    worker.overlap = {3}
    worker.other = {4}
    result = voices.register(SEGMENT, generation, [1, 2, 3, 4, 99])
    assert sorted(result["accepted"]) == [1, 2]
    assert {item["cue_id"] for item in result["rejected"]} == {3, 4, 99}
    again = voices.register(SEGMENT, generation, [1])
    assert again["accepted"] == [] and again["rejected"][0]["reason"] == "登録済みです"
    state = voices.segment_state(SEGMENT)
    assert state["registered_cues"] == [1, 2] and state["status"]["state"] == "building"
    with pytest.raises(VoiceError) as stale:
        voices.register(SEGMENT, "0-0", [5])
    assert stale.value.status == 409


def _wait_overlaps(voices, generation) -> dict:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        state = voices.overlap_state(SEGMENT, generation)
        if state and state["state"] != "running":
            return state
        time.sleep(0.02)
    raise AssertionError("overlap check did not finish")


def test_overlap_limit_matches_the_quality_check():
    def issues(ratio: float) -> list:
        return evaluate_sample_quality(
            cues_by_id={1: {"start_ms": 0, "end_ms": 3000}}, sample_ids=[1], embeddings={1: _vector(1)},
            other_centroids=[], overlap_ratios={1: ratio},
        )

    assert issues(OVERLAP_LIMIT) and not issues(OVERLAP_LIMIT - 0.001)


def test_run_overlap_measures_each_clip(tmp_path):
    clip = tmp_path / "clip.wav"
    _write_wav(clip, 1_000)

    def pyannote(path, model, duration):
        overlap = np.concatenate([np.ones(5), np.zeros(5)]).astype(np.float32)
        return np.ones(10, dtype=np.float32), overlap, duration / 10

    result = run_overlap(
        {"pyannote_model_file": "m", "clips": [{"key": 7, "wav": str(clip)}]}, pyannote_fn=pyannote,
    )
    assert result == {"items": [{"key": 7, "overlap_ratio": 0.5}]}


def test_overlap_check_shows_and_excludes_blocked_cues(env, monkeypatch):
    service, _engine, streamer_id, generation, worker = env
    voices = service.voices
    monkeypatch.setattr(service.recorder, "detail", lambda session_id: None)
    with pytest.raises(VoiceError) as unlinked:
        voices.start_overlap_check(SEGMENT, generation)
    assert unlinked.value.status == 409

    voices.create(None, streamer_id)
    worker.overlap = {3, 5}
    voices.start_overlap_check(SEGMENT, generation)
    state = _wait_overlaps(voices, generation)
    assert state["state"] == "done" and state["ratios"][3] == 0.57 and state["ratios"][1] == 0.0
    assert voices.overlap_state(SEGMENT, "0-0") is None
    assert _sample_count(service.engine) == 0  # 検査は何も登録しない
    # 登録時は測り直し、その結果が正（事前表示と違えば理由を返し、表示も更新する）
    worker.overlap = {1}
    result = voices.register(SEGMENT, generation, [1, 2])
    assert result["accepted"] == [2] and "重なりが多い区間です（80%）" in result["rejected"][0]["reason"]
    assert voices.overlap_state(SEGMENT, generation)["ratios"][1] == 0.8


def test_candidates_need_ten_samples_and_skip_registered(env):
    service, engine, streamer_id, generation, worker = env
    voices = service.voices
    voices.create("配信者A", streamer_id)
    voices.register(SEGMENT, generation, list(range(1, MIN_SAMPLES)))
    with pytest.raises(VoiceError) as short:
        voices.start_candidates(SEGMENT, generation)
    assert short.value.status == 409
    voices.register(SEGMENT, generation, [MIN_SAMPLES])
    assert voices.segment_state(SEGMENT)["status"]["state"] == "ready"

    worker.ranking = [12, 11, 13]
    before = _sample_count(engine)
    voices.start_candidates(SEGMENT, generation)
    state = _wait_candidates(voices, generation)
    assert state["state"] == "done" and state["cue_ids"] == [12, 11, 13]
    request = worker.requests[-1]
    assert [cue["index"] for cue in request["cues"]] == [11, 12, 13, 14]
    assert decode_vector(request["centroid"])[0] > 0.9
    # 候補は自動では登録しない
    assert _sample_count(engine) == before
    assert voices.candidate_state(SEGMENT, "0-0") is None


def test_rank_orders_by_similarity_without_absolute_threshold(tmp_path):
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"x")
    import live_recorder_windows.profile_worker as worker_module

    original = worker_module.wav_duration_ms
    worker_module.wav_duration_ms = lambda path: 60_000
    try:
        result = run_rank(
            wav,
            {
                "centroid": encode_vector(_vector(1)), "pyannote_model_file": "p", "wespeaker_model_file": "w",
                "cues": [
                    {"index": 1, "start_ms": 0, "end_ms": 3000},
                    {"index": 2, "start_ms": 4000, "end_ms": 7000},
                    {"index": 3, "start_ms": 8000, "end_ms": 8500},  # 短すぎる
                    {"index": 4, "start_ms": 10_000, "end_ms": 13_000},  # 重なりが多い
                ],
            },
            pyannote_fn=lambda path, model, duration: (
                np.ones(600), np.concatenate([np.zeros(100), np.ones(40), np.zeros(460)]), 100.0,
            ),
            embed_fn=lambda path, model, spans: {
                cue_id: _vector(cue_id, own=cue_id == 2) for cue_id, _start, _end in spans
            },
        )
    finally:
        worker_module.wav_duration_ms = original
    # 類似度が低くても順位で返す
    assert result == {"cue_ids": [2, 1], "compared": 2}


def test_delete_leaves_tombstone_and_removes_features(env):
    service, engine, streamer_id, generation, _worker = env
    voices = service.voices
    profile_id = voices.create("配信者A", streamer_id)
    voices.register(SEGMENT, generation, [1, 2])
    sample_ids = [sample["id"] for sample in voices.profile(profile_id)["samples"]]
    voices.delete_sample(profile_id, sample_ids[0])
    assert _sample_count(engine) == 1
    voices.delete(profile_id)
    assert _sample_count(engine) == 0
    with engine.connect() as connection:
        assert connection.scalar(sa.select(streamers.c.speaker_profile_id)) is None
        assert connection.scalar(sa.select(sa.func.count()).select_from(speaker_profiles)) == 0
    control = service.target.control
    assert list_deleted_voice(control, "profile") == {profile_id}
    assert set(sample_ids) <= list_deleted_voice(control, "sample")


def test_stale_model_samples_are_reextracted_from_the_source(env):
    service, engine, streamer_id, generation, _worker = env
    voices = service.voices
    profile_id = voices.create("配信者A", streamer_id)
    voices.register(SEGMENT, generation, [1, 2])
    with engine.begin() as connection:
        connection.execute(speaker_profile_samples.update().values(model_sha256="old"))
    status = voices.profile(profile_id)["status"]
    assert status["state"] == "mismatch" and status["stale"] == 2
    assert voices.reextract(profile_id) == {"updated": 2, "unavailable": 0}
    assert voices.profile(profile_id)["status"]["stale"] == 0


def test_links_are_explicit_and_unique(env):
    service, engine, streamer_id, _generation, _worker = env
    voices = service.voices
    other_id = _add_streamer(engine, platform="tiktok", account="streamer-s2", name="配信者A")
    profile_id = voices.create("配信者A", streamer_id)
    # IDと表示名が同じでも自動では結び付けず、候補として示すだけ
    detail = voices.profile(profile_id)
    assert [row["id"] for row in detail["accounts"]] == [streamer_id]
    assert [row["id"] for row in voices.suggestions(detail["accounts"])] == [other_id]
    second = voices.create("別の配信者", other_id)
    with pytest.raises(VoiceError) as taken:
        voices.link(other_id, profile_id)
    assert taken.value.status == 409
    voices.unlink(other_id)
    voices.link(other_id, profile_id)
    assert len(voices.profile(profile_id)["accounts"]) == 2
    assert voices.profile(second)["accounts"] == []


def test_http_routes_pages_and_filter(env):
    service, engine, streamer_id, generation, _worker = env
    client = TestClient(service.app, base_url="http://127.0.0.1:18261")
    headers = {"X-CSRF-Token": service.csrf}
    assert client.post("/api/v1/voice-profiles", json={"streamer_id": streamer_id}).status_code == 403
    created = client.post("/api/v1/voice-profiles", json={"streamer_id": streamer_id}, headers=headers)
    assert created.status_code == 201
    profile_id = created.json()["id"]
    assert client.patch(f"/api/v1/voice-profiles/{profile_id}", json={"name": " "}, headers=headers).status_code == 422
    assert client.patch(
        f"/api/v1/voice-profiles/{profile_id}", json={"name": "配信者B"}, headers=headers,
    ).status_code == 200
    registered = client.post(
        f"/api/v1/segments/{SEGMENT}/voice-samples",
        json={"speech_generation": generation, "cue_ids": [1]}, headers=headers,
    )
    assert registered.status_code == 200 and registered.json()["accepted"] == [1]

    listing = client.get("/streamers")
    assert listing.status_code == 200 and f'data-profile-open="{profile_id}"' in listing.text
    account = client.get(f"/partials/streamers/{streamer_id}/panel")
    assert "配信者B" in account.text and "data-profile-unlink" in account.text
    page = client.get(f"/streamers/profiles/{profile_id}")
    assert page.status_code == 200 and "声のプロファイル" in page.text and "構築中 1/10" in page.text
    assert client.get(f"/partials/streamers/profiles/{profile_id}/panel").status_code == 200
    assert client.get(f"/streamers/profiles/{'0' * 32}").status_code == 404
    timeline = client.get(f"/recordings/{'a' * 32}/timeline")
    assert timeline.status_code == 200 and "data-voice-register" in timeline.text
    voice_part = client.get(f"/partials/recordings/{'a' * 32}/timeline/status?seg={SEGMENT}&part=voice")
    assert voice_part.status_code == 200 and 'data-voice-registered="1"' in voice_part.text
    assert "登録できない発話を調べる" in voice_part.text and "あと9件" in voice_part.text

    service.voices.worker_fn.overlap = {3}
    checked = client.post(
        f"/api/v1/segments/{SEGMENT}/voice-overlap", json={"speech_generation": generation}, headers=headers,
    )
    assert checked.status_code == 202
    assert _wait_overlaps(service.voices, generation)["state"] == "done"
    voice_part = client.get(f"/partials/recordings/{'a' * 32}/timeline/status?seg={SEGMENT}&part=voice")
    assert 'data-voice-blocked="3:57"' in voice_part.text and "登録できない発話は1件" in voice_part.text
    cue_part = client.get(f"/partials/recordings/{'a' * 32}/timeline?seg={SEGMENT}")
    assert cue_part.text.count("重なりが多く登録できません（57%）") == 1
    # 生成のサンプル選択は変えない（重なりが多くても追加できる）
    assert 'data-cue="3"' in cue_part.text
    # 特徴量は画面とAPIに出さない
    for response in (page, account, voice_part):
        assert "embedding" not in response.text

    recordings = client.get(f"/recordings?account=profile%2F{profile_id}")
    assert recordings.status_code == 200 and f"/recordings/{'a' * 32}" in recordings.text
    empty = client.get(f"/recordings?account=profile%2F{'0' * 32}")
    assert empty.status_code == 200 and f"/recordings/{'a' * 32}" not in empty.text

    assert client.delete(f"/api/v1/streamers/{streamer_id}/profile", headers=headers).status_code == 200
    assert client.put(
        f"/api/v1/streamers/{streamer_id}/profile", json={"profile_id": profile_id}, headers=headers,
    ).status_code == 200
    sample_id = service.voices.profile(profile_id)["samples"][0]["id"]
    assert client.delete(f"/api/v1/voice-profiles/{profile_id}/samples/{sample_id}", headers=headers).status_code == 200
    assert client.delete(f"/api/v1/voice-profiles/{profile_id}", headers=headers).status_code == 200
    assert client.get(f"/streamers/profiles/{profile_id}").status_code == 404


def test_0011_upgrade_adds_profiles_and_keeps_streamers(tmp_path):
    path = tmp_path / "db0011.sqlite3"
    open_database(path, 1000).dispose()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        keep = [row for row in db.execute("PRAGMA table_info(streamers)") if row[1] != "speaker_profile_id"]
        definitions = []
        for _cid, name, ctype, notnull, default, pk in keep:
            parts = [f'"{name}"', ctype or "TEXT"]
            if pk:
                parts.append("PRIMARY KEY")
            if notnull:
                parts.append("NOT NULL")
            if default is not None:
                parts.append(f"DEFAULT {default}")
            definitions.append(" ".join(parts))
        db.execute("DROP TABLE streamers")
        db.execute(f"CREATE TABLE streamers ({', '.join(definitions)})")
        db.execute("DROP TABLE speaker_profile_samples")
        db.execute("DROP TABLE speaker_profiles")
        db.execute(
            "INSERT INTO streamers(platform, normalized_id, display_name, search_key, monitoring_enabled,"
            " recording_enabled, registered, monitor_state, consecutive_failures, created_at, updated_at)"
            " VALUES ('twitcasting', 'acc', 'n', 'acc', 0, 0, 1, 'DISABLED', 0, 'c', 'u')"
        )
        db.execute("UPDATE alembic_version SET version_num = '0011'")

    upgraded = open_database(path, 1000)
    try:
        with upgraded.connect() as connection:
            assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar() == SCHEMA_REVISION
            row = connection.execute(sa.select(streamers.c.normalized_id, streamers.c.speaker_profile_id)).one()
            assert row == ("acc", None)
            assert connection.scalar(sa.select(sa.func.count()).select_from(speaker_profiles)) == 0
    finally:
        upgraded.dispose()


def test_restore_does_not_bring_back_deleted_voice_data(tmp_path):
    target, settings, data, _state, _recording = _root(tmp_path, 18262)
    db_path = data / "live-recorder.sqlite3"
    engine = open_database(db_path, 1000)
    now = "2026-12-10T00:00:00+00:00"
    streamer_id = _add_streamer(engine)
    sample = {
        "embedding": b"x", "embedding_sha256": "h", "model_sha256": "m", "feature_version": "v",
        "source_session_id": "s", "source_segment_id": "g", "source_segment_no": 1, "source_cue": 1,
        "source_start_ms": 0, "source_end_ms": 1, "source_transcript_generation": "1-1",
        "effective_speech_ms": 2000, "overlap_ratio": 0.0, "verified_at": now,
    }
    with engine.begin() as connection:
        for profile_id in ("1" * 32, "2" * 32):
            connection.execute(speaker_profiles.insert().values(
                id=profile_id, name=profile_id[:1], created_at=now, updated_at=now,
            ))
            for suffix in ("a", "b"):
                connection.execute(speaker_profile_samples.insert().values(
                    id=profile_id[:31] + suffix, profile_id=profile_id, **sample,
                ))
        connection.execute(streamers.update().where(streamers.c.id == streamer_id).values(
            speaker_profile_id="1" * 32,
        ))
    engine.dispose()
    backups = data / "backups"
    name = create_backup(db_path, backups)["name"]

    # バックアップ後に、配信者1件と別の配信者のサンプル1件を削除した記録
    record_deleted_voice(target.control, "profile", ["1" * 32])
    record_deleted_voice(target.control, "sample", ["1" * 31 + "a", "1" * 31 + "b", "2" * 31 + "a"])
    stage_backup_restore(target, settings, instance_id="i", config_revision=_revision(target), name=name)
    assert cli.main(["--project-root", str(target.root), "recovery", "restore", "--confirm"]) == 0

    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT id FROM speaker_profiles").fetchall() == [("2" * 32,)]
        assert db.execute("SELECT id FROM speaker_profile_samples").fetchall() == [("2" * 31 + "b",)]
        assert db.execute("SELECT speaker_profile_id FROM streamers").fetchone() == (None,)
