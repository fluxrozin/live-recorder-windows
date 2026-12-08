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


def test_powerset_local_speakers_extracts_pure_segments_and_arbitrary_switches():
    # 1フレーム=100ms, 50フレーム=5.0秒:
    # 0.0-1.5s: 局所話者0(class1), 1.5-2.0s: 重複(class4), 2.0-3.2s: 局所話者1(class2), 3.2-4.6s: 局所話者0(class1)
    logits = np.full((50, 7), -5.0, dtype=np.float32)
    logits[0:15, 1] = 5.0
    logits[15:20, 4] = 5.0
    logits[20:32, 2] = 5.0
    logits[32:46, 1] = 5.0
    logits[46:50, 0] = 5.0

    sp, ov, single = audio.powerset_to_local_speakers(logits)
    assert sp.shape == (50,) and ov.shape == (50,) and single.shape == (50, 3)
    assert float(ov[16]) > 0.9 and float(single[16].max()) < 0.05

    segs = audio.extract_pure_speaker_segments(single, frame_ms=100.0, min_duration_ms=1_000)
    assert [(s["local_speaker"], s["start_ms"], s["end_ms"]) for s in segs] == [
        (0, 0, 1500), (1, 2000, 3200), (0, 3200, 4600),
    ]
    switches = audio.detect_local_speaker_switches(single, frame_ms=100.0, min_turn_ms=500)
    assert [(sw["from_speaker"], sw["to_speaker"]) for sw in switches] == [(0, 1), (1, 0)]


def test_anchor_guided_clustering_prevents_chaining_contamination_and_preserves_s01():
    t_vec = _vector(1.0, 0.0, 0.0)
    o_vec = _vector(0.0, 1.0, 0.0)
    bridge = _vector(0.65, 0.65, 0.0)  # 配信者と同席者の中間（連鎖併合の橋渡し）
    cues = [{"index": i, "start_ms": i * 4000, "end_ms": i * 4000 + 3000, "text": f"発話{i}"} for i in range(1, 12)]
    embs = {
        1: t_vec, 2: t_vec, 3: t_vec, 4: t_vec,
        5: bridge,
        6: o_vec, 7: o_vec, 8: o_vec, 9: o_vec, 10: o_vec, 11: o_vec,
    }
    ref, others = audio.build_anchor_guided_centroids(cues=cues, embeddings=embs, sample_ids=[1, 2], linkage="average")
    assert audio.cosine_similarity(ref, t_vec) > 0.99
    assert [sid for sid, _ in others] == ["S01"]
    assert audio.cosine_similarity(others[0][1], o_vec) > 0.99


def test_as_norm_calibrates_common_bgm_shift():
    # 全発話に共通BGM成分が乗って生コサインが底上げされても、AS-Norm で対象と対抗を識別できること
    rng = np.random.default_rng(7)
    dim = 64
    bgm = np.zeros(dim, dtype=np.float32)
    t_axis = np.zeros(dim, dtype=np.float32)
    o_axis = np.zeros(dim, dtype=np.float32)
    t_axis[0], o_axis[1], bgm[2] = 1.0, 1.0, 1.0
    ref = audio.l2_normalize(0.7 * t_axis + 0.7 * bgm)
    other = audio.l2_normalize(0.7 * o_axis + 0.7 * bgm)
    cohort = np.stack([
        audio.l2_normalize(0.7 * bgm + 0.7 * audio.l2_normalize(rng.standard_normal(dim).astype(np.float32)))
        for _ in range(30)
    ], axis=0)
    probe_t = audio.l2_normalize(0.68 * t_axis + 0.72 * bgm)
    probe_o = audio.l2_normalize(0.68 * o_axis + 0.72 * bgm)
    assert audio.as_norm_score(probe_t, ref, cohort) > audio.as_norm_score(probe_t, other, cohort)
    assert audio.classify_embedding_as_norm(probe_t, ref, [("S01", other)], cohort) == ("target_candidate", "T01")
    assert audio.classify_embedding_as_norm(probe_o, ref, [("S01", other)], cohort) == ("other", "S01")


