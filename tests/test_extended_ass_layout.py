"""拡張ASSと標準ASSの命名（動画同名の `.ass` の明け渡し・削除・旧名移行・中断回復）の統合テスト。"""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows.capture import _output_occupied
from live_recorder_windows.database import app_state, segments
from live_recorder_windows.files import file_identity, move_owned
from live_recorder_windows.media_ops import LAYOUT_PREFIX, reconcile_subtitle_replacements, standard_ass_target
from test_extended_ass_stage3 import _install_fake_ready_models, _make_service, _seed_recording

SEG = "b" * 32
SESSION = "a" * 32


def _ok_worker(_video_path, _req):
    return "ok", {
        "standard_events": [
            {"cue_id": 1, "start_ms": 200, "end_ms": 1200, "text": "テスト発話1", "speaker_role": "target_sample", "speaker_id": "T01"},
            {"cue_id": 2, "start_ms": 1300, "end_ms": 1900, "text": "テスト発話2", "speaker_role": "target_candidate", "speaker_id": "T01"},
        ],
        "recovered_events": [],
        "sample_quality_issues": [],
        "reasr_error": None,
    }, ""


def _row(engine):
    with engine.connect() as conn:
        return conn.execute(sa.select(segments).where(segments.c.id == SEG)).one()


def _markers(engine):
    with engine.connect() as conn:
        return conn.execute(sa.select(app_state.c.key).where(app_state.c.key.like(LAYOUT_PREFIX + "%"))).scalars().all()


def _setup(tmp_path, port):
    service, engine, recording = _make_service(tmp_path, port)
    video, gen = _seed_recording(engine, recording, srt_state="none", real_mp4=True)
    _install_fake_ready_models(service.models)
    service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
    service.subtitles.extended_ass_worker_fn = _ok_worker
    main = video.with_name(video.stem + ".ass")
    normal = video.with_name(video.stem + "_normal.ass")
    legacy = video.with_name(video.stem + "_extended.ass")
    return service, engine, video, gen, main, normal, legacy


def _generate(service, gen):
    service.subtitles.request_extended_ass(SEG, speech_generation_id=gen, cue_ids=[1])
    return service.subtitles._run_extended_ass_for_segment(SEG)


def test_generate_moves_standard_to_normal_and_delete_restores(tmp_path):
    service, engine, video, gen, main, normal, legacy = _setup(tmp_path, 18321)
    try:
        # 拡張ASS未生成：標準ASSが動画と同名
        assert service.subtitles.run_ass_for_segment(SEG)["ass_state"] == "completed"
        standard_id = file_identity(main)
        standard_text = main.read_text(encoding="utf-8-sig")
        assert "extended-ass" not in standard_text

        # 拡張ASS生成：標準ASSは同じ実体のまま `_normal.ass` へ、拡張ASSが動画同名
        assert _generate(service, gen)["extended_ass_state"] == "completed"
        assert file_identity(normal) == standard_id
        assert "extended-ass-v1" in main.read_text(encoding="utf-8-sig")
        row = _row(engine)
        assert Path(row.ass_path) == normal and Path(row.ass_last_good_path) == normal
        assert Path(row.extended_ass_path) == main
        assert not legacy.exists() and _markers(engine) == []
        assert standard_ass_target(row) == normal

        # 拡張ASSがある間の標準ASS再生成は `_normal.ass` を置換する
        assert service.subtitles.run_ass_for_segment(SEG)["ass_state"] == "completed"
        assert normal.is_file() and Path(_row(engine).ass_path) == normal
        assert "extended-ass-v1" in main.read_text(encoding="utf-8-sig")

        # 再生成：動画同名の拡張ASSをその場で置換
        assert _generate(service, gen)["extended_ass_state"] == "completed"
        assert Path(_row(engine).extended_ass_path) == main and normal.is_file()

        # 削除：拡張ASSを消し、標準ASSを動画同名へ戻す
        normal_id = file_identity(normal)
        client = TestClient(service.app, base_url="http://127.0.0.1:18321")
        headers = {"X-CSRF-Token": service.csrf}
        assert client.delete(f"/api/v1/segments/{SEG}/extended-ass").status_code == 403  # CSRF必須
        res = client.delete(f"/api/v1/segments/{SEG}/extended-ass", headers=headers)
        assert res.status_code == 200, res.text
        assert res.json()["standard_restored"] is True
        assert file_identity(main) == normal_id and not normal.exists()
        row = _row(engine)
        assert Path(row.ass_path) == main and Path(row.ass_last_good_path) == main
        assert row.extended_ass_path is None and row.extended_ass_state == "none"
        assert row.extended_ass_published_kind is None and row.extended_ass_attempt_snapshot_json is None
        assert _markers(engine) == []

        # 削除済みでは 409、ビューワーに削除ボタンは出ない
        assert client.delete(f"/api/v1/segments/{SEG}/extended-ass", headers=headers).status_code == 409
        assert "data-delete-extended-ass" not in client.get(f"/recordings/{SESSION}/timeline?seg={SEG}").text
    finally:
        engine.dispose()


