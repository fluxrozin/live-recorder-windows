"""状態の判定の比較試験（ゼロベース再設計 R1）。

webui/status.py は web.py の判定を意味のまま移植した。同じ入力で同じ判定（状態のコードと表示語）になることを、
旧実装の関数と多数の組合せで突き合わせる。表示の記号・段の短い名前は再設計で変えたため比べない。
"""

from __future__ import annotations

import itertools
import random
from collections import namedtuple

import pytest

from live_recorder_windows import web as old
from live_recorder_windows.tiktok import USER_NOT_FOUND_REASON
from live_recorder_windows.webui import status

LABEL_SETS = [
    (old.SRT_LABEL, status.SRT_LABEL),
    (old.SPEECH_LABEL, status.SPEECH_LABEL),
    (old.ASS_LABEL, status.ASS_LABEL),
    (old.COMMENT_SEGMENT_LABEL, status.COMMENT_SEGMENT_LABEL),
]
STATE_POOL = {
    id(status.SRT_LABEL): [None, *old.SRT_STATES],
    id(status.SPEECH_LABEL): [None, *old.SPEECH_STATES],
    id(status.ASS_LABEL): [None, *old.ASS_STATES, "needs_regen"],
    id(status.COMMENT_SEGMENT_LABEL): [None, *[k for k in old.COMMENT_SEGMENT_LABEL if k]],
}

Seg = namedtuple("Seg", [
    "segment_no", "speech_state", "ass_state", "ass_kind", "ass_path", "ass_needs_regen",
    "srt_state", "speech_export_state", "srt_path", "speech_path",
])


def test_labels_are_the_same():
    assert old.SRT_LABEL == status.SRT_LABEL
    assert old.SPEECH_LABEL == status.SPEECH_LABEL
    assert old.ASS_LABEL == status.ASS_LABEL
    assert old.COMMENT_LABEL == status.COMMENT_LABEL
    assert old.COMMENT_SEGMENT_LABEL == status.COMMENT_SEGMENT_LABEL
    assert old.MONITOR_LABEL == status.MONITOR_LABEL
    assert old.AUTO_HOLD_LABEL == status.AUTO_HOLD_LABEL
    assert old.SUPPRESS_BADGE == status.SUPPRESS_BADGE
    assert old.SUPPRESS_NOTICE == status.SUPPRESS_NOTICE


@pytest.mark.parametrize("pair", range(len(LABEL_SETS)))
def test_subtitle_state_matches_subtitle_cell(pair):
    old_labels, new_labels = LABEL_SETS[pair]
    pool = STATE_POOL[id(new_labels)]
    checked = 0
    for length in (0, 1, 2, 3):
        for states in itertools.product(pool, repeat=length):
            want = old.subtitle_cell(list(states), old_labels)
            got = status.subtitle_state(list(states), new_labels)
            assert (got["code"], got["label"]) == (want["cls"], want["text"]), states
            checked += 1
    assert checked > 100


def _random_row(rng: random.Random, segments: int) -> dict:
    def joined(pool):
        return ",".join(rng.choice(pool) or "-" for _ in range(segments)) if segments else ""

    return {
        "comment_list": joined([s for s in STATE_POOL[id(status.COMMENT_SEGMENT_LABEL)] if s]),
        "speech_list": joined(STATE_POOL[id(status.SPEECH_LABEL)]),
        "ass_list": joined([s for s in STATE_POOL[id(status.ASS_LABEL)] if s != "needs_regen"]),
        "ass_kind_list": joined([None, "standard", "extended"]),
        "comment_state": rng.choice([None, "active", "complete", "partial", "failed", "restricted", "changed_broadcast", "odd"]),
        "comments": rng.choice([0, 5]),
        "comment_gap": rng.choice([False, True]),
        "ended_at": rng.choice([None, "2026-12-17T00:00:00+00:00"]),
        "recording_failed": rng.choice([False, True]),
        "held_count": rng.choice([0, 1]),
        "file_count": rng.choice([0, 1, 2]),
        "unverified_count": rng.choice([0, 1]),
    }


def _random_active(rng: random.Random):
    return rng.choice([
        None, {"stopping": True}, {"receiving": True}, {"receiving": False, "recording_label": "再接続待ち"},
        {"recording": True}, {"receiving": False},
    ])


