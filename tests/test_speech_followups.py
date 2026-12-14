"""要確認の印、語時刻の利用、相づちの保持、積み上げ表示、レーン短縮、再認識（要求§7.9・§7.10）。合成データのみ。"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from live_recorder_windows import speech_worker as worker
from live_recorder_windows.ass_layout import split_speech, word_breaks, wrap_ass_text
from live_recorder_windows.extended_ass_audio import (
    find_unrecognized_candidates,
    is_repetition_loop_text,
    reasr_rejection_reason,
)
from live_recorder_windows.extended_ass_render import ExtendedSpeechEvent, render_extended_ass
from live_recorder_windows.extended_ass_view import filter_events, parse_extended_ass
from live_recorder_windows.speech_quality import (
    RetryRegion,
    SpeechCue,
    SpeechWord,
    accept_retry,
    asr_uncertain,
    keep_stable,
    looks_repetitive,
    quality_counts,
    refine_cue_times,
    retry_regions,
    review_marks,
)
from live_recorder_windows.subtitles import render_ass
from test_ass_wrap import _CFG, _dialogues, _meta


def _cue(start, end, text, **kwargs):
    kwargs.setdefault("avg_logprob", -0.2)
    return SpeechCue(start=start, end=end, text=text, **kwargs)


def test_review_marks_and_uncertainty_reasons():
    good = {"start_ms": 0, "end_ms": 2000, "avg_logprob": -0.2, "no_speech_prob": 0.1, "timing_source": "word_alignment"}
    assert review_marks(good) == [] and asr_uncertain(good) is False
    bad = {
        "start_ms": 0, "end_ms": 12_000, "avg_logprob": -1.4, "no_speech_prob": 0.8,
        "timing_source": "segment", "quality_flags": ["unaligned_long"],
    }
    assert review_marks(bad) == ["low_confidence", "unaligned", "no_speech", "anomaly"]
    assert asr_uncertain(bad) is True
    # しきい値：認識スコア -0.5 未満、または 無音確率 0.6 以上かつ認識スコア -0.3 未満。
    assert asr_uncertain({**good, "avg_logprob": -0.45}) is False
    assert asr_uncertain({**good, "avg_logprob": -0.55}) is True
    assert asr_uncertain({**good, "no_speech_prob": 0.7}) is False
    assert asr_uncertain({**good, "no_speech_prob": 0.7, "avg_logprob": -0.35}) is True
    # 語時刻に合わせられなくても短い発話は、認識結果の異常とはしない。
    assert asr_uncertain({**good, "timing_source": "segment"}) is False
    assert asr_uncertain({**good, "end_ms": 12_000, "timing_source": "segment"}) is True


def test_extended_ass_score_is_parsed_and_review_filter_selects_it():
    raw = render_extended_ass(
        meta=_meta(),
        speech_events=[
            ExtendedSpeechEvent(event_id="E0001", start_ms=0, end_ms=1000, text="あ", standard_cue_id=1,
                                asr_avg_logprob=-1.25),
            ExtendedSpeechEvent(event_id="E0002", start_ms=2000, end_ms=3000, text="い", standard_cue_id=2,
                                asr_avg_logprob=-0.1, asr_quality="uncertain"),
            ExtendedSpeechEvent(event_id="E0003", start_ms=4000, end_ms=5000, text="う", standard_cue_id=3),
        ],
        note_events=[], comment_events=[], width=1920, height=1080, ass_settings=_CFG,
    )
    events = parse_extended_ass(raw.decode("utf-8-sig"))["events"]
    assert [e["asr_logprob"] for e in events] == [-1.25, -0.1, None]
    events[0]["review"] = ["low_confidence"]
    assert [e["body"] for e in filter_events(events, tag="review")] == ["あ", "い"]
    assert [e["body"] for e in filter_events(events, tag="low_confidence")] == ["あ"]
    assert [e["body"] for e in filter_events(events, tag="asr_uncertain")] == ["い"]


# --- 語時刻の改行・分割 ----------------------------------------------------------

_WORDS = [[0, 500, "きょうは"], [500, 900, "いい"], [900, 1300, "てんき"], [3000, 3500, "あしたは"], [3500, 4200, "どうかな"]]
_TEXT = "きょうはいいてんきあしたはどうかな"


def test_word_breaks_mark_pauses_and_reject_mismatched_words():
    breaks = word_breaks(_TEXT, _WORDS)
    assert breaks == {4: (500, False), 6: (900, False), 9: (3000, True), 13: (3500, False)}
    assert word_breaks("まったく別の本文になっています", _WORDS) is None
    assert word_breaks(_TEXT, None) is None


def test_split_switches_at_word_times_and_prefers_the_pause():
    breaks = word_breaks(_TEXT, _WORDS)
    lines = wrap_ass_text(_TEXT, 10.0, 1, breaks)
    assert [text for text, _ in lines] == ["きょうはいいてんき", "あしたはどうかな"]
    assert [(s, e) for s, e, _ in split_speech(lines, 1, 0, 500, breaks)] == [(0, 300), (300, 500)]
    # 語時刻が無ければ文字数に比例させる。
    assert [(s, e) for s, e, _ in split_speech(lines, 1, 0, 500)] == [(0, 264), (264, 500)]


def test_normal_and_extended_ass_use_the_word_times_without_moving_the_event():
    cue = {"start_ms": 0, "end_ms": 5000, "text": _TEXT, "words": _WORDS}
    raw, _ = render_ass(
        speech_cues=[cue], comment_cues=[], duration_ms=10_000, width=500, height=300,
        ass_settings={**_CFG, "speech_font_size": 250},
    )
    rows = _dialogues(raw, "Speech")
    starts = {row[1] for row in rows}
    assert len(rows) >= 2 and starts - {"0:00:00.00"} <= {"0:00:00.50", "0:00:00.90", "0:00:03.00", "0:00:03.50"}
    raw = render_extended_ass(
        meta=_meta(),
        speech_events=[ExtendedSpeechEvent(event_id="E0001", start_ms=0, end_ms=5000, text=_TEXT,
                                           standard_cue_id=1, words=_WORDS)],
        note_events=[], comment_events=[], width=500, height=300, ass_settings={**_CFG, "speech_font_size": 250},
    )
    rows = _dialogues(raw, "Speech")
    assert rows[0][1] == "0:00:00.00" and rows[-1][2] == "0:00:05.00"
    assert {row[1] for row in rows} - {"0:00:00.00"} <= {"0:00:00.50", "0:00:00.90", "0:00:03.00", "0:00:03.50"}


# --- 語時刻への直接合わせ --------------------------------------------------------

def test_unmatched_cue_uses_its_own_words_with_bounded_edges():
    words = (SpeechWord("ちがう", 3.0, 3.4), SpeechWord("ひょうき", 3.4, 7.0))
    cue = _cue(2.8, 9.0, "本文と語が合わない", words=words)
    out = refine_cue_times([cue], words)
    # 開始は語の先頭、末尾は最後の語を1秒までに締めてから、区切りの終了へ最大1秒戻す。
    assert (out[0]["start_ms"], out[0]["end_ms"], out[0]["timing_source"]) == (3000, 5400, "word_direct")
    assert quality_counts(out)["word_direct"] == 1
    # 開始は区切りの開始より0.5秒を超えて前へ出さない。
    early = (SpeechWord("ちがう", 2.0, 4.0),)
    out = refine_cue_times([_cue(2.8, 4.0, "本文と語が合わない", words=early)], early)
    assert (out[0]["start_ms"], out[0]["timing_source"]) == (2300, "word_direct")


# --- 相づちの繰り返し ------------------------------------------------------------

def test_short_backchannel_repeats_are_kept_unless_silent_or_collapsed():
    backchannel = "うんうんうんうんうんうん"
    assert looks_repetitive(backchannel) is True
    assert looks_repetitive(backchannel, 0.1) is False
    assert looks_repetitive(backchannel, 0.6) is True
    assert looks_repetitive("うん" * 15, 0.1) is True  # 長く続く繰り返しは崩壊
    assert looks_repetitive("今日はいい天気です" * 3, 0.0) is True  # 3文字以上の単位は従来どおり
    kept, counts = keep_stable([_cue(0.0, 2.0, backchannel, no_speech_prob=0.1)])
    assert [c.text for c in kept] == [backchannel] and counts == {}
    kept, counts = keep_stable([_cue(0.0, 2.0, backchannel, no_speech_prob=0.7)])
    assert kept == [] and counts == {"char_loop": 1}
    assert is_repetition_loop_text(backchannel, 2000, 0.1) is False
    assert reasr_rejection_reason(
        text=backchannel, start_ms=0, end_ms=2000, no_speech_prob=0.1, avg_logprob=-0.3,
        compression_ratio=1.2, standard_cues=[],
    ) is None


# --- 積み上げ表示とコメントのレーン ----------------------------------------------

def test_later_overlapping_utterance_is_added_at_its_own_start():
    raw, _ = render_ass(
        speech_cues=[
            {"start_ms": 0, "end_ms": 3000, "text": "さきの発話"},
            {"start_ms": 2000, "end_ms": 5000, "text": "あとの発話"},
        ],
        comment_cues=[], duration_ms=20_000, width=1920, height=1080, ass_settings=_CFG,
    )
    assert [(r[1], r[2], r[9]) for r in _dialogues(raw, "Speech")] == [
        ("0:00:00.00", "0:00:02.00", "さきの発話"),
        ("0:00:02.00", "0:00:04.50", "さきの発話\\Nあとの発話"),
    ]


def test_full_lanes_shorten_the_oldest_comment_shown_two_seconds():
    comments = [{"start_ms": i * 100, "end_ms": i * 100 + 5000, "text": f"c{i}"} for i in range(8)]
    comments += [{"start_ms": 1500, "end_ms": 6500, "text": "早い"}, {"start_ms": 2000, "end_ms": 7000, "text": "新しい"}]
    raw, omitted = render_ass(
        speech_cues=[], comment_cues=comments, duration_ms=20_000, width=1920, height=1080, ass_settings=_CFG,
    )
    rows = {row[9]: row for row in _dialogues(raw, "Comment")}
    # 1.5秒の時点では2秒以上表示したコメントが無いので省略し、2.0秒では最も古い c0 を縮めて入れる。
    assert omitted == 1 and "早い" not in rows
    assert rows["c0"][2] == "0:00:02.00" and rows["新しい"][1] == "0:00:02.00"
    assert rows["新しい"][7] == rows["c0"][7]
    assert rows["c1"][2] == "0:00:05.10"


# --- 拡張ASSの未認識候補 ---------------------------------------------------------

def test_long_gap_inside_a_cue_becomes_a_candidate_by_word_spans():
    prob = np.ones(500, dtype=np.float32)  # 20msフレームで10秒
    cue = {"index": 1, "start_ms": 0, "end_ms": 10_000, "text": "はじめ おわり",
           "words": [[0, 1500, "はじめ"], [7000, 9500, "おわり"]]}
    whole = find_unrecognized_candidates(speech_prob=prob, frame_ms=20.0, standard_cues=[
        {k: v for k, v in cue.items() if k != "words"}], duration_ms=10_000)
    assert whole == []
    [found] = find_unrecognized_candidates(speech_prob=prob, frame_ms=20.0, standard_cues=[cue], duration_ms=10_000)
    assert (found["start_ms"], found["end_ms"], found["inside_cue"]) == (1500, 7000, True)
    assert found["pad_start_ms"] == 1500 and found["pad_end_ms"] == 7000
    kwargs = {"start_ms": 3000, "end_ms": 4000, "no_speech_prob": 0.1, "avg_logprob": -0.3,
              "compression_ratio": 1.0, "standard_cues": [cue]}
    assert reasr_rejection_reason(text="はじ", **kwargs) is None
    assert reasr_rejection_reason(text="はじ", inside_cue=True, **kwargs) == "duplicate_of_standard"


# --- 区切りを変えた認識し直し ----------------------------------------------------

def test_retry_regions_cover_dropped_weak_and_silent_ranges():
    good = [_cue(0.0, 2.0, "よい発話", segment=0)]
    # 反復で除外した6秒の区切りは、前後の採用発話の手前まで最大2秒広げた窓にする。
    broken = [*good, _cue(3.0, 9.0, "こわれた区切り", compression_ratio=3.0, segment=1), _cue(10.0, 12.0, "よい二", segment=2)]
    kept, _ = keep_stable(broken)
    assert retry_regions(broken, kept, [(0.0, 12.0)]) == [RetryRegion(2.0, 10.0, "dropped", (1,))]
    # 4秒に満たない崩壊は対象にしない。
    short = [*good, _cue(3.0, 6.0, "みじかい崩壊", compression_ratio=3.0, segment=1)]
    assert retry_regions(short, keep_stable(short)[0], [(0.0, 6.0)]) == []
    # 認識スコアが低く無音らしくない区切りは、前後の採用発話の間で窓を作る。
    weak = [*good, _cue(3.0, 4.0, "よわい", avg_logprob=-1.5, segment=1), _cue(5.0, 7.0, "よい二", segment=2)]
    assert retry_regions(weak, keep_stable(weak)[0], [(0.0, 7.0)]) == [RetryRegion(2.0, 5.0, "low_confidence", (1,))]
    # 声の区間で本文が出なかった3秒以上の空き。区間が無い（VADを使わない）ときは求めない。
    gap = [*good, _cue(8.0, 9.0, "よい二", segment=1)]
    assert retry_regions(gap, gap, [(0.0, 9.0)]) == [RetryRegion(2.0, 8.0, "no_text")]
    assert retry_regions(gap, gap, None) == []

def test_retry_is_accepted_only_when_better():
    replaced = [_cue(0.0, 4.0, "あいうえおかきくけこ", avg_logprob=-1.2)]
    region = RetryRegion(0.0, 4.0, "low_confidence", (0,))
    better = [_cue(0.0, 4.0, "あいうえおかきくけこさ", avg_logprob=-0.4)]
    assert accept_retry(region, replaced, better) == (better, replaced)
    nothing = ([], [])
    assert accept_retry(region, replaced, [_cue(0.0, 4.0, "あい", avg_logprob=-0.2)]) == nothing  # 短すぎる
    assert accept_retry(region, replaced, [_cue(0.0, 4.0, "あいうえおかきくけこ", avg_logprob=-1.3)]) == nothing
    # 改善が0.1未満なら置き換えず、0.1以上なら置き換える。
    weak = [_cue(0.0, 4.0, "あいうえおかきくけこ", avg_logprob=-0.9)]
    assert accept_retry(region, weak, [_cue(0.0, 4.0, "あいうえおかきくけこさ", avg_logprob=-0.81)]) == nothing
    enough = [_cue(0.0, 4.0, "あいうえおかきくけこさ", avg_logprob=-0.79)]
    assert accept_retry(region, weak, enough) == (enough, weak)
    silent = RetryRegion(0.0, 4.0, "no_text")
    assert accept_retry(silent, [], [_cue(0.0, 4.0, "ご視聴ありがとうございました")]) == nothing
    assert accept_retry(silent, [], [_cue(0.0, 4.0, "聞こえた言葉", avg_logprob=-0.9)]) == nothing
    looping = _cue(0.0, 4.0, "聞こえた言葉" * 4, compression_ratio=3.0)
    assert accept_retry(silent, [], [looping]) == nothing  # 語時刻が無ければ反復の手前も残せない
    assert accept_retry(silent, [], []) == nothing


def test_worker_retry_replaces_text_and_aligns_it_in_recording_time(monkeypatch):
    calls = []

    class _Model:
        def transcribe(self, window, **options):
            calls.append((window.size, options.get("vad_filter")))
            segment = SimpleNamespace(
                start=0.5, end=2.5, text="聞き直した本文", avg_logprob=-0.2, no_speech_prob=0.1, compression_ratio=1.1,
            )
            return [segment], None

    monkeypatch.setattr(worker, "_align_words", lambda *_: [[{"word": "聞き直した本文", "start": 0.6, "end": 2.4}]])
    monkeypatch.setattr(worker, "_seed_sampling", lambda: None)
    raw = [_cue(5.0, 8.0, "よわい本文です", avg_logprob=-1.5, segment=0)]
    aligned = [(SpeechWord("よわい", 5.0, 6.0),)]
    kept, stats = worker._retry_regions(
        _Model(), np.zeros(16_000 * 20, dtype=np.float32), "ja", {}, [(0.0, 10.0)], raw, list(raw), aligned, True,
    )
    assert [c.text for c in kept] == ["聞き直した本文"]
    # 1回目（手前の空きとまとめた0〜10秒の窓、無音を足さない）で採れたら、2回目はしない。
    assert calls == [(16_000 * 10, False)] and (stats["attempts"], stats["replaced"]) == (1, 1)
    # 無音を足さないので、区切りと語の時刻は窓の開始を足すだけ。
    assert kept[0].start == 0.5
    assert aligned[0] == () and abs(aligned[kept[0].segment][0].start - 0.6) < 1e-9
    monkeypatch.setattr(worker, "RETRY_MAX_REGIONS", 0)
    kept, stats = worker._retry_regions(
        _Model(), np.zeros(16_000 * 20, dtype=np.float32), "ja", {}, [(0.0, 10.0)], raw, list(raw), [()], True,
    )
    assert [c.text for c in kept] == ["よわい本文です"] and stats["attempted"] == 0
