"""段階1の再集計。架空の発話と特徴量だけを使う。"""

import json
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import speech_eval_candidates as tool  # noqa: E402

import test_voice_profiles as profiles  # noqa: E402

voice_env = profiles.env


def _data():
    rows = [
        {"index": i, "rank": i, "start_ms": i * 3000, "end_ms": i * 3000 + 2000,
         "candidate": True, "sim": {"target": 1.0}}
        for i in range(1, 32)
    ]
    items = [
        {**row, "id": str(i), "in_top": i <= 30, "in_random": i > 30}
        for i, row in enumerate(rows, 1)
    ]
    labels = [{"id": str(i), "who": {1: "mixed", 3: "unclear", 5: "other"}.get(i, "self")} for i in range(1, 32)]
    return {"rows": rows[::-1], "candidates": 31, "label_items": items}, labels[::-1]


def test_saved_order_uses_label_ids_and_excludes_unclear_from_rate():
    rows, labels = tool.inputs(*_data())
    report = tool.summary(rows, labels)
    assert report["top"][5] == {"self": 2, "other": 1, "mixed": 1, "unclear": 1, "rate": 0.5}
    assert report["milestones"][3] == {"rank": 6, "ms": 6000}
    assert report["top"][30]["self"] == 27
    assert report["rest_sample"]["self"] == 1
    assert tool.summary(rows, dict.fromkeys(labels, "unclear"))["top"][10]["rate"] is None
    assert tool.summary(rows, dict.fromkeys(labels, "mixed"))["milestones"][1] is None


@pytest.mark.parametrize("fault", ["duplicate", "missing", "invalid", "rank", "span", "index", "top"])
def test_invalid_join_is_rejected(fault):
    data, labels = _data()
    if fault == "duplicate":
        labels.append(labels[0])
    elif fault == "missing":
        labels.pop()
    elif fault == "invalid":
        labels[0]["who"] = "?"
    elif fault == "rank":
        data["rows"][0]["rank"] = 1
    elif fault == "span":
        data["label_items"][0]["start_ms"] += 1
    elif fault == "index":
        data["rows"][0]["index"] = 1
    else:
        data["label_items"][0]["in_top"] = False
    with pytest.raises(ValueError):
        tool.inputs(data, labels)


def test_reranking_keeps_unlabelled_slots_and_uses_unrounded_scores():
    vectors = {i: np.array([0.5, 0.0]) for i in range(1, 12)}
    vectors[11] = np.array([0.50001, 0.0])
    ranked = tool.rank(vectors, [np.array([1.0, 0.0])])
    assert ranked[:3] == [11, 1, 2]
    assert tool.bounds(ranked, {1: "self", 2: "mixed", 3: "other", 4: "unclear"}) == (1, 8)


def test_comparison_checks_baseline_and_repeats_with_fixed_seed():
    rows, labels = tool.inputs(*_data())
    vectors = {i: np.array([1.0, 0.0]) for i in labels}
    samples = [("first" if i < 10 else "second", np.array([1.0, 0.0])) for i in range(20)]
    result = tool.compare(rows, labels, vectors, samples)
    assert result == tool.compare(rows, labels, vectors, samples)
    assert result["all"][10]["common30"] == [30, 30, 30]
    assert result["all"][20]["trials"] == 1
    assert len(result["single"]) == 2
    vectors[1] = np.array([0.0, 1.0])
    with pytest.raises(ValueError, match="類似度"):
        tool.compare(rows, labels, vectors, samples)


def test_default_cli_only_needs_saved_results(tmp_path, capsys):
    data, labels = _data()
    (tmp_path / "rank.json").write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "s2-labels.json").write_text(json.dumps({"labels": labels}), encoding="utf-8")
    tool.main([str(tmp_path)])
    output = json.loads(capsys.readouterr().out)
    assert output["top"]["10"]["self"] == 7
    assert "comparison" not in output
    with pytest.raises(SystemExit):
        tool.main([str(tmp_path), "--wav", "example.wav"])


def test_profile_rejects_evaluation_recording_and_deleted_samples(voice_env):
    service, engine, streamer, generation, _ = voice_env
    voices = service.voices
    segment = profiles.SEGMENT
    profile = voices.create(None, streamer)
    voices.register(segment, generation, list(range(1, 12)), profile)
    db = Path(engine.url.database)
    with pytest.raises(ValueError, match="評価対象"):
        tool.read_profile(db, service.target.control, segment, 11)
    with engine.begin() as con:
        con.exec_driver_sql("UPDATE speaker_profile_samples SET source_session_id='another'")
    assert len(tool.read_profile(db, service.target.control, segment, 11)) == 11
    sample_id = voices.profile(profile)["samples"][0]["id"]
    profiles.record_deleted_voice(service.target.control, "sample", [sample_id])
    with pytest.raises(ValueError, match="削除済み"):
        tool.read_profile(db, service.target.control, segment, 11)
    voices.delete_sample(profile, sample_id)
    with pytest.raises(ValueError, match="件数"):
        tool.read_profile(db, service.target.control, segment, 11)