def _random_segs(rng: random.Random, count: int) -> list[Seg]:
    return [
        Seg(
            segment_no=index + 1,
            speech_state=rng.choice(STATE_POOL[id(status.SPEECH_LABEL)]),
            ass_state=rng.choice([None, *old.ASS_STATES]),
            ass_kind=rng.choice([None, "standard", "extended"]),
            ass_path=rng.choice([None, "x.ass"]),
            ass_needs_regen=rng.choice([False, True]),
            srt_state=rng.choice([None, *old.SRT_STATES]),
            speech_export_state=rng.choice([None, *old.SRT_STATES]),
            srt_path=rng.choice([None, "c.srt"]),
            speech_path=rng.choice([None, "s.srt"]),
        )
        for index in range(count)
    ]


def test_subtitle_states_match_subtitle_matrix():
    rng = random.Random(20261217)
    for _ in range(3000):
        row = _random_row(rng, rng.choice([0, 1, 2, 3]))
        want = old.subtitle_matrix(row)
        got = status.subtitle_states(row)
        assert [(g["code"], g["label"], g["name"]) for g in got] == [(w["cls"], w["text"], w["name"]) for w in want], row


def test_video_state_matches_video_stage():
    rng = random.Random(7)
    for _ in range(2000):
        row, active = _random_row(rng, 1), _random_active(rng)
        want = old.video_stage(row, active)
        got = status.video_state(row, active)
        assert (got["code"], got["label"]) == (want["cls"], want["text"]), (row, active)


def test_pipeline_first_four_stages_match_history_flow():
    rng = random.Random(1217)
    for _ in range(4000):
        count = rng.choice([0, 1, 2, 3])
        row, active, segs = _random_row(rng, count), _random_active(rng), _random_segs(rng, count)
        want = old.history_flow(row, active, segs)
        got = status.pipeline(row, active, segs)
        assert len(got) == 5 and got[4]["key"] == "srt"
        for new, ref in zip(got[:4], want):
            assert (new["key"], new["code"], new["label"], new["word"], new["tip"], new["notes"]) == (
                ref["key"], ref["cls"], ref["text"], ref["word"], ref["tip"], ref["notes"],
            ), (row, active, segs)


def test_pipeline_srt_stage_combines_both_outputs():
    def seg(srt, speech, srt_path=None, speech_path=None):
        return Seg(1, "completed", "completed", "standard", "a.ass", False, srt, speech, srt_path, speech_path)

    assert status.srt_state([])["label"] == "対象の動画なし"
    assert status.srt_state([seg("valid", "none")])["code"] == "ok"
    assert status.srt_state([seg("none", "none")])["label"] == "対象なし"
    assert status.srt_state([seg(None, None)])["label"] == "未出力"
    assert status.srt_state([seg(None, None, "c.srt", "s.srt")])["code"] == "ok"
    assert status.srt_state([seg("valid", "failed")])["code"] == "fail"
    assert status.srt_state([seg("held", "running")])["code"] == "part"
    pending = status.srt_state([seg("pending", "valid")])
    assert (pending["code"], pending["waiting"]) == ("run", True)


def test_monitor_status_matches_monitor_badge():
    for state in ("LIVE", "OFFLINE", "UNKNOWN", "ERROR", "DISABLED", "ODD"):
        for reason in (None, "timeout", USER_NOT_FOUND_REASON):
            kind, label = old.monitor_badge(state, reason)
            got = status.monitor_status(state, reason)
            # 新しい色の語彙では旧 "error" を "err" と呼ぶ（工程の印と同じ）。
            assert (got["tone"], got["label"]) == ({"error": "err"}.get(kind, kind), label)
            assert status.monitor_resolved(state, reason) == old.monitor_resolved(state, reason)


def test_streamer_views_and_groups():
    assert status.STREAMER_VIEWS == ("", "monitored", "live", "error", "off")
    for enabled, state, error in itertools.product((True, False), ("LIVE", "OFFLINE", "UNKNOWN", "ERROR", "DISABLED"), (None, "", "x")):
        row = {"monitoring_enabled": enabled, "monitor_state": state, "last_error": error}
        assert status.streamer_view_match(row, "")
        assert status.streamer_view_match(row, "monitored") is enabled
        assert status.streamer_view_match(row, "off") is not enabled
        assert status.streamer_view_match(row, "live") == (enabled and state == "LIVE")
        assert status.streamer_view_match(row, "error") == (enabled and state in ("ERROR", "UNKNOWN") and bool(error))
        group = status.streamer_group(row)
        assert group in {key for key, _ in status.STREAMER_GROUPS}
        # まとまりは表示の切替と同じ条件で分ける（エラーのまとまり＝「エラー」の切替）。
        for key in ("live", "error", "off"):
            assert (group == key) == status.streamer_view_match(row, key)


def test_status_returns_no_css_classes():
    flow = status.pipeline(_random_row(random.Random(1), 1), None, _random_segs(random.Random(1), 1))
    for stage in flow:
        assert "cls" not in stage and "mark" not in stage
