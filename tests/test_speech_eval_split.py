"""話者の切り替わりで cue を分ける開発ツール。合成データだけで、推論はしない。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import speech_eval_split as tool  # noqa: E402


def test_changes_skip_silence_overlap_and_short_turns():
    # 話者1が10フレーム、重なり4、話者2が10、ごく短い話者1、話者2が10
    classes = [1] * 10 + [4] * 4 + [2] * 10 + [1] * 2 + [2] * 10
    assert tool.window_changes(classes, 100, 500) == [1200.0]
    assert tool.window_changes([1] * 10 + [0] * 5 + [1] * 10, 100, 500) == []


def test_split_cuts_at_the_nearest_word_border_without_changing_text():
    cue = {"start_ms": 1000, "end_ms": 5000, "text": "あいうえお", "timing_source": "word_alignment"}
    words = [("あい", 1000, 2000), ("う", 2000, 2800), ("えお", 3000, 5000)]
    left, right = tool.split_cue(cue, words, [3100])
    assert (left["start_ms"], left["end_ms"], left["text"]) == (1000, 2800, "あいう")
    assert (right["start_ms"], right["end_ms"], right["text"]) == (3000, 5000, "えお")
    assert left["timing_source"] == "word_alignment"


def test_split_keeps_the_cue_when_pieces_would_be_tiny_or_words_do_not_match():
    cue = {"start_ms": 0, "end_ms": 3000, "text": "あいう"}
    words = [("あ", 0, 200), ("いう", 200, 3000)]
    assert tool.split_cue(cue, words, [210]) == [cue]
    assert tool.split_cue(cue, [("ち", 0, 1500), ("がう", 1500, 3000)], [1500]) == [cue]
    assert tool.split_cue(cue, words, []) == [cue]
