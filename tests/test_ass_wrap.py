"""ASSの生成時折返し・発話分割（要求§7.10）。合成データのみ。"""

from __future__ import annotations

import pytest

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


def _meta() -> ExtendedAssMeta:
    return ExtendedAssMeta(
        session_id="s", segment_id="g", segment_no=1, duration_ms=20_000, started_at=None, sync_method=None,
        speech_generation="1", speech_from_last_good=False, samples=[], srt_state="valid", sync_offset_ms=0,
        timeline_shift_enabled=False, timeline_shifts=[], media_write_delta_ms=None, received_fallback_count=0,
        outside_comment_count=0, gap_excluded_comment_count=0, collection_gaps=[], result_kind="completed",
        partial_reasons=[], sample_quality_issues=[], models_used={}, speech_language="ja", speech_device="cpu",
    )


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


def test_split_moves_a_line_to_keep_a_short_tail_with_its_context():
    lines = [("あ" * 15, True), ("い" * 15, True), ("う" * 15 + "チェッ", True), ("クを", False)]
    pieces = split_speech(lines, 3, 100, 1500)

    assert [piece[2] for piece in pieces] == [lines[:2], lines[2:]]
    assert pieces[0][0] == 100 and pieces[-1][1] == 1500
    assert pieces[0][1] == pieces[1][0]
    assert all(end - start >= 100 for start, end, _ in pieces)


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


def _comment_rows(cues: list[tuple[int, int, str]], width: int, height: int) -> tuple[list[list[str]], int]:
    raw, omitted = render_ass(
        speech_cues=[], comment_cues=[{"start_ms": s, "end_ms": e, "text": t} for s, e, t in cues],
        duration_ms=60_000, width=width, height=height, ass_settings=_CFG,
    )
    return (_dialogues(raw, "Comment") if raw else []), omitted


@pytest.mark.parametrize(("width", "height", "max_lanes"), [(1920, 1080, 8), (1080, 1920, 12)])
def test_comment_taller_than_all_lanes_is_omitted_not_truncated(width, height, max_lanes):
    def body(lines: int) -> str:
        return "\n".join("あ" for _ in range(lines))

    rows, omitted = _comment_rows([(1_000, 6_000, body(max_lanes))], width, height)
    assert omitted == 0 and len(rows[0][9].split("\\N")) == max_lanes
    # 1行超えたら、切り詰めも縮小もせず省略数に数える。後続の配置には影響しない
    rows, omitted = _comment_rows([(1_000, 6_000, body(max_lanes + 1)), (1_000, 6_000, "短い")], width, height)
    assert omitted == 1 and [row[9] for row in rows] == ["短い"]
    assert int(rows[0][7]) == max(24, round(height * 0.04)) + round(min(width, height) / 1080 * 42 * (3.8 if height > width else 2.8))


@pytest.mark.parametrize(("width", "height"), [(1920, 1080), (1080, 1920)])
def test_comment_lanes_are_judged_with_the_written_times(width, height):
    # 1件目は 1.000〜1.012秒。出力は 1.00〜1.01 なので、1.012秒より前の 1.010秒開始でも同じレーンが空く
    rows, _ = _comment_rows([(1_000, 1_012, "先"), (1_010, 2_000, "後")], width, height)
    assert [row[1:3] for row in rows] == [["0:00:01.00", "0:00:01.01"], ["0:00:01.01", "0:00:02.00"]]
    assert rows[0][7] == rows[1][7]
    # 1件目の終了は丸めて 1.02秒へ延びる。1.015秒開始（出力も 1.02）は空き、1.014秒開始（出力 1.01）は上のレーン
    rows, _ = _comment_rows([(1_000, 1_016, "先"), (1_014, 2_000, "後")], width, height)
    assert (rows[0][2], rows[1][1]) == ("0:00:01.02", "0:00:01.01")
    assert int(rows[1][7]) > int(rows[0][7])


@pytest.mark.parametrize(("width", "height", "outline", "shadow", "expected"), [
    (1920, 1080, 2, 1, ("2", "1")),  # 1080pは従来の出力と同じ
    (1080, 1920, 2, 0, ("2", "0")),
    (540, 960, 2, 0, ("1", "0")),
    (1280, 720, 2, 1, ("1.33", "0.67")),
    (320, 240, 1, 1, ("0.5", "0.5")),  # 0超は下限0.5
    (320, 240, 0, 0, ("0", "0")),
    (3840, 2160, 2, 1, ("4", "2")),
])
def test_outline_and_shadow_scale_with_the_video(width, height, outline, shadow, expected):
    settings = {**_CFG, "outline_width": outline, "shadow_width": shadow}
    raw, _ = render_ass(
        speech_cues=[{"start_ms": 0, "end_ms": 1_000, "text": "あ"}], comment_cues=[],
        duration_ms=1_000, width=width, height=height, ass_settings=settings,
    )
    extended = render_extended_ass(
        meta=_meta(), speech_events=[], note_events=[], comment_events=[],
        width=width, height=height, ass_settings=settings,
    )
    for body in (raw, extended):
        styles = [line.split(",") for line in body.decode("utf-8-sig").splitlines() if line.startswith("Style: ")]
        assert [(style[16], style[17]) for style in styles] == [expected, expected]


