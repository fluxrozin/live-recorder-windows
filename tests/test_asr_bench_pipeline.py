"""全体の流れの比較試作の試験（合成データ。モデル・GPUは使わない）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import asr_bench_pipeline as pipeline  # noqa: E402


def _words(*items: tuple[str, float, float]) -> list:
    return list(items)


def test_word_positions_skip_punctuation_and_count_unplaced():
    positions, missed = pipeline.word_positions(
        "はい、そうＡです。", _words(("はい", 0, 1), ("そう", 1, 2), ("a", 2, 3), ("ない", 3, 4), ("です", 4, 5)))
    assert [p[0] for p in positions] == [0, 3, 5, 6]
    assert missed == 1


def test_split_at_sentence_end_and_silence_with_media_time():
    cues, _missed = pipeline.split_cues(
        "あい。うえおか", _words(("あい", 0.0, 0.5), ("うえ", 0.6, 1.0), ("おか", 2.0, 2.5)), 10.0, 13.0)
    assert [c["text"] for c in cues] == ["あい。", "うえ", "おか"]
    assert [(c["start"], c["end"]) for c in cues] == [(10.0, 10.5), (10.6, 11.0), (12.0, 12.5)]


def test_split_at_comma_only_when_long():
    short = _words(("あい", 0.0, 0.4), ("うえ", 0.4, 0.8))
    assert len(pipeline.split_cues("あい、うえ", short, 0.0, 1.0)[0]) == 1
    head = "あ" * pipeline.SOFT_CHARS
    cues, _missed = pipeline.split_cues(
        f"{head}、うえ", _words((head, 0.0, 1.0), ("うえ", 1.0, 1.4)), 0.0, 2.0)
    assert [c["text"] for c in cues] == [f"{head}、", "うえ"]


def test_split_long_run_without_punctuation():
    words = [("あいうえお", i * 0.5, i * 0.5 + 0.5) for i in range(20)]
    cues, _missed = pipeline.split_cues("あいうえお" * 20, words, 0.0, 10.0)
    assert "".join(c["text"] for c in cues) == "あいうえお" * 20
    assert max(len(c["text"]) for c in cues) <= pipeline.HARD_CHARS


def test_runaway_chunk_is_split_and_recognized_again():
    np = pytest.importorskip("numpy")
    audio = np.ones(16000 * 20, dtype=np.float32)
    audio[16000 * 8:16000 * 9] = 0  # 静かな所で分ける
    calls = []

    def recognize(piece):
        calls.append(len(piece) / 16000)
        text = "うん" * 60 if len(calls) == 1 else "はい"
        return text, [(text, 0.0, 0.5)]

    rows = pipeline.recognize_with_retry(recognize, audio, 100.0)
    assert [r["text"] for r in rows] == ["はい", "はい"]
    assert 108.0 <= rows[0]["end"] <= 109.0
    assert rows[1]["start"] == rows[0]["end"] and rows[1]["end"] == 120.0
    assert all(r["retried"] for r in rows)


def test_retry_stops_at_depth_limit():
    np = pytest.importorskip("numpy")
    rows = pipeline.recognize_with_retry(
        lambda piece: ("本文だけ", []), np.zeros(16000 * 20, dtype=np.float32), 0.0)
    assert len(rows) == 2 ** pipeline.RETRY_DEPTH


def test_untimed_text_keeps_chunk_bounds():
    cues, missed = pipeline.split_cues("ねえ", [], 3.0, 4.0)
    assert cues == [{"start": 3.0, "end": 4.0, "text": "ねえ", "timed": False}]
    assert missed == 0
    assert pipeline.split_cues("", [], 3.0, 4.0)[0] == []


def test_merge_short_cue_into_nearest_neighbor_only_when_close():
    def cue(start, end, text):
        return {"start": start, "end": end, "text": text, "timed": True}

    cues = [cue(0.0, 2.0, "あい"), cue(2.8, 3.2, "うん"), cue(3.4, 6.0, "えお"), cue(9.0, 9.3, "ね")]
    merged = pipeline.merge_short(cues, 1.0, 1.0)
    assert [c["text"] for c in merged] == ["あい", "うんえお", "ね"]
    assert (merged[1]["start"], merged[1]["end"]) == (2.8, 6.0)
    assert pipeline.merge_short(cues, 0.0, 1.0) == cues