def test_viewer_shows_delete_button_and_rejects_while_busy(tmp_path):
    service, engine, video, gen, main, normal, legacy = _setup(tmp_path, 18322)
    try:
        assert _generate(service, gen)["extended_ass_state"] == "completed"
        # 標準ASSが無い区間：拡張ASSだけが動画同名、標準ASSの新規生成は `_normal.ass`
        assert main.is_file() and not normal.exists()
        assert service.subtitles.run_ass_for_segment(SEG)["ass_state"] == "completed"
        assert normal.is_file() and Path(_row(engine).ass_path) == normal

        client = TestClient(service.app, base_url="http://127.0.0.1:18322")
        page = client.get(f"/recordings/{SESSION}/timeline?seg={SEG}").text
        assert "data-delete-extended-ass" in page and "ext-ass-delete-dialog" in page

        # 待機中・生成中は削除しない
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == SEG).values(extended_ass_state="pending"))
        headers = {"X-CSRF-Token": service.csrf}
        busy = client.delete(f"/api/v1/segments/{SEG}/extended-ass", headers=headers)
        assert busy.status_code == 409 and main.is_file()
        status = client.get(f"/partials/recordings/{SESSION}/timeline/status?seg={SEG}&part=ext").text
        assert "data-delete-extended-ass" in status and "disabled" in status

        # 外部で差し替わった拡張ASSは削除せず、標準ASSも動かさない
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == SEG).values(extended_ass_state="completed"))
        main.unlink()
        main.write_text("外部ファイル", encoding="utf-8")
        foreign = client.delete(f"/api/v1/segments/{SEG}/extended-ass", headers=headers)
        assert foreign.status_code == 409 and "所有" in foreign.json()["error"]["message"]
        assert main.read_text(encoding="utf-8") == "外部ファイル" and normal.is_file()
        assert _row(engine).extended_ass_path is not None and _markers(engine) == []
    finally:
        engine.dispose()