def test_opening_bracket_is_not_left_at_line_end():
    # 旧実装では「あいうえおかきくけ「」で改行され、開き括弧が行末に残っていた（行末禁則違反）。
    lines = wrap_ass_text("あいうえおかきくけ「こさしすせそ", 10)
    texts = [t for t, _ in lines]
    assert texts == ["あいうえおかきくけ", "「こさしすせそ"]
    assert "".join(texts) == "あいうえおかきくけ「こさしすせそ"


def test_balanced_wrap_avoids_short_orphan_last_line():
    # max_lines を渡すと、2行に収まる場合は最終行に1〜3文字だけ残す分割を避けて行の長さをそろえる。
    lines = wrap_ass_text("あいうえおかきくけこさ", 10, max_lines=2)
    texts = [t for t, _ in lines]
    assert texts == ["あいうえお", "かきくけこさ"]
    assert "".join(texts) == "あいうえおかきくけこさ"
    # 行数が上限を超えるときは split_speech が別の片に分けるため、ここでは調整しない。
    unlimited = wrap_ass_text("あいうえおかきくけこさ", 10)
    assert [t for t, _ in unlimited] == ["あいうえおかきくけこ", "さ"]


def test_grapheme_width_merges_zwj_and_ignores_zero_width_modifiers():
    # ZWJ連結の家族絵文字は全体で約1文字幅（旧実装は構成要素ごとに数えて5.65文字分になっていた）。
    family = "\U0001f468‍\U0001f469‍\U0001f467‍\U0001f466"
    assert display_width_em(family) <= 1.5
    assert display_width_em(family) < display_width_em("あ" * 4)

    # テキスト異体字セレクタ(VS15)・肌色修飾子・結合文字は幅0（土台の文字と同じ幅のまま）。
    # 絵文字異体字セレクタ(VS16)・keycap・East Asian Ambiguous(A) は全角相当の1文字幅。
    base_heart = "❤"
    assert display_width_em(base_heart + "\ufe0e") == display_width_em(base_heart)
    assert display_width_em(base_heart + "\ufe0f") == 1.0
    assert display_width_em("1\ufe0f\u20e3") == 1.0
    assert display_width_em("…") == 1.0 and display_width_em("♪") == 1.0
    thumbs = "\U0001f44d"
    assert display_width_em(thumbs + "\U0001f3fb") == display_width_em(thumbs)
    kana = "あ"
    assert display_width_em(kana + "゙") == display_width_em(kana)

    # 国旗（地域指示子2文字）は1文字幅。
    flag = "\U0001f1ef\U0001f1f5"
    assert display_width_em(flag) == 1.0


def test_render_ass_end_time_never_exceeds_media_length():
    duration_ms = 12_345  # 10ms単位に丸まらない媒体長
    raw, _ = render_ass(
        speech_cues=[{"start_ms": 0, "end_ms": duration_ms, "text": "あ"}],
        comment_cues=[{"start_ms": 0, "end_ms": duration_ms, "text": "コメント"}],
        duration_ms=duration_ms, width=1920, height=1080, ass_settings=_CFG,
    )
    text = raw.decode("utf-8-sig")

    def _ms(value: str) -> int:
        h, m, rest = value.split(":")
        s, cs = rest.split(".")
        return (((int(h) * 60 + int(m)) * 60 + int(s)) * 100 + int(cs)) * 10

    ends = [line.split(",")[2] for line in text.splitlines() if line.startswith("Dialogue:")]
    assert ends
    assert all(_ms(end) <= duration_ms for end in ends)


def test_overlapping_speech_cues_merge_into_one_stacked_dialogue_without_dropping_text():
    # 再現例：開始が同じで時刻が重なる発話が ``end = min(next_start, ...)`` により長さ0になり消えていた。
    raw, _ = render_ass(
        speech_cues=[
            {"start_ms": 1000, "end_ms": 3000, "text": "A long"},
            {"start_ms": 1000, "end_ms": 2000, "text": "B"},
        ],
        comment_cues=[], duration_ms=10_000, width=1920, height=1080, ass_settings=_CFG,
    )
    rows = _dialogues(raw, "Speech")
    assert len(rows) == 1
    # グループの自然な長さ(2秒)が最短表示秒数(2.5秒)未満のため3.5秒まで延びる。
    assert rows[0][1] == "0:00:01.00" and rows[0][2] == "0:00:03.50"
    # グループ内はSRTの元の順（入力順）に並べる。終了が早い順ではない。
    assert rows[0][9] == "A long\\NB"


