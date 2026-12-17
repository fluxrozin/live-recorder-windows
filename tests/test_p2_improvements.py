"""統合レビュー（f911a93）の任意改善 P-6〜P-13・L-1 の回帰試験。"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows import migration, retitle, speech_worker, subtitles, web
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions
from live_recorder_windows.recorder import Events, Rejected
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service
from live_recorder_windows.subtitles import SubtitlePipeline

REPO = Path(__file__).resolve().parents[1]
HOST = "http://127.0.0.1:18098"


# ------------------------------------------------------------ P-6 コメントIDの問い合わせを分ける
def test_extended_timeline_queries_comment_ids_in_chunks(tmp_path, monkeypatch):
    engine = open_database(tmp_path / "t.sqlite3", 5000)
    now = datetime.now(UTC).isoformat()
    total = 1300
    with engine.begin() as conn:
        bid = int(conn.execute(broadcasts.insert().values(
            platform="twitcasting", external_id="m1", account="a", title="t")).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id="s1", broadcast_id=bid, started_at=now, ended_at=now,
            recording_state="valid", comment_state="complete", mode="instant"))
        conn.execute(segments.insert().values(
            id="seg1", session_id="s1", state="valid", segment_no=1, temporary_path="x.part", path="x.mp4",
            volume_id="1", file_id="1", started_at=now, wall_started_at=now, duration_ms=1000,
            srt_state="none", speech_state="none", ass_state="none", raw_retained=False,
            ass_kind="extended", ass_path="x.ass", ass_volume_id="1", ass_file_id="2"))
        conn.execute(comments.insert(), [
            {"session_id": "s1", "event_id": f"e{i}", "received_at": now, "author": "u", "body": f"c{i}"}
            for i in range(1, total + 1)
        ])
    events = [{"kind": "comment", "start_ms": i, "end_ms": i + 1, "comment_id": i, "body": "", "received_fallback": False}
              for i in range(1, total + 1)]
    monkeypatch.setattr(subtitles, "_read_extended_ass", lambda *_: {"header": {}, "events": events})
    sizes: list[int] = []

    @sa.event.listens_for(engine, "before_cursor_execute")
    def count(_conn, _cursor, statement, parameters, *_):
        if "comments" in statement and "IN" in statement:
            sizes.append(len(parameters))

    try:
        pipe = SubtitlePipeline(engine, read_toml(REPO / "config.toml")[1], None, Events())
        result = pipe.read_extended_timeline("seg1", size=total)
        assert result is not None and len(result["ext_rows"]) == total
        assert all(row["author_row"] is not None for row in result["ext_rows"])
        assert len(sizes) == 3 and max(sizes) <= 501  # 500件＋セッションID
    finally:
        engine.dispose()


# ------------------------------------------------------------ P-7 ログ終了日の上限
@pytest.mark.parametrize("precision", ["day", "minute", "second"])
def test_log_exclusive_overflow_is_a_422(precision):
    wall = datetime(9999, 12, 31, 23, 59, 59)
    with pytest.raises(Rejected) as caught:
        web._log_exclusive((wall, precision), UTC)
    assert caught.value.status == 422


# ------------------------------------------------------------ P-8 保存先の変更を待たせる／P-10 認証情報の保存
def _client(tmp_path):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(REPO, root, 18098)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
    client = TestClient(service.app, base_url=HOST)
    return service, engine, client, {"X-CSRF-Token": service.csrf, "Origin": HOST}, root


def test_recording_root_change_waits_for_a_running_migration(tmp_path, monkeypatch):
    service, engine, client, headers, root = _client(tmp_path)
    try:
        new_root = root / "alt"
        new_root.mkdir()
        revision = client.get("/api/v1/settings").json()["revision"]
        monkeypatch.setattr(type(service.migrator), "running", property(lambda _self: True))
        busy = client.put("/api/v1/settings", headers=headers, json={"revision": revision, "values": {"paths.recording_root": str(new_root)}})
        assert busy.status_code == 409
        other = client.put("/api/v1/settings", headers=headers, json={"revision": revision, "values": {"storage.min_free_gib": 6}})
        assert other.status_code == 200  # 保存先以外は待たせない
        monkeypatch.undo()
        revision = client.get("/api/v1/settings").json()["revision"]
        ok = client.put("/api/v1/settings", headers=headers, json={"revision": revision, "values": {"paths.recording_root": str(new_root)}})
        assert ok.status_code == 200
    finally:
        engine.dispose()


def test_secret_write_and_delete_run_off_the_event_loop(tmp_path, monkeypatch):
    service, engine, client, headers, _ = _client(tmp_path)
    try:
        threads = []
        real = service.secrets.write

        def spy(name, value):
            import threading
            threads.append(threading.current_thread())
            return real(name, value)

        monkeypatch.setattr(service.secrets, "write", spy)
        ref = "twitcasting_client_id_env"
        assert client.put(f"/api/v1/credentials/{ref}", headers=headers, json={"value": "abc"}).status_code == 200
        assert client.delete(f"/api/v1/credentials/{ref}", headers=headers).status_code == 200
        import threading
        assert len(threads) == 2 and all(t is not threading.main_thread() for t in threads)
    finally:
        engine.dispose()


# ------------------------------------------------------------ R-2 同時保存
def test_concurrent_secret_writes_are_serialised_in_process(tmp_path, monkeypatch):
    import contextlib
    import threading

    from live_recorder_windows import secrets_env

    real = secrets_env.exclusive

    @contextlib.contextmanager
    def slow(path):
        with real(path):
            threading.Event().wait(0.05)  # 保存が重なる時間を作る
            yield

    monkeypatch.setattr(secrets_env, "exclusive", slow)
    store = secrets_env.Secrets(tmp_path)
    names = [f"LIVE_RECORDER_R2_{i}" for i in range(6)]
    errors: list[BaseException] = []
    start = threading.Barrier(len(names))

    def save(name):
        start.wait()
        try:
            store.write(name, f"v-{name}")
        except BaseException as exc:  # noqa: BLE001 - 失敗を集めて検査する
            errors.append(exc)

    workers = [threading.Thread(target=save, args=(name,)) for name in names]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert errors == []
    reloaded = secrets_env.Secrets(tmp_path)
    assert all(reloaded.get(name) == f"v-{name}" for name in names)


def test_secret_write_busy_from_another_process_is_a_409(tmp_path, monkeypatch):
    from live_recorder_windows.runtime import Busy

    service, engine, client, headers, _ = _client(tmp_path)
    try:
        def busy(*_a):
            raise Busy("対象を排他できません")

        monkeypatch.setattr(service.secrets, "write", busy)
        ref = "twitcasting_client_id_env"
        saved = client.put(f"/api/v1/credentials/{ref}", headers=headers, json={"value": "abc"})
        deleted = client.delete(f"/api/v1/credentials/{ref}", headers=headers)
        assert saved.status_code == 409 and deleted.status_code == 409
        assert "更新中" in saved.text
    finally:
        engine.dispose()


# ------------------------------------------------------------ P-9 巻き戻しの控え
def _plan(tmp_path):
    src = tmp_path / "src.bin"
    dst = tmp_path / "dst.bin"
    src.write_bytes(b"x")
    return {
        "session_id": "s", "dest_root": str(tmp_path),
        "files": [{"src": str(src), "dst": str(dst), "same_volume": True, "src_id": [1, 2]}],
    }


def test_migration_rollback_returns_stuck_files_and_keeps_journal(tmp_path, monkeypatch):
    dst = tmp_path / "dst.bin"
    dst.write_bytes(b"x")
    plan = _plan(tmp_path)
    plan["files"][0]["src"] = str(tmp_path / "gone.bin")
    monkeypatch.setattr(migration, "file_identity", lambda _p: (1, 2))

    def fail(*_a, **_k):
        raise OSError("locked")

    monkeypatch.setattr(migration, "move_owned", fail)
    assert migration._rollback(plan) == ["dst.bin"]

    control = tmp_path / "control"
    control.mkdir()
    migration._write_journal(control, plan)
    engine = open_database(tmp_path / "m.sqlite3", 5000)
    monkeypatch.setattr(migration, "_committed_in_db", lambda *_a: False)
    try:
        assert migration.recover_migration(engine, control) is None
        assert migration._read_journal(control) is not None  # 戻せなかったので控えを残す
        monkeypatch.setattr(migration, "move_owned", lambda *_a, **_k: None)
        assert migration.recover_migration(engine, control) == "rolled_back"
        assert migration._read_journal(control) is None
    finally:
        engine.dispose()


def test_retitle_journal_is_fsynced(tmp_path, monkeypatch):
    synced = []
    monkeypatch.setattr(retitle.os, "fsync", lambda fd: synced.append(fd))
    retitle._write_journal(tmp_path, {"files": []})
    assert synced and json.loads(retitle._journal_path(tmp_path).read_text(encoding="utf-8")) == {"files": []}


# ------------------------------------------------------------ P-11 一時フォルダーの後片付け
def test_temporary_directories_ignore_cleanup_errors():
    source = (REPO / "src" / "live_recorder_windows" / "subtitles.py").read_text(encoding="utf-8")
    for prefix in (".speech-", ".extended-ass-", ".preview-"):
        line = next(line for line in source.splitlines() if f'prefix="{prefix}"' in line)
        assert "ignore_cleanup_errors=True" in line, prefix


# ------------------------------------------------------------ P-12 復号できない認証情報の削除
def test_settings_page_enables_delete_for_unreadable_secret(tmp_path):
    service, engine, client, _, _ = _client(tmp_path)
    try:
        service.secrets._unreadable.add(service.settings["credentials"]["twitcasting_client_id_env"])
        page = client.get("/settings").text
        row = page.split('data-secret="twitcasting_client_id_env"')[1].split("</form>")[0]
        assert "復号できません" in row
        delete = next(part for part in row.split("<button") if "data-secret-delete" in part)
        assert "disabled" not in delete.split(">")[0]
    finally:
        engine.dispose()


# ------------------------------------------------------------ P-13 VAD の実行時エラー
def test_speech_clips_returns_none_when_vad_fails_and_main_disables_internal_vad(monkeypatch):
    import types

    fake = types.ModuleType("faster_whisper.vad")

    class VadOptions:
        def __init__(self, **_kw):
            pass

    def broken(*_a, **_k):
        raise RuntimeError("onnxruntime failure")

    fake.VadOptions, fake.get_speech_timestamps = VadOptions, broken
    monkeypatch.setitem(sys.modules, "faster_whisper.vad", fake)
    assert speech_worker._speech_clips(object(), {"vad_filter": True}) is None
    # 区間が無い（None）ときは、内部VADを使わず全体を認識する。
    params = {"vad_filter": False}
    assert speech_worker._transcribe_options("ja", params, clips=None)["vad_filter"] is False


# ------------------------------------------------------------ L-1 区間の間で始まるcue
def test_clamp_to_clip_gap_start_overlapping_next_clip_clamps_to_next_clip():
    """区間と区間の間（声の無い部分）で始まり、次の区間と重なるcueは次の区間へ収める。
    どの区間とも重ならない純粋な無音ギャップ内のcueは従来どおり None（除外）を返す。"""
    from live_recorder_windows.speech_quality import clamp_to_clip

    clips = [(0.0, 10.0), (20.0, 30.0)]
    assert clamp_to_clip(15.0, 25.0, clips) == (20.0, 25.0)
    assert clamp_to_clip(11.0, 19.0, clips) is None
    assert clamp_to_clip(19.96, 25.0, clips) == (20.0, 25.0)  # 区間の開始の丸め誤差（0.05秒以内）は次の区間へ収まる


# ------------------------------------------------------------ P-14 DPAPI の失敗コード／P-15 ヘルスの features
@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI はWindowsのみ")
def test_dpapi_failure_reports_the_thread_last_error_and_roundtrips():
    import base64

    from live_recorder_windows import secrets_env

    assert secrets_env.unprotect("LIVE_RECORDER_X", secrets_env.protect("LIVE_RECORDER_X", "値")) == "値"
    garbage = secrets_env.PREFIX + base64.b64encode(b"not a dpapi blob").decode("ascii")
    with pytest.raises(secrets_env.SecretUnavailable) as caught:
        secrets_env.unprotect("LIVE_RECORDER_X", garbage)
    assert "WinError" in str(caught.value) and "WinError 0)" not in str(caught.value)


def test_health_features_do_not_report_a_constant_external_flag(tmp_path):
    service, engine, client, _, _ = _client(tmp_path)
    try:
        features = client.get("/api/v1/health").json()["features"]
        assert set(features) == {"media_root_ready", "recording"}
    finally:
        engine.dispose()


# ------------------------------------------------------------ P-1〜P-5 画面（実ブラウザの確認は別途。ここは回帰の目印）
WEBUI = REPO / "src" / "live_recorder_windows" / "webui"
APP = WEBUI / "static" / "app"


def test_breakpoints_use_range_syntax_and_have_no_gap():
    """配信者の詳細パネルは約1320px未満で一覧に代わる。CSS と JS が同じ境界を使い、間に幅の隙間を作らない。"""
    css = (APP / "css" / "pages" / "streamers.css").read_text(encoding="utf-8")
    js = (APP / "js" / "pages" / "streamers.js").read_text(encoding="utf-8")
    assert "@media (max-width: 1319px)" in css and "min-width: 1320px" not in css
    assert js.count('matchMedia("(max-width: 1319px)")') >= 1 and "1320px" not in js
    # 幅1319〜1320px の間で両方の配置が外れる指定（min-width 側の別の境界）を置かない
    assert ".wv.open { grid-template-columns: minmax(0, 1fr) var(--pane-w); }" in css


def test_narrow_widths_fold_columns_and_drawer_contract():
    """狭い幅では列を畳み、パネルはドロワーにせず一覧に代わる。メニューやダイアログの Esc はパネルを閉じない。"""
    css = (APP / "css" / "pages" / "streamers.css").read_text(encoding="utf-8")
    js = (APP / "js" / "pages" / "streamers.js").read_text(encoding="utf-8")
    for selector in (".li .col-n { display: none !important; }", ".li .col-w { display: none !important; }",
                     ".wv.open .col-t, .wv.open .col-w { display: none !important; }"):
        assert selector in css, selector
    panel = (WEBUI / "templates" / "app" / "partials" / "streamer_panel.html").read_text(encoding="utf-8")
    assert 'tabindex="-1"' in panel  # 開いたときに見出しへフォーカスを移す
    guard = js.split('if (event.key !== "Escape"')[1].split("\n")[0]
    assert "event.defaultPrevented" in guard and '$("dialog[open]")' in guard and '$("details.menu[open]")' in guard
    interaction = (APP / "js" / "core" / "interaction.js").read_text(encoding="utf-8")
    assert 'if (event.key !== "Escape") return;' in interaction


# ------------------------------------------------------------ R-4・R-5（実ブラウザの確認は別途。ここは回帰の目印）
def test_drawer_inert_covers_sidebar():
    """ドロワーとスクリムは置かない（Z3）。パネルが一覧に代わる幅では一覧を表示から外し、Tab が背面へ出ない。"""
    css = (APP / "css" / "pages" / "streamers.css").read_text(encoding="utf-8")
    narrow = css.split("@media (max-width: 1319px) {")[1].split("}\n}")[0]
    assert ".wv.open > .lv { display: none; }" in narrow and ".wv.open .pane .back { display: inline-flex;" in narrow
    assert "inert" not in (APP / "js" / "pages" / "streamers.js").read_text(encoding="utf-8")
    assert "scrim" not in css


def test_streamer_reason_is_narrowed_below_1440_without_panel():
    """状態の理由は1行で省略し、全文はツールチップで読める。"""
    css = (APP / "css" / "pages" / "streamers.css").read_text(encoding="utf-8")
    assert ".stc .why { color: var(--sub); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }" in css
    rows = (WEBUI / "templates" / "app" / "partials" / "streamer_list.html").read_text(encoding="utf-8")
    assert '<small class="why" title="{{ r.reason }}">{{ r.reason }}</small>' in rows
