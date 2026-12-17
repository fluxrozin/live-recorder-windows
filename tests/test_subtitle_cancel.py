"""利用者の取消（待機中）・中止（処理中）：音声SRT再生成と拡張ASS生成の合成データ試験。実推論はしない。"""

from __future__ import annotations

import re
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows import subtitles
from live_recorder_windows.database import segments, sessions
from live_recorder_windows.gpu_idle import WAIT_MEMORY, GpuSample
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


def test_cancel_closes_the_running_child_processes(tmp_path, monkeypatch):
    """抽出後の推論子は、全体停止ではなく当該試行の中止要求で回収する。"""
    service, engine, _, _, _, _ = _setup(tmp_path, 18354)
    procs: list[subprocess.Popen] = []
    real_popen = subprocess.Popen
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
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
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

