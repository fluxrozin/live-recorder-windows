"""書込期間と確定媒体長の差。コメント時刻は補正しない。"""

from datetime import UTC, datetime, timedelta

from live_recorder_windows.media import format_write_delta, media_write_delta_ms


def test_write_span_longer_than_media_is_positive():
    start = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    delta = media_write_delta_ms(start.isoformat(), (start + timedelta(seconds=40)).isoformat(), 30_000)
    assert delta == 10_000
    assert format_write_delta(delta) == "媒体は書込期間より10.0秒短い"


def test_write_span_shorter_than_media_is_negative():
    start = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    delta = media_write_delta_ms(start.isoformat(), (start + timedelta(milliseconds=500)).isoformat(), 1_000)
    assert delta == -500
    assert format_write_delta(delta) == "媒体は書込期間より500ミリ秒長い"


def test_matching_span_and_missing_inputs():
    start = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    assert media_write_delta_ms(start.isoformat(), (start + timedelta(seconds=10)).isoformat(), 10_000) == 0
    assert media_write_delta_ms(start.isoformat(), start.isoformat(), 0) is None
    assert media_write_delta_ms(start.isoformat(), None, 1_000) is None
    assert format_write_delta(0) == "媒体と書込期間の長さは一致"
    assert format_write_delta(None) is None
