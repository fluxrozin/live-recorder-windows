"""利用者の取消（待機中）・中止（処理中）：音声SRT再生成と拡張ASS生成の合成データ試験。実推論はしない。"""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows import server, subtitles
from live_recorder_windows.database import segments, sessions
from live_recorder_windows.gpu_idle import WAIT_MEMORY, GpuSample
from live_recorder_windows.runtime import _request_stop
from live_recorder_windows.subtitles import USER_ABORTED_REASON, USER_CANCELLED_REASON
from test_extended_ass_multi_segment import _add_segment
from test_extended_ass_stage3 import _install_fake_ready_models, _make_service, _seed_recording

SID, SEG1, SEG2, SEG3 = "a" * 32, "b" * 32, "c" * 32, "d" * 32


def _row(engine, seg_id: str = SEG1):
    with engine.connect() as conn:
        return conn.execute(sa.select(segments).where(segments.c.id == seg_id)).one()


def _setup(tmp_path, port: int):
    service, engine, recording = _make_service(tmp_path, port)
    _, generation = _seed_recording(engine, recording, session_id=SID, segment_id=SEG1)
    service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
    client = TestClient(service.app, base_url=f"http://127.0.0.1:{port}")
    return service, engine, recording, generation, client, {"X-CSRF-Token": service.csrf}


def _fake_media(monkeypatch):
    tools = SimpleNamespace(probe_geometry=lambda *_a: (320, 180, True))
    monkeypatch.setattr(subtitles.MediaTools, "resolve", classmethod(lambda cls, *_a, **_k: tools))


def _publishing_worker(_video, _request):
    return "ok", {
        "standard_events": [{"cue_id": 1, "start_ms": 200, "end_ms": 1200, "text": "テスト発話1",
                             "speaker_role": "target_candidate", "speaker_id": "T01"}],
        "recovered_events": [], "sample_quality_issues": [], "reasr_error": None,
    }, ""


def _publish_once(service, engine, generation: str):
    """公開済み版を1つ作り、(パス, 内容) を返す。"""
    service.subtitles.extended_ass_worker_fn = _publishing_worker
    service.subtitles.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[1])
    assert service.subtitles._run_extended_ass_for_segment(SEG1)["ass_state"] == "completed"
    path = subtitles.Path(_row(engine).ass_path)
    return path, path.read_bytes()


@pytest.mark.parametrize("kind", ["speech", "retry", "ass", "extended_ass"])
@pytest.mark.parametrize("order", ["stop", "accept"])
def test_subtitle_admission_during_shutdown(tmp_path, monkeypatch, kind, order):
    """認可後の同期処理が回収をまたぐ場合と、受付済みで未実行の場合を分ける。"""
    service, engine, recording, generation, client, headers = _setup(tmp_path, 18371)
    service.target.control.mkdir(parents=True, exist_ok=True)
    pipe = service.subtitles
    ids = [SEG1]
    path = f"segments/{SEG1}/ass"
    body = None
    if kind == "extended_ass":
        _add_segment(engine, recording, SEG2, 2)
        ids.append(SEG2)
        body = {"speech_generation": generation, "cue_ids": [1], "all_segments": True}
    elif kind == "speech":
        path = f"segments/{SEG1}/speech"
    elif kind == "retry":
        path = "speech/retry-failed"
        with engine.begin() as conn:
            conn.execute(segments.update().values(speech_state="failed", speech_error=USER_CANCELLED_REASON))
    before = [_row(engine, key) for key in ids]
    originals = {Path(row.speech_path): Path(row.speech_path).read_bytes() for row in before}
    collected = threading.Event()
    closed_before_collection = []
    stop_workers = service._stop_workers
    deleted = pipe._archive_deletion_recorded

    def collect(**kwargs):
        closed_before_collection.append(pipe._stop.is_set())
        stop_workers(**kwargs)
        collected.set()

    def check(session_id):
        result = deleted(session_id)
        if order == "stop" and not collected.is_set():
            _request_stop(service.target, service.instance_id)
            assert collected.wait(5)
        return result

    async def serve(web, sockets):
        transport = httpx.ASGITransport(app=service.app)
        async with httpx.AsyncClient(transport=transport, base_url=str(client.base_url)) as http:
            response = await http.post(f"/api/v1/{path}", headers=headers, json=body)
            if order == "stop":
                assert collected.is_set()
                row = _row(engine)
                assert (response.status_code, row.speech_state, row.ass_state, pipe._queued) == (
                    503, before[0].speech_state, before[0].ass_state, set(),
                )
            else:
                assert response.status_code == 202
                assert pipe._queued == {("speech" if kind == "retry" else kind, key) for key in ids}
                _request_stop(service.target, service.instance_id)

    monkeypatch.setattr(service, "_stop_workers", collect)
    monkeypatch.setattr(pipe, "_archive_deletion_recorded", check)
    monkeypatch.setattr(pipe, "_worker", lambda: pipe._stop.wait(8))
    monkeypatch.setattr(server.uvicorn.Server, "serve", serve)
    monkeypatch.setattr(server, "install_session_stop_handler", lambda _: None)
    monkeypatch.setattr(service.models, "trigger_eager_on_startup", lambda: None)
    try:
        asyncio.run(service.serve(None), loop_factory=server.ServiceSelectorLoop)
        assert closed_before_collection == [True]
        assert collected.is_set() and not service._shutdown_incomplete
        assert not pipe._thread.is_alive()
        assert all(path.read_bytes() == data for path, data in originals.items())
        rows = [_row(engine, key) for key in ids]
        recovered = subtitles.SubtitlePipeline(engine, service.settings, service.models, service.events)
        if order == "stop":
            assert rows == before
            assert recovered.recover_pending() == 0
        elif kind == "extended_ass":
            assert all(row.ass_state == "failed" and row.ass_attempt_kind == "extended" for row in rows)
            assert recovered.recover_pending() == 0
        else:
            assert (rows[0].ass_state if kind == "ass" else rows[0].speech_state) == "pending"
            assert recovered.recover_pending() == 1
            assert recovered._queued == pipe._queued
    finally:
        engine.dispose()


@pytest.mark.parametrize("conflict", [False, True])
def test_retry_first_cancel_before_ass_recovery(tmp_path, conflict):
    service, engine, recording, _, client, headers = _setup(tmp_path, 18382)
    try:
        _add_segment(engine, recording, SEG2, 2, with_speech=False)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == SEG2).values(
                speech_state="pending", ass_state="pending", ass_attempt_kind=None,
            ))
            if conflict:
                conn.execute(segments.update().where(segments.c.id == SEG1).values(
                    speech_state="failed", ass_state="running", ass_attempt_kind="extended",
                ))
        assert client.post(f"/api/v1/segments/{SEG2}/speech/cancel", headers=headers).json()["cancelling"]
        response = client.post("/api/v1/speech/retry-failed", headers=headers)
        assert response.status_code == 202
        result = response.json()
        assert result["queued"] == 1 and result["skipped"] == int(conflict)
        assert service.subtitles._queued == {("speech", SEG2)}
        assert _row(engine, SEG2).speech_error is None
        if conflict:
            assert "拡張ASS" in result["reason"]
            assert _row(engine).speech_state == "failed"
            again = client.post("/api/v1/speech/retry-failed", headers=headers).json()
            assert again["queued"] == 0 and again["skipped"] == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("conflict", ["pending", "running", "migration", "migration_at_write", "extended_at_write"])
