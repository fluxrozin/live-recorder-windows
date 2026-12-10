"""配信者パネルの「録画の時間帯」の数え方（曜日×時刻、同じ日・同じ時間帯の重なりは1回）。"""

from datetime import datetime
from zoneinfo import ZoneInfo

from live_recorder_windows.recorder import heatmap_counts

TOKYO = ZoneInfo("Asia/Tokyo")
SUN, MON, FRI, SAT = 0, 1, 5, 6


def cells(*spans, zone=TOKYO):
    """日本時間で書いた(開始, 終了)を数え、0でないマスだけを返す。"""
    result = heatmap_counts(
        [(datetime.fromisoformat(a + "+09:00"), datetime.fromisoformat(b + "+09:00")) for a, b in spans], zone,
    )
    assert result["max"] == max(map(max, result["counts"]))
    return {(day, hour): n for day, row in enumerate(result["counts"]) for hour, n in enumerate(row) if n}


def test_empty():
    result = heatmap_counts([], TOKYO)
    assert result["max"] == 0 and len(result["counts"]) == 7 and {len(row) for row in result["counts"]} == {24}


def test_splits_by_hour_and_across_midnight():
    # 2026-12-05 は土曜
    assert cells(("2026-12-05T22:30:00", "2026-12-06T01:10:00")) == {
        (SAT, 22): 1, (SAT, 23): 1, (SUN, 0): 1, (SUN, 1): 1,
    }


def test_needs_one_minute_in_the_hour():
    assert cells(("2026-12-05T20:59:30", "2026-12-05T22:00:59")) == {(SAT, 21): 1}
    assert cells(("2026-12-05T20:59:00", "2026-12-05T21:01:00")) == {(SAT, 20): 1, (SAT, 21): 1}


def test_overlap_in_same_day_and_hour_counts_once():
    assert cells(
        ("2026-12-05T21:00:00", "2026-12-05T21:20:00"),  # 再接続で分かれた録画
        ("2026-12-05T21:25:00", "2026-12-05T21:50:00"),
        ("2026-12-05T21:05:00", "2026-12-05T21:40:00"),  # 別アカウントの同時配信
    ) == {(SAT, 21): 1}


def test_other_hours_and_other_weeks_count_separately():
    assert cells(
        ("2026-12-05T10:00:00", "2026-12-05T10:30:00"),
        ("2026-12-05T21:00:00", "2026-12-05T21:30:00"),
        ("2026-12-12T21:00:00", "2026-12-12T21:30:00"),
    ) == {(SAT, 10): 1, (SAT, 21): 2}


def test_uses_zone_for_weekday_and_hour():
    # 保存値はUTC。金曜15:30Zは日本の土曜0:30
    span = (datetime.fromisoformat("2026-12-04T15:30:00+00:00"), datetime.fromisoformat("2026-12-04T15:40:00+00:00"))
    assert heatmap_counts([span], TOKYO)["counts"][SAT][0] == 1
    assert heatmap_counts([span], ZoneInfo("UTC"))["counts"][FRI][15] == 1
    # 30分ずれのタイムゾーンでも、現地の正時で区切る（UTC 15:30 = コルカタ 21:00）
    assert heatmap_counts([span], ZoneInfo("Asia/Kolkata"))["counts"][FRI][21] == 1


def test_daylight_saving_gap():
    # 米東部は2026-03-08(日)の2時台が無い
    span = (datetime.fromisoformat("2026-03-08T06:30:00+00:00"), datetime.fromisoformat("2026-03-08T07:30:00+00:00"))
    row = heatmap_counts([span], ZoneInfo("America/New_York"))["counts"][SUN]
    assert [hour for hour, n in enumerate(row) if n] == [1, 3]
