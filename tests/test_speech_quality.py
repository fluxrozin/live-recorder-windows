"""語時刻補正、品質フラグ、媒体外cue、音声抽出、再生成の公開判定。"""

from __future__ import annotations

from live_recorder_windows.media import av_skew_ms, finite_seconds, speech_audio_filter
from live_recorder_windows.speech_quality import SpeechCue, SpeechWord, collect_speech_words, refine_cue_times
from live_recorder_windows.subtitles import render_speech_srt


def _cue(start: float, end: float, text: str, **kwargs) -> SpeechCue:
    return SpeechCue(start=start, end=end, text=text, **kwargs)


def _words(*triples: tuple[str, float, float]) -> tuple[SpeechWord, ...]:
    return tuple(SpeechWord(text, start, end) for text, start, end in triples)


def test_word_alignment_drops_leading_silence():
    cues = refine_cue_times(
        [_cue(5.0, 15.0, "24時まで働くのに")],
        _words(("24時", 10.0, 10.4), ("まで", 10.4, 10.8), ("働く", 10.8, 11.3), ("のに", 11.3, 11.8)),
    )
    assert len(cues) == 1
    cue = cues[0]
    assert cue["text"] == "24時まで働くのに"
    assert cue["timing_source"] == "word_alignment"
    assert cue["start_ms"] == 10000
    assert cue["end_ms"] == 11800
    assert cue["raw_start_ms"] == 5000
    assert cue["raw_end_ms"] == 15000


def test_unrelated_words_keep_segment_times():
    cues = refine_cue_times(
        [_cue(5.0, 8.0, "24時まで働くのに")],
        _words(("全然", 5.1, 5.4), ("違う", 5.4, 5.8), ("話", 5.8, 6.2)),
    )
    assert cues[0]["timing_source"] == "segment"
    assert cues[0]["start_ms"] == 5000
    assert cues[0]["end_ms"] == 8000
    assert cues[0]["text"] == "24時まで働くのに"


def test_partial_cover_keeps_segment_times():
    cues = refine_cue_times(
        [_cue(5.0, 8.0, "24時まで働くのに")],
        _words(("24時", 5.1, 5.4), ("まで", 5.4, 5.8)),
    )
    assert cues[0]["timing_source"] == "segment"
    assert cues[0]["start_ms"] == 5000


def test_one_second_gap_blocks_cross_run_alignment():
    cues = refine_cue_times(
        [_cue(9.0, 14.0, "24時まで働くのに")],
        _words(("24時", 10.0, 10.2), ("まで働くのに", 11.2, 12.0)),
    )
    assert cues[0]["timing_source"] == "segment"


def test_words_outside_segment_edge_are_ignored():
    cues = refine_cue_times(
        [_cue(10.0, 12.0, "24時まで働くのに")],
        _words(("24時", 9.0, 9.4), ("まで", 9.4, 9.6), ("働く", 9.6, 9.8), ("のに", 9.8, 9.94)),
    )
    assert cues[0]["timing_source"] == "segment"


def test_collect_skips_blank_and_inverted_words():
    class Word:
        def __init__(self, word, start, end):
            self.word = word
            self.start = start
            self.end = end

    words = collect_speech_words([Word("  ", 1, 2), Word("ああ", 2, 1), Word("はい", 3, 3.2)])
    assert [word.text for word in words] == ["はい"]


def test_flags_keep_the_text():
    cues = refine_cue_times(
        [
            _cue(0.0, 1.0, "ご視聴ありがとうございました", compression_ratio=3.0, avg_logprob=-1.5, no_speech_prob=0.9),
            _cue(2.0, 40.0, "ご視聴ありがとうございました"),
        ],
        (),
    )
    assert cues[0]["text"] == "ご視聴ありがとうございました"
    assert "stock_phrase" in cues[0]["quality_flags"]
    assert "high_compression" in cues[0]["quality_flags"]
    assert "low_logprob" in cues[0]["quality_flags"]
    assert "high_no_speech" in cues[0]["quality_flags"]
    assert "repeat_cue" in cues[1]["quality_flags"]
    assert "long_span" in cues[1]["quality_flags"]
    assert cues[1]["text"] == "ご視聴ありがとうございました"


def test_repeated_clause_and_char_loop_are_flags():
    clause = refine_cue_times([_cue(0.0, 2.0, "うん。うん。うん。")], ())
    loop = refine_cue_times([_cue(0.0, 2.0, "あいうえあいうえあいうえ")], ())
    assert "repeated_clause" in clause[0]["quality_flags"]
    assert "char_loop" in loop[0]["quality_flags"]
    assert clause[0]["text"] == "うん。うん。うん。"
    assert loop[0]["text"] == "あいうえあいうえあいうえ"


def test_render_rejects_cues_fully_outside_the_media():
    body = render_speech_srt(
        [
            {"start_ms": 1000, "end_ms": 2000, "text": "残す"},
            {"start_ms": 70000, "end_ms": 75000, "text": "範囲外"},
            {"start_ms": 59000, "end_ms": 75000, "text": "末尾"},
            {"start_ms": 4000, "end_ms": 3000, "text": "逆転"},
            {"start_ms": -500, "end_ms": 800, "text": "先頭"},
        ],
        60_000,
    ).decode("utf-8")
    assert "範囲外" not in body
    assert "逆転" not in body
    assert "残す" in body
    assert "末尾" in body
    assert "00:00:59,000 --> 00:01:00,000" in body
    assert "先頭" in body
    assert "00:00:00,000 --> 00:00:00,800" in body


def test_real_segment_id_is_accepted_for_regen():
    from live_recorder_windows.server import MUTATIONS
    from live_recorder_windows.web import SEGMENT_ID

    seg_id = "a" * 32 + "_" + "b" * 32
    assert len(seg_id) == 65
    assert SEGMENT_ID.fullmatch(seg_id)
    for suffix in ("speech", "comment-srt", "ass"):
        path = f"/api/v1/segments/{seg_id}/{suffix}"
        assert any(method == "POST" and pattern.fullmatch(path) for method, pattern in MUTATIONS)


def test_audio_filter_uses_one_resample_and_average_downmix_stage():
    assert speech_audio_filter(0) == "aresample=async=1:osr=16000"
    assert speech_audio_filter(47) == "adelay=47:all=1,aresample=async=1:osr=16000"
    assert "ochl" not in speech_audio_filter(47)
    assert speech_audio_filter(-47) == "atrim=start=0.047,asetpts=PTS-STARTPTS,aresample=async=1:osr=16000"
    assert av_skew_ms(0.0, 0.047) == 47
    assert av_skew_ms(1.0, 0.9) == -100
    assert av_skew_ms(None, 0.047) == 0
    assert finite_seconds("N/A") is None
    assert finite_seconds("nan") is None
