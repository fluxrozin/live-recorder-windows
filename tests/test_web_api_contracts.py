"""Web API/画面の入力契約：不正な入力を422/409で拒否し、設定は競合・範囲外・無確認の削除拡大を保存しない。"""

from __future__ import annotations

import hashlib
import os
import socket
from datetime import UTC, datetime
from pathlib import Path

import pytest
import tomlkit
from fastapi.testclient import TestClient

from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions
from live_recorder_windows.folder_dialog import FolderDialogBusy
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service

SID = "a" * 32
SEG = "seg_" + "b" * 12


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def web(tmp_path, request):
    port = _free_port()
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    if getattr(request, "param", None) == "legacy_backup_config":
        document = tomlkit.parse(target.config.read_text(encoding="utf-8"))
        del document["paths"]["backup_dir"]
        target.config.write_bytes(tomlkit.dumps(document).encode("utf-8"))
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    for d in (data, state, recording):
        d.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state, allow_external=False)
    base = f"http://127.0.0.1:{port}"
    client = TestClient(service.app, base_url=base)
    service.h = {"X-CSRF-Token": service.csrf, "Origin": base}
    service.client = client
    service.tmp = tmp_path
    yield service
    engine.dispose()


def _seed_recording(web):
    now = datetime.now(UTC).isoformat()
    video = web.tmp / "clip_seg001.mp4"
    video.write_bytes(b"mp4")
    with web.engine.begin() as conn:
        bid = int(conn.execute(broadcasts.insert().values(
            platform="twitcasting", external_id="m1", account="alice", title="live")).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id=SID, broadcast_id=bid, started_at=now, ended_at=now, recording_state="valid",
            comment_state="complete", mode="instant"))
        conn.execute(segments.insert().values(
            id=SEG, session_id=SID, state="valid", segment_no=1, temporary_path=str(web.tmp / "t.part"),
            path=str(video), started_at=now, duration_ms=1000, srt_state="none", speech_state="none", ass_state="none"))
        conn.execute(comments.insert().values(
            session_id=SID, event_id="c1", author="viewer", body="100%_match", received_at=now))


# ---------------------------------------------------------------- 画面・一覧の絞り込み入力


@pytest.mark.parametrize(
    "query",
    [
        "page=0", "page=abc", "page=99999999", "size=0", "size=100000",
        "platform=youtube", "order=sideways", "author_mode=regex", "kind=video",
        "session_id=not-a-session", "date_from=2026-13-45",
    ],
)
def test_subtitle_search_rejects_malformed_filters(web, query):
    response = web.client.get("/search?" + query)
    assert response.status_code == 422, (query, response.status_code)
    assert "text/html" in response.headers["content-type"]


def test_search_treats_like_wildcards_as_literal_text(web):
    _seed_recording(web)
    hit = web.client.get("/search?q=%25_m&kind=comment")  # 本文の「%_m」そのもの
    miss = web.client.get("/search?q=1_0&kind=comment")  # `_` が任意1文字なら「100」に一致してしまう
    star = web.client.get("/search?q=1%250&kind=comment")  # `%` が任意列なら「100」に一致してしまう
    assert hit.status_code == 200 and "100%_match" in hit.text
    assert "100%_match" not in miss.text and "100%_match" not in star.text


@pytest.mark.parametrize("query", ["state=exploded", "srt=?", "ass=?", "ass_kind=?", "need=maybe", "session_id=zzz", "platform=x"])
def test_speech_listing_rejects_unknown_states(web, query):
    response = web.client.get("/api/v1/speech?" + query)
    assert response.status_code == 422 and response.json()["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize(
    "query",
    ["sync_offset_ms=abc", "sync_offset_ms=600001", "sync_offset_ms=-600001", "use_timeline_shifts=maybe",
     "view=3d", "speaker=nobody", "tag=explode", "view=extended&tag=explode", "kind=video"],
)
def test_segment_viewer_rejects_bad_display_parameters(web, query):
    _seed_recording(web)
    response = web.client.get(f"/recordings/{SID}/timeline?seg={SEG}&" + query)
    assert response.status_code == 422


