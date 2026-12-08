"""時刻の出所を替える比較の試験（合成データ。モデル・GPUは使わない）。"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import speech_eval_aligners as aligners  # noqa: E402

VOCAB = {"<unk>": 0, "で": 1, "す": 2, "です": 3, "あ": 4}


def emissions(path: list[int], size: int = 5) -> np.ndarray:
    table = np.full((len(path), size), np.log(0.01))
    table[np.arange(len(path)), path] = np.log(0.96)
    return table


def test_tokenize_skips_unknown_letters_and_uses_longest_piece():
    assert aligners.tokenize("です漢あ", VOCAB, False) == [("で", 1), ("す", 2), ("あ", 4)]
    assert aligners.tokenize("です漢あ", VOCAB, True) == [("です", 3), ("あ", 4)]


def test_viterbi_spans_cover_only_non_blank_frames():
    table = emissions([0, 1, 1, 0, 0, 2, 0])
    assert aligners.viterbi_spans(table, [1, 2]) == [(1, 3), (5, 6)]


def test_viterbi_spans_need_a_blank_between_repeated_tokens():
    assert aligners.viterbi_spans(emissions([4, 4, 0, 4]), [4, 4]) == [(0, 2), (3, 4)]
    assert aligners.viterbi_spans(emissions([4, 4]), [4, 4]) is None


def test_viterbi_spans_move_directly_between_different_tokens():
    assert aligners.viterbi_spans(emissions([1, 2]), [1, 2]) == [(0, 1), (1, 2)]


def test_ctc_words_remove_the_padding_and_stay_inside_the_chunk():
    path = [0] * 60
    path[10], path[30], path[59] = 1, 2, 4
    words = aligners.ctc_words(emissions(path), "です漢あ", VOCAB, False, 0.5)
    assert words == [("で", 0.0, 0.0), ("す", 0.1, 0.12), ("あ", 0.5, 0.5)]


def test_prepare_input_pads_and_normalizes():
    result = aligners.prepare_input(np.ones(1600, dtype=np.float32))
    assert result.shape == (1, 1600 + 16000)
    assert result.dtype == np.float32
    assert abs(float(result.mean())) < 1e-4 and abs(float(result.var()) - 1) < 1e-3


def test_common_labels_keep_only_utterances_every_method_matched():
    from speech_eval_score import Method

    first, second = Method(), Method()
    first.cues["r"] = [{"start_ms": 0, "end_ms": 1000}, {"start_ms": 2000, "end_ms": 3000}]
    second.cues["r"] = [{"start_ms": 0, "end_ms": 1000}]
    window = {"id": "w", "recording": "r"}
    labels = {"w": {"speaker": "T", "boundaries": [[0, 900], [2000, 2900]]}}
    assert aligners.common_labels([window], labels, [first, second])["w"]["boundaries"] == [[0, 900]]
