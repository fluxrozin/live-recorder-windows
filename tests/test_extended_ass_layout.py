"""単一ASS成果物（標準＝フォールバック／拡張の上書き昇格・削除時の標準再生成・旧名移行・DB 0011移行）の統合テスト。"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows import media_ops, subtitles
from live_recorder_windows.capture import _output_occupied
from live_recorder_windows.database import app_state, segments
from live_recorder_windows.files import file_identity
from live_recorder_windows.media_ops import ass_target, legacy_ass_files, reconcile_subtitle_replacements
from live_recorder_windows.subtitles import extended_ass_generation
from test_extended_ass_stage3 import _install_fake_ready_models, _make_service, _seed_recording
from test_review_b_fixes import _serve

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


def _setup(tmp_path, port):
    service, engine, recording = _make_service(tmp_path, port)
    video, gen = _seed_recording(engine, recording, srt_state="none", real_mp4=True)
    _install_fake_ready_models(service.models)
    service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
    service.subtitles.extended_ass_worker_fn = _ok_worker
    main = ass_target(video)
    normal = video.with_name(video.stem + "_normal.ass")
    legacy = video.with_name(video.stem + "_extended.ass")
    return service, engine, video, gen, main, normal, legacy


def _generate(service, gen):
    service.subtitles.request_extended_ass(SEG, speech_generation_id=gen, cue_ids=[1])
    return service.subtitles._run_extended_ass_for_segment(SEG)


def _export_subtitle(service, gen, kind):
    pipe = service.subtitles
    if kind == "srt":
        return pipe.regenerate_comment_srt(SEG)["srt_state"]
    if kind == "speech":
        return pipe.export_speech_srt(SEG)["export_state"]
    if kind == "standard":
        return pipe.run_ass_for_segment(SEG)["ass_state"]
    return _generate(service, gen)["ass_state"]


@pytest.mark.parametrize("kind", ["srt", "speech", "standard", "extended"])
def test_subtitle_publication_holds_original_folder_through_commit(tmp_path, monkeypatch, kind):
    service, engine, video, gen, _, _, _ = _setup(tmp_path, 18325)
    column = "ass" if kind in ("standard", "extended") else kind
    success = "completed" if column == "ass" else "valid"

    def export():
        return _export_subtitle(service, gen, kind)

    def publication(row):
        return tuple(getattr(row, column + suffix) for suffix in ("_path", "_volume_id", "_file_id"))

    try:
        assert export() == success
        before = publication(_row(engine))
        target = Path(before[0])
        content = target.read_bytes()
        folder = video.parent
        offline = tmp_path / "offline"
        publish = subtitles._publish_or_replace

        def swap_then_publish(*args, **kwargs):
            folder.rename(offline)
            folder.mkdir()
            return publish(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(subtitles, "_publish_or_replace", swap_then_publish)
            assert export() == "failed"
        assert not list(folder.iterdir()) and (offline / target.name).read_bytes() == content
        assert publication(_row(engine)) == before
        with engine.connect() as conn:
            key = f"subtitle_replace:{SEG}:{column}"
            assert conn.scalar(sa.select(app_state.c.key).where(app_state.c.key == key)) is None
        folder.rmdir()
        offline.rename(folder)
        checked = False

        def try_rename(connection):
            nonlocal checked
            row = connection.execute(sa.select(segments).where(segments.c.id == SEG)).one()
            if checked or publication(row) == before:
                return
            with pytest.raises(PermissionError):
                video.rename(tmp_path / "moved.mp4")
            with pytest.raises(PermissionError):
                folder.rename(offline)
            with pytest.raises(PermissionError):
                target.rename(tmp_path / "moved.sub")
            with pytest.raises(PermissionError):
                target.write_bytes(b"")
            checked = True

        sa.event.listen(engine, "commit", try_rename)
        try:
            assert export() == success
        finally:
            sa.event.remove(engine, "commit", try_rename)
        assert checked
        after = publication(_row(engine))
        assert after != before and file_identity(target) == (int(after[1]), int(after[2]))
        folder.rename(offline)
    finally:
        engine.dispose()


@pytest.mark.parametrize("kind", ["srt", "speech", "standard", "extended"])
@pytest.mark.parametrize("phase", ["before_commit", "cleanup", "reopen"])
def test_same_name_subtitle_replacement_protects_generations(tmp_path, monkeypatch, kind, phase):
    service, engine, _, gen, _, _, _ = _setup(tmp_path, 18330)
    column = "ass" if kind in ("standard", "extended") else kind
    success = "completed" if column == "ass" else "valid"
    publish = subtitles._publish_or_replace
    remove = media_ops.remove_owned
    saved = tmp_path / "saved.sub"
    checked = False

    def generation():
        row = _row(engine)
        return tuple(int(getattr(row, column + suffix)) for suffix in ("_volume_id", "_file_id"))

    def swap_before_commit(*args, **kwargs):
        identity = publish(*args, **kwargs)
        target.rename(saved)
        target.write_bytes(b"foreign")
        return identity

    def swap_during_cleanup(path, identity, **kwargs):
        nonlocal checked
        if path.suffix == ".replaced":
            assert identity == old
            try:
                target.rename(saved)
            except PermissionError:
                with pytest.raises(PermissionError):
                    target.write_bytes(b"")
                checked = True
            else:
                target.write_bytes(b"foreign")
        remove(path, identity, **kwargs)

    def defer_cleanup(path, identity, **kwargs):
        assert path.suffix == ".replaced" and identity == old
        raise PermissionError("使用中")

    try:
        # 拡張ASSでは標準版からの同名昇格も通す。
        assert _export_subtitle(service, gen, "standard" if kind == "extended" else kind) == success
        target = Path(getattr(_row(engine), column + "_path"))
        old = generation()
        content = target.read_bytes()
        with monkeypatch.context() as patch:
            if phase == "before_commit":
                patch.setattr(subtitles, "_publish_or_replace", swap_before_commit)
            elif phase == "reopen":
                patch.setattr(media_ops, "remove_owned", defer_cleanup)
            else:
                patch.setattr(media_ops, "remove_owned", swap_during_cleanup)
            result = _export_subtitle(service, gen, kind)
        if phase != "cleanup":
            engine.dispose()
            if phase == "reopen":
                assert result == success and generation() == file_identity(target) != old
                target.rename(saved)
                target.write_bytes(b"foreign")
            else:
                assert result == "failed" and generation() == old
            assert not reconcile_subtitle_replacements(engine)
            parked, = target.parent.glob("*.replaced")
            assert file_identity(parked) == old and parked.read_bytes() == content
            assert target.read_bytes() == b"foreign"
            target.rename(tmp_path / "foreign.sub")
        if phase == "before_commit":
            assert reconcile_subtitle_replacements(engine)
            assert file_identity(target) == old and target.read_bytes() == content
            assert _export_subtitle(service, gen, kind) == success
        else:
            if phase == "reopen":
                saved.rename(target)
                monkeypatch.setattr(media_ops, "remove_owned", swap_during_cleanup)
                assert reconcile_subtitle_replacements(engine)
            assert result == success and checked
        assert generation() == file_identity(target) != old
        assert not list(target.parent.glob("*.replaced"))
    finally:
        engine.dispose()


@pytest.mark.parametrize("kind", ["srt", "speech", "standard", "extended"])
@pytest.mark.parametrize("phase", ["before_commit", "reopen"])
@pytest.mark.parametrize("truncate", [False, True])
def test_subtitle_replacement_holds_changed_content_with_same_id(tmp_path, monkeypatch, kind, phase, truncate):
    service, engine, _, gen, _, _, _ = _setup(tmp_path, 18332)
    column = "ass" if kind in ("standard", "extended") else kind
    success = "completed" if column == "ass" else "valid"
    key = f"subtitle_replace:{SEG}:{column}"
    publish = subtitles._publish_or_replace

    def record():
        with engine.connect() as conn:
            return conn.scalar(sa.select(app_state.c.value).where(app_state.c.key == key))

    def damage():
        expected = target.read_bytes()
        target.write_bytes(b"" if truncate else bytes([expected[0] ^ 1]) + expected[1:])
        return expected

    def damage_before_commit(*args, **kwargs):
        nonlocal expected
        identity = publish(*args, **kwargs)
        expected = damage()
        assert file_identity(target) == identity
        return identity

    def defer_cleanup(path, identity, **kwargs):
        assert path.suffix == ".replaced" and identity == old
        raise PermissionError("使用中")

    try:
        assert _export_subtitle(service, gen, kind) == success
        target = Path(getattr(_row(engine), column + "_path"))
        old, original = file_identity(target), target.read_bytes()
        with monkeypatch.context() as patch:
            if phase == "before_commit":
                patch.setattr(subtitles, "_publish_or_replace", damage_before_commit)
            else:
                patch.setattr(media_ops, "remove_owned", defer_cleanup)
            result = _export_subtitle(service, gen, kind)
        if phase == "before_commit":
            assert result == "failed"
        else:
            assert result == success
            expected = damage()
        damaged = target.read_bytes()
        saved = record()
        new = tuple(json.loads(saved)["new"])
        assert file_identity(target) == new and damaged != expected
        engine.dispose()
        assert not reconcile_subtitle_replacements(engine)
        assert record() == saved and target.read_bytes() == damaged
        parked = Path(json.loads(saved)["parked"])
        assert file_identity(parked) == old and parked.read_bytes() == original
        row = _row(engine)
        kept = old if phase == "before_commit" else new
        assert (int(getattr(row, column + "_volume_id")), int(getattr(row, column + "_file_id"))) == kept
        target.write_bytes(expected)
        assert reconcile_subtitle_replacements(engine)
        assert file_identity(target) == kept and record() is None and not parked.exists()
        assert _export_subtitle(service, gen, kind) == success
    finally:
        engine.dispose()


@pytest.mark.parametrize("case", ["missing_proof", "parked_changed", "legacy_truncated"])
def test_deferred_ass_cleanup_requires_content_proof(tmp_path, monkeypatch, case):
    service, engine, _, gen, main, _, legacy = _setup(tmp_path, 18333)
    key = app_state.c.key == f"subtitle_replace:{SEG}:ass"

    def record():
        with engine.connect() as conn:
            return conn.scalar(sa.select(app_state.c.value).where(key))

    def defer_cleanup(*args, **kwargs):
        raise PermissionError("使用中")

    try:
        if case == "legacy_truncated":
            _seed_legacy_ass(engine, legacy)
        else:
            assert _generate(service, gen)["ass_state"] == "completed"
        with monkeypatch.context() as patch:
            patch.setattr(media_ops, "remove_owned", defer_cleanup)
            assert _generate(service, gen)["ass_state"] == "completed"
        saved = record()
        op = json.loads(saved)
        parked = Path(op["parked"])
        old, new = parked.read_bytes(), main.read_bytes()
        if case == "missing_proof":
            del op["new_content"]
            with engine.begin() as conn:
                conn.execute(app_state.update().where(key).values(value=json.dumps(op)))
        elif case == "parked_changed":
            parked.write_bytes(bytes([old[0] ^ 1]) + old[1:])
        else:
            assert parked == legacy
            main.write_bytes(b"")
        held = record(), parked.read_bytes(), main.read_bytes()
        engine.dispose()
        assert not reconcile_subtitle_replacements(engine)
        assert (record(), parked.read_bytes(), main.read_bytes()) == held
        with engine.begin() as conn:
            conn.execute(app_state.update().where(key).values(value=saved))
        parked.write_bytes(old)
        main.write_bytes(new)
        assert reconcile_subtitle_replacements(engine)
        assert record() is None and not parked.exists() and main.read_bytes() == new
    finally:
        engine.dispose()


@pytest.mark.parametrize("interruption", ["stop", "missing"])
def test_same_name_extended_ass_interrupted_before_commit(tmp_path, monkeypatch, interruption):
    service, engine, _, gen, main, _, _ = _setup(tmp_path, 18331)
    publish = subtitles._publish_or_replace

    def interrupt_after_publish(*args, **kwargs):
        identity = publish(*args, **kwargs)
        if interruption == "stop":
            assert service.subtitles._recover_interrupted_extended_ass("停止回収") == 1
        else:
            main.rename(tmp_path / "moved.ass")
        return identity

    try:
        assert _generate(service, gen)["ass_state"] == "completed"
        old, content = file_identity(main), main.read_bytes()
        with monkeypatch.context() as patch:
            patch.setattr(subtitles, "_publish_or_replace", interrupt_after_publish)
            assert _generate(service, gen)["ass_state"] == "failed"
        row = _row(engine)
        assert row.ass_state == "failed" and row.ass_error
        if interruption == "stop":
            assert row.ass_error == "停止回収"
        assert (int(row.ass_volume_id), int(row.ass_file_id)) == old == file_identity(main)
        assert main.read_bytes() == content and not list(main.parent.glob("*.replaced"))
        assert _generate(service, gen)["ass_state"] == "completed"
    finally:
        engine.dispose()


@pytest.mark.parametrize("restore", ["folder", "file", "absent"])
def test_partial_standard_ass_never_replaces_returning_complete_version(tmp_path, monkeypatch, restore):
    service, engine, video, _, main, _, _ = _setup(tmp_path, 18326)
    generate = service.subtitles.run_ass_for_segment
    try:
        assert generate(SEG)["ass_state"] == "completed"
        before = _row(engine)
        content = main.read_bytes()
        identity = file_identity(main)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == SEG).values(speech_state="failed"))

        if restore == "folder":
            # 旧実装では完全版の不在判定直後に元フォルダーが復帰すると、部分版で置換していた。
            offline = video.parent.rename(tmp_path / "offline")
            video.parent.mkdir()
            is_file = Path.is_file

            def restore_after_check(path):
                exists = is_file(path)
                if path == main and not exists and offline.exists():
                    video.parent.rmdir()
                    offline.rename(video.parent)
                return exists

            monkeypatch.setattr(Path, "is_file", restore_after_check)
        else:
            saved = main.rename(tmp_path / "complete.ass")
            render = subtitles.render_ass

            def restore_after_render(**kwargs):
                result = render(**kwargs)
                with pytest.raises(PermissionError):
                    video.parent.rename(tmp_path / "moved")
                if restore == "file":
                    saved.rename(main)
                return result

            monkeypatch.setattr(subtitles, "render_ass", restore_after_render)

        result = generate(SEG)
        after = _row(engine)
        if restore == "absent":
            assert result["ass_state"] == "partial" and after.ass_partial
            assert file_identity(main) == (int(after.ass_volume_id), int(after.ass_file_id)) != identity
            assert saved.read_bytes() == content
            return
        assert result["ass_state"] == "failed" and after.ass_needs_regen
        if restore == "folder" and offline.exists():
            # 保存先を固定できず、不在判定より前に停止した場合。
            video.parent.rmdir()
            offline.rename(video.parent)
        assert main.read_bytes() == content and file_identity(main) == identity
        assert not list(main.parent.glob(".subtitle-*.part"))
        with engine.connect() as conn:
            key = f"subtitle_replace:{SEG}:ass"
            assert conn.scalar(sa.select(app_state.c.key).where(app_state.c.key == key)) is None
        for field in ("ass_kind", "ass_path", "ass_volume_id", "ass_file_id", "ass_last_good_path",
                      "ass_last_good_at", "ass_partial"):
            assert getattr(after, field) == getattr(before, field)
        assert generate(SEG)["preserved_last_good"]
        assert main.read_bytes() == content and file_identity(main) == identity
    finally:
        engine.dispose()


def test_unified_ass_upgrade_preserve_and_delete_regenerates_standard(tmp_path):
    service, engine, video, gen, main, normal, legacy = _setup(tmp_path, 18321)
    try:
        # 録画直後：標準ASSが動画と同名（`.ass`）に作られる
        assert service.subtitles.run_ass_for_segment(SEG)["ass_state"] == "completed"
        assert main.is_file() and not normal.exists()
        assert "extended-ass" not in main.read_text(encoding="utf-8-sig")
        row = _row(engine)
        assert Path(row.ass_path) == main and row.ass_kind == "standard" and row.ass_state == "completed"

        # 拡張ASS生成：`_normal.ass` は作らず、動画同名の `.ass` をその場で拡張ASSへ置換する
        assert _generate(service, gen)["ass_state"] == "completed"
        assert main.is_file() and not normal.exists() and not legacy.exists()
        assert "extended-ass-v1" in main.read_text(encoding="utf-8-sig")
        row = _row(engine)
        assert Path(row.ass_path) == main and Path(row.ass_last_good_path) == main
        assert row.ass_kind == "extended" and row.ass_state == "completed" and row.ass_attempt_kind == "extended"

        # 拡張ASS公開中は標準ASSの自動再生成で上書きされない（A1）
        preserved = service.subtitles.run_ass_for_segment(SEG)
        assert preserved.get("preserved_extended") is True
        assert "extended-ass-v1" in main.read_text(encoding="utf-8-sig")
        assert _row(engine).ass_kind == "extended"

        # 拡張ASSの再生成：同じ `.ass` をその場で置換
        assert _generate(service, gen)["ass_state"] == "completed"
        assert Path(_row(engine).ass_path) == main and not normal.exists()

        # 削除（解除）：拡張ASSを消し、標準ASSを再生成して動画同名 `.ass` に戻す（A2）
        client = TestClient(service.app, base_url="http://127.0.0.1:18321")
        headers = {"X-CSRF-Token": service.csrf}
        assert client.delete(f"/api/v1/segments/{SEG}/ass").status_code == 403  # CSRF必須
        body = {"generation": extended_ass_generation(_row(engine))}
        res = client.request("DELETE", f"/api/v1/segments/{SEG}/ass", headers=headers, json=body)
        assert res.status_code == 200, res.text
        assert res.json()["standard_restored"] is True
        assert main.is_file() and not normal.exists()
        assert "extended-ass" not in main.read_text(encoding="utf-8-sig")
        row = _row(engine)
        assert Path(row.ass_path) == main and Path(row.ass_last_good_path) == main
        assert row.ass_kind == "standard" and row.ass_state == "completed"
        assert row.ass_published_snapshot_json is None and row.ass_attempt_snapshot_json is None

        # 標準ASSしかない状態での削除は 409、ビューワーに削除ボタンは出ない
        assert client.request("DELETE", f"/api/v1/segments/{SEG}/ass", headers=headers, json=body).status_code == 409
        assert "data-delete-extended-ass" not in client.get(f"/recordings/{SESSION}/timeline?seg={SEG}").text
    finally:
        engine.dispose()


def test_delete_rejects_invalid_or_stale_confirmation_after_regeneration(tmp_path):
    service, engine, _, gen, main, _, _ = _setup(tmp_path, 18323)
    try:
        client = TestClient(service.app, base_url="http://127.0.0.1:18323")
        headers = {"X-CSRF-Token": service.csrf}
        url = f"/api/v1/segments/{SEG}/ass"
        assert _generate(service, gen)["ass_state"] == "completed"
        old = extended_ass_generation(_row(engine))
        page = client.get(f"/recordings/{SESSION}/timeline?seg={SEG}&mode=finish&step=ext").text
        assert f'data-delete-extended-ass="{SEG}" data-generation="{old}">拡張ASSを削除…</button>' in page
        assert _generate(service, gen)["ass_state"] == "completed"
        current = _row(engine)
        assert old != extended_ass_generation(current)
        identity = file_identity(main)
        assert client.delete(url, headers=headers).status_code == 415
        for invalid in ({}, {"generation": None}, {"generation": "bad"}, {"generation": old, "force": True}):
            assert client.request("DELETE", url, headers=headers, json=invalid).status_code == 422
        stale = client.request("DELETE", url, headers=headers, json={"generation": old})
        assert stale.status_code == 409 and "更新" in stale.json()["error"]["message"]
        assert file_identity(main) == identity and _row(engine) == current
    finally:
        engine.dispose()


def test_browser_delete_keeps_generation_when_another_tab_regenerates(tmp_path, browser_port):
    from playwright.sync_api import Error, expect, sync_playwright

    service, engine, _, gen, main, _, _ = _setup(tmp_path, browser_port)
    server, thread = _serve(service)
    try:
        assert _generate(service, gen)["ass_state"] == "completed"
        old = extended_ass_generation(_row(engine))
        with sync_playwright() as p:
            for channel in ("chrome", "msedge", None):
                try:
                    browser = p.chromium.launch(channel=channel)
                    break
                except Error:
                    continue
            else:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                page = context.new_page()
                url = f"http://127.0.0.1:{browser_port}/recordings/{SESSION}/timeline?seg={SEG}&mode=finish&step=ext"
                page.goto(url)
                expect(page.locator("body[data-ready]")).to_have_count(1)
                page.locator("summary[aria-label='拡張ASSのその他の操作']").click()
                page.locator("[data-delete-extended-ass]").click()
                dialog = page.locator("#ext-del-dialog")
                expect(dialog).to_be_visible()
                expect(dialog.locator("[data-initial-focus]")).to_be_focused()  # 既定はキャンセル
                other = context.new_page()
                other.goto(url)
                api = f"http://127.0.0.1:{browser_port}/api/v1/segments/{SEG}/ass"
                response = other.request.post(api, headers={"X-CSRF-Token": service.csrf},
                                              data={"speech_generation": gen, "cue_ids": [1]})
                assert response.status == 202
                assert service.subtitles._run_extended_ass_for_segment(SEG)["ass_state"] == "completed"
                current = file_identity(main)
                page.bring_to_front()
                with page.expect_response(api) as deleted:
                    dialog.locator("#xd-submit").click()
                assert deleted.value.request.post_data_json == {"generation": old}
                assert deleted.value.status == 409 and file_identity(main) == current
                expect(dialog.locator("#xd-err")).to_contain_text("更新")
                expect(dialog).to_be_visible()  # 失敗したら閉じない
                with engine.begin() as conn:
                    conn.execute(segments.update().where(segments.c.id == SEG).values(ass_needs_regen=True))
                for path, width in (("/recordings?need=attention", 1440), ("/", 1024)):
                    page.set_viewport_size({"width": width, "height": 900})
                    page.goto(f"http://127.0.0.1:{browser_port}{path}")
                    # 録画一覧と最近の録画の行：段の title に状態を書く（コメント一部のみ・ASS 再生成必要）
                    row = page.locator(f'a.sc[href="/recordings/{SESSION}"]').first
                    expect(row.locator('.fs .g[title^="コメント："]')).to_have_attribute("title", re.compile("一部のみ"))
                    expect(row.locator('.fs .g[title^="ASS："]')).to_have_attribute("title", re.compile("再生成必要"))
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        engine.dispose()


@pytest.mark.parametrize("substitute", ["empty", "other-video", "return-during-check"])
def test_ass_delete_keeps_publication_until_original_folder_returns(tmp_path, substitute, restore_after_absence):
    service, engine, video, gen, main, _, _ = _setup(tmp_path, 18324)
    try:
        assert _generate(service, gen)["ass_state"] == "completed"
        before = _row(engine)
        body = {"generation": extended_ass_generation(before)}
        headers = {"X-CSRF-Token": service.csrf}
        client = TestClient(service.app, base_url="http://127.0.0.1:18324")
        url = f"/api/v1/segments/{SEG}/ass"
        original = video.parent.rename(tmp_path / "offline")
        video.parent.mkdir()
        if substitute == "other-video":
            video.write_bytes(b"foreign")
        if substitute == "return-during-check":
            restore_after_absence(main, original)
        response = client.request("DELETE", url, headers=headers, json=body)
        assert response.status_code == 409 and _row(engine) == before
        if substitute != "return-during-check":
            assert not main.exists() and (original / main.name).is_file()
            video.parent.rename(tmp_path / "substitute")
            original.rename(video.parent)
        assert main.is_file()
        response = client.request("DELETE", url, headers=headers, json=body)
        assert response.status_code == 200 and response.json()["standard_restored"]
        assert _row(engine).ass_kind == "standard"
    finally:
        engine.dispose()


def test_viewer_shows_delete_button_and_rejects_while_busy_or_foreign(tmp_path):
    service, engine, video, gen, main, normal, legacy = _setup(tmp_path, 18322)
    try:
        assert _generate(service, gen)["ass_state"] == "completed"
        assert main.is_file() and not normal.exists()

        client = TestClient(service.app, base_url="http://127.0.0.1:18322")
        page = client.get(f"/recordings/{SESSION}/timeline?seg={SEG}&mode=finish&step=ext").text
        assert "data-delete-extended-ass" in page and 'id="ext-del-dialog" role="alertdialog"' in page
        assert "削除すると元に戻せません。" in page

        # 待機中・生成中は削除しない
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == SEG).values(ass_state="pending", ass_attempt_kind="extended"))
        headers = {"X-CSRF-Token": service.csrf}
        body = {"generation": extended_ass_generation(_row(engine))}
        busy = client.request("DELETE", f"/api/v1/segments/{SEG}/ass", headers=headers, json=body)
        assert busy.status_code == 409 and main.is_file()
        # 削除は拡張ASSの手順の「その他の操作」に置き、待機中・生成中は押せない（Z3）
        part = client.get(f"/partials/timeline/{SESSION}?seg={SEG}&mode=finish&step=ext&part=ext").text
        assert 'disabled title="待機中または生成中のため削除できません">拡張ASSを削除…</button>' in part

        # 外部で差し替わった拡張ASSは削除せず、管理情報を保持する
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == SEG).values(ass_state="completed", ass_attempt_kind="extended"))
        main.unlink()
        main.write_text("外部ファイル", encoding="utf-8")
        foreign = client.request("DELETE", f"/api/v1/segments/{SEG}/ass", headers=headers, json=body)
        assert foreign.status_code == 409 and "所有" in foreign.json()["error"]["message"]
        assert main.read_text(encoding="utf-8") == "外部ファイル"
        assert _row(engine).ass_kind == "extended" and _row(engine).ass_path is not None
    finally:
        engine.dispose()


def _seed_legacy_ass(engine, legacy):
    legacy.write_text("\ufeff[Script Info]\n; legacy\n", encoding="utf-8")
    legacy_id = file_identity(legacy)
    with engine.begin() as conn:
        conn.execute(segments.update().where(segments.c.id == SEG).values(
            ass_kind="extended", ass_state="completed", ass_attempt_kind="extended",
            ass_path=str(legacy), ass_volume_id=str(legacy_id[0]), ass_file_id=str(legacy_id[1]),
            ass_last_good_path=str(legacy),
        ))
    return legacy_id


@pytest.mark.parametrize("order", ["stop", "commit", "foreign", "foreign_old"])
def test_legacy_ass_shutdown_during_publication(tmp_path, monkeypatch, order):
    service, engine, _, gen, main, _, legacy = _setup(tmp_path, 18327)
    pipe = service.subtitles
    ready, resume = threading.Event(), threading.Event()
    results = []
    publish = subtitles._publish_or_replace
    remove = media_ops.remove_owned

    def check_pin(path, identity, **kwargs):
        if path == legacy:
            with pytest.raises(PermissionError):
                main.rename(tmp_path / "swapped.ass")
        remove(path, identity, **kwargs)

    def pause():
        ready.set()
        assert resume.wait(10)

    def after_publish(*args, **kwargs):
        identity = publish(*args, **kwargs)
        if order == "stop":
            pause()
        return identity

    def before_reconcile(*args, **kwargs):
        if order != "stop" and main.exists():
            pause()
        return reconcile_subtitle_replacements(*args, **kwargs)

    try:
        old_id = _seed_legacy_ass(engine, legacy)
        content = legacy.read_bytes()
        with monkeypatch.context() as patch:
            patch.setattr(subtitles, "_publish_or_replace", after_publish)
            patch.setattr(subtitles, "reconcile_subtitle_replacements", before_reconcile)
            patch.setattr(media_ops, "remove_owned", check_pin)
            pipe._thread = threading.Thread(target=lambda: results.append(_generate(service, gen)), daemon=True)
            pipe._thread.start()
            assert ready.wait(10)
            new_id = file_identity(main)
            if order in ("foreign", "foreign_old"):
                replaced = main if order == "foreign" else legacy
                saved = replaced.rename(tmp_path / "saved.ass")
                replaced.write_bytes(b"foreign")
            assert pipe.stop(0) == 1
            row = _row(engine)
            assert row.ass_state == ("failed" if order == "stop" else "completed")
            resume.set()
            assert pipe.stop(5) == 0

        assert _row(engine) == row
        if order in ("foreign", "foreign_old"):
            assert not reconcile_subtitle_replacements(engine)
            assert replaced.read_bytes() == b"foreign"
            replaced.rename(tmp_path / "foreign.ass")
            saved.rename(replaced)
        if order != "commit":
            assert legacy.read_bytes() == content and file_identity(legacy) == old_id
        else:
            assert not legacy.exists()
        engine.dispose()
        assert reconcile_subtitle_replacements(engine)
        if order == "stop":
            assert results[0]["ass_state"] == "failed" and not main.exists()
            assert row.ass_path == row.ass_last_good_path == str(legacy)
            assert (int(row.ass_volume_id), int(row.ass_file_id)) == old_id
            service.subtitles = subtitles.SubtitlePipeline(
                engine, service.settings, service.models, service.events, extended_ass_worker_fn=_ok_worker,
            )
            assert _generate(service, gen)["ass_state"] == "completed"
        else:
            assert file_identity(main) == new_id
        assert not legacy.exists() and main.is_file()
        assert _row(engine).ass_path == str(main)
    finally:
        resume.set()
        pipe.stop(5)
        engine.dispose()


@pytest.mark.parametrize("layout", ["same", "legacy"])
@pytest.mark.parametrize("change", ["truncate", "same_length", "missing"])
def test_interrupted_ass_rollback_checks_original_before_cleanup(tmp_path, monkeypatch, layout, change):
    service, engine, _, gen, main, _, legacy = _setup(tmp_path, 18334)
    original = legacy if layout == "legacy" else main
    key = app_state.c.key == f"subtitle_replace:{SEG}:ass"
    publish = subtitles._publish_or_replace
    remove = media_ops.remove_owned
    checks = []

    class Interrupted(BaseException):
        pass

    def interrupt(*args, **kwargs):
        if layout == "legacy":
            publish(*args, **kwargs)  # 旧名を残して新版を公開済み
        raise Interrupted  # 同名では予約済み・退避前

    def record():
        with engine.connect() as conn:
            return conn.scalar(sa.select(app_state.c.value).where(key))

    def check_remove(path, identity, **kwargs):
        assert path == pending
        with pytest.raises(PermissionError):
            original.write_bytes(b"")
        checks.append("remove")
        remove(path, identity, **kwargs)

    def check_commit(conn):
        if conn.scalar(sa.select(app_state.c.value).where(key)) is None:
            with pytest.raises(PermissionError):
                original.rename(tmp_path / "changed.ass")
            checks.append("commit")

    try:
        if layout == "legacy":
            _seed_legacy_ass(engine, legacy)
        else:
            assert _generate(service, gen)["ass_state"] == "completed"
        old_id, content = file_identity(original), original.read_bytes()
        with monkeypatch.context() as patch:
            patch.setattr(subtitles, "_publish_or_replace" if layout == "legacy" else "replace_owned", interrupt)
            with pytest.raises(Interrupted):
                _generate(service, gen)
        saved = record()
        pending = main if layout == "legacy" else Path(json.loads(saved)["temporary"])
        generated = pending.read_bytes()
        engine.dispose()
        if change == "missing":
            moved = original.rename(tmp_path / "moved.ass")
        else:
            changed = b"" if change == "truncate" else bytes([content[0] ^ 1]) + content[1:]
            original.write_bytes(changed)
            assert file_identity(original) == old_id
        assert not reconcile_subtitle_replacements(engine)
        assert record() == saved and pending.read_bytes() == generated
        assert _row(engine).ass_path == str(original)
        if change == "missing":
            assert not original.exists()
            moved.rename(original)
        else:
            assert original.read_bytes() == changed
            original.write_bytes(content)
        with monkeypatch.context() as patch:
            patch.setattr(media_ops, "remove_owned", check_remove)
            sa.event.listen(engine, "commit", check_commit)
            try:
                assert reconcile_subtitle_replacements(engine)
            finally:
                sa.event.remove(engine, "commit", check_commit)
        assert checks == ["remove", "commit"]
        assert not pending.exists() and record() is None
        assert file_identity(original) == old_id and original.read_bytes() == content
        assert service.subtitles._recover_interrupted_extended_ass("中断") == 1
        assert _generate(service, gen)["ass_state"] == "completed"
    finally:
        engine.dispose()


def test_interrupted_ass_rollback_distinguishes_absent_from_unknown(tmp_path):
    _, engine, _, _, main, _, legacy = _setup(tmp_path, 18335)
    key = app_state.c.key == f"subtitle_replace:{SEG}:ass"
    try:
        old = _seed_legacy_ass(engine, legacy)
        moved = legacy.rename(tmp_path / "moved.ass")
        new = media_ops.publish_initial_subtitle(engine, SEG, "ass", main, b"new", legacy_id=old)
        with engine.begin() as conn:
            saved = conn.scalar(sa.select(app_state.c.value).where(key))
            op = json.loads(saved)
            assert op.pop("old_content") is None
            conn.execute(app_state.update().where(key).values(value=json.dumps(op)))
        assert not reconcile_subtitle_replacements(engine)
        assert file_identity(main) == new
        with engine.begin() as conn:
            conn.execute(app_state.update().where(key).values(value=saved))
        moved.rename(legacy)
        assert not reconcile_subtitle_replacements(engine)
        assert file_identity(main) == new and file_identity(legacy) == old
        legacy.rename(moved)
        assert reconcile_subtitle_replacements(engine)
        assert not main.exists() and file_identity(moved) == old
        with engine.connect() as conn:
            assert conn.scalar(sa.select(app_state.c.value).where(key)) is None
    finally:
        engine.dispose()


@pytest.mark.parametrize("committed", [False, True])
def test_legacy_ass_reopens_interrupted_publication(tmp_path, monkeypatch, committed):
    service, engine, _, gen, main, _, legacy = _setup(tmp_path, 18328)
    publish = subtitles._publish_or_replace

    class Interrupted(BaseException):
        pass

    def after_publish(*args, **kwargs):
        publish(*args, **kwargs)
        raise Interrupted

    def before_reconcile(*args, **kwargs):
        if main.exists():
            raise Interrupted
        return reconcile_subtitle_replacements(*args, **kwargs)

    try:
        old_id = _seed_legacy_ass(engine, legacy)
        with monkeypatch.context() as patch:
            if committed:
                patch.setattr(subtitles, "reconcile_subtitle_replacements", before_reconcile)
            else:
                patch.setattr(subtitles, "_publish_or_replace", after_publish)
            with pytest.raises(Interrupted):
                _generate(service, gen)
        new_id = file_identity(main)
        assert file_identity(legacy) == old_id
        engine.dispose()
        assert reconcile_subtitle_replacements(engine)
        assert service.subtitles._recover_interrupted_extended_ass("中断") == int(not committed)
        row = _row(engine)
        kept, removed, expected = (main, legacy, new_id) if committed else (legacy, main, old_id)
        assert row.ass_state == ("completed" if committed else "failed")
        assert row.ass_path == row.ass_last_good_path == str(kept)
        assert (int(row.ass_volume_id), int(row.ass_file_id)) == file_identity(kept) == expected
        assert not removed.exists()
        with engine.connect() as conn:
            key = f"subtitle_replace:{SEG}:ass"
            assert conn.scalar(sa.select(app_state.c.key).where(app_state.c.key == key)) is None
    finally:
        engine.dispose()


@pytest.mark.parametrize("collision", ["target", "legacy", "before_commit"])
def test_legacy_ass_migration_preserves_foreign_file(tmp_path, monkeypatch, collision):
    service, engine, _, gen, main, _, legacy = _setup(tmp_path, 18329)
    publish = subtitles._publish_or_replace

    def swap_after_publish(*args, **kwargs):
        identity = publish(*args, **kwargs)
        main.rename(tmp_path / "published.ass")
        main.write_bytes(b"foreign")
        return identity

    try:
        old_id = _seed_legacy_ass(engine, legacy)
        original = legacy
        foreign = main
        if collision == "before_commit":
            monkeypatch.setattr(subtitles, "_publish_or_replace", swap_after_publish)
        else:
            if collision == "legacy":
                original = legacy.rename(tmp_path / "original.ass")
                foreign = legacy
            foreign.write_bytes(b"foreign")
        assert _generate(service, gen)["ass_state"] == "failed"
        assert reconcile_subtitle_replacements(engine)
        assert foreign.read_bytes() == b"foreign" and file_identity(original) == old_id
        row = _row(engine)
        assert row.ass_path == row.ass_last_good_path == str(legacy)
        assert (int(row.ass_volume_id), int(row.ass_file_id)) == old_id
        assert not list(main.parent.glob("*.part"))
    finally:
        engine.dispose()


def test_legacy_extended_name_migrates_to_single_ass(tmp_path):
    service, engine, video, gen, main, normal, legacy = _setup(tmp_path, 18323)
    try:
        _seed_legacy_ass(engine, legacy)
        # 次の生成で旧名 `_extended.ass` を動画同名の `.ass` へ移行し、旧ファイルを削除する
        assert _generate(service, gen)["ass_state"] == "completed"
        assert not legacy.exists() and not normal.exists()
        assert "extended-ass-v1" in main.read_text(encoding="utf-8-sig")
        assert Path(_row(engine).ass_path) == main and _row(engine).ass_kind == "extended"

        # 録画時の衝突判定は `_normal.ass` / `_extended.ass` の残存も引き続き衝突扱いとする
        assert _output_occupied(video.parent, video.name) is True
        lone = tmp_path / "lone"
        lone.mkdir()
        (lone / "x_normal.ass").write_text("x", encoding="utf-8")
        assert _output_occupied(lone, "x.mp4") is True
    finally:
        engine.dispose()


def test_0010_upgrade_to_0011_unifies_standard_and_extended_ass(tmp_path):
    """既存0010 DBを0011へ移行したとき、拡張ASS公開済み・標準ASSのみ・拡張試行中が正しく統合される。"""

    from alembic import command
    from alembic.config import Config

    from live_recorder_windows.database import SCHEMA_REVISION, open_database

    db_path = tmp_path / "legacy0010.sqlite3"
    engine0 = sa.create_engine(sa.URL.create("sqlite", database=str(db_path)))
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parents[1] / "src/live_recorder_windows/migrations"))
    with engine0.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0010")
    engine0.dispose()

    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO broadcasts(id, platform, external_id, account, title) VALUES (1, 'tiktok', 'e1', 'acc', 't')")
        db.execute("INSERT INTO sessions(id, broadcast_id, started_at, recording_state, comment_state) VALUES ('s1', 1, '2026-12-09T00:00:00+00:00', 'valid', 'complete')")
        # seg1: 拡張ASS公開済み（ass_pathは _normal.ass、extended_ass_pathは .ass）
        db.execute("""
            INSERT INTO segments(
                id, session_id, state, segment_no, temporary_path,
                ass_state, ass_path, ass_volume_id, ass_file_id,
                extended_ass_path, extended_ass_volume_id, extended_ass_file_id,
                extended_ass_published_kind, extended_ass_published_at, extended_ass_state, extended_ass_needs_regen
            ) VALUES (
                'seg1', 's1', 'valid', 1, 't1.part',
                'completed', 'C:/rec/v1_normal.ass', '10', '11',
                'C:/rec/v1.ass', '10', '12',
                'completed', '2026-12-09T01:00:00+00:00', 'completed', 1
            )
        """)
        # seg2: 標準ASSのみ
        db.execute("""
            INSERT INTO segments(
                id, session_id, state, segment_no, temporary_path,
                ass_state, ass_path, ass_volume_id, ass_file_id, extended_ass_state
            ) VALUES (
                'seg2', 's1', 'valid', 2, 't2.part',
                'completed', 'C:/rec/v2.ass', '10', '21', 'none'
            )
        """)
        # seg3: 標準ASSあり＋拡張ASS試行がfailed
        db.execute("""
            INSERT INTO segments(
                id, session_id, state, segment_no, temporary_path,
                ass_state, ass_path, ass_volume_id, ass_file_id,
                extended_ass_state, extended_ass_error
            ) VALUES (
                'seg3', 's1', 'valid', 3, 't3.part',
                'completed', 'C:/rec/v3.ass', '10', '31',
                'failed', 'モデル未取得'
            )
        """)
        db.execute("INSERT INTO app_state(key, value) VALUES ('ass_layout:seg1', '1')")
        db.execute("INSERT INTO app_state(key, value) VALUES ('subtitle_replace:seg1:extended_ass', '{}')")

    upgraded = open_database(db_path, 1000)
    try:
        with upgraded.connect() as conn:
            assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() == [SCHEMA_REVISION]
            rows = {
                r.id: r for r in conn.execute(sa.select(segments).order_by(segments.c.segment_no)).all()
            }
            assert rows["seg1"].ass_kind == "extended" and rows["seg1"].ass_path == "C:/rec/v1.ass"
            assert rows["seg1"].ass_file_id == "12" and rows["seg1"].ass_needs_regen is True
            assert rows["seg2"].ass_kind == "standard" and rows["seg2"].ass_path == "C:/rec/v2.ass"
            assert rows["seg2"].ass_attempt_kind == "standard"
            assert rows["seg3"].ass_kind == "standard" and rows["seg3"].ass_path == "C:/rec/v3.ass"
            assert rows["seg3"].ass_attempt_kind == "extended" and rows["seg3"].ass_state == "failed"
            assert rows["seg3"].ass_error == "モデル未取得"
            keys = set(conn.exec_driver_sql("SELECT key FROM app_state").scalars().all())
            # 入れ替えの記録は整え直すまで残し、旧標準ASSの所有情報を引き継ぐ
            assert "ass_layout:seg1" in keys and "subtitle_replace:seg1:ass" in keys
            legacy = {seg_id: (path.as_posix(), identity) for seg_id, path, identity in legacy_ass_files(upgraded)}
            assert legacy == {"seg1": ("C:/rec/v1_normal.ass", (10, 11))}
    finally:
        upgraded.dispose()


def _legacy_database(db_path: Path) -> sa.Engine:
    from alembic import command
    from alembic.config import Config

    engine = sa.create_engine(sa.URL.create("sqlite", database=str(db_path)))
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parents[1] / "src/live_recorder_windows/migrations"))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0010")
    return engine


def test_unify_migration_leftovers_are_settled_only_when_ownership_matches(tmp_path):
    """移行0011で管理から外れる旧標準ASSと途中の入れ替えを、起動後の照合が所有・世代を確かめて整える。"""
    from live_recorder_windows.database import open_database

    def make(name: str, body: str) -> tuple[Path, str, str]:
        path = tmp_path / name
        path.write_text(body, encoding="utf-8")
        volume, file_id = file_identity(path)
        return path, str(volume), str(file_id)

    db_path = tmp_path / "legacy.sqlite3"
    _legacy_database(db_path).dispose()
    videos = {key: make(f"{key}.mp4", "video")[0] for key in ("a", "b", "c")}
    # a: 拡張ASS公開済みで、旧標準ASSが `_normal.ass` に残る
    a_normal = make("a_normal.ass", "standard")
    a_main = make("a.ass", "extended")
    # b: 標準ASSを `_normal.ass` へ移した直後に中断（DBはまだ動画同名を指す）
    b_normal = make("b_normal.ass", "standard-b")
    # c: 記録と違う世代のファイルは消さない
    c_main = make("c.ass", "extended-c")
    c_other = make("c_normal.ass", "someone else")
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO broadcasts(id, platform, external_id, account, title) VALUES (1, 'tiktok', 'e1', 'acc', 't')")
        db.execute("INSERT INTO sessions(id, broadcast_id, started_at, recording_state, comment_state) VALUES ('s1', 1, '2026-12-09T00:00:00+00:00', 'valid', 'complete')")
        insert = (
            "INSERT INTO segments(id, session_id, state, segment_no, temporary_path, path, ass_state, ass_path,"
            " ass_volume_id, ass_file_id, extended_ass_path, extended_ass_volume_id, extended_ass_file_id,"
            " extended_ass_published_kind, extended_ass_state) VALUES (?, 's1', 'valid', ?, ?, ?, 'completed', ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        db.execute(insert, (
            "a", 1, "a.part", str(videos["a"]), str(a_normal[0]), a_normal[1], a_normal[2],
            str(a_main[0]), a_main[1], a_main[2], "completed", "completed",
        ))
        db.execute(insert, (
            "b", 2, "b.part", str(videos["b"]), str(tmp_path / "b.ass"), b_normal[1], b_normal[2],
            None, None, None, None, "none",
        ))
        db.execute(insert, (
            "c", 3, "c.part", str(videos["c"]), str(c_other[0]), "1", "1",
            str(c_main[0]), c_main[1], c_main[2], "completed", "completed",
        ))
        db.execute("INSERT INTO app_state(key, value) VALUES ('ass_layout:b', '1')")

    engine = open_database(db_path, 1000)
    try:
        # 移行はファイルを動かさない
        assert a_normal[0].is_file() and b_normal[0].is_file()
        assert {seg_id for seg_id, _, _ in legacy_ass_files(engine)} == {"a", "b", "c"}
        assert reconcile_subtitle_replacements(engine) is True
        assert not a_normal[0].exists() and a_main[0].read_text(encoding="utf-8") == "extended"
        assert not b_normal[0].exists() and (tmp_path / "b.ass").read_text(encoding="utf-8") == "standard-b"
        assert c_other[0].read_text(encoding="utf-8") == "someone else"
        assert legacy_ass_files(engine) == []
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT COUNT(*) FROM app_state").scalar_one() == 0
            assert conn.scalar(sa.select(segments.c.ass_path).where(segments.c.id == "b")) == str(tmp_path / "b.ass")
    finally:
        engine.dispose()
