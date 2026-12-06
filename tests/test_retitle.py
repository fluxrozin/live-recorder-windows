"""「無題」で命名が固定された確定済みセッションのファイル名の付け直し（統合案 U21 第2段）。"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from live_recorder_windows import retitle
from live_recorder_windows.database import broadcasts, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.retitle import RetitleRefused, plan_retitle, recover_retitle, retitle_session

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows file identity and handle renames")

SID = "ab" * 16
OLD = "caster_20261205_100000_tiktok_無題"


def _ids(path: Path) -> dict:
    vol, fid = file_identity(path)
    return {"volume": str(vol), "file": str(fid)}


def _setup(tmp_path: Path, *, title: str = "夜の雑談", extended: bool = True, second_segment: bool = True):
    folder = tmp_path / "rec" / "caster" / "2026-12-05"
    folder.mkdir(parents=True)
    control = tmp_path / "control"
    control.mkdir()
    engine = open_database(tmp_path / "db.sqlite3", 5000)
    now = datetime(2026, 12, 5, 1, tzinfo=UTC).isoformat()
    with engine.begin() as connection:
        bid = connection.execute(broadcasts.insert().values(
            platform="tiktok", external_id="stream:1", account="caster", title=title,
        )).inserted_primary_key[0]
        connection.execute(sessions.insert().values(
            id=SID, broadcast_id=bid, started_at=now, ended_at=now, converged_at=now,
            recording_state="valid", comment_state="complete", naming_stem=OLD, naming_directory=str(folder),
        ))
        for no in (1, 2) if second_segment else (1,):
            stem = f"{OLD}_seg{no:03d}"
            files = {"path": folder / f"{stem}.mp4", "srt_path": folder / f"{stem}_comment.srt",
                     "speech_path": folder / f"{stem}_speech.srt"}
            if extended and no == 1:
                files["ass_path"] = folder / f"{stem}_normal.ass"
                files["extended_ass_path"] = folder / f"{stem}.ass"
            else:
                files["ass_path"] = folder / f"{stem}.ass"
            values = {"id": f"seg{no}", "session_id": SID, "state": "valid", "segment_no": no,
                      "temporary_path": str(folder / f".{stem}.part"),
                      "srt_state": "valid", "speech_state": "completed", "ass_state": "completed",
                      "extended_ass_state": "completed" if extended and no == 1 else "none"}
            for column, path in files.items():
                path.write_bytes(column.encode())
                ids = _ids(path)
                prefix = column.removesuffix("_path") if column != "path" else ""
                values[column] = str(path)
                values[f"{prefix}_volume_id" if prefix else "volume_id"] = ids["volume"]
                values[f"{prefix}_file_id" if prefix else "file_id"] = ids["file"]
            values["speech_last_good_path"] = str(files["speech_path"])
            values["ass_last_good_path"] = str(files["ass_path"])
            connection.execute(segments.insert().values(**values))
    return engine, folder, control


def test_retitle_renames_all_managed_files_and_db_once(tmp_path):
    engine, folder, control = _setup(tmp_path)
    try:
        plan = plan_retitle(engine, SID, active_ids=set())
        assert plan["new_stem"] == "caster_20261205_100000_tiktok_夜の雑談" and len(plan["files"]) == 9
        result = retitle_session(engine, control, SID, active_ids=set())
        assert result["renamed_files"] == 9
        names = sorted(p.name for p in folder.iterdir())
        assert all("無題" not in name for name in names)
        new = "caster_20261205_100000_tiktok_夜の雑談"
        assert f"{new}_seg001.ass" in names and f"{new}_seg001_normal.ass" in names  # 拡張ASSの配置は保つ
        with engine.connect() as connection:
            stem = connection.scalar(sa.select(sessions.c.naming_stem).where(sessions.c.id == SID))
            rows = connection.execute(sa.select(segments).order_by(segments.c.segment_no)).mappings().all()
        assert stem == new
        for row in rows:
            for column in ("path", "srt_path", "speech_path", "ass_path", "speech_last_good_path", "ass_last_good_path"):
                assert Path(row[column]).is_file() and new in row[column]
            assert file_identity(Path(row["path"])) == (int(row["volume_id"]), int(row["file_id"]))  # 実体は同じ
        assert not (control / "retitle.json").exists()
        with pytest.raises(RetitleRefused) as again:  # 1回だけ
            plan_retitle(engine, SID, active_ids=set())
        assert again.value.code == "not_applicable"
    finally:
        engine.dispose()


@pytest.mark.parametrize("case", ["active", "busy", "no_title", "symbols_only", "collision", "replaced", "subtitle_running"])
def test_retitle_refuses_unsafe_or_inapplicable_sessions(tmp_path, case):
    # 「...」は禁止文字ではないが、末尾の点を外すと空になり「無題」のままになる。
    engine, folder, control = _setup(tmp_path, title="..." if case == "symbols_only" else ("" if case == "no_title" else "雑談"))
    try:
        active: set[str] = set()
        busy = False
        if case == "active":
            active = {SID}
        elif case == "busy":
            busy = True
        elif case == "collision":
            (folder / "caster_20261205_100000_tiktok_雑談_seg002_speech.srt").write_bytes(b"stray")
        elif case == "replaced":
            target = folder / f"{OLD}_seg002_comment.srt"
            target.unlink()
            target.write_bytes(b"outsider")
        elif case == "subtitle_running":
            with engine.begin() as connection:
                connection.execute(segments.update().where(segments.c.id == "seg2").values(speech_state="running"))
        before = sorted(p.name for p in folder.iterdir())
        with pytest.raises(RetitleRefused) as refused:
            retitle_session(engine, control, SID, active_ids=active, busy=busy)
        if case == "no_title":
            assert refused.value.code == "not_applicable"
        assert sorted(p.name for p in folder.iterdir()) == before  # 何も変えない
        assert not (control / "retitle.json").exists()
    finally:
        engine.dispose()


def test_failure_midway_restores_original_names(tmp_path, monkeypatch):
    engine, folder, control = _setup(tmp_path)
    try:
        before = sorted(p.name for p in folder.iterdir())
        real = retitle.move_owned
        calls = {"n": 0}

        def flaky(source, destination, expected):
            calls["n"] += 1
            if calls["n"] == 4:
                raise OSError("file is open in a player")
            return real(source, destination, expected)

        monkeypatch.setattr(retitle, "move_owned", flaky)
        with pytest.raises(OSError):
            retitle_session(engine, control, SID, active_ids=set())
        monkeypatch.setattr(retitle, "move_owned", real)
        assert sorted(p.name for p in folder.iterdir()) == before
        with engine.connect() as connection:
            assert connection.scalar(sa.select(sessions.c.naming_stem).where(sessions.c.id == SID)) == OLD
        assert not (control / "retitle.json").exists()
    finally:
        engine.dispose()


def test_startup_recovery_rolls_back_uncommitted_and_clears_committed(tmp_path, monkeypatch):
    engine, folder, control = _setup(tmp_path, second_segment=False, extended=False)
    try:
        before = sorted(p.name for p in folder.iterdir())
        # 改名の途中で落ちた（DB未更新）：起動時に旧名へ戻す
        crash = SystemExit("process killed")

        def die(*_args, **_kwargs):
            raise crash

        monkeypatch.setattr(retitle, "_commit", die)
        monkeypatch.setattr(retitle, "_rollback", die)  # 片付けの前にプロセスが止まったことにする
        with pytest.raises(SystemExit):
            retitle_session(engine, control, SID, active_ids=set())
        monkeypatch.undo()
        journal = json.loads((control / "retitle.json").read_text(encoding="utf-8"))
        assert journal["phase"] == "renaming" and sorted(p.name for p in folder.iterdir()) != before
        assert recover_retitle(engine, control) == "rolled_back"
        assert sorted(p.name for p in folder.iterdir()) == before and not (control / "retitle.json").exists()

        # DB更新後に落ちた：起動時は途中経過を消すだけで、新名を保つ
        monkeypatch.setattr(retitle, "_write_journal", _keep_journal_on_clear(retitle._write_journal))
        retitle_session(engine, control, SID, active_ids=set())
        monkeypatch.undo()
        assert (control / "retitle.json").exists()
        renamed = sorted(p.name for p in folder.iterdir())
        assert recover_retitle(engine, control) == "completed"
        assert sorted(p.name for p in folder.iterdir()) == renamed and not (control / "retitle.json").exists()
        assert recover_retitle(engine, control) is None
    finally:
        engine.dispose()


def _keep_journal_on_clear(original):
    def write(control, value):
        if value is None:
            return  # 最後の片付けの直前に落ちたことにする
        original(control, value)
    return write


def test_detail_shows_button_and_api_renames(tmp_path):
    from live_recorder_windows.runtime import Target, prepare_dedicated
    from live_recorder_windows.server import Service

    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18124)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine, folder, _control = _setup(tmp_path, extended=False, second_segment=False)
    engine.dispose()
    db_target = data / "live-recorder.sqlite3"
    (tmp_path / "db.sqlite3").replace(db_target)
    engine = open_database(db_target, 5000)
    try:
        service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
        base = "http://127.0.0.1:18124"
        client = TestClient(service.app, base_url=base)
        headers = {"X-CSRF-Token": service.csrf, "Origin": base}
        page = client.get(f"/recordings/{SID}").text
        assert 'data-retitle="' in page and "ファイル名をタイトルに合わせる" in page
        assert "caster_20261205_100000_tiktok_夜の雑談_seg001.mp4" in page  # 変更後の名前の例
        assert client.post(f"/api/v1/sessions/{SID}/retitle", json={}).status_code == 403  # CSRFなし
        done = client.post(f"/api/v1/sessions/{SID}/retitle", headers=headers, json={})
        assert done.status_code == 200 and done.json()["renamed_files"] == 4
        assert all("無題" not in p.name for p in folder.iterdir())
        assert 'data-retitle="' not in client.get(f"/recordings/{SID}").text
        again = client.post(f"/api/v1/sessions/{SID}/retitle", headers=headers, json={})
        assert again.status_code == 409
        assert client.post(f"/api/v1/sessions/{'c' * 32}/retitle", headers=headers, json={}).status_code == 404
    finally:
        engine.dispose()


def test_residual_journal_refuses_another_retitle_and_keeps_it(tmp_path):
    engine, folder, control = _setup(tmp_path)
    try:
        (control / "retitle.json").write_text('{"session_id": "other", "files": []}', encoding="utf-8")
        before = sorted(p.name for p in folder.iterdir())
        with pytest.raises(RetitleRefused):
            retitle_session(engine, control, SID, active_ids=set())
        assert sorted(p.name for p in folder.iterdir()) == before
        assert json.loads((control / "retitle.json").read_text(encoding="utf-8"))["session_id"] == "other"
    finally:
        engine.dispose()


def test_retitle_lock_is_process_wide_and_journal_temporaries_are_unique(tmp_path, monkeypatch):
    """session_work_lock はセッション単位。共通の途中経過ファイルは、別セッションでも _RETITLE_LOCK で守る。"""
    import threading

    engine, folder, control = _setup(tmp_path, second_segment=False, extended=False)
    try:
        temporaries: list[str] = []
        real_replace = Path.replace

        def spy(self, target):
            if self.name.endswith(".pending"):
                temporaries.append(self.name)
            return real_replace(self, target)

        monkeypatch.setattr(Path, "replace", spy)
        done = threading.Event()
        errors: list[BaseException] = []

        def run():
            try:
                retitle_session(engine, control, SID, active_ids=set())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                done.set()

        with retitle._RETITLE_LOCK:  # 別セッションの付け直しが実行中の状態
            worker = threading.Thread(target=run)
            worker.start()
            assert not done.wait(0.5)  # 別セッションでも待たされる（session_work_lock だけでは止まらない）
            assert not (control / "retitle.json").exists()
        worker.join(30)
        assert done.is_set() and not errors
        assert temporaries and all(name != "retitle.json.pending" for name in temporaries)
        assert all(name.startswith("retitle.json.") and name.endswith(".pending") for name in temporaries)
        assert len(set(temporaries)) == len(temporaries)
    finally:
        engine.dispose()
