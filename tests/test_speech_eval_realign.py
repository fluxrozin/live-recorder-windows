"""本文を固定した Cohere 整列の時刻の付け直しの試験（合成データ。モデル・GPUは使わない）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import speech_eval_realign as realign  # noqa: E402


def test_chunk_texts_splits_a_cue_across_chunks_and_remembers_owners():
    cues = [[("はい、", 1.0, 1.5)], [("そう", 1.6, 2.0), ("です。", 10.0, 10.5)]]
    rows = realign.chunk_texts(cues, [[0.0, 3.0], [9.0, 12.0]])
    assert [r["text"] for r in rows] == ["はい、そう", "です。"]
    assert [r["owners"] for r in rows] == [[0, 0, 1, 1], [1, 1]]


def test_letter_times_splits_words_and_leaves_unaligned_letters_empty():
    times, missed = realign.letter_times("あい、うえ", [("あい", 0.0, 1.0), ("え", 2.0, 2.0), ("ん", 3.0, 4.0)])
    assert times == [(0.0, 0.5), (0.5, 1.0), None, (2.0, 2.0)]
    assert missed == 1


def test_retime_keeps_text_and_boundaries_and_changes_only_times():
    cues = [
        {"start_ms": 0, "end_ms": 5000, "text": "はい"},
        {"start_ms": 5000, "end_ms": 9000, "text": "そう"},
        {"start_ms": 9000, "end_ms": 9900, "text": "え"},
    ]
    rows = [{"start": 10.0, "end": 20.0, "text": "はいそうえ", "owners": [0, 0, 1, 1, 2],
             "words": [("はい", 1.0, 2.0), ("そう", 3.0, 3.02)]}]
    result, counts = realign.retime(cues, rows)
    assert [c["text"] for c in result] == ["はい", "そう", "え"]
    assert [(c["start_ms"], c["end_ms"]) for c in result] == [(11000, 12000), (13000, 13100), (9000, 9900)]
    assert counts == {"cues": 3, "kept_current_time": 1, "floored_end": 1}


def test_alignment_summary_counts_missing_and_zero_length():
    rows = [{"text": "あいう", "words": [("あ", 1.0, 1.0), ("い", 1.0, 1.4)]}]
    summary = realign.alignment_summary(rows)
    assert (summary["words"], summary["zero_length_words"], summary["untimed_letters"]) == (2, 1, 1)
