"""トレイのWindows通知（要求§18.3、2026-12-07）：通知の生成・重複抑止・種類のON/OFF・health・設定。"""

from __future__ import annotations

from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace

import tomlkit
from fastapi.testclient import TestClient

from live_recorder_windows import settings_meta as meta
from live_recorder_windows.configuration import normalize_operating_config, read_toml, validate
from live_recorder_windows.database import open_database
from live_recorder_windows.notices import KINDS, MAX_ITEMS, Notices
from live_recorder_windows.recorder import Active, Recorder
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service

REPO = Path(__file__).resolve().parents[1]
HOST = "http://127.0.0.1:18097"


def _settings(**flags):
    return {"notifications": {kind: flags.get(kind, True) for kind in KINDS}}


def test_notice_is_added_once_per_key_and_off_kinds_are_dropped():
    settings = _settings(comment_failed=False)
    notices = Notices(settings)
    assert notices.add("recording_started", "録画を開始しました", "A", key="s1")
    assert not notices.add("recording_started", "録画を開始しました", "A", key="s1")
    assert not notices.add("comment_failed", "コメント", "B", key="c1")
    snap = notices.snapshot()
    assert snap["seq"] == 1 and [item["kind"] for item in snap["items"]] == ["recording_started"]
    # OFFの間に起きた出来事は、あとでONにしても通知しない
    settings["notifications"]["comment_failed"] = True
    assert not notices.add("comment_failed", "コメント", "B", key="c1")
    assert notices.add("comment_failed", "コメント", "B", key="c2")


def test_notice_keeps_only_recent_items_and_forget_allows_reoccurrence():
    notices = Notices(_settings())
    for index in range(MAX_ITEMS + 5):
        notices.add("recording_failed", "録画できませんでした", str(index))
    snap = notices.snapshot()
    assert snap["seq"] == MAX_ITEMS + 5 and len(snap["items"]) == MAX_ITEMS
    assert notices.add("low_disk_space", "不足", "x", key="disk")
    assert not notices.add("low_disk_space", "不足", "x", key="disk")
    notices.forget("disk")
    assert notices.add("low_disk_space", "不足", "x", key="disk")


def test_old_operating_config_gets_notification_defaults_without_changing_values():
    _, defaults = read_toml(REPO / "config.toml")
    document = tomlkit.parse((REPO / "config.toml").read_text(encoding="utf-8"))
    del document["notifications"]
    normalize_operating_config(document, defaults)
    validate(document.unwrap(), defaults)
    assert document.unwrap()["notifications"] == defaults["notifications"]
    partial = tomlkit.parse((REPO / "config.toml").read_text(encoding="utf-8"))
    partial["notifications"]["recording_started"] = False
    del partial["notifications"]["low_disk_space"]
    normalize_operating_config(partial, defaults)
    assert partial.unwrap()["notifications"]["recording_started"] is False
    assert partial.unwrap()["notifications"]["low_disk_space"] is True


def test_settings_meta_lists_seventeen_main_keys_with_a_notification_category():
    assert len(meta.FIELDS) == 20
    assert meta.KEYS["subtitles.speech.auto_overlap_check"][4] == "bool"
    assert meta.KEYS["setup.auto_prepare_policy"][4] == "select"
    assert meta.KEYS["setup.pause_during_recording"][4] == "bool"
    category = meta.CATEGORIES.index("通知")
    keys = [field[0] for field in meta.FIELDS if field[3] == category]
    assert keys == [f"notifications.{kind}" for kind in KINDS]
    assert all(meta.KEYS[key][4] == "bool" and meta.KEYS[key][7] for key in keys)


Row = namedtuple("Row", "end_reason comment_state comment_failed comment_saved comment_end_reason")


def _recorder():
    recorder = Recorder.__new__(Recorder)
    recorder.engine = None  # 表示名を読めないときは配信者IDで示す
    recorder.notices = Notices(_settings())
    recorder._started_noticed = set()
    return recorder


def test_recording_started_is_noticed_once_when_media_is_written():
    recorder = _recorder()
    row = {"id": "s1", "platform": "tiktok", "account": "acct", "recording": False, "title": "t"}
    recorder._notice_recording_started([row])
    assert recorder.notices.snapshot()["seq"] == 0
    row["recording"] = True
    recorder._notice_recording_started([row])
    recorder._notice_recording_started([row])
    items = recorder.notices.snapshot()["items"]
    assert len(items) == 1 and items[0]["body"] == "acct（TikTok）：t"


def test_end_failures_are_noticed_but_user_and_setting_stops_are_not():
    recorder = _recorder()
    item = Active("s1", "twitcasting", "acct", "auto", None, None)
    recorder._notice_end(item, Row("failed", "failed", 0, 0, "接続できません"), True, "書込済み映像データがありません")
    kinds = [entry["kind"] for entry in recorder.notices.snapshot()["items"]]
    assert kinds == ["recording_failed", "comment_failed"]
    other = Active("s2", "twitcasting", "acct", "auto", None, None)
    recorder._notice_end(other, Row("manual_stop", "failed", 1, 0, None), True, "x")
    assert recorder.notices.snapshot()["seq"] == 2


def _client(tmp_path):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(REPO, root, 18097)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
    client = TestClient(service.app, base_url=HOST)
    return service, engine, client, {"X-CSRF-Token": service.csrf, "Origin": HOST}


def test_health_carries_notices_and_saved_switch_applies_immediately(tmp_path, monkeypatch):
    service, engine, client, headers = _client(tmp_path)
    try:
        assert client.get("/api/v1/health").json()["notices"] == {"seq": 0, "items": []}
        monkeypatch.setattr("live_recorder_windows.server.shutil.disk_usage", lambda _path: SimpleNamespace(free=0))
        service._check_low_disk()
        service._check_low_disk()  # 回復するまで再通知しない
        notices = client.get("/api/v1/health").json()["notices"]
        assert notices["seq"] == 1 and notices["items"][0]["kind"] == "low_disk_space"

        revision = client.get("/api/v1/settings").json()["revision"]
        saved = client.put("/api/v1/settings", headers=headers, json={
            "revision": revision, "values": {"notifications.recording_failed": False},
        })
        assert saved.status_code == 200
        assert service.notices.add("recording_failed", "録画できませんでした", "x") is False
        assert service.notices.add("comment_failed", "コメント", "x") is True
    finally:
        engine.dispose()