def test_legacy_extended_name_migrates_on_next_generation_and_delete(tmp_path):
    service, engine, video, gen, main, normal, legacy = _setup(tmp_path, 18323)
    try:
        assert service.subtitles.run_ass_for_segment(SEG)["ass_state"] == "completed"
        standard_id = file_identity(main)
        legacy.write_text("﻿[Script Info]\n; legacy\n", encoding="utf-8")
        legacy_id = file_identity(legacy)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == SEG).values(
                extended_ass_path=str(legacy), extended_ass_volume_id=str(legacy_id[0]),
                extended_ass_file_id=str(legacy_id[1]), extended_ass_published_kind="completed",
            ))
        # 旧名のまま：標準ASS再生成は動画同名を保つ
        assert standard_ass_target(_row(engine)) == main

        # 次の生成で旧名を動画同名へ移行し、その場で置換
        assert _generate(service, gen)["extended_ass_state"] == "completed"
        assert not legacy.exists() and file_identity(normal) == standard_id
        assert "extended-ass-v1" in main.read_text(encoding="utf-8-sig")
        assert Path(_row(engine).extended_ass_path) == main

        # 旧名のままの削除も標準ASSは動画同名のまま
        legacy2_dir = tmp_path / "legacy-only"
        legacy2_dir.mkdir()
        service2, engine2, recording2 = _make_service(legacy2_dir, 18324)
        try:
            video2, _gen2 = _seed_recording(engine2, recording2, srt_state="none")
            main2 = video2.with_name(video2.stem + ".ass")
            legacy2 = video2.with_name(video2.stem + "_extended.ass")
            main2.write_text("標準", encoding="utf-8")
            legacy2.write_text("旧拡張", encoding="utf-8")
            m_id, l_id = file_identity(main2), file_identity(legacy2)
            with engine2.begin() as conn:
                conn.execute(segments.update().where(segments.c.id == SEG).values(
                    ass_path=str(main2), ass_volume_id=str(m_id[0]), ass_file_id=str(m_id[1]),
                    extended_ass_path=str(legacy2), extended_ass_volume_id=str(l_id[0]), extended_ass_file_id=str(l_id[1]),
                ))
            result = service2.subtitles.delete_extended_ass(SEG)
            assert result["standard_restored"] is True
            assert not legacy2.exists() and file_identity(main2) == m_id
        finally:
            engine2.dispose()
    finally:
        engine.dispose()


def test_unmanaged_normal_name_blocks_publish_and_keeps_standard(tmp_path):
    service, engine, video, gen, main, normal, legacy = _setup(tmp_path, 18325)
    try:
        assert service.subtitles.run_ass_for_segment(SEG)["ass_state"] == "completed"
        standard_id = file_identity(main)
        normal.write_text("利用者のファイル", encoding="utf-8")
        res = _generate(service, gen)
        assert res["extended_ass_state"] == "failed" and "_normal.ass" in res["error"]
        assert file_identity(main) == standard_id and normal.read_text(encoding="utf-8") == "利用者のファイル"
        row = _row(engine)
        assert Path(row.ass_path) == main and row.extended_ass_path is None and _markers(engine) == []
        # 録画時の衝突判定も `_normal.ass` を見る
        assert _output_occupied(video.parent, video.name) is True
        lone = tmp_path / "lone"
        lone.mkdir()
        (lone / "x_normal.ass").write_text("x", encoding="utf-8")
        assert _output_occupied(lone, "x.mp4") is True
    finally:
        engine.dispose()


def test_interrupted_swap_is_rolled_back_by_reconcile(tmp_path):
    service, engine, video, gen, main, normal, legacy = _setup(tmp_path, 18326)
    try:
        assert service.subtitles.run_ass_for_segment(SEG)["ass_state"] == "completed"
        standard_id = file_identity(main)
        # 標準ASSを `_normal.ass` へ移した直後（DB未更新・拡張ASS未公開）で中断した状態
        with engine.begin() as conn:
            conn.execute(app_state.insert().values(key=LAYOUT_PREFIX + SEG, value="1"))
        move_owned(main, normal, standard_id)
        assert reconcile_subtitle_replacements(engine, SESSION) is True
        assert file_identity(main) == standard_id and not normal.exists()
        assert Path(_row(engine).ass_path) == main and _markers(engine) == []

        # 記録が無い区間には触れない
        move_owned(main, normal, standard_id)
        assert reconcile_subtitle_replacements(engine, SESSION) is True
        assert normal.is_file() and not main.exists()
        move_owned(normal, main, standard_id)

        # 記録した世代が見つからず動画同名に別の実体がある場合は、どちらも動かさない
        with engine.begin() as conn:
            conn.execute(app_state.insert().values(key=LAYOUT_PREFIX + SEG, value="1"))
        main.unlink()
        main.write_text("外部", encoding="utf-8")
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == SEG).values(ass_path=str(normal)))
        assert reconcile_subtitle_replacements(engine, SESSION) is True
        assert main.read_text(encoding="utf-8") == "外部"
    finally:
        engine.dispose()
