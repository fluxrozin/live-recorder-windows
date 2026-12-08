"""字幕の聞き比べページの試作の試験（合成データ）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import asr_bench_listen as listen  # noqa: E402


def test_sections_group_chunks_without_cutting_and_drop_quiet_ones():
    chunks = [[0, 10], [11, 20], [21, 29], [31, 33], [50, 52], [100, 118]]
    assert listen.candidate_sections(chunks) == [(0, 29), (100, 118)]


def test_sections_alternate_between_recordings():
    kit = {"recordings": {
        "a": {"split": "dev", "clips": [{"id": "a1"}]},
        "b": {"split": "final", "clips": [{"id": "b1"}]},
    }}
    chunks = {"a1": [[i * 40, i * 40 + 20] for i in range(5)], "b1": [[i * 40, i * 40 + 20] for i in range(2)]}
    picked = listen.choose_sections(kit, chunks, per_recording=3)
    assert [p["recording"] for p in picked] == ["a", "b", "a", "b", "a"]


def test_item_hides_methods_with_stable_order_and_section_time():
    cue = {"start_ms": 9000, "end_ms": 12000, "text": "はい</script>"}
    section = {"clip": "c1", "split": "dev", "start": 10.0, "end": 30.0}
    cues = {"current": [cue], "cohere": [], "qwen": [{"start_ms": 40000, "end_ms": 41000, "text": "外"}]}
    item = listen.section_item(section, cues, "audio/01.wav")
    assert item == listen.section_item(section, cues, "audio/01.wav")
    tracks = dict(zip(item["methods"], item["tracks"]))
    assert tracks["current"] == [[0, 2.3, "はい</script>"]]
    assert tracks["qwen"] == []
    assert listen.render_page([item]).count("</script>") == 1


def test_tally_turns_best_and_worst_into_pairs():
    methods = ["current", "cohere", "qwen"]
    rows = [
        {"split": "dev", "methods": methods, "answer": {"best": "B", "worst": "A", "reasons": ["text"]}},
        {"split": "final", "methods": methods, "answer": {"best": "none", "worst": "C"}},
        {"split": "dev", "methods": methods, "answer": {"best": "A", "worst": "B", "skip": True}},
        {"split": "dev", "methods": methods, "answer": None},
    ]
    report = listen.tally(rows)
    assert report["all"]["judged"] == 2
    assert report["dev"]["reasons"] == {"text": 1}
    pairs = report["all"]["pairs"]
    assert pairs["cohere vs current"] == {"cohere": 1, "current": 0, "same": 1, "p": 1.0}
    assert pairs["qwen vs current"] == {"qwen": 1, "current": 1, "same": 0, "p": 1.0}
    assert listen.sign_test(0, 0) is None