def test_ass_admission_conflicts_leave_db_and_queue_unchanged(tmp_path, monkeypatch, conflict):
    service, engine, recording, _, client, headers = _setup(tmp_path, 18386)
    pipe = service.subtitles
    url = f"/api/v1/segments/{SEG2}/ass"
    try:
        _add_segment(engine, recording, SEG2, 2)
        before = _row(engine, SEG2)
        body = {"mode": "standard"}
        if conflict == "pending":
            body = None  # 本文なしの標準生成
        if conflict == "extended_at_write":
            body = {"speech_generation": before.transcript_generation, "cue_ids": [1], "all_segments": True}
        if conflict in ("pending", "running"):
            with engine.begin() as conn:
                conn.execute(segments.update().where(segments.c.id == SEG1).values(
                    ass_state=conflict, ass_attempt_kind="extended",
                ))
        else:
            monkeypatch.setattr(service.migrator, "_running", conflict == "migration")
            if conflict.endswith("_at_write"):
                @sa.event.listens_for(engine, "before_cursor_execute")
                def begin_migration(conn, cursor, statement, parameters, context, executemany):
                    if statement.startswith("UPDATE segments"):
                        service.migrator._running = True

        sibling = _row(engine)
        response = client.post(url, headers=headers, json=body)
        assert response.status_code == 409
        assert _row(engine, SEG2) == before and _row(engine) == sibling
        assert not pipe._queued and pipe._queue.empty()
        if conflict in ("pending", "running"):
            _seed_recording(engine, recording, session_id="e" * 32, segment_id=SEG3)
            assert client.post(f"/api/v1/segments/{SEG3}/ass", headers=headers).status_code == 202
            with engine.begin() as conn:
                conn.execute(segments.update().where(segments.c.id == SEG1).values(ass_state="completed"))
        else:
            assert service.migrator.running
            if conflict.endswith("_at_write"):
                sa.event.remove(engine, "before_cursor_execute", begin_migration)
            service.migrator._running = False
        assert client.post(url, headers=headers, json=body).status_code == 202
        assert _row(engine, SEG2).ass_state == "pending"
        if conflict == "extended_at_write":
            assert pipe._queued == {("extended_ass", SEG1), ("extended_ass", SEG2)}
        else:
            assert ("ass", SEG2) in pipe._queued
    finally:
        engine.dispose()


@pytest.mark.parametrize("role", ["target", "sample", "peer", "standard"])
def test_ass_rechecks_speech_after_environment_release(tmp_path, role):
    service, engine, recording, generation, client, headers = _setup(tmp_path, 18383)
    pipe = service.subtitles
    target = SEG2 if role in ("sample", "peer") else SEG1
    try:
        _add_segment(engine, recording, SEG2, 2)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == target).values(
                speech_state="blocked", speech_error="モデル未取得",
            ))
        body = {"speech_generation": generation, "cue_ids": [1], "all_segments": role == "peer"}
        if role == "sample":
            body = {"speech_generation": generation, "samples": [
                {"segment_id": SEG2, "speech_generation": _row(engine, SEG2).transcript_generation, "cue_id": 1},
            ]}
        if role == "standard":
            body = {}
        released = []

        @sa.event.listens_for(engine, "before_cursor_execute")
        def release_before_write(conn, cursor, statement, parameters, context, executemany):
            if not released and statement.startswith("UPDATE segments"):
                released.append(True)
                assert pipe.release_environment_blocked() == 1

        response = client.post(f"/api/v1/segments/{SEG1}/ass", headers=headers, json=body)
        assert released and _row(engine, target).speech_state == "pending"
        if role == "peer":
            assert response.status_code == 202
            assert [item["segment_id"] for item in response.json()["queued"]] == [SEG1]
            assert [item["segment_id"] for item in response.json()["skipped"]] == [SEG2]
            assert pipe._queued == {("speech", SEG2), ("extended_ass", SEG1)}
        else:
            assert response.status_code == 409
            assert pipe._queued == {("speech", target)}
            assert _row(engine).ass_state == "completed"
        assert _row(engine, target).ass_state == "completed"
    finally:
        engine.dispose()


@pytest.mark.parametrize("stop_at", ["before_enqueue", "next_segment", "after_recovery"])
def test_retry_stops_after_first_accepted_segment(tmp_path, monkeypatch, stop_at):
    service, engine, recording, _, client, headers = _setup(tmp_path, 18372)
    pipe = service.subtitles
    _add_segment(engine, recording, SEG2, 2)
    with engine.begin() as conn:
        conn.execute(segments.update().values(speech_state="failed", speech_error=USER_CANCELLED_REASON))
    deleted = pipe._archive_deletion_recorded
    enqueue = pipe._enqueue

    def stop_before_enqueue(kind, key):
        pipe.request_stop()
        return enqueue(kind, key)

    def recover_first(kind, key):
        # DB確定後、Web側の投入より先に空き時間の回収が同じ区間を見つけた。
        monkeypatch.setattr(pipe, "_enqueue", enqueue)
        pipe._on_queue_idle()
        assert (kind, key) in pipe._queued
        return enqueue(kind, key)

    def check(session_id):
        if pipe._queued:
            pipe.request_stop()
        return deleted(session_id)

    if stop_at == "before_enqueue":
        monkeypatch.setattr(pipe, "_enqueue", stop_before_enqueue)
    else:
        if stop_at == "after_recovery":
            monkeypatch.setattr(pipe, "_enqueue", recover_first)
        monkeypatch.setattr(pipe, "_archive_deletion_recorded", check)
    try:
        response = client.post("/api/v1/speech/retry-failed", headers=headers)
        assert response.status_code == 202
        assert response.json() == {"queued": 1, "skipped": 1, "reason": "停止処理中"}
        rows = [_row(engine, key) for key in (SEG1, SEG2)]
        assert {(row.speech_state, row.speech_error) for row in rows} == {
            ("pending", None), ("failed", USER_CANCELLED_REASON),
        }
        recovered = subtitles.SubtitlePipeline(engine, service.settings, service.models, service.events)
        assert recovered.recover_pending() == 1
        assert pipe._queued == (set() if stop_at == "before_enqueue" else recovered._queued)
    finally:
        engine.dispose()


