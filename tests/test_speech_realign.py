"""字幕の時刻合わせ（Cohere 2.0 の強制整列で cue の時刻だけを付け直す）。合成データで規則と失敗時の退避を確かめる。"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

from live_recorder_windows import speech_realign, subtitles
from live_recorder_windows.models import ALIGN_MODEL, ALLOWED_MODELS
from live_recorder_windows.subtitles import SubtitlePipeline


def _cue(start, end, text, words=None, **extra):
    cue = {"start_ms": start, "end_ms": end, "text": text, "timing_source": "segment", **extra}
    if words is not None:
        cue["words"] = words
    return cue


CUES = [
    _cue(1000, 3000, "おはよう", [[1000, 2000, "おは"], [2000, 3000, "よう"]]),
    _cue(5000, 6000, "ありがとう"),  # 語が無い cue は全体を1語として区間へ振り分ける
]


def test_chunk_rows_assign_words_to_nearest_chunk_and_keep_owners():
    rows = speech_realign.chunk_rows(CUES, [[0.5, 3.5], [4.5, 6.5]])
    assert [r["text"] for r in rows] == ["おはよう", "ありがとう"]
    assert rows[0]["owners"] == [0] * 4 and rows[1]["owners"] == [1] * 5


def test_cue_without_matching_words_is_one_word():
    cue = _cue(0, 1000, "本文", [[0, 500, "別の"], [500, 1000, "語"]])
    assert speech_realign.cue_word_list(cue) == [("本文", 0.0, 1.0)]


def test_retime_replaces_only_times_and_keeps_text_and_details():
    rows = speech_realign.chunk_rows(CUES, [[0.5, 3.5], [4.5, 6.5]])
    rows[0]["words"] = [["おは", 0.6, 1.0], ["よう", 1.0, 1.8]]
    rows[1]["words"] = [["ありがとう", 0.7, 1.7]]
    retimed, counts = speech_realign.retime(CUES, rows)
    assert [(c["start_ms"], c["end_ms"]) for c in retimed] == [(1100, 2300), (5200, 6200)]
    assert [c["text"] for c in retimed] == ["おはよう", "ありがとう"]
    assert all(c["timing_source"] == "word_alignment" and c["timing_aligner"] == "cohere-2.0" for c in retimed)
    assert retimed[0]["words"] == [[1100, 1500, "おは"], [1500, 2300, "よう"]]  # 語は整列した文字の時刻へ、語の文字列はそのまま
    assert "words" not in retimed[1]  # 語の無い cue に語は足さない
    assert counts == {"cues": 2, "retimed": 2, "kept_current_time": 0, "floored_end": 0}


def test_words_stay_inside_cue_and_unplaced_word_keeps_clamped_old_time():
    cue = _cue(1000, 3000, "あ、いう", [[900, 1500, "あ、"], [1500, 3500, "いう"]])
    rows = speech_realign.chunk_rows([cue], [[0.0, 4.0]])
    rows[0]["words"] = [["あ", 1.2, 1.6], ["いう", 1.6, 2.4]]
    retimed, _ = speech_realign.retime([cue], rows)
    assert (retimed[0]["start_ms"], retimed[0]["end_ms"]) == (1200, 2400)
    assert retimed[0]["words"] == [[1200, 1600, "あ、"], [1600, 2400, "いう"]]
    # 語の文字に時刻が付かない語（先頭の語は付き、末尾の語の1文字目だけ付かない）は、元の時刻を cue の範囲へ収める
    rows[0]["words"] = [["あ", 1.2, 1.6], ["う", 2.0, 2.4]]
    retimed, _ = speech_realign.retime([cue], rows)
    assert all(retimed[0]["start_ms"] <= a < z <= retimed[0]["end_ms"] for a, z, _w in retimed[0]["words"])


def test_extended_ass_consumers_read_retimed_words_inside_the_cue():
    from live_recorder_windows.ass_layout import word_breaks
    from live_recorder_windows.extended_ass_audio import _covered_spans

    rows = speech_realign.chunk_rows(CUES, [[0.5, 3.5], [4.5, 6.5]])
    rows[0]["words"] = [["おは", 0.6, 1.0], ["よう", 1.0, 1.8]]
    rows[1]["words"] = [["ありがとう", 0.7, 1.7]]
    cue = speech_realign.retime(CUES, rows)[0][0]
    assert _covered_spans(cue) == [(1100, 2300)]
    assert word_breaks("おはよう", cue["words"]) == {2: (1500, False)}


def test_reflag_recomputes_overlap_for_all_cues_and_time_flags_for_retimed_ones():
    from live_recorder_windows.speech_quality import reflag_after_retime

    base = {"text": "あ", "quality_flags": ["overlap", "low_logprob"], "timing_source": "word_alignment"}
    # 重なっていた2件が離れた → 重なり印は外れ、他のフラグは残る。離れていた2件が重なった → 付く。
    cues = [
        {**base, "start_ms": 0, "end_ms": 1000},
        {**base, "start_ms": 2000, "end_ms": 3000, "text": "い"},
        {**base, "start_ms": 2500, "end_ms": 3500, "text": "う", "quality_flags": []},
    ]
    flagged = reflag_after_retime(cues)
    assert flagged[0]["quality_flags"] == ["low_logprob"]
    assert "overlap" in flagged[1]["quality_flags"] and "overlap" in flagged[2]["quality_flags"]
    assert cues[0]["quality_flags"] == ["overlap", "low_logprob"]  # 入力は変えない
    # 時刻を替えた cue の長さ依存の印は付け直し、替えなかった cue の印はそのまま
    long_cue = {**base, "start_ms": 0, "end_ms": 20000, "quality_flags": ["unaligned_long"], "timing_aligner": "x"}
    kept = {**base, "start_ms": 30000, "end_ms": 31000, "quality_flags": ["idle_gap"]}
    result = reflag_after_retime([long_cue, kept])
    assert "sparse_span" in result[0]["quality_flags"] and "unaligned_long" not in result[0]["quality_flags"]
    assert result[1]["quality_flags"] == ["idle_gap"]


def test_failed_chunk_keeps_current_time_for_its_cues_only():
    rows = speech_realign.chunk_rows(CUES, [[0.5, 3.5], [4.5, 6.5]])
    rows[0]["words"] = []  # 区間の整列に失敗
    rows[1]["words"] = [["ありがとう", 0.7, 1.7]]
    retimed, counts = speech_realign.retime(CUES, rows)
    assert retimed[0] == CUES[0]
    assert retimed[1]["start_ms"] == 5200
    assert counts["kept_current_time"] == 1 and counts["retimed"] == 1


def test_unplaced_edge_letters_keep_current_time_and_short_end_is_floored():
    cue = _cue(1000, 1050, "あい", [[1000, 1050, "あい"]])
    rows = speech_realign.chunk_rows([cue], [[0.0, 2.0]])
    rows[0]["words"] = [["あ", 1.0, 1.0]]  # 先頭だけに時刻が付き、末尾の文字には付かない
    assert speech_realign.retime([cue], rows)[0] == [cue]
    rows[0]["words"] = [["あい", 1.0, 1.02]]
    retimed, counts = speech_realign.retime([cue], rows)
    assert (retimed[0]["start_ms"], retimed[0]["end_ms"]) == (1000, 1100) and counts["floored_end"] == 1


def test_alignment_model_is_pinned_apache_and_hash_checked():
    meta = ALLOWED_MODELS[ALIGN_MODEL]
    assert meta["repo_id"] == "CohereLabs/cohere-transcribe-2.0" and meta["purpose"] == "alignment"
    assert len(meta["pinned_revision"]) == 40
    assert set(meta["sha256"]) == set(meta["required_files"])


# --- 製品への組み込み（子プロセスは起動しない） ----------------------------------------------

def _pipeline(*, ready=True, env=True, monkeypatch=None):
    pipe = SubtitlePipeline.__new__(SubtitlePipeline)
    pipe.models = SimpleNamespace(is_ready=lambda name: ready and name == ALIGN_MODEL, model_path=lambda n: Path(n))
    if monkeypatch is not None:
        monkeypatch.setattr(speech_realign, "environment_ready", lambda: env)
    return pipe


def _skip(*, device, monkeypatch, ready=True, env=True):
    monkeypatch.setattr(speech_realign, "environment_ready", lambda: env)
    models = SimpleNamespace(is_ready=lambda name: ready and name == ALIGN_MODEL)
    return subtitles._alignment_skip_reason(models, device)


def test_skip_when_not_prepared_or_cpu(monkeypatch):
    assert _skip(env=False, monkeypatch=monkeypatch, device="cuda")
    assert _skip(ready=False, monkeypatch=monkeypatch, device="cuda")
    assert _skip(monkeypatch=monkeypatch, device="cpu")
    assert _skip(monkeypatch=monkeypatch, device="cuda") is None
    assert subtitles._alignment_skip_reason(None, "cuda")


def test_align_cue_times_applies_words_from_child(monkeypatch):
    pipe = _pipeline(monkeypatch=monkeypatch)
    answers = [[["おは", 0.6, 1.0], ["よう", 1.0, 1.8]], [["ありがとう", 0.7, 1.7]]]
    monkeypatch.setattr(pipe, "_run_align_child", lambda *_a: {"chunks": [{"words": w} for w in answers]}, raising=False)
    result = pipe._align_cue_times(Path("a.wav"), CUES, [[0.5, 3.5], [4.5, 6.5]], "seg", threading.Event(), 10.0)
    assert [(c["start_ms"], c["end_ms"]) for c in result] == [(1100, 2300), (5200, 6200)]


def test_align_cue_times_falls_back_to_current_times_on_any_failure(monkeypatch):
    pipe = _pipeline(monkeypatch=monkeypatch)

    def boom(*_args):
        raise RuntimeError("child failed")

    monkeypatch.setattr(pipe, "_run_align_child", boom, raising=False)
    assert pipe._align_cue_times(Path("a.wav"), CUES, [[0.5, 3.5], [4.5, 6.5]], "seg", threading.Event(), 10.0) == CUES
    # 区間が取れない・本文が空のときも、子を起動せず今の時刻のまま
    assert pipe._align_cue_times(Path("a.wav"), CUES, None, "seg", threading.Event(), 10.0) == CUES
    assert pipe._align_cue_times(Path("a.wav"), CUES, [], "seg", threading.Event(), 10.0) == CUES


def test_align_cue_times_propagates_halt_without_fallback(monkeypatch):
    import pytest

    from live_recorder_windows.media import MediaInterrupted

    pipe = _pipeline(monkeypatch=monkeypatch)
    halt = threading.Event()
    halt.set()
    with pytest.raises(MediaInterrupted):
        pipe._align_cue_times(Path("a.wav"), CUES, [[0.5, 3.5], [4.5, 6.5]], "seg", halt, 10.0)

    active = threading.Event()

    def interrupt_child(*_args):
        active.set()
        raise MediaInterrupted("停止要求により字幕の時刻合わせを中断しました")

    monkeypatch.setattr(pipe, "_run_align_child", interrupt_child, raising=False)
    with pytest.raises(MediaInterrupted):
        pipe._align_cue_times(Path("a.wav"), CUES, [[0.5, 3.5], [4.5, 6.5]], "seg", active, 10.0)


def test_align_language_passed_and_blank_language_skipped(monkeypatch):
    from live_recorder_windows import align_worker

    monkeypatch.setattr(speech_realign, "environment_ready", lambda: True)
    models = SimpleNamespace(is_ready=lambda name: name == ALIGN_MODEL)
    assert subtitles._alignment_skip_reason(models, "cuda", "")
    assert subtitles._alignment_skip_reason(models, "cuda", "auto")
    assert subtitles._alignment_skip_reason(models, "cuda", "en") is None

    seen: list[tuple[str, str]] = []

    class FakeInputs(dict):
        def to(self, *_a, **_k):
            return self

    class FakeProcessor:
        def apply_transcription_request(self, _audio, *, language):
            seen.append(("req", language))
            return FakeInputs(input_features="f", attention_mask="m", audio_chunk_index=[0])

        def align_word_timestamps(self, _texts, _logits, _mask, *, language, audio_chunk_index):
            seen.append(("align", language))
            return [{"chunks": [{"text": "hello", "timestamp": [0.1, 0.5]}]}]

    class FakeTorch:
        def inference_mode(self):
            from contextlib import nullcontext
            return nullcontext()

    fake_model = SimpleNamespace(
        device="cuda", dtype="bf16",
        model=SimpleNamespace(encoder=lambda *_a, **_k: "enc"),
        get_alignment_logits=lambda *_a, **_k: "logits",
    )
    out = align_worker.align_chunk(FakeTorch(), FakeProcessor(), fake_model, [0.0], "hello", language="en")
    assert out == [["hello", 0.1, 0.5]]
    assert seen == [("req", "en"), ("align", "en")]


def test_nfkc_word_level_matches_halfwidth_dakuten():
    # 半角カナ＋濁点（ｶﾞ）でも語単位 NFKC により haystack と needle が一致する。
    cue = _cue(1000, 3000, "ｶﾞﾁ", [[1000, 2000, "ｶﾞ"], [2000, 3000, "ﾁ"]])
    rows = speech_realign.chunk_rows([cue], [[0.0, 4.0]])
    rows[0]["words"] = [["ガチ", 1.2, 2.4]]
    retimed, counts = speech_realign.retime([cue], rows)
    assert counts["retimed"] == 1
    assert (retimed[0]["start_ms"], retimed[0]["end_ms"]) == (1200, 2400)


