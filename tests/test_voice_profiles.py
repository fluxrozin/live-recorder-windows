"""配信者プロファイルの候補提示と自動選択。推論と音声切り出しは差し替え、実音声・実モデルは使わない。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import wave
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows import cli, voice_profiles
from live_recorder_windows.database import (
    SCHEMA_REVISION,
    open_database,
    segments,
    speaker_profile_samples,
    speaker_profiles,
    streamers,
)
from live_recorder_windows.extended_ass_audio import evaluate_sample_quality
from live_recorder_windows.extended_ass_worker import run_worker_pipeline
from live_recorder_windows.files import session_work_lock
from live_recorder_windows.maintenance import (
    create_backup,
    list_deleted_voice,
    purge_deleted_voice,
    record_deleted_voice,
    stage_backup_restore,
)
from live_recorder_windows.profile_worker import (
    _order_candidates,
    decode_vector,
    encode_vector,
    run_overlap,
    run_overlap_timeline,
    run_rank,
    select_references,
)
from live_recorder_windows.subtitles import extended_ass_generation
from live_recorder_windows.voice_profiles import MIN_SAMPLES, OVERLAP_LIMIT, VoiceError
from test_db_backup import _revision, _root
from test_extended_ass_stage2 import _make_service, _restore_attrs, _seed_segment
from test_review_b_fixes import _serve
from test_subtitle_cancel import _fake_media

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
        self.warnings: dict = {}

    def __call__(self, request: dict):
        self.requests.append(request)
        if request["op"] == "rank":
            return "ok", {"cue_ids": self.ranking, **self.warnings}, ""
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
    yield from _voice_env(tmp_path, monkeypatch, 18261)


@pytest.fixture
def browser_env(tmp_path, monkeypatch, browser_port):
    yield from _voice_env(tmp_path, monkeypatch, browser_port)


def _voice_env(tmp_path, monkeypatch, port):
    service, engine, recording = _make_service(tmp_path, port)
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


def _segment_row(engine):
    with engine.connect() as connection:
        return connection.execute(sa.select(segments).where(segments.c.id == SEGMENT)).one()


def _start_automatic(env, monkeypatch, *, count=10, gap=65_000):
    service, engine, streamer, generation, _ = env
    profile = service.voices.create(None, streamer)
    service.voices.register(SEGMENT, generation, list(range(1, count + 1)), profile)
    service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
    _fake_media(monkeypatch)
    with engine.begin() as connection:
        connection.execute(segments.update().where(segments.c.id == SEGMENT).values(
            speech_state="pending", duration_ms=340_000,
        ))
    cues = [{"start_ms": i * gap + 1000, "end_ms": i * gap + 5000, "text": f"発話{i}"} for i in range(5)]
    pipe = service.subtitles
    pipe.transcribe_fn = lambda *_: ("completed", cues, "")

    def worker(video, request):
        output = run_worker_pipeline(
            video, request,
            pyannote_fn=lambda *_: (np.ones(3400), np.zeros(3400), 100, []),
            embed_fn=lambda _wav, _model, spans: {i: _vector(1) for i, *_ in spans},
            reasr_fn=lambda *a, **kw: [],
        )
        return "ok", output, ""

    pipe.extended_ass_worker_fn = worker
    pipe._start_speech_or_wait(SEGMENT)
    return _segment_row(engine)


def test_shutdown_during_automatic_ass_admission_keeps_standard(env, monkeypatch):
    pipe = env[0].subtitles
    snapshot = pipe._extended_ass_snapshot

    def interrupt(*args):
        pipe.request_stop()
        return snapshot(*args)

    monkeypatch.setattr(pipe, "_extended_ass_snapshot", interrupt)
    row = _start_automatic(env, monkeypatch)
    assert pipe._stop.is_set() and not pipe._queued
    assert (row.ass_state, row.ass_attempt_kind, row.ass_kind) == ("completed", "standard", "standard")
    assert Path(row.ass_path).is_file()


def test_default_automatic_publish_and_manual_redo(env, monkeypatch):
    service, engine, *_ = env
    row = _start_automatic(env, monkeypatch)
    assert (row.ass_kind, row.ass_state) == ("standard", "pending"), (row.speech_error, row.ass_error)
    pipe = service.subtitles
    assert pipe._run_extended_ass_for_segment(SEGMENT)["ass_state"] == "completed"
    row = _segment_row(engine)
    published = json.loads(row.ass_published_snapshot_json)
    assert published["selection_mode"] == "auto" and sorted(published["cue_ids"]) == [1, 2, 3, 4, 5]
    info = published["auto_selection"]
    assert 50 <= info["score"] == info["profile"] < info["pair"] == 100
    assert "centroid" not in row.ass_published_snapshot_json + row.ass_attempt_snapshot_json
    ass = Path(row.ass_path).read_text(encoding="utf-8-sig")
    assert "自動生成の拡張ASS" in ass and f"selection_confidence={info['score']:.1f}" in ass
    client = TestClient(service.app, base_url="http://127.0.0.1:18261")
    url = f"/recordings/{'a' * 32}/timeline?seg={SEGMENT}&mode=finish&step=ext"
    detail = client.get(f"/recordings/{'a' * 32}").text
    assert "拡張・自動生成" in detail and f"{info['score']:.1f} / 100" in detail
    html = client.get(url).text
    # 拡張ASSの手順の先頭に公開版の作り方と信頼度（Z3、2026-12-17）
    assert "自動・完全版" in html and f"{info['score']:.1f} / 100" in html
    status = f"/partials/timeline/{'a' * 32}?seg={SEGMENT}&mode=finish&step=ext&part=status"
    overview = client.get(status).text
    assert "data-request-auto-ass" not in overview and "発話同士の一致" not in overview
    assert 'data-restore-auto="1"' in overview
    assert [item["cue_id"] for item in _restore_attrs(overview)[0]] == [1, 2, 3, 4, 5]
    panel = client.get(status.replace("part=status", "part=ext")).text
    assert "data-request-auto-ass" in panel and "発話同士の一致 " in panel and "本人である確率ではありません" in panel
    # 内訳2つと「本人である確率ではない」旨は、ポインターを合わせなくても「信頼度の内訳」で読める
    more = panel.split('<details class="fold" data-view-id="ext-score">')[1].split("</details>")[0]
    assert '<summary aria-label="自動選択の信頼度の内訳">信頼度の内訳</summary>' in more
    assert f"<dt>登録音声との一致</dt><dd class=\"num\">{info['profile']:.1f}</dd>" in more
    assert f"<dt>発話同士の一致</dt><dd class=\"num\">{info['pair']:.1f}</dd>" in more and "本人である確率ではありません。</p>" in more
    pipe.request_extended_ass(SEGMENT, speech_generation_id=published["speech_generation"], cue_ids=[2, 3, 4])
    assert pipe._run_extended_ass_for_segment(SEGMENT)["ass_state"] == "completed"
    row = _segment_row(engine)
    manual = json.loads(row.ass_published_snapshot_json)
    assert manual["selection_mode"] == "manual" and "auto_selection" not in manual
    assert "selection_mode=manual" in Path(row.ass_path).read_text(encoding="utf-8-sig")
    assert "data-auto-ass" not in client.get(url).text
    assert 'data-restore-auto="0"' in client.get(status).text
    pipe._queue_auto_extended_ass(SEGMENT, published["speech_generation"])
    assert _segment_row(engine).ass_state == "completed" and _sample_count(engine) == 10


def test_auto_samples_follow_publication_and_transcript_generation(env, monkeypatch):
    service, engine, *_ = env
    _start_automatic(env, monkeypatch)
    pipe = service.subtitles
    assert pipe._run_extended_ass_for_segment(SEGMENT)["ass_state"] == "completed"
    published = json.loads(_segment_row(engine).ass_published_snapshot_json)
    # 未公開の試行の選択は引き継がない。
    failed = {**published, "samples": [], "cue_ids": [1]}
    with engine.begin() as conn:
        conn.execute(segments.update().where(segments.c.id == SEGMENT).values(
            ass_state="failed", ass_attempt_snapshot_json=json.dumps(failed),
        ))
    client = TestClient(service.app, base_url="http://127.0.0.1:18261")
    status = f"/partials/timeline/{'a' * 32}?seg={SEGMENT}&mode=finish&step=ext&part=status"
    assert [row["cue_id"] for row in _restore_attrs(client.get(status).text)[0]] == [1, 2, 3, 4, 5]
    with engine.begin() as conn:
        conn.execute(segments.update().where(segments.c.id == SEGMENT).values(transcript_generation="9-9"))
    assert _restore_attrs(client.get(status).text) == ([], "1")


def test_auto_sample_panel_editing(browser_env, browser_port, monkeypatch):
    from playwright.sync_api import Error, expect, sync_playwright

    service, *_ = browser_env
    _start_automatic(browser_env, monkeypatch)
    assert service.subtitles._run_extended_ass_for_segment(SEGMENT)["ass_state"] == "completed"
    server, thread = _serve(service)
    try:
        with sync_playwright() as p:
            for channel in ("chrome", "msedge", None):
                try:
                    browser = p.chromium.launch(channel=channel)
                    break
                except Error:
                    continue
            else:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            url = f"http://127.0.0.1:{browser_port}/recordings/{'a' * 32}/timeline?seg={SEGMENT}"
            ext_url = url + "&mode=finish&step=ext"
            # 読むには作業パネルを置かず、「仕上げる」から拡張ASSの手順へ進む（Z3、2026-12-17）
            page.goto(url)
            expect(page.locator("[data-request-auto-ass]")).to_have_count(0)
            page.get_by_role("link", name="仕上げる").press("Enter")
            page.wait_for_url("**mode=finish**")
            page.goto(ext_url)
            panel = page.locator("#work")
            auto_tags = panel.locator('[data-sample-list="ass"] .tag', has_text=re.compile("^自動$"))
            expect(panel.locator("[data-request-auto-ass]")).to_be_visible()
            # 自動選択した発話には「自動」、手で選んだ発話には「手動」の印
            expect(auto_tags).to_have_count(5)
            # 上書きの確認は既定でキャンセルにフォーカスする
            panel.locator("[data-request-auto-ass]").click()
            expect(page.locator("#confirm-dialog [data-initial-focus]")).to_be_focused()
            page.keyboard.press("Escape")
            rows = page.locator("ol.rows input[data-sample-toggle]:checked")
            expect(rows).to_have_count(5)
            page.goto(url + "&mode=finish&step=voice")
            expect(rows).to_have_count(0)
            page.goto(ext_url)
            rows.first.uncheck()
            page.reload()
            expect(rows).to_have_count(4)
            expect(panel.locator("[data-auto-draft]")).to_be_visible()
            # 編集中の選択があるときは、自動選択に戻す前に確認する（キャンセルなら変えない）
            panel.locator("[data-reset-auto]").click()
            page.keyboard.press("Escape")
            expect(rows).to_have_count(4)
            panel.locator("[data-sample-clear]").click()
            page.reload()
            expect(rows).to_have_count(0)
            panel.locator("[data-reset-auto]").click()
            expect(rows).to_have_count(5)
            panel.locator('[data-sample-list="ass"] [data-sample-remove="1"]').click()
            with page.expect_response(f"**/api/v1/segments/{SEGMENT}/ass") as response:
                panel.get_by_role("button", name="選んだサンプルで作り直す").click()
            assert response.value.status == 202
            assert [item["cue_id"] for item in response.value.request.post_data_json["samples"]] == [2, 3, 4, 5]
            assert service.subtitles._run_extended_ass_for_segment(SEGMENT)["ass_state"] == "completed"
            # 直接実行では常駐ワーカーの finally を通らないため、同じ完了通知を送る。
            service.events.notify("speech", "history", "dashboard", "system")
            expect(panel.locator("[data-auto-ass]")).to_have_count(0)
            expect(auto_tags).to_have_count(0)
            expect(rows).to_have_count(4)
            assert not errors
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _auto_request(service, row):
    voice = service.voices.segment_state(SEGMENT)
    return {
        "mode": "extended", "speech_generation": row.transcript_generation,
        "auto_select": {
            "profile_id": voice["profile_id"], "profile_version": voice["profile_version"],
            "overwrite_generation": extended_ass_generation(row),
        },
    }


def test_request_automatic_for_existing_recording(env, monkeypatch):
    service, engine, *_ = env
    row = _start_automatic(env, monkeypatch, count=9)
    pipe = service.subtitles
    client = TestClient(service.app, base_url="http://127.0.0.1:18261")
    url = f"/api/v1/segments/{SEGMENT}/ass"
    detail = f"/recordings/{'a' * 32}"
    timeline = f"{detail}/timeline?seg={SEGMENT}&mode=finish&step=ext"  # 自動で作るは拡張ASSの手順（Z3）
    headers = {"X-CSRF-Token": service.csrf}

    def post(body):
        return client.post(url, headers=headers, json=body).status_code

    old = _auto_request(service, row)
    assert post(old) == 409
    assert "data-request-auto-ass" not in client.get(timeline).text
    service.voices.register(SEGMENT, row.transcript_generation, [1], old["auto_select"]["profile_id"])
    assert post(old) == 409
    body = _auto_request(service, row)
    auto = body["auto_select"]
    assert auto["overwrite_generation"] is None
    for page in (detail, timeline):
        assert 'data-request-auto-ass="' + SEGMENT + '"' in client.get(page).text
    assert client.post(url, json=body).status_code == 403
    for extra in ({"cue_ids": [2]}, {"samples": []}, {"allow_partial_overwrite": True}, {"all_segments": True},
                  {"mode": "standard"}, {"auto_select": None}, {"auto_select": {**auto, "profile_version": True}},
                  {"auto_select": {**auto, "overwrite_generation": True}}, {"auto_select": {**auto, "extra": 1}}):
        assert post(body | extra) == 422
    assert post(body | {"speech_generation": "1-2"}) == 409
    assert post(body | {"auto_select": {**auto, "profile_id": "0" * 32}}) == 409
    assert post(body) == 202
    assert post(body) == 409
    assert "data-request-auto-ass" not in client.get(timeline).text
    assert pipe._run_extended_ass_for_segment(SEGMENT)["ass_state"] == "completed"
    published = _segment_row(engine)
    snapshot = json.loads(published.ass_published_snapshot_json)
    assert published.transcript_generation == row.transcript_generation
    assert snapshot["selection_mode"] == "auto" and snapshot["auto_selection"]["score"] > 0
    assert 1 not in snapshot["cue_ids"]
    assert post(body) == 409  # 初回用の古い画面から拡張ASSを上書きしない
    confirmed = _auto_request(service, published)
    version = confirmed["auto_select"]["overwrite_generation"]
    for page in (detail, timeline, timeline + "&view=extended"):
        assert f'data-overwrite-generation="{version}"' in client.get(page).text
    assert post(confirmed) == 202
    assert pipe._run_extended_ass_for_segment(SEGMENT)["ass_state"] == "completed"
    assert extended_ass_generation(_segment_row(engine)) != version
    assert post(confirmed) == 409 and _sample_count(engine) == 10


@pytest.mark.parametrize("case", ["abstain", "failed", "partial", "changed", "cancel", "success"])
def test_request_automatic_over_manual(env, monkeypatch, case):
    service, engine, *_ = env
    row = _start_automatic(env, monkeypatch)
    pipe = service.subtitles
    pipe.cancel_extended_ass(SEGMENT)
    pipe.request_extended_ass(SEGMENT, speech_generation_id=row.transcript_generation, cue_ids=[1, 2, 3])
    assert pipe._run_extended_ass_for_segment(SEGMENT)["ass_state"] == "completed"
    before = _segment_row(engine)
    raw = Path(before.ass_path).read_bytes()
    body = _auto_request(service, before)
    client = TestClient(service.app, base_url="http://127.0.0.1:18261")
    response = client.post(f"/api/v1/segments/{SEGMENT}/ass", headers={"X-CSRF-Token": service.csrf}, json=body)
    assert response.status_code == 202
    worker = pipe.extended_ass_worker_fn

    def run(video, request):
        assert not request["sample_ids"]
        if case == "abstain":
            return "ok", {"auto_selection": None, "standard_events": []}, ""
        if case == "failed":
            return "failed", None, "合成失敗"
        status, result, reason = worker(video, request)
        if case == "partial":
            result["reasr_error"] = "合成失敗"
        if case == "changed":
            with engine.begin() as connection:
                connection.execute(segments.update().where(segments.c.id == SEGMENT).values(ass_file_id="1"))
        return status, result, reason

    pipe.extended_ass_worker_fn = run
    if case == "cancel":
        pipe.cancel_extended_ass(SEGMENT)
    else:
        result = pipe._run_extended_ass_for_segment(SEGMENT)
        if case == "success":
            assert result["ass_state"] == "completed"
            assert "selection_mode=auto" in Path(before.ass_path).read_text(encoding="utf-8-sig")
            return
        assert result["ass_state"] == {"failed": "failed", "partial": "partial"}.get(case, "blocked")
    after = _segment_row(engine)
    assert after.ass_published_snapshot_json == before.ass_published_snapshot_json
    assert Path(after.ass_path).read_bytes() == raw


def test_automatic_selection_backtracks_and_filters():
    # 先頭の発話は2・3と両立しない。最大件数が取れる2〜6を優先する。
    starts = [30_000, 0, 60_000, 120_000, 180_000, 240_000]
    cues = [{"index": i, "start_ms": t, "end_ms": t + 4000} for i, t in enumerate(starts, 1)]
    profile = {"centroid": encode_vector(_vector(1)), "excluded": []}
    vectors = {i: _vector(1) for i in range(1, 7)}
    overlap = np.zeros(2500)
    speech = dict.fromkeys(vectors, 500)

    def choose(*switches):
        return select_references(cues, profile, vectors, speech, overlap, 100, switches)

    assert choose()[0] == [2, 3, 4, 5, 6]
    profile["excluded"] = [1]
    overlap[600:604] = 1  # 発話全体は10%だが先頭1秒の重なりが40%
    assert choose(1000)[0] == [4, 5, 6]
    speech[4] = 499
    assert choose(1000) == ([], None)
    speech[4] = 500
    vectors[4] = _vector(1, own=False)
    assert choose(1000) == ([], None)


def test_automatic_pair_agreement_limits_confidence():
    cues = [{"index": i, "start_ms": i * 60000, "end_ms": i * 60000 + 4000} for i in range(3)]
    a, b = np.eye(2, 256, dtype=np.float32)
    profile = {"centroid": encode_vector(a), "excluded": []}

    def choose(cos):
        delta = np.sqrt(1 - cos**2) * b
        vectors = {0: a, 1: cos * a + delta, 2: cos * a - delta}
        return select_references(cues, profile, vectors, dict.fromkeys(vectors, 4000), np.zeros(1300), 100, [])

    assert choose(0.8) == ([], None)
    assert choose(0.9) == ([0, 1, 2], {"profile": 90, "pair": 62})


def test_automatic_centroid_uses_child_stdin_only(env, monkeypatch):
    service, engine, *_ = env
    row = _segment_row(engine)
    real_popen = subprocess.Popen
    centroid = encode_vector(_vector(1))

    def child(cmd, **kwargs):
        assert "centroid" not in Path(cmd[-2]).read_text(encoding="utf-8")
        script = (
            "import sys,json,pathlib;"
            "data={'standard_events': [], 'length':len(sys.stdin.buffer.read(2048))};"
            "pathlib.Path(sys.argv[1]).write_text(json.dumps(data))"
        )
        return real_popen([sys.executable, "-I", "-c", script, cmd[-1]], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", child)
    status, result, _ = service.subtitles._run_extended_ass_subprocess(
        _Tools(), Path(row.path), {"auto_profile": {"centroid": centroid, "excluded": []}}, 10, auto_segment=row,
    )
    assert status == "ok" and result["length"] == len(centroid)


@pytest.mark.parametrize("case", ["insufficient", "close", "unlinked", "version"])
def test_automatic_keeps_standard(env, monkeypatch, case):
    service, engine, streamer, *_ = env
    row = _start_automatic(env, monkeypatch, count=9 if case == "insufficient" else 10,
                           gap=10_000 if case == "close" else 65_000)
    assert row.ass_kind == "standard"
    if case == "insufficient":
        assert row.ass_state == "completed"
        return
    before = Path(row.ass_path).read_bytes()
    pipe = service.subtitles
    if case == "version":
        with engine.begin() as connection:
            connection.execute(speaker_profiles.update().values(version=speaker_profiles.c.version + 1))
        pipe.extended_ass_worker_fn = lambda *_: pytest.fail("登録版の変更後に推論を開始した")
    if case == "unlinked":
        worker = pipe.extended_ass_worker_fn

        def unlink(*args):
            result = worker(*args)
            service.voices.unlink(streamer)
            return result

        pipe.extended_ass_worker_fn = unlink
    assert pipe._run_extended_ass_for_segment(SEGMENT)["ass_state"] == "blocked"
    assert _segment_row(engine).ass_kind == "standard" and Path(row.ass_path).read_bytes() == before
    client = TestClient(service.app, base_url="http://127.0.0.1:18261")
    html = client.get(f"/recordings/{'a' * 32}/timeline?seg={SEGMENT}").text
    assert ">仕上げる</a>" in html and "data-auto-ass" not in html  # 手動で仕上げる導線は残る
    assert _restore_attrs(html) == ([], "")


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
        voices.register(SEGMENT, generation, [1], "0" * 32)
    assert unlinked.value.status == 409

    profile_id = voices.create(None, streamer_id)
    assert voices.profile(profile_id)["name"] == "配信者A"
    worker.overlap = {3}
    worker.other = {4}
    result = voices.register(SEGMENT, generation, [1, 2, 3, 4, 99], profile_id)
    assert sorted(result["accepted"]) == [1, 2]
    assert {item["cue_id"] for item in result["rejected"]} == {3, 4, 99}
    again = voices.register(SEGMENT, generation, [1], profile_id)
    assert again["accepted"] == [] and again["rejected"][0]["reason"] == "登録済みです"
    state = voices.segment_state(SEGMENT)
    assert state["registered_cues"] == [1, 2] and state["status"]["state"] == "building"
    with pytest.raises(VoiceError) as stale:
        voices.register(SEGMENT, "0-0", [5], profile_id)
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


def test_overlap_check_only_warns_and_registration_decides(env, monkeypatch):
    service, _engine, streamer_id, generation, worker = env
    voices = service.voices
    monkeypatch.setattr(service.recorder, "detail", lambda session_id: None)
    with pytest.raises(VoiceError) as unlinked:
        voices.start_overlap_check(SEGMENT, generation)
    assert unlinked.value.status == 409

    profile_id = voices.create(None, streamer_id)
    worker.overlap = {3, 5}
    voices.start_overlap_check(SEGMENT, generation)
    state = _wait_overlaps(voices, generation)
    assert state["state"] == "done" and state["ratios"][3] == 0.57 and state["ratios"][1] == 0.0
    assert voices.overlap_state(SEGMENT, "0-0") is None
    assert _sample_count(service.engine) == 0  # 検査は何も登録しない
    # 登録時は測り直し、その結果だけで決める。事前の値は目安のまま残し、登録時の実測は分けて持つ
    worker.overlap = {1}
    result = voices.register(SEGMENT, generation, [1, 2, 3], profile_id)
    assert result["accepted"] == [2, 3]  # 事前の値が 0.57 の cue#3 も、実測が低ければ登録できる
    assert "重なりが多い区間です（80%）" in result["rejected"][0]["reason"]
    state = voices.overlap_state(SEGMENT, generation)
    assert state["ratios"][1] == 0.0 and state["ratios"][3] == 0.57
    assert state["register"] == {1: 0.8, 2: 0.0, 3: 0.0}
    # もう一度検査しても、登録時の実測は上書きしない（保存からも読み直せる）
    voices.start_overlap_check(SEGMENT, generation)
    assert _wait_overlaps(voices, generation)["register"][1] == 0.8
    voices._overlaps.clear()
    assert voices.overlap_state(SEGMENT, generation)["register"][1] == 0.8


def test_candidates_need_ten_samples_and_skip_registered(env):
    service, engine, streamer_id, generation, worker = env
    voices = service.voices
    profile_id = voices.create("配信者A", streamer_id)
    voices.register(SEGMENT, generation, list(range(1, MIN_SAMPLES)), profile_id)
    with pytest.raises(VoiceError) as short:
        voices.start_candidates(SEGMENT, generation)
    assert short.value.status == 409
    voices.register(SEGMENT, generation, [MIN_SAMPLES], profile_id)
    assert voices.segment_state(SEGMENT)["status"]["state"] == "ready"

    worker.ranking = [12, 11, 13]
    worker.warnings = {"switch_ids": [11, 13], "peak_ids": [13]}
    before = _sample_count(engine)
    voices.start_candidates(SEGMENT, generation)
    state = _wait_candidates(voices, generation)
    assert state["state"] == "done" and state["cue_ids"] == [12, 11, 13]
    request = worker.requests[-1]
    assert [cue["index"] for cue in request["cues"]] == [11, 12, 13, 14]
    assert decode_vector(request["centroid"])[0] > 0.9
    client = TestClient(service.app, base_url="http://127.0.0.1:18261")
    # 候補は「仕上げる」の拡張ASSの手順（Z3、2026-12-17）。兆候の無いものから順に、兆候は項目の印で示す
    part = client.get(f"/partials/timeline/{'a' * 32}?seg={SEGMENT}&mode=finish&step=ext&part=cands")
    assert part.status_code == 200
    assert part.text.index("<code>cue#12</code>") < part.text.index("<code>cue#11</code>") < part.text.index("<code>cue#13</code>")
    assert part.text.count(">切り替わり</span>") == 2
    assert part.text.count(">重なり</span>") == 1
    assert part.text.count("data-sample-toggle=") == 3 and 'aria-pressed="true"' not in part.text
    # 候補は自動では登録しない
    assert _sample_count(engine) == before
    assert voices.candidate_state(SEGMENT, "0-0") is None


@pytest.mark.parametrize("change", ["register", "delete", "reextract", "delete_during_rank"])
def test_candidates_expire_when_profile_samples_change(env, change):
    service, engine, streamer_id, generation, worker = env
    voices = service.voices
    profile_id = voices.create(None, streamer_id)
    voices.register(SEGMENT, generation, list(range(1, 11)), profile_id)
    sample_id = voices.profile(profile_id)["samples"][0]["id"]
    if change == "reextract":
        voices.register(SEGMENT, generation, [11], profile_id)
        with engine.begin() as connection:
            connection.execute(speaker_profile_samples.update().where(
                speaker_profile_samples.c.id == sample_id,
            ).values(model_sha256="old"))
    worker.ranking = [12]
    if change == "delete_during_rank":
        def delete_during_rank(request):
            voices.delete_sample(profile_id, sample_id)
            return worker(request)

        voices.worker_fn = delete_during_rank
    voices.start_candidates(SEGMENT, generation)
    if change == "delete_during_rank":
        voices._thread.join(5)
        assert not voices._thread.is_alive() and _sample_count(engine) == 9
    else:
        assert _wait_candidates(voices, generation)["cue_ids"] == [12]
        if change == "delete":
            voices.delete_sample(profile_id, sample_id)
        elif change == "register":
            assert voices.register(SEGMENT, generation, [11], profile_id)["accepted"] == [11]
        else:
            assert voices.reextract(profile_id)["updated"] == 1
    assert voices.candidate_state(SEGMENT, generation) is None


def test_registration_requires_the_profile_confirmed_before_relink(env):
    service, engine, streamer_id, generation, worker = env
    client = TestClient(service.app, base_url="http://127.0.0.1:18261")
    headers = {"X-CSRF-Token": service.csrf}
    path = f"/api/v1/segments/{SEGMENT}/voice-samples"
    body = {"speech_generation": generation, "cue_ids": [1]}
    voices = service.voices
    original = voices.create("配信者A", streamer_id)
    voices.unlink(streamer_id)
    current = voices.create("配信者B", streamer_id)
    assert client.post(path, headers=headers, json={**body, "profile_id": original}).status_code == 409
    assert client.post(path, headers=headers, json=body).status_code == 422
    for invalid in (None, "bad"):
        assert client.post(path, headers=headers, json={**body, "profile_id": invalid}).status_code == 422
    assert _sample_count(engine) == 0 and not worker.requests

    def relink_during_extraction(request):
        voices.unlink(streamer_id)
        voices.link(streamer_id, original)
        return worker(request)

    voices.worker_fn = relink_during_extraction
    assert client.post(path, headers=headers, json={**body, "profile_id": current}).status_code == 409
    assert voices.segment_state(SEGMENT)["profile_id"] == original
    assert _sample_count(engine) == 0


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
                np.ones(600), np.concatenate([np.zeros(100), np.ones(40), np.zeros(460)]), 100.0, [],
            ),
            embed_fn=lambda path, model, spans: {
                cue_id: _vector(cue_id, own=cue_id == 2) for cue_id, _start, _end in spans
            },
        )
    finally:
        worker_module.wav_duration_ms = original
    # 類似度が低くても順位で返す
    assert result == {"cue_ids": [2, 1], "compared": 2, "peak_ids": [], "switch_ids": []}


def test_rank_uses_unrounded_peak_and_includes_threshold():
    result = _order_candidates([(1, 0.35, False), (2, 0.34999, True), (3, 0.34999, False)])
    assert result == {"cue_ids": [3, 2, 1], "peak_ids": [1], "switch_ids": [2]}


def test_rank_groups_only_top_thirty_and_checks_tail_and_strict_switches(tmp_path):
    wav = tmp_path / "rank.wav"
    _write_wav(wav, 93_000)
    cues = [{"index": i, "start_ms": i * 3000, "end_ms": i * 3000 + 1850} for i in range(31)]
    calls = []

    def timeline(path, model, duration):
        calls.append(duration)
        overlap = np.zeros(1860)
        # 最後の窓 [850,1850] だけがしきい値以上。2件目は切替もある。
        overlap[30:38] = 0.5
        overlap[60:68] = 1
        return np.ones_like(overlap), overlap, 50.0, [3100, 6100, 9000, 10850, 15100]

    result = run_rank(
        wav, {"centroid": encode_vector(_vector(1)), "pyannote_model_file": "p", "wespeaker_model_file": "w",
              "cues": cues}, pyannote_fn=timeline,
        embed_fn=lambda path, model, spans: {i: _vector(1) for i, _, _ in reversed(spans)},
    )
    assert calls == [93_000] and result["compared"] == 31
    assert result["cue_ids"] == [3, 4, *range(6, 30), 2, 5, 0, 1]
    assert result["peak_ids"] == [0, 1] and result["switch_ids"] == [1, 2, 5]


def test_delete_leaves_tombstone_and_removes_features(env):
    service, engine, streamer_id, generation, _worker = env
    voices = service.voices
    profile_id = voices.create("配信者A", streamer_id)
    voices.register(SEGMENT, generation, [1, 2], profile_id)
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
    voices.register(SEGMENT, generation, [1, 2], profile_id)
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
        json={"profile_id": profile_id, "speech_generation": generation, "cue_ids": [1]}, headers=headers,
    )
    assert registered.status_code == 200 and registered.json()["accepted"] == [1]

    listing = client.get("/streamers")
    assert listing.status_code == 200 and f'href="/streamers/profiles/{profile_id}' in listing.text
    account = client.get(f"/partials/streamers/{streamer_id}/panel")
    assert "配信者B" in account.text and "data-profile-unlink" in account.text
    page = client.get(f"/streamers/profiles/{profile_id}")
    assert page.status_code == 200 and "声のプロファイル" in page.text and "構築中 1/10" in page.text
    panel = client.get(f"/partials/streamers/profiles/{profile_id}/panel")
    assert panel.status_code == 200
    # 録画の時間帯は直接URL（一覧に含める描画）と部分更新の両方に出る
    assert "録画の時間帯" in page.text and "録画の時間帯" in panel.text
    assert client.get(f"/streamers/profiles/{'0' * 32}").status_code == 404
    # 声の登録は「仕上げる」の手順（Z3、2026-12-17）
    timeline = client.get(f"/recordings/{'a' * 32}/timeline?mode=finish&step=voice")
    assert timeline.status_code == 200 and "data-voice-register" in timeline.text
    voice_url = f"/partials/timeline/{'a' * 32}?seg={SEGMENT}&mode=finish&step=voice&part=voice"
    rows_url = f"/partials/timeline/{'a' * 32}?seg={SEGMENT}&mode=finish&step=voice&part=rows"
    voice_part = client.get(voice_url)
    assert voice_part.status_code == 200 and 'data-voice-registered="1"' in voice_part.text
    assert ">声の混線を調べる</button>" in voice_part.text and "あと 9 件" in voice_part.text

    service.voices.worker_fn.overlap = {3}
    checked = client.post(
        f"/api/v1/segments/{SEGMENT}/voice-overlap", json={"speech_generation": generation}, headers=headers,
    )
    assert checked.status_code == 202
    assert _wait_overlaps(service.voices, generation)["state"] == "done"
    voice_part = client.get(voice_url)
    # 手動で発話ごとに測った値は注意だけで、登録の対象からは外さない
    assert 'data-voice-blocked=""' in voice_part.text and 'data-voice-suspect="{&#34;3&#34;' in voice_part.text
    assert "疑い 1件" in voice_part.text and "登録不可" not in voice_part.text
    cue_part = client.get(rows_url)
    # 行の印に1回（選んだ行の右列は Z3 で廃止）
    assert cue_part.text.count("声の混線の疑い（57%）") == 1 and "登録時の実測" not in cue_part.text
    assert "手動・発話別" in cue_part.text
    # 生成のサンプル選択は変えない（重なりが多くても追加できる）
    assert 'data-cue="3"' in cue_part.text
    # 登録時の実測で外れた発話だけを登録の対象外にし、事前の疑いの表示と区別する
    rejected = client.post(
        f"/api/v1/segments/{SEGMENT}/voice-samples",
        json={"profile_id": profile_id, "speech_generation": generation, "cue_ids": [3]}, headers=headers,
    )
    assert rejected.json()["accepted"] == [] and "重なりが多い" in rejected.json()["rejected"][0]["reason"]
    voice_part = client.get(voice_url)
    assert 'data-voice-blocked="3:80"' in voice_part.text and 'data-voice-suspect="{}"' in voice_part.text
    assert "登録不可 1 件" in voice_part.text
    cue_part = client.get(rows_url)
    assert cue_part.text.count("登録時の実測：声の混線（80%）") == 1 and "声の混線の疑い（57%）" not in cue_part.text
    # 特徴量は画面とAPIに出さない
    for response in (page, account, voice_part):
        assert "embedding" not in response.text

    recordings = client.get(f"/recordings?account=profile%2F{profile_id}")
    assert recordings.status_code == 200 and f"/recordings/{'a' * 32}" in recordings.text
    empty = client.get(f"/recordings?account=profile%2F{'0' * 32}")
    assert empty.status_code == 200 and f"/recordings/{'a' * 32}" not in empty.text

    assert client.delete(f"/api/v1/streamers/{streamer_id}/profile", headers=headers).status_code == 200
    unlinked = client.get("/streamers", params={"view": "profiles", "q": "配信者b"})
    assert unlinked.status_code == 200 and f'data-profile-id="{profile_id}"' in unlinked.text
    assert "アカウント未紐付け" in unlinked.text and "声のサンプル 1件" in unlinked.text
    assert "data-handle=" not in unlinked.text and 'aria-label="並び順"' not in unlinked.text
    assert 'data-can-reorder="false"' in unlinked.text
    filtered = client.get("/partials/streamers?view=profiles&platform=tiktok")
    assert f'data-profile-id="{profile_id}"' not in filtered.text
    assert 'href="/streamers?view=profiles"' in filtered.text
    assert "アカウント未紐付け" in client.get(f"/partials/streamers/{streamer_id}/panel").text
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


def test_run_overlap_timeline_measures_all_cues_in_one_pass(tmp_path):
    wav = tmp_path / "segment.wav"
    _write_wav(wav, 10_000)
    calls = []

    def fake_pyannote(path, model_file, duration):
        calls.append(path)
        # 0..5s は重なりなし、5..10s は重なりあり（frame_ms = 1000）
        overlap = np.array([0, 0, 0, 0, 0, 1, 1, 1, 1, 1], dtype=np.float32)
        return np.ones(10, dtype=np.float32), overlap, 1000.0

    result = run_overlap_timeline(
        wav,
        {
            "pyannote_model_file": str(tmp_path / "py.onnx"),
            "cues": [
                {"index": 1, "start_ms": 1_000, "end_ms": 4_000},
                {"index": 2, "start_ms": 6_000, "end_ms": 9_000},
                {"index": 3, "start_ms": 3_000, "end_ms": 7_000},
            ],
        },
        pyannote_fn=fake_pyannote,
    )
    assert len(calls) == 1
    assert result == {
        "items": [
            {"key": 1, "overlap_ratio": 0.0},
            {"key": 2, "overlap_ratio": 1.0},
            {"key": 3, "overlap_ratio": 0.6},
        ],
    }


def test_auto_overlap_check_runs_after_transcription_and_persists_across_restarts(tmp_path, monkeypatch):
    """文字起こし直後の自動検査（ON/OFF・未取得スキップ・失敗耐性）と、再起動をまたぐ永続化。"""
    import json
    import threading

    from live_recorder_windows.configuration import normalize_operating_config, read_toml
    from live_recorder_windows.database import segments
    from live_recorder_windows.subtitles import read_transcript_overlaps, save_transcript_overlaps
    from live_recorder_windows.voice_profiles import VoiceProfiles
    from test_extended_ass_stage2 import SAMPLE_SRT

    # 旧運用TOMLに auto_overlap_check が無くても既定値 true で補完される
    _, defaults = read_toml(Path("config.toml"))
    legacy = json.loads(json.dumps(defaults))
    del legacy["subtitles"]["speech"]["auto_overlap_check"]
    normalize_operating_config(legacy, defaults)
    assert legacy["subtitles"]["speech"]["auto_overlap_check"] is True

    service, engine, recording = _make_service(tmp_path, 18268)
    try:
        _, generation, _ = _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        streamer_id = _add_streamer(engine)
        service.voices.create(None, streamer_id)

        wav = tmp_path / "audio.wav"
        _write_wav(wav, 10_000)
        raw_cues = [
            {"start_ms": 1_000, "end_ms": 4_000, "text": "単独発話"},
            {"start_ms": 5_000, "end_ms": 9_000, "text": "混線発話"},
        ]
        called: list[dict] = []
        ready = {"pyannote": False}
        monkeypatch.setattr(service.models, "is_ready", lambda name: ready["pyannote"] if name == "pyannote-seg-3" else True)

        def fake_child(_wav, payload, _seg_id, _halt, _timeout):
            called.append(payload)
            return {"items": [{"key": 0, "overlap_ratio": 0.05}, {"key": 1, "overlap_ratio": 0.62}]}

        monkeypatch.setattr(service.subtitles, "_run_overlap_child", fake_child)
        halt = threading.Event()

        # モデル未取得時はスキップして元の cue をそのまま返す
        skipped = service.subtitles._measure_cue_overlaps(wav, raw_cues, SEGMENT, halt, 30.0)
        assert called == [] and "timeline_overlap_ratio" not in skipped[0]

        # モデル取得済みなら1回走査して timeline_overlap_ratio を付与する
        ready["pyannote"] = True
        measured = service.subtitles._measure_cue_overlaps(wav, raw_cues, SEGMENT, halt, 30.0)
        assert len(called) == 1 and called[0]["op"] == "overlap_timeline"
        assert "wespeaker_model_file" not in called[0]
        assert [c["timeline_overlap_ratio"] for c in measured] == [0.05, 0.62]

        # 子プロセス失敗時も例外を投げずスキップする
        monkeypatch.setattr(service.subtitles, "_run_overlap_child", lambda *_a: (_ for _ in ()).throw(RuntimeError("boom")))
        fallback = service.subtitles._measure_cue_overlaps(wav, raw_cues, SEGMENT, halt, 30.0)
        assert "timeline_overlap_ratio" not in fallback[0]

        # transcript_json へ永続化すると、メモリが空の新しい VoiceProfiles（再起動相当）でも即参照できる
        old = {1: 0.05, 2: 0.62, 3: 0.1, 4: 0.0, 5: 0.45, 6: 0.0}
        assert save_transcript_overlaps(engine, SEGMENT, generation, old, "overlap_ratio")
        assert not save_transcript_overlaps(engine, SEGMENT, "stale-gen", {1: 0.99}, "clip_overlap_ratio")
        with engine.connect() as conn:
            seg_row = conn.execute(sa.select(segments).where(segments.c.id == SEGMENT)).mappings().first()
            ratios, sources, all_done = read_transcript_overlaps(seg_row)
            assert sources[2] == "legacy"
            assert seg_row["transcript_generation"] == generation  # 世代は変わらない
            assert all_done is True and ratios[2] == 0.62 and ratios[5] == 0.45

        fresh_voices = VoiceProfiles(
            engine, service.settings, service.models, service.events,
            control_dir=service.target.control, work_dir=tmp_path,
        )
        state = fresh_voices.overlap_state(SEGMENT, generation)
        assert state is not None and state["state"] == "done"
        assert state["ratios"][2] == 0.62 and state["ratios"][5] == 0.45
        assert save_transcript_overlaps(engine, SEGMENT, generation, {2: 0.7, 3: 0.5}, "timeline_overlap_ratio")
        assert save_transcript_overlaps(engine, SEGMENT, generation, {2: 0.0}, "clip_overlap_ratio")
        state = fresh_voices.overlap_state(SEGMENT, generation)
        assert state["ratios"][2] == 0 and state["sources"][2] == "clip"
        assert state["ratios"][3] == 0.5 and state["sources"][3] == "timeline"
        assert state["sources"][5] == "legacy"
        from live_recorder_windows.subtitles import _extended_cue, _plain_cue, read_transcript

        with engine.connect() as conn:
            row = conn.execute(sa.select(segments).where(segments.c.id == SEGMENT)).first()
        cue = next(c for c in read_transcript(row) if c["index"] == 2)
        assert cue["timeline_overlap_ratio"] == 0.7 and cue["overlap_ratio"] == 0.62
        for clean in (_plain_cue(cue), _extended_cue(cue)):
            assert not any("overlap_ratio" in key for key in clean)

        # 設定画面・APIから auto_overlap_check を OFF に保存できる
        client = TestClient(service.app, base_url="http://127.0.0.1:18268")
        headers = {"X-CSRF-Token": service.csrf}
        settings_json = client.get("/api/v1/settings").json()
        assert settings_json["values"]["subtitles.speech.auto_overlap_check"] is True
        saved = client.put(
            "/api/v1/settings",
            json={"revision": settings_json["revision"], "values": {"subtitles.speech.auto_overlap_check": False}},
            headers=headers,
        )
        assert saved.status_code == 200
        assert service.settings["subtitles"]["speech"]["auto_overlap_check"] is False
    finally:
        service.voices.stop()
        engine.dispose()


def test_active_voice_job_surfaces_in_health_sidebar_recordings_and_detail(tmp_path, monkeypatch):
    """重なり検査の実行中は左下バッジ・/api/v1/health・録画一覧の「処理中」・録画詳細に反映される。"""
    import threading

    from test_extended_ass_stage2 import SAMPLE_SRT

    service, engine, recording = _make_service(tmp_path, 18269)
    session_id = "a" * 32
    try:
        _, generation, _ = _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        streamer_id = _add_streamer(engine)
        service.voices.create(None, streamer_id)
        monkeypatch.setattr(service.models, "is_ready", lambda name: True)

        started = threading.Event()
        release = threading.Event()

        def blocking_worker(request: dict):
            started.set()
            assert release.wait(timeout=10)
            return "ok", {"items": [{"key": int(clip["key"]), "overlap_ratio": 0.0} for clip in request.get("clips", [])]}, ""

        service.voices.worker_fn = blocking_worker
        service.voices.tools_fn = _Tools
        client = TestClient(service.app, base_url="http://127.0.0.1:18269")
        headers = {"X-CSRF-Token": service.csrf}

        # 実行前は idle、録画一覧の「処理中」は0件
        before_health = client.get("/api/v1/health").json()
        assert before_health["processing_active"] is False and before_health["processing_label"] is None
        assert f'id="recording-{session_id}"' not in client.get("/recordings?need=active").text

        res = client.post(
            f"/api/v1/segments/{SEGMENT}/voice-overlap",
            json={"speech_generation": generation}, headers=headers,
        )
        assert res.status_code == 202
        assert started.wait(timeout=5)
        try:
            # 実行中：/api/v1/health・左下バッジ・録画一覧「処理中」・録画詳細すべてに「重なり検査中」が出る
            health = client.get("/api/v1/health").json()
            assert health["processing_active"] is True and health["processing_label"] == "重なり検査中"

            rec_page = client.get("/recordings").text
            assert 'data-processing-label="重なり検査中"' in rec_page
            assert "重なり検査中" in rec_page and "録画していません" not in rec_page

            active_html = client.get("/recordings?need=active").text
            assert f'id="recording-{session_id}"' in active_html and "重なり検査中" in active_html

            detail_html = client.get(f"/recordings/{session_id}").text
            assert "重なり検査中" in detail_html
        finally:
            release.set()

        assert _wait_overlaps(service.voices, generation)["state"] == "done"
        after_health = client.get("/api/v1/health").json()
        assert after_health["processing_active"] is False and after_health["processing_label"] is None
        assert f'id="recording-{session_id}"' not in client.get("/recordings?need=active").text
    finally:
        service.voices.stop()
        engine.dispose()


def test_delete_serializes_with_registration_and_leaves_no_embedding_bytes(env):
    service, engine, streamer_id, generation, _worker = env
    voices = service.voices
    profile_id = voices.create(None, streamer_id)
    assert voices.register(SEGMENT, generation, [1, 2], profile_id)["accepted"] == [1, 2]
    marker = os.urandom(1024)
    with engine.begin() as connection:
        connection.execute(speaker_profile_samples.update().values(embedding=marker))
    database = Path(engine.url.database)

    def remaining() -> list[str]:
        chunks = [marker[start:start + 24] for start in range(100, 900, 100)]
        return [
            path.name for path in (database, database.with_name(database.name + "-wal"))
            if path.is_file() and any(chunk in path.read_bytes() for chunk in chunks)
        ]

    assert remaining()
    held: list[bool] = []
    original = voice_profiles.record_deleted_voice

    def record(*args):
        held.append(voices._store_lock.locked())
        original(*args)

    voice_profiles.record_deleted_voice = record
    try:
        voices.delete(profile_id)
    finally:
        voice_profiles.record_deleted_voice = original
    assert held and all(held)  # 削除の記録から物理削除まで、登録の書込と直列
    assert _sample_count(engine) == 0
    assert remaining() == []


def test_restore_purge_removes_samples_registered_after_the_deletion_record(env):
    service, engine, streamer_id, generation, _worker = env
    voices = service.voices
    profile_id = voices.create(None, streamer_id)
    voices.register(SEGMENT, generation, [1, 2], profile_id)
    # サンプルIDの記録が漏れ、配信者の記録だけがある状態
    record_deleted_voice(service.target.control, "profile", [profile_id])
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.commit()
        with connection.begin():
            purge_deleted_voice(connection, service.target.control)
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        connection.commit()
    assert _sample_count(engine) == 0


@pytest.mark.parametrize("operation", ["overlap", "rank"])
def test_whole_segment_audio_is_read_only_inside_the_session_lock(env, monkeypatch, operation):
    service, engine, streamer_id, generation, _worker = env
    voices = service.voices
    voices.create(None, streamer_id)
    owned: list[bool] = []

    class Tools(_Tools):
        def extract_wav(self, *args, **kwargs):
            owned.append(session_work_lock("a" * 32)._is_owned())
            return super().extract_wav(*args, **kwargs)

    voices.tools_fn = Tools
    with engine.connect() as connection:
        seg = connection.execute(sa.select(segments).where(segments.c.id == SEGMENT)).first()

    def run() -> dict:
        assert voices._job.acquire(blocking=False)
        if operation == "overlap":
            voices._check_overlaps(SEGMENT, generation, seg)
            return voices.overlap_state(SEGMENT, generation) or {}
        state = {"state": "running"}
        voices._rank(seg, np.zeros(256, dtype=np.float32), set(), state)
        return state

    assert run()["state"] == "done" and owned == [True]
    # 削除の記録があれば、音声を開かない
    monkeypatch.setattr(voices, "_deletion_recorded", lambda session_id: True)
    owned.clear()
    state = run()
    assert state["state"] == "failed" and "削除処理" in state["error"] and owned == []
