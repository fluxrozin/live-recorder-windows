"""話者帰属を比べる開発ツール。合成の埋め込みだけで、音声・推論・モデルは使わない。"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import speech_eval_speakers as tool  # noqa: E402

from live_recorder_windows import extended_ass_audio as audio  # noqa: E402
from live_recorder_windows import extended_ass_worker as worker  # noqa: E402

MODELS = (Path("pyannote.onnx"), Path("wespeaker.onnx"))


def _vector(*values: float) -> np.ndarray:
    return audio.l2_normalize(np.array(values, dtype=np.float32))


def _recording(vectors: list[np.ndarray], *, extra=(), durations=None, overlaps=()) -> tool.Recording:
    """1件目を参照サンプルにした合成録画。cue は2秒（`durations` で変更）。"""
    cues, events, table = [], [], {}
    for index, vector in enumerate(vectors, 1):
        start = index * 10_000
        end = start + (durations or {}).get(index, 2_000)
        cues.append({"index": index, "start_ms": start, "end_ms": end, "text": f"発話{index}"})
        events.append({"op": "standard", "cue_id": index, "start_ms": start, "end_ms": end,
                       "overlap": index in overlaps})
        table[(start, end)] = vector
    for start, end, vector in extra:
        events.append({"op": "new", "cue_id": None, "start_ms": start, "end_ms": end, "overlap": False})
        table[(start, end)] = vector
    frames = np.ones(20_000, dtype=np.float32)
    return tool.Recording("synthetic", cues, [1], events, (frames, np.zeros_like(frames), 100.0), table)


def test_replay_classifies_standard_and_recovered_events_and_restores_the_product():
    target, other = _vector(1, 0, 0), _vector(0, 1, 0)
    recording = _recording([target, target, other], extra=[(50_000, 52_000, target)])
    originals = (audio.classify_embedding, audio.build_speaker_centroids, worker.attribute_standard_cues)
    events, _captured = tool.replay(recording, tool.VARIANTS["base"], MODELS)
    assert [e["role"] for e in events] == ["target_sample", "target_candidate", "unknown", "target_candidate"]
    assert (audio.classify_embedding, audio.build_speaker_centroids, worker.attribute_standard_cues) == originals


def test_thresholds_change_only_classification_and_are_restored():
    target = _vector(1, 0)
    near = _vector(0.48, float(np.sqrt(1 - 0.48 ** 2)))
    recording = _recording([target, near])
    base, _ = tool.replay(recording, tool.VARIANTS["base"], MODELS)
    relaxed, _ = tool.replay(recording, tool.VARIANTS["target-0.45"], MODELS)
    assert (base[1]["role"], relaxed[1]["role"]) == ("unknown", "target_candidate")
    assert (audio.TARGET_SIM_THRESHOLD, audio.SOLO_SIM_THRESHOLD) == (0.50, 0.52)


def test_veto_turns_short_or_overlapping_candidates_into_unknown():
    target = _vector(1, 0)
    recording = _recording([target, target, target, target], durations={2: 1_000}, overlaps={3})
    events, _ = tool.replay(recording, tool.VARIANTS["short-overlap-unk"], MODELS)
    assert [e["role"] for e in events] == ["target_sample", "unknown", "unknown", "target_candidate"]


def test_reference_variants_drop_the_outlier_and_skip_the_automatic_blend():
    embeddings = {1: _vector(1, 0.1), 2: _vector(1, -0.1), 3: _vector(0, 1)}
    cues = [{"index": i, "start_ms": 0, "end_ms": 2_000} for i in embeddings]
    kwargs = {"cues": cues, "embeddings": embeddings, "sample_ids": [1, 2, 3]}
    ref, _ = tool.drop_outlier_sample(audio.build_speaker_centroids, kwargs)
    assert audio.cosine_similarity(ref, _vector(1, 0)) > 0.999

    def blended(**_kwargs):
        return _vector(0, 1), []

    ref, _ = tool.samples_only_reference(blended, {**kwargs, "sample_ids": [1, 2]})
    assert audio.cosine_similarity(ref, _vector(1, 0)) > 0.999


def test_source_table_splits_misattribution_and_abstention_by_reason():
    windows = [
        {"id": "w1", "recording": "r", "start_ms": 0, "end_ms": 10_000, "weight": 2.0, "features": []},
        {"id": "w2", "recording": "r", "start_ms": 10_000, "end_ms": 20_000, "weight": 1.0, "features": []},
    ]
    labels = {"w1": {"speaker": "O"}, "w2": {"speaker": "T"}}

    def event(start, end, role, sim_target):
        return {"start_ms": start, "end_ms": end, "role": role, "sim_target": sim_target, "sim_other": 0.2,
                "ambiguous": False, "overlap": False}

    events = {"r": [event(1_000, 4_000, "target_candidate", 0.7), event(11_000, 12_000, "unknown", 0.45),
                    event(13_000, 16_000, "unknown", 0.45)]}
    result = tool.source_table(windows, labels, events)
    assert result["misattributed"]["reason"] == {"類似度0.65以上": {"utterances": 1, "time_share": 1.0}}
    assert result["target_unk"]["reason"]["1.5秒未満"] == {"utterances": 1, "time_share": 0.25}
    assert result["target_unk"]["reason"]["類似度0.40-0.50"] == {"utterances": 1, "time_share": 0.75}
