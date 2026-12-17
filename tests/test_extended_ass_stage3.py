"""拡張ASS 段階3（ModelManager ONNX・本実行・安全公開・保全・ログ・5画面統合）の統合テスト。"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows.capture import _output_occupied
from live_recorder_windows.database import broadcasts, collection_gaps, comments, open_database, segments, sessions
from live_recorder_windows.extended_ass_view import parse_extended_ass
from live_recorder_windows.files import file_identity
from live_recorder_windows.gpu_idle import GpuSample
from live_recorder_windows.logs import read_logs
from live_recorder_windows.maintenance import StorageReconciler, delete_archive
from live_recorder_windows.media import MediaTools, media_filename
from live_recorder_windows.migration import StorageMigrator
from live_recorder_windows.models import ALLOWED_MODELS, EXTENDED_ASS_REQUIRED_MODELS, ModelManager
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service
from live_recorder_windows.subtitles import parse_srt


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


def _install_fake_ready_models(models: ModelManager, speech_model: str = "large-v3") -> None:
    """テスト用に Whisper + ONNX 2モデルの manifest と必須ファイルを配置する。"""
    for name in (speech_model, *EXTENDED_ASS_REQUIRED_MODELS):
        meta = ALLOWED_MODELS[name]
        base = models.model_path(name)
        base.mkdir(parents=True, exist_ok=True)
        for rel in meta["required_files"]:
            fp = base / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(b"stub-model-data")
        manifest = {
            "model": name,
            "purpose": meta["purpose"],
            "repo_id": meta["repo_id"],
            "revision": meta.get("pinned_revision", "testrev"),
            "complete": True,
            "completed_at": datetime.now(UTC).isoformat(),
            "required_files": list(meta["required_files"]),
        }
        (base / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _make_tiny_mp4(path: Path) -> None:
    tools = MediaTools.resolve()
    subprocess.run(
        [
            str(tools.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=2:size=320x180:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
        timeout=60,
    )


def _seed_recording(
    engine, recording: Path, *, session_id: str = "a" * 32, segment_id: str = "b" * 32,
    srt_state: str = "valid", real_mp4: bool = False,
):
    start = datetime(2026, 12, 4, 1, 0, tzinfo=UTC)
    folder = recording / "streamer-s3" / "2026-12-04"
    folder.mkdir(parents=True, exist_ok=True)
    video = folder / f"{segment_id}.mp4"
    if real_mp4:
        _make_tiny_mp4(video)
    else:
        video.write_bytes(b"stub-mp4")
    srt = folder / f"{segment_id}_speech.srt"
    srt.write_text(
        "1\n00:00:00,200 --> 00:00:01,200\nテスト発話1\n\n"
        "2\n00:00:01,300 --> 00:00:01,900\nテスト発話2\n",
        encoding="utf-8",
    )
    vid_id, srt_id = file_identity(video), file_identity(srt)
    with engine.begin() as conn:
        bid = int(
            conn.execute(
                broadcasts.insert().values(
                    platform="twitcasting", external_id=f"ext-{session_id}",
                    account="streamer-s3", title="stage3",
                )
            ).inserted_primary_key[0]
        )
        conn.execute(
            sessions.insert().values(
                id=session_id, broadcast_id=bid, started_at=start.isoformat(),
                ended_at=(start + timedelta(seconds=10)).isoformat(),
                converged_at=(start + timedelta(seconds=10)).isoformat(),
                recording_state="valid", comment_state="complete", mode="instant",
                naming_directory=str(folder), naming_stem=segment_id,
            )
        )
        conn.execute(
            segments.insert().values(
                id=segment_id, session_id=session_id, state="valid",
                temporary_path=str(video.with_suffix(".part")),
                path=str(video), volume_id=str(vid_id[0]), file_id=str(vid_id[1]),
                duration_ms=2000, started_at=start.isoformat(), sync_method="first_write_observed",
                size_bytes=video.stat().st_size, raw_retained=False, segment_no=1,
                srt_state=srt_state, speech_state="completed", ass_state="completed",
                speech_path=str(srt), speech_volume_id=str(srt_id[0]), speech_file_id=str(srt_id[1]),
                transcript_json=json.dumps(parse_srt(srt)), transcript_generation=f"{srt_id[0]}-{srt_id[1]}",
                speech_cue_count=2,
            )
        )
        conn.execute(
            comments.insert().values(
                session_id=session_id, event_id="c1",
                posted_at=(start + timedelta(milliseconds=500)).isoformat(),
                received_at=(start + timedelta(milliseconds=500)).isoformat(),
                author="視聴者1", author_name="視聴者1", author_id="u1",
                body="テストコメント", saved_at=start.isoformat(),
            )
        )
        conn.execute(
            collection_gaps.insert().values(
                session_id=session_id, job_kind="comment", gap_kind="confirmed",
                started_at=start.isoformat(), ended_at=None, reason="reconnect",
                created_at=start.isoformat(),
            )
        )
    return video, f"{srt_id[0]}-{srt_id[1]}"


def test_model_manager_onnx_sha256_and_purpose_separated_on_ready(tmp_path, monkeypatch):
    service, engine, _ = _make_service(tmp_path, 18310)
    try:
        ready_calls: list[str] = []
        service.models.allow_download = True
        orig_on_ready = service.models.on_ready

        def spy_on_ready(name: str):
            ready_calls.append(name)
            if orig_on_ready:
                orig_on_ready(name)

        service.models.on_ready = spy_on_ready

        # 1) SHA-256 不一致なら失敗・ステージング破棄
        def bad_dl(_repo, staging: Path, _token):
            fp = staging / "onnx" / "model.onnx"
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(b"corrupted-onnx")
            return "rev-bad"

        service.models.download_fn = bad_dl
        service.models._run_download("pyannote-seg-3")
        info = next(m for m in service.models.list_models() if m["name"] == "pyannote-seg-3")
        assert info["state"] == "failed" and "SHA-256" in (info["error"] or "")
        assert not service.models.is_ready("pyannote-seg-3")

        # 2) SHA-256 一致で確定（拡張ASSモデル完了では speech blocked 解放を呼ばない）
        release_calls: list[int] = []
        monkeypatch.setattr(service.subtitles, "release_environment_blocked", lambda: release_calls.append(1) or 0)
        good_bytes = b"valid-onnx-payload"
        good_sha = hashlib.sha256(good_bytes).hexdigest()
        monkeypatch.setitem(ALLOWED_MODELS["pyannote-seg-3"]["sha256"], "onnx/model.onnx", good_sha)

        def good_dl(_repo, staging: Path, _token):
            fp = staging / "onnx" / "model.onnx"
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(good_bytes)
            return ALLOWED_MODELS["pyannote-seg-3"]["pinned_revision"]

        service.models.download_fn = good_dl
        service.models._run_download("pyannote-seg-3")
        assert service.models.is_ready("pyannote-seg-3")
        assert service.models.model_file_path("pyannote-seg-3").is_file()
        assert ready_calls == ["pyannote-seg-3"]
        assert release_calls == []  # 拡張ASSモデル取得完了で自動再投入しない！
    finally:
        engine.dispose()


def test_extended_ass_publish_protection_guards_and_temp_cleanup(tmp_path, monkeypatch):
    service, engine, recording = _make_service(tmp_path, 18311)
    try:
        video, gen = _seed_recording(engine, recording, srt_state="valid")
        _install_fake_ready_models(service.models)

        # 残置一時ディレクトリの起動時清掃
        orphan = service.state_dir / ".extended-ass-orphan"
        orphan.mkdir(parents=True, exist_ok=True)
        (orphan / "tmp.wav").write_bytes(b"123")
        assert service.subtitles._cleanup_orphan_temp_dirs() >= 1
        assert not orphan.exists()

        # GPUビジー時は遅延再確認へ登録（recover_pending へ載せない）
        service.settings["subtitles"]["speech"]["speech_device"] = "cuda"
        service.subtitles._cuda_block = lambda: None
        service.subtitles._gpu_occupancy = lambda: GpuSample(
            observable=True, gpu_util=85, encoder_util=0, decoder_util=0, memory_used_mib=9000, memory_total_mib=10000,
        )
        service.subtitles.request_extended_ass("b" * 32, speech_generation_id=gen, cue_ids=[1])
        res_wait = service.subtitles._run_extended_ass_for_segment("b" * 32)
        assert res_wait["ass_state"] == "pending"
        assert "b" * 32 in service.subtitles._deferred_extended_ass
        service.subtitles._deferred_extended_ass["b" * 32] = time.monotonic() - 1.0
        assert service.subtitles._requeue_deferred_extended_ass() == 1

        # CUDA 不在 -> blocked
        service.subtitles._cuda_block = lambda: "absent"
        res_absent = service.subtitles._run_extended_ass_for_segment("b" * 32)
        assert res_absent["ass_state"] == "blocked"

        # CPU へ戻し、空き容量不足 -> failed
        service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
        service.subtitles.request_extended_ass("b" * 32, speech_generation_id=gen, cue_ids=[1])
        with monkeypatch.context() as mp:
            mp.setattr("live_recorder_windows.subtitles.shutil.disk_usage", lambda _p: type("U", (), {"free": 10})())
            res_disk = service.subtitles._run_extended_ass_for_segment("b" * 32)
            assert res_disk["ass_state"] == "failed" and "空き容量" in res_disk["error"]

        # 正常完了・ファイル公開（モックワーカー結果）
        with engine.begin() as conn:
            row = conn.execute(segments.select().where(segments.c.id == "b" * 32)).one()
            transcript = json.loads(row.transcript_json)
            transcript[0].update(
                avg_logprob=-0.82, timing_source="segment", quality_flags=["alignment_miss"],
                no_speech_prob=0.1, compression_ratio=1.0, words=[[200, 1200, "テスト発話1"]],
            )
            conn.execute(segments.update().where(segments.c.id == row.id).values(transcript_json=json.dumps(transcript)))

        def ok_worker(_video_path, _req):
            # 発話の付帯情報は拡張ASSの推論子へ渡さない
            assert all(set(cue) <= {"index", "start_ms", "end_ms", "text", "avg_logprob", "no_speech_prob", "words"} for cue in _req["standard_cues"])
            return "ok", {
                "standard_events": [
                    {"cue_id": 1, "start_ms": 200, "end_ms": 1200, "text": "テスト発話1", "speaker_role": "target_sample", "speaker_id": "T01"},
                    {"cue_id": 2, "start_ms": 1300, "end_ms": 1900, "text": "テスト発話2", "speaker_role": "target_candidate", "speaker_id": "T01"},
                ],
                "recovered_events": [
                    {"start_ms": 50, "end_ms": 180, "text": "補完発話", "speaker_role": "other",
                     "speaker_id": "S01", "avg_logprob": -0.3},
                ],
                "sample_quality_issues": [],
                "reasr_error": None,
            }, ""

        service.subtitles.extended_ass_worker_fn = ok_worker
        service.subtitles.request_extended_ass("b" * 32, speech_generation_id=gen, cue_ids=[1])
        res_ok = service.subtitles._run_extended_ass_for_segment("b" * 32)
        assert res_ok["ass_state"] == "completed"
        ext_file = video.with_name(video.stem + ".ass")  # 拡張ASSは動画と同名
        assert ext_file.is_file()
        content = ext_file.read_text(encoding="utf-8-sig")
        speech_effects = {cols[-1]: cols[-2] for line in content.splitlines()
                          if line.startswith("Dialogue: ") and ",Speech," in line
                          for cols in [line.split(",", 9)]}
        assert "asr_lp=-0.82" in speech_effects["テスト発話1"]
        assert "asr_lp=" not in speech_effects["テスト発話2"]
        assert "asr_lp=-0.30" in speech_effects["補完発話"]
        assert "T01:sample" in content and "T01:cand" in content and "S01:cand" in content
        assert "テストコメント" in content and "collection_gap" in content
        first_id = file_identity(ext_file)

        # 既存完全版保護：今回 partial & allow_partial_overwrite=False -> ファイルを上書きせず保護
        def partial_worker(_video_path, _req):
            return "ok", {
                "standard_events": [
                    {"cue_id": 1, "start_ms": 200, "end_ms": 1200, "text": "テスト発話1", "speaker_role": "unknown", "sample_flagged": True, "speaker_quality": "uncertain"},
                    {"cue_id": 2, "start_ms": 1300, "end_ms": 1900, "text": "テスト発話2", "speaker_role": "unknown"},
                ],
                "recovered_events": [],
                "sample_quality_issues": [{"cue_id": 1, "kind": "mismatch", "reason": "別話者混入"}],
                "reasr_error": None,
            }, ""

        service.subtitles.extended_ass_worker_fn = partial_worker
        service.subtitles.request_extended_ass("b" * 32, speech_generation_id=gen, cue_ids=[1], allow_partial_overwrite=False)
        res_prot = service.subtitles._run_extended_ass_for_segment("b" * 32)
        assert res_prot["ass_state"] == "partial" and res_prot.get("preserved_complete") is True
        assert file_identity(ext_file) == first_id  # 完全版ファイルは無傷！

        # 明示上書き許可（allow_partial_overwrite=True）-> 安全置換公開
        service.subtitles.request_extended_ass("b" * 32, speech_generation_id=gen, cue_ids=[1], allow_partial_overwrite=True)
        res_over = service.subtitles._run_extended_ass_for_segment("b" * 32)
        assert res_over["ass_state"] == "partial"
        assert "sample_quality_issues=cue#1:別話者混入 handling=target_candidates_suppressed" in ext_file.read_text(encoding="utf-8-sig")

        # 異常サンプルを参照から外して判定できた場合は完全版とし、除外をヘッダーに残す
        def excluded_worker(_video_path, _req):
            out = ok_worker(_video_path, _req)[1]
            out["sample_quality_issues"] = [{"cue_id": 3, "kind": "mismatch", "reason": "声の一致度が低い"}]
            out["sample_excluded_ids"] = [3]
            out["target_suppressed"] = False
            return "ok", out, ""

        service.subtitles.extended_ass_worker_fn = excluded_worker
        service.subtitles.request_extended_ass("b" * 32, speech_generation_id=gen, cue_ids=[1])
        res_excl = service.subtitles._run_extended_ass_for_segment("b" * 32)
        assert res_excl["ass_state"] == "completed"
        excl_text = ext_file.read_text(encoding="utf-8-sig")
        assert "result_kind=completed partial_reasons=none" in excl_text
        assert "sample_quality_issues=cue#3:声の一致度が低い handling=excluded_from_reference" in excl_text
        assert parse_extended_ass(excl_text)["header"]["sample_excluded"] == "cue#3:声の一致度が低い"

        # 公開直前に同期条件が変わったら公開中止（前回正常版保護で failed）
        def mutating_worker(_video_path, _req):
            with engine.begin() as conn:
                conn.execute(segments.update().where(segments.c.id == "b" * 32).values(sync_offset_ms=500))
            return ok_worker(_video_path, _req)

        service.subtitles.extended_ass_worker_fn = mutating_worker
        service.subtitles.request_extended_ass("b" * 32, speech_generation_id=gen, cue_ids=[1])
        res_race = service.subtitles._run_extended_ass_for_segment("b" * 32)
        assert res_race["ass_state"] == "failed" and "変更された" in res_race["error"]
    finally:
        engine.dispose()


def test_preservation_migration_reconciler_logs_and_5_ui_screens(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18312)
    try:
        video, gen = _seed_recording(engine, recording, srt_state="unexported")
        _install_fake_ready_models(service.models)
        ext_file = video.with_name(video.stem + ".ass")
        ext_file.write_text("\ufeff[Script Info]\n; stub\n", encoding="utf-8")
        ext_id = file_identity(ext_file)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "b" * 32).values(
                ass_kind="extended",
                ass_attempt_kind="extended",
                ass_path=str(ext_file),
                ass_volume_id=str(ext_id[0]),
                ass_file_id=str(ext_id[1]),
                ass_partial=False,
                ass_last_good_path=str(ext_file),
                ass_last_good_at=datetime.now(UTC).isoformat(),
                ass_state="failed",
                ass_error="テスト拡張ASS失敗ログ",
                ass_updated_at=datetime.now(UTC).isoformat(),
                ass_needs_regen=True,
            ))

        # 1) media_filename 13文字予約 & _output_occupied 衝突検出
        assert _output_occupied(video.parent, video.name) is True
        only_ext_dir = tmp_path / "occ"
        only_ext_dir.mkdir()
        (only_ext_dir / "x_extended.ass").write_text("x", encoding="utf-8")
        assert _output_occupied(only_ext_dir, "x.mp4") is True
        long_folder = Path("C:/rec") / ("d" * 160)
        fn = media_filename("tiktok", "alice", "20261204_110000", "あ" * 100, folder=long_folder)
        assert len(str(long_folder / (fn[:-4] + "_extended.ass"))) <= 245

        # 2) 容量集計（recorder.totals & web.dashboard_diagnostics）
        assert service.recorder.totals()["managed_bytes"] >= video.stat().st_size + ext_file.stat().st_size

        # 3) ログ台帳：拡張ASS失敗が「音声認識」ソース（origin="speech"）へ統合される
        entries, total, _files, _rep = read_logs(
            service.state_dir, origin="speech", data_dir=service.data_dir,
        )
        assert total >= 1 and any("拡張ASS（failed）" in e["message"] for e in entries)

        # 4) ストレージ照合（StorageReconciler）が _extended.ass を管理ファイルとして正常認識
        rec = StorageReconciler(engine, service.settings, recording, service.instance_id, service.recorder, service.events)
        rec.start()
        deadline = time.monotonic() + 10.0
        while (rec_res := rec.latest()) and rec_res["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert rec_res["state"] == "completed" and rec_res["anomaly_total"] == 0

        # 5) 画面のHTML確認（録画一覧の「問題あり」・/recordings/{id}・/settings・/system）
        client = TestClient(service.app, base_url="http://127.0.0.1:18312")
        need_page = client.get("/recordings?need=attention")
        assert need_page.status_code == 200
        assert f'id="recording-{"a" * 32}"' in need_page.text and "ASS：" in need_page.text
        assert f'id="recording-{"a" * 32}"' not in client.get("/recordings?need=active").text
        assert client.get("/recordings?need=bogus").status_code == 422
        assert client.get("/subtitles?extended_ass=failed").status_code == 404

        rec_page = client.get(f"/recordings/{'a' * 32}")
        assert rec_page.status_code == 200
        assert 'id="files-title"' in rec_page.text and "ASS" in rec_page.text and "拡張" in rec_page.text and ext_file.name in rec_page.text and "テスト拡張ASS失敗ログ" in rec_page.text and "再生成が必要" in rec_page.text
        # SRTの2段目には実際のファイル名か「未出力」を出す。
        with engine.connect() as conn:
            speech_path = conn.execute(sa.select(segments.c.speech_path).where(segments.c.id == "b" * 32)).scalar_one()
        # 「区間と成果物」の表：行が成果物、セルの下段がファイル名（2026-12-15 AB 共通）
        def matrix_row(label):
            return rec_page.text.split(f'<th scope="row">{label}</th>')[1].split("</tr>")[0]
        srt = matrix_row("SRT")  # 1行にコメントと発話の状態、出力済みならファイル名を添える
        name = Path(speech_path).name
        assert srt.index("<small>コメント</small>") < srt.index("未出力") < srt.index("<small>発話</small>") < srt.index(f'<small class="fn" title="{name}">{name}</small>')
        assert matrix_row("ASS").count('class="fn"') == 1

        set_page = client.get("/settings")
        assert set_page.status_code == 200
        assert "pyannote-seg-3" in set_page.text and "wespeaker-resnet34-lm" in set_page.text
        assert '<h4 class="sub-h">拡張ASS（話者の推定）</h4>' in set_page.text and 'data-model="pyannote-seg-3"' in set_page.text  # 音声字幕の「モデル」の中

        sys_page = client.get("/system")
        assert sys_page.status_code == 200
        assert '<th scope="row">拡張ASS<small>話者モデル 2 / 2 取得済み</small></th>' in sys_page.text

        # 6) 保存先移行（StorageMigrator）が _extended.ass も一緒に移行する
        new_root = tmp_path / "new_recordings"
        new_root.mkdir()
        service.settings["paths"]["recording_root"] = str(new_root)
        migrator = StorageMigrator(engine, service.target.control, service.settings, service.recorder, service.events, lambda: new_root)
        migrator.start()
        deadline = time.monotonic() + 10.0
        while (mig_res := migrator.latest()) and mig_res["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert mig_res["migrated"] == 1
        with engine.connect() as conn:
            moved_ext = Path(conn.scalar(sa.select(segments.c.ass_path).where(segments.c.id == "b" * 32)))
        assert moved_ext.is_file() and moved_ext.is_relative_to(new_root) and not ext_file.exists()

        # 7) アーカイブ削除（delete_archive）が _extended.ass も確実に削除する
        del_res = delete_archive(engine, service.target.control, "a" * 32, active_session_ids=set())
        assert del_res["removed_files"] >= 3
        assert not moved_ext.exists()
    finally:
        engine.dispose()


def test_extended_ass_review_fixes_security_concurrency_and_header_consistency(tmp_path, monkeypatch):
    """独立レビュー指摘 EA-R1〜EA-R4・EA-R7 の境界条件回帰テスト。"""
    service, engine, recording = _make_service(tmp_path, 18313)
    try:
        video, gen = _seed_recording(engine, recording, srt_state="held")
        _install_fake_ready_models(service.models)
        service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
        seg_id = "b" * 32
        ext_file = video.with_name(video.stem + ".ass")

        with engine.connect() as conn:
            saved_start = conn.scalar(sa.select(segments.c.started_at).where(segments.c.id == seg_id))
        # 同期基準が取得できない場合はコメント未収録の部分結果として扱う。
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == seg_id).values(started_at=None))
        def ok_worker(_video_path, _req):
            # 発話の付帯情報は拡張ASSの推論子へ渡さない
            assert all(set(cue) <= {"index", "start_ms", "end_ms", "text", "avg_logprob", "no_speech_prob", "words"} for cue in _req["standard_cues"])
            return "ok", {
                "standard_events": [
                    {"cue_id": 1, "start_ms": 200, "end_ms": 1200, "text": "テスト発話1", "speaker_role": "target_sample", "speaker_id": "T01"},
                    {"cue_id": 2, "start_ms": 1300, "end_ms": 1900, "text": "テスト発話2", "speaker_role": "target_candidate", "speaker_id": "T01"},
                ],
                "recovered_events": [],
                "sample_quality_issues": [],
                "reasr_error": None,
            }, ""

        service.subtitles.extended_ass_worker_fn = ok_worker
        service.subtitles.request_extended_ass(seg_id, speech_generation_id=gen, cue_ids=[1])
        res_r7 = service.subtitles._run_extended_ass_for_segment(seg_id)
        assert res_r7["ass_state"] == "partial"
        header_text = ext_file.read_text(encoding="utf-8-sig")
        assert "; comment_counts received_fallback=0 outside=0 gap_excluded=0" in header_text
        assert "テストコメント" not in header_text

        # EA-R1 (a): ワーカー実行中に stop() が立ったら公開せず failed
        ext_file.unlink()
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == seg_id).values(
                srt_state="valid", started_at=saved_start,
                ass_kind=None, ass_path=None, ass_volume_id=None, ass_file_id=None,
            ))

        def stop_midway_worker(_video_path, _req):
            service.subtitles._stop.set()
            return ok_worker(_video_path, _req)

        service.subtitles.extended_ass_worker_fn = stop_midway_worker
        service.subtitles.request_extended_ass(seg_id, speech_generation_id=gen, cue_ids=[1])
        res_r1a = service.subtitles._run_extended_ass_for_segment(seg_id)
        assert res_r1a["ass_state"] == "failed"
        assert not ext_file.exists()
        service.subtitles._stop.clear()

        # EA-R1 (b): ワーカー実行中にDB側が中断 failed へ確定済みなら公開もDB上書きもしない
        def db_interrupted_worker(_video_path, _req):
            with engine.begin() as conn:
                conn.execute(segments.update().where(segments.c.id == seg_id).values(
                    ass_state="failed", ass_error="中断確定済み",
                ))
            return ok_worker(_video_path, _req)

        service.subtitles.extended_ass_worker_fn = db_interrupted_worker
        service.subtitles.request_extended_ass(seg_id, speech_generation_id=gen, cue_ids=[1])
        res_r1b = service.subtitles._run_extended_ass_for_segment(seg_id)
        assert res_r1b["ass_state"] == "failed"
        assert not ext_file.exists()
        with engine.connect() as conn:
            row_r1b = conn.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
            assert row_r1b.ass_state == "failed" and row_r1b.ass_error == "中断確定済み"

        # EA-R2: 受付後に録画実体が別ファイルへ差し替わったら、抽出・ワーカー起動前に failed
        worker_called: list[int] = []
        service.subtitles.extended_ass_worker_fn = lambda _vp, _req: (worker_called.append(1) or ok_worker(_vp, _req))
        service.subtitles.request_extended_ass(seg_id, speech_generation_id=gen, cue_ids=[1])
        video.unlink()
        video.write_bytes(b"replaced-external-file")
        res_r2 = service.subtitles._run_extended_ass_for_segment(seg_id)
        assert res_r2["ass_state"] == "failed" and "所有" in (res_r2.get("error") or "")
        assert worker_called == []
        # 以降の検証のため動画の所有IDを同期
        new_vid = file_identity(video)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == seg_id).values(
                volume_id=str(new_vid[0]), file_id=str(new_vid[1]),
            ))

        # EA-R4: 拡張ASS pending 中は release_environment_blocked() と run_speech_for_segment() が音声SRTを再開しない
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == seg_id).values(
                speech_state="blocked",
                speech_error="モデル large-v3 が未取得です",
            ))
        service.subtitles.request_extended_ass(seg_id, speech_generation_id=gen, cue_ids=[1])
        assert service.subtitles.release_environment_blocked() == 0
        speech_res = service.subtitles.run_speech_for_segment(seg_id)
        assert speech_res["speech_state"] == "blocked"
        with engine.connect() as conn:
            assert conn.scalar(sa.select(segments.c.speech_state).where(segments.c.id == seg_id)) == "blocked"

        # EA-R3: 動的待機タイムアウト短縮・割込み耐性・stop() 時クリア
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == seg_id).values(ass_state="completed", ass_attempt_kind="standard"))
        service.settings["subtitles"]["speech"]["speech_device"] = "cuda"
        service.subtitles.request_extended_ass(seg_id, speech_generation_id=gen, cue_ids=[1])
        service.subtitles._deferred_extended_ass[seg_id] = time.monotonic() + 1.5
        assert 0.1 <= service.subtitles._next_queue_timeout() <= 2.0
        service.subtitles._deferred_extended_ass.clear()
        # CUDA 空き待ち（WAIT_SETTLE）から 2秒間隔再確認で観測失効せず着手できる
        fake_now = [100.0]
        monkeypatch.setattr("live_recorder_windows.subtitles.time.monotonic", lambda: fake_now[0])
        service.subtitles._cuda_block = lambda: None
        service.subtitles._gpu_idle_since = None
        service.subtitles._gpu_observed_at = None
        service.subtitles._gpu_occupancy = lambda: GpuSample(
            observable=True, gpu_util=5, encoder_util=0, decoder_util=0, memory_used_mib=1000, memory_total_mib=10000,
        )
        service.subtitles.extended_ass_worker_fn = ok_worker
        r_wait1 = service.subtitles._run_extended_ass_for_segment(seg_id)
        assert r_wait1["ass_state"] == "pending"
        # 2.0秒後（3秒未満のためさらに1回 WAIT_SETTLE 観測を更新）
        fake_now[0] = 102.0
        assert service.subtitles._requeue_deferred_extended_ass() == 1
        r_wait2 = service.subtitles._run_extended_ass_for_segment(seg_id)
        assert r_wait2["ass_state"] == "pending"
        # 4.0秒後（3.0s 継続到達かつ 8.0s 失効内 -> 実行開始して完了！）
        fake_now[0] = 104.0
        assert service.subtitles._requeue_deferred_extended_ass() == 1
        r_done = service.subtitles._run_extended_ass_for_segment(seg_id)
        assert r_done["ass_state"] == "completed"
        # stop() で _deferred_extended_ass がクリアされる
        service.subtitles._deferred_extended_ass["dummy"] = fake_now[0] + 2.0
        service.subtitles.stop(timeout=1.0)
        assert service.subtitles._deferred_extended_ass == {}
    finally:
        engine.dispose()
