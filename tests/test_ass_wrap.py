"""ASSの生成時折返し・発話分割（要求§7.10）。合成データのみ。"""

from __future__ import annotations

from live_recorder_windows.ass_layout import (
    display_width_em,
    join_ass_lines,
    line_width_em,
    split_speech,
    wrap_ass_text,
)
from live_recorder_windows.extended_ass_render import (
    ExtendedAssMeta,
    ExtendedCommentEvent,
    ExtendedSpeechEvent,
    render_extended_ass,
)
from live_recorder_windows.extended_ass_view import parse_extended_ass
from live_recorder_windows.subtitles import render_ass

_CFG = {
    "speech_gap_threshold_seconds": 0.4,
    "speech_seconds_per_character": 0.4,
    "speech_min_duration_seconds": 2.5,
    "speech_max_duration_seconds": 10.0,
    "font_name": "EAW CONSOLE",
    "speech_font_size": 42,
    "comment_font_size": 28,
    "outline_width": 2,
    "shadow_width": 0,
}


def _dialogues(raw: bytes, style: str) -> list[list[str]]:
    rows = [line[len("Dialogue: "):].split(",", 9) for line in raw.decode("utf-8-sig").splitlines()
            if line.startswith("Dialogue: ")]
    return [row for row in rows if row[3] == style]


def _render(text: str, width: int, height: int, end_ms: int = 10_000) -> list[list[str]]:
    raw, _ = render_ass(
        speech_cues=[{"start_ms": 1_000, "end_ms": end_ms, "text": text}], comment_cues=[],
        duration_ms=end_ms, width=width, height=height, ass_settings=_CFG,
    )
    return _dialogues(raw, "Speech")


def test_line_length_and_split_depend_on_orientation():
    text = "あ" * 100
    for width, height, max_lines in ((1920, 1080, 2), (1080, 1920, 3)):
        rows = _render(text, width, height)
        limit = line_width_em(width, max(20, round(width * 0.04)), 42)
        lines = [row[9].split("\\N") for row in rows]
        assert len(rows) > 1
        assert all(len(piece) <= max_lines for piece in lines)
        assert all(display_width_em(line) <= limit for piece in lines for line in piece)
        assert "".join(line for piece in lines for line in piece) == text
        # 時間は連続し、全体の開始・終了を保つ
        assert rows[0][1] == "0:00:01.00" and rows[-1][2] == "0:00:10.00"
        assert all(a[2] == b[1] for a, b in zip(rows, rows[1:]))
    assert len(_render(text, 1920, 1080)[0][9].split("\\N")[0]) > len(_render(text, 1080, 1920)[0][9].split("\\N")[0])


def test_breaks_prefer_punctuation_and_keep_words_and_text():
    assert join_ass_lines(wrap_ass_text("あいうえおかき、くけこさしすせそ", 10)) == "あいうえおかき、\\Nくけこさしすせそ"
    assert [t for t, _ in wrap_ass_text("hello wonderful world", 8)] == ["hello ", "wonderful ", "world"]
    assert [t for t, _ in wrap_ass_text("あいうえおかきくけこ。", 10)] == ["あいうえおかきくけ", "こ。"]
    # 本文の改行は残し、自動改行と区別する
    assert wrap_ass_text("一\\N二", 10) == [("一", False), ("二", False)]


def test_split_time_is_proportional_with_floor():
    lines = [("あ" * 30, True), ("あ" * 30, True), ("い", False)]
    pieces = split_speech(lines, 1, 0, 1000)
    assert [p[1] - p[0] for p in pieces] == [450, 450, 100]
    # 全体が短ければ均等
    assert [p[1] - p[0] for p in split_speech(lines, 1, 0, 90)] == [30, 30, 30]
    # センチ秒より片が多い極端な場合も本文を落とさない
    tiny = split_speech(lines, 1, 5, 7)
    assert tiny[0][0] == 5 and tiny[-1][1] == 7
    assert sum(len(p[2]) for p in tiny) == 3


def test_comment_wraps_and_reserves_lanes_without_splitting():
    raw, omitted = render_ass(
        speech_cues=[],
        comment_cues=[
            {"start_ms": 1000, "end_ms": 6000, "text": "あ" * 80},
            {"start_ms": 1500, "end_ms": 6500, "text": "短い"},
        ],
        duration_ms=10_000, width=1080, height=1920, ass_settings=_CFG,
    )
    long_row, short_row = _dialogues(raw, "Comment")
    count = len(long_row[9].split("\\N"))
    assert omitted == 0 and count >= 3
    lane_step = max(24, round(28 * 1.35))
    assert int(short_row[7]) - int(long_row[7]) == count * lane_step
    # 縦は発話3行分の上にコメントを置く
    assert int(long_row[7]) == round(1920 * 0.04) + round(42 * 3.8)


def test_extended_ass_split_pieces_are_merged_back_in_viewer():
    speech = "これは長い発話です。" * 12 + "end of a rather long english sentence " * 4 + "終"
    comment = "コメント" * 40
    meta = ExtendedAssMeta(
        session_id="s", segment_id="g", segment_no=1, duration_ms=20_000, started_at=None, sync_method=None,
        speech_generation="1", speech_from_last_good=False, samples=[], srt_state="valid", sync_offset_ms=0,
        timeline_shift_enabled=False, timeline_shifts=[], media_write_delta_ms=None, received_fallback_count=0,
        outside_comment_count=0, gap_excluded_comment_count=0, collection_gaps=[], result_kind="completed",
        partial_reasons=[], sample_quality_issues=[], models_used={}, speech_language="ja", speech_device="cpu",
    )
    raw = render_extended_ass(
        meta=meta,
        speech_events=[ExtendedSpeechEvent(event_id="E0001", start_ms=1000, end_ms=15_000, text=speech,
                                           standard_cue_id=1)],
        note_events=[],
        comment_events=[ExtendedCommentEvent(event_id="C0001", comment_id=1, start_ms=2000, end_ms=7000,
                                             text=comment)],
        width=1920, height=1080, ass_settings=_CFG,
    )
    rows = _dialogues(raw, "Speech")
    assert len(rows) > 1
    assert all(f";part={i}/{len(rows)}" in row[8] for i, row in enumerate(rows, 1))
    assert all(len(row[9].split("\\N")) <= 2 for row in rows)
    events = parse_extended_ass(raw.decode("utf-8-sig"))["events"]
    [merged] = [e for e in events if e["kind"] == "speech"]
    assert (merged["body"], merged["start_ms"], merged["end_ms"]) == (speech, 1000, 15_000)
    [cmt] = [e for e in events if e["kind"] == "comment"]
    assert cmt["body"] == comment