def test_temporal_smoothing_rescues_sandwiched_short_unk_safely():
    events = [
        {"role": "target_candidate", "speaker_id": "T01", "start_ms": 0, "end_ms": 3000,
         "overlap": False, "ambiguous": False, "sim_target": 0.75, "sim_other": 0.15},
        {"role": "unknown", "speaker_id": None, "start_ms": 3100, "end_ms": 4000,
         "overlap": False, "ambiguous": False, "sim_target": 0.44, "sim_other": 0.18},
        {"role": "target_candidate", "speaker_id": "T01", "start_ms": 4100, "end_ms": 7000,
         "overlap": False, "ambiguous": False, "sim_target": 0.72, "sim_other": 0.12},
        # overlap=True の短発話は絶対に救済しない
        {"role": "unknown", "speaker_id": None, "start_ms": 7100, "end_ms": 8000,
         "overlap": True, "ambiguous": False, "sim_target": 0.45, "sim_other": 0.10},
        {"role": "target_candidate", "speaker_id": "T01", "start_ms": 8100, "end_ms": 11000,
         "overlap": False, "ambiguous": False, "sim_target": 0.78, "sim_other": 0.10},
    ]
    smoothed = audio.smooth_short_unknowns_temporally(events)
    assert smoothed[1]["role"] == "target_candidate" and smoothed[1]["speaker_id"] == "T01"
    assert smoothed[3]["role"] == "unknown" and smoothed[3]["speaker_id"] is None


def test_step3_2_variants_replay_and_restore_product_globals():
    t_vec, o_vec = _vector(1, 0, 0), _vector(0, 1, 0)
    recording = _recording([t_vec, t_vec, t_vec, o_vec, o_vec, o_vec, o_vec])
    originals = (audio.classify_embedding, audio.build_speaker_centroids, worker.attribute_standard_cues)
    for name in ("anchor-avg", "anchor-complete", "anchor-avg+smooth", "anchor-avg+asnorm", "anchor-avg+asnorm+smooth"):
        events, _ = tool.replay(recording, tool.VARIANTS[name], MODELS)
        assert len(events) == 7
        assert (audio.classify_embedding, audio.build_speaker_centroids, worker.attribute_standard_cues) == originals


def test_as_norm_excludes_the_scored_vector_and_cohort_keeps_only_far_cues():
    rng = np.random.default_rng(3)
    impostors = np.stack([audio.l2_normalize(rng.standard_normal(16).astype(np.float32)) for _ in range(20)])
    probe = audio.l2_normalize(rng.standard_normal(16).astype(np.float32))
    centroid = audio.l2_normalize(probe + 0.1 * impostors[0])
    # 採点する埋め込み自身がコホートに混ざっても、除いたときと同じ値になる
    with_self = np.vstack([impostors, probe[None, :]])
    assert abs(audio.as_norm_score(probe, centroid, with_self) - audio.as_norm_score(probe, centroid, impostors)) < 1e-9

    ref = _vector(1, 0, 0)
    vectors = [ref, _vector(0.9, 0.1, 0), *[_vector(0, 1, 0.1 * i) for i in range(6)], None]
    cohort = audio.build_as_norm_cohort(vectors, ref)
    assert cohort is not None and cohort.shape[0] == 6
    assert audio.build_as_norm_cohort(vectors[:4], ref) is None  # 足りなければ通常の判定へ戻す


def test_as_norm_variant_records_cohort_size_without_target_cues():
    t_vec, o_vec = _vector(1, 0, 0), _vector(0, 1, 0)
    recording = _recording([t_vec, t_vec, t_vec, o_vec, o_vec, o_vec, o_vec, _vector(0, 0.9, 0.4)])
    _events, captured = tool.replay(recording, tool.VARIANTS["anchor-avg+asnorm"], MODELS)
    assert captured["as_norm_cohort"] == 5 and "_cohort" not in captured
    assert captured["centroid_stats"]["target_excluded"] == 3