def test_extended_ass_stop_rolls_back_all_segments(tmp_path, monkeypatch):
    service, engine, recording, generation, client, headers = _setup(tmp_path, 18373)
    pipe = service.subtitles
    _add_segment(engine, recording, SEG2, 2)
    before = [_row(engine, key) for key in (SEG1, SEG2)]
    snapshot = pipe._extended_ass_snapshot

    def interrupt(target, *args):
        if target.id == SEG2:
            pipe.request_stop()
        return snapshot(target, *args)

    monkeypatch.setattr(pipe, "_extended_ass_snapshot", interrupt)
    try:
        response = client.post(f"/api/v1/segments/{SEG1}/ass", headers=headers, json={
            "speech_generation": generation, "cue_ids": [1], "all_segments": True,
        })
        assert pipe._stop.is_set() and response.status_code == 503
        assert not pipe._queued
        assert [_row(engine, key) for key in (SEG1, SEG2)] == before
    finally:
        engine.dispose()


def test_sync_stop_before_ass_submission_restores_srt(tmp_path, monkeypatch):
    service, engine, _, _, client, headers = _setup(tmp_path, 18374)
    pipe = service.subtitles
    try:
        assert pipe.regenerate_comment_srt(SEG1)["srt_state"] == "valid"
        before = _row(engine)
        path = Path(before.srt_path)
        original = path.read_bytes()
        stage = pipe._stage_srt

        def interrupt(*args, **kwargs):
            result = stage(*args, **kwargs)
            pipe.request_stop()
            return result

        monkeypatch.setattr(pipe, "_stage_srt", interrupt)
        response = client.post(f"/api/v1/segments/{SEG1}/comment-sync", headers=headers, json={"sync_offset_ms": 250})
        assert pipe._stop.is_set() and response.status_code == 503
        assert not pipe._queued and _row(engine) == before
        assert path.read_bytes() == original
    finally:
        engine.dispose()


def test_stopped_pipeline_leaves_environment_retry_for_startup(tmp_path):
    service, engine, _, _, _, _ = _setup(tmp_path, 18375)
    try:
        with engine.begin() as conn:
            conn.execute(segments.update().values(speech_state="blocked", speech_error="モデル未取得"))
        before = _row(engine)
        service.subtitles.request_stop()
        assert service.subtitles.release_environment_blocked() == 0
        assert _row(engine) == before and not service.subtitles._queued
        recovered = subtitles.SubtitlePipeline(engine, service.settings, service.models, service.events)
        assert recovered.release_environment_blocked() == 1
        assert recovered._queued == {("speech", SEG1)}
    finally:
        engine.dispose()


@pytest.mark.parametrize("operation", ["release", "gpu_wait", "block"])
def test_speech_wait_update_cannot_undo_cancel(tmp_path, operation):
    service, engine, _, _, client, headers = _setup(tmp_path, 18376)
    pipe = service.subtitles
    url = f"/api/v1/segments/{SEG1}/speech"
    try:
        if operation == "release":
            with engine.begin() as conn:
                conn.execute(segments.update().values(speech_state="blocked", speech_error="モデル未取得"))
        else:
            pipe.request_speech_regen(SEG1)
        cancelled = []

        @sa.event.listens_for(engine, "before_cursor_execute")
        def cancel_during_update(conn, cursor, statement, parameters, context, executemany):
            if cancelled or not statement.startswith("UPDATE segments"):
                return
            cancelled.append(True)
            if operation == "release":
                assert client.post(url, headers=headers).status_code == 202
            assert client.post(f"{url}/cancel", headers=headers).json()["cancelling"]

        if operation == "release":
            assert pipe.release_environment_blocked() == 0
        elif operation == "gpu_wait":
            pipe._note_gpu_wait(SEG1, WAIT_MEMORY)
        else:
            assert not pipe._block_unstarted_speech(SEG1, "モデル未取得")
        row = _row(engine)
        assert cancelled and (row.speech_state, row.speech_error) == ("failed", USER_CANCELLED_REASON)
        assert not pipe._queued
        recovered = subtitles.SubtitlePipeline(engine, service.settings, service.models, service.events)
        assert recovered.release_environment_blocked() == recovered.recover_pending() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("change", ["generation", "extended_ass"])
def test_environment_release_rechecks_target(tmp_path, change):
    service, engine, _, generation, _, _ = _setup(tmp_path, 18380)
    pipe = service.subtitles
    try:
        with engine.begin() as conn:
            conn.execute(segments.update().values(speech_state="blocked", speech_error="モデル未取得"))
        current = []

        @sa.event.listens_for(engine, "before_cursor_execute")
        def change_before_release(conn, cursor, statement, parameters, context, executemany):
            if current or not statement.startswith("UPDATE segments"):
                return
            current.append(True)
            if change == "generation":
                with engine.begin() as other:
                    other.execute(segments.update().values(transcript_generation="123-456"))
            else:
                pipe.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[1])

        assert pipe.release_environment_blocked() == 0
        row = _row(engine)
        assert current and (row.speech_state, row.speech_error) == ("blocked", "モデル未取得")
        assert ("speech", SEG1) not in pipe._queued
    finally:
        engine.dispose()


@pytest.mark.parametrize("kind", ["speech", "ass", "extended_ass"])
def test_stop_while_dequeued_subtitle_waits_for_session(tmp_path, monkeypatch, kind):
    service, engine, _, generation, _, _ = _setup(tmp_path, 18377)
    pipe = service.subtitles
    pipe.models = None
    started = []
    pipe.extended_ass_fn = lambda *_: started.append(kind) or {"state": "completed"}
    pipe.transcribe_fn = lambda *_: ("completed", [], "")
    tools = SimpleNamespace(probe_geometry=lambda *_: started.append(kind) or (320, 180, True))
    monkeypatch.setattr(subtitles.MediaTools, "resolve", lambda *a, **kw: tools)
    waiting = threading.Event()
    lock = pipe._session_lock(SID)

    def session_lock(sid):
        assert sid == SID
        waiting.set()
        return lock

    try:
        if kind == "speech":
            pipe.request_speech_regen(SEG1)
        elif kind == "ass":
            pipe.request_ass_regen(SEG1)
        else:
            pipe.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[1])
        before = _row(engine)
        monkeypatch.setattr(pipe, "_session_lock", session_lock)
        with lock:
            pipe._thread = threading.Thread(target=pipe._worker, daemon=True)
            pipe._thread.start()
            assert waiting.wait(5)
            pipe.request_stop()
        pipe._thread.join(5)
        assert not pipe._thread.is_alive() and not started
        assert _row(engine) == before
        assert pipe.stop(1) == 0
        assert _row(engine).ass_state == ("failed" if kind == "extended_ass" else before.ass_state)
    finally:
        pipe.request_stop()
        if pipe._thread:
            pipe._thread.join(5)
        engine.dispose()


