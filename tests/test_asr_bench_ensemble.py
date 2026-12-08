"""字幕の多数決の試作の試験（合成データ）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import asr_bench_ensemble as ensemble  # noqa: E402


def test_align_reports_substitution_deletion_and_insertion():
    assert ensemble.align("あいう", "あえう") == (["あ", "え", "う"], ["", "", "", ""])
    assert ensemble.align("あいう", "あう") == (["あ", "", "う"], ["", "", "", ""])
    assert ensemble.align("あう", "あいうえ") == (["あ", "う"], ["", "い", "え"])


def test_vote_changes_only_where_both_others_agree_and_keeps_punctuation():
    cues = [{"start_ms": 0, "end_ms": 1, "text": "猫か、\n犬だ。"}]
    kept, changed = ensemble.vote_cues(cues, "猫が犬だよ", "猫が犬だよ")
    assert [c["text"] for c in kept] == ["猫が、\n犬だよ。"]
    assert changed == 2
    assert ensemble.vote_cues(cues, "猫が犬だ", "猫は犬だ") == (cues, 0)


def test_vote_drops_cue_that_both_others_do_not_hear():
    cues = [{"start_ms": 0, "end_ms": 1, "text": "はい。"}, {"start_ms": 2, "end_ms": 3, "text": "ね"}]
    kept, changed = ensemble.vote_cues(cues, "はい", "はい")
    assert [c["text"] for c in kept] == ["はい。"]
    assert changed == 1


def test_cues_go_to_nearest_chunk():
    cues = [{"start_ms": 500, "end_ms": 900}, {"start_ms": 11000, "end_ms": 12000}]
    assert ensemble.by_chunk(cues, [[0, 5], [10, 15]]) == [[cues[0]], [cues[1]]]
