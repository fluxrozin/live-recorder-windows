"""独立横断レビュー指摘（R-01〜R-09）の回帰・接続検証。"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
import tomlkit
from fastapi.testclient import TestClient

from live_recorder_windows.capture import safe_streamer_dir
from live_recorder_windows.database import broadcasts, comments, open_database, retry_budgets, segments, sessions
from live_recorder_windows.external import Budget
from live_recorder_windows.files import file_identity
from live_recorder_windows.maintenance import (
    RESTORE_MARKER,
    backup_database,
    check_retention_approval,
    diagnose,
    execute_stopped_restore,
    record_retention_approval,
    rollback_pending_restore,
    run_retention_sweep,
)
from live_recorder_windows.media import MediaTools
from live_recorder_windows.models import ModelManager
from live_recorder_windows.monitor import make_probe_fn
from live_recorder_windows.recorder import Events
from live_recorder_windows.recovery import inspect as recovery_inspect
from live_recorder_windows.retry_budget import budget_owner_key, reserve_attempt, suppress_broadcast_auto
from live_recorder_windows.runtime import Target, json_bytes, prepare_dedicated, status, write_new
from live_recorder_windows.secrets_env import Secrets
from live_recorder_windows.server import Service, start
from live_recorder_windows.twitcasting import run_anonymous_ws_helper


def _make_sample_mp4(path: Path) -> None:
    tools = MediaTools.resolve()
    subprocess.run([
        str(tools.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=duration=1:size=160x90:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
    ], check=True, timeout=30)


@pytest.mark.parametrize("state", ["valid-0008", "damaged-0008-in-wal"])
def test_legacy_rollback_validates_prior_schema_before_normal_start(tmp_path, browser_port, state):
    from live_recorder_windows import cli
    from live_recorder_windows.database import SCHEMA_REVISION

    root = tmp_path.resolve() / "legacy"
    prepare_dedicated(Path.cwd(), root, browser_port)
    target = Target.resolve(root)
    _, settings = target.load()
    data = target.directories(settings)[0]
    data.mkdir()
    write_new(data / ".live-recorder-owner.json", json_bytes({"project_root": str(root), "path": str(data)}))
    db_path = data / "live-recorder.sqlite3"
    open_database(db_path, 1000).dispose()
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("ALTER TABLE broadcasts DROP COLUMN last_seen_live_at")
        db.execute("UPDATE alembic_version SET version_num = '0008'")
        db.execute("INSERT INTO broadcasts(platform, external_id, account) VALUES ('fixture','prior-broadcast','test')")
    damaged = state == "damaged-0008-in-wal"
    if damaged:
        # 未チェックポイントのWALにだけ欠損を残す。正常に見える本体だけで判定してはいけない。
        subprocess.run([
            sys.executable, "-c",
            "import os, sqlite3, sys\n"
            "db = sqlite3.connect(sys.argv[1])\n"
            "db.execute('DROP TABLE comments')\n"
            "db.commit()\n"
            "os._exit(0)",
            str(db_path),
        ], check=True, timeout=10)
        assert Path(f"{db_path}-wal").stat().st_size > 0
    marker = target.control / "restore.json"
    marker_raw = json_bytes({"project_root": str(root)})
    request_raw = json_bytes({"kind": "restore", "project_root": str(root)})
    write_new(marker, marker_raw)
    write_new(target.maint_request_file, request_raw)
    def database_files():
        return {p.name: p.read_bytes() for p in data.glob(f"{db_path.name}*")}

    original = database_files()
    args = ["--project-root", str(root)]
    code = cli.main([*args, "recovery", "rollback", "--confirm"])
    assert database_files() == original
    if damaged:
        assert code == 1
        assert marker.read_bytes() == marker_raw and target.maint_request_file.read_bytes() == request_raw
        assert cli.main([*args, "start"]) == 1
        return

    assert code == 0
    assert not marker.exists() and not target.maint_request_file.exists()
    with subprocess.Popen([sys.executable, "-m", "live_recorder_windows.cli", *args, "start"]) as backend:
        try:
            deadline = time.monotonic() + 30
            while status(target)[0]["state"] != "running":
                assert backend.poll() is None and time.monotonic() < deadline
                time.sleep(0.1)
            assert cli.main([*args, "stop"]) == 0
            assert backend.wait(timeout=15) == 0
        finally:
            if backend.poll() is None:
                backend.kill()
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (SCHEMA_REVISION,)
        assert db.execute("SELECT external_id, last_seen_live_at FROM broadcasts").fetchall() == [("prior-broadcast", None)]


def test_r01_pending_restore_marker_blocks_start_and_allows_rollback(tmp_path):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18101)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, _ = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    write_new(data / ".live-recorder-owner.json", json_bytes({"project_root": str(root), "path": str(data)}))
    db_path = data / "live-recorder.sqlite3"
    open_database(db_path, 5000).dispose()

    backup_path = target.control / "restore-backup-test.sqlite3"
    backup_path.write_bytes(db_path.read_bytes())
    write_new(target.control / RESTORE_MARKER, json_bytes({
        "project_root": str(target.root),
        "db_path": str(db_path),
        "backup_path": str(backup_path),
        "candidate_path": str(backup_path),
        "db_identity": file_identity(db_path),
        "backup_identity": file_identity(backup_path),
        "started_at": datetime.now(UTC).isoformat(),
    }))

    # Normal start MUST be blocked while restore-pending.json exists.
    with pytest.raises(ValueError, match="未完了の復元"):
        start(target)
    st, _ = status(target)
    assert st["state"] == "unknown" and st["restart_allowed"] is False

    # Read-only inspect and diagnose still work and surface restore_pending.
    insp = recovery_inspect(target)
    assert insp["restore_pending"] is True
    diag, code = diagnose(target)
    assert code == 2 and diag["components"]["maintenance"]["restore_pending"] is True

    # Rollback succeeds despite pending marker and clears it.
    rb = rollback_pending_restore(target)
    assert rb["state"] == "rolled_back"
    assert not (target.control / RESTORE_MARKER).exists()
    st_after, _ = status(target)
    assert st_after["state"] == "stopped"


def test_r02_r03_budget_short_lock_monitor_probes_model_download_and_anon_ws(tmp_path):
    # 1) Budget lock is short-lived and allows concurrent callers.
    lock_file = tmp_path / "external.lock"
    budget_file = tmp_path / "external-budget.sqlite3"
    budget = Budget(budget_file, lock_path=lock_file)
    budget.reserve("scope-a", maximum=10, seconds=60, expires=time.time() + 60)
    # Lock must be released immediately after reserve() returns.
    budget.reserve("scope-b", maximum=10, seconds=60, expires=time.time() + 60)

    # 2) make_probe_fn works for both TikTok and TwitCasting with injected mock HTTP.
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18102)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    secrets_store = Secrets(root)
    secrets_store.stored[settings["credentials"]["twitcasting_client_id_env"]] = "cid"
    secrets_store.stored[settings["credentials"]["twitcasting_client_secret_env"]] = "csec"

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        if "tiktok.com" in str(request.url):
            return httpx.Response(200, json={"data": {"liveRoom": {"status": 2, "streamId": "555", "roomId": "666", "title": "tt"}}})
        return httpx.Response(200, json={"movie": {"id": "777", "is_live": True, "is_protected": False, "is_membership": False, "is_premier": False, "title": "tc"}})

    with httpx.Client(transport=httpx.MockTransport(_mock_transport)) as mock_http:
        probe = make_probe_fn(target, settings, secrets_store, http_client=mock_http)
        tt = probe("tiktok", "alice")
        assert tt.state == "LIVE" and tt.broadcast is not None and tt.broadcast.external_id == "555"
        tc = probe("twitcasting", "bob")
        assert tc.state == "LIVE" and tc.broadcast is not None and tc.broadcast.external_id == "777"

    # 3) ModelManager real explicit download pipeline (injected local downloader + HF token pass-through).
    received_tokens: list[str | None] = []
    secrets_store.stored[settings["credentials"]["hf_token_env"]] = "hf_test_token_val"

    def _fake_download(repo_id: str, staging_dir: Path, token: str | None) -> str:
        received_tokens.append(token)
        (staging_dir / "model.bin").write_bytes(b"bin")
        (staging_dir / "config.json").write_text("{}", encoding="utf-8")
        return "rev12345"

    mgr = ModelManager(data, settings, secrets_store, Events(), allow_download=True, download_fn=_fake_download)
    req = mgr.request_download("large-v3")
    assert req["state"] == "downloading"
    for _ in range(50):
        if mgr.is_ready("large-v3"):
            break
        time.sleep(0.05)
    assert mgr.is_ready("large-v3")
    assert received_tokens == ["hf_test_token_val"]
    assert mgr.read_manifest("large-v3")["revision"] == "rev12345"

    # 4) TwitCasting anonymous WS helper updates anonymous_number on matching comment.
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        now = datetime.now(UTC).isoformat()
        sid = "3" * 32
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(platform="twitcasting", external_id="777", account="bob", title="tc")).inserted_primary_key[0])
            conn.execute(sessions.insert().values(id=sid, broadcast_id=bid, started_at=now, recording_state="active", comment_state="active", mode="auto"))
            conn.execute(comments.insert().values(
                session_id=sid, event_id="9001", posted_at=now, received_at=now,
                author="匿名コメント", body="hi", is_anonymous=True, anonymous_number=None, saved_at=now,
            ))

        stop_ev = threading.Event()

        class FakeWS:
            def __init__(self):
                self.sent = False

            async def recv(self):
                if not self.sent:
                    self.sent = True
                    return json.dumps([{"type": "comment", "id": 9001, "isAnonymous": True, "author": {"name": "匿名コメント#42"}}])
                stop_ev.set()
                raise TimeoutError

        @asynccontextmanager
        async def _fake_connect(_url: str):
            yield FakeWS()

        run_anonymous_ws_helper(engine, sid, "777", "wss://example.invalid", settings, stop_ev, connect_fn=_fake_connect)
        with engine.connect() as conn:
            anon_num = conn.scalar(sa.select(comments.c.anonymous_number).where(comments.c.event_id == "9001"))
        assert anon_num == 42
    finally:
        engine.dispose()


def test_r04_streamer_dir_cross_platform_reserved_and_collision(tmp_path):
    engine = open_database(tmp_path / "dirs.sqlite3", 5000)
    try:
        # Same normalized ID maps to the exact same folder across services (no platform prefix).
        d1 = safe_streamer_dir(engine, "shared_user")
        d2 = safe_streamer_dir(engine, "SHARED_USER")
        assert d1 == "shared_user" and d2 == d1

        # Windows reserved names get safe suffixed mapping and remain persisted.
        d_con = safe_streamer_dir(engine, "con")
        assert d_con != "con" and d_con.startswith("con_")
        assert safe_streamer_dir(engine, "CON") == d_con

        # Colliding distinct IDs ("c:foo" vs "c_foo") are disambiguated and never overwrite each other.
        d_colon = safe_streamer_dir(engine, "c:foo")
        d_under = safe_streamer_dir(engine, "c_foo")
        assert d_colon != d_under
        assert d_under == "c_foo"
    finally:
        engine.dispose()


def test_retention_approval_stays_held_if_save_is_interrupted(tmp_path, monkeypatch):
    from live_recorder_windows import recovery
    from live_recorder_windows.maintenance import save_operating_config

    root = tmp_path / "inst"
    prepare_dedicated(Path.cwd(), root, 18105)
    target = Target.resolve(root)
    _, settings = target.load()
    settings["storage"].update(auto_delete_enabled=True, min_free_gib=50)
    record_retention_approval(target.control, True, 0, min_gib=settings["storage"]["min_free_gib"])
    document = tomlkit.parse(target.config.read_text(encoding="utf-8"))
    document["storage"]["auto_delete_enabled"] = True
    document["storage"]["min_free_gib"] = 50
    content = tomlkit.dumps(document).encode("utf-8")

    def fail(*_):
        raise OSError("simulated interruption")

    monkeypatch.setattr(recovery, "save_last_good", fail)
    with pytest.raises(OSError):
        save_operating_config(target, content, settings, retention_changed=True)
    allowed, reason = check_retention_approval(target.control, settings)
    assert not allowed and "中断" in reason


def test_r05_r06_r07_r08_r09_web_contracts_retention_restore_and_tz_dates(tmp_path):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18105)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    db_path = data / "live-recorder.sqlite3"
    engine = open_database(db_path, 5000)

    try:
        service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state)
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{settings['server']['web_port']}")
        headers = {"X-CSRF-Token": service.csrf, "Origin": f"http://127.0.0.1:{settings['server']['web_port']}"}

        # R-08: /redoc disabled (404), /docs serves local Swagger UI with zero external CDN URLs.
        assert client.get("/redoc").status_code == 404
        docs_res = client.get("/docs")
        assert docs_res.status_code == 200
        assert "/static/vendor/swagger-ui/swagger-ui-bundle.js" in docs_res.text
        assert "cdn.jsdelivr.net" not in docs_res.text
        assert client.get("/static/vendor/swagger-ui/swagger-ui-bundle.js").status_code == 200

        # R-08: インライン style は、目安位置とアバター色の2種類だけ。
        allowed_style = re.compile(r"^--mark: \d{1,3}%$|^background: #[0-9a-fA-F]{6}; color: #fff;$")
        for path in ("/", "/streamers", "/recordings", "/search", "/system", "/system/logs", "/settings"):
            res = client.get(path)
            assert res.status_code == 200, path
            styles = re.findall(r'\sstyle="([^"]*)"', res.text)
            assert all(allowed_style.fullmatch(item) for item in styles), f"inline style found in {path}: {styles}"

        sys_html = client.get("/system").text
        assert 'id="protection-form"' not in sys_html and 'id="restart-stage"' not in sys_html
        assert client.post("/api/v1/maintenance/restart/stage", headers=headers).status_code == 405

        # R-07: recording_root updates live (not pending_restart); retention expansion requires confirmation.
        cur = client.get("/api/v1/settings").json()
        new_rec = root / "recordings_alt"
        new_rec.mkdir()
        r_root = client.put("/api/v1/settings", json={"revision": cur["revision"], "values": {"paths.recording_root": str(new_rec)}}, headers=headers)
        assert r_root.status_code == 200 and "paths.recording_root" not in r_root.json()["pending_restart"]
        # Revert recording_root for subsequent test steps.
        r_back = client.put("/api/v1/settings", json={"revision": r_root.json()["revision"], "values": {"paths.recording_root": str(rec)}}, headers=headers)
        assert r_back.status_code == 200

        # Retention expansion without confirmation -> 409; with confirmation -> 200.
        r_no_conf = client.put(
            "/api/v1/settings",
            json={"revision": r_back.json()["revision"], "values": {"storage.auto_delete_enabled": True, "storage.archive_retention_days": 30}},
            headers=headers,
        )
        assert r_no_conf.status_code == 409
        r_conf = client.put(
            "/api/v1/settings",
            json={
                "revision": r_back.json()["revision"],
                "values": {"storage.auto_delete_enabled": True, "storage.archive_retention_days": 30},
                "confirm_retention_expansion": True,
            },
            headers=headers,
        )
        assert r_conf.status_code == 200
        assert check_retention_approval(target.control, service.settings)[0] is True

        # Direct TOML shortening without approval is caught and held.
        shortened = dict(service.settings)
        shortened["storage"] = {**service.settings["storage"], "archive_retention_days": 7}
        assert check_retention_approval(target.control, shortened)[0] is False

        revision = r_conf.json()["revision"]
        updated = client.put("/api/v1/settings", headers=headers, json={
            "revision": revision, "values": {"storage.min_free_gib": 10},
            "confirm_retention_expansion": True,
        })
        assert updated.status_code == 200
        tightened = {**service.settings, "storage": {**service.settings["storage"], "min_free_gib": 20}}
        assert check_retention_approval(target.control, tightened)[0] is False

        # R-09: Timezone-aware date filters & invalid date rejection (Asia/Tokyo = UTC+9).
        assert client.get("/recordings?date_from=2026-02-31").status_code == 422
        assert client.get("/recordings?date_from=2026-11-28&date_to=2026-11-27").status_code == 422

        # Seed two sessions: one at 2026-11-26T16:00:00+00:00 (= 2026-11-27 01:00 JST) and one expired 40 days ago.
        jst_sid = "4" * 32
        old_sid = "5" * 32
        old_mp4 = rec / "expired_user" / "2026-10-01" / "fixture_expired_user_20261001_000000_live_s001.mp4"
        old_mp4.parent.mkdir(parents=True, exist_ok=True)
        _make_sample_mp4(old_mp4)
        vol, fid = file_identity(old_mp4)
        expired_at = (datetime.now(UTC) - timedelta(days=40)).isoformat()
        with engine.begin() as conn:
            bid1 = int(conn.execute(broadcasts.insert().values(platform="fixture", external_id="tz1", account="tzuser", title="t")).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=jst_sid, broadcast_id=bid1, started_at="2026-11-26T16:00:00+00:00",
                ended_at="2026-11-26T16:05:00+00:00", recording_state="valid", comment_state="complete", mode="instant",
            ))
            bid2 = int(conn.execute(broadcasts.insert().values(platform="fixture", external_id="exp1", account="expired_user", title="old")).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=old_sid, broadcast_id=bid2, started_at=expired_at, ended_at=expired_at,
                recording_state="valid", comment_state="complete", mode="instant",
            ))
            conn.execute(segments.insert().values(
                id=old_sid, session_id=old_sid, state="valid", temporary_path=str(old_mp4.with_suffix(".part")),
                path=str(old_mp4), volume_id=str(vol), file_id=str(fid), duration_ms=1000,
                started_at=expired_at, size_bytes=old_mp4.stat().st_size, raw_retained=False, segment_no=1,
            ))

        # 2026-11-26T16:00Z is 2026-11-27 01:00 JST -> appears in JST 2026-11-27, NOT in JST 2026-11-26!
        assert jst_sid in client.get("/recordings?date_from=2026-11-27&date_to=2026-11-27").text
        assert jst_sid not in client.get("/recordings?date_from=2026-11-26&date_to=2026-11-26").text

        # R-07: Automatic retention sweep deletes expired archive (40d > 30d) and leaves recent one.
        record_retention_approval(target.control, True, 30, max_gib=50, min_gib=service.settings["storage"]["min_free_gib"])
        sweep = run_retention_sweep(engine, target.control, service.settings, active_session_ids=set())
        assert sweep["deleted"] == 1 and not old_mp4.exists()

        # Backup BEFORE setting suppression & budget consumption, then verify restore preserves both (non-rollback!).
        pre_backup = tmp_path / "pre-sup-backup.sqlite3"
        backup_database(db_path, pre_backup)
        assert pre_backup.is_file()

        suppress_broadcast_auto(engine, bid1, "manual_stop")
        bkey = budget_owner_key("auto", bid1, jst_sid, "recording")
        reserve_attempt(engine, owner_key=bkey, job_kind="recording", max_attempts=3)
        reserve_attempt(engine, owner_key=bkey, job_kind="recording", max_attempts=3)
    finally:
        engine.dispose()

    restored = execute_stopped_restore(target, pre_backup)
    assert restored["state"] == "restored"
    assert restored["preserved_suppressions"] >= 1
    assert restored["preserved_budgets"] >= 1

    # R-06: Stale endpoint.json with free lock & no stop-intent -> restart_allowed=True; with stop-intent -> False.
    write_new(target.endpoint, json_bytes({"project_root": str(target.root), "instance_id": "crash-inst", "settings": settings}))
    target.run_lock.touch(exist_ok=True)
    assert status(target)[0]["restart_allowed"] is True
    write_new(target.stop_intent_file, json_bytes({"instance_id": "crash-inst", "intent": "manual_stop"}))
    assert status(target)[0]["restart_allowed"] is False
    with pytest.raises(ValueError, match="正常停止"):
        start(target, auto_restart=True)
    target.endpoint.unlink(missing_ok=True)
    target.stop_intent_file.unlink(missing_ok=True)

    # R-08: diagnose returns valid JSON + exit code 2 even when directories() fails (e.g. overlapping paths).
    doc = tomlkit.parse(target.config.read_text(encoding="utf-8"))
    doc["paths"]["state_dir"] = doc["paths"]["data_dir"]
    target.config.write_text(tomlkit.dumps(doc), encoding="utf-8")
    diag_err, diag_code = diagnose(target)
    assert diag_code == 2 and any(e["code"] == "DIRECTORY_INVALID" for e in diag_err["errors"])


# ------------------------------------------------------------ RV2-01 .. RV2-10 回帰試験
def test_rv2_01_subtitle_delete_failure_and_ass_last_good_protection(tmp_path):
    from live_recorder_windows.configuration import read_toml
    from live_recorder_windows.subtitles import SubtitlePipeline

    _, settings = read_toml(Path("config.toml"))
    engine = open_database(tmp_path / "rv2_01.sqlite3", 5000)
    try:
        mp4 = tmp_path / "sample.mp4"
        _make_sample_mp4(mp4)
        vol, fid = file_identity(mp4)
        speech_file = tmp_path / "sample.speech.srt"
        speech_file.write_text("1\n00:00:00,000 --> 00:00:01,000\nhello\n", encoding="utf-8")
        ass_file = tmp_path / "sample.ass"
        ass_file.write_text("[Script Info]\nTitle: good\n", encoding="utf-8")
        ass_vol, ass_fid = file_identity(ass_file)
        now = datetime.now(UTC).isoformat()
        sid = "a" * 32
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(platform="fixture", external_id="rv2-01", account="u1", title="t")).inserted_primary_key[0])
            conn.execute(sessions.insert().values(id=sid, broadcast_id=bid, started_at=now, ended_at=now, recording_state="valid", comment_state="complete", mode="instant"))
            conn.execute(segments.insert().values(
                id="seg_rv2_01", session_id=sid, state="valid", temporary_path=str(tmp_path / "p.part"),
                path=str(mp4), volume_id=str(vol), file_id=str(fid), duration_ms=1000, started_at=now,
                size_bytes=mp4.stat().st_size, raw_retained=False, segment_no=1,
                srt_state="empty", speech_state="ready", speech_path=str(speech_file),
                speech_volume_id="999999", speech_file_id="999999",  # intentionally mismatched identity
                ass_state="ready", ass_path=str(ass_file), ass_last_good_path=str(ass_file),
                ass_volume_id=str(ass_vol), ass_file_id=str(ass_fid), ass_partial=False,
            ))

        pipe = SubtitlePipeline(engine, settings, None, Events())
        # 1) _finish_speech_empty must NOT clear speech_path/identity when remove_owned fails!
        seg_row = None
        with engine.connect() as conn:
            seg_row = conn.execute(sa.select(segments).where(segments.c.id == "seg_rv2_01")).first()
        pipe._finish_speech_empty(seg_row, "no_speech", time.monotonic())
        with engine.connect() as conn:
            after = conn.execute(sa.select(segments).where(segments.c.id == "seg_rv2_01")).first()
        assert after.speech_state == "failed"
        assert after.speech_path == str(speech_file)
        assert speech_file.exists()

        # 2) run_ass_for_segment must NOT overwrite complete ass_last_good_path with partial ASS when speech is failed!
        srt_file = tmp_path / "sample.srt"
        srt_file.write_text("1\n00:00:00,000 --> 00:00:01,000\nuser: comment line\n", encoding="utf-8")
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg_rv2_01").values(
                srt_state="valid", srt_path=str(srt_file),
            ))
        res = pipe.run_ass_for_segment("seg_rv2_01")
        assert res["ass_state"] == "failed" and res["preserved_last_good"] is True
        with engine.connect() as conn:
            after_ass = conn.execute(sa.select(segments).where(segments.c.id == "seg_rv2_01")).first()
        assert after_ass.ass_partial is False
        assert after_ass.ass_needs_regen is True
        assert ass_file.read_text(encoding="utf-8") == "[Script Info]\nTitle: good\n"
    finally:
        engine.dispose()


def test_ass_completion_follows_subtitle_inputs_not_comment_collection(tmp_path):
    """収集が一部のみでも、両字幕入力が正常終端なら統合ASSは完了にする。"""
    from live_recorder_windows.configuration import read_toml
    from live_recorder_windows.subtitles import SubtitlePipeline

    def cue(name: str, text: str) -> None:
        name_path = tmp_path / name
        name_path.write_text(f"1\n00:00:00,100 --> 00:00:00,800\n{text}\n", encoding="utf-8")

    _, settings = read_toml(Path("config.toml"))
    engine = open_database(tmp_path / "ass_collection.sqlite3", 5000)
    try:
        source = tmp_path / "source.mp4"
        _make_sample_mp4(source)
        now = datetime.now(UTC).isoformat()
        sid = "c" * 32
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="fixture", external_id="ass-collection", account="u1", title="t",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=now, ended_at=now,
                recording_state="valid", comment_state="partial", mode="instant",
            ))

        def add_segment(seg_id: str, stem: str, *, comment: str | None, prior_ass: str | None = None) -> Path:
            video = tmp_path / f"{stem}.mp4"
            video.write_bytes(source.read_bytes())
            vol, fid = file_identity(video)
            cue(f"{stem}_speech.srt", "発話")
            speech = tmp_path / f"{stem}_speech.srt"
            speech_vol, speech_fid = file_identity(speech)
            values = {
                "id": seg_id, "session_id": sid, "state": "valid",
                "temporary_path": str(tmp_path / f"{stem}.part"),
                "path": str(video), "volume_id": str(vol), "file_id": str(fid),
                "duration_ms": 1000, "started_at": now, "size_bytes": video.stat().st_size,
                "raw_retained": False, "segment_no": int(seg_id[-1]),
                "speech_state": "completed", "speech_path": str(speech),
                "speech_volume_id": str(speech_vol), "speech_file_id": str(speech_fid),
                "ass_state": "pending",
            }
            if comment is None:
                values.update(srt_state="held", srt_error="コメント収集状態: partial")
            else:
                cue(f"{stem}_comment.srt", comment)
                comment_path = tmp_path / f"{stem}_comment.srt"
                comment_vol, comment_fid = file_identity(comment_path)
                values.update(
                    srt_state="valid", srt_path=str(comment_path),
                    srt_volume_id=str(comment_vol), srt_file_id=str(comment_fid),
                )
            if prior_ass is not None:
                ass = video.with_suffix(".ass")
                ass.write_text(prior_ass, encoding="utf-8")
                ass_vol, ass_fid = file_identity(ass)
                values.update(
                    ass_state="completed", ass_path=str(ass), ass_last_good_path=str(ass),
                    ass_volume_id=str(ass_vol), ass_file_id=str(ass_fid), ass_partial=False,
                )
            with engine.begin() as conn:
                conn.execute(segments.insert().values(**values))
            return video

        pipe = SubtitlePipeline(engine, settings, None, Events())
        fresh = add_segment("seg_collect_1", "fresh", comment="保存済みコメント")
        for state in ("partial", "failed", "restricted", "active"):
            with engine.begin() as conn:
                conn.execute(sessions.update().where(sessions.c.id == sid).values(comment_state=state))
            result = pipe.run_ass_for_segment("seg_collect_1")
            assert result["ass_state"] == "completed", state
        with engine.connect() as conn:
            row = conn.execute(sa.select(segments).where(segments.c.id == "seg_collect_1")).first()
        assert row.ass_partial is False and row.ass_error is None and row.ass_needs_regen is False
        assert "保存済みコメント" in fresh.with_suffix(".ass").read_text(encoding="utf-8-sig")

        held = add_segment("seg_collect_2", "held", comment=None)
        held_result = pipe.run_ass_for_segment("seg_collect_2")
        assert held_result["ass_state"] == "partial"
        with engine.connect() as conn:
            held_row = conn.execute(sa.select(segments).where(segments.c.id == "seg_collect_2")).first()
        assert held_row.ass_error == "部分結果：コメント(held)なし"
        assert "発話" in held.with_suffix(".ass").read_text(encoding="utf-8-sig")

        with engine.begin() as conn:
            conn.execute(sessions.update().where(sessions.c.id == sid).values(comment_state="partial"))
        kept = add_segment("seg_collect_3", "kept", comment="置換後コメント", prior_ass="OLD\n")
        kept_result = pipe.run_ass_for_segment("seg_collect_3")
        assert kept_result["ass_state"] == "completed"
        assert kept_result.get("preserved_last_good") is not True
        replaced = kept.with_suffix(".ass").read_text(encoding="utf-8-sig")
        assert "OLD" not in replaced and "置換後コメント" in replaced
    finally:
        engine.dispose()


def test_rv2_02_tiktok_quality_and_comment_client_contract(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from TikTokLive.client.errors import SignAPIError

    from live_recorder_windows import health
    from live_recorder_windows.capture import Broadcast
    from live_recorder_windows.configuration import read_toml
    from live_recorder_windows.tiktok import TIKTOK_QUALITY, collect_tiktok_comments

    # 1) TIKTOK_QUALITY must use real Streamlink TikTok stream names, never "worst" or "ao".
    for val in TIKTOK_QUALITY.values():
        parts = [p.strip() for p in val.split(",")]
        assert "worst" not in parts and "ao" not in parts
        assert "best" in parts

    # 2) collect_tiktok_comments passes web_kwargs.signer_kwargs.sign_api_key, awaits background ws_task, parses CommentEvent.
    _, settings = read_toml(Path("config.toml"))
    settings["comments"]["tiktok"]["retry_initial_delay_seconds"] = 1
    captured_kwargs: dict = {}
    saved_comments: list = []
    stop_ev = threading.Event()

    class FakeClient:
        def __init__(self, unique_id: str, web_kwargs: dict | None = None):
            captured_kwargs["unique_id"] = unique_id
            captured_kwargs["web_kwargs"] = web_kwargs
            self.handlers: dict = {}
            self.room_id = "room-1"
            self.room_info = {"stream_id_str": "stream-999"}
            self.disconnected = False

        def on(self, event_cls):
            def _dec(fn):
                self.handlers[event_cls] = fn
                return fn
            return _dec

        async def start(self, fetch_room_info: bool = True, room_id: int | None = None):
            async def _ws_loop():
                from TikTokLive.events import CommentEvent, ConnectEvent
                if ConnectEvent in self.handlers:
                    await self.handlers[ConnectEvent](SimpleNamespace())
                if CommentEvent in self.handlers:
                    ev = SimpleNamespace(
                        common=SimpleNamespace(msg_id=123456, create_time=1730000000000),
                        user=SimpleNamespace(display_id="viewer01", nick_name="Viewer One"),
                        content="hello tiktok",
                    )
                    await self.handlers[CommentEvent](ev)
                await asyncio.sleep(0.05)
                stop_ev.set()
            return asyncio.create_task(_ws_loop())

        async def disconnect(self):
            self.disconnected = True

    broadcast = Broadcast("tiktok", "streamer01", "stream-999", "live", room_id="room-1")
    budget = Budget(tmp_path / "tt_b.sqlite3", lock_path=tmp_path / "tt_b.lock")
    engine = open_database(tmp_path / "signing-health.sqlite3", 5000)

    class FailedSignClient(FakeClient):
        async def start(self, **kwargs):
            stop_ev.set()
            raise SignAPIError(SignAPIError.ErrorReason.CONNECT_ERROR, "synthetic remote response")

    collect_tiktok_comments(
        broadcast, saved_comments.extend, time.monotonic() + 30, stop_ev,
        budget=budget, expires=time.time() + 60, api_key="euler-secret-key", settings=settings,
        expected_room_id="room-1", client_factory=FailedSignClient, engine=engine,
    )
    signing = next(row for row in health.snapshot(engine) if row["kind"] == "signing")
    assert signing["streak"] == 1 and signing["last_reason"] == "signing_connect_error"
    stop_ev.clear()

    stats = collect_tiktok_comments(
        broadcast, lambda batch: saved_comments.extend(batch),
        time.monotonic() + 30.0, stop_ev,
        budget=budget, expires=time.time() + 60.0,
        api_key="euler-secret-key", settings=settings,
        expected_room_id="room-1", client_factory=FakeClient, engine=engine,
    )
    signing = next(row for row in health.snapshot(engine) if row["kind"] == "signing")
    assert signing["streak"] == 0 and signing["last_success_at"]
    engine.dispose()
    assert stats["state"] == "complete"
    assert captured_kwargs["unique_id"] == "streamer01"
    assert captured_kwargs["web_kwargs"]["signer_kwargs"]["sign_api_key"] == "euler-secret-key"
    assert len(saved_comments) == 1
    assert saved_comments[0].event_id == "123456"
    assert saved_comments[0].author_id == "viewer01"
    assert saved_comments[0].body == "hello tiktok"

    # An independently verified Stream ID becomes available after the Room-only start.
    # The SDK's same Room ID cannot authorize a different Stream ID on a later connection.
    stop_ev.clear()
    saved_comments.clear()
    room_only = Broadcast("tiktok", "streamer01", "room-1", "live", room_id="room-1", id_kind="room")
    confirmed = Broadcast("tiktok", "streamer01", "stream-confirmed", "live", room_id="room-1", id_kind="stream")
    rejected = collect_tiktok_comments(
        room_only, lambda batch: saved_comments.extend(batch),
        time.monotonic() + 30.0, stop_ev,
        budget=budget, expires=time.time() + 60.0, api_key=None, settings=settings,
        client_factory=FakeClient, current_identity=lambda: confirmed,
    )
    assert rejected["reason"] == "identity_mismatch"
    assert saved_comments == []


def test_tiktok_instant_comment_collection_uses_session_broadcast(tmp_path):
    """製品経路は broadcast_id なしで engine と session_id を渡す。関数内 import が sessions を隠すと接続前に落ちる。"""
    import asyncio
    from types import SimpleNamespace

    from live_recorder_windows.capture import Broadcast
    from live_recorder_windows.configuration import read_toml
    from live_recorder_windows.tiktok import collect_tiktok_comments

    _, settings = read_toml(Path("config.toml"))
    settings["comments"]["tiktok"]["retry_initial_delay_seconds"] = 1
    settings["comments"]["collection"]["queue_batch_size"] = 100
    engine = open_database(tmp_path / "app.sqlite3", 5000)
    sid = "d" * 32
    room_id = "7713433533205908232"
    try:
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="stream:999", account="streamer01", room_id=room_id, title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=datetime.now(UTC).isoformat(),
                recording_state="active", comment_state="active", mode="instant",
            ))
        stop_ev = threading.Event()

        class FakeClient:
            def __init__(self, unique_id: str, web_kwargs: dict | None = None):
                self.handlers: dict = {}
                self.room_id = room_id
                self.room_info = {"stream_id_str": "stream-999"}
                self.start_room_id: int | None = None

            def on(self, event_cls):
                def _dec(fn):
                    self.handlers[event_cls] = fn
                    return fn
                return _dec

            async def start(self, fetch_room_info: bool = True, room_id: int | None = None):
                self.start_room_id = room_id

                async def _ws_loop():
                    from TikTokLive.events import CommentEvent, ConnectEvent
                    if ConnectEvent in self.handlers:
                        await self.handlers[ConnectEvent](SimpleNamespace())
                    if CommentEvent in self.handlers:
                        ev = SimpleNamespace(
                            common=SimpleNamespace(msg_id=77, create_time=1730000000000),
                            user=SimpleNamespace(display_id="viewer01", nick_name="Viewer One"),
                            content="hello",
                        )
                        await self.handlers[CommentEvent](ev)
                    assert saved, "100件未満のコメントは接続中に保存する"
                    stop_ev.set()
                    await asyncio.sleep(0.01)
                return asyncio.create_task(_ws_loop())

            async def disconnect(self):
                return None

        broadcast = Broadcast("tiktok", "streamer01", "stream-999", "live", room_id=room_id)
        budget = Budget(tmp_path / "tt_b.sqlite3", lock_path=tmp_path / "tt_b.lock")
        saved: list = []
        created: list = []

        def factory(unique_id: str, web_kwargs: dict | None = None):
            client = FakeClient(unique_id, web_kwargs)
            created.append(client)
            return client

        stats = collect_tiktok_comments(
            broadcast, lambda batch: saved.extend(batch),
            time.monotonic() + 30.0, stop_ev,
            budget=budget, expires=time.time() + 60.0, api_key=None, settings=settings,
            expected_room_id=room_id, client_factory=factory,
            engine=engine, session_id=sid, mode="instant",
        )
        assert created[0].start_room_id == int(room_id)
        assert stats["state"] == "complete"
        assert stats["received"] == 1
        assert saved[0].body == "hello"
        with engine.connect() as conn:
            row = conn.execute(sa.select(sessions).where(sessions.c.id == sid)).one()
            budget_row = conn.execute(sa.select(retry_budgets).where(
                retry_budgets.c.owner_key == f"instant:{sid}:comment",
            )).one()
        assert row.comment_end_reason == "connected"
        assert row.comment_failed == 0
        assert budget_row.job_kind == "comment"
    finally:
        engine.dispose()


def test_history_badges_separate_saved_video_from_confirmed_gaps():
    """確定欠損は「欠損」だけにし、無効・未確定ファイルだけを「一部のみ」にする（再設計Bの rec_result）。"""
    from types import SimpleNamespace

    from jinja2 import Environment, FileSystemLoader, select_autoescape

    env = Environment(
        loader=FileSystemLoader(Path("src/live_recorder_windows/webui/templates")),
        autoescape=select_autoescape(["html"]),
    )
    env.filters["num"] = lambda value: "" if value is None else str(value)
    env.filters["cmt"] = lambda value: str(value)
    badges = env.get_template("_ui.html").module.rec_result

    def render(**fields):
        base = {
            "ended_at": "2026-01-01T00:00:00+00:00", "recording_state": "valid",
            "gap_count": 0, "unverified_count": 0, "comments": 0, "uncertain_gap_count": 0,
        }
        base.update(fields)
        return badges(SimpleNamespace(**base))

    saved_with_gap = render(gap_count=1, comments=2)
    assert "保存済み" in saved_with_gap and "欠損 1" in saved_with_gap
    assert "一部のみ" not in saved_with_gap
    unverified = render(unverified_count=1)
    assert "一部のみ" in unverified and "欠損" not in unverified
    both = render(gap_count=1, unverified_count=1)
    assert "一部のみ" in both and "欠損 1" in both
    tail = render(uncertain_gap_count=1)
    # 未確認区間はピルにせず、主状態の説明と画面外の文言に添える（正常は点＋語、例外だけピル）。
    assert "保存済み" in tail and "末尾など未確認の区間があります" in tail and "一部のみ" not in tail
    assert tail.count('class="pill ') == 0
    assert "中断" in render(ended_at=None)
    assert "コメントのみ" in render(recording_state="invalid", comments=3)
    assert "録画なし" in render(recording_state="invalid")

    # 字幕4種のマトリクス：区間ごとの状態は最も悪い状態と完了数で集約する。
    from live_recorder_windows.web import subtitle_matrix

    def cells(**lists):
        return {c["name"]: c for c in subtitle_matrix({"srt_list": "", "speech_list": "", "ass_list": "", "ext_list": "", **lists})}

    done = cells(srt_list="valid", speech_list="completed", ass_list="completed")
    assert [done[k]["cls"] for k in ("コメントSRT", "音声SRT", "統合ASS")] == ["ok", "ok", "ok"]
    mixed = cells(speech_list="completed,completed,failed", ass_list="completed,completed")
    assert mixed["音声SRT"]["cls"] == "fail" and mixed["音声SRT"]["text"].endswith("2/3")
    assert mixed["統合ASS"]["cls"] == "ok" and mixed["統合ASS"]["text"] == "完了 2/2"

    for name in ("fname", "rec", "hms", "size", "srt", "sp", "ass", "dt", "cue"):
        env.filters[name] = lambda value, *args, **_kwargs: "" if value is None else str(value)
    detail = env.get_template("_recording_detail_body.html").render(s=SimpleNamespace(
        segments=[], platform="tiktok", active=False, comment_excluded=0,
        archive=SimpleNamespace(reason=None, allowed=False, state="present"),
        gaps=[SimpleNamespace(
            job_kind="comment", gap_kind="boundary_unknown",
            started_at="2026-11-29T14:32:48+00:00", ended_at="2026-11-29T14:32:56+00:00",
            reason="tiktok_comment:boundary_unknown",
        )],
    ))
    assert "境界未照合" in detail and "確定欠損" not in detail


def test_tiktok_shutdown_disconnect_is_not_a_confirmed_gap(tmp_path):
    """停止後の自分からの切断は確定欠損にしない。前後にコメントが無い再接続は欠損にしない。"""
    import asyncio
    from types import SimpleNamespace

    from live_recorder_windows.capture import Broadcast
    from live_recorder_windows.configuration import read_toml
    from live_recorder_windows.retry_budget import list_gaps
    from live_recorder_windows.tiktok import collect_tiktok_comments

    _, settings = read_toml(Path("config.toml"))
    settings["comments"]["tiktok"]["retry_initial_delay_seconds"] = 0.01
    settings["comments"]["tiktok"]["retry_max_delay_seconds"] = 0.01
    settings["recording"]["reconnect_max_attempts"] = 2
    engine = open_database(tmp_path / "app.sqlite3", 5000)
    room_id = "7713433533205908232"

    def session(sid: str, external_id: str) -> int:
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id=external_id, account="streamer01", room_id=room_id, title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=datetime.now(UTC).isoformat(),
                recording_state="active", comment_state="active", mode="instant",
            ))
        return bid

    class Client:
        def __init__(self, *, drop_before_stop: bool, stop_after_connect: bool):
            self.handlers: dict = {}
            self.room_id = room_id
            self.room_info = {"stream_id_str": "stream-999"}
            self.drop_before_stop = drop_before_stop
            self.stop_after_connect = stop_after_connect

        def on(self, event_cls):
            def _dec(fn):
                self.handlers[event_cls] = fn
                return fn
            return _dec

        async def start(self, fetch_room_info: bool = True, room_id: int | None = None):
            owner = self

            async def _ws():
                from TikTokLive.events import ConnectEvent, DisconnectEvent
                if ConnectEvent in owner.handlers:
                    await owner.handlers[ConnectEvent](SimpleNamespace())
                await asyncio.sleep(0.05)
                if owner.drop_before_stop and DisconnectEvent in owner.handlers:
                    await owner.handlers[DisconnectEvent](SimpleNamespace())
                elif owner.stop_after_connect:
                    stop_ev.set()
                await asyncio.sleep(0.05)

            return asyncio.create_task(_ws())

        async def disconnect(self):
            from TikTokLive.events import DisconnectEvent
            handler = self.handlers.get(DisconnectEvent)
            if handler is not None:
                await handler(SimpleNamespace())

    broadcast = Broadcast("tiktok", "streamer01", "stream-999", "live", room_id=room_id)
    budget = Budget(tmp_path / "tt_b.sqlite3", lock_path=tmp_path / "tt_b.lock")

    def collect(sid: str, factory):
        stop_ev.clear()
        return collect_tiktok_comments(
            broadcast, lambda _batch: None, time.monotonic() + 30.0, stop_ev,
            budget=budget, expires=time.time() + 60.0, api_key=None, settings=settings,
            expected_room_id=room_id, client_factory=factory,
            engine=engine, session_id=sid, mode="instant",
        )

    try:
        stop_sid = "e" * 32
        session(stop_sid, "stream:stop")
        stop_ev = threading.Event()
        cycles = {"n": 0}

        def stop_factory(_unique_id: str, _web_kwargs: dict | None = None):
            cycles["n"] += 1
            return Client(drop_before_stop=False, stop_after_connect=True)

        stopped = collect(stop_sid, stop_factory)
        assert stopped["state"] == "complete"
        assert stopped["reason"] == "connected"
        assert list_gaps(engine, stop_sid) == []

        resume_sid = "f" * 32
        session(resume_sid, "stream:resume")
        seen = {"n": 0}

        def resume_factory(_unique_id: str, _web_kwargs: dict | None = None):
            seen["n"] += 1
            first = seen["n"] == 1
            return Client(drop_before_stop=first, stop_after_connect=not first)

        resumed = collect(resume_sid, resume_factory)
        assert resumed["state"] == "complete"
        assert resumed["reason"] == "connected"
        assert list_gaps(engine, resume_sid) == []
    finally:
        engine.dispose()


def test_comment_boundary_verdict_distinguishes_overlap_hole_and_unknown():
    """投稿時刻が重なれば欠損なし、切断区間と重なればその区間だけ確定、時刻が無ければ未確認。"""
    from datetime import timedelta

    from live_recorder_windows.tiktok import CommentBoundary, assess_comment_disconnect

    drop = datetime(2026, 11, 29, 14, 32, 48, tzinfo=UTC)
    resume = datetime(2026, 11, 29, 14, 32, 56, tzinfo=UTC)
    prev = CommentBoundary("a", drop - timedelta(seconds=40), drop - timedelta(seconds=39))
    replay = CommentBoundary("b", prev.posted_at - timedelta(seconds=1), resume + timedelta(seconds=1))
    assert assess_comment_disconnect(drop, resume, [prev, replay]).result == "none"
    same = CommentBoundary(prev.event_id, resume + timedelta(seconds=5), resume + timedelta(seconds=1))
    assert assess_comment_disconnect(drop, resume, [prev, same]).result == "none"
    later = CommentBoundary("c", resume + timedelta(seconds=30), resume + timedelta(seconds=1))
    hole = assess_comment_disconnect(drop, resume, [prev, later])
    assert hole.result == "confirmed"
    assert hole.started_at == drop and hole.ended_at == resume
    bare = CommentBoundary("d", None, resume + timedelta(seconds=1))
    unknown = assess_comment_disconnect(drop, resume, [prev, bare])
    assert unknown.result == "unknown"
    assert unknown.started_at == drop and unknown.ended_at == resume
    assert assess_comment_disconnect(drop, resume, []).result == "none"


def test_tiktok_reconnect_confirms_only_a_comment_boundary_hole(tmp_path):
    """保存済みの投稿時刻が切断前まで届く再接続は欠損なし。届かなければ切断区間だけを確定する。"""
    import asyncio
    from datetime import timedelta
    from types import SimpleNamespace

    from live_recorder_windows.capture import Broadcast, save_comments
    from live_recorder_windows.configuration import read_toml
    from live_recorder_windows.retry_budget import list_gaps
    from live_recorder_windows.tiktok import collect_tiktok_comments

    _, settings = read_toml(Path("config.toml"))
    settings["comments"]["tiktok"]["retry_initial_delay_seconds"] = 0.01
    settings["comments"]["tiktok"]["retry_max_delay_seconds"] = 0.01
    settings["recording"]["reconnect_max_attempts"] = 2
    engine = open_database(tmp_path / "app.sqlite3", 5000)
    room_id = "7713433533205908232"
    origin = datetime.now(UTC)

    def session(sid: str, external_id: str) -> None:
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id=external_id, account="streamer01", room_id=room_id, title="",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=origin.isoformat(),
                recording_state="active", comment_state="active", mode="instant",
            ))

    def comment_event(msg_id: str, posted: datetime | None, content: str):
        return SimpleNamespace(
            common=SimpleNamespace(msg_id=msg_id, create_time=None if posted is None else int(posted.timestamp())),
            user=SimpleNamespace(display_id="viewer", nick_name="V"),
            content=content,
        )

    class Client:
        def __init__(self, *, comments: list, drop: bool, hold: float = 0.0):
            self.handlers: dict = {}
            self.room_id = room_id
            self.room_info = {"stream_id_str": "stream-999"}
            self.comments = comments
            self.drop = drop
            self.hold = hold

        def on(self, event_cls):
            def _dec(fn):
                self.handlers[event_cls] = fn
                return fn
            return _dec

        async def start(self, fetch_room_info: bool = True, room_id: int | None = None):
            owner = self

            async def _ws():
                from TikTokLive.events import CommentEvent, ConnectEvent, DisconnectEvent
                if ConnectEvent in owner.handlers:
                    await owner.handlers[ConnectEvent](SimpleNamespace())
                for index, event in enumerate(owner.comments):
                    if index and owner.hold:
                        await asyncio.sleep(owner.hold)
                    await owner.handlers[CommentEvent](event)
                await asyncio.sleep(0.05)
                if owner.drop and DisconnectEvent in owner.handlers:
                    await owner.handlers[DisconnectEvent](SimpleNamespace())
                else:
                    stop_ev.set()
                await asyncio.sleep(0.05)

            return asyncio.create_task(_ws())

        async def disconnect(self):
            from TikTokLive.events import DisconnectEvent
            handler = self.handlers.get(DisconnectEvent)
            if handler is not None:
                await handler(SimpleNamespace())

    broadcast = Broadcast("tiktok", "streamer01", "stream-999", "live", room_id=room_id)
    budget = Budget(tmp_path / "tt_b.sqlite3", lock_path=tmp_path / "tt_b.lock")
    previous = origin - timedelta(seconds=30)
    overlapped = previous - timedelta(seconds=10)
    later = origin + timedelta(seconds=120)

    def collect(sid: str, second_posted: datetime | None, *, second_comments: list | None = None, hold: float = 0.0):
        stop_ev.clear()
        seen = {"n": 0}

        def factory(_unique_id: str, _web_kwargs: dict | None = None):
            seen["n"] += 1
            if seen["n"] == 1:
                return Client(comments=[comment_event("before", previous, "before")], drop=True)
            comments = second_comments or [comment_event("after", second_posted, "after")]
            return Client(comments=comments, drop=False, hold=hold)

        return collect_tiktok_comments(
            broadcast, lambda batch: save_comments(engine, sid, batch), time.monotonic() + 30.0, stop_ev,
            budget=budget, expires=time.time() + 60.0, api_key=None, settings=settings,
            expected_room_id=room_id, client_factory=factory,
            engine=engine, session_id=sid, mode="instant",
        )

    try:
        stop_ev = threading.Event()
        overlap_sid = "a" * 32
        session(overlap_sid, "stream:overlap")
        overlapped_result = collect(overlap_sid, overlapped)
        assert overlapped_result["state"] == "complete"
        assert overlapped_result["reason"] == "connected"
        assert list_gaps(engine, overlap_sid) == []
        with engine.connect() as conn:
            saved = conn.execute(sa.select(sa.func.count()).select_from(comments).where(
                comments.c.session_id == overlap_sid,
            )).scalar_one()
        assert saved == 2

        hole_sid = "b" * 32
        session(hole_sid, "stream:hole")
        hole_result = collect(hole_sid, later)
        assert hole_result["state"] == "partial"
        assert hole_result["reason"] == "disconnected"
        gaps = list_gaps(engine, hole_sid)
        assert len(gaps) == 1
        assert gaps[0]["gap_kind"] == "confirmed"
        assert gaps[0]["reason"] == "tiktok_comment:disconnect"
        started = datetime.fromisoformat(gaps[0]["started_at"])
        ended = datetime.fromisoformat(gaps[0]["ended_at"])
        with engine.connect() as conn:
            rows = conn.execute(sa.select(comments.c.event_id, comments.c.posted_at, comments.c.received_at).where(
                comments.c.session_id == hole_sid,
            ).order_by(comments.c.id.asc())).all()
        assert [row.event_id for row in rows] == ["before", "after"]
        before_received = datetime.fromisoformat(rows[0].received_at)
        after_received = datetime.fromisoformat(rows[1].received_at)
        assert before_received <= started < ended <= after_received
        assert ended < later

        unknown_sid = "c" * 32
        session(unknown_sid, "stream:unknown")
        unknown_result = collect(unknown_sid, None)
        assert unknown_result["state"] == "complete"
        unknown_gaps = list_gaps(engine, unknown_sid)
        assert len(unknown_gaps) == 1
        assert unknown_gaps[0]["gap_kind"] == "boundary_unknown"
        assert unknown_gaps[0]["reason"] == "tiktok_comment:boundary_unknown"

        reached_sid = "d" * 32
        session(reached_sid, "stream:reached")
        reached = collect(
            reached_sid, None,
            second_comments=[
                comment_event("bare", None, "bare"),
                comment_event("after", overlapped, "after"),
            ],
            hold=0.5,
        )
        assert reached["state"] == "complete"
        assert reached["reason"] == "connected"
        assert list_gaps(engine, reached_sid) == []
    finally:
        engine.dispose()


def test_rv2_03_speech_worker_cuda_wav_and_pipeline_stop(tmp_path):
    import struct
    import sys
    import wave

    import numpy as np

    from live_recorder_windows import speech_worker
    from live_recorder_windows.configuration import read_toml
    from live_recorder_windows.subtitles import SubtitlePipeline

    # 1) _register_cuda_dlls finds nvidia/*/bin on Windows and retains handles in _DLL_HANDLES.
    speech_worker._register_cuda_dlls()
    assert len(speech_worker._DLL_HANDLES) >= 1

    # 2) _load_wav_float32 loads 16kHz mono PCM WAV into float32 numpy array without PyAV.
    wav_path = tmp_path / "tone.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<1600h", *([1000] * 1600)))
    arr = speech_worker._load_wav_float32(wav_path)
    assert isinstance(arr, np.ndarray) and arr.dtype == np.float32 and arr.shape == (1600,)
    assert 0.0 < float(arr[0]) < 1.0

    # 3) SubtitlePipeline._run_worker_subprocess stops promptly when stop() is called.
    _, settings = read_toml(Path("config.toml"))
    engine = open_database(tmp_path / "rv2_03.sqlite3", 5000)
    try:
        from unittest.mock import patch

        from live_recorder_windows import subtitles as sub_mod

        mp4 = tmp_path / "stop_test.mp4"
        _make_sample_mp4(mp4)

        class _FakeModels:
            def is_ready(self, _name: str) -> bool:
                return True

            def model_path(self, _name: str) -> Path:
                return tmp_path / "model"

        tools = MediaTools.resolve()
        pipe = SubtitlePipeline(engine, settings, _FakeModels(), Events())
        orig_popen = subprocess.Popen

        def _sleep_popen(cmd, *args, **kwargs):
            if "live_recorder_windows.speech_worker" in cmd:
                return orig_popen([sys.executable, "-c", "import time; time.sleep(30)"], *args, **kwargs)
            return orig_popen(cmd, *args, **kwargs)

        t0 = time.monotonic()
        threading.Timer(0.4, pipe._stop.set).start()
        with patch.object(sub_mod.subprocess, "Popen", side_effect=_sleep_popen):
            st, cues, _err = pipe._run_worker_subprocess(tools, mp4, "large-v3", "ja", "cpu", "seg-stop")
        elapsed = time.monotonic() - t0
        assert st == "interrupted" and cues == []
        assert elapsed < 4.0
    finally:
        engine.dispose()


def test_rv2_05_health_maintenance_and_cli_restore_identity(tmp_path):
    from live_recorder_windows import cli
    from live_recorder_windows.maintenance import backup_database, stage_restore_request

    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18115)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    db_path = data / "live-recorder.sqlite3"
    engine = open_database(db_path, 5000)
    try:
        service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state)
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{settings['server']['web_port']}")
        h1 = client.get("/api/v1/health").json()
        assert h1["maintenance_pending"] is False and h1["maintenance_kind"] is None
        assert h1["heartbeat_state"] == "ok"

        cand = tmp_path / "cand.sqlite3"
        backup_database(db_path, cand)
        stage_restore_request(target, instance_id=service.instance_id, config_revision="rev1", candidate_path=cand)
        h2 = client.get("/api/v1/health").json()
        assert h2["maintenance_pending"] is True and h2["maintenance_kind"] == "restore"
    finally:
        engine.dispose()

    # Replace candidate file with a brand-new file (different file_id) -> CLI restore MUST reject identity mismatch!
    raw_cand = cand.read_bytes()
    cand.unlink()
    cand.write_bytes(raw_cand)
    rc = cli.main(["--project-root", str(root), "recovery", "restore", "--confirm"])
    assert rc == 1
    assert not target.maint_request_file.exists()  # 失敗した要求は使い切る


def test_rv2_06_twitcasting_anon_ws_url_budget_and_collect_retry(tmp_path):
    from live_recorder_windows.configuration import read_toml
    from live_recorder_windows.twitcasting import TwitCasting, parse_comment, resolve_pubsub_ws_url

    # 1) parse_comment: regular c:<user> is NOT anonymous; 匿名コメント and c:tw1 ARE anonymous.
    normal = parse_comment({"id": "1", "message": "hi", "created": 1730000000, "from_user": {"id": "101", "screen_id": "c:alice", "name": "Alice"}})
    assert normal.is_anonymous is False and normal.author_id == "c:alice"
    anon1 = parse_comment({"id": "2", "message": "hi", "created": 1730000000, "from_user": {"id": "102", "screen_id": "c:tw1", "name": "User"}})
    assert anon1.is_anonymous is True and anon1.author_id == "c:tw1"
    anon2 = parse_comment({"id": "3", "message": "hi", "created": 1730000000, "from_user": {"id": "u999", "screen_id": "u999", "name": "匿名コメント"}})
    assert anon2.is_anonymous is True and anon2.author_id == "u999"

    # 2) resolve_pubsub_ws_url fetches wss://*.twitcasting.tv from eventpubsuburl.php.
    def _pubsub_transport(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST" and "eventpubsuburl.php" in str(req.url)
        return httpx.Response(200, json={"url": "wss://ws.twitcasting.tv/pubsub?movie_id=777"})

    with httpx.Client(transport=httpx.MockTransport(_pubsub_transport)) as hc:
        ws_url = resolve_pubsub_ws_url("777", http_client=hc)
    assert ws_url == "wss://ws.twitcasting.tv/pubsub?movie_id=777"

    # 3) TwitCasting.collect retries transient error and persists comment_cursor.
    _, settings = read_toml(Path("config.toml"))
    settings["comments"]["twitcasting"]["twitcasting_comment_poll_seconds"] = 0.05
    engine = open_database(tmp_path / "rv2_06.sqlite3", 5000)
    try:
        now = datetime.now(UTC).isoformat()
        sid = "b" * 32
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(platform="twitcasting", external_id="777", account="bob", title="tc")).inserted_primary_key[0])
            conn.execute(sessions.insert().values(id=sid, broadcast_id=bid, started_at=now, recording_state="active", comment_state="active", mode="instant"))

        from types import SimpleNamespace

        from live_recorder_windows.capture import Broadcast

        calls = {"n": 0}
        stop_ev = threading.Event()
        saved: list = []
        started_dt = datetime.now(UTC) - timedelta(seconds=10)

        def _tc_transport(req: httpx.Request) -> httpx.Response:
            if "current_live" in str(req.url):
                return httpx.Response(200, json={"movie": {
                    "id": "777", "is_live": True, "is_protected": False,
                    "is_membership": False, "is_premier": False, "title": "tc",
                }})
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(503, json={"error": "temp"})
            return httpx.Response(200, json={
                "movie_id": "777",
                "all_count": 1,
                "comments": [{"id": "501", "message": "ok", "created": int(time.time()), "from_user": {"id": "101", "screen_id": "c:bob", "name": "Bob"}}],
            })

        def _save_and_stop(batch):
            saved.extend(batch)
            stop_ev.set()

        budget = Budget(tmp_path / "b.sqlite3", lock_path=tmp_path / "b.lock")
        grant = SimpleNamespace(account="bob", expires=time.time() + 60.0, api_requests=20)
        movie = Broadcast("twitcasting", "bob", "777", "tc")
        with httpx.Client(base_url="https://apiv2.twitcasting.tv", transport=httpx.MockTransport(_tc_transport)) as hc:
            tc = TwitCasting(hc, budget, grant, settings)
            st = tc.collect(
                movie, _save_and_stop, started_dt, time.monotonic() + 10.0, stop_ev,
                engine=engine, session_id=sid,
            )
        assert st == "complete" and len(saved) == 1
        with engine.connect() as conn:
            cursor = conn.scalar(sa.select(sessions.c.comment_cursor).where(sessions.c.id == sid))
        assert cursor == "501"
    finally:
        engine.dispose()


def test_rv2_07_rv2_08_rv2_09_monitor_recorder_naming_and_recovery(tmp_path):
    import unicodedata

    from live_recorder_windows.configuration import read_toml
    from live_recorder_windows.database import streamers
    from live_recorder_windows.media import media_filename
    from live_recorder_windows.monitor import MonitorScheduler, ProbeResult
    from live_recorder_windows.recorder import Active, Recorder
    from live_recorder_windows.subtitles import SubtitlePipeline

    # 1) media_filename: NFC normalization + "無題" fallback for empty title.
    nfd_title = unicodedata.normalize("NFD", "がぎぐ")
    fn1 = media_filename("tiktok", "alice", datetime(2026, 11, 27, 1, 2, 3, tzinfo=UTC), nfd_title, segment_no=1)
    assert unicodedata.is_normalized("NFC", fn1)
    fn2 = media_filename("tiktok", "alice", datetime(2026, 11, 27, 1, 2, 3, tzinfo=UTC), "", segment_no=1)
    assert fn2.startswith("alice_") and fn2.endswith("_tiktok_無題_seg001.mp4")
    assert media_filename("tiktok", "yanaks64", "20261201_192409", "", segment_no=1) == (
        "yanaks64_20261201_192409_tiktok_無題_seg001.mp4"
    )
    assert media_filename("tiktok", "yanaks64", "20261201_192409", "無題", segment_no=1000).endswith("_seg1000.mp4")

    # 2) SubtitlePipeline.recover_pending enqueues srt_state="pending".
    _, settings = read_toml(Path("config.toml"))
    engine = open_database(tmp_path / "rv2_07.sqlite3", 5000)
    try:
        now = datetime.now(UTC).isoformat()
        sid = "c" * 32
        with engine.begin() as conn:
            st_id = int(conn.execute(streamers.insert().values(
                platform="tiktok", normalized_id="alice", display_name="Alice", search_key="alice",
                registered=True, monitoring_enabled=True, recording_enabled=True,
                created_at=now, updated_at=now,
            )).inserted_primary_key[0])
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="ext-1", account="alice", streamer_id=st_id, title="t",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(id=sid, broadcast_id=bid, started_at=now, ended_at=now, recording_state="valid", comment_state="complete", mode="auto"))
            conn.execute(segments.insert().values(
                id="seg_srt_pend", session_id=sid, state="valid", temporary_path="t.part",
                path=str(tmp_path / "v.mp4"), duration_ms=1000, started_at=now,
                size_bytes=100, raw_retained=False, segment_no=1,
                srt_state="pending", speech_state="empty", ass_state="empty",
            ))

        pipe = SubtitlePipeline(engine, settings, None, Events())
        recovered = pipe.recover_pending()
        assert recovered >= 1
        assert ("comment", "seg_srt_pend") in pipe._queued
        assert any(item[2:] == ("comment", "seg_srt_pend") for item in pipe._queue.queue)

        # 3) MonitorScheduler backoff, platform_ended_at via Active.broadcast_id, and orphan_candidate -> ended_unconfirmed.
        probe_results = [ProbeResult("ERROR", reason="net"), ProbeResult("OFFLINE"), ProbeResult("OFFLINE")]
        calls = {"n": 0}

        def _probe(plat, acc):
            calls["n"] += 1
            return probe_results.pop(0) if probe_results else ProbeResult("UNKNOWN")

        root = tmp_path.resolve() / "inst_m"
        prepare_dedicated(Path.cwd(), root, 18117)
        target = Target.resolve(root)
        rec = Recorder(target, settings, engine, tmp_path / "rec", Secrets(root), Events())
        mon = MonitorScheduler(settings, engine, rec, Events(), probe_fn=_probe)

        # ERROR triggers backoff so immediate second _tick_once skips non-active streamer.
        mon._tick_once("tiktok", now_monotonic=100.0)
        assert calls["n"] == 1
        mon._tick_once("tiktok", now_monotonic=101.0)
        assert calls["n"] == 1  # skipped due to retry_initial_delay_seconds backoff

        # Active with broadcast_id updates platform_ended_at after end_grace_seconds.
        act = Active("s1", "tiktok", "alice", "auto", datetime.now(UTC), threading.Event(), broadcast_id=bid, streamer_id=st_id)
        rec.active["s1"] = act
        row = {"id": st_id, "platform": "tiktok", "normalized_id": "alice", "monitoring_enabled": True, "recording_enabled": True, "consecutive_failures": 0}
        mon.check_streamer(row, now_monotonic=200.0)
        mon.check_streamer(row, now_monotonic=200.0 + settings["monitoring"]["end_grace_seconds"] + 1)
        assert act.stop.is_set() and act.end_reason == "broadcast_ended"
        with engine.connect() as conn:
            ended_at = conn.scalar(sa.select(broadcasts.c.platform_ended_at).where(broadcasts.c.id == bid))
        assert ended_at is not None

        # Orphan candidate converges to ended_unconfirmed after orphan_recheck_seconds.
        rec.active.pop("s1", None)
        act2 = Active("s2", "tiktok", "alice", "auto", datetime.now(UTC), threading.Event(), broadcast_id=bid, orphan_candidate=True)
        rec.active["s2"] = act2
        mon.check_streamer(row, now_monotonic=500.0)
        mon.check_streamer(row, now_monotonic=500.0 + settings["monitoring"]["orphan_recheck_seconds"] + 1)
        assert act2.ended_unconfirmed is True and act2.end_reason == "ended_unconfirmed"
    finally:
        engine.dispose()


def test_rv2_10_backup_owner_repair_lock_legacy_marker_and_subtitle_restore_check(tmp_path):
    from live_recorder_windows import cli
    from live_recorder_windows.maintenance import backup_database, delete_archive
    from live_recorder_windows.recovery import repair as recovery_repair
    from live_recorder_windows.recovery import save_last_good

    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18120)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    db_path = data / "live-recorder.sqlite3"
    open_database(db_path, 5000).dispose()

    # 1) recovery.repair succeeds even when run.lock does not exist yet.
    save_last_good(target, target.config.read_bytes())
    target.run_lock.unlink(missing_ok=True)
    rep = recovery_repair(target, "last-good")
    assert rep["state"] == "repaired"

    # 2) Legacy restore.json blocks delete_archive and can be cleared by rollback_pending_restore.
    write_new(data / ".live-recorder-owner.json", json_bytes({"project_root": str(root), "path": str(data)}))
    legacy = target.control / "restore.json"
    write_new(legacy, json_bytes({"project_root": str(target.root), "legacy": True}))
    engine = open_database(db_path, 5000)
    try:
        with pytest.raises(RuntimeError, match="未完了の復元"):
            delete_archive(engine, target.control, "nonexistent", active_session_ids=set())
    finally:
        engine.dispose()
    rb = rollback_pending_restore(target)
    assert rb["state"] == "cleared_legacy_marker" and not legacy.exists()

    # 3) execute_stopped_restore rejects candidate DB containing an outside-root srt_path.
    bad_cand = tmp_path / "bad-cand.sqlite3"
    backup_database(db_path, bad_cand)
    bad_engine = open_database(bad_cand, 5000)
    try:
        now = datetime.now(UTC).isoformat()
        sid = "d" * 32
        inside_mp4 = rec / "u" / "2026-11-27" / "v.mp4"
        outside_srt = tmp_path / "outside.srt"
        with bad_engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(platform="fixture", external_id="x", account="u", title="t")).inserted_primary_key[0])
            conn.execute(sessions.insert().values(id=sid, broadcast_id=bid, started_at=now, ended_at=now, recording_state="valid", comment_state="complete", mode="instant"))
            conn.execute(segments.insert().values(
                id="seg_bad_srt", session_id=sid, state="valid", temporary_path="t.part",
                path=str(inside_mp4), srt_path=str(outside_srt), duration_ms=1000, started_at=now,
                size_bytes=100, raw_retained=False, segment_no=1,
            ))
    finally:
        bad_engine.dispose()
    res = execute_stopped_restore(target, bad_cand)
    assert res["state"] == "rolled_back" and "管理録画ルート外" in res["reason"]

    # 4) cli backup rejects mismatched owner.json.
    owner_file = target.control / "owner.json"
    orig_owner = owner_file.read_bytes()
    owner_file.write_bytes(json_bytes({"project_root": str(tmp_path / "other")}))
    try:
        rc = cli.main(["--project-root", str(root), "backup", str(tmp_path / "out.sqlite3")])
        assert rc == 1
    finally:
        owner_file.write_bytes(orig_owner)
