"""a36dc3c レビュー再精査で確認した回帰（デッドロック、字幕尺、秘匿、削除安全、設定境界）。"""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from live_recorder_windows.configuration import validate
from live_recorder_windows.database import broadcasts, open_database, segments, sessions
from live_recorder_windows.logs import configure_file_logging, read_logs, redact
from live_recorder_windows.maintenance import delete_archive, is_retention_expansion
from live_recorder_windows.retry_budget import suppress_broadcast_auto
from live_recorder_windows.subtitles import adjust_speech_cues
from live_recorder_windows.web import coerce

ASS = {
    "speech_gap_threshold_seconds": 0.4,
    "speech_seconds_per_character": 0.4,
    "speech_min_duration_seconds": 2.5,
    "speech_max_duration_seconds": 10.0,
}


def test_nested_suppress_uses_the_open_transaction(tmp_path: Path):
    engine = open_database(tmp_path / "nested.sqlite3", 5000)
    try:
        with engine.begin() as connection:
            broadcast_id = int(connection.execute(broadcasts.insert().values(
                platform="fixture", external_id="nested-1", account="demo", title="live",
            )).inserted_primary_key[0])
            suppress_broadcast_auto(engine, broadcast_id, "manual_stop", connection=connection)
        suppressed, reason = __import__(
            "live_recorder_windows.retry_budget", fromlist=["is_broadcast_auto_suppressed"]
        ).is_broadcast_auto_suppressed(engine, broadcast_id)
        assert suppressed and reason == "manual_stop"
    finally:
        engine.dispose()


def test_speech_cue_extends_short_and_shortens_long_gaps():
    short = adjust_speech_cues(
        [{"start_ms": 0, "end_ms": 200, "text": "あ"}], 60_000, ASS,
    )
    assert short[0]["end_ms"] == 2500
    long = adjust_speech_cues(
        [{"start_ms": 0, "end_ms": 20_000, "text": "あ"}], 60_000, ASS,
    )
    assert long[0]["end_ms"] == 2500
    # 間が0.4秒以内で、まとめないと最短表示時間(2.5秒)を確保できない連続発話は
    # 1グループにまとめて表示時間を調整する（本文は落とさずSRTは変えない）。
    close = adjust_speech_cues(
        [
            {"start_ms": 0, "end_ms": 1000, "text": "あ"},
            {"start_ms": 1200, "end_ms": 2000, "text": "い"},
        ],
        60_000, ASS,
    )
    assert len({c["group"] for c in close}) == 1
    # 後の発話は自分の開始（1.2秒）から出すため、そこから最短表示時間を確保する。
    assert all(c["start_ms"] == 0 and c["end_ms"] == 3700 for c in close)
    assert [c["text"] for c in sorted(close, key=lambda c: c["order"])] == ["あ", "い"]
    # 自身の元の終了時刻が最短表示時間を既に満たしているときは延長しない。
    already_long = adjust_speech_cues(
        [
            {"start_ms": 0, "end_ms": 3000, "text": "あ"},
            {"start_ms": 3200, "end_ms": 4000, "text": "い"},
        ],
        60_000, ASS,
    )
    assert already_long[0]["end_ms"] == 3000


def test_redact_masks_bearer_and_the_log_file(tmp_path: Path):
    secret = "Bearer super-secret-token"
    masked = redact(f"Authorization: {secret}")
    assert "super-secret-token" not in masked
    settings = {"logging": {"log_level": "INFO", "max_file_mib": 1, "max_files": 2}}
    log_file = configure_file_logging(tmp_path, settings)
    import logging

    logging.getLogger("live_recorder_windows").info("header Authorization: %s", secret)
    for handler in logging.getLogger("live_recorder_windows").handlers:
        handler.flush()
    assert b"super-secret-token" not in log_file.read_bytes()


def test_retention_expansion_includes_capacity():
    assert is_retention_expansion(False, 0, True, 0, old_min=0, new_min=0) is True
    assert is_retention_expansion(True, 30, True, 30, old_min=5, new_min=10) is True
    assert is_retention_expansion(True, 30, True, 30, old_min=10, new_min=5) is False
    assert is_retention_expansion(False, 0, True, 0, old_min=10, new_min=10) is True


def test_log_reader_keeps_lowercase_level_and_continuation(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "app.log").write_text(
        "2026-11-28T18:00:00+0900 error [fixture] operation failed\n  details of failed operation\n",
        encoding="utf-8",
    )
    records, total, _, _ = read_logs(tmp_path, level="ERROR", query="details")
    assert total == 1
    assert records[0]["level"] == "ERROR"
    assert records[0]["summary"] == "operation failed"