@pytest.mark.parametrize("phase", ["resolve", "geometry", "timestamps"])
def test_stop_reaps_subtitle_probe_and_preserves_speech(tmp_path, monkeypatch, phase):
    service, engine, _, _, _, _ = _setup(tmp_path, 18378)
    pipe = service.subtitles
    pipe.models = SimpleNamespace(is_ready=lambda _: True)
    popen = subprocess.Popen
    children = []
    probing = threading.Event()

    def launch(command, *args, **kwargs):
        if "-version" in command or "-protocols" in command:
            if phase != "resolve":
                return popen(command, *args, **kwargs)
        elif "stream_tags=rotate" in " ".join(command) and phase == "timestamps":
            return popen([sys.executable, "-I", "-c", """print('{"streams":[{"codec_type":"audio"}]}')"""],
                         *args, **kwargs)
        expected = {"resolve": "-version", "geometry": "stream_tags=rotate", "timestamps": "packet=pts_time"}
        assert expected[phase] in " ".join(command)
        child = popen([sys.executable, "-I", "-c", "import time; time.sleep(10)"], *args, **kwargs)
        children.append(child)
        probing.set()
        return child

    try:
        before = _row(engine)
        original = Path(before.speech_path).read_bytes()
        pipe.request_speech_regen(SEG1)
        monkeypatch.setattr(subprocess, "Popen", launch)
        pipe._thread = threading.Thread(target=pipe._worker, daemon=True)
        pipe._thread.start()
        assert probing.wait(5)
        assert pipe.stop(1.5) == 0
        assert len(children) == 1 and children[0].poll() is not None
        row = _row(engine)
        assert row.speech_state == "pending" and row.transcript_generation == before.transcript_generation
        assert Path(row.speech_path).read_bytes() == original
    finally:
        pipe.request_stop()
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(5)
        if pipe._thread:
            pipe._thread.join(5)
        engine.dispose()


@pytest.mark.parametrize("phase", ["ass_probe", "inference"])
def test_session_shutdown_rechecks_owned_ass_probe(tmp_path, monkeypatch, phase):
    """通常停止からセッション終了へ短縮。Jobの確認に失敗した子は同じハンドルで再確認する。"""
    service, engine, _, _, _, _ = _setup(tmp_path, 18379)
    service.target.control.mkdir(parents=True, exist_ok=True)
    pipe = service.subtitles
    if phase == "inference":
        pipe.models = SimpleNamespace(is_ready=lambda _: True, model_path=lambda _: tmp_path)
        tools = SimpleNamespace(probe_geometry=lambda *_a: (320, 180, True), extract_wav=lambda *_a, **_kw: None)
        monkeypatch.setattr(subtitles.MediaTools, "resolve", classmethod(lambda *_a, **_kw: tools))
    popen = subprocess.Popen
    members = subtitles.Job._members
    children = []
    attempts = []
    release = threading.Event()

    def launch(command, *args, **kwargs):
        expected = "speech_worker" if phase == "inference" else "stream_tags=rotate"
        if expected not in " ".join(command):
            return popen(command, *args, **kwargs)
        child = popen([sys.executable, "-I", "-c", "import time; time.sleep(15)"], *args, **kwargs)
        children.append(child)
        return child

    def interrupted(job):
        if children:
            attempts.append(job.handle)
            if len(attempts) == 1:
                raise OSError("probe job query")
            assert release.wait(5)
        return members(job)

    async def serve(web, sockets):
        async with asyncio.timeout(8):
            while not children:
                await asyncio.sleep(0.01)
            _request_stop(service.target, service.instance_id)
            while len(attempts) < 2:
                await asyncio.sleep(0.01)
            initial = service._worker_deadline
            assert pipe._thread.is_alive()
            service._session_stop.set()
            while service._worker_deadline == initial:
                await asyncio.sleep(0.01)
            assert 0 < service._worker_deadline - time.monotonic() <= server.SESSION_STOP_BUDGET_SECONDS
            release.set()

    monkeypatch.setattr(server.uvicorn.Server, "serve", serve)
    monkeypatch.setattr(server, "install_session_stop_handler", lambda _: None)
    monkeypatch.setattr(service.models, "trigger_eager_on_startup", lambda: None)
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(subtitles.Job, "_members", interrupted)
    try:
        if phase == "inference":
            pipe.request_speech_regen(SEG1)
        else:
            pipe.request_ass_regen(SEG1)
        before = _row(engine)
        asyncio.run(service.serve(None), loop_factory=server.ServiceSelectorLoop)
        assert not service._shutdown_incomplete and not pipe._thread.is_alive()
        assert len(children) == 1 and children[0].poll() is not None
        assert len(attempts) >= 2 and len(set(attempts)) == 1
        if phase == "inference":
            row = _row(engine)
            assert row.speech_state == "pending" and row.transcript_generation == before.transcript_generation
            assert row.transcript_json == before.transcript_json
        else:
            assert _row(engine) == before
    finally:
        release.set()
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(5)
        engine.dispose()


def test_pending_speech_is_cancelled_and_stale_queue_item_is_skipped(tmp_path):
    service, engine, _, _, client, headers = _setup(tmp_path, 18351)
    url = f"/api/v1/segments/{SEG1}/speech"
    try:
        before = _row(engine)
        assert client.post(url, headers=headers).status_code == 202
        assert client.post(f"{url}/cancel").status_code == 403
        reply = client.post(f"{url}/cancel", headers=headers)
        assert reply.status_code == 200
        assert reply.json() == {"segment_id": SEG1, "cancelling": True, "state": "failed"}
        row = _row(engine)
        assert (row.speech_state, row.speech_error) == ("failed", USER_CANCELLED_REASON)
        assert (row.transcript_json, row.speech_path, row.ass_state) == (
            before.transcript_json, before.speech_path, "completed",
        )

        # キューに残った項目はワーカーが飛ばし、回収でも再投入しない
        service.subtitles.run_ass_for_segment = lambda _seg: (_ for _ in ()).throw(AssertionError("ASSを作り直さない"))
        service.subtitles._start_speech_or_wait(SEG1)
        assert service.subtitles.run_speech_for_segment(SEG1)["speech_state"] == "cancelled"
        assert _row(engine).speech_state == "failed"
        assert service.subtitles.recover_pending() == 0

        # 終了済みへの取消は何もしない
        again = client.post(f"{url}/cancel", headers=headers).json()
        assert again == {"segment_id": SEG1, "cancelling": False, "state": "failed"}

        # 拒否が解けてやり直せる。前回の取消理由は残さない
        assert client.post(url, headers=headers).status_code == 202
        assert (_row(engine).speech_state, _row(engine).speech_error) == ("pending", None)
        assert ("speech", SEG1) in service.subtitles._queued
    finally:
        engine.dispose()


