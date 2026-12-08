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


def test_retime_falls_back_when_leading_or_trailing_letter_is_unaligned():
    cues = [
        {"start_ms": 0, "end_ms": 5000, "text": "あいう"},
        {"start_ms": 5000, "end_ms": 9000, "text": "かきく"},
        {"start_ms": 9000, "end_ms": 14000, "text": "さしす"},
    ]
    rows = [{
        "start": 10.0, "end": 25.0, "text": "あいうかきくさしす",
        "owners": [0, 0, 0, 1, 1, 1, 2, 2, 2],
        # cue 0: 先頭「あ」欠落 / cue 1: 末尾「く」欠落 / cue 2: 中央「し」のみ欠落（両端あり）
        "words": [("いう", 1.0, 2.0), ("かき", 3.0, 4.0), ("さ", 5.0, 5.5), ("す", 6.0, 6.5)],
    }]
    result, counts = realign.retime(cues, rows)
    assert [(c["start_ms"], c["end_ms"], c["timing_source"]) for c in result] == [
        (0, 5000, "segment"),
        (5000, 9000, "segment"),
        (15000, 16500, "word_alignment"),
    ]
    assert counts == {"cues": 3, "kept_current_time": 2, "floored_end": 0}


def test_verify_identical_cue_texts_rejects_reordered_or_edited_srt(tmp_path):
    from live_recorder_windows.subtitles import render_speech_srt

    kit = {"recordings": {"r": {"clips": [{"id": "c1", "start_ms": 0, "end_ms": 10_000}]}}}
    base_dir, ok_dir, swap_dir, edit_dir = (tmp_path / name for name in ("base", "ok", "swap", "edit"))
    for folder in (base_dir, ok_dir, swap_dir, edit_dir):
        folder.mkdir()

    base_cues = [{"start_ms": 1000, "end_ms": 2000, "text": "一"}, {"start_ms": 3000, "end_ms": 4000, "text": "二"}]
    (base_dir / "c1_speech.srt").write_bytes(render_speech_srt(base_cues, 10_000))
    (ok_dir / "c1_speech.srt").write_bytes(render_speech_srt(
        [{"start_ms": 1200, "end_ms": 2100, "text": "一"}, {"start_ms": 3100, "end_ms": 4200, "text": "二"}], 10_000))
    # 時刻の逆転で render_speech_srt が並べ替えたケース（旧 sorted() 比較は見逃していた）
    (swap_dir / "c1_speech.srt").write_bytes(render_speech_srt(
        [{"start_ms": 3500, "end_ms": 4200, "text": "一"}, {"start_ms": 1200, "end_ms": 2100, "text": "二"}], 10_000))
    (edit_dir / "c1_speech.srt").write_bytes(render_speech_srt(
        [{"start_ms": 1000, "end_ms": 2000, "text": "一"}, {"start_ms": 3000, "end_ms": 4000, "text": "三"}], 10_000))

    assert realign.verify_identical_cue_texts(kit, base_dir, ok_dir) == []
    assert realign.verify_identical_cue_texts(kit, base_dir, swap_dir) == ["c1"]
    assert realign.verify_identical_cue_texts(kit, base_dir, edit_dir) == ["c1"]