def test_log_reader_pages_through_current_and_rotated_files(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "app.log").write_text(
        "".join(f"2026-11-28T18:00:00+0900 INFO [fixture] line {index}\n" for index in range(4001)),
        encoding="utf-8",
    )
    (log_dir / "app.log.1").write_text(
        "2026-11-28T17:00:00+0900 INFO [fixture] rotated line\n",
        encoding="utf-8",
    )
    first, total, files, report = read_logs(tmp_path, page=1, size=50)
    assert total == 4002
    assert report["limited"] is False
    assert files == ["app.log", "app.log.1"]
    assert len(first) == 50
    assert first[0]["message"] == "line 4000"
    second, _, _, _ = read_logs(tmp_path, page=2, size=50)
    assert second[0]["message"] == "line 3950"
    last, _, _, _ = read_logs(tmp_path, page=81, size=50)
    assert [item["message"] for item in last] == ["line 0", "rotated line"]
    assert last[-1]["file"] == "app.log.1"
    matched, matched_total, _, _ = read_logs(tmp_path, query="rotated", page=1, size=50)
    assert matched_total == 1
    assert matched[0]["file"] == "app.log.1"


def test_log_reader_indexes_appended_lines(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    path = log_dir / "app.log"
    path.write_text("2026-11-28T18:00:00+0900 INFO [fixture] first\n", encoding="utf-8")
    first, total, _, _ = read_logs(tmp_path, page=1, size=10)
    assert total == 1 and first[0]["message"] == "first"
    with path.open("a", encoding="utf-8") as handle:
        handle.write("2026-11-28T18:00:01+0900 INFO [fixture] second\n")
    again, total, _, _ = read_logs(tmp_path, page=1, size=10)
    assert total == 2
    assert [item["message"] for item in again] == ["second", "first"]


def test_log_reader_merges_tray_and_session_records(tmp_path):
    import sqlite3

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "app.log").write_text(
        "2026-11-28T18:00:00+0900 INFO [fixture] app line\n",
        encoding="utf-8",
    )
    (log_dir / "tray.log").write_text(
        "2026-11-28T18:30:00+0900 [tray] stop failed code=1\n",
        encoding="utf-8",
    )
    data = tmp_path / "data"
    data.mkdir()
    database = data / "live-recorder.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE collection_gaps (id INTEGER, session_id TEXT, job_kind TEXT, gap_kind TEXT, "
            "reason TEXT, created_at TEXT, started_at TEXT, ended_at TEXT)",
        )
        connection.execute(
            "CREATE TABLE segments (id TEXT, session_id TEXT, speech_state TEXT, speech_error TEXT, "
            "speech_updated_at TEXT, srt_error TEXT, srt_updated_at TEXT)",
        )
        connection.execute(
            "INSERT INTO collection_gaps VALUES (1, 'sess-1', 'recording', 'confirmed', "
            "'empty_recording_attempt:startup_timeout:503 Server Error', '2026-11-28T19:00:00+09:00', NULL, NULL)",
        )
        connection.execute(
            "INSERT INTO collection_gaps VALUES (2, 'sess-1', 'comment', 'boundary_unknown', "
            "'tiktok_comment:boundary_unknown', '2026-11-28T18:45:00+09:00', NULL, NULL)",
        )
        connection.execute(
            "INSERT INTO segments VALUES ('seg-1', 'sess-1', 'failed', 'model load failed', "
            "'2026-11-28T19:10:00+09:00', NULL, NULL)",
        )
    records, total, files, _ = read_logs(tmp_path, page=1, size=10, data_dir=data)
    assert total == 5
    assert files == ["app.log", "tray.log"]
    assert [item["source"] for item in records] == ["speech", "session", "session", "tray", "fixture"]
    assert records[1]["level"] == "WARNING"
    assert records[2]["level"] == "INFO"
    assert "boundary_unknown" in records[2]["message"]
    assert records[3]["level"] == "WARNING"
    assert "503 Server Error" in records[1]["message"]
    assert "sess-1" in records[1]["message"]
    matched, matched_total, _, _ = read_logs(tmp_path, query="sess-1", data_dir=data)
    assert matched_total == 3
    assert {item["source"] for item in matched} == {"session", "speech"}
    tray_only, tray_total, _, _ = read_logs(tmp_path, origin="tray", data_dir=data)
    assert tray_total == 1 and tray_only[0]["source"] == "tray"
    app_only, app_total, _, _ = read_logs(tmp_path, origin="app", data_dir=data)
    assert app_total == 1 and app_only[0]["message"] == "app line"
    session_only, session_total, _, _ = read_logs(tmp_path, origin="session", data_dir=data)
    assert session_total == 2 and "503 Server Error" in session_only[0]["message"]