def test_gpu_waiting_speech_can_be_cancelled(tmp_path):
    service, engine, _, _, client, headers = _setup(tmp_path, 18352)
    try:
        service.settings["subtitles"]["speech"]["speech_device"] = "cuda"
        service.subtitles.models = None
        service.subtitles._cuda_block = None
        service.subtitles._gpu_occupancy = lambda: GpuSample(True, 4, 0, 0, 8000, 10000)
        service.subtitles.request_speech_regen(SEG1)
        service.subtitles._start_speech_or_wait(SEG1)
        assert (_row(engine).speech_state, _row(engine).speech_error) == ("pending", WAIT_MEMORY)
        assert client.post(f"/api/v1/segments/{SEG1}/speech/cancel", headers=headers).json()["cancelling"] is True
        service.subtitles._start_speech_or_wait(SEG1)
        assert (_row(engine).speech_state, _row(engine).speech_error) == ("failed", USER_CANCELLED_REASON)
    finally:
        engine.dispose()


def test_running_speech_is_aborted_without_publishing(tmp_path, monkeypatch):
    service, engine, _, _, _, _ = _setup(tmp_path, 18353)
    try:
        _fake_media(monkeypatch)
        service.subtitles.models = None
        before = _row(engine)
        replies: list[dict] = []

        def transcribe(*_args):
            replies.append(service.subtitles.cancel_speech(SEG1))
            return "completed", [{"start_ms": 0, "end_ms": 500, "text": "新しい結果"}], ""

        ass_calls: list[str] = []
        service.subtitles.transcribe_fn = transcribe
        service.subtitles.run_ass_for_segment = ass_calls.append
        service.subtitles.request_speech_regen(SEG1)
        service.subtitles._start_speech_or_wait(SEG1)

        assert replies == [{"segment_id": SEG1, "cancelling": True, "state": "running"}]
        row = _row(engine)
        assert (row.speech_state, row.speech_error) == ("failed", USER_ABORTED_REASON)
        assert (row.transcript_json, row.transcript_generation, row.ass_state) == (
            before.transcript_json, before.transcript_generation, "completed",
        )
        assert ass_calls == []
        assert service.subtitles._cancel == {}
    finally:
        engine.dispose()


@pytest.mark.parametrize("kind", ["speech", "extended", "overlap", "align", "voice", "runtime"])
def test_worker_reaps_unassigned_process(tmp_path, monkeypatch, kind):
    from live_recorder_windows import models

    service, engine, _, _, _, _ = _setup(tmp_path, 18384)
    pipe = service.subtitles
    pipe.models = SimpleNamespace(is_ready=lambda _: True, model_path=lambda _: tmp_path,
                                  align_python_path=lambda: Path(sys.executable))
    pipe.work_dir = tmp_path
    tools = SimpleNamespace(extract_wav=lambda *_a, **_kw: None)
    wav = tmp_path / "sample.wav"
    popen = subprocess.Popen
    children = []

    def launch(*_a, **kwargs):
        child = popen([sys._base_executable, "-I", "-c", "import time; time.sleep(10)"],
                      creationflags=kwargs["creationflags"])
        children.append(child)
        return child

    def reject(job, proc):
        assert proc.poll() is None
        raise OSError("attach rejected")

    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(subtitles.Job, "attach", reject)
    try:
        with pytest.raises(OSError, match="attach rejected"):
            if kind == "speech":
                pipe._run_worker_subprocess(tools, wav, "large-v3", "ja", "cpu", SEG1)
            elif kind == "extended":
                pipe._run_extended_ass_subprocess(tools, wav, {}, 10)
            elif kind == "overlap":
                pipe._run_overlap_child(wav, {}, SEG1, threading.Event(), 10)
            elif kind == "align":
                pipe._run_align_child(wav, [], SEG1, threading.Event(), 10)
            elif kind == "voice":
                service.voices._run_subprocess({}, tmp_path)
            else:
                models._run_cancellable_subprocess(["fixture"], env={}, cancel_event=None, timeout=10)
        assert len(children) == 1 and children[0].poll() is not None
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(5)
        engine.dispose()


def test_worker_rechecks_speech_job_before_reporting_stop(tmp_path, monkeypatch):
    service, engine, _, _, _, _ = _setup(tmp_path, 18385)
    pipe = service.subtitles
    pipe.models = SimpleNamespace(is_ready=lambda _: True, model_path=lambda _: tmp_path)
    pipe.work_dir = tmp_path
    tools = SimpleNamespace(probe_geometry=lambda *_a: (320, 180, True), extract_wav=lambda *_a, **_kw: None)
    monkeypatch.setattr(subtitles.MediaTools, "resolve", classmethod(lambda *_a, **_kw: tools))
    members = subtitles.Job._members
    popen = subprocess.Popen
    children, attempts = [], []
    started, release = threading.Event(), threading.Event()

    def launch(*_a, **kwargs):
        child = popen([sys._base_executable, "-I", "-c", "import time; time.sleep(10)"],
                      creationflags=kwargs["creationflags"])
        children.append(child)
        started.set()
        return child

    def unavailable(job):
        attempts.append(job.handle)
        if not release.is_set():
            raise OSError("cannot confirm")
        return members(job)

    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(subtitles.Job, "_members", unavailable)
    try:
        before = _row(engine)
        pipe.request_speech_regen(SEG1)
        pipe._thread = threading.Thread(target=pipe._worker, daemon=True)
        pipe._thread.start()
        assert started.wait(5)
        assert pipe.stop(0.6) == 1
        assert len(attempts) >= 2 and _row(engine).speech_state == "running"
        release.set()
        assert pipe.stop(2) == 0 and children[0].poll() is not None
        assert len(set(attempts)) == 1
        row = _row(engine)
        assert row.speech_state == "pending" and row.transcript_json == before.transcript_json
        resumed = subtitles.SubtitlePipeline(engine, service.settings, service.models, service.events)
        assert resumed.recover_pending() == 1
    finally:
        release.set()
        pipe.stop(2)
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(5)
        engine.dispose()