def test_temporal_smoothing_requires_the_same_nearest_other_speaker():
    def ev(role, sid, start, end, sim_o, other_id, sim_t=0.1):
        return {"role": role, "speaker_id": sid, "start_ms": start, "end_ms": end, "overlap": False,
                "ambiguous": False, "sim_target": sim_t, "sim_other": sim_o, "other_id": other_id}

    matched = [ev("other", "S01", 0, 3000, 0.8, "S01"), ev("unknown", None, 3100, 4000, 0.5, "S01"),
               ev("other", "S01", 4100, 7000, 0.8, "S01")]
    assert audio.smooth_short_unknowns_temporally(matched)[1]["speaker_id"] == "S01"
    # 最も近い重心が S02 の発話には、前後が S01 でも S01 を付けない
    mismatched = [dict(e) for e in matched]
    mismatched[1]["other_id"] = "S02"
    assert audio.smooth_short_unknowns_temporally(mismatched)[1]["role"] == "unknown"

    # 製品ワーカーの発話の形（speaker_role・ambiguous_conflict）も受け付ける
    product = [{**{k: v for k, v in e.items() if k not in ("role", "ambiguous")},
                "speaker_role": e["role"], "ambiguous_conflict": False} for e in matched]
    out = audio.smooth_short_unknowns_temporally(product)
    assert out[1]["speaker_role"] == "other" and "role" not in out[1]


def test_linkage_clustering_matches_full_scan_reference():
    def reference(embeddings, threshold, linkage):
        n = embeddings.shape[0]
        normed = np.stack([audio.l2_normalize(v) for v in embeddings])
        sim = (normed @ normed.T).astype(np.float64)
        np.fill_diagonal(sim, -2.0)
        members = [[i] for i in range(n)]
        sizes = np.ones(n)
        mask = np.ones(n, dtype=bool)
        while mask.sum() > 1:
            i, j = divmod(int(np.argmax(sim)), n)
            if sim[i, j] < threshold:
                break
            i, j = min(i, j), max(i, j)
            members[i] += members[j]
            members[j] = None
            mask[j] = False
            row = (sim[i] * sizes[i] + sim[j] * sizes[j]) / (sizes[i] + sizes[j]) if linkage == "average" \
                else np.minimum(sim[i], sim[j])
            sizes[i] += sizes[j]
            row[~mask] = -np.inf
            sim[i], sim[:, i] = row, row
            sim[i, i] = -2.0
            sim[j], sim[:, j] = -np.inf, -np.inf
        return sorted((sorted(m) for m in members if m is not None), key=lambda m: (-len(m), m))

    rng = np.random.default_rng(11)
    centers = rng.standard_normal((4, 24))
    data = np.vstack([c + 0.6 * rng.standard_normal((15, 24)) for c in centers]).astype(np.float32)
    for linkage in ("average", "complete"):
        for threshold in (0.3, 0.5, 0.7):
            got = sorted((sorted(m) for m in audio.agglomerative_linkage_clusters(data, threshold, linkage=linkage)),
                         key=lambda m: (-len(m), m))
            assert got == reference(data, threshold, linkage)


def test_anchor_guided_stats_count_dropped_clusters():
    t_vec, o_vec = _vector(1, 0, 0), _vector(0, 1, 0)
    cues = [{"index": i, "start_ms": i * 4000, "end_ms": i * 4000 + 3000} for i in range(1, 9)]
    embs = {1: t_vec, 2: t_vec, 3: o_vec, 4: o_vec, 5: o_vec, 6: o_vec, 7: t_vec, 8: t_vec}
    stats: dict = {}
    audio.build_anchor_guided_centroids(cues=cues, embeddings=embs, sample_ids=[1, 2], stats=stats)
    assert stats["target_excluded"] == 4 and stats["dropped_clusters"] == 0