def test_streamlink_summary_keeps_distinct_lines_without_secrets():
    from live_recorder_windows.media import _summarize_stderr

    offline = _summarize_stderr(b"PluginError: room is offline")
    playable = _summarize_stderr(b"PluginError: no playable streams found")
    assert offline != playable
    assert "offline" in offline and "no playable streams" in playable
    assert _summarize_stderr(b"Unable to open URL") == "streamlink_open_failed"
    assert "unlabelled-secret" not in _summarize_stderr(b"Error: unlabelled-secret")
    leaked = _summarize_stderr(
        b"403 Client Error: Forbidden for url: https://cdn.example/live.flv?sign=secret123 token=abc",
    )
    assert "403 Client Error" in leaked
    assert "secret123" not in leaked and "https://" not in leaked and "token=abc" not in leaked


def test_int_settings_reject_truncated_floats():
    with pytest.raises(TypeError):
        coerce(1.5, "int", 1)


def test_obsolete_recording_cap_is_dropped_on_load():
    import copy
    import tomllib

    from live_recorder_windows.configuration import normalize_operating_config

    defaults = tomllib.loads(Path("config.toml").read_text(encoding="utf-8"))
    values = copy.deepcopy(defaults)
    values["storage"]["max_recording_gib"] = 20
    normalize_operating_config(values, defaults)
    validate(values, defaults)
    assert "max_recording_gib" not in values["storage"]


