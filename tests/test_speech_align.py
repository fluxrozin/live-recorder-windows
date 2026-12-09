"""本文固定の語時刻合わせ（強制整列）。導入済みの faster-whisper を使い、モデルの推論だけを模擬する。"""

from __future__ import annotations

import io
import json
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from faster_whisper import WhisperModel
from faster_whisper.feature_extractor import FeatureExtractor

import live_recorder_windows.speech_worker as worker

_SPECIAL = {"<|startoftranscript|>": 101, "<|endoftext|>": 100, "<|ja|>": 102, "<|transcribe|>": 103}
_LETTERS = "本日晴天明雨"


class _HfTokenizer:
    def token_to_id(self, name):
        return _SPECIAL.get(name, 200)

    def decode(self, tokens, **_kwargs):
        return "".join(_LETTERS[token] for token in tokens if token < len(_LETTERS))


class _Ct2Model:
    """本文のトークンを窓の先頭から0.5秒ずつに並べる整列。"""

    is_multilingual = True

    def __init__(self):
        self.calls = []

    def align(self, _encoded, _sot, text_tokens, num_frames, median_filter_width=7):
        self.calls.append((num_frames, [list(tokens) for tokens in text_tokens]))
        return [SimpleNamespace(
            text_token_probs=[0.9] * len(tokens),
            alignments=[(index, index * 25) for index in range(len(tokens) + 1)],
        ) for tokens in text_tokens]


def _model() -> WhisperModel:
    model = WhisperModel.__new__(WhisperModel)
    model.hf_tokenizer = _HfTokenizer()
    model.model = _Ct2Model()
    model.feature_extractor = FeatureExtractor()
    model.frames_per_second = 100
    model.tokens_per_second = 50
    model.encode = lambda features: features
    return model


def _segment(seek, start, end, tokens, text="本文"):
    return SimpleNamespace(
        seek=seek, start=start, end=end, tokens=tokens, text=text,
        compression_ratio=1.0, avg_logprob=-0.2, no_speech_prob=0.0,
    )


def test_seek_clips_follow_faster_whisper_frame_rounding():
    assert worker._seek_clips([0.5, 2.0, 40.004, 99.0], 100, 6000) == [(50, 200), (4000, 6000)]
    assert worker._seek_clips([0.5], 100, 6000) == [(50, 6000)]
    assert worker._seek_clips(None, 100, 6000) == [(0, 6000)]


def test_window_size_stops_at_clip_end_and_at_thirty_seconds():
    clips = [(50, 200), (200, 9000)]
    assert worker._window_size(50, clips, 9000, 3000) == 150
    assert worker._window_size(120, clips, 9000, 3000) == 80
    assert worker._window_size(200, clips, 9000, 3000) == 3000
    assert worker._window_size(7000, clips, 9000, 3000) == 2000


def test_align_words_keeps_tokens_and_groups_segments_of_the_same_window():
    model = _model()
    segments = [
        _segment(100, 1.0, 1.5, [0]), _segment(100, 1.5, 2.5, [1, 2]), _segment(1000, 10.0, 11.0, [3]),
    ]
    words = worker._align_words(model, np.zeros(16_000 * 50, dtype=np.float32), segments, "ja", [1.0, 4.0, 10.0, 45.0])
    assert [[w["word"] for w in group] for group in words] == [["本"], ["日", "晴"], ["天"]]
    assert [(w["start"], w["end"]) for w in words[1]] == [(1.5, 2.0), (2.0, 2.5)]
    assert words[2][0]["start"] == 10.0
    # 窓ごとに1回、区間の終わりまでか30秒の長さで、認識したトークンをそのまま当てる。
    assert model.model.calls == [(300, [[0, 1, 2]]), (3000, [[3]])]


def test_window_size_is_one_frame_when_seek_is_one_frame_before_the_clip_end():
    # faster-whisper 1.2.1 の実例：区間 (41816, 47195) で seek が 47194 に来る。
    assert worker._window_size(47194, [(41816, 47195)], 60_000, 3000) == 1


def test_align_words_skips_a_window_too_short_to_align_and_keeps_the_others():
    model = _model()
    segments = [_segment(100, 1.0, 2.0, [0]), _segment(999, 9.99, 10.0, [1, 2, 3]), _segment(1500, 15.0, 16.0, [4])]
    clips = [1.0, 4.0, 9.99, 10.0, 15.0, 18.0]
    assert worker._window_size(999, worker._seek_clips(clips, 100, 5000), 5000, 3000) == 1
    words = worker._align_words(model, np.zeros(16_000 * 50, dtype=np.float32), segments, "ja", clips)
    assert len(words) == len(segments)
    assert [[w["word"] for w in group] for group in words] == [["本"], [], ["明"]]
    # 1フレームの窓は整列に渡さない（`num_frames // 2 == 0` で落ちるため）。他の窓は修正前と同じ引数で当てる。
    assert model.model.calls == [(300, [[0]]), (300, [[4]])]
    assert worker.MIN_ALIGN_FRAMES == 2