def test_segment_viewer_accepts_boundary_offsets_and_unknown_segments_are_404(web):
    _seed_recording(web)
    for offset in ("600000", "-600000", "0"):
        assert web.client.get(f"/recordings/{SID}/timeline?seg={SEG}&sync_offset_ms={offset}").status_code == 200
    assert web.client.get(f"/recordings/{SID}/timeline?seg=seg_unknown00000").status_code == 404
    assert web.client.get(f"/recordings/{'0' * 32}/timeline").status_code == 404
    assert web.client.get("/recordings/not-a-session/timeline").status_code == 404


def test_timeline_without_a_segment_shows_session_comments_and_validates_them(web):
    _seed_recording(web)
    page = web.client.get(f"/recordings/{SID}/timeline?seg=all")
    assert page.status_code == 200 and "100%_match" in page.text
    assert web.client.get(f"/recordings/{SID}/timeline?seg=all&order=sideways").status_code == 422
    assert web.client.get(f"/recordings/{SID}/timeline?seg=all&page=0").status_code == 422


def test_recording_detail_partials_distinguish_missing_from_deleted(web):
    _seed_recording(web)
    assert web.client.get(f"/partials/recordings/{SID}").status_code == 200
    assert web.client.get(f"/partials/recordings/{'0' * 32}").status_code == 404
    from live_recorder_windows import maintenance

    maintenance.record_deleted_archive(web.target.control, "c" * 32, "twitcasting", "alice", external_id="m", phase="completed")
    gone = web.client.get(f"/partials/recordings/{'c' * 32}")
    assert gone.status_code == 200 and "<html" not in gone.text.lower()
    quiet = web.client.get(f"/partials/recordings/{'c' * 32}?part=status")
    assert quiet.status_code == 200 and quiet.text == ""


# ---------------------------------------------------------------- 設定の保存


def _settings_state(web):
    body = web.client.get("/api/v1/settings").json()
    return body["revision"], body


def _put(web, **body):
    return web.client.put("/api/v1/settings", json=body, headers=web.h)


def test_settings_revision_is_the_hash_of_the_config_file(web):
    revision, _ = _settings_state(web)
    assert revision == hashlib.sha256(web.target.config.read_bytes()).hexdigest()


def test_backup_directory_file_rejected_at_save_and_reported_at_runtime(web, monkeypatch):
    revision, _ = _settings_state(web)
    folder = web.data_dir / "backup-location"
    folder.write_bytes(b"user file")
    values = {"paths.backup_dir": str(folder)}
    response = _put(web, revision=revision, values=values)
    assert response.status_code == 422 and "paths.backup_dir" in response.text
    assert _settings_state(web)[0] == revision
    folder.unlink()
    assert _put(web, revision=revision, values=values).status_code == 200
    # 設定・開始時の検査を通過後、mkdir の直前に同名の通常ファイルが現れる。
    mkdir = Path.mkdir

    def replace_before_mkdir(path, *args, **kwargs):
        if path == folder and not path.exists():
            path.write_bytes(b"replacement")
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", replace_before_mkdir)
    failed = web.run_backup(automatic=True)
    assert failed["state"] == "failed" and failed["reason"] in web.client.get("/system").text
    assert web.run_backup(automatic=True) is None
    response = web.client.post("/api/v1/backups", headers=web.h)
    assert response.status_code == 409 and "書き込めません" in response.text
    assert folder.read_bytes() == b"replacement"


@pytest.mark.parametrize("web", ["legacy_backup_config"], indirect=True)
def test_settings_save_backup_directory_in_legacy_config(web):
    raw = web.target.config.read_bytes()
    revision, _ = _settings_state(web)
    assert revision == hashlib.sha256(raw).hexdigest()
    backup_dir = web.data_dir / "custom-backups"
    values = {"paths.backup_dir": str(backup_dir)}

    saved = _put(web, revision=revision, values=values)
    assert saved.status_code == 200
    current_revision, settings = _settings_state(web)
    assert current_revision == saved.json()["revision"] == web.config_generation
    assert settings["values"]["paths.backup_dir"] == str(backup_dir)
    assert settings["effective"]["paths.backup_dir"] == str(backup_dir)
    assert _put(web, revision=revision, values=values).status_code == 409

    created = web.client.post("/api/v1/backups", headers=web.h)
    assert created.status_code == 201
    assert (backup_dir / created.json()["name"]).is_file()


