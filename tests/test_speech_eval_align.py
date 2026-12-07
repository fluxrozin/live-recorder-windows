"""本文固定の語時刻合わせ直し（開発用の比較ツール）。合成データだけで、推論はしない。"""

from __future__ import annotations

import io
import json
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import speech_eval as tool  # noqa: E402
import speech_eval_align as align  # noqa: E402
import speech_eval_score as score  # noqa: E402


def test_seek_clips_follow_faster_whisper_frame_rounding():
    assert align.seek_clips([0.5, 2.0, 40.004, 99.0], 100, 6000) == [(50, 200), (4000, 6000)]
    assert align.seek_clips(None, 100, 6000) == [(0, 6000)]
    assert align.seek_clips("0", 100, 6000) == [(0, 6000)]


def test_window_size_stops_at_clip_end_and_at_thirty_seconds():
    clips = [(50, 200), (200, 9000)]
    assert align.window_size(50, clips, 9000, 3000) == 150
    assert align.window_size(120, clips, 9000, 3000) == 80
    assert align.window_size(200, clips, 9000, 3000) == 3000
    assert align.window_size(7000, clips, 9000, 3000) == 2000


class _FakeModel:
    frames_per_second = 100
    feature_extractor = SimpleNamespace(nb_max_frames=3000)

    def __init__(self):
        self.calls = []

    def encode(self, features):
        return features.shape[-1]

    def add_word_timestamps(self, groups, tokenizer, encoded, size, prepend, append, last_speech_timestamp):
        (rows,) = groups
        self.calls.append((rows[0]["seek"], size, encoded, [r["tokens"] for r in rows], last_speech_timestamp))
        for row in rows:
            row["words"] = [{"word": f"w{t}", "start": row["start"], "end": row["end"]} for t in row["tokens"]]


def test_align_segments_keeps_tokens_and_groups_segments_of_the_same_window():
    segments = [
        SimpleNamespace(seek=100, start=1.0, end=2.0, tokens=[1]),
        SimpleNamespace(seek=100, start=2.0, end=3.0, tokens=[2, 3]),
        SimpleNamespace(seek=1000, start=10.0, end=11.0, tokens=[4]),
    ]
    model = _FakeModel()
    words = align.align_segments(
        model, None, np.zeros((80, 5001)), segments, [1.0, 4.0, 10.0, 45.0],
        pad=lambda features: features,
        last_end=lambda rows: rows[-1]["words"][-1]["end"], punctuations=("", ""),
    )
    assert [[w["word"] for w in group] for group in words] == [["w1"], ["w2", "w3"], ["w4"]]
    # 窓ごとに1回、区間の終わりまでか30秒の長さで符号化し、直前の発話の終わりを次の窓へ渡す。
    assert model.calls == [(100, 300, 300, [[1], [2, 3]], 0.0), (1000, 3000, 3000, [[4]], 3.0)]


def test_word_aligned_share_counts_only_cues_of_the_window_with_a_known_source():
    method = score.Method()
    method.cues["r"] = [
        {"start_ms": 0, "end_ms": 1000, "timing_source": "word_alignment"},
        {"start_ms": 1000, "end_ms": 2000, "timing_source": "segment"},
        {"start_ms": 2000, "end_ms": 3000, "timing_source": "wide_word_alignment"},
        {"start_ms": 3000, "end_ms": 4000},
        {"start_ms": 9000, "end_ms": 9900, "timing_source": "word_alignment"},
    ]
    window = {"recording": "r", "start_ms": 0, "end_ms": 4000}
    assert score.alignment_values(window, method) == {"word_aligned_share": (2, 3)}
    assert score.verdict("word_aligned_share", 0.1, 0.2, 10) == "改善"


def test_run_uses_the_product_worker_unless_alignment_is_requested(tmp_path, monkeypatch):
    wav = tmp_path / "a.wav"
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16_000)
        handle.writeframes(b"\0\0" * 16_000)
    commands = []

    def fake_run(command, **_kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0, stderr=b"", stdout=io.BytesIO(json.dumps({"cues": []}).encode()).read())

    monkeypatch.setattr(tool.subprocess, "run", fake_run)
    common = {"params": {}, "language": "ja", "device": "cpu", "compute_type": "int8"}
    tool.run(wav, tmp_path, tmp_path / "plain", label="x", **common)
    tool.run(wav, tmp_path, tmp_path / "aligned", label="x", align="fixed-text", **common)
    assert commands[0][4:6] == ["-m", "live_recorder_windows.speech_worker"]
    assert commands[1][4] == str(SCRIPTS / "speech_eval_align.py")
    assert commands[1][5:7] == ["fixed-text", str((tmp_path / "aligned" / "x_align.json").resolve())]
    # 推論子へ渡す引数は同じ形。
    assert commands[0][-6:] == commands[1][-6:]
