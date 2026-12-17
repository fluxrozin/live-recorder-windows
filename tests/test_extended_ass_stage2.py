"""拡張ASS 段階2（0007移行・事前算出・起動API・競合マトリクス・優先キュー・ビューワー表示）の検証。"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows.database import (
    SCHEMA_REVISION,
    broadcasts,
    comments,
    open_database,
    segments,
    sessions,
)
from live_recorder_windows.files import file_identity
from live_recorder_windows.migration import Skip, _plan
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service
from live_recorder_windows.subtitles import _parse_json_dict, parse_srt


def _make_service(tmp_path: Path, port: int):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target(
        root=root,
        config=root / ".local-checks/config.toml",
        control=root / ".local-checks/control",
        dedicated=True,
    )
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    for folder in (data, state, recording):
        folder.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
    return service, engine, recording


def _seed_segment(
    engine,
    recording: Path,
    *,
    session_id: str = "a" * 32,
    segment_id: str = "b" * 32,
    segment_no: int = 1,
    srt_text: str | None = None,
    ended: bool = True,
    srt_state: str = "valid",
    speech_state: str = "completed",
    ass_state: str = "completed",
    broadcast_id: int | None = None,
    extra_seg: dict | None = None,
):
    start = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
    video = recording / f"{segment_id}.mp4"
    video.write_bytes(b"mp4-stub")
    vid_id = file_identity(video)
    speech_path = None
    speech_id = None
    if srt_text is not None:
        sp = recording / f"{segment_id}_speech.srt"
        sp.write_text(srt_text, encoding="utf-8")
        speech_path = str(sp)
        speech_id = file_identity(sp)
    with engine.begin() as conn:
        if broadcast_id is None:
            broadcast_id = int(
                conn.execute(
                    broadcasts.insert().values(
                        platform="twitcasting",
                        external_id=f"ext-{session_id}",
                        account="streamer-s2",
                        title="stage2",
                    )
                ).inserted_primary_key[0]
            )
            conn.execute(
                sessions.insert().values(
                    id=session_id,
                    broadcast_id=broadcast_id,
                    started_at=start.isoformat(),
                    ended_at=(start + timedelta(seconds=120)).isoformat() if ended else None,
                    converged_at=(start + timedelta(seconds=120)).isoformat() if ended else None,
                    recording_state="valid",
                    comment_state="complete",
                    mode="instant",
                    naming_directory=str(recording / "streamer-s2" / "2026-12-04"),
                    naming_stem=segment_id,
                )
            )
        values = {
            "id": segment_id,
            "session_id": session_id,
            "state": "valid",
            "temporary_path": str(video.with_suffix(".part")),
            "path": str(video),
            "volume_id": str(vid_id[0]),
            "file_id": str(vid_id[1]),
            "duration_ms": 120_000,
            "started_at": start.isoformat(),
            "sync_method": "first_write_observed",
            "size_bytes": video.stat().st_size,
            "raw_retained": False,
            "segment_no": segment_no,
            "srt_state": srt_state,
            "speech_state": speech_state,
            "ass_state": ass_state,
            "speech_path": speech_path,
            "transcript_json": json.dumps(parse_srt(Path(speech_path))) if speech_path else None,
            "transcript_generation": f"{speech_id[0]}-{speech_id[1]}" if speech_id else None,
            "speech_volume_id": str(speech_id[0]) if speech_id else None,
            "speech_file_id": str(speech_id[1]) if speech_id else None,
        }
        if extra_seg:
            values.update(extra_seg)
        conn.execute(segments.insert().values(**values))
    generation = f"{speech_id[0]}-{speech_id[1]}" if speech_id else None
    return video, generation, broadcast_id


SAMPLE_SRT = (
    "1\n00:00:01,000 --> 00:00:03,000\n重なる発話A\n\n"
    "2\n00:00:02,500 --> 00:00:04,000\n重なる発話B\n\n"
    "3\n00:00:04,000 --> 00:00:06,000\n端点接触だけの単独発話\n\n"
    "4\n00:00:06,000 --> 00:00:07,000\n極短発話\n\n"
    "5\n00:00:10,000 --> 00:00:40,000\nちょうど30秒の発話\n\n"
    "6\n00:00:41,000 --> 00:01:11,001\n30秒を超える発話\n"
)


def test_0006_upgrade_to_0007_preserves_segments(tmp_path):
    path = tmp_path / "db0006.sqlite3"
    open_database(path, 1000).dispose()
    ext_cols = {
        "extended_ass_path", "extended_ass_volume_id", "extended_ass_file_id",
        "extended_ass_published_kind", "extended_ass_published_at",
        "extended_ass_published_snapshot_json", "extended_ass_needs_regen",
        "extended_ass_state", "extended_ass_attempt_id", "extended_ass_error",
        "extended_ass_duration_ms", "extended_ass_attempt_snapshot_json",
        "extended_ass_allow_partial_overwrite", "extended_ass_updated_at",
    }
    # 0006時点のスキーマ（拡張ASS14列なし）をテーブル再作成で忠実に再現
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        cols_info = db.execute("PRAGMA table_info(segments)").fetchall()
        keep = [row for row in cols_info if row[1] not in ext_cols]
        col_defs = []
        for _cid, name, ctype, notnull, dflt, pk in keep:
            parts = [f'"{name}"', ctype or "TEXT"]
            if pk:
                parts.append("PRIMARY KEY")
            if notnull:
                parts.append("NOT NULL")
            if dflt is not None:
                parts.append(f"DEFAULT {dflt}")
            col_defs.append(" ".join(parts))
        db.execute("DROP TABLE segments")
        db.execute(f"CREATE TABLE segments ({', '.join(col_defs)})")
        db.execute("CREATE UNIQUE INDEX uq_segments_session_no ON segments (session_id, segment_no)")
        db.execute("INSERT INTO broadcasts(id, platform, external_id, account, title) VALUES (1, 'twitcasting', 'e1', 'acc', 't')")
        db.execute("INSERT INTO sessions(id, broadcast_id, started_at, recording_state, comment_state) VALUES ('s1', 1, '2026-12-04T00:00:00+00:00', 'valid', 'complete')")
        db.execute("INSERT INTO segments(id, session_id, state, temporary_path) VALUES ('seg1', 's1', 'valid', 't.part')")
        db.execute("UPDATE alembic_version SET version_num = '0006'")

    upgraded = open_database(path, 1000)
    try:
        with upgraded.connect() as conn:
            assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() == [SCHEMA_REVISION]
            row = conn.execute(
                sa.select(
                    segments.c.id,
                    segments.c.ass_kind,
                    segments.c.ass_needs_regen,
                    segments.c.ass_allow_partial_overwrite,
                ).where(segments.c.id == "seg1")
            ).one()
            assert row == ("seg1", None, False, False)
            cols = {c["name"] for c in sa.inspect(conn).get_columns("segments")}
            assert "ass_kind" in cols and "extended_ass_path" not in cols
    finally:
        upgraded.dispose()


def test_read_timeline_precomputes_overlaps_and_sample_flags_across_filters(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18241)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        tl = service.subtitles.read_timeline("b" * 32, kind="speech", page=1, size=50)
        assert tl is not None
        assert tl["speech_cue_total"] == 6
        by_cue = {row["cue_index"]: row for row in tl["rows"]}
        assert by_cue[1]["overlaps_other_cue"] is True
        assert by_cue[2]["overlaps_other_cue"] is True
        assert by_cue[3]["overlaps_other_cue"] is False  # 端点接触のみ
        assert by_cue[4]["overlaps_other_cue"] is False
        assert by_cue[4]["short_for_sample"] is True
        assert by_cue[3]["short_for_sample"] is False
        assert by_cue[5]["too_long_for_sample"] is False  # ちょうど 30,000ms
        assert by_cue[6]["too_long_for_sample"] is True   # 30,001ms

        # 絞り込みで相手cueが画面外でも全SRT基準の重複フラグが維持される
        filtered = service.subtitles.read_timeline("b" * 32, query="発話A", kind="speech", page=1, size=1)
        assert len(filtered["rows"]) == 1
        assert filtered["rows"][0]["cue_index"] == 1
        assert filtered["rows"][0]["overlaps_other_cue"] is True
        assert _parse_json_dict("not-json") is None
        assert _parse_json_dict("[1,2]") is None
    finally:
        engine.dispose()


def test_extended_ass_http_contract_validation_and_conflicts(tmp_path, monkeypatch):
    service, engine, recording = _make_service(tmp_path, 18242)
    try:
        video, gen, bid = _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        client = TestClient(service.app, base_url="http://127.0.0.1:18242")
        headers = {"X-CSRF-Token": service.csrf}
        url = f"/api/v1/segments/{'b' * 32}/ass"

        # 防御 403
        assert client.post(url, json={"speech_generation": gen, "cue_ids": [1]}).status_code == 403
        assert client.post(url, json={"speech_generation": gen, "cue_ids": [1]}, headers={**headers, "Origin": "http://evil.example"}).status_code == 403
        assert client.post(url, json={"speech_generation": gen, "cue_ids": [1]}, headers={**headers, "Sec-Fetch-Site": "cross-site"}).status_code == 403

        # 404
        assert client.post(f"/api/v1/segments/{'z' * 32}/ass", json={"speech_generation": gen, "cue_ids": [1]}, headers=headers).status_code == 404
        assert client.post("/api/v1/segments/bad!id/ass", json={"speech_generation": gen, "cue_ids": [1]}, headers=headers).status_code == 405

        # 422 バリデーション網羅
        bad_payloads = [
            {"speech_generation": gen, "cue_ids": [1], "unknown": True},
            {"speech_generation": "bad-gen", "cue_ids": [1]},
            {"speech_generation": gen, "cue_ids": []},
            {"speech_generation": gen, "cue_ids": list(range(1, 22))},
            {"speech_generation": gen, "cue_ids": [1, 1]},
            {"speech_generation": gen, "cue_ids": [True]},
            {"speech_generation": gen, "cue_ids": [0]},
            {"speech_generation": gen, "cue_ids": [1], "allow_partial_overwrite": "yes"},
            {"speech_generation": gen, "cue_ids": [1], "all_segments": 1},
            {"speech_generation": gen, "cue_ids": [99]},   # 不存在 cue_id
            {"speech_generation": gen, "cue_ids": [6]},    # 30秒超 cue
        ]
        for body in bad_payloads:
            resp = client.post(url, json=body, headers=headers)
            assert resp.status_code == 422, f"expected 422 for {body}, got {resp.status_code}: {resp.text}"

        # 409 世代不一致
        assert client.post(url, json={"speech_generation": "1-2", "cue_ids": [1]}, headers=headers).status_code == 409

        # 409 保存先移行中
        with monkeypatch.context() as mp:
            mp.setattr(service.subtitles, "migration_running", lambda: True)
            assert client.post(url, json={"speech_generation": gen, "cue_ids": [1]}, headers=headers).status_code == 409

        # 409 アーカイブ削除記録あり
        with monkeypatch.context() as mp:
            mp.setattr(service.subtitles, "_archive_deletion_recorded", lambda _sid: True)
            assert client.post(url, json={"speech_generation": gen, "cue_ids": [1]}, headers=headers).status_code == 409

        # 409 文字起こしが実行中
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "b" * 32).values(speech_state="running"))
        assert client.post(url, json={"speech_generation": gen, "cue_ids": [1]}, headers=headers).status_code == 409
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "b" * 32).values(speech_state="completed", srt_state="unexported"))

        # 正常 202 Accepted（降順入力が昇順正規化され永続化される）
        ok = client.post(url, json={"speech_generation": gen, "cue_ids": [5, 1, 3]}, headers=headers)
        assert ok.status_code == 202
        data = ok.json()
        assert data["segment_id"] == "b" * 32
        assert data["state"] == "pending"
        assert isinstance(data["attempt_id"], str) and len(data["attempt_id"]) == 32

        # 同一セッション内の兄弟区間も 409 で拒否される
        _, gen2, _ = _seed_segment(engine, recording, session_id="a" * 32, segment_id="c" * 32, segment_no=2, srt_text=SAMPLE_SRT, broadcast_id=bid)
        assert client.post(f"/api/v1/segments/{'c' * 32}/ass", json={"speech_generation": gen2, "cue_ids": [1]}, headers=headers).status_code == 409

        # 段階3接続済み：必須モデル未取得時は完了を偽らず blocked へ遷移
        res = service.subtitles._run_extended_ass_for_segment("b" * 32)
        assert res["ass_state"] == "blocked"
        with engine.connect() as conn:
            row = conn.execute(segments.select().where(segments.c.id == "b" * 32)).first()
            assert row.ass_state == "blocked" and row.ass_attempt_kind == "extended"
            assert "未取得" in (row.ass_error or "")
            snap = json.loads(row.ass_attempt_snapshot_json)
            assert snap["cue_ids"] == [1, 3, 5]
            assert snap["speech_generation"] == gen

        # 公開済みパスが JSON API に漏れないこと
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "b" * 32).values(ass_kind="extended", ass_path=str(video.with_name("b.ass"))))
        speech_items = client.get("/api/v1/speech").json()["items"]
        assert all("ass_path" not in item for item in speech_items)
        sess_json = client.get(f"/api/v1/sessions/{'a' * 32}").json()
        assert all("ass_path" not in part for part in sess_json["segments"])

        # 未収束・0cue・録画所有不一致はいずれも 409
        _, gen_open, _ = _seed_segment(engine, recording, session_id="d" * 32, segment_id="e" * 32, srt_text=SAMPLE_SRT, ended=False)
        assert client.post(f"/api/v1/segments/{'e' * 32}/ass", json={"speech_generation": gen_open, "cue_ids": [1]}, headers=headers).status_code == 409

        _, gen_empty, _ = _seed_segment(engine, recording, session_id="f" * 32, segment_id="1" * 32, srt_text="")
        assert client.post(f"/api/v1/segments/{'1' * 32}/ass", json={"speech_generation": gen_empty, "cue_ids": [1]}, headers=headers).status_code == 409

        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "b" * 32).values(file_id="999999"))
        assert client.post(url, json={"speech_generation": gen, "cue_ids": [1]}, headers=headers).status_code == 409
    finally:
        engine.dispose()


def test_extended_ass_conflict_matrix_priority_and_recovery(tmp_path, monkeypatch):
    service, engine, recording = _make_service(tmp_path, 18243)
    try:
        video, gen, bid = _seed_segment(
            engine, recording, session_id="a" * 32, segment_id="b" * 32, segment_no=1,
            srt_text=SAMPLE_SRT, speech_state="failed",
        )
        _, gen2, _ = _seed_segment(
            engine, recording, session_id="a" * 32, segment_id="c" * 32, segment_no=2,
            srt_text=SAMPLE_SRT, speech_state="completed", broadcast_id=bid,
        )
        # 別セッションの failed 音声（retry-failed で拾われる側）
        _seed_segment(
            engine, recording, session_id="9" * 32, segment_id="8" * 32, segment_no=1,
            srt_text=SAMPLE_SRT, speech_state="failed",
        )
        client = TestClient(service.app, base_url="http://127.0.0.1:18243")
        headers = {"X-CSRF-Token": service.csrf}

        # 拡張ASSを pending にする（前回正常版がある失敗音声SRTからの受付も仕様上許可）
        accepted = client.post(
            f"/api/v1/segments/{'b' * 32}/ass",
            json={"speech_generation": gen, "cue_ids": [1, 3]},
            headers=headers,
        )
        assert accepted.status_code == 202

        # 競合マトリクス全検証
        # 1) comment-srt（同セッションの自区間・兄弟区間とも 409）
        assert client.post(f"/api/v1/segments/{'b' * 32}/comment-srt", json={}, headers=headers).status_code == 409
        assert client.post(f"/api/v1/segments/{'c' * 32}/comment-srt", json={}, headers=headers).status_code == 409
        # 2) speech（当該区間 409）
        assert client.post(f"/api/v1/segments/{'b' * 32}/speech", headers=headers).status_code == 409
        # 3) retry-failed（拡張ASS pending の b*32 はスキップ、別セッション 8*32 は投入）
        retry = client.post("/api/v1/speech/retry-failed", headers=headers)
        assert retry.status_code == 202
        assert retry.json()["queued"] == 1
        # 4) ass（単一ASSが待機中のため 409）
        assert client.post(f"/api/v1/segments/{'b' * 32}/ass", headers=headers).status_code == 409
        # 5) DELETE /api/v1/sessions/{id}（409）
        assert client.delete(f"/api/v1/sessions/{'a' * 32}", headers=headers).status_code == 409
        # 6) StorageMigrator._plan（Skip）
        with pytest.raises(Skip, match="進行中"):
            _plan(engine, service.target.control, recording, 0, "a" * 32, set())

        # 起動時回収（pending / running -> failed、前回正常版は保護）
        pub_path = str(video.with_name("b.ass"))
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "b" * 32).values(ass_kind="extended", ass_path=pub_path))
        recovered = service.subtitles._recover_interrupted_extended_ass("中断テスト")
        assert recovered == 1
        with engine.connect() as conn:
            row = conn.execute(segments.select().where(segments.c.id == "b" * 32)).first()
            assert row.ass_state == "failed"
            assert row.ass_path == pub_path

        # 入力更新連動：コメント同期更新成功で ass_needs_regen = True（拡張ASSは標準で上書きしない）
        with engine.begin() as conn:
            conn.execute(
                comments.insert().values(
                    session_id="a" * 32, event_id="ev1",
                    posted_at=datetime(2026, 12, 4, 0, 0, 5, tzinfo=UTC).isoformat(),
                    received_at=datetime(2026, 12, 4, 0, 0, 5, tzinfo=UTC).isoformat(),
                    author="user1", body="hello",
                    saved_at=datetime(2026, 12, 4, 0, 0, 5, tzinfo=UTC).isoformat(),
                )
            )
        with monkeypatch.context() as mp:
            mp.setattr(service.subtitles, "run_ass_for_segment", lambda _seg_id: {"segment_id": _seg_id, "ass_state": "completed"})
            cmt_res = client.post(f"/api/v1/segments/{'b' * 32}/comment-sync", json={"sync_offset_ms": 5}, headers=headers)
        assert cmt_res.status_code == 200
        with engine.connect() as conn:
            assert conn.scalar(sa.select(segments.c.ass_needs_regen).where(segments.c.id == "b" * 32)) is True

        # 優先キュー＆processing_active（extended_ass が speech より先に動き、running中は health.processing_active=True）
        order: list[str] = []
        entered = threading.Event()
        release = threading.Event()

        def fake_ext(seg_id, attempt_id, snapshot, allow_partial):
            order.append(f"ext:{seg_id}")
            entered.set()
            release.wait(5.0)
            return {"state": "completed"}

        def fake_speech(seg_id):
            order.append(f"speech:{seg_id}")

        service.subtitles.extended_ass_fn = fake_ext
        service.subtitles._start_speech_or_wait = fake_speech
        # キューを空にして順序確認
        while not service.subtitles._queue.empty():
            service.subtitles._queue.get_nowait()
        service.subtitles._queued.clear()

        # 先に speech を入れ、後から extended_ass を要求する
        service.subtitles._enqueue("speech", "8" * 32)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "c" * 32).values(srt_state="valid"))
        req = service.subtitles.request_extended_ass("c" * 32, speech_generation_id=gen2, cue_ids=[1, 3])
        assert req["state"] == "pending"

        # ワーカーを起動（start() の回収を通さず直接スレッド実行して投入済みキューを処理）
        worker = threading.Thread(target=service.subtitles._worker, daemon=True)
        worker.start()
        try:
            assert entered.wait(5.0)
            health = client.get("/api/v1/health").json()
            assert health["processing_active"] is True
            release.set()
            deadline = time.monotonic() + 5.0
            while len(order) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert order == [f"ext:{'c' * 32}", f"speech:{'8' * 32}"]
        finally:
            service.subtitles.stop(timeout=2.0)
            worker.join(timeout=2.0)
    finally:
        engine.dispose()


def test_viewer_html_shows_published_vs_attempt_and_partial_overwrite_ui(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18244)
    try:
        video, gen, _ = _seed_segment(
            engine,
            recording,
            srt_text=SAMPLE_SRT,
            extra_seg={
                "ass_kind": "extended",
                "ass_attempt_kind": "extended",
                "ass_path": str(recording / "b.ass"),
                "ass_partial": False,
                "ass_last_good_at": datetime(2026, 12, 4, 0, 5, tzinfo=UTC).isoformat(),
                "ass_published_snapshot_json": json.dumps({"cue_ids": [1, 3], "speech_generation": "1-1"}),
                "ass_needs_regen": True,
                "ass_state": "partial",
                "ass_attempt_id": "1" * 32,
                "ass_error": "参照サンプル cue#2 に混線疑い",
                "ass_attempt_snapshot_json": json.dumps({"cue_ids": [2, 4], "speech_generation": "1-1"}),
                "ass_allow_partial_overwrite": False,
                "ass_updated_at": datetime(2026, 12, 4, 0, 10, tzinfo=UTC).isoformat(),
            },
        )
        assert video.is_file()
        client = TestClient(service.app, base_url="http://127.0.0.1:18244")
        # 拡張ASSの作業は「仕上げる」の拡張ASSの手順（Z3、2026-12-17）
        url = f"/recordings/{'a' * 32}/timeline?seg={'b' * 32}&mode=finish&step=ext"
        html = client.get(url).text
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))

        # 順序（録画のタブ → ツールバー → 時系列 → 作業パネル（手順の一覧に時刻補正を含む））
        assert html.index('aria-label="録画の表示"') < html.index('class="cmd filters"') < html.index('id="tl-list"') < html.index('id="work"') < html.index('aria-label="仕上げの手順"')
        # 公開済み版（cue#1, cue#3）と最新試行（cue#2, cue#4）の分離表示・完全版保護
        # 完全版を保護して未公開のときは、作業パネルに公開中の版と試行を並べる
        assert "拡張ASS 公開・完全版・旧版" in text
        assert "公開中： 完全版（12/04 09:05:00）参照 cue#1・cue#3" in text
        assert "最新の試行： 部分結果（12/04 09:10:00） 参照 cue#2・cue#4" in text
        assert "既存の完全版を保護しているため未公開" in text
        # ファイルを照合できなくても、拡張ASS表示は公開版の区分と参照サンプルを示す
        viewer = client.get(url + "&view=extended").text
        summary = viewer.split('class="extsum"')[1].split("</section>")[0]
        assert "完全版" in summary and "cue#1・cue#3" in summary and "入力した文字起こし" not in summary
        assert "区間1の完全版を部分結果で上書き" in html
        assert 'data-ext-protected-complete="1"' in html
        # 30秒超 cue#6 はサンプル対象外（選択欄を無効にし、理由を印で示す）
        assert re.search(r'<input type="checkbox"[^>]*data-cue="6"[^>]*disabled', html) and "30秒より長い" in html
        # サーバー算出の重複フラグ属性
        assert re.search(r'data-cue="1"[^>]*data-overlaps="1"', html)

        # 0cue 時の再生成不可表示（公開済み拡張ASSは保持）
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "b" * 32).values(
                speech_state="empty", transcript_json="[]", transcript_generation="1-1", speech_path=None, speech_volume_id=None, speech_file_id=None,
            ))
        empty_html = client.get(url).text
        assert 'data-ext-cannot-reason="発話が0件のため再生成できません"' in empty_html
    finally:
        engine.dispose()


def _restore_attrs(html: str) -> tuple[list[dict], str]:
    import html as html_lib
    import re

    raw = re.search(r"data-restore-samples='([^']*)'", html).group(1)
    stale = re.search(r'data-restore-stale="([\d,]*)"', html).group(1)
    return json.loads(html_lib.unescape(raw)), stale


def _restore_html(tmp_path, port, snapshot, state="completed"):
    service, engine, recording = _make_service(tmp_path, port)
    _, gen, _ = _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
    snapshot = {key: (gen if value == "CURRENT" else value) for key, value in snapshot.items()}
    with engine.begin() as conn:
        conn.execute(segments.update().where(segments.c.id == "b" * 32).values(
            ass_state=state, ass_attempt_kind="extended", ass_attempt_snapshot_json=json.dumps(snapshot),
        ))
    client = TestClient(service.app, base_url=f"http://127.0.0.1:{port}")
    return engine, client.get(f"/recordings/{'a' * 32}/timeline?seg={'b' * 32}").text


def test_viewer_passes_latest_attempt_samples_when_generation_matches(tmp_path):
    snap = {
        "speech_generation": "CURRENT", "cue_ids": [2, 1],
        "samples": [
            {"cue_id": 2, "start_ms": 0, "end_ms": 1, "duration_ms": 1},
            {"cue_id": 1, "start_ms": 0, "end_ms": 1, "duration_ms": 1},
            {"cue_id": 3, "segment_no": 2, "start_ms": 0, "end_ms": 1, "duration_ms": 1},
        ],
    }
    engine, html = _restore_html(tmp_path, 18245, snap)
    try:
        items, stale = _restore_attrs(html)
        # 別区間のサンプル（segment_no あり）は入れず、cue番号順に並ぶ
        assert [item["cue_id"] for item in items] == [1, 2]
        assert stale == ""
        assert {"start_label", "end_label", "duration_ms", "overlaps", "short", "excerpt"} <= set(items[0])
    finally:
        engine.dispose()


def test_viewer_does_not_restore_samples_of_other_generation(tmp_path):
    engine, html = _restore_html(tmp_path, 18246, {"speech_generation": "9-9", "cue_ids": [1, 2]})
    try:
        items, stale = _restore_attrs(html)
        assert items == [] and stale == "1"  # 区間1の世代が違う
    finally:
        engine.dispose()


def test_viewer_without_attempt_samples_restores_nothing(tmp_path):
    engine, html = _restore_html(tmp_path, 18247, {"speech_generation": "CURRENT", "cue_ids": []}, state="none")
    try:
        assert _restore_attrs(html) == ([], "")
    finally:
        engine.dispose()


def test_app_js_prefers_tab_store_and_respects_cleared_mark():
    from pathlib import Path

    js = (Path(__file__).parents[1] / "src/live_recorder_windows/webui/static/app/js/pages/timeline.js").read_text(encoding="utf-8")
    body = js.split("function assSamples(m)", 1)[1].split("function voiceSamples", 1)[0]
    # 保存した選択（stored）が無いときだけ公開版から復元し、空にした印があれば復元しない
    assert body.index("if (!stored") < body.index('store.get(clearedKey(m)) === "1"') < body.index("m.restoreItems")
    assert "const kept = stored.items.filter(current)" in body
