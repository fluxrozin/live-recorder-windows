"""ログの日付フィルタを、表示タイムゾーンの分・秒まで絞れることを検証する。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from live_recorder_windows.database import broadcasts, open_database, sessions
from live_recorder_windows.logs import read_logs
from live_recorder_windows.recorder import Rejected
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service
from live_recorder_windows.web import Web, _checked_log_when, log_when_input


class _Zone:
    def __init__(self, name: str):
        self._zone = ZoneInfo(name)

    def zone(self):
        return self._zone


def _bounds(start: str, end: str, zone: str = "Asia/Tokyo") -> tuple[str | None, str | None]:
    return Web._log_range_utc(_Zone(zone), start, end)


def test_log_when_accepts_date_minute_and_second_in_display_zone():
    start, end = _bounds("2026-11-02", "2026-11-02")
    assert start == "2026-11-01T15:00:00+00:00"
    assert end == "2026-11-02T15:00:00+00:00"

    start, end = _bounds("2026-11-02T10:00", "2026-11-02T10:00")
    assert start == "2026-11-02T01:00:00+00:00"
    assert end == "2026-11-02T01:01:00+00:00"

    start, end = _bounds("2026-11-02T10:00:45", "2026-11-02T10:00:45")
    assert start == "2026-11-02T01:00:45+00:00"
    assert end == "2026-11-02T01:00:46+00:00"

    start, end = _bounds("2026-11-02T10:00:30", "2026-11-02T10:00")
    assert start == "2026-11-02T01:00:30+00:00"
    assert end == "2026-11-02T01:01:00+00:00"


def test_log_when_uses_first_valid_instant_across_dst():
    gap_start, gap_end = _bounds("2026-03-08T02:30:00", "2026-03-08T02:30:00", "America/New_York")
    assert gap_start == "2026-03-08T07:00:00+00:00"
    assert gap_end == "2026-03-08T07:00:01+00:00"

    folded, _ = _bounds("2026-11-01T01:30:00", "", "America/New_York")
    assert folded == "2026-11-01T05:30:00+00:00"


def test_log_when_rejects_invalid_or_reversed_range():
    with pytest.raises(Rejected) as reversed_range:
        _bounds("2026-11-02T10:00:46", "2026-11-02T10:00:45")
    assert reversed_range.value.status == 422

    for value in ("2026-02-31", "2026-11-02T25:00", "2026-11-02T10:00:00Z", "2026/11/02 25:00"):
        with pytest.raises(Rejected) as rejected:
            _checked_log_when(value)
        assert rejected.value.status == 422


def test_log_when_input_uses_slash_format_and_the_same_range():
    assert log_when_input("", end=False) == ""
    assert log_when_input("2026-11-02", end=False) == "2026/11/02 00:00:00"
    assert log_when_input("2026/11/02", end=True) == "2026/11/02 23:59:59"
    assert log_when_input("2026-11-02T10:00", end=False) == "2026/11/02 10:00:00"
    assert log_when_input("2026/11/02 10:00", end=True) == "2026/11/02 10:00:59"
    assert log_when_input("2026-11-02T10:00:45", end=True) == "2026/11/02 10:00:45"
    assert _bounds("2026/11/02 10:00:45", "2026/11/02 10:00:45") == _bounds(
        "2026-11-02T10:00:45", "2026-11-02T10:00:45",
    )
    assert _bounds(log_when_input("2026-11-02", end=False), log_when_input("2026-11-02", end=True)) == _bounds(
        "2026-11-02", "2026-11-02",
    )
    assert _bounds("", log_when_input("2026-11-02T10:00", end=True)) == _bounds("", "2026-11-02T10:00")


def test_read_logs_filters_to_the_specified_second(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "app.log").write_text(
        "\n".join([
            "2026-11-01T23:30:00+0900 INFO [fixture] previous-day",
            "2026-11-02T00:30:00+0900 INFO [fixture] day-start",
            "2026-11-02T10:00:44+0900 INFO [fixture] before-second",
            "2026-11-02T10:00:45+0900 INFO [fixture] at-second",
            "2026-11-02T10:00:45.900+0900 INFO [fixture] within-second",
            "2026-11-02T10:00:46+0900 INFO [fixture] after-second",
            "2026-11-02T10:01:00+0900 INFO [fixture] next-minute",
        ]) + "\n",
        encoding="utf-8",
    )
    start, end = _bounds("2026-11-02T10:00:45", "2026-11-02T10:00:45")
    records, total, _, _ = read_logs(tmp_path, date_from_utc=start, date_to_utc=end)
    assert total == 2
    assert {item["message"] for item in records} == {"at-second", "within-second"}

    minute_start, minute_end = _bounds("2026-11-02T10:00", "2026-11-02T10:00")
    _, minute_total, _, _ = read_logs(tmp_path, date_from_utc=minute_start, date_to_utc=minute_end)
    assert minute_total == 4

    day_start, day_end = _bounds("2026-11-02", "2026-11-02")
    day_records, day_total, _, _ = read_logs(tmp_path, date_from_utc=day_start, date_to_utc=day_end)
    assert day_total == 6
    assert "previous-day" not in {item["message"] for item in day_records}


def test_logs_page_filters_by_local_time(tmp_path):
    root = tmp_path.resolve() / "log-time"
    prepare_dedicated(Path.cwd(), root, 18241)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    try:
        service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
        log_dir = state / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "app.log").open("a", encoding="utf-8") as stream:
            stream.write("2026-11-02T10:00:44+0900 INFO [fixture] before-second\n")
            stream.write("2026-11-02T10:00:45+0900 INFO [fixture] at-second\n")
            stream.write("2026-11-02T10:00:46+0900 INFO [fixture] after-second\n")
            stream.write(f"2026-11-02T10:00:47+0900 WARNING [fixture] own-session session={'a' * 32}\n")
            stream.write(f"2026-11-02T10:00:48+0900 WARNING [fixture] other-session session={'b' * 32}\n")
        now = datetime.now(UTC).isoformat()
        sid = "a" * 32
        with engine.begin() as conn:
            bid = int(conn.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="777", account="bob", title="tc",
            )).inserted_primary_key[0])
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=now,
                recording_state="active", comment_state="active", mode="auto",
            ))
        client = TestClient(service.app, base_url="http://127.0.0.1:18241")
        page = client.get("/system/logs", params={"date_from": "2026-11-02T10:00:45", "date_to": "2026-11-02T10:00:45"})
        assert page.status_code == 200
        # 重要度の切替：DEBUG は「デバッグ」と書く（「詳細」は行の展開や詳細設定と紛れるため使わない）
        assert ">デバッグ</a>" in page.text and ">詳細</a>" not in page.text
        assert 'type="datetime-local"' not in page.text
        assert page.text.count('data-dt-field') == 2
        assert page.text.count('href="#i-calendar"') == 2
        assert ">カレンダー</button>" not in page.text
        assert 'value="2026/11/02 10:00:45"' in page.text
        assert "at-second" in page.text
        assert "before-second" not in page.text
        assert "after-second" not in page.text

        day = client.get("/system/logs", params={"date_from": "2026-11-02", "date_to": "2026-11-02"})
        assert day.status_code == 200
        assert 'value="2026/11/02 00:00:00"' in day.text
        assert 'value="2026/11/02 23:59:59"' in day.text
        assert "at-second" in day.text

        assert client.get("/system/logs", params={"date_from": "2026-11-02T10:00:46", "date_to": "2026-11-02T10:00:45"}).status_code == 422
        assert client.get("/system/logs", params={"date_from": "2026-02-31"}).status_code == 422
        # 録画詳細のログタブ：同じ部品で、その録画のセッションIDを含む行だけを示す（語句の検索欄は出さない）。
        own = client.get(f"/recordings/{sid}/logs")
        assert own.status_code == 200 and 'aria-current="page">ログ</a>' in own.text
        assert "own-session" in own.text and "other-session" not in own.text and "at-second" not in own.text
        assert 'id="lg-q"' not in own.text and f'data-src="/partials/logs?session={sid}' in own.text
        assert "own-session" in client.get(f"/recordings/{sid}/logs", params={"level": "WARNING"}).text
        assert "own-session" not in client.get(f"/recordings/{sid}/logs", params={"level": "ERROR"}).text
        partial = client.get("/partials/logs", params={"session": sid}).text
        assert "own-session" in partial and "other-session" not in partial
        assert client.get("/partials/logs", params={"session": "not-a-session"}).status_code == 422
        assert client.get(f"/recordings/{'c' * 32}/logs").status_code == 404
        assert "other-session" in client.get("/system/logs").text  # システムのログは全件
        recordings = client.get("/recordings", params={"date_from": "2026/11/02", "date_to": "2026-11-02"})
        assert recordings.status_code == 200
        assert recordings.text.count('data-dt-field="date"') == 2
        assert recordings.text.count('value="2026/11/02"') == 2
        assert 'type="date"' not in recordings.text
        assert client.get("/recordings", params={"date_from": "2026-11-02T10:00:45"}).status_code == 422
        search = client.get("/search", params={"date_from": "2026/11/02", "date_to": "2026-11-02"})
        assert search.status_code == 200
        assert search.text.count('data-dt-field="date"') == 2
        assert search.text.count('value="2026/11/02"') == 2
        assert 'type="date"' not in search.text
        original = client.get(f"/recordings/{sid}/timeline", params={"seg": "all", "date_from": "2026/11/02"})
        assert original.status_code == 200
        assert 'aria-label="コメントの絞り込み"' in original.text  # 区間の無い録画は全体のコメントだけを示す
        assert 'class="seg seg-parts"' not in original.text
        assert original.text.count('data-dt-field="date"') == 2
        assert 'value="2026/11/02"' in original.text
        assert 'type="date"' not in original.text
    finally:
        engine.dispose()
