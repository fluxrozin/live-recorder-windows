"""認識モデル比較ツールの試験（合成データ。モデル・GPU・形態素辞書は使わない）。"""

from __future__ import annotations

import json
import sys
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import asr_bench  # noqa: E402


def _window(key: str, split: str = "dev", stratum: str = "other") -> dict:
    return {"id": key, "split": split, "recording": split, "stratum": stratum, "weight": 1.0,
            "clip": "c1", "start_ms": 1000, "end_ms": 2000}


def _label(text: str, speaker: str = "T") -> dict:
    return {"speaker": speaker, "text": text, "text_confirmed": True, "unintelligible": False}


def _result(name: str, texts: dict[str, str]) -> dict:
    return {"meta": {"name": name}, "results": {k: {"text": v} for k, v in texts.items()}}


def _reader(text: str) -> str:
    return asr_bench.canonical_kana(text.replace("今日", "きょう"))


@pytest.mark.parametrize(("left", "right"), [
    ("とうきょう", "トーキョー"), ("せんせい", "センセー"), ("を", "お"), ("はなぢ", "ハナジ"),
])
def test_canonical_kana_unifies_spelling_variants(left, right):
    assert asr_bench.canonical_kana(left) == asr_bench.canonical_kana(right)


@pytest.mark.parametrize(("digits", "kanji"), [
    ("0", "ゼロ"), ("12", "十二"), ("100", "百"), ("2026", "二千二十六"), ("10000", "一万"), ("007", "〇〇七"),
])
def test_kanji_number(digits, kanji):
    assert asr_bench.kanji_number(digits) == kanji


def test_reading_error_ignores_script_difference():
    values = asr_bench.window_values("今日は", "きょうは。", _reader)
    assert values["cer"][0] > 0
    assert values["reading_cer"][0] == 0


def test_no_speech_window_counts_only_hallucination():
    assert asr_bench.window_values("", "はい", _reader)["hallucinated_window_rate"] == (1, 1)
    assert asr_bench.window_values("", "。", _reader)["hallucinated_window_rate"] == (0, 1)


def test_score_reports_improvement_without_text():
    windows = [_window(f"w{i}") for i in range(8)] + [_window("f0", "final")]
    labels = {w["id"]: _label("あいうえお") for w in windows}
    results = {
        asr_bench.BASELINE: _result(asr_bench.BASELINE, {w["id"]: "あい" for w in windows}),
        "better": _result("better", {w["id"]: "あいうえお" for w in windows}),
    }
    report = asr_bench.score_results(windows, labels, results, _reader, replicates=200)
    dev = report["splits"]["dev"]["models"]["better"]
    assert dev["cer"]["verdict"] == "改善"
    assert dev["reading_deletion_rate"]["verdict"] == "改善"
    assert report["splits"]["final"]["models"]["better"]["cer"]["verdict"] == "件数不足"
    assert "あいうえお" not in json.dumps(report, ensure_ascii=False)
    assert "vs_product_decode" not in report["splits"]["dev"]


def test_score_separates_no_speech_and_product_decode_baseline():
    windows = [_window(f"w{i}") for i in range(6)] + [_window("n0")]
    labels = {w["id"]: _label("あい") for w in windows}
    labels["n0"] = _label("", "N")
    texts = {w["id"]: "あい" for w in windows}
    results = {
        asr_bench.BASELINE: _result(asr_bench.BASELINE, {**texts, "n0": "うえおかきく"}),
        asr_bench.SAFEGUARD: _result(asr_bench.SAFEGUARD, {**texts, "n0": ""}),
    }
    dev = asr_bench.score_results(windows, labels, results, _reader, replicates=200)["splits"]["dev"]
    assert dev["models"][asr_bench.BASELINE]["cer"][asr_bench.BASELINE] > 0
    assert dev["speech_only"][asr_bench.BASELINE]["cer"][asr_bench.BASELINE] == 0
    assert dev["vs_product_decode"][asr_bench.SAFEGUARD]["cer"][asr_bench.SAFEGUARD] == 0


def test_score_rejects_missing_window():
    windows = [_window("w0")]
    results = {asr_bench.BASELINE: _result(asr_bench.BASELINE, {})}
    with pytest.raises(ValueError):
        asr_bench.score_results(windows, {"w0": _label("あ")}, results, _reader)


def test_clips_cut_window_with_padding(tmp_path):
    kit = tmp_path / "kit"
    (kit / "audio").mkdir(parents=True)
    with wave.open(str(kit / "audio" / "c1.wav"), "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(16000)
        target.writeframes(b"\0\0" * 16000 * 3)
    (kit / "windows.json").write_text(json.dumps({
        "version": 1,
        "recordings": {"dev": {"clips": [{"id": "c1", "start_ms": 500, "audio": "audio/c1.wav"}]}},
        "windows": [_window("w0"), _window("skip")],
    }), encoding="utf-8")
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps({"labels": {
        "w0": _label("あ"), "skip": {**_label("い"), "unintelligible": True},
    }}), encoding="utf-8")
    assert asr_bench.cut_clips(kit, labels, tmp_path / "out") == 1
    with wave.open(str(tmp_path / "out" / "clips" / "w0.wav"), "rb") as source:
        assert source.getnframes() == 16000 * 16 // 10  # 窓1秒＋前後0.3秒


def test_review_lists_differences_and_tallies_choices(tmp_path):
    windows = [_window("w0"), _window("w1")]
    labels = {"w0": _label("あい"), "w1": _label("うえ")}
    results = {
        asr_bench.SAFEGUARD: _result(asr_bench.SAFEGUARD, {"w0": "あ", "w1": "うえ"}),
        "better": _result("better", {"w0": "あい</script>", "w1": "うえ。"}),
    }
    rows = asr_bench.disagreements(windows, labels, results, ["better"], _reader)
    assert [r["window"] for r in rows] == ["w0"]
    assert "あい</script>" not in asr_bench.review_page(rows, results)

    page = tmp_path / "review.html"
    for first in (asr_bench.SAFEGUARD, "better"):  # 前のページの割り当てを引き継ぐ
        page.write_text(asr_bench.review_page(rows, results, {"w0|better": first}), encoding="utf-8")
        assert asr_bench.previous_assignments(page) == {"w0|better": first}

    answers = tmp_path / "answers.json"
    answers.write_text(json.dumps([
        {"window": "w0", "model": "better", "a_is": "better", "choice": "A"},
        {"window": "w1", "model": "better", "a_is": "better", "choice": "B"},
        {"window": "w2", "model": "better", "a_is": asr_bench.SAFEGUARD, "choice": None},
    ]), encoding="utf-8")
    totals = asr_bench.tally_review(answers)["better"]
    assert (totals["model_better"], totals["baseline_better"], totals["unanswered"]) == (1, 1, 1)
