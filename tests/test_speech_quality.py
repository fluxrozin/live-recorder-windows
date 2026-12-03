"""語時刻補正、品質フラグ、媒体外cue、音声抽出、再生成の公開判定。"""

from __future__ import annotations

import subprocess
import wave

import pytest

from live_recorder_windows.media import MediaTools, av_skew_ms, finite_seconds, speech_audio_filter
from live_recorder_windows.speech_quality import (
    SpeechCue,
    SpeechWord,
    abnormal_cue_summaries,
    collect_speech_words,
    quality_counts,
    refine_cue_times,
)
from live_recorder_windows.subtitles import render_speech_srt, speech_publish_plan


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


def test_nfkc_alignment_matches_fullwidth_latin():
    cues = refine_cue_times(
        [_cue(1.0, 5.0, "Ｖｌｏｇを見た")],
        _words(("Vlog", 2.0, 2.4), ("を", 2.4, 2.6), ("見た", 2.6, 3.0)),
    )
    assert cues[0]["timing_source"] == "word_alignment"
    assert cues[0]["start_ms"] == 2000
    assert cues[0]["end_ms"] == 3000


def test_one_character_difference_uses_approximate_alignment():
    cues = refine_cue_times(
        [_cue(1.0, 8.0, "そんなVlog見るの好きでごめんなさい")],
        _words(("そんな", 3.0, 3.3), ("Blog", 3.3, 3.7), ("見るの", 3.7, 4.1), ("好きで", 4.1, 4.5), ("ごめんなさい", 4.5, 5.2)),
    )
    assert cues[0]["timing_source"] == "approximate_alignment"
    assert cues[0]["start_ms"] == 3000
    assert cues[0]["end_ms"] == 5200
    assert "approximate_alignment" in cues[0]["quality_flags"]
    assert cues[0]["text"] == "そんなVlog見るの好きでごめんなさい"


def test_large_script_difference_keeps_segment_time():
    cues = refine_cue_times(
        [_cue(1.0, 20.0, "そんなVlog見るの好きでごめんなさい")],
        _words(("そんな", 3.0, 3.3), ("ブログ", 3.3, 3.7), ("見るの", 3.7, 4.1), ("好きで", 4.1, 4.5), ("ごめんなさい", 4.5, 5.2)),
    )
    assert cues[0]["timing_source"] == "segment"
    assert cues[0]["start_ms"] == 1000
    assert "alignment_miss" in cues[0]["quality_flags"]


def test_repeated_phrase_is_not_aligned_to_the_first_match():
    cues = refine_cue_times(
        [_cue(0.0, 10.0, "ありがとう")],
        _words(("ありがとう", 1.0, 1.5), ("ありがとう", 6.0, 6.5)),
    )
    assert cues[0]["timing_source"] == "segment"
    assert "ambiguous_alignment" in cues[0]["quality_flags"]


def test_short_text_in_a_long_span_is_flagged_and_kept():
    cues = refine_cue_times([_cue(0.0, 19.81, "ボディ理想的")], ())
    assert cues[0]["text"] == "ボディ理想的"
    assert cues[0]["timing_source"] == "segment"
    assert "sparse_span" in cues[0]["quality_flags"]
    assert "unaligned_long" in cues[0]["quality_flags"]
    assert "no_word_times" in cues[0]["quality_flags"]
    assert "idle_gap" not in cues[0]["quality_flags"]
    assert "alignment_miss" not in cues[0]["quality_flags"]


def test_publish_plan_keeps_existing_srt_on_bad_results():
    cue = {"start_ms": 1000, "end_ms": 2000, "text": "残す"}
    outside = {"start_ms": 70_000, "end_ms": 75_000, "text": "範囲外"}
    assert speech_publish_plan([], 60_000, word_timestamps_skipped=False, has_existing=True)[0] == "empty"
    assert speech_publish_plan([cue], 60_000, word_timestamps_skipped=False, has_existing=True)[0] == "publish"
    assert speech_publish_plan([outside], 60_000, word_timestamps_skipped=False, has_existing=True)[0] == "keep"
    assert speech_publish_plan([cue], 0, word_timestamps_skipped=False, has_existing=False)[0] == "keep"
    kept = speech_publish_plan([cue], 60_000, word_timestamps_skipped=True, has_existing=True)
    assert kept[0] == "keep"
    assert speech_publish_plan([cue], 60_000, word_timestamps_skipped=True, has_existing=False)[0] == "publish"
    dropped = speech_publish_plan([], 60_000, word_timestamps_skipped=False, has_existing=False, raw_cues_dropped=True)
    assert dropped[0] == "keep"
    empty_audio = speech_publish_plan([], 60_000, word_timestamps_skipped=False, has_existing=True, empty_audio=True)
    assert empty_audio[0] == "keep"


def test_same_run_repeated_phrase_is_ambiguous():
    cues = refine_cue_times(
        [_cue(0.0, 10.0, "ありがとう")],
        _words(("ありがとう", 1.0, 1.4), ("ありがとう", 1.5, 1.9)),
    )
    assert cues[0]["timing_source"] == "segment"
    assert cues[0]["start_ms"] == 0
    assert "ambiguous_alignment" in cues[0]["quality_flags"]