@pytest.mark.parametrize("fault", [None, "terminate", "wait"])
def test_cancel_closes_the_running_child_processes(tmp_path, monkeypatch, fault):
    """抽出後の推論子は、全体停止ではなく当該試行の中止要求で回収する。"""
    service, engine, _, _, _, _ = _setup(tmp_path, 18354)
    procs: list[subprocess.Popen] = []
    real_popen = subprocess.Popen
    attach = subtitles.Job.attach
    retried = []

    def fail_once(job, proc):
        attach(job, proc)
        name = "TerminateJobObject" if fault == "terminate" else "WaitForSingleObject"
        original = getattr(job.api, name)
        attempts = []
        retried.append(attempts)

        def first_failure(handle, *args):
            attempts.append(handle)
            if len(attempts) == 1:
                return 0 if fault == "terminate" else 258
            return original(handle, *args)

        monkeypatch.setattr(job.api, name, first_failure)

    if fault:
        monkeypatch.setattr(subtitles.Job, "attach", fail_once)
    try:
        service.subtitles.models = SimpleNamespace(is_ready=lambda _n: True, model_path=lambda _n: tmp_path / "model")
        service.subtitles.work_dir = tmp_path
        cancel = threading.Event()

        def popen(_command, *_args, **kwargs):
            proc = real_popen([sys.executable, "-c", "import time; time.sleep(60)"],
                              creationflags=kwargs.get("creationflags", 0))
            procs.append(proc)
            threading.Timer(0.3, cancel.set).start()
            return proc

        tools = SimpleNamespace(extract_wav=lambda *_a, **_k: None)
        monkeypatch.setattr(subtitles.subprocess, "Popen", popen)
        speech = service.subtitles._run_worker_subprocess(
            tools, tmp_path / "v.mp4", "large-v3", "ja", "cpu", SEG1, cancel=cancel,
        )
        assert speech[0] == "interrupted" and procs[-1].wait(5) is not None
        cancel.clear()
        status, payload, _ = service.subtitles._run_extended_ass_subprocess(
            tools, tmp_path / "v.mp4", {}, 60.0, cancel=cancel,
        )
        assert (status, payload) == ("interrupted", None) and procs[-1].wait(5) is not None
        assert len(procs) == 2 and not service.subtitles._stop.is_set()
        if fault:
            assert len(retried) == 2 and all(len(calls) >= 2 and calls[0] == calls[1] for calls in retried)
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
        engine.dispose()


def test_shutdown_at_extended_ass_geometry_preserves_publication(tmp_path, monkeypatch):
    service, engine, _, generation, _, _ = _setup(tmp_path, 18381)
    pipe = service.subtitles
    try:
        _install_fake_ready_models(service.models)
        published, content = _publish_once(service, engine, generation)
        before = _row(engine)

        def interrupt(tools, *_):
            pipe.request_stop()
            assert tools.stop.is_set()
            raise subtitles.MediaInterrupted("停止要求")

        monkeypatch.setattr(subtitles.MediaTools, "probe_geometry", interrupt)
        pipe.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[1])
        assert pipe._run_extended_ass_for_segment(SEG1)["ass_state"] == "failed"
        row = _row(engine)
        assert pipe._stop.is_set() and row.ass_error == "停止要求"
        assert (row.ass_file_id, row.ass_published_snapshot_json) == (before.ass_file_id, before.ass_published_snapshot_json)
        assert published.read_bytes() == content
    finally:
        engine.dispose()


def test_pending_extended_ass_of_every_segment_is_cancelled_and_published_version_kept(tmp_path):
    service, engine, recording, generation, client, headers = _setup(tmp_path, 18355)
    url = f"/api/v1/segments/{SEG1}/ass"
    try:
        _add_segment(engine, recording, SEG2, 2)
        _install_fake_ready_models(service.models)
        published, content = _publish_once(service, engine, generation)
        service.subtitles.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[1], all_segments=True)
        service.subtitles._deferred_extended_ass[SEG2] = 0.0
        body = {"generation": subtitles.extended_ass_generation(_row(engine))}
        assert client.request("DELETE", url, headers=headers, json=body).status_code == 409
        assert client.post(f"/api/v1/segments/{SEG1}/speech", headers=headers).status_code == 409
        assert client.post(f"{url}/cancel").status_code == 403

        reply = client.post(f"{url}/cancel", headers=headers)
        assert reply.json() == {"segment_id": SEG1, "cancelling": True, "state": "failed"}
        for seg_id in (SEG1, SEG2):
            row = _row(engine, seg_id)
            assert (row.ass_state, row.ass_error) == ("failed", USER_CANCELLED_REASON)
        assert service.subtitles._deferred_extended_ass == {}
        assert not any(kind == "extended_ass" for kind, _ in service.subtitles._queued)
        row = _row(engine)
        assert (row.ass_path, row.ass_kind, row.ass_partial) == (
            str(published), "extended", False,
        )
        assert published.read_bytes() == content

        service.subtitles.extended_ass_worker_fn = lambda *_a: (_ for _ in ()).throw(AssertionError("実行しない"))
        for seg_id in (SEG1, SEG2):
            assert service.subtitles._run_extended_ass_for_segment(seg_id)["ass_state"] == "failed"
        assert client.post(f"{url}/cancel", headers=headers).json()["cancelling"] is False
        # 拒否が解ける
        service.subtitles.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[1])
        assert _row(engine).ass_state == "pending"
    finally:
        engine.dispose()


@pytest.mark.parametrize("status", ["blocked", "failed"])
@pytest.mark.parametrize("cancel_first", [True, False])
def test_extended_ass_cancel_at_failed_result(tmp_path, monkeypatch, status, cancel_first):
    service, engine, _, generation, client, headers = _setup(tmp_path, 18389)
    pipe = service.subtitles
    ready, release = threading.Event(), threading.Event()
    mark = pipe._mark_extended_ass

    def worker(*_):
        if cancel_first:
            ready.set()
            assert release.wait(5)
        return status, None, "推論子の終了理由"

    def before_write(*args, **kwargs):
        if not cancel_first:
            ready.set()
            assert release.wait(5)
        return mark(*args, **kwargs)

    try:
        _install_fake_ready_models(service.models)
        published, content = _publish_once(service, engine, generation)
        before = _row(engine)
        pipe.extended_ass_worker_fn = worker
        monkeypatch.setattr(pipe, "_mark_extended_ass", before_write)
        pipe.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[2])
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(pipe._run_extended_ass_for_segment, SEG1)
            try:
                assert ready.wait(5)
                # DB更新直前に排他中なら確定を進める。排他外なら中止を先に受理できる。
                lock = pipe._session_lock(SID)
                if lock.acquire(blocking=False):
                    lock.release()
                else:
                    release.set()
                reply = client.post(f"/api/v1/segments/{SEG1}/ass/cancel", headers=headers).json()
            finally:
                release.set()
        row = _row(engine)
        expected = ("failed", USER_ABORTED_REASON) if cancel_first else (status, "推論子の終了理由")
        assert (row.ass_state, row.ass_error) == expected
        assert reply["cancelling"] is cancel_first
        assert reply["state"] == ("running" if cancel_first else status)
        assert result.result()["ass_state"] == row.ass_state
        assert row.ass_published_snapshot_json == before.ass_published_snapshot_json
        assert published.read_bytes() == content and not pipe._cancel
    finally:
        engine.dispose()