def test_align_words_blanks_only_the_window_that_fails(capsys):
    class _FailsOnce(_Ct2Model):
        def align(self, encoded, sot, text_tokens, num_frames, median_filter_width=7):
            if any(1 in tokens for tokens in text_tokens):
                raise IndexError("boolean index did not match indexed array")
            return super().align(encoded, sot, text_tokens, num_frames, median_filter_width)

    model = _model()
    model.model = _FailsOnce()
    segments = [
        _segment(100, 1.0, 1.5, [0]), _segment(1000, 10.0, 11.0, [1]), _segment(1000, 11.0, 12.0, [1]),
        _segment(1500, 15.0, 16.0, [2]),
    ]
    clips = [1.0, 4.0, 10.0, 13.0, 15.0, 18.0]
    words = worker._align_words(model, np.zeros(16_000 * 50, dtype=np.float32), segments, "ja", clips)
    assert len(words) == len(segments)
    assert [[w["word"] for w in group] for group in words] == [["本"], [], [], ["晴"]]
    assert words[3][0]["start"] == 15.0
    assert "word alignment skipped for window seek=1000" in capsys.readouterr().err


def _worker_args(tmp_path, monkeypatch) -> tuple[list[str], io.BytesIO]:
    wav = tmp_path / "speech.wav"
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16_000)
        handle.writeframes(b"\x01\x00" * 16_000 * 5)
    # main() が設定・削除する環境変数を後続の試験へ漏らさない。
    for key in ("HF_HUB_OFFLINE", "HF_HOME", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "LIVE_RECORDER_HF_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    stdout = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=stdout))
    monkeypatch.setattr(sys, "argv", ["speech_worker"])
    return [str(wav), str(tmp_path), "ja", "cpu", "int8", json.dumps({"vad_filter": False})], stdout

def _fake_whisper():
    def factory(*_args, **_kwargs):
        model = _model()

        # 整列は transcribe の引数の既定値（句読点の結合規則）を読むため、同じ名前を持たせる。
        def transcribe(_audio, prepend_punctuations="「", append_punctuations="。", **options):
            assert "word_timestamps" not in options
            return iter([
                _segment(0, 0.0, 1.0, [0, 1], "本日"),
                _segment(0, 1.0, 2.0, [2, 3], "！？"),  # 記号だけの区切りは本文フィルタで除外する
                _segment(0, 2.0, 3.0, [4, 5], "明雨"),
            ]), None

        model.transcribe = transcribe
        return model

    return factory


def test_worker_gives_each_kept_cue_the_words_of_its_own_tokens(tmp_path, monkeypatch):
    args, stdout = _worker_args(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["speech_worker", *args])
    monkeypatch.setattr("faster_whisper.WhisperModel", _fake_whisper())
    assert worker.main() == 0
    payload = json.loads(stdout.getvalue().decode("utf-8"))
    assert payload["word_timestamps"] == "ok" and payload["filter_counts"] == {"no_lexical": 1}
    first, second = payload["cues"]
    assert (first["text"], first["words"]) == ("本日", [[0, 500, "本"], [500, 1000, "日"]])
    assert (second["text"], [w[2] for w in second["words"]]) == ("明雨", ["明", "雨"])
    assert first["timing_source"] == second["timing_source"] == "word_alignment"


def test_eval_script_dumps_the_product_alignment(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import speech_eval_align as align

    original = worker._align_words
    assert align.main(["current"] * 8) == 2  # 廃止した方式
    args, _stdout = _worker_args(tmp_path, monkeypatch)
    monkeypatch.setattr("faster_whisper.WhisperModel", _fake_whisper())
    dump = tmp_path / "x_align.json"
    assert align.main(["fixed-text", str(dump), *args]) == 0
    assert worker._align_words is original
    written = json.loads(dump.read_text(encoding="utf-8"))
    assert written["mode"] == "fixed-text" and [s["text"] for s in written["segments"]] == ["本日", "！？", "明雨"]
    assert written["words"][0] == [["本", 0.0, 0.5], ["日", 0.5, 1.0]]
