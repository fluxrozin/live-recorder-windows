"""語時刻補正、品質フラグ、媒体外cue、音声抽出、再生成の公開判定。"""

from __future__ import annotations

import subprocess
import wave

import pytest

from live_recorder_windows.media import MediaTools, av_skew_ms, finite_seconds, speech_audio_filter
from live_recorder_windows.speech_quality import (
    SpeechCue,
    SpeechWord,
    _flag_overlaps,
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


def test_words_outside_wide_alignment_window_are_ignored():
    cues = refine_cue_times(
        [_cue(10.0, 12.0, "24時まで働くのに")],
        _words(("24時", 6.99, 7.4), ("まで", 7.4, 7.6), ("働く", 7.6, 7.8), ("のに", 7.8, 7.94)),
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
    assert "stock_phrase_no_speech" in cues[0]["quality_flags"]
    assert "high_compression" in cues[0]["quality_flags"]
    assert "low_logprob" in cues[0]["quality_flags"]
    assert "high_no_speech" in cues[0]["quality_flags"]
    assert "repeat_cue" in cues[1]["quality_flags"]
    assert "long_span" in cues[1]["quality_flags"]
    assert cues[1]["text"] == "ご視聴ありがとうございました"


def test_repeated_clause_and_char_loop_are_flags():
    clause = refine_cue_times([_cue(0.0, 2.0, "そうだね。そうだね。そうだね。")], ())
    loop = refine_cue_times([_cue(0.0, 2.0, "あいうえあいうえあいうえ")], ())
    assert "repeated_clause" in clause[0]["quality_flags"]
    assert "char_loop" in loop[0]["quality_flags"]
    assert clause[0]["text"] == "そうだね。そうだね。そうだね。"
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


@pytest.mark.parametrize(("spans", "flagged"), [
    # 長いcueに含まれる後続は、隣のcueと離れていても重なり
    ([(0, 10_000), (1_000, 2_000), (3_000, 4_000)], [True, True, True]),
    # 端が接するだけなら重なりではない
    ([(0, 1_000), (1_000, 2_000), (2_000, 3_000)], [False, False, False]),
    # 同時開始は該当する全件
    ([(0, 1_000), (0, 2_000), (0, 3_000), (5_000, 6_000)], [True, True, True, False]),
])
def test_overlap_flags_compare_with_the_latest_end_so_far(spans, flagged):
    cues = [{"start_ms": start, "end_ms": end, "quality_flags": []} for start, end in spans]
    _flag_overlaps(cues)
    assert [cue["quality_flags"] == ["overlap"] for cue in cues] == flagged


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


def test_extract_wav_slice_matches_full_extract_with_two_stage_seek(tmp_path):
    try:
        tools = MediaTools.resolve()
    except (OSError, ValueError):
        pytest.skip("ffmpeg is not available")
    src = tmp_path / "eight_sec.mp4"
    full_wav = tmp_path / "full.wav"
    slice_wav = tmp_path / "slice.wav"
    # 0〜6.5秒は無音、6.5〜8.0秒は 880Hz サイン波（pre_seek > 0 の2段シーク経路を実FFmpegで検証）
    subprocess.run([
        str(tools.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=duration=8:size=160x90:rate=15",
        "-f", "lavfi", "-i", "aevalsrc='if(gte(t,6.5),0.5*sin(2*PI*880*t),0)':s=16000:d=8",
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src),
    ], check=True, timeout=30)
    tools.extract_wav(src, full_wav, 30)
    tools.extract_wav_slice(src, slice_wav, 6_000, 7_000, 30)
    with wave.open(str(slice_wav), "rb") as reader:
        assert (reader.getframerate(), reader.getnchannels(), reader.getsampwidth()) == (16_000, 1, 2)
        assert abs(reader.getnframes() - 16_000) <= 640
    # 切り出し前半（元6.0〜6.35秒）は無音、後半（元6.65〜6.95秒）はサイン波が揃っていること
    assert _pcm_rms(slice_wav, 50, 350) < 400
    assert _pcm_rms(slice_wav, 650, 950) > 1000
    assert _pcm_rms(full_wav, 6_050, 6_350) < 400
    assert _pcm_rms(full_wav, 6_650, 6_950) > 1000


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


def test_keep_stable_drops_hallucinations_and_preserves_bgm_and_short_interjections():
    from live_recorder_windows.speech_quality import keep_stable

    raw = [
        _cue(0.0, 2.0, "BGMありの実発話", avg_logprob=-1.2, no_speech_prob=0.2),
        _cue(2.0, 4.0, "無音の低確信幻覚", avg_logprob=-1.2, no_speech_prob=0.7),
        _cue(4.0, 34.0, "圧縮率超過の崩壊窓", compression_ratio=3.1),
        _cue(34.0, 64.0, "みるもが" + "不" * 30),
        _cue(64.0, 66.0, "ああああああ"),
        _cue(66.0, 68.0, "えーーーーー"),
        _cue(68.0, 70.0, "Thanks for watching"),
        _cue(70.0, 72.0, "！？・・・"),
        _cue(72.0, 74.0, "うん。うん。うん。"),
        _cue(74.0, 76.0, "あらしにほまっと引っ掛けの服ですかね?"),
        _cue(76.0, 78.0, "あらしにほまっと引っ掛けの服ですかね?"),
        *(_cue(80.0 + i * 2.0, 82.0 + i * 2.0, "ん") for i in range(6)),
    ]
    kept, counts = keep_stable(raw)
    texts = [cue.text for cue in kept]
    assert texts == [
        "BGMありの実発話",
        "ああああああ",
        "えーーーーー",
        "うん。うん。うん。",  # 声があるとみられる相づちの繰り返しは残す
        "あらしにほまっと引っ掛けの服ですかね?",
        "ん",
        "ん",
        "ん",
        "ん",
    ]
    assert counts == {
        "low_logprob_no_speech": 1,
        "high_compression": 1,
        "char_loop": 1,
        "stock_phrase": 1,
        "no_lexical": 1,
        "repeat_cue": 3,
    }


def test_temperature_fallback_validation_and_worker_options():
    import copy
    from pathlib import Path

    from live_recorder_windows.configuration import read_toml, validate
    from live_recorder_windows.speech_worker import _transcribe_options

    _, defaults = read_toml(Path(__file__).resolve().parents[1] / "config.toml")
    assert defaults["subtitles"]["speech"]["temperature"] == [0.0, 0.2, 0.4, 0.6]
    assert defaults["subtitles"]["speech"]["vad"]["min_silence_duration_ms"] == 2000
    assert defaults["subtitles"]["comments"]["comment_srt_duration_seconds"] == 5.0

    # 単一floatの既存運用TOMLも互換受理する
    scalar_cfg = copy.deepcopy(defaults)
    scalar_cfg["subtitles"]["speech"]["temperature"] = 0.0
    validate(scalar_cfg, defaults)

    for bad in ([], [0.0] * 11, [True], [-0.1], [1.2], [float("nan")], "0.0"):
        bad_cfg = copy.deepcopy(defaults)
        bad_cfg["subtitles"]["speech"]["temperature"] = bad
        with pytest.raises(ValueError, match="temperature"):
            validate(bad_cfg, defaults)

    assert _transcribe_options("ja", {"temperature": 0.0})["temperature"] == 0.0
    assert _transcribe_options("ja", {"temperature": [0.0]})["temperature"] == 0.0
    assert _transcribe_options("ja", {"temperature": [0.0, 0.2, 0.4, 0.6]})["temperature"] == (0.0, 0.2, 0.4, 0.6)


def test_adjust_speech_cues_caps_overlong_without_bloating_short_utterances():
    from live_recorder_windows.subtitles import adjust_speech_cues

    ass_cfg = {
        "speech_gap_threshold_seconds": 0.4,
        "speech_seconds_per_character": 0.4,
        "speech_min_duration_seconds": 2.5,
        "speech_max_duration_seconds": 10.0,
    }
    # 1秒の早口発話（空白除外12文字→上限4.8秒）は2.5秒保証に留め、4.8秒へ過延長しない
    fast = adjust_speech_cues([{"start_ms": 0, "end_ms": 1_000, "text": "すごくない? むずくない?"}], 60_000, ass_cfg)
    assert fast[0]["end_ms"] == 2_500
    # 4.5秒の自然な発話（18文字→上限7.2秒）は元の4.5秒をそのまま維持する
    natural = adjust_speech_cues([{"start_ms": 0, "end_ms": 4_500, "text": "あ" * 18}], 60_000, ass_cfg)
    assert natural[0]["end_ms"] == 4_500
    # 無音へ伸びた15秒の過長cue（空白除外10文字→上限4.0秒）は4.0秒へ短縮する
    bloated = adjust_speech_cues([{"start_ms": 0, "end_ms": 15_000, "text": "あ い う え お か き く け こ"}], 60_000, ass_cfg)
    assert bloated[0]["end_ms"] == 4_000


def test_render_ass_uses_wrap_style_zero_and_reserves_multiline_comment_lanes():
    from live_recorder_windows.subtitles import render_ass

    ass_cfg = {
        "speech_gap_threshold_seconds": 0.4,
        "speech_seconds_per_character": 0.4,
        "speech_min_duration_seconds": 2.5,
        "speech_max_duration_seconds": 10.0,
        "font_name": "EAW CONSOLE",
        "speech_font_size": 42,
        "comment_font_size": 28,
        "outline_width": 2,
        "shadow_width": 0,
    }
    long_comment = "あ" * 45 + " (投稿者 | @user_a)"
    short_comment = "短いコメント (投稿者 | @user_b)"
    raw, omitted = render_ass(
        speech_cues=[],
        comment_cues=[
            {"start_ms": 1000, "end_ms": 6000, "text": long_comment},
            {"start_ms": 1500, "end_ms": 6500, "text": short_comment},
        ],
        duration_ms=10_000, width=960, height=1920, ass_settings=ass_cfg,
    )
    assert omitted == 0
    text = raw.decode("utf-8-sig")
    assert "WrapStyle: 0" in text
    assert "YCbCr Matrix: None" in text
    comment_lines = [line for line in text.splitlines() if line.startswith("Dialogue: 0,")]
    assert len(comment_lines) == 2
    mv1, mv2 = int(comment_lines[0].split(",")[7]), int(comment_lines[1].split(",")[7])
    # 960幅・fs=25 では long_comment が2行以上になるため、次コメントは2レーン以上上へ配置される
    lane_step = max(24, round(25 * 1.35))
    assert mv2 - mv1 >= lane_step * 2


def test_all_filtered_hallucinations_resolve_as_empty_not_dropped(tmp_path, monkeypatch, caplog):
    import logging
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    from live_recorder_windows.configuration import read_toml
    from live_recorder_windows.database import open_database
    from live_recorder_windows.recorder import Events
    from live_recorder_windows.subtitles import SubtitlePipeline

    _, settings = read_toml(Path(__file__).resolve().parents[1] / "config.toml")
    engine = open_database(tmp_path / "filtered.sqlite3", 5000)
    models = SimpleNamespace(is_ready=lambda _m: True, model_path=lambda _m: tmp_path / "model")
    pipe = SubtitlePipeline(engine, settings, models, Events(), work_dir=tmp_path)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"mp4")
    tools = SimpleNamespace(extract_wav=lambda _v, wav, *_a, **_kw: wav.write_bytes(b""))
    real_popen = subprocess.Popen

    def _popen(_cmd, *_args, **kwargs):
        code = (
            "import json,sys; sys.stdout.buffer.write(json.dumps("
            "{'cues':[],'raw_cue_count':2,'text_count':2,'filtered_count':2,"
            "'filter_counts':{'stock_phrase':2},'audio':'ok','word_timestamps':'ok',"
            "'recognition':'clips','clip_count':3,'clip_dropped':0}).encode())"
        )
        return real_popen([sys.executable, "-c", code], stdout=kwargs.get("stdout"), stderr=kwargs.get("stderr"))

    try:
        monkeypatch.setattr("live_recorder_windows.subtitles.subprocess.Popen", _popen)
        caplog.set_level(logging.INFO, logger="live_recorder_windows")
        status, cues, reason = pipe._run_worker_subprocess(tools, video, "large-v3", "ja", "cpu", "seg-empty")
        assert status == "completed"
        assert cues == []
        assert reason == ""
        # 区間ごとの認識の方式・区間数・区間外で捨てた数が診断ログに残る（長尺の処理時間の切り分け用）。
        assert "recognition=clips clips=3 clip_dropped=0" in caplog.text
        assert speech_publish_plan(cues, 60_000, word_timestamps_skipped=False, has_existing=True)[0] == "empty"
    finally:
        engine.dispose()
    assert "ochl" not in speech_audio_filter(47)
    assert speech_audio_filter(-47) == "asetpts=PTS-STARTPTS,atrim=start=0.047,asetpts=PTS-STARTPTS,aresample=async=1:osr=16000"
    assert av_skew_ms(0.0, 0.047) == 47
    assert av_skew_ms(1.0, 0.9) == -100
    assert av_skew_ms(None, 0.047) == 0
    assert finite_seconds("N/A") is None
    assert finite_seconds("nan") is None


def test_clause_repeats_detects_run_even_with_different_surrounding_clauses():
    from live_recorder_windows.speech_quality import _clause_repeats

    # 前後に別の節が付いていても、2文字以上の同じ節が3回以上連続したら検出する。
    assert _clause_repeats("えっと、そうそう、そうそう、そうそう") is True
    assert _clause_repeats("そうそう、そうそう、そうそう、えっと") is True
    assert _clause_repeats("あ、い、う") is False
    assert _clause_repeats("うん、うん") is False  # 2回だけは反復としない


def test_char_loop_detects_embedded_partial_repeat_with_surrounding_text():
    from live_recorder_windows.speech_quality import _char_loop

    # 今は全体一致でなければ見逃す（前後に文言が付くと検出できない）。
    text = "まあ" + "今日はいい天気です" * 3 + "ね"
    assert _char_loop(text) is True
    assert _char_loop("今日はいい天気です" * 3) is True  # 全体一致は従来どおり検出する
    assert _char_loop("あいうえおかきくけこさしすせそたな") is False


def test_keep_stable_conditional_stock_phrase_needs_high_no_speech_prob():
    from live_recorder_windows.speech_quality import keep_stable

    # 実際の挨拶（無音確率が低い）は除外しない。
    real = [_cue(0.0, 1.0, "ありがとうございました", no_speech_prob=0.1)]
    kept, counts = keep_stable(real)
    assert [cue.text for cue in kept] == ["ありがとうございました"]
    assert counts == {}

    # 無音らしさが高いとき（no_speech_prob >= 0.6）だけ除外する。
    silent = [_cue(0.0, 1.0, "ありがとうございました", no_speech_prob=0.7)]
    kept2, counts2 = keep_stable(silent)
    assert kept2 == []
    assert counts2 == {"stock_phrase_no_speech": 1}

    # 配信の締めで本人が言いうる日本語の定型句も、無音確率が低ければ残す（2026-12-09 利用者決定）。
    closings = ("ご視聴ありがとうございました", "ご視聴ありがとうございます。", "チャンネル登録よろしくお願いします")
    spoken = [_cue(i * 2.0, i * 2.0 + 1.0, text, no_speech_prob=0.59) for i, text in enumerate(closings)]
    assert [cue.text for cue in keep_stable(spoken)[0]] == list(closings)
    quiet = [_cue(i * 2.0, i * 2.0 + 1.0, text, no_speech_prob=0.6) for i, text in enumerate(closings)]
    assert keep_stable(quiet) == ([], {"stock_phrase_no_speech": 3})

    # 英語の定型句だけは無音確率に関係なく除外する。
    always = [_cue(0.0, 1.0, "Thanks for watching.", no_speech_prob=0.0)]
    assert keep_stable(always) == ([], {"stock_phrase": 1})

    # 拡張ASSの局所再認識（補完で足す発話）の除外語彙は変えない。
    from live_recorder_windows.extended_ass_audio import _REASR_STOCK_PHRASES

    assert _REASR_STOCK_PHRASES == {
        "ご視聴ありがとうございました", "ご視聴ありがとうございます", "チャンネル登録よろしくお願いします",
        "thanksforwatching", "お疲れ様でした", "おつかれさまでした", "ありがとうございました", "ありがとうございます",
        "おやすみなさい", "おやすみです", "wwww", "www", "笑",
    }


def test_adjust_speech_cues_tightens_only_groups_without_word_times():
    """語時刻に合わせられなかった発話は「1文字0.2秒＋1秒」まで締める（最短2.5秒・最長10秒は同じ）。"""
    from live_recorder_windows.subtitles import adjust_speech_cues

    def end_of(chars: int, source: str | None = "segment", end_ms: int = 15_000) -> int:
        cue = {"start_ms": 0, "end_ms": end_ms, "text": "あ" * chars}
        if source:
            cue["timing_source"] = source
        return adjust_speech_cues([cue], 60_000, _SPEECH_ADJUST_ASS_CFG)[0]["end_ms"]

    assert end_of(20) == 5_000
    assert end_of(20, None) == 8_000  # 以前の保存形式
    assert end_of(20, "word_alignment") == 8_000
    assert end_of(20, "approximate_alignment") == end_of(20, "wide_word_alignment") == 8_000
    assert end_of(3) == 2_500
    assert end_of(80) == 10_000
    assert end_of(20, end_ms=3_000) == 3_000  # 上限より短い発話は延ばさない
    # 設定の1文字秒数のほうが短ければ、そちらを使う（締める方向だけ）。
    tight = {**_SPEECH_ADJUST_ASS_CFG, "speech_seconds_per_character": 0.1}
    cue = {"start_ms": 0, "end_ms": 15_000, "text": "あ" * 40, "timing_source": "segment"}
    assert adjust_speech_cues([cue], 60_000, tight)[0]["end_ms"] == 4_000
    # まとめた表示は、1件でも語時刻なしの発話を含めば締める。
    group = [
        {"start_ms": 0, "end_ms": 12_000, "text": "あ" * 10, "timing_source": "word_alignment"},
        {"start_ms": 1_000, "end_ms": 12_000, "text": "い" * 10, "timing_source": "segment"},
    ]
    assert {c["end_ms"] for c in adjust_speech_cues(group, 60_000, _SPEECH_ADJUST_ASS_CFG)} == {5_000}


_SPEECH_ADJUST_ASS_CFG = {
    "speech_gap_threshold_seconds": 0.4,
    "speech_seconds_per_character": 0.4,
    "speech_min_duration_seconds": 2.5,
    "speech_max_duration_seconds": 10.0,
}


def test_adjust_speech_cues_keeps_overlapping_cues_without_dropping_either():
    from live_recorder_windows.subtitles import adjust_speech_cues

    # 再現例：開始が同じで時刻が重なる発話が ``end = min(next_start, orig_end)`` で長さ0になり、
    # 片方（B）が消えていた。
    cues = [
        {"start_ms": 1000, "end_ms": 3000, "text": "A long"},
        {"start_ms": 1000, "end_ms": 2000, "text": "B"},
    ]
    adjusted = adjust_speech_cues(cues, 10_000, _SPEECH_ADJUST_ASS_CFG)
    assert {c["text"] for c in adjusted} == {"A long", "B"}
    assert all(c["end_ms"] > c["start_ms"] for c in adjusted)
    # 同じグループへまとめられ、表示時間を共有し、SRTの元の順（入力順）を保つ。
    assert len({c["group"] for c in adjusted}) == 1
    assert len({(c["start_ms"], c["end_ms"]) for c in adjusted}) == 1
    assert [c["text"] for c in sorted(adjusted, key=lambda c: c["order"])] == ["A long", "B"]


def test_adjust_speech_cues_does_not_truncate_offset_overlap_to_the_gap():
    from live_recorder_windows.subtitles import adjust_speech_cues

    # レビュー再現例：時刻が重なる [{1000-3000 'X'}, {1040-4000 'Y'}] で、調整前に next_start
    # へ切り詰めていたため X が 1.00-1.04 の40ms表示になっていた（グループ化は切り詰め前に行う）。
    cues = [
        {"start_ms": 1000, "end_ms": 3000, "text": "X"},
        {"start_ms": 1040, "end_ms": 4000, "text": "Y"},
    ]
    adjusted = adjust_speech_cues(cues, 10_000, _SPEECH_ADJUST_ASS_CFG)
    assert len(adjusted) == 2
    assert all(c["start_ms"] == 1000 for c in adjusted)
    assert all(c["end_ms"] - c["start_ms"] >= 2500 for c in adjusted)  # 最短表示時間を確保
    assert [c["text"] for c in sorted(adjusted, key=lambda c: c["order"])] == ["X", "Y"]


def test_adjust_speech_cues_merges_short_near_adjacent_utterances_to_reach_minimum():
    from live_recorder_windows.subtitles import adjust_speech_cues

    # レビュー再現例：間がほとんどない短い発話が0.5秒ずつの別々のDialogueになり読めなかった。
    # 間が speech_gap_threshold_seconds 以下で、まとめないと最短表示時間を確保できない場合は
    # 行数上限の範囲で1つにまとめる。
    cues = [
        {"start_ms": 0, "end_ms": 300, "text": "うん"},
        {"start_ms": 500, "end_ms": 800, "text": "そう"},
        {"start_ms": 1000, "end_ms": 1300, "text": "ね"},
    ]
    adjusted = adjust_speech_cues(cues, 60_000, _SPEECH_ADJUST_ASS_CFG)
    assert len(adjusted) == 3
    assert len({c["group"] for c in adjusted}) == 1
    starts_ends = {(c["start_ms"], c["end_ms"]) for c in adjusted}
    assert len(starts_ends) == 1
    (start, end), = starts_ends
    assert start == 0 and end - start >= 2500
    assert [c["text"] for c in sorted(adjusted, key=lambda c: c["order"])] == ["うん", "そう", "ね"]


def test_wide_alignment_recovers_consecutive_late_subtitles():
    cues = refine_cue_times(
        [_cue(46.9, 52.8, "first"), _cue(52.8, 54.8, "second")],
        _words(("first", 45.36, 46.28), ("second", 51.22, 52.34)),
    )
    assert [(c["start_ms"], c["end_ms"], c["text"]) for c in cues] == [
        (45360, 46280, "first"), (51220, 52340, "second"),
    ]
    assert all(c["timing_source"] == "wide_word_alignment" for c in cues)


@pytest.mark.parametrize(
    ("cues", "words", "expected"),
    [
        ([(10, 12, "alpha")], [("alpha", 14, 15)], ["wide_word_alignment"]),
        ([(10, 12, "yes")], [("yes", 14, 15), ("yes", 8, 9)], ["ambiguous_alignment"]),
        ([(10, 12, "ok")], [("ok", 8, 9)], ["alignment_miss"]),
        ([(10, 11, "yes"), (12, 13, "yes")], [("yes", 11.2, 11.8)],
         ["alignment_conflict", "alignment_conflict"]),
        ([(10, 11, "alpha"), (12, 13, "beta")], [("beta", 10.1, 10.3), ("alpha", 11.2, 11.8)],
         ["alignment_conflict", "alignment_conflict"]),
        ([(10, 11, "yes"), (12, 13, "yes")], [("yes", 12.1, 12.8)],
         ["alignment_conflict", "word_alignment"]),
    ],
)
def test_wide_alignment_boundaries_and_conflicts(cues, words, expected):
    refined = refine_cue_times([_cue(*cue) for cue in cues], _words(*words))
    actual = [c["timing_source"] if c["timing_source"] != "segment" else c["quality_flags"][0] for c in refined]
    assert actual == expected


def test_clips_keep_cues_and_words_inside_the_spoken_region():
    """声のある区間ごとに認識し、区間の後の無音へ出た終わりを区間へ収める（実配信で43〜70秒に伸びたcueの再発防止）。"""
    from live_recorder_windows.speech_quality import clamp_to_clip
    from live_recorder_windows.speech_worker import _transcribe_options

    clips = [(0.02, 43.38), (59.98, 60.82), (68.82, 71.6)]
    assert clamp_to_clip(59.98, 62.44, clips) == (59.98, 60.82)
    assert clamp_to_clip(40.9, 44.86, clips) == (40.9, 43.38)
    assert clamp_to_clip(59.96, 60.3, clips) == (59.98, 60.3)  # 丸めで区間の手前に出た開始
    assert clamp_to_clip(61.0, 62.0, clips) is None  # 区間の後の無音だけのもの
    assert clamp_to_clip(1.0, 2.0, None) == (1.0, 2.0)  # VADなしは全体を認識し、そのまま
    assert clamp_to_clip(1.0, 2.0, []) is None

    options = _transcribe_options("ja", {"vad_filter": True, "vad_parameters": {"threshold": 0.5}}, clips=clips)
    assert options["clip_timestamps"] == [0.02, 43.38, 59.98, 60.82, 68.82, 71.6]
    assert options["vad_filter"] is False and options["vad_parameters"] is None
    assert "clip_timestamps" not in _transcribe_options("ja", {"vad_filter": False})


def test_alignment_stays_inside_the_cue_clip():
    """区間ごとに認識したときは、拡大探索も cue の属する区間の語だけを使う（別の区間の語は別の発話）。"""
    # 隣の区間にだけ同じ本文の語がある：区間を渡さなければ拡大探索で寄るが、渡せば寄せない。
    cue, word = [_cue(10.0, 12.0, "alpha")], _words(("alpha", 14.2, 14.8))
    assert refine_cue_times(cue, word)[0]["timing_source"] == "wide_word_alignment"
    clipped = refine_cue_times(cue, word, [(10.0, 12.5), (14.0, 16.0)])[0]
    assert (clipped["timing_source"], clipped["quality_flags"][0]) == ("segment", "alignment_miss")
    assert (clipped["start_ms"], clipped["end_ms"]) == (10000, 12000)

    # 最短無音を短くして区間の間が1秒未満になっても、語の塊が区間をまたがない。
    cue = [_cue(10.5, 11.4, "abcdef")]
    words = _words(("abc", 11.0, 11.4), ("def", 12.1, 12.5))
    assert refine_cue_times(cue, words)[0]["end_ms"] == 12500
    kept = refine_cue_times(cue, words, [(10.0, 11.5), (12.0, 13.5)])[0]
    assert kept["end_ms"] <= 11500 and kept["timing_source"] == "segment"

    # 同じ区間の中なら、これまでどおり寄せる。
    same = refine_cue_times([_cue(10.0, 12.0, "alpha")], _words(("alpha", 13.0, 13.6)), [(9.5, 16.0)])[0]
    assert (same["start_ms"], same["end_ms"], same["timing_source"]) == (13000, 13600, "wide_word_alignment")


def test_speech_worker_recognizes_each_spoken_region(tmp_path, monkeypatch):
    import io
    import json
    import sys
    from types import ModuleType, SimpleNamespace

    import live_recorder_windows.speech_worker as worker

    wav = tmp_path / "speech.wav"
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x01\x00" * 16000 * 80)
    calls = []
    order = []

    class _Seg:
        def __init__(self, text, start, end, words=None):
            self.text, self.start, self.end, self.words = text, start, end, words
            self.compression_ratio, self.avg_logprob, self.no_speech_prob = 1.0, -0.2, 0.0

    class _Model:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, _audio, **options):
            calls.append(options)
            order.append("transcribe")
            return iter([_Seg("了解", 68.8, 73.06)]), None

    def align(_model, _audio, segments, language, clip_timestamps):
        order.append("align")
        assert ([s.text for s in segments], language, clip_timestamps) == (["了解"], "ja", [68.82, 71.6])
        # 区間の後の無音へ出た語は区間へ収め、区間の外だけの語は捨てる。
        return [[{"word": "了解", "start": 68.9, "end": 69.6}, {"word": "外", "start": 72.0, "end": 73.0}]]

    vad = ModuleType("faster_whisper.vad")
    vad.VadOptions = lambda **kwargs: kwargs
    vad.get_speech_timestamps = lambda _audio, _options: [{"start": 68.82 * 16000, "end": 71.6 * 16000}]
    stdout = io.BytesIO()
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=_Model))
    monkeypatch.setitem(sys.modules, "faster_whisper.vad", vad)
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=stdout))
    # main() は HF の環境変数を設定・削除する。後続の試験へ漏らさないよう、元の値へ戻す対象に登録する。
    for key in ("HF_HUB_OFFLINE", "HF_HOME", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "LIVE_RECORDER_HF_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    params = json.dumps({"vad_filter": True, "vad_parameters": {"threshold": 0.5}})
    monkeypatch.setattr(sys, "argv", ["speech_worker", str(wav), str(tmp_path), "ja", "cpu", "int8", params])
    monkeypatch.setattr(worker, "_seed_sampling", lambda: order.append("seed"))
    monkeypatch.setattr(worker, "_align_words", align)
    assert worker.main() == 0
    # 認識は1回だけで、語時刻は認識した区切りへ当てる（本文を認識し直さない）。
    assert order == ["seed", "transcribe", "align"]
    assert "word_timestamps" not in calls[0]
    payload = json.loads(stdout.getvalue().decode("utf-8"))
    assert payload["recognition"] == "clips" and payload["clip_count"] == 1 and payload["clip_dropped"] == 0
    assert all(call["clip_timestamps"] == [68.82, 71.6] and call["vad_filter"] is False for call in calls)
    [cue] = payload["cues"]
    assert (cue["start_ms"], cue["end_ms"], cue["timing_source"]) == (68900, 69600, "word_alignment")
    assert cue["words"] == [[68900, 69600, "了解"]]

    # 声のある区間が無ければ認識しない。
    calls.clear()
    stdout.seek(0)
    stdout.truncate(0)
    vad.get_speech_timestamps = lambda _audio, _options: []
    assert worker.main() == 0
    payload = json.loads(stdout.getvalue().decode("utf-8"))
    assert calls == [] and payload["cues"] == [] and payload["clip_count"] == 0


def test_looks_repetitive_shares_the_filter_definition():
    from live_recorder_windows.speech_quality import looks_repetitive

    assert looks_repetitive("えっと、そうそう、そうそう、そうそう") is True
    assert looks_repetitive("今日はいい天気です" * 3) is True
    assert looks_repetitive("今日はいい天気ですね") is False


def test_keep_stable_rejects_non_finite_metrics():
    from live_recorder_windows.speech_quality import keep_stable

    cues = [
        SpeechCue(0.0, 2.0, "正常な発話", compression_ratio=float("nan"), avg_logprob=-0.2, no_speech_prob=0.1),
        SpeechCue(2.0, 4.0, "ご視聴ありがとうございました", compression_ratio=1.0, avg_logprob=-0.2, no_speech_prob=float("nan")),
        SpeechCue(float("nan"), 6.0, "不正な開始時刻", compression_ratio=1.0, avg_logprob=-0.2, no_speech_prob=0.1),
        SpeechCue(6.0, 8.0, "残る発話", compression_ratio=1.0, avg_logprob=-0.2, no_speech_prob=0.1),
    ]
    kept, counts = keep_stable(cues)
    assert [c.text for c in kept] == ["残る発話"]
    assert counts["high_compression"] == 1
    assert counts["stock_phrase_no_speech"] == 1


def test_retry_regions_skips_overlong_cue_instead_of_truncating_it():
    from live_recorder_windows.speech_quality import retry_regions

    long_cue = SpeechCue(0.0, 35.0, "テスト発話", avg_logprob=-0.8, no_speech_prob=0.1, segment=0)
    assert retry_regions([long_cue], [long_cue], [(0.0, 35.0)]) == []