@pytest.mark.skipif(os.name != "nt", reason="Windows volume check")
def test_unmounted_archive_is_not_deleted(tmp_path: Path):
    letter = next((item for item in "ZYXWVUTSRQPONMLKJIHG" if not Path(f"{item}:\\").exists()), None)
    if letter is None:
        pytest.skip("未マウントのドライブレターがない")
    engine = open_database(tmp_path / "delete.sqlite3", 5000)
    control = tmp_path / "control"
    control.mkdir()
    sid = "a" * 32
    missing = Path(f"{letter}:\\missing\\clip.mp4")
    try:
        now = datetime.now(UTC).isoformat()
        with engine.begin() as connection:
            broadcast_id = int(connection.execute(broadcasts.insert().values(
                platform="fixture", external_id="gone", account="demo", title="live",
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id=sid, broadcast_id=broadcast_id, started_at=now, ended_at=now,
                recording_state="valid", comment_state="complete", mode="instant",
            ))
            connection.execute(segments.insert().values(
                id=sid, session_id=sid, state="valid", temporary_path=str(Path(f"{letter}:\\missing\\clip.recording.part")),
                path=str(missing), volume_id="1", file_id="1", duration_ms=1000,
                started_at=now, sync_method="first_write_observed", size_bytes=1,
                raw_retained=False, srt_state="none", speech_state="empty", ass_state="empty", segment_no=1,
            ))
        with pytest.raises(RuntimeError):
            delete_archive(engine, control, sid, active_session_ids=set())
        with engine.connect() as connection:
            assert connection.scalar(sessions.select().where(sessions.c.id == sid).with_only_columns(sessions.c.id)) == sid
    finally:
        engine.dispose()


def test_dashboard_groups_the_same_display_name(tmp_path: Path):
    from fastapi.testclient import TestClient

    from live_recorder_windows.runtime import Target, prepare_dedicated
    from live_recorder_windows.server import Service
    from live_recorder_windows.streamers import create_streamer

    root = tmp_path / "inst"
    prepare_dedicated(Path.cwd(), root, 18107)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    rec.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        alice = create_streamer(engine, platform="tiktok", identifier="@alice", display_name="同じ人")
        bob = create_streamer(engine, platform="twitcasting", identifier="bob", display_name="同じ人")
        carol = create_streamer(engine, platform="tiktok", identifier="@carol", display_name="別人")
        extra = [
            create_streamer(engine, platform="tiktok", identifier=f"@extra{index}", display_name=name)
            for index, name in enumerate(("三人", "四人", "五人", "六人"))
        ]
        now = datetime.now(UTC).isoformat()
        with engine.begin() as connection:
            ids = {}
            for person, external in ((alice, "a-live"), (bob, "b-live"), (carol, "c-live"), *((person, f"e{index}") for index, person in enumerate(extra))):
                ids[person["normalized_id"]] = int(connection.execute(broadcasts.insert().values(
                    platform=person["platform"], external_id=external, account=person["normalized_id"], title="",
                )).inserted_primary_key[0])
            sizes = {"alice": 2 * 1024**2, "bob": 1024**2, "carol": 512 * 1024}
            sizes.update({person["normalized_id"]: 256 * 1024 // 2**index for index, person in enumerate(extra)})
            for account, size in sizes.items():
                sid = account.ljust(32, "x")
                connection.execute(sessions.insert().values(
                    id=sid, broadcast_id=ids[account], started_at=now, ended_at=now,
                    recording_state="valid", comment_state="complete", mode="instant",
                ))
                connection.execute(segments.insert().values(
                    id=sid, session_id=sid, state="valid", segment_no=1,
                    temporary_path=str(rec / f"{account}.part"), path=str(rec / f"{account}.mp4"),
                    size_bytes=size,
                ))
        service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state)
        client = TestClient(service.app, base_url=f"http://127.0.0.1:{settings['server']['web_port']}")
        raw = client.get("/")
        system = client.get("/system")
        settings_page = client.get("/settings")
        assert raw.status_code == 200 and system.status_code == 200
        assert 'aria-labelledby="history-title"' in raw.text
        # 再設計B：容量の内訳はシステムだけに置く。ホームは保存容量パネルを持たない。
        assert 'class="cap-stack"' not in raw.text and 'id="capacity-title"' not in raw.text
        page = system
        assert page.text.count(">同じ人<") == 1
        assert page.text.count('class="cap-stack"') == 1
        assert 'aria-label="同じ人の保存容量"' not in page.text
        assert 'class="cap-seg cap-seg-0"' in page.text and 'class="cap-seg cap-seg-1"' in page.text
        assert page.text.count(">その他<") == 1 and "その他／総計" not in page.text and "六人" not in page.text
        same = page.text.split('class="cap-seg cap-seg-0"', 1)[0].rsplit('width="', 1)[-1].split('"', 1)[0]
        other_person = page.text.split('class="cap-seg cap-seg-1"', 1)[0].rsplit('width="', 1)[-1].split('"', 1)[0]
        stack = page.text.split('class="cap-stack"', 1)[1].split("</svg>", 1)[0]
        widths = [int(item) for item in re.findall(r'width="(\d+)"', stack)]
        assert int(same) > int(other_person)
        assert sum(widths) == 10000
        assert '<h3 class="cap-breakdown">配信者別の保存容量</h3>' in page.text
        assert 'href="/system#reconcile-title"' not in page.text
        assert '<h2 id="cap-title">保存容量</h2>' in page.text
        assert 'data-view-id="capacity-breakdown"' not in page.text
        assert "3.0 MiB" in page.text
        assert "alice ·" not in page.text and "bob ·" not in page.text
        assert ">対象 <" not in page.text and "未確認 0 件" not in page.text
        assert "別人" in page.text
        assert "管理容量" not in page.text and "上限なし" not in page.text
        assert "保存容量" in page.text and 'aria-label="保存容量と空きの割合"' in page.text
        assert "保存容量" in system.text and 'aria-label="保存容量と空きの割合"' in system.text
        assert '<h2 id="cap-title">保存容量</h2>' in system.text
        assert '<h3 class="cap-breakdown">配信者別の保存容量</h3>' in system.text
        assert system.text.count('class="cap-stack"') == 1
        assert system.text.count(">同じ人<") == 1 and "六人" not in system.text
        assert system.text.find('id="fail-title"') < system.text.find('id="resources-title"') < system.text.find('id="cap-title"') < system.text.find('id="reconcile-title"')
        assert 'id="reconcile-start"' in system.text and 'id="reconcile-cancel"' not in system.text
        assert "保存容量・ストレージ照合" not in system.text
        service.reconciler._latest = {
            "run_id": "running-view", "state": "running", "started_at": now, "finished_at": None,
            "checked": 0, "target_count": None, "ok": 0, "anomaly_total": 0, "unconfirmed": 0,
            "anomalies": [], "issue_counts": {}, "truncated": False,
        }
        running = client.get("/partials/system/storage").text  # 照合は保存先の部分更新
        assert 'id="reconcile-cancel"' in running and 'data-run-id="running-view"' in running
        assert 'id="reconcile-start"' not in running
        service.reconciler._latest.update(
            state="completed", checked=2, target_count=2, anomaly_total=1, unconfirmed=1,
            unconfirmed_counts={"changed": 1}, issue_counts={"content_mismatch": 1},
            anomalies=[{"issue": "content_mismatch", "file": "demo_speech.srt", "segment_id": "seg1"}],
        )
        for html in (client.get("/partials/system/storage").text, client.get("/system").text):
            assert "処理中・照合中に変更 1 件" in html
            assert "SRTの内容がDBと不一致" in html and "demo_speech.srt" in html
        assert "<dt>確定した録画</dt>" not in system.text
        assert "storage.max_recording_gib" not in settings_page.text
        assert "保存容量上限" not in settings_page.text
    finally:
        engine.dispose()
