"""崩壊区間の救済、窓内の跨cue反復、長い空きの分割、定型句、拡張ASSの全区間への案内（要求§7.9・§7.10）。合成データのみ。"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from live_recorder_windows import speech_worker as worker
from live_recorder_windows.database import segments
from live_recorder_windows.extended_ass_audio import reasr_rejection_reason
from live_recorder_windows.speech_quality import (
    RetryRegion,
    SpeechCue,
    SpeechWord,
    accept_retry,
    asr_uncertain,
    is_video_thanks,
    keep_stable,
    protect_retry,
    refine_cue_times,
    review_marks,
    tighten_idle_gaps,
)
from live_recorder_windows.subtitles import extended_ass_coverage
from test_extended_ass_multi_segment import SEG1, SEG2, SID, _add_segment
from test_extended_ass_stage3 import _make_service, _seed_recording

_LOOP = "海外で撮影してるの?"


def _cue(start, end, text, **kwargs):
    kwargs.setdefault("avg_logprob", -0.2)
    return SpeechCue(start=start, end=end, text=text, **kwargs)


def _words(*triples):
    return tuple(SpeechWord(*item) for item in triples)


def _window_cue(start, end, text, window, ratio=2.39, **kwargs):
    """認識窓の番号と、窓で共有する圧縮率を持つ区切り。"""
    return _cue(start, end, text, window=window, compression_ratio=ratio, **kwargs)


# --- 同じ窓の跨cue反復 ------------------------------------------------------

def test_same_window_repeats_are_dropped_even_with_other_text_between():
    raw = [
        _window_cue(0.0, 1.0, _LOOP, 100), _window_cue(1.0, 2.0, "別の発話です", 100),
        _window_cue(2.0, 3.0, _LOOP, 100), _window_cue(3.0, 4.0, "また別の発話", 100),
        _window_cue(4.0, 5.0, "海外で撮影してるの？", 100),  # 全角の疑問符も同じ本文
        _window_cue(40.0, 41.0, _LOOP, 3000),  # 別の窓は数えない
    ]
    kept, counts = keep_stable(raw)
    assert counts == {"window_repeat": 2}
    assert [c.text for c in kept] == [_LOOP, "別の発話です", "また別の発話", _LOOP]
    assert [c.flags for c in kept] == [("window_repeat",), (), (), ()]
    cue = refine_cue_times(kept, ())[0]
    assert "window_repeat" in cue["quality_flags"] and "anomaly" in review_marks(cue)


def test_twice_or_unknown_window_is_not_a_window_repeat():
    twice = [_window_cue(0.0, 1.0, _LOOP, 1), _window_cue(2.0, 3.0, "あいだ", 1), _window_cue(4.0, 5.0, _LOOP, 1)]
    unknown = [_cue(i * 2.0, i * 2.0 + 1.0, "そうだね", compression_ratio=2.39) for i in range(3)]
    assert keep_stable(twice)[1] == {} and keep_stable(unknown)[1] == {}


def test_repeats_in_a_low_compression_window_are_kept_as_spoken():
    def cues(ratio):  # ギフトへのお礼のように、別の発話を挟んで同じ本文を3回言う
        texts = ["ありがとう", "バラをくれた", "ありがとう", "ハートも来た", "ありがとう"]
        return [_window_cue(i * 2.0, i * 2.0 + 1.0, t, 1, ratio) for i, t in enumerate(texts)]

    kept, counts = keep_stable(cues(1.4))
    assert counts == {} and len(kept) == 5 and not any(c.flags for c in kept)
    kept, counts = keep_stable(cues(2.39))
    assert counts == {"window_repeat": 2} and [c.text for c in kept] == ["ありがとう", "バラをくれた", "ハートも来た"]
    assert [c.flags for c in kept] == [("window_repeat",), (), ()]


def test_window_repeat_keeps_short_interjections_unless_silent():
    def cues(no_speech):
        texts = ["うん", "えっと", "うん", "はい", "うん"]
        return [_window_cue(i * 2.0, i * 2.0 + 1.0, t, 1, no_speech_prob=no_speech) for i, t in enumerate(texts)]

    assert keep_stable(cues(0.1))[1] == {}
    kept, counts = keep_stable(cues(0.7))
    assert counts == {"window_repeat": 2} and [c.text for c in kept] == ["うん", "えっと", "はい"]


# --- 定型句 -----------------------------------------------------------------

def test_video_thanks_needs_silence_or_low_score():
    phrase = "私たちのビデオをご覧いただきありがとうございます。"
    assert keep_stable([_cue(0, 2, phrase, no_speech_prob=0.55, avg_logprob=-0.98)]) == (
        [], {"stock_phrase_low_logprob": 1},
    )
    assert keep_stable([_cue(0, 2, phrase, no_speech_prob=0.7)]) == ([], {"stock_phrase_no_speech": 1})
    # 実際の挨拶は守る：スコアが高い定型句、ほかの本文を含む発話、視聴の挨拶（低スコアだけでは除外しない）。
    for text, score in (
        (phrase, -0.5), ("このビデオをご覧いただきありがとうございます今日は海に来ました", -0.9),
        ("ご視聴ありがとうございます", -0.9), ("配信をご覧いただきありがとうございます", -0.9),
    ):
        assert keep_stable([_cue(0, 2, text, no_speech_prob=0.5, avg_logprob=score)])[1] == {}
    assert reasr_rejection_reason(
        text=phrase, start_ms=0, end_ms=3000, avg_logprob=-0.2, no_speech_prob=0.05, compression_ratio=1.0,
        standard_cues=[],
    ) == "stock_phrase"


@pytest.mark.parametrize("text", [
    "この動画を見てくれてありがとう!",
    "動画を見てくれてありがとうございました",
    "最後まで動画を見ていただいてありがとうございます",
    "私たちのビデオをご覧いただきありがとうございます。",
    "今日の動画を最後まで見て頂きまして本当にありがとうございました",
])
def test_video_thanks_matches_video_closings(text):
    assert is_video_thanks(text)


@pytest.mark.parametrize("text", [
    "見てくれてありがとう",
    "見てくれた皆さんもありがとうございました",
    "来てくれてありがとう",
    "動画を見てくれてありがとう今日は海に来ました",
    "動画を見てくれてうれしい",
])
def test_video_thanks_keeps_what_the_streamer_says(text):
    assert not is_video_thanks(text)


# --- 認識し直し -------------------------------------------------------------

def test_retry_drops_only_the_broken_pieces():
    region = RetryRegion(0.0, 12.0, "dropped", (0,))
    good = _cue(0.0, 3.0, "聞こえた言葉です", compression_ratio=3.0)  # 窓の圧縮率が高くても片だけなら正常
    silent = _cue(3.0, 6.0, "無音らしい片", no_speech_prob=0.9)
    weak = _cue(6.0, 9.0, "弱すぎる片", avg_logprob=-1.3)
    loop = _cue(9.0, 12.0, _LOOP * 4, compression_ratio=3.0)  # 語時刻が無いので残せない
    assert accept_retry(region, [], [good, silent, weak, loop]) == ([good], [])


def test_retry_dedupes_window_repeats_only_in_a_high_compression_window():
    def pieces(ratio):
        texts = ["バラをくれた人へ", "次の話をします", "バラをくれた人へ", "そのあとの話です", "バラをくれた人へ"]
        return [_window_cue(i * 2.0, i * 2.0 + 1.0, t, 0, ratio) for i, t in enumerate(texts)]

    region = RetryRegion(0.0, 10.0, "no_text")
    low = pieces(1.4)
    assert accept_retry(region, [], low) == (low, [])
    accepted, _ = accept_retry(region, [], pieces(2.39))
    assert [c.text for c in accepted] == ["バラをくれた人へ", "次の話をします", "そのあとの話です"]
    assert accepted[0].flags == ("window_repeat",)


def test_retry_keeps_the_text_before_a_loop_at_a_word_boundary():
    words = _words(("今日は", 1.0, 1.5), ("いい天気ですね", 1.6, 2.4), *[(_LOOP, 3.0 + i, 3.8 + i) for i in range(4)])
    looping = _cue(1.0, 7.0, "今日はいい天気ですね" + _LOOP * 4, compression_ratio=3.1, words=words)
    accepted, removed = accept_retry(RetryRegion(0.0, 8.0, "dropped", (0,)), [], [looping])
    assert removed == []
    assert [(c.text, c.start, c.end, c.words) for c in accepted] == [("今日はいい天気ですね", 1.0, 2.4, words[:2])]
    # 手前が短すぎる（4文字未満）ときと、語時刻が本文と合わないときは残さない。
    short = _cue(1.0, 7.0, "あの" + _LOOP * 4, words=_words(("あの", 1.0, 1.5), (_LOOP * 4, 2.0, 7.0)))
    unmatched = _cue(1.0, 7.0, looping.text, words=words[:2])
    assert accept_retry(RetryRegion(0.0, 8.0, "no_text"), [], [short, unmatched]) == ([], [])


def test_retry_keeps_originals_that_the_accepted_pieces_do_not_cover():
    first = _cue(0.0, 4.0, "あいうえおかきくけこ", avg_logprob=-1.2, segment=0)
    second = _cue(8.0, 12.0, "さしすせそたちつてと", avg_logprob=-1.2, segment=1)
    region = RetryRegion(0.0, 12.0, "low_confidence", (0, 1))
    better = _cue(0.0, 4.0, "あいうえおかきくけこさ", avg_logprob=-0.3)
    broken = _cue(8.0, 12.0, "こわれた片", no_speech_prob=0.9)
    # 後半の片が落ちたので、後半の元の発話は残す。
    assert accept_retry(region, [first, second], [better, broken]) == ([better], [first])
    assert accept_retry(region, [first, second], [broken]) == ([], [])


def test_retry_overlap_tolerance_in_a_gap():
    region = RetryRegion(0, 4, "no_text")
    neighbor = _cue(2, 4, "先に採用した発話", segment=7)
    edge = _cue(1, 2.020, "境界の言葉")
    conflict = _cue(1, 2.021, "重なる言葉")
    assert protect_retry(region, [neighbor], [edge], []) == ([edge], [])
    assert protect_retry(region, [neighbor], [conflict], []) == ([], [])


def test_retry_rechecks_coverage_and_quality_after_removing_conflicts():
    region = RetryRegion(0, 3, "low_confidence", (0, 1))
    originals = [_cue(i, i + 1, "元の発話です", segment=i, avg_logprob=-0.8) for i in range(2)]
    kept = [*originals, _cue(2, 3, "隣の発話", segment=2)]
    tail = _cue(1, 2.3, "隣まで入った末尾")
    for pieces in (
        [_cue(0, 1.2, "残す末尾と衝突")],
        [_cue(0, 0.3, "重なる"), _cue(0.1, 0.4, "二つの片")],
        [_cue(0, 1, "改善幅が小さい", avg_logprob=-0.75)],
        [_cue(0, 1, "短い")],
    ):
        assert protect_retry(region, kept, [*pieces, tail], originals) == ([], [])


@pytest.mark.parametrize("partial", [True, False])
def test_worker_retry_protects_neighbor_and_aligned_words(monkeypatch, partial):
    # 元の末尾が隣の発話に食い込むため、再認識窓も隣の開始を越える。
    raw = [
        _cue(0, 1, "最初の発話", segment=0, avg_logprob=-0.8),
        _cue(1, 2.2, "元の末尾", segment=1, avg_logprob=-0.8),
        _cue(2, 3, "隣の発話", segment=2),
    ]
    aligned = [_words((cue.text, cue.start, min(cue.end, cue.segment + 1))) for cue in raw]
    before = aligned.copy()

    class Model:
        def transcribe(self, window, **options):
            parts = [(0, 1, "改善した発話"), (1, 2.2, "隣と重なる末尾")] if partial else [(0, 2.7, "全体が隣と重なる発話")]
            return [SimpleNamespace(
                start=a, end=b, text=text, avg_logprob=-0.2, no_speech_prob=0.1, compression_ratio=1.0, seek=0,
            ) for a, b, text in parts], None

    def align(model, window, segments, language, clips):
        return [[dict(word=s.text, start=s.start, end=s.end)] for s in segments]

    monkeypatch.setattr(worker, "_seed_sampling", lambda: None)
    monkeypatch.setattr(worker, "_align_words", align)
    kept, stats = worker._retry_regions(
        Model(), np.zeros(16000 * 3, dtype=np.float32), "ja", {}, [(0, 3)], raw, raw.copy(), aligned, True,
    )
    assert (stats["attempts"], stats["rejected"], stats["replaced"]) == ((1, 1, 1) if partial else (2, 2, 0))
    assert aligned[1:3] == before[1:3]
    assert aligned[0] == (() if partial else before[0])
    cues = refine_cue_times(kept, tuple(word for group in aligned for word in group), [(0, 3)])
    assert [c["text"] for c in cues] == ["改善した発話" if partial else "最初の発話", "元の末尾", "隣の発話"]
    assert [(c["start_ms"], c["end_ms"]) for c in cues] == [(0, 1000), (1000, 2000), (2000, 3000)]


@pytest.mark.parametrize("budget, expired, resumed", [(4, False, False), (6, True, False), (6, False, True)])
def test_boundary_rejection_defers_only_remaining_attempts(monkeypatch, budget, expired, resumed):
    from live_recorder_windows import speech_quality

    regions = [RetryRegion(0, 2, "low_confidence", (0,)), RetryRegion(3, 5, "no_text"), RetryRegion(6, 8, "no_text")]
    monkeypatch.setattr(speech_quality, "retry_regions", lambda *args: regions)
    monkeypatch.setattr(worker, "RETRY_MAX_AUDIO_SECONDS", budget)
    monkeypatch.setattr(worker, "RETRY_MAX_REGIONS", 2)
    monkeypatch.setattr(worker, "_seed_sampling", lambda: None)
    first = _cue(0, 1, "元の発話", avg_logprob=-0.8, segment=0)
    neighbor = _cue(1, 2, "残す隣の発話", segment=1)
    calls = []

    def clock():
        return worker.RETRY_MAX_SECONDS + 1 if expired and len(calls) >= 2 else 0

    monkeypatch.setattr(worker, "time", SimpleNamespace(perf_counter=clock))

    class Model:
        def transcribe(self, window, **options):
            calls.append((int(window[-1]), window.size))
            lead = 0.5 if window.size > 32000 else 0
            return [SimpleNamespace(
                start=lead, end=1.5, text="修正した発話" if lead else "認識した発話",
                avg_logprob=-0.2, no_speech_prob=0.1, compression_ratio=1.0, seek=0,
            )], None

    audio = np.repeat(np.arange(8, dtype=np.float32), 16000)
    kept, stats = worker._retry_regions(
        Model(), audio, "ja", {}, None, [first, neighbor], [first, neighbor], [(), ()], False,
    )
    assert calls == [(1, 32000), (4, 32000)] + ([(1, 40000)] if resumed else [])
    assert stats["attempted"] == 2 and stats["attempts"] == len(calls)
    assert stats["audio_ms"] == len(calls) * 2000 and stats["rejected"] == 1
    assert stats["added"] == 1 and stats["replaced"] == int(resumed)
    assert [v.text for v in kept] == ["修正した発話" if resumed else "元の発話", neighbor.text, "認識した発話"]


def test_worker_retry_shifts_the_window_and_salvages_before_the_loop(monkeypatch):
    calls = []

    class _Model:
        def transcribe(self, window, **options):
            calls.append((window.size, options.get("temperature"), options.get("repetition_penalty")))
            if len(calls) < 3:  # 無音なし・無音付きのどちらも何も採れない
                return [SimpleNamespace(
                    start=0.5, end=3.0, text="無音の片", avg_logprob=-0.2, no_speech_prob=0.9, compression_ratio=1.0,
                    seek=0,
                )], None
            return [SimpleNamespace(
                start=0.0, end=6.0, text="今日はいい天気ですね" + _LOOP * 4, avg_logprob=-0.2, no_speech_prob=0.1,
                compression_ratio=3.0, seek=0,
            )], None

    def align(_model, _window, segs, _language, _clips):
        if "今日" not in segs[0].text:
            return [[]]
        words = [("今日は", 0.5, 1.0), ("いい天気ですね", 1.0, 2.0), *[(_LOOP, 2.0 + i, 3.0 + i) for i in range(4)]]
        return [[{"word": w, "start": a, "end": z} for w, a, z in words]]

    monkeypatch.setattr(worker, "_align_words", align)
    monkeypatch.setattr(worker, "_seed_sampling", lambda: None)
    raw = [_cue(2.0, 10.0, "こわれた区切り" * 5, compression_ratio=3.0, segment=0)]
    aligned = [(SpeechWord("こわれた", 2.0, 3.0),)]
    kept, stats = worker._retry_regions(
        _Model(), np.zeros(16_000 * 20, dtype=np.float32), "ja", {}, [(1.0, 12.0)], raw, [], aligned, True,
    )
    # 窓は1〜12秒（11秒）。無音なし、先頭へ無音0.5秒、無音なしで温度を上げる、の順に試す。
    assert [(size, penalty) for size, _t, penalty in calls] == [
        (16_000 * 11, 1.1), (16_000 * 11 + 8_000, 1.1), (16_000 * 11, 1.1),
    ]
    assert calls[2][1] == (0.4, 0.6, 0.8) and calls[0][1] == calls[1][1] != calls[2][1]
    [cue] = kept
    assert cue.text == "今日はいい天気ですね" and (cue.start, cue.end) == (1.0, 3.0)
    assert aligned[0] == () and aligned[cue.segment] == cue.words and cue.words[0].start == 1.5
    assert (stats["attempted"], stats["attempts"], stats["added"], stats["salvaged"]) == (1, 3, 1, 1)
    assert stats["audio_ms"] == 33_000


@pytest.mark.parametrize("succeeds_on", [2, None])
def test_worker_retry_adds_lead_only_after_the_plain_window_fails(monkeypatch, succeeds_on):
    calls = []

    class _Model:
        def transcribe(self, window, **options):
            calls.append((window.size, options.get("temperature")))
            silent = 0.1 if len(calls) == succeeds_on else 0.9
            return [SimpleNamespace(
                start=1.0, end=3.0, text="聞き直した本文", avg_logprob=-0.2, no_speech_prob=silent,
                compression_ratio=1.0, seek=0,
            )], None

    monkeypatch.setattr(worker, "_seed_sampling", lambda: None)
    good = _cue(0.0, 2.0, "よい発話", segment=0)
    last = _cue(8.0, 9.0, "よい二", segment=1)
    kept, stats = worker._retry_regions(
        _Model(), np.zeros(16_000 * 20, dtype=np.float32), "ja", {}, [(0.0, 9.0)], [good, last], [good, last],
        [(), ()], False,
    )
    # 本文の無い空き（2〜8秒）は、何も採れなくても温度の試行をしない。
    assert [size for size, _t in calls] == [16_000 * 6, 16_000 * 6 + 8_000]
    assert calls[0][1] == calls[1][1] and stats["attempts"] == 2
    # 先頭に足した無音0.5秒の分は、区切りの時刻から引く。
    added = [(cue.start, cue.end) for cue in kept if cue.text == "聞き直した本文"]
    assert added == ([(2.5, 4.5)] if succeeds_on else [])


# --- 長い空きをまたぐcue ------------------------------------------------------

def _stored(start_ms, end_ms, text, words, **extra):
    return {
        "start_ms": start_ms, "end_ms": end_ms, "text": text, "words": words, "timing_source": "word_alignment",
        "quality_flags": ["idle_gap"], "avg_logprob": -0.2, "no_speech_prob": 0.1, **extra,
    }


def test_idle_gap_splits_the_text_at_word_boundaries_and_trims_silent_edges():
    cue = _stored(1_000, 20_000, "こんにちは。元気ですか", [
        [5_000, 5_600, "こんにちは。"], [14_000, 15_000, "元気"], [15_000, 15_500, "ですか"],
    ])
    cues, changed = tighten_idle_gaps([cue])
    assert changed == 1
    assert [(c["text"], c["start_ms"], c["end_ms"]) for c in cues] == [
        ("こんにちは。", 5_000, 5_600), ("元気ですか", 14_000, 15_500),
    ]
    assert [c["words"] for c in cues] == [cue["words"][:1], cue["words"][1:]]
    assert all("idle_gap" not in c["quality_flags"] and not asr_uncertain(c) for c in cues)


def test_idle_gap_leaves_close_words_and_unmatched_text_alone():
    close = _stored(0, 4_000, "こんにちは", [[200, 1_000, "こん"], [3_000, 3_800, "にちは"]])
    # 語が本文の先頭に当たらないので縮めず、本文に無い語の後では分けない。
    unmatched = _stored(0, 14_000, "前の本文こんにちは", [[6_000, 7_000, "こんにちは"], [11_000, 12_000, "別の語"]])
    no_words = {"start_ms": 0, "end_ms": 14_000, "text": "語なし", "quality_flags": []}
    cues, changed = tighten_idle_gaps([close, unmatched, no_words])
    assert changed == 0 and cues == [close, unmatched, no_words]
    # 8秒を超えたまま残る、空きのあるcueは aq=unc の対象。
    assert asr_uncertain(unmatched) and not asr_uncertain(close)
    assert not asr_uncertain({**unmatched, "quality_flags": []})


def test_idle_gap_does_not_split_in_the_middle_of_a_phrase():
    cue = _stored(0, 17_000, "楽しみです", [[0, 1_000, "楽し"], [6_000, 7_000, "み"], [12_000, 17_000, "です"]])
    cues, changed = tighten_idle_gaps([cue])
    assert changed == 0 and cues == [cue]
    assert "idle_gap" in cues[0]["quality_flags"] and asr_uncertain(cues[0])


@pytest.mark.parametrize("text", [
    *(f"やっほー{mark}久しぶり" for mark in "。、！？!?…」』"), "やっほー 久しぶり", "やっほー　久しぶり",
])
def test_idle_gap_splits_after_a_phrase_break(text):
    head = text.removesuffix("久しぶり").strip()
    cue = _stored(0, 10_000, text, [[0, 1_000, head], [8_000, 10_000, "久しぶり"]])
    cues, changed = tighten_idle_gaps([cue])
    assert changed == 1
    assert [c["text"] for c in cues] == [head, "久しぶり"]


def test_idle_gap_splits_when_the_space_belongs_to_the_next_word():
    # 認識結果のように語の文字列が空白から始まる場合も、その空白で分ける。
    cue = _stored(0, 10_000, "やっほー 久しぶり", [[0, 1_000, "やっほー"], [8_000, 10_000, " 久しぶり"]])
    cues, changed = tighten_idle_gaps([cue])
    assert changed == 1 and [c["text"] for c in cues] == ["やっほー", "久しぶり"]


def test_idle_gap_trims_silent_edges_even_without_a_split():
    cue = _stored(0, 20_000, "楽しみです", [[5_000, 6_000, "楽し"], [11_000, 12_000, "みです"]])
    cues, changed = tighten_idle_gaps([cue])
    assert changed == 1
    assert [(c["text"], c["start_ms"], c["end_ms"]) for c in cues] == [("楽しみです", 5_000, 12_000)]
    assert cues[0]["words"] == cue["words"] and "idle_gap" in cues[0]["quality_flags"]


# --- 拡張ASSの全区間への案内 --------------------------------------------------

def _row(number, **kwargs):
    return {
        "id": f"s{number}", "segment_no": number, "state": "valid", "ass_path": None, "ass_kind": "standard",
        "ass_state": "completed", "ass_attempt_kind": "standard", "speech_state": "completed",
        "transcript_generation": "g", **kwargs,
    }


def test_extended_ass_coverage_lists_only_segments_that_can_be_generated():
    done = _row(1, ass_path="a.ass", ass_kind="extended", ass_attempt_kind="extended")
    rows = [done, _row(2), _row(3, speech_state="empty"), _row(4, transcript_generation=None), _row(5, state="invalid")]
    assert extended_ass_coverage(rows) == {
        "generated": [{"id": "s1", "segment_no": 1}], "missing": [{"id": "s2", "segment_no": 2}],
    }
    running = _row(2, ass_attempt_kind="extended", ass_state="running")
    assert extended_ass_coverage([done, running])["missing"] == []


def test_recording_pages_point_out_segments_without_extended_ass(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18341)
    try:
        video, _generation = _seed_recording(engine, recording, session_id=SID, segment_id=SEG1)
        _add_segment(engine, recording, SEG2, 2)
        client = TestClient(service.app, base_url="http://127.0.0.1:18341")
        ext = f"/recordings/{SID}/timeline?mode=finish&step=ext&seg="
        status = f"/partials/timeline/{SID}?part=status&mode=finish&step=ext&seg="
        def only(no, tone=""):
            return f'<button type="button" class="btn{tone}" data-generate-extended-ass data-segment-no="{no}" disabled>区間{no}だけ</button>'

        def every(tone=""):
            return f'<button type="button" class="btn{tone}" data-generate-extended-ass data-all-segments disabled>全2区間を作成</button>'

        # どの区間にも無い間は、残っている案内は出さず、作成の主ボタンを全区間にする（説明の文は置かない）。
        assert "拡張ASSのない区間" not in client.get(f"/recordings/{SID}").text
        assert 'data-ext-recommend-all="1"' in client.get(status + SEG1).text
        page = client.get(ext + SEG1).text
        assert only(1) in page and every(" pri") in page
        assert "拡張ASSなし：" not in page

        with engine.begin() as connection:
            connection.execute(segments.update().where(segments.c.id == SEG1).values(
                ass_kind="extended", ass_path=str(video.with_suffix(".ass")),
            ))
        detail = client.get(f"/recordings/{SID}").text
        # 概要は「次の操作」で残りの区間を示し、仕上げるの拡張ASSの手順へ案内する（Z3）
        assert "区間2に拡張ASSがありません。区間1のサンプルで全2区間を作成できます。" in detail
        assert f'href="/recordings/{SID}/timeline?seg={SEG1}&amp;mode=finish&amp;step=ext">字幕で確認</a>' in detail
        assert f'href="/recordings/{SID}/timeline?seg={SEG2}&amp;mode=finish&amp;step=ext">拡張を作成</a>' in detail
        # 拡張ASSの手順で残りの区間を示す
        page = client.get(ext + SEG1).text
        assert "拡張ASSなし：区間2" in page and every(" pri") in page
        assert 'data-ext-recommend-all="1"' in client.get(status + SEG1).text
        # 残りが自区間だけのときは、全区間はすすめない（主ボタンは「区間2だけ」）。
        page = client.get(ext + SEG2).text
        assert only(2, " pri") in page and every() in page
        assert 'data-ext-recommend-all="0"' in client.get(status + SEG2).text
    finally:
        engine.dispose()
