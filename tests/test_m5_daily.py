"""M5 日常利用（3種字幕・音声分離・モデル管理・全7画面・検索・並べ替え・秘密分離・M5/M6境界）の検証。"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from live_recorder_windows.comment_srt import format_comment_line, render_srt
from live_recorder_windows.database import open_database, segments
from live_recorder_windows.media import MediaTools
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service
from live_recorder_windows.streamers import create_streamer
from live_recorder_windows.subtitles import parse_srt, render_ass


def _make_sample_mp4(path: Path) -> None:
    tools = MediaTools.resolve()
    subprocess.run([
        str(tools.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=duration=3:size=640x360:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
    ], check=True, timeout=30)


def test_comment_srt_formatting_rules():
    now = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)
    Row = type("Row", (), {})

    def mk(i, body, **kw):
        r = Row()
        r.id = i
        r.body = body
        r.posted_at = (now + timedelta(seconds=i)).isoformat()
        r.received_at = r.posted_at
        r.author = kw.get("author", "")
        r.author_id = kw.get("author_id")
        r.author_name = kw.get("author_name")
        r.is_anonymous = kw.get("is_anonymous", False)
        r.anonymous_number = kw.get("anonymous_number")
        return r

    r1 = mk(1, "こんにちは😊\r\n\r\n00:00:01,000 --> 00:00:02,000\x00", author_name="太郎", author_id="@taro")
    r2 = mk(2, "匿名です", is_anonymous=True, anonymous_number=23, author_id="c:tw1")
    r3 = mk(3, "番号なし匿名", is_anonymous=True)
    r3b = mk(5, "番号なしIDあり", is_anonymous=True, author_id="c:tw2")
    r4 = mk(4, "不明投稿者")
    assert "(太郎 | @taro)" in format_comment_line(r1)
    assert "@@" not in format_comment_line(r1)
    assert "-->" not in format_comment_line(r1)
    assert "😊" in format_comment_line(r1)
    assert format_comment_line(r2) == "匿名です (匿名コメント#23 | @c:tw1)"
    assert format_comment_line(r3) == "番号なし匿名 (匿名コメント)"
    assert format_comment_line(r3b) == "番号なしIDあり (匿名コメント | @c:tw2)"
    assert format_comment_line(r4) == "不明投稿者 (投稿者不明)"
    srt_bytes = render_srt([r1, r2, r3, r4], now, 10_000, 4000, sync_offset_ms=500)
    cues = parse_srt(Path(__file__)) if False else None  # noqa: F841
    assert b"00:00:01,500 --> 00:00:05,500" in srt_bytes


def test_comment_before_media_is_left_out_of_srt():
    """録画先頭より前のコメントは0秒に挿入しない。"""
    media = datetime(2026, 11, 29, 0, 23, 53, tzinfo=UTC)
    Row = type("Row", (), {})

    def mk(i, at, body):
        row = Row()
        row.id = i
        row.event_id = str(i)
        row.posted_at = at.isoformat()
        row.received_at = row.posted_at
        row.body = body
        row.author = ""
        row.author_id = "caster"
        row.author_name = "配信者"
        row.is_anonymous = False
        row.anonymous_number = None
        return row

    before = mk(1, media - timedelta(seconds=8), "開始メッセージ")
    inside = mk(2, media + timedelta(seconds=2), "本編")
    raw = render_srt([before, inside], media, 20_000, 4000)
    text = raw.decode("utf-8")
    assert "開始メッセージ" not in text
    assert "00:00:00,000" not in text
    assert "本編" in text


def test_ass_rendering_keeps_emoji_and_lane_saturation():
    ass_cfg = {
        "speech_gap_threshold_seconds": 0.4,
        "speech_seconds_per_character": 0.4,
        "speech_min_duration_seconds": 2.5,
        "speech_max_duration_seconds": 10.0,
        "font_name": "EAW CONSOLE",
        "speech_font_size": 42,
        "comment_font_size": 28,
        "outline_width": 2,
        "shadow_width": 0,
    }
    speech = [{"start_ms": 500, "end_ms": 1500, "text": "テスト発話🎉☺{tag}\\n"}]
    # 10 simultaneous comments at t=1000ms must saturate 8 landscape lanes and deterministically omit 2.
    cmts = [{"start_ms": 1000, "end_ms": 5000, "text": f"コメント{i}🔥"} for i in range(10)]
    raw, omitted = render_ass(speech_cues=speech, comment_cues=cmts, duration_ms=10_000, width=1920, height=1080, ass_settings=ass_cfg)
    assert raw.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM
    text = raw.decode("utf-8-sig")
    assert "WrapStyle: 0" in text
    assert "Style: Speech,EAW CONSOLE," in text
    assert "🎉" in text and "🔥" in text and "☺" in text
    assert "｛tag｝" in text
    assert omitted == 2


def test_m5_all_8_screens_subtitles_secrets_and_m6_boundary(tmp_path):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18082)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)

    try:
        service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        # Seed one confirmed MP4 segment + comment for subtitle pipeline and UI browsing.
        mp4 = recording / "fixture" / "demo" / "2026-11-27" / "fixture_demo_20261127_120000_live_s001.mp4"
        mp4.parent.mkdir(parents=True, exist_ok=True)
        _make_sample_mp4(mp4)
        from live_recorder_windows.database import broadcasts, comments, sessions
        from live_recorder_windows.files import file_identity

        vol, fid = file_identity(mp4)
        now = datetime.now(UTC)
        sid = "1" * 32
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(platform="fixture", external_id="ext1", account="demo", title="live")).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=now.isoformat(), ended_at=(now + timedelta(seconds=3)).isoformat(),
                converged_at=(now + timedelta(seconds=3)).isoformat(), recording_state="valid", comment_state="complete", mode="instant",
            ))
            conn.execute(segments.insert().values(
                id=sid, session_id=sid, state="valid", temporary_path=str(mp4.with_suffix(".part")),
                path=str(mp4), volume_id=str(vol), file_id=str(fid), duration_ms=3000,
                started_at=now.isoformat(), sync_method="first_write_observed", size_bytes=mp4.stat().st_size,
                raw_retained=False, srt_state="pending", speech_state="pending", ass_state="pending", segment_no=1,
            ))
            conn.execute(comments.insert().values(
                session_id=sid, event_id="c1", posted_at=(now + timedelta(seconds=1)).isoformat(),
                received_at=(now + timedelta(seconds=1)).isoformat(), author="花子", author_name="花子",
                author_id="hanako", body="こんにちはテスト", saved_at=now.isoformat(),
            ))

        # DB comments alone can produce a partial ASS while speech is blocked.
        sp_res = service.subtitles.run_speech_for_segment(sid)
        assert sp_res["speech_state"] == "blocked"
        ass_res = service.subtitles.run_ass_for_segment(sid)
        assert ass_res["ass_state"] == "partial"

        # 2) Mock successful speech -> completed Speech SRT + completed ASS, then failure preserves last good!
        service.subtitles.transcribe_fn = lambda *a: (
            "completed", [{"start_ms": 200, "end_ms": 1800, "text": "おはよう発話", "avg_logprob": -0.82}], "",
        )
        sp_ok = service.subtitles.run_speech_for_segment(sid)
        assert sp_ok["speech_state"] == "completed" and sp_ok["cues"] == 1
        with engine.connect() as conn:
            saved = conn.execute(segments.select().where(segments.c.id == sid)).one()
        assert json.loads(saved.transcript_json)[0]["avg_logprob"] == -0.82
        ass_ok = service.subtitles.run_ass_for_segment(sid)
        assert ass_ok["ass_state"] == "completed"
        speech_srt_path = mp4.with_name(mp4.stem + "_speech.srt")
        assert not speech_srt_path.exists()
        assert not mp4.with_name(mp4.stem + "_comment.srt").exists()
        assert service.subtitles.export_speech_srt(sid)["export_state"] == "valid"
        assert speech_srt_path.is_file()

        # Subsequent failure preserves existing speech SRT file!
        service.subtitles.transcribe_fn = lambda *a: ("failed", [], "simulated gpu oom")
        sp_fail = service.subtitles.run_speech_for_segment(sid)
        assert sp_fail["speech_state"] == "failed"
        assert speech_srt_path.is_file()
        service.subtitles.request_ass_regen(sid)
        assert service.subtitles.run_ass_for_segment(sid) == {
            "segment_id": sid, "ass_state": "failed", "preserved_last_good": True,
        }

        # Test all 7 screens + subviews + APIs via TestClient
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{settings['server']['web_port']}")
        headers = {"X-CSRF-Token": service.csrf, "Origin": f"http://127.0.0.1:{settings['server']['web_port']}"}

        for path in [
            "/", "/streamers", "/recordings", f"/recordings/{sid}", f"/recordings/{sid}/timeline?seg=all", "/search?q=テスト",
            f"/recordings/{sid}/timeline?seg={sid}&q=おはよう", f"/recordings/{sid}/logs", "/system", "/system/logs", "/settings",
        ]:
            resp = client.get(path)
            assert resp.status_code == 200, f"{path} failed: {resp.status_code}"
            assert "default-src 'self'" in resp.headers.get("content-security-policy", "")
            # 共通の枠：主要ナビは部分更新の領域で、6項目の名前・順序・URLが固定（UI§3.1）。旧URLの /logs・/subtitles/search は持たない。
            assert 'data-region="shell-nav" data-src="/partials/shell/nav?active=' in resp.text
            assert 'data-region="shell-dock" data-src="/partials/shell/dock"' in resp.text
            assert re.findall(r'<a class="nav-a" href="([^"]+)"', resp.text) == [
                "/", "/streamers", "/recordings", "/search", "/system", "/settings",
            ]
            assert re.findall(r'<span class="nav-l">([^<]+)</span>', resp.text) == [
                "ホーム", "配信者", "録画", "検索", "システム", "設定",
            ]
            assert "Operations Console" not in resp.text and 'class="topbar"' not in resp.text
            if path == "/":
                # ホームは計器と容量の内訳を持たない（システムだけ）。監視の見出しに最大監視間隔を添える
                assert 'data-region="system-meters"' not in resp.text and 'id="storage-title"' not in resp.text
                assert "最大監視間隔" in resp.text
            if path == "/system":
                # 左の列：取得の健全性 → 失敗 → バックアップ、右の列：字幕の処理 → 最終失敗 → 保存先（容量・照合・移行） → 構成
                order = [resp.text.find(f'id="{key}-title"') for key in ("acq", "fail", "backup")]
                assert all(i > 0 for i in order) and order == sorted(order)
                order = [resp.text.find(f'id="{key}-title"') for key in ("speech", "lastfail", "storage", "reconcile", "config")]
                assert all(i > 0 for i in order) and order == sorted(order)
                assert 'id="auth-title"' not in resp.text  # 認証情報パネルは置かず、未登録は健全性で示す
                assert 'data-region="system-meters" data-src="/partials/system/meters"' in resp.text
            if path == "/settings":
                # 設定の入力欄は部分HTMLで置き換えない。部分更新はモデルと版の表示だけ
                main = resp.text[resp.text.index('<main'):]
                assert 'data-region="models"' in main
                assert set(re.findall(r'data-src="(/partials/[^"?]+)', main)) <= {"/partials/settings/models", "/partials/settings/version"}
                assert 'data-key="paths.recording_root"' in main
            else:
                assert "data-region=" in resp.text, f"{path} missing SSE data-region"
                assert 'data-src="/partials/' in resp.text, f"{path} missing SSE partial src"

        # All partial endpoints return 200
        for ppath in [
            "/partials/dashboard/head", "/partials/dashboard/live", "/partials/dashboard/attention", "/partials/dashboard/recent",
            "/partials/system/meters", "/partials/live-metrics", "/partials/shell/nav", "/partials/shell/dock",
            "/partials/streamers", "/partials/recordings", f"/partials/recordings/{sid}", f"/partials/recordings/{sid}/head",
            f"/partials/timeline/{sid}?seg=all&part=rows", "/partials/search?q=テスト",
            f"/partials/timeline/{sid}?seg={sid}&q=おはよう&part=rows", f"/partials/timeline/{sid}?seg={sid}&part=status",
            "/partials/system", "/partials/system?col=side", "/partials/settings/models", "/partials/logs", f"/partials/logs?session={sid}",
        ]:
            presp = client.get(ppath)
            assert presp.status_code == 200, f"{ppath} failed: {presp.status_code}"
            # 概要は列ごとの部分更新：左は取得の健全性 → バックアップ、右は字幕の処理 → 最終失敗 → 保存先 → 構成
            if ppath == "/partials/system":
                order = [presp.text.find(f'id="{key}-title"') for key in ("acq", "fail", "backup")]
                assert all(i >= 0 for i in order) and order == sorted(order)
                assert 'id="speech-title"' not in presp.text and 'id="storage-title"' not in presp.text and 'id="config-title"' not in presp.text
            if ppath == "/partials/system?col=side":
                order = [presp.text.find(f'id="{key}-title"') for key in ("speech", "lastfail", "storage", "reconcile", "config")]
                assert all(i >= 0 for i in order) and order == sorted(order)
                assert 'id="acq-title"' not in presp.text and 'id="backup-title"' not in presp.text
        assert client.get("/partials/system?col=other").status_code == 422
        assert client.get("/partials/system/maintenance").status_code == 404

        # Extended ASS jobs count toward the dashboard's subtitle KPI and get their own queue row.
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == sid).values(ass_state="pending", ass_attempt_kind="extended"))
        kpi = client.get("/api/v1/dashboard").json()["kpi"]
        assert kpi["speech_pending"] == 1 and kpi["extended_ass_active"] == 1
        def failed_count() -> int:
            found = re.search(r"字幕 (\d+) 件が失敗しました", client.get("/partials/dashboard/attention").text)
            return int(found.group(1)) if found else 0

        before = failed_count()
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == sid).values(ass_state="failed", ass_attempt_kind="extended"))
        assert failed_count() == before + 1  # 拡張ASSの失敗も要対応の字幕失敗に数える
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == sid).values(ass_state="completed", ass_attempt_kind="standard"))

        # The segment viewer finds the utterance. Comment cross-search stays on the subtitle screen.
        assert "おはよう発話" in client.get(f"/recordings/{sid}/timeline?seg={sid}&q=おはよう").text
        assert "こんにちはテスト" in client.get("/search?q=テスト").text
        assert client.get("/logs").status_code == 404
        assert client.get("/subtitles/search?q=テスト").status_code in (404, 422)
        # 字幕画面は録画詳細のタイムラインへ統合し、旧URLは転送せずに廃止（UI§3.1）。
        for gone in ("/subtitles", f"/subtitles/{sid}", f"/subtitles/session/{sid}", "/partials/subtitles",
                     f"/partials/subtitles/{sid}", f"/partials/subtitles/session/{sid}"):
            assert client.get(gone).status_code == 404, gone
        assert client.get("/comments").status_code == 404
        assert client.get("/speech").status_code == 404
        assert client.get("/speech/cues").status_code == 404
        # Logs page shows real backend log entries
        assert "service initialized" in client.get("/system/logs").text
        # M6 maintenance operations are now connected on /system
        system_html = client.get("/system").text
        assert "DBバックアップ・停止中復元" not in system_html
        assert 'id="restart-stage"' not in system_html

        # Secrets separation: HF token write-only accepted, never echoed in HTML/API
        res_hf = client.put("/api/v1/credentials/hf_token_env", json={"value": "hf_secret_dummy_value"}, headers=headers)
        assert res_hf.status_code == 200
        assert "hf_secret_dummy_value" not in client.get("/settings").text
        assert "hf_secret_dummy_value" not in client.get("/system/logs").text

        # Model download without explicit grant safely rejected with 409 (no network call)
        res_dl = client.post("/api/v1/models/large-v3/download", headers=headers)
        assert res_dl.status_code == 409

        # Streamer API CRUD + monitoring-OFF disabled rule + reorder
        r_add = client.post("/api/v1/streamers", json={"platform": "tiktok", "identifier": "@alpha_1", "display_name": "アルファ"}, headers=headers)
        assert r_add.status_code == 201
        r_add2 = client.post("/api/v1/streamers", json={"platform": "twitcasting", "identifier": "beta_2", "display_name": "ベータ"}, headers=headers)
        assert r_add2.status_code == 201
        s1_id, s2_id = r_add.json()["id"], r_add2.json()["id"]
        assert client.patch(f"/api/v1/streamers/{s1_id}", json={"monitoring_enabled": False}, headers=headers).status_code == 200
        assert client.patch(f"/api/v1/streamers/{s1_id}", json={"recording_enabled": False}, headers=headers).status_code == 409
        rev = client.get("/api/v1/streamers").json()["order_revision"]
        assert client.put("/api/v1/streamers/order", json={"ordered_ids": [s2_id, s1_id], "revision": rev}, headers=headers).status_code == 200
        mode_rev = client.get("/api/v1/streamers").json()["order_revision"]
        config_rev = client.get("/api/v1/settings").json()["revision"]
        assert client.put("/api/v1/streamers/order-mode", json={"mode": "custom", "revision": mode_rev, "config_revision": config_rev}, headers=headers).status_code == 200
        # 一覧の行は名前を押すと右の詳細パネルを開く（名前は /streamers/{id} へのリンク）。録画への導線は行のメニュー。
        listed = client.get("/streamers").text
        assert f'href="/streamers/{s2_id}" data-open-panel="{s2_id}">ベータ</a>' in listed
        assert 'aria-label="ベータ のその他の操作"' in listed and ">録画を見る</a>" in listed
        assert 'data-region="panel"' not in listed  # 未選択ではパネルは閉じている
        # 監視OFFの行は自動録画の切替と今すぐ確認を押せない
        row = listed.split(f'data-sid="{s1_id}"', 1)[1].split("</li>", 1)[0]
        assert 'title="監視OFFの間は変えられません"' in row and f'data-check="{s1_id}" disabled' in row
        # 直接URLは、一覧と、その配信者の詳細パネルを返す。
        detail = client.get(f"/streamers/{s1_id}")
        assert detail.status_code == 200
        assert f'data-region="panel" data-src="/partials/streamers/{s1_id}/panel' in detail.text
        assert 'data-panel-close' in detail.text and "アルファ" in detail.text
        assert "account=tiktok%2Falpha_1" in detail.text  # 録画一覧への導線
        assert client.get(f"/partials/streamers/{s1_id}/panel").status_code == 200
        assert client.get("/streamers/999999").status_code == 404
        assert client.get("/streamers/abc").status_code == 404
        assert client.get("/streamers?view=bad").status_code == 422

        assert client.delete(f"/api/v1/streamers/{s1_id}", headers=headers).status_code == 200
        assert client.get(f"/streamers/{s1_id}").status_code == 404
        assert "この配信者は一覧にありません" in client.get(f"/partials/streamers/{s1_id}/panel").text
    finally:
        engine.dispose()


def test_speech_stranded_pending_recovery_and_cuda_dll_path(tmp_path):
    import ctypes
    import os
    import sys

    import pytest

    from live_recorder_windows.configuration import read_toml
    from live_recorder_windows.database import broadcasts, open_database, segments, sessions
    from live_recorder_windows.models import ModelManager
    from live_recorder_windows.recorder import Events
    from live_recorder_windows.secrets_env import Secrets
    from live_recorder_windows.speech_worker import _register_cuda_dlls
    from live_recorder_windows.subtitles import SubtitlePipeline

    # 1) Windows CUDA DLL registration prepends nvidia/cublas/bin to PATH so LoadLibraryW resolves cublas64_12.dll.
    if sys.platform == "win32":
        dirs = _register_cuda_dlls()
        cublas_dirs = [d for d in dirs if (d / "cublas64_12.dll").is_file()]
        assert cublas_dirs, "expected nvidia/cublas/bin with cublas64_12.dll in venv"
        path_entries = [p.lower() for p in os.environ.get("PATH", "").split(os.pathsep) if p]
        assert str(cublas_dirs[0]).lower() in path_entries
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.LoadLibraryW.restype = ctypes.c_void_p
        assert k32.LoadLibraryW("cublas64_12.dll") is not None

    # 2) Stranded pending segments: request_speech_regen, recover_pending(include_running=False), and unconverged guard.
    _, settings = read_toml(Path("config.toml"))
    engine = open_database(tmp_path / "speech_pending.sqlite3", 5000)
    try:
        now_iso = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="tiktok", external_id="s-pend-1", account="ykk_1218", title="test",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id="p" * 32, broadcast_id=bid, started_at=now_iso, ended_at=now_iso, converged_at=now_iso,
                recording_state="valid", comment_state="complete", mode="auto",
            ))
            conn.execute(sessions.insert().values(
                id="u" * 32, broadcast_id=bid, started_at=now_iso, ended_at=None,
                recording_state="active", comment_state="active", mode="auto",
            ))
            conn.execute(segments.insert().values(
                id="seg_stranded_pending", session_id="p" * 32, segment_no=1, state="valid",
                temporary_path=str(tmp_path / "a.part"), path=str(tmp_path / "a.mp4"),
                speech_state="pending", ass_state="pending",
            ))
            conn.execute(segments.insert().values(
                id="seg_running", session_id="p" * 32, segment_no=2, state="valid",
                temporary_path=str(tmp_path / "b.part"), path=str(tmp_path / "b.mp4"),
                speech_state="running", ass_state="pending",
            ))
            conn.execute(segments.insert().values(
                id="seg_unconverged", session_id="u" * 32, segment_no=1, state="valid",
                temporary_path=str(tmp_path / "c.part"), path=str(tmp_path / "c.mp4"),
                speech_state="pending", ass_state="pending",
            ))

        models = ModelManager(tmp_path / "data", settings, Secrets(tmp_path), Events(), allow_download=False)
        pipe = SubtitlePipeline(engine, settings, models, Events())

        # Unconverged session cannot be manually started yet.
        with pytest.raises(RuntimeError, match="収束待ち"):
            pipe.request_speech_regen("seg_unconverged")

        # Stranded pending (not in pipe._queued) IS accepted by request_speech_regen, then duplicate is rejected.
        res = pipe.request_speech_regen("seg_stranded_pending")
        assert res["state"] == "accepted"
        assert ("speech", "seg_stranded_pending") in pipe._queued
        with pytest.raises(RuntimeError, match="すでに待機中"):
            pipe.request_speech_regen("seg_stranded_pending")

        # recover_pending(include_running=False) does NOT re-enqueue running segments, only stranded pending.
        pipe._queued.clear()
        with pipe._queue.mutex:
            pipe._queue.queue.clear()
        added = pipe.recover_pending(include_running=False)
        # 回収対象は文字起こしとASS。SRT出力は投入しない。
        assert added == 1
        assert ("speech", "seg_stranded_pending") in pipe._queued
        assert ("comment", "seg_stranded_pending") not in pipe._queued
        assert ("comment", "seg_running") not in pipe._queued
        assert ("speech", "seg_running") not in pipe._queued
    finally:
        engine.dispose()

    # 3) speech_worker writes UTF-8 bytes directly to stdout.buffer (immune to Windows cp932 default encoding).
    import json as _json
    import subprocess as _sp

    probe_code = "\n".join([
        "import sys, types",
        "from unittest.mock import patch",
        "import numpy as np",
        "import live_recorder_windows.speech_worker as sw",
        "class _Seg:",
        "    start = 0.1",
        "    end = 1.2",
        "    text = '日本語の発話テスト'",
        "class _M:",
        "    def __init__(self, *a, **kw): pass",
        "    def transcribe(self, *a, **kw): return ([_Seg()], None)",
        "sys.modules['faster_whisper'] = types.SimpleNamespace(WhisperModel=_M)",
        "sys.argv = ['speech_worker', 'dummy.wav', 'dummy_dir', 'ja', 'cpu', 'int8', '{}']",
        "with patch.object(sw, '_load_wav_float32', return_value=np.ones(160, dtype=np.float32)):",
        "    raise SystemExit(sw.main())",
    ])
    res_proc = _sp.run([sys.executable, "-I", "-c", probe_code], capture_output=True, check=True, timeout=15)
    decoded = _json.loads(res_proc.stdout.decode("utf-8"))
    assert decoded["cues"] == [{
        "start_ms": 100, "end_ms": 1200, "raw_start_ms": 100, "raw_end_ms": 1200,
        "text": "日本語の発話テスト", "timing_source": "segment", "avg_logprob": None,
        "compression_ratio": 0.0, "no_speech_prob": 0.0, "quality_flags": ["no_word_times"],
    }]


def test_system_monitor_quota_display(tmp_path):
    """システム状態の「サービス別監視枠」が3層レート設定（持続・バースト・同一配信者）を表示する。"""
    root = tmp_path.resolve() / "inst_quota"
    prepare_dedicated(Path.cwd(), root, 18083)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        svc = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
        client = TestClient(svc.app, base_url="http://127.0.0.1:18083")
        api = client.get("/api/v1/system")
        assert api.status_code == 200
        mon = api.json()["monitor"]
        assert mon["tiktok"]["configured_rate"] == 8.0
        assert mon["tiktok"]["min_gap_seconds"] == 3.0
        assert mon["tiktok"]["per_streamer_interval_seconds"] == 8
        assert mon["twitcasting"]["configured_rate"] == 45.0
        assert mon["twitcasting"]["min_gap_seconds"] == 1.0
        assert mon["twitcasting"]["per_streamer_interval_seconds"] == 3

        for path in ("/system", "/partials/system"):
            r = client.get(path)
            assert r.status_code == 200
            # 監視の送信枠は取得の健全性の表のサービス行に置く（サービス1行・処理の列）
            assert 'class="mon-service"' not in r.text and 'id="mon-title"' not in r.text
            tiktok_at = r.text.find('<th scope="row">TikTok<small>外部接続 保留中</small></th>')
            twitcasting_at = r.text.find('<th scope="row">ツイキャス<small>外部接続 保留中</small></th>')
            assert 0 < tiktok_at < twitcasting_at
            assert tiktok_at < r.text.find('title="持続 8 回/分・バースト 3 秒・同一配信者 8 秒">持続 8 回/分', tiktok_at) < twitcasting_at
            assert twitcasting_at < r.text.find('title="持続 45 回/分・バースト 1 秒・同一配信者 3 秒">持続 45 回/分', twitcasting_at)
        page = client.get("/system")
        assert page.status_code == 200
        assert '<h2 id="storage-title">保存先' in page.text
        assert "<dt>FFmpeg / ffprobe</dt>" in page.text
        assert "ツイキャス Client ID" in page.text and "ツイキャス Client Secret" in page.text
        assert "Hugging Face トークン" not in page.text  # 任意のトークンは設定で確認する
        assert "設定で登録" not in page.text and 'href="#reconcile-title"' not in page.text
        assert "ストレージ照合を実行" in page.text
        settings = client.get("/settings")
        assert settings.status_code == 200 and "Hugging Face トークン（任意）" in settings.text
        assert client.get("/partials/dashboard/side").status_code == 404  # 再設計B：右列・KPIは廃止
        assert client.get("/partials/dashboard/kpi").status_code == 404
        head = client.get("/partials/dashboard/head").text
        # 最大監視間隔は見出し直下の1行に置き、開閉は部分更新後も保つ（data-view-id）。
        assert '<details class="mspan" data-view-id="monitor-span"><summary>最大監視間隔 対象なし</summary>' in head
        assert "<span>TikTok</span> <span>対象なし</span>" in head and "<span>ツイキャス</span> <span>対象なし</span>" in head
        for word in ("録画先", "録画ツール", "ツイキャス認証情報"):
            assert word not in head
        dashboard = client.get("/").text
        attention = client.get("/partials/dashboard/attention").text
        # URL録画は見出し行の入力欄（ダイアログではない）
        assert 'id="instant-form"' in dashboard and 'data-open="instant-dialog"' not in dashboard
        # 初回は要対応の位置に「はじめに」。配信者の追加へ案内する。
        for rendered in (dashboard, attention):
            assert '<h2 id="attention-title">はじめに' in rendered
            assert 'href="/streamers">配信者を追加</a>' in rendered or 'href="/streamers"' in rendered and "配信者を追加" in rendered
        assert "録画はまだありません" in dashboard and ">すべての録画を表示</a>" not in dashboard
        create_streamer(engine, platform="tiktok", identifier="span_tt")
        create_streamer(engine, platform="twitcasting", identifier="span_tc")
        assert "はじめに" not in client.get("/partials/dashboard/attention").text
        opened = client.get("/partials/dashboard/head").text
        assert "<summary>最大監視間隔 TikTok 8秒（1人）</summary>" in opened
        assert "<span>ツイキャス</span> <span>3秒（1人）</span>" in opened
    finally:
        engine.dispose()

