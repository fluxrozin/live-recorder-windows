"""取得の健全性記録（U06）・音声認識の処理内訳（U09）・認識条件比較ツール（U09）。"""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_recorder_windows import health
from live_recorder_windows.database import app_state, broadcasts, collection_gaps, open_database, sessions
from live_recorder_windows.monitor import MonitorScheduler, ProbeResult
from live_recorder_windows.recorder import Events, Recorder
from live_recorder_windows.subtitles import speech_timing_summary

REPO = Path(__file__).resolve().parents[1]


def _engine(tmp_path: Path):
    return open_database(tmp_path / "db.sqlite3", 5000)


def _row(engine, platform: str, kind: str) -> dict:
    return next(r for r in health.snapshot(engine) if r["platform"] == platform and r["kind"] == kind)


def test_health_record_counts_streaks_and_throttles_success_writes(tmp_path):
    engine = _engine(tmp_path)
    try:
        now = datetime(2026, 12, 5, tzinfo=UTC)
        assert _row(engine, "tiktok", "recording")["recorded"] is False
        for n in range(3):
            health.record(engine, "tiktok", "recording", False, f"reason {n}", now=now + timedelta(minutes=n))
        row = _row(engine, "tiktok", "recording")
        assert row["streak"] == 3 and row["failures"] == 3 and row["degraded"] is True
        assert row["last_reason"] == "reason 2"
        assert [r["kind"] for r in health.degraded(engine)] == ["recording"]

        health.record(engine, "tiktok", "recording", True, now=now + timedelta(minutes=5))
        row = _row(engine, "tiktok", "recording")
        assert row["streak"] == 0 and row["degraded"] is False and row["failures"] == 3
        first_success = row["last_success_at"]
        # 成功が続く間は5分より頻繁に書き込まない（監視は毎分数回あるため）
        health.record(engine, "tiktok", "recording", True, now=now + timedelta(minutes=6))
        assert _row(engine, "tiktok", "recording")["last_success_at"] == first_success
        health.record(engine, "tiktok", "recording", True, now=now + timedelta(minutes=11))
        assert _row(engine, "tiktok", "recording")["last_success_at"] != first_success

        health.record(engine, "fixture", "recording", False, "ignored")  # 対象外のサービスは記録しない
        assert {r["platform"] for r in health.snapshot(engine)} == {"tiktok", "twitcasting"}
    finally:
        engine.dispose()


@pytest.mark.parametrize("raw", ["{", "[]", '{"last_success_at":"invalid"}'])
def test_health_replaces_unreadable_saved_state_on_next_success(tmp_path, raw):
    engine = _engine(tmp_path)
    try:
        with engine.begin() as connection:
            connection.execute(app_state.insert().values(key="health:tiktok:signing", value=raw))
        now = datetime(2026, 12, 5, tzinfo=UTC)
        health.record(engine, "tiktok", "signing", True, now=now)
        row = _row(engine, "tiktok", "signing")
        assert row["last_success_at"] == now.isoformat()
        assert row["recorded"] and not row["degraded"]
        assert row["failures"] == row["streak"] == 0
    finally:
        engine.dispose()


def test_monitor_health_ignores_streamer_specific_and_restricted_results(tmp_path):
    engine = _engine(tmp_path)
    try:
        scheduler = SimpleNamespace(engine=engine)
        record = MonitorScheduler._record_health
        record(scheduler, "tiktok", ProbeResult("ERROR", reason="http_503"), True)
        record(scheduler, "tiktok", ProbeResult("UNKNOWN", reason="user_not_found", backoff=True), True)
        record(scheduler, "tiktok", ProbeResult("RESTRICTED", reason="restricted"), True)
        record(scheduler, "tiktok", ProbeResult("UNKNOWN", reason="status_1_ambiguous", backoff=False), False)
        row = _row(engine, "tiktok", "monitor")
        assert row["streak"] == 1 and row["last_reason"] == "http_503"
        record(scheduler, "tiktok", ProbeResult("OFFLINE"), False)
        assert _row(engine, "tiktok", "monitor")["streak"] == 0
    finally:
        engine.dispose()


def _session(engine, sid: str, **values) -> None:
    started = datetime(2026, 12, 5, tzinfo=UTC).isoformat()
    with engine.begin() as connection:
        bid = connection.execute(broadcasts.insert().values(
            platform="tiktok", external_id=f"x-{sid}", account="caster", title="",
        )).inserted_primary_key[0]
        connection.execute(sessions.insert().values(
            id=sid, broadcast_id=bid, started_at=started, ended_at=started,
            recording_state=values.pop("recording_state", "held"), comment_state=values.pop("comment_state", "complete"),
            **values,
        ))