@pytest.mark.parametrize(
    "body",
    [
        {}, {"revision": "x"}, {"values": {"logging.log_level": "INFO"}},
        {"revision": 5, "values": {"logging.log_level": "INFO"}},
        {"revision": "x", "values": {}}, {"revision": "x", "values": []},
        {"revision": "x", "values": {"logging.log_level": "INFO"}, "extra": 1},
        {"revision": "x", "values": {"logging.log_level": "INFO"}, "confirm_retention_expansion": "yes"},
    ],
)
def test_malformed_settings_requests_are_rejected(web, body):
    assert _put(web, **body).status_code == 422


def test_unknown_or_uneditable_keys_are_reported_per_key(web):
    revision, _ = _settings_state(web)
    response = _put(web, revision=revision, values={"credentials.hf_token_env": "X", "nope.nothing": 1})
    assert response.status_code == 422
    assert set(response.json()["error"]["fields"]) == {"credentials.hf_token_env", "nope.nothing"}


def test_stale_revision_never_overwrites_a_concurrent_change(web):
    before = web.target.config.read_bytes()
    response = _put(web, revision="0" * 64, values={"logging.log_level": "DEBUG"})
    assert response.status_code == 409
    assert web.target.config.read_bytes() == before


def test_wrongly_typed_or_out_of_range_values_are_rejected_without_writing(web):
    revision, _ = _settings_state(web)
    before = web.target.config.read_bytes()
    bad_type = _put(web, revision=revision, values={"server.web_port": "not-a-number"})
    assert bad_type.status_code == 422 and "server.web_port" in bad_type.json()["error"]["fields"]
    out_of_range = _put(web, revision=revision, values={"logging.log_level": "TRACE"})
    assert out_of_range.status_code == 422
    too_low = _put(web, revision=revision, values={"server.web_port": 80})
    assert too_low.status_code == 422
    assert web.target.config.read_bytes() == before


def test_a_valid_change_is_persisted_applied_live_and_returns_the_new_revision(web):
    revision, _ = _settings_state(web)
    response = _put(web, revision=revision, values={"logging.log_level": "DEBUG"})
    assert response.status_code == 200, response.text
    new_revision = response.json()["revision"]
    assert new_revision != revision and new_revision == hashlib.sha256(web.target.config.read_bytes()).hexdigest()
    assert 'log_level = "DEBUG"' in web.target.config.read_text(encoding="utf-8")
    assert web.settings["logging"]["log_level"] == "DEBUG"
    # 古い版でもう一度保存すると拒否される
    assert _put(web, revision=revision, values={"logging.log_level": "INFO"}).status_code == 409


def test_restart_required_settings_are_saved_but_not_applied_live(web):
    revision, _ = _settings_state(web)
    port = web.settings["server"]["web_port"]
    new_port = _free_port()
    response = _put(web, revision=revision, values={"server.web_port": new_port})
    assert response.status_code == 200 and "server.web_port" in response.json()["pending_restart"]
    assert web.settings["server"]["web_port"] == port
    assert f"web_port = {new_port}" in web.target.config.read_text(encoding="utf-8")


def test_widening_automatic_deletion_needs_explicit_confirmation(web):
    revision, _ = _settings_state(web)
    values = {"storage.auto_delete_enabled": True, "storage.archive_retention_days": 30}
    before = web.target.config.read_bytes()
    blocked = _put(web, revision=revision, values=values)
    assert blocked.status_code == 409 and "confirm_retention_expansion" in blocked.json()["error"]["fields"]
    assert web.target.config.read_bytes() == before
    ok = _put(web, revision=revision, values=values, confirm_retention_expansion=True)
    assert ok.status_code == 200, ok.text
    from live_recorder_windows.maintenance import check_retention_approval

    assert check_retention_approval(web.target.control, web.settings)[0] is True  # 承認が記録される


def test_config_changed_outside_the_process_blocks_further_saves(web):
    revision, _ = _settings_state(web)
    path = web.target.config
    path.write_bytes(path.read_bytes() + b"\n# edited by hand\n")
    new_revision = hashlib.sha256(path.read_bytes()).hexdigest()
    response = _put(web, revision=new_revision, values={"logging.log_level": "DEBUG"})
    assert response.status_code == 409 and "プロセス外" in response.json()["error"]["message"]
    assert revision != new_revision


def test_recording_root_cannot_change_while_a_migration_or_reconcile_runs(web, monkeypatch):
    revision, _ = _settings_state(web)
    monkeypatch.setattr(type(web.migrator), "running", property(lambda self: True))
    response = _put(web, revision=revision, values={"paths.recording_root": str(web.tmp / "elsewhere")})
    assert response.status_code == 409 and "移行" in response.json()["error"]["message"]