def test_exact_match_resumes_after_a_failed_prefix():
    cues = refine_cue_times(
        [_cue(0.0, 5.0, "ありがとう")],
        _words(("ね", 1.0, 1.2), ("ありがとう", 1.3, 1.8)),
    )
    assert cues[0]["timing_source"] == "word_alignment"
    assert cues[0]["start_ms"] == 1300
    assert cues[0]["end_ms"] == 1800


def test_single_character_insertion_can_align():
    cues = refine_cue_times(
        [_cue(1.0, 8.0, "今日は本当寒いですね")],
        _words(("今日は", 2.0, 2.4), ("本当に", 2.4, 2.8), ("寒いですね", 2.8, 3.4)),
    )
    assert cues[0]["timing_source"] == "approximate_alignment"
    assert cues[0]["start_ms"] == 2000
    assert cues[0]["end_ms"] == 3400
    assert cues[0]["text"] == "今日は本当寒いですね"
    assert quality_counts(cues)["approximate_alignment"] == 1


def test_two_character_insertion_keeps_segment_time():
    cues = refine_cue_times(
        [_cue(1.0, 8.0, "今日は本当に寒いですね")],
        _words(("今日は本当にああ", 2.0, 3.0), ("寒いですね", 3.0, 3.5)),
    )
    assert cues[0]["timing_source"] == "segment"
    assert "alignment_miss" in cues[0]["quality_flags"]


def test_overlap_is_flagged_without_moving_times():
    cues = refine_cue_times(
        [_cue(1.0, 3.0, "あいうえおかきく"), _cue(2.5, 4.0, "さしすせそたちつて")],
        (),
    )
    assert cues[0]["start_ms"] == 1000 and cues[0]["end_ms"] == 3000
    assert cues[1]["start_ms"] == 2500 and cues[1]["end_ms"] == 4000
    assert "overlap" in cues[0]["quality_flags"]
    assert "overlap" in cues[1]["quality_flags"]


def test_long_unaligned_cue_with_idle_words_is_flagged():
    cues = refine_cue_times(
        [_cue(0.0, 19.35, "そんなVlog見るの好きでごめんなさい")],
        _words(("全然", 8.0, 8.4), ("違う", 8.4, 8.8)),
    )
    assert cues[0]["timing_source"] == "segment"
    assert cues[0]["start_ms"] == 0
    assert cues[0]["end_ms"] == 19350
    assert "unaligned_long" in cues[0]["quality_flags"]
    assert "idle_gap" in cues[0]["quality_flags"]
    assert cues[0]["text"] == "そんなVlog見るの好きでごめんなさい"


def test_inverted_cue_is_dropped_before_publish():
    assert refine_cue_times([_cue(5.0, 1.0, "逆転")], ()) == []


def test_words_outside_the_cue_are_not_an_idle_gap():
    cues = refine_cue_times(
        [_cue(0.0, 10.0, "ありがとう")],
        _words(("ありがとう", 20.0, 20.4)),
    )
    assert cues[0]["timing_source"] == "segment"
    assert "no_word_times" in cues[0]["quality_flags"]
    assert "unaligned_long" in cues[0]["quality_flags"]
    assert "idle_gap" not in cues[0]["quality_flags"]


def test_diagnostic_summary_omits_the_text():
    cues = refine_cue_times([_cue(0.0, 19.81, "ボディ理想的")], ())
    summaries = abnormal_cue_summaries(cues)
    assert len(summaries) == 1
    assert summaries[0].startswith("#1 0-19810 segment")
    assert "ボディ理想的" not in summaries[0]
    assert "unaligned_long" in summaries[0]


def _pcm_rms(path, start_ms: int, end_ms: int) -> float:
    with wave.open(str(path), "rb") as handle:
        rate = handle.getframerate()
        handle.setpos(int(start_ms * rate / 1000))
        count = int((end_ms - start_ms) * rate / 1000)
        frames = handle.readframes(count)
    if not frames:
        return 0.0
    import struct
    samples = struct.unpack("<" + "h" * (len(frames) // 2), frames)
    return (sum(sample * sample for sample in samples) / len(samples)) ** 0.5


def test_extract_wav_delays_and_trims_from_packet_times(tmp_path):
    try:
        tools = MediaTools.resolve()
    except (OSError, ValueError):
        pytest.skip("ffmpeg is not available")
    late = tmp_path / "late.mp4"
    lead = tmp_path / "lead.mp4"
    late_wav = tmp_path / "late.wav"
    lead_wav = tmp_path / "lead.wav"
    common = [str(tools.ffmpeg), "-hide_banner", "-loglevel", "error", "-y"]
    subprocess.run([
        *common, "-f", "lavfi", "-i", "testsrc=duration=1:size=160x90:rate=15",
        "-itsoffset", "0.2", "-f", "lavfi", "-i", "sine=frequency=880:duration=0.8",
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(late),
    ], check=True, timeout=30)
    subprocess.run([
        *common, "-f", "lavfi", "-i", "sine=frequency=880:duration=0.1,apad=whole_dur=1",
        "-itsoffset", "0.3", "-f", "lavfi", "-i", "testsrc=duration=0.7:size=160x90:rate=15",
        "-map", "1:v:0", "-map", "0:a:0", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(lead),
    ], check=True, timeout=30)
    tools.extract_wav(late, late_wav, 30)
    tools.extract_wav(lead, lead_wav, 30)
    assert _pcm_rms(late_wav, 0, 100) < 400
    assert _pcm_rms(late_wav, 300, 500) > 1000
    assert _pcm_rms(lead_wav, 0, 200) < 400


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