def test_extended_ass_shutdown_recovery_keeps_accepted_cancel(tmp_path):
    service, engine, _, generation, client, headers = _setup(tmp_path, 18392)
    pipe = service.subtitles
    running, release = threading.Event(), threading.Event()

    def worker(*_):
        running.set()
        assert release.wait(5)
        return "blocked", None, "推論子の終了理由"

    try:
        _install_fake_ready_models(service.models)
        published, content = _publish_once(service, engine, generation)
        pipe.extended_ass_worker_fn = worker
        pipe.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[2])
        pipe._thread = threading.Thread(target=pipe._worker, daemon=True)
        pipe._thread.start()
        assert running.wait(5)
        reply = client.post(f"/api/v1/segments/{SEG1}/ass/cancel", headers=headers)
        assert reply.json() == {"segment_id": SEG1, "cancelling": True, "state": "running"}
        assert pipe.stop(0) == 1
        row = _row(engine)
        assert (row.ass_state, row.ass_error) == ("failed", USER_ABORTED_REASON)
        release.set()
        assert pipe.stop(3) == 0
        assert _row(engine) == row and published.read_bytes() == content
    finally:
        release.set()
        pipe.stop(3)
        engine.dispose()


def test_extended_ass_junction_after_acceptance(tmp_path):
    import _winapi

    service, engine, recording, generation, client, headers = _setup(tmp_path, 18390)
    pipe = service.subtitles
    try:
        _install_fake_ready_models(service.models)
        published, content = _publish_once(service, engine, generation)
        _add_segment(engine, recording, SEG2, 2)
        before = _row(engine)
        calls = []
        pipe.extended_ass_worker_fn = lambda *args: calls.append(True) or _publishing_worker(*args)
        url = f"/api/v1/segments/{SEG1}/ass"
        body = {"speech_generation": generation, "cue_ids": [2], "all_segments": True}
        assert len(client.post(url, headers=headers, json=body).json()["queued"]) == 2
        # 同じ媒体を指していても、受付後に親がジャンクションになれば所有確認不能。
        folder = published.parent
        real = folder.rename(folder.with_name("original"))
        try:
            _winapi.CreateJunction(str(real), str(folder))
        except PermissionError:
            real.rename(folder)
            pytest.skip("ジャンクションの作成が許可されていない環境")
        try:
            pipe._queue.put((99, 0, "__stop__", ""))
            pipe._worker()
        finally:
            folder.rmdir()
            real.rename(folder)
        for seg_id in (SEG1, SEG2):
            row = _row(engine, seg_id)
            assert row.ass_state == "failed" and row.ass_error and str(folder) not in row.ass_error
        assert not calls and not pipe._queued
        assert _row(engine).ass_published_snapshot_json == before.ass_published_snapshot_json
        assert published.read_bytes() == content
        assert client.post(url, headers=headers, json=body).status_code == 202
    finally:
        engine.dispose()


@pytest.mark.parametrize("phase", ["probe", "cuda", "gpu_wait", "path"])
def test_cancelled_preflight_cannot_change_replacement_attempt(tmp_path, monkeypatch, phase):
    service, engine, _, generation, client, headers = _setup(tmp_path, 18387)
    pipe = service.subtitles
    url = f"/api/v1/segments/{SEG1}/ass"
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    executed = []
    try:
        _install_fake_ready_models(service.models)
        published, content = _publish_once(service, engine, generation)
        pipe._queue.get_nowait()
        pipe._queued.clear()
        before = _row(engine)

        def preflight(*args, **kwargs):
            entered.set()
            assert release.wait(5)
            if phase in ("probe", "path"):
                raise ValueError("old probe failed")
            return "absent" if phase == "cuda" else WAIT_MEMORY

        if phase == "path":
            check = subtitles.checked_local_path

            def paused_check(path):
                if threading.current_thread() is pipe._thread and path == Path(before.path):
                    return preflight()
                return check(path)

            monkeypatch.setattr(subtitles, "checked_local_path", paused_check)
        elif phase == "probe":
            monkeypatch.setattr(subtitles.MediaTools, "resolve", preflight)
        else:
            service.settings["subtitles"]["speech"]["speech_device"] = "cuda"
            pipe._cuda_block = preflight if phase == "cuda" else lambda: None
            monkeypatch.setattr(pipe, "_cuda_wait_reason", preflight)

        run = pipe._run_extended_ass_for_segment

        def run_and_notify(seg_id):
            result = run(seg_id)
            if release.is_set() and pipe._queue.empty():
                finished.set()
            return result

        monkeypatch.setattr(pipe, "_run_extended_ass_for_segment", run_and_notify)
        first = pipe.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[1])
        pipe._thread = threading.Thread(target=pipe._worker, daemon=True)
        pipe._thread.start()
        assert entered.wait(5)
        assert client.post(f"{url}/cancel", headers=headers).json()["cancelling"]
        assert _row(engine).ass_error == USER_CANCELLED_REASON
        second = client.post(url, headers=headers, json={"speech_generation": generation, "cue_ids": [2]})
        assert second.status_code == 202 and second.json()["attempt_id"] != first["attempt_id"]

        def replacement(seg_id, attempt_id, snapshot, overwrite):
            executed.append((attempt_id, snapshot["cue_ids"]))
            return {"state": "completed"}

        pipe.extended_ass_fn = replacement
        release.set()
        assert finished.wait(5)
        row = _row(engine)
        assert executed == [(second.json()["attempt_id"], [2])]
        assert row.ass_state == "completed" and row.ass_error is None
        assert not pipe._deferred_extended_ass
        assert row.ass_published_snapshot_json == before.ass_published_snapshot_json
        assert published.read_bytes() == content
    finally:
        release.set()
        pipe.stop(3)
        engine.dispose()


@pytest.mark.parametrize("phase", ["work_dir", "running"])
def test_extended_ass_exception_respects_attempt_phase(tmp_path, monkeypatch, phase):
    service, engine, _, generation, client, headers = _setup(tmp_path, 18391)
    pipe = service.subtitles
    try:
        _install_fake_ready_models(service.models)
        published, content = _publish_once(service, engine, generation)
        pipe.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[2])
        if phase == "work_dir":
            pipe.work_dir = tmp_path / "not-a-directory"
            pipe.work_dir.write_bytes(b"keep")
        else:
            def interrupted_manifest(name):
                if _row(engine).ass_state == "running":
                    reply = client.post(f"/api/v1/segments/{SEG1}/ass/cancel", headers=headers)
                    assert reply.json()["cancelling"]
                    raise OSError("manifest unavailable")
                return read_manifest(name)

            read_manifest = pipe.models.read_manifest
            monkeypatch.setattr(pipe.models, "read_manifest", interrupted_manifest)
        pipe._queue.put((99, 0, "__stop__", ""))
        pipe._worker()
        row = _row(engine)
        assert row.ass_state == "failed" and row.ass_error
        if phase == "running":
            assert row.ass_error == USER_ABORTED_REASON
        else:
            assert pipe.work_dir.read_bytes() == b"keep"
        assert published.read_bytes() == content and not pipe._cancel
    finally:
        engine.dispose()


