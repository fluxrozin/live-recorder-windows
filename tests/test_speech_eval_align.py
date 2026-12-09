"""語時刻の評価指標と、整列の書き出しを使う実行経路（開発用ツール）。合成データだけで、推論はしない。"""

from __future__ import annotations

import io
import json
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import speech_eval as tool  # noqa: E402
import speech_eval_score as score  # noqa: E402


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
