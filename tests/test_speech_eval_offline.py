"""保存済み出力の切り分け試算の試験（合成データ。モデル・GPUは使わない）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import speech_eval_offline as offline  # noqa: E402
from speech_eval_score import Method, edit_counts  # noqa: E402


def test_chunk_rows_moves_words_to_nearest_chunk_with_relative_time():
    rows, outside = offline.chunk_rows([("あ", 1.0, 1.5), ("い", 8.0, 8.4)], [[0.5, 2.0], [9.0, 12.0]])
    assert [r["text"] for r in rows] == ["あ", "い"]
    assert rows[0]["words"] == [("あ", 0.5, 1.0)]
    assert outside == 1


def test_word_pieces_keep_all_text():
    row = {"text": "「はい、そうです。", "start": 10.0, "end": 14.0,
           "words": [("はい", 0.0, 1.0), ("そう", 1.0, 2.0), ("です", 2.0, 3.0)]}
    pieces = offline.word_pieces(row)
    assert "".join(p[0] for p in pieces) == row["text"]
    assert [(round(a, 3), round(z, 3)) for _t, a, z in pieces] == [(10.0, 11.0), (11.0, 12.0), (12.0, 13.0)]


def test_common_rows_change_only_the_time_source():
    first = offline.timed_letters(
        [{"text": "あい、う", "start": 0.0, "end": 9.0, "words": [("あい", 0.0, 2.0), ("う", 2.0, 3.0)]}])
    second = offline.timed_letters(
        [{"text": "あいえう", "start": 0.0, "end": 9.0, "words": [("あいえう", 4.0, 8.0)]}])
    rows = offline.common_rows(first, second, [[0.0, 9.0]])
    assert rows["text0_time0"][0]["text"] == rows["text0_time1"][0]["text"] == "あい、う"
    assert rows["text1_time0"][0]["text"] == "あいう"
    assert [w[1] for w in rows["text0_time0"][0]["words"]] == [0.0, 1.0, 2.0]
    assert [w[1] for w in rows["text0_time1"][0]["words"]] == [4.0, 5.0, 7.0]


def test_align_reference_matches_official_deletion_count():
    for ref, hyp, lead, tail in (("あいうえお", "かあいえ", 1, 0), ("あいう", "", 0, 0), ("ねこ", "ねこいぬ", 0, 2)):
        deleted, states = offline.align_reference(ref, hyp, lead, tail)
        assert len(deleted) == edit_counts(ref, hyp, lead, tail)[2] == states.count("del")


def test_word_kind_and_position_and_agreement():
    assert offline.word_kind("うんうん") == "相づち・言いよどみ"
    assert offline.word_kind("エット") == "相づち・言いよどみ"
    assert offline.word_kind("のは") == "助詞・語尾"
    assert offline.word_kind("天気") == "内容語を含む"
    assert offline.gap_position(0, [0, 0, 1]) == "窓の先頭側"
    assert offline.gap_position(3, [0, 0, 1]) == "窓の末尾側"
    assert offline.gap_position(1, [0, 0, 1]) == "cueの中"
    assert offline.gap_position(2, [0, 0, 1]) == "cueの境目"
    assert offline.agreement(["ok", "ok"]) == "他の2方式が正しく出した"
    assert offline.agreement(["del", "del"]) == "3方式とも脱落"
    assert offline.agreement(["del", "sub"]) == "他の方式は脱落か別の文字"


def test_outside_text_takes_only_words_beside_the_window():
    method = Method()
    method.cues["r"] = [
        {"start_ms": 0, "end_ms": 500, "text": "遠"}, {"start_ms": 8500, "end_ms": 9000, "text": "前"},
        {"start_ms": 10000, "end_ms": 11000, "text": "中"}, {"start_ms": 20500, "end_ms": 21000, "text": "後"},
        {"start_ms": 23000, "end_ms": 24000, "text": "先"}]
    window = {"recording": "r", "start_ms": 10000, "end_ms": 20000}
    assert offline.outside_text(window, method) == ("前", "後")