def test_recording_root_must_be_a_local_absolute_path(web):
    revision, _ = _settings_state(web)
    for bad in ("relative\\dir", "\\\\server\\share\\x", "C:\\a\\..\\b"):
        response = _put(web, revision=revision, values={"paths.recording_root": bad})
        assert response.status_code == 422, bad


# ---------------------------------------------------------------- フォルダ選択・認証情報


def _browse(web, **body):
    return web.client.post("/api/v1/settings/recording-root/browse", json=body, headers=web.h)


@pytest.mark.parametrize("body", [{"initial": 5}, {"other": "x"}, {"initial": "x" * 32768}])
def test_folder_browse_rejects_malformed_requests(web, body):
    assert _browse(web, **body).status_code == 422


def test_folder_browse_outcomes(web, monkeypatch):
    chosen = web.tmp / "chosen"
    chosen.mkdir()
    seen = []

    def pick(initial):
        seen.append(initial)
        return outcome["value"]

    web.web.pick_folder = pick
    outcome = {"value": None}
    assert _browse(web).json() == {"cancelled": True}
    outcome["value"] = str(chosen)
    assert _browse(web, initial=str(chosen)).json() == {"cancelled": False, "path": str(chosen.resolve())}
    assert seen[-1] == str(chosen)
    for bad in (str(web.tmp / "missing"), "relative", "", 5, "C:\\" + "x" * 300):
        outcome["value"] = bad
        assert _browse(web).status_code == 422, bad

    def busy(_initial):
        raise FolderDialogBusy()

    def broken(_initial):
        raise OSError("no desktop")

    web.web.pick_folder = busy
    assert _browse(web).status_code == 409
    web.web.pick_folder = broken
    assert _browse(web).status_code == 503


@pytest.mark.parametrize("body", [{}, {"value": ""}, {"value": 5}, {"value": "x", "extra": 1}])
def test_credential_writes_require_a_non_empty_string_value(web, body):
    ref = next(k for k in ("hf_token", "tiktok_session_id", "twitcasting_client_id") if web.client.get("/api/v1/settings").status_code)
    response = web.client.put(f"/api/v1/credentials/{ref}", json=body, headers=web.h)
    assert response.status_code in (404, 422)


def test_unknown_credential_reference_is_not_found(web):
    assert web.client.get("/api/v1/credentials/not_a_real_ref/state").status_code == 404
    assert web.client.put("/api/v1/credentials/not_a_real_ref", json={"value": "x"}, headers=web.h).status_code == 404
    assert web.client.delete("/api/v1/credentials/not_a_real_ref", headers=web.h).status_code == 404


def test_credential_readback_failure_after_replace(web, monkeypatch):
    ref = "twitcasting_client_id_env"
    name = web.settings["credentials"][ref]
    monkeypatch.delenv(name, raising=False)
    endpoint = f"/api/v1/credentials/{ref}"
    path = web.secrets.path
    replace = os.replace
    read = Path.read_text
    blocked = False

    def after_replace(src, dst, **kwargs):
        nonlocal blocked
        replace(src, dst, **kwargs)
        if Path(dst) == path:
            blocked = True

    def fail_read(file, *args, **kwargs):
        if file == path and blocked:
            raise PermissionError("synthetic readback failure")
        return read(file, *args, **kwargs)

    monkeypatch.setattr(os, "replace", after_replace)
    monkeypatch.setattr(Path, "read_text", fail_read)
    for method, state in (("PUT", "stored"), ("DELETE", "unset")):
        body = {"json": {"value": "fake-readback"}} if method == "PUT" else {}
        response = web.client.request(method, endpoint, headers=web.h, **body)
        assert blocked and response.status_code == 503
        assert web.client.get(endpoint + "/state").status_code == 503
        assert web.client.get("/api/v1/credentials/hf_token_env/state").status_code == 200
        html = web.client.get("/settings").text
        assert "fake-readback" not in html
        assert f'data-secret-set="{ref}" disabled' in html
        assert web.client.delete(endpoint, headers=web.h).status_code == 503
        blocked = False
        assert web.client.get(endpoint + "/state").json() == {"ref": ref, "state": state}
        assert web.secrets.get(name) is None  # 稼働中の実効値は変わらない