def test_extended_ass_retry_after_result_before_worker_cleanup(tmp_path, monkeypatch):
    service, engine, _, generation, _, _ = _setup(tmp_path, 18388)
    pipe = service.subtitles
    attempt = pipe._extended_ass_attempt
    published, release = threading.Event(), threading.Event()
    executed = []

    def finish(*args, **kwargs):
        result = attempt(*args, **kwargs)
        published.set()
        assert release.wait(5)
        return result

    def worker(seg_id, attempt_id, snapshot, overwrite):
        executed.append(attempt_id)
        return {"state": "failed"}

    monkeypatch.setattr(pipe, "_extended_ass_attempt", finish)
    pipe.extended_ass_fn = worker
    try:
        first = pipe.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[1])
        pipe._thread = threading.Thread(target=pipe._worker, daemon=True)
        pipe._thread.start()
        assert published.wait(5)
        second = pipe.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[2])
        assert not pipe._queue.empty()
        published.clear()
        release.set()
        assert published.wait(5)
        assert executed == [first["attempt_id"], second["attempt_id"]]
    finally:
        release.set()
        pipe.stop(3)
        engine.dispose()


def test_running_extended_ass_is_aborted_before_publishing(tmp_path):
    service, engine, recording, generation, _, _ = _setup(tmp_path, 18356)
    try:
        _add_segment(engine, recording, SEG2, 2)
        _install_fake_ready_models(service.models)
        published, content = _publish_once(service, engine, generation)

        def worker(video, request):
            # 完了済みの区間を指定しても、同じ録画の待機中・生成中をまとめて止める
            assert service.subtitles.cancel_extended_ass(SEG2)["cancelling"] is True
            return _publishing_worker(video, request)

        service.subtitles.extended_ass_worker_fn = worker
        service.subtitles.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[2], all_segments=True)
        result = service.subtitles._run_extended_ass_for_segment(SEG1)

        assert result["ass_state"] == "failed"
        row = _row(engine)
        assert (row.ass_state, row.ass_error) == ("failed", USER_ABORTED_REASON)
        assert row.ass_path == str(published) and published.read_bytes() == content
        assert _row(engine, SEG2).ass_error == USER_CANCELLED_REASON
        assert service.subtitles._cancel == {} and not service.subtitles._stop.is_set()
    finally:
        engine.dispose()


def test_injected_extended_ass_runner_and_orphan_running_state(tmp_path):
    service, engine, _, generation, _, _ = _setup(tmp_path, 18357)
    try:
        service.subtitles.extended_ass_fn = lambda seg_id, *_a: (
            service.subtitles.cancel_extended_ass(seg_id) and {"state": "completed"}
        )
        service.subtitles.request_extended_ass(SEG1, speech_generation_id=generation, cue_ids=[1])
        service.subtitles._run_extended_ass_for_segment(SEG1)
        assert (_row(engine).ass_state, _row(engine).ass_error) == ("failed", USER_ABORTED_REASON)

        # 実行中の試行が無い running はその場で確定する
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == SEG1).values(
                ass_state="running", ass_attempt_kind="extended", speech_state="running",
            ))
        assert service.subtitles.cancel_extended_ass(SEG1)["state"] == "failed"
        assert service.subtitles.cancel_speech(SEG1)["state"] == "failed"
    finally:
        engine.dispose()


def test_cancel_api_rejections(tmp_path):
    service, engine, _, _, client, headers = _setup(tmp_path, 18358)
    try:
        for kind in ("speech", "ass"):
            missing = client.post(f"/api/v1/segments/{'z' * 32}/{kind}/cancel", headers=headers)
            assert missing.status_code == 404
        with engine.begin() as conn:
            conn.execute(sessions.update().values(ended_at=None))
        assert client.post(f"/api/v1/segments/{SEG1}/speech/cancel", headers=headers).status_code == 409
    finally:
        engine.dispose()


def test_pages_swap_the_start_button_for_cancel_while_active(tmp_path):
    service, engine, recording, _, client, _ = _setup(tmp_path, 18359)

    def button(html: str, attribute: str) -> list[str]:
        return re.findall(rf"<button\b[^>]*\b{attribute}\b[^>]*>", html)

    def pages():
        return (
            client.get(f"/recordings/{SID}").text,
            client.get(f"/recordings/{SID}/timeline?seg={SEG1}&mode=finish&step=ext").text,
        )

    try:
        _add_segment(engine, recording, SEG2, 2)
        detail, timeline = pages()
        assert len(button(detail, "data-regen-speech")) == 2
        assert not button(detail, "data-cancel-speech") and not button(detail, "data-cancel-extended-ass")
        # 拡張ASSの手順：生成と中止は同じ位置。中止は初めは隠し、録画内の生成中の印（状態の部分更新）で入れ替える
        assert len(button(timeline, "data-generate-extended-ass")) == 2
        assert " hidden" in button(timeline, "data-cancel-extended-ass")[0]
        assert 'data-ext-session-active="0"' in timeline

        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == SEG1).values(speech_state="pending"))
            conn.execute(segments.update().where(segments.c.id == SEG2).values(ass_state="running", ass_attempt_kind="extended"))
        detail, timeline = pages()
        # 区間と成果物の表：区間ごとに再生成か中止のどちらか一方
        assert [SEG2 in item for item in button(detail, "data-regen-speech")] == [True]
        assert [SEG1 in item for item in button(detail, "data-cancel-speech")] == [True]
        assert [SEG2 in item for item in button(detail, "data-cancel-extended-ass")] == [True]
        # 別の区間が生成中でも、生成の位置は中止になる（印は録画全体で1つ）
        assert 'data-ext-session-active="1"' in timeline
        status = client.get(f"/partials/timeline/{SID}?seg={SEG1}&mode=finish&step=ext&part=status").text
        assert 'data-ext-session-active="1"' in status
        js = (Path(__file__).parents[1] / "src/live_recorder_windows/webui/static/app/js/pages/timeline.js").read_text(encoding="utf-8")
        assert 'sessionActive: d.extSessionActive === "1"' in js
        assert "b.hidden = m.sessionActive;" in js and "cancel.hidden = !m.sessionActive;" in js
    finally:
        engine.dispose()


def test_failed_speech_regen_preserves_committed_model_metadata(tmp_path):
    """再生成が失敗しても、保持された前回正常版の model/language/device を新設定で上書きしない（SYS-01）。"""
    service, engine, _, _, _, _ = _setup(tmp_path, 18360)
    try:
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == SEG1).values(
                speech_state="pending",
                speech_model="large-v3",
                speech_language="ja",
                speech_device="cuda",
            ))
        service.settings["subtitles"]["speech"]["speech_model"] = "large-v3"
        service.settings["subtitles"]["speech"]["speech_language"] = "en"
        service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
        service.subtitles.transcribe_fn = lambda *_a: ("failed", [], "合成失敗")

        result = service.subtitles.run_speech_for_segment(SEG1)
        assert result["speech_state"] == "failed"
        row = _row(engine)
        assert (row.speech_model, row.speech_language, row.speech_device) == ("large-v3", "ja", "cuda")
    finally:
        engine.dispose()