def test_recorder_health_counts_only_attempted_failures(tmp_path):
    engine = _engine(tmp_path)
    try:
        recorder = SimpleNamespace(engine=engine, _HEALTH_NEUTRAL_END=Recorder._HEALTH_NEUTRAL_END)
        record = Recorder._record_health
        item = lambda sid: SimpleNamespace(id=sid, platform="tiktok")  # noqa: E731

        # 取得を試す前に配信が終わっただけ（動画なし・欠損記録なし）は失敗に数えない
        _session(engine, "a" * 32, end_reason="broadcast_ended")
        record(recorder, item("a" * 32), None)
        assert _row(engine, "tiktok", "recording")["recorded"] is False

        # 手動停止は動画が無くても数えない
        _session(engine, "b" * 32, end_reason="manual_stop")
        record(recorder, item("b" * 32), None)
        assert _row(engine, "tiktok", "recording")["recorded"] is False

        # 取得を試して失敗した記録があれば、配信終了で閉じても失敗に数える
        _session(engine, "c" * 32, end_reason="broadcast_ended")
        with engine.begin() as connection:
            connection.execute(collection_gaps.insert().values(
                session_id="c" * 32, job_kind="recording", gap_kind="confirmed",
                reason="empty_recording_attempt", created_at=datetime.now(UTC).isoformat(),
            ))
        record(recorder, item("c" * 32), None)
        row = _row(engine, "tiktok", "recording")
        assert row["streak"] == 1 and row["last_reason"] == "empty_recording_attempt"

        # 例外終了も数え、確定動画があれば成功で連続失敗を戻す
        _session(engine, "d" * 32, end_reason="failed")
        record(recorder, item("d" * 32), "No playable streams found")
        assert _row(engine, "tiktok", "recording")["streak"] == 2
        _session(engine, "e" * 32, recording_state="valid", end_reason="broadcast_ended", comment_state="failed",
                 comment_end_reason="sign_rejected")
        record(recorder, item("e" * 32), None)
        assert _row(engine, "tiktok", "recording")["streak"] == 0
        assert _row(engine, "tiktok", "comment")["last_reason"] == "sign_rejected"
    finally:
        engine.dispose()


def test_recording_history_applies_local_date_and_exclusive_utc_bounds(tmp_path):
    engine = _engine(tmp_path)
    try:
        _session(engine, "kept", mode="instant")
        _session(engine, "other-mode", mode="auto")
        _session(engine, "other-state", mode="instant", recording_state="valid")
        recorder = Recorder(None, None, engine, tmp_path, None, Events())
        filters = {"platform": "tiktok", "mode": "instant", "account": "caster", "state": "held"}
        rows, total = recorder.history(1, 10, **filters, date_from="2026-12-05", date_to="2026-12-05")
        assert total == 1 and [row["id"] for row in rows] == ["kept"]
        rows, total = recorder.history(
            1, 10, **filters, date_from_utc="2026-12-04T00:00:00+00:00", date_to_utc="2026-12-05T00:00:00+00:00",
        )
        assert rows == [] and total == 0
    finally:
        engine.dispose()


def test_speech_timing_summary_separates_startup_from_inference():
    payload = {
        "timings_ms": {"cuda_setup": 300, "import": 1500, "model_load": 3400, "audio_read": 20, "transcribe": 9000,
                       "word_timestamps": 7000, "refine": 5},
        "audio_ms": 60_000,
    }
    summary = speech_timing_summary(payload, extract_ms=900, child_ms=22_225)
    # 推論子内の計21225msの外側（Python起動など）1000msも起動費用に含める
    assert summary["startup_ms"] == 1800 + 3400 + 1000
    assert summary["inference_ms"] == 16_000
    assert summary["startup_share"] == round(6200 / 22_225, 3)
    assert summary["realtime_factor"] == round(16_000 / 60_000, 3)
    legacy = speech_timing_summary({"cues": []}, extract_ms=0, child_ms=0)  # 旧形式の応答でも落ちない
    assert legacy["startup_share"] is None and legacy["realtime_factor"] is None


def _speech_eval():
    spec = importlib.util.spec_from_file_location("speech_eval", REPO / "scripts" / "speech_eval.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _srt(path: Path, cues: list[tuple[int, int, str]]) -> Path:
    def tc(ms: int) -> str:
        h, rest = divmod(ms, 3_600_000)
        m, rest = divmod(rest, 60_000)
        s, ms_ = divmod(rest, 1000)
        return f"{h:02}:{m:02}:{s:02},{ms_:03}"

    path.write_text("\n\n".join(f"{i}\n{tc(a)} --> {tc(b)}\n{t}" for i, (a, b, t) in enumerate(cues, 1)) + "\n", encoding="utf-8")
    return path


def test_speech_eval_compare_reports_cer_boundaries_and_extras(tmp_path, capsys):
    tool = _speech_eval()
    ref = _srt(tmp_path / "ref.srt", [(0, 2000, "こんにちは、みなさん。"), (40_000, 42_000, "今日はよろしく")])
    same = _srt(tmp_path / "same.srt", [(100, 2100, "こんにちは みなさん"), (40_000, 41_800, "今日はよろしく")])
    worse = _srt(tmp_path / "worse.srt", [(0, 2000, "こんばんは"), (20_000, 21_000, "ご視聴ありがとうございました")])
    result = tool.compare(ref, [same, worse])
    best, bad = result["candidates"]
    assert best["cer"] == 0.0 and best["extra_cues"] == 0 and best["missed_reference_cues"] == 0
    assert best["start_median_ms"] == 50 and best["end_p95_ms"] == 200
    assert bad["cer"] > 0.5 and bad["extra_cues"] == 1 and bad["missed_reference_cues"] == 1
    assert tool.main(["compare", str(ref), str(same)]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"][0]["cer"] == 0.0
