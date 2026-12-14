"""統合案の段階2・3の一部：秘密のDPAPI暗号化（U14）、後着タイトルと最終LIVE確認（U21第1段・U15b）、
24時間の警告件数（U15a）。"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from live_recorder_windows import secrets_env
from live_recorder_windows.capture import Broadcast, ensure_broadcast, note_live_observation
from live_recorder_windows.database import broadcasts, open_database
from live_recorder_windows.monitor import MonitorScheduler
from live_recorder_windows.secrets_env import PREFIX, Secrets

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")
NAME = "LIVE_RECORDER_SIGN_API_KEY"
OTHER = "LIVE_RECORDER_TWITCASTING_CLIENT_ID"


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch):
    for name in (NAME, OTHER):
        monkeypatch.delenv(name, raising=False)


@windows_only
def test_secrets_are_stored_encrypted_and_round_trip(tmp_path):
    store = Secrets(tmp_path)
    store.write(NAME, "abc-secret-123")
    text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "abc-secret-123" not in text and f'{NAME}="{PREFIX}' in text
    reloaded = Secrets(tmp_path)
    assert reloaded.get(NAME) == "abc-secret-123" and reloaded.state(NAME) == "stored"
    reloaded.write(NAME, None)
    assert NAME not in (tmp_path / ".env").read_text(encoding="utf-8")
    assert Secrets(tmp_path).state(NAME) == "unset"


@windows_only
def test_plaintext_from_older_versions_is_encrypted_on_load_and_unknown_lines_kept(tmp_path):
    env = tmp_path / ".env"
    env.write_text(f'# memo\n{NAME}="legacy-plain"\nOTHER_TOOL=keep-me\n', encoding="utf-8")
    store = Secrets(tmp_path)
    assert store.get(NAME) == "legacy-plain"
    text = env.read_text(encoding="utf-8")
    assert "legacy-plain" not in text and PREFIX in text
    assert "# memo" in text and "OTHER_TOOL=keep-me" in text
    assert Secrets(tmp_path).get(NAME) == "legacy-plain"


@windows_only
def test_value_sealed_for_another_name_or_user_is_unreadable_not_guessed(tmp_path):
    sealed = secrets_env.protect(OTHER, "moved-value")
    (tmp_path / ".env").write_text(f'{NAME}="{sealed}"\n{OTHER}="{PREFIX}not-base64!"\n', encoding="utf-8")
    store = Secrets(tmp_path)
    assert store.get(NAME) is None and store.state(NAME) == "unreadable"
    assert store.state(OTHER) == "unreadable"
    store.write(NAME, "fresh")  # 再入力で解消し、他の行は壊さない
    again = Secrets(tmp_path)
    assert again.get(NAME) == "fresh" and again.state(OTHER) == "unreadable"


@windows_only
def test_settings_and_system_pages_show_unreadable_secret_state(tmp_path):
    from fastapi.testclient import TestClient

    from live_recorder_windows.runtime import Target, prepare_dedicated
    from live_recorder_windows.server import Service

    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18123)
    (root / ".env").write_text(f'{NAME}="{PREFIX}not-base64!"\n', encoding="utf-8")
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
        client = TestClient(service.app, base_url="http://127.0.0.1:18123")
        assert "復号できません（別のWindowsユーザー・PCで保存された値です。再入力してください）" in client.get("/settings").text
        assert "復号できません（再入力が必要）" in client.get("/system").text
    finally:
        engine.dispose()


def test_environment_variable_still_wins(tmp_path, monkeypatch):
    monkeypatch.setenv(NAME, "from-env")
    store = Secrets(tmp_path)
    assert store.get(NAME) == "from-env" and store.state(NAME) == "environment"
    with pytest.raises(secrets_env.SecretEnvironmentLocked):
        store.write(NAME, "x")


def _engine(tmp_path: Path):
    return open_database(tmp_path / "db.sqlite3", 5000)


def test_empty_title_is_backfilled_once_and_last_live_is_recorded(tmp_path):
    engine = _engine(tmp_path)
    try:
        with engine.begin() as connection:
            row = ensure_broadcast(connection, Broadcast("twitcasting", "caster", "101", ""))
            bid = row.id
        with engine.begin() as connection:
            ensure_broadcast(connection, Broadcast("twitcasting", "caster", "101", "  "))  # 空白は無題のまま
            assert connection.scalar(sa.select(broadcasts.c.title).where(broadcasts.c.id == bid)) == ""
            ensure_broadcast(connection, Broadcast("twitcasting", "caster", "101", "後から分かった題名"))
            note_live_observation(connection, bid, "途中で変えた題名", "2026-12-05T01:00:00+00:00")
        with engine.connect() as connection:
            title, seen = connection.execute(
                sa.select(broadcasts.c.title, broadcasts.c.last_seen_live_at).where(broadcasts.c.id == bid)
            ).one()
        assert title == "後から分かった題名"  # 原文は最初の非空値を保ち、途中の変更で上書きしない
        assert seen == "2026-12-05T01:00:00+00:00"
    finally:
        engine.dispose()


@pytest.mark.parametrize(("platform", "initial", "expected"), [
    ("twitcasting", "Radio #101", "朝/雑談"),
    ("twitcasting", "Live #101", "朝/雑談"),
    ("twitcasting", "Radio #1010", "Radio #1010"),
    ("twitcasting", "Live #101 特別編", "Live #101 特別編"),
    ("tiktok", "Radio #101", "Radio #101"),
])
def test_capture_replaces_only_own_twitcasting_placeholder(tmp_path, platform, initial, expected):
    engine = _engine(tmp_path)
    try:
        with engine.begin() as connection:
            bid = ensure_broadcast(connection, Broadcast(platform, "caster", "101", initial)).id
            ensure_broadcast(connection, Broadcast(platform, "caster", "101", "朝/雑談"))
            note_live_observation(connection, bid, "途中で変更", None)
            assert connection.scalar(sa.select(broadcasts.c.title).where(broadcasts.c.id == bid)) == expected
    finally:
        engine.dispose()


def test_monitor_keeps_first_real_title_even_before_next_live_timestamp(tmp_path):
    engine = _engine(tmp_path)
    try:
        radio = Broadcast("twitcasting", "caster", "101", "Radio #101")
        with engine.begin() as connection:
            bid = ensure_broadcast(connection, radio).id
            note_live_observation(connection, bid, "Live #101", None)
            assert connection.scalar(sa.select(broadcasts.c.title)) == radio.title
        scheduler = SimpleNamespace(engine=engine, _live_noted={}, LIVE_NOTE_INTERVAL=MonitorScheduler.LIVE_NOTE_INTERVAL)
        MonitorScheduler._note_live(scheduler, bid, radio, 100.0)
        with engine.begin() as connection:
            connection.execute(broadcasts.update().values(last_seen_live_at="marker"))
        for when, title in [(105, ""), (110, "朝/雑談"), (115, "変更"), (120, "Radio #101")]:
            MonitorScheduler._note_live(scheduler, bid, Broadcast("twitcasting", "caster", "101", title), when)
        with engine.connect() as connection:
            assert connection.execute(sa.select(broadcasts.c.title, broadcasts.c.last_seen_live_at)).one() == (
                "朝/雑談", "marker",
            )
    finally:
        engine.dispose()


def test_monitor_notes_live_at_most_once_per_interval(tmp_path):
    engine = _engine(tmp_path)
    try:
        with engine.begin() as connection:
            bid = ensure_broadcast(connection, Broadcast("tiktok", "caster", "555", "", room_id="666")).id
        scheduler = SimpleNamespace(engine=engine, _live_noted={}, LIVE_NOTE_INTERVAL=MonitorScheduler.LIVE_NOTE_INTERVAL)
        note = MonitorScheduler._note_live
        note(scheduler, bid, SimpleNamespace(title="題名A"), 100.0)
        with engine.connect() as connection:
            first = connection.scalar(sa.select(broadcasts.c.last_seen_live_at).where(broadcasts.c.id == bid))
        with engine.begin() as connection:
            connection.execute(broadcasts.update().where(broadcasts.c.id == bid).values(last_seen_live_at="marker"))
        note(scheduler, bid, SimpleNamespace(title="題名B"), 130.0)  # 60秒未満は書かない
        with engine.connect() as connection:
            assert connection.scalar(sa.select(broadcasts.c.last_seen_live_at).where(broadcasts.c.id == bid)) == "marker"
        note(scheduler, bid, SimpleNamespace(title="題名B"), 161.0)
        with engine.connect() as connection:
            title, seen = connection.execute(
                sa.select(broadcasts.c.title, broadcasts.c.last_seen_live_at).where(broadcasts.c.id == bid)
            ).one()
        assert first and seen not in (None, "marker") and title == "題名A"
        note(scheduler, None, None, 999.0)  # 配信未確定は何もしない
    finally:
        engine.dispose()


def test_recent_alert_counts_read_warning_and_error_totals(tmp_path):
    from live_recorder_windows.web import Web

    calls = []

    def fake_read_logs(state_dir, *, level, date_from_utc, page, size, data_dir):
        calls.append((level, date_from_utc))
        return [], {"WARNING": 7, "ERROR": 2, "CRITICAL": 1}[level], [], {}

    web = SimpleNamespace(service=SimpleNamespace(state_dir=tmp_path, data_dir=tmp_path), zone=lambda: UTC)
    import live_recorder_windows.web as web_mod

    original = web_mod.read_logs
    web_mod.read_logs = fake_read_logs
    try:
        result = Web._recent_alerts(web, datetime(2026, 12, 5, 12, 0, tzinfo=UTC))
    finally:
        web_mod.read_logs = original
    assert result == {"warnings": 7, "errors": 3, "since_local": "2026/12/04 12:00"}
    assert {level for level, _ in calls} == {"WARNING", "ERROR", "CRITICAL"}
    assert all(since == "2026-12-04T12:00:00+00:00" for _, since in calls)

    def broken(*_args, **_kwargs):
        raise OSError("log folder unavailable")

    web_mod.read_logs = broken
    try:
        assert Web._recent_alerts(web, datetime(2026, 12, 5, tzinfo=UTC))["warnings"] is None
    finally:
        web_mod.read_logs = original