def test_merged_group_split_by_line_cap_starts_each_piece_at_its_own_cue_time():
    # 再現例：間がほとんどない3発話が1グループにまとまり行数上限(2行)を超えるとき、
    # 片の境目はcueの境目に合わせ、各片は自分の最初のcueの元の開始時刻から表示する
    # （文字数比例で後ろへ遅れさせない）。
    raw, _ = render_ass(
        speech_cues=[
            {"start_ms": 0, "end_ms": 300, "text": "うん"},
            {"start_ms": 500, "end_ms": 800, "text": "そう"},
            {"start_ms": 1000, "end_ms": 1300, "text": "ね"},
        ],
        comment_cues=[], duration_ms=60_000, width=1920, height=1080, ass_settings=_CFG,
    )
    rows = _dialogues(raw, "Speech")
    assert len(rows) == 2
    assert rows[0][1] == "0:00:00.00" and rows[0][2] == "0:00:01.00" and rows[0][9] == "うん\\Nそう"
    assert rows[1][1] == "0:00:01.00" and rows[1][2] == "0:00:02.50" and rows[1][9] == "ね"
    assert "".join(row[9].replace("\\N", "") for row in rows) == "うんそうね"


def test_extended_ass_split_pieces_are_merged_back_in_viewer():
    speech = "これは長い発話です。" * 12 + "end of a rather long english sentence " * 4 + "終"
    comment = "コメント" * 40
    raw = render_extended_ass(
        meta=_meta(),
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


def test_rebalance_tail_never_overflows_max_em():
    # 旧実装は _rebalance_tail が前半幅しか検査せず、英単語戻し等で後半行が max_em (10.0) を超えていた（10.8em）。
    text = "あ" + "a" * 16 + "いう"
    lines = wrap_ass_text(text, max_em=10.0, max_lines=2)
    assert len(lines) == 2
    assert all(display_width_em(line.rstrip()) <= 10.0 for line, _ in lines)
    assert "".join(line for line, _ in lines) == text


@pytest.mark.parametrize(("text", "max_em", "expected"), [
    ("円周率はだいたい3.14です", 9, ["円周率はだいたい", "3.14です"]),
    ("今日の集合は12:30だよ", 8, ["今日の集合は", "12:30だよ"]),
    ("再生数が1,000を超えた", 6, ["再生数が", "1,000を超え", "た"]),
    ("成功率はたぶん50%くらい", 9, ["成功率はたぶん50%", "くらい"]),
    # 全角の数字・区切り（`．` は本来の優先改行位置）でも並びの中では切らない
    ("全角の４２．５％も切らない", 7, ["全角の", "４２．５％も切", "らない"]),
    ("そうだね (配信者 | @user.name_01)", 12, ["そうだね (配信者 | ", "@user.name_01)"]),
    # `?` はURLの中では改行位置にしない
    ("詳細はhttps://example.com/a/b?q=1を見て", 18, ["詳細はhttps://example.com/a/b?q=1", "を見て"]),
    # 並びがちょうど1行を満たすときは、行頭禁則より分割しないことを優先する
    ("@abcdefghij)", 6.05, ["@abcdefghij", ")"]),
])
def test_numbers_ids_and_urls_are_not_broken(text, max_em, expected):
    assert [line for line, _ in wrap_ass_text(text, max_em)] == expected


@pytest.mark.parametrize("text", [
    "https://example.com/very/long/path/segment?query=abcdef",
    "@abcdefghijklmnopqrstuvwxyz0123456789",
    "123,456,789,012,345,678,901",
])
def test_unbreakable_run_wider_than_a_line_is_cut_between_characters(text):
    lines = [line for line, _ in wrap_ass_text(text, 8)]
    assert len(lines) > 1 and "".join(lines) == text
    assert all(display_width_em(line) <= 8 for line in lines)


def test_balanced_wrap_counts_visible_characters_not_code_points():
    # 国旗2つはコードポイントでは4だが見た目は2文字なので、短い最終行としてそろえる
    flags = "\U0001f1ef\U0001f1f5\U0001f1fa\U0001f1f8"
    assert [line for line, _ in wrap_ass_text("あいうえおかきくけこ" + flags, 10, max_lines=2)] == [
        "あいうえおか", "きくけこ" + flags,
    ]


def test_speech_group_pieces_never_exceed_end_cs_or_duration():
    from live_recorder_windows.subtitles import _speech_group_pieces

    # 再現1：後続cueの own_start_ms がグループ末尾 end_cs に達していても、piece_end が end_cs を超えない。
    group = [
        {"own_start_ms": 0, "text": "あ"},
        {"own_start_ms": 1000, "text": "い"},
        {"own_start_ms": 2500, "text": "う"},
    ]
    pieces = _speech_group_pieces(group, max_lines=2, speech_em=20.0, start_cs=0, end_cs=250)
    assert len(pieces) == 2
    assert all(0 <= s < e <= 250 for s, e, _ in pieces)
    assert pieces[0][1] <= pieces[1][0] and pieces[-1][1] == 250
    assert "".join(text for _, _, lines in pieces for text, _ in lines) == "あいう"

    # 再現2：1センチ秒しかない極小グループに上限超えの複数cueが入っても、end_cs/媒体長を超えず本文を落とさない。
    tiny_pieces = _speech_group_pieces(group, max_lines=1, speech_em=20.0, start_cs=999, end_cs=1000)
    assert tiny_pieces
    assert all(999 <= s < e <= 1000 for s, e, _ in tiny_pieces)
    assert "".join(text for _, _, lines in tiny_pieces for text, _ in lines) == "あいう"
