"""拡張ASS 段階C（案Aの範囲内の精度改善）の合成データ試験。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np

from live_recorder_windows.extended_ass_audio import (
    build_speaker_centroids,
    choose_split,
    cosine_similarity,
    detect_speaker_switch,
    effective_speech_ms,
    evaluate_sample_quality,
    l2_normalize,
    localize_split_candidates,
    split_boundary_candidates,
    split_window_spans,
)
from live_recorder_windows.extended_ass_render import (
    ExtendedAssMeta,
    ExtendedNoteEvent,
    ExtendedSpeechEvent,
    format_speech_effect,
    render_extended_ass,
)
from live_recorder_windows.extended_ass_view import parse_extended_ass
from live_recorder_windows.extended_ass_worker import run_worker_pipeline

T_VEC = l2_normalize(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32))
O_VEC = l2_normalize(np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32))


def test_effective_speech_ms_counts_only_speech_frames():
    sp = np.zeros(500, dtype=np.float32)  # 20ms/フレーム・10秒
    sp[50:100] = 0.9   # 1000-2000ms
    sp[105:150] = 0.9  # 2100-3000ms
    sp[300:320] = 0.9  # 6000-6400ms
    assert effective_speech_ms(0, 10_000, sp, 20.0) == 1000 + 900 + 400
    assert effective_speech_ms(1500, 2500, sp, 20.0) == 500 + 400  # 区間内に丸める
    assert effective_speech_ms(100, 900, np.zeros(0, dtype=np.float32), 20.0) == 800  # 発話確率なし
    assert effective_speech_ms(900, 900, sp, 20.0) == 0


def test_sample_too_short_uses_effective_speech_length():
    cues = {1: {"index": 1, "start_ms": 0, "end_ms": 3000}, 2: {"index": 2, "start_ms": 4000, "end_ms": 7000}}
    emb = {1: T_VEC, 2: T_VEC}
    ok = evaluate_sample_quality(cues_by_id=cues, sample_ids=[1, 2], embeddings=emb, other_centroids=[])
    assert ok == []
    issues = evaluate_sample_quality(
        cues_by_id=cues, sample_ids=[1, 2], embeddings=emb, other_centroids=[], speech_ms={1: 300, 2: 2500},
    )
    assert [(i["cue_id"], i["kind"]) for i in issues] == [(1, "too_short")]


def test_auto_cluster_cannot_outvote_human_reference():
    # 参照1件に対し、参照と 0.65 以上一致する自動クラスタ（少しずれた声）を補助統合する
    drift = l2_normalize(np.array([0.8, 0.0, 0.6, 0.0], dtype=np.float32))
    cues = [{"index": 1, "start_ms": 0, "end_ms": 3000}]
    emb = {1: T_VEC}
    for i in range(2, 30):
        cues.append({"index": i, "start_ms": i * 4000, "end_ms": i * 4000 + 3000})
        emb[i] = drift
    ref, others = build_speaker_centroids(cues=cues, embeddings=emb, sample_ids=[1])
    assert others == []
    # 自動クラスタがサンプル件数以下なら、段階1（サンプル1票＋クラスタ1票の単純平均）と同一の参照になる
    cluster = l2_normalize(np.mean([T_VEC] + [drift] * 28, axis=0))  # サンプルcue自身もクラスタに入る
    assert np.allclose(ref, l2_normalize(np.mean([T_VEC, cluster], axis=0)), atol=1e-6)
    # 自動クラスタが複数あっても、参照サンプル1件に対して自動側は1票分までしか寄らない
    drift2 = l2_normalize(np.array([0.8, 0.0, 0.0, 0.6], dtype=np.float32))
    for i in range(30, 60):
        cues.append({"index": i, "start_ms": i * 4000, "end_ms": i * 4000 + 3000})
        emb[i] = drift2
    ref3, _ = build_speaker_centroids(cues=cues, embeddings=emb, sample_ids=[1])
    old_style = l2_normalize(T_VEC + drift + drift2)  # 旧方式：サンプル1票＋クラスタ2票
    assert cosine_similarity(ref3, T_VEC) > cosine_similarity(old_style, T_VEC)


def test_split_boundary_maps_word_boundary_onto_standard_text():
    cue = {"index": 9, "start_ms": 10_000, "end_ms": 17_000, "text": "前半の発話です 後半は別の人"}
    words = [
        {"start_ms": 10_000, "end_ms": 11_600, "word": " 前半の"},
        {"start_ms": 11_700, "end_ms": 13_300, "word": "発話です"},
        {"start_ms": 13_500, "end_ms": 15_100, "word": " 後半は"},
        {"start_ms": 15_200, "end_ms": 16_900, "word": "別の人"},
    ]
    cands = split_boundary_candidates(cue=cue, words=words)
    assert [(c["boundary_ms"], c["left_text"], c["right_text"]) for c in cands] == [
        (11_650, "前半の", "発話です 後半は別の人"),
        (13_400, "前半の発話です", "後半は別の人"),
        (15_150, "前半の発話です 後半は", "別の人"),
    ]
    assert cands[1]["natural_break"] is True and cands[1]["gap_ms"] == 200
    assert cands[0]["natural_break"] is False

    # 1.5秒未満の端切れ候補は除外される
    short_cue = {"index": 9, "start_ms": 10_000, "end_ms": 16_000, "text": "前半の発話です 後半は別の人"}
    short_words = [
        {"start_ms": 10_000, "end_ms": 11_400, "word": " 前半の"},
        {"start_ms": 11_500, "end_ms": 12_900, "word": "発話です"},
        {"start_ms": 13_100, "end_ms": 14_500, "word": " 後半は"},
        {"start_ms": 14_600, "end_ms": 15_800, "word": "別の人"},
    ]
    assert [c["boundary_ms"] for c in split_boundary_candidates(cue=short_cue, words=short_words)] == [13_000]

    # 再認識本文が標準本文と大きく異なる場合は分割しない
    wrong = [dict(w, word="あいうえお") for w in words]
    assert split_boundary_candidates(cue=cue, words=wrong) == []

    # 対抗話者 S0x が存在しない場合は分割しない（T01+UNK 端切れ防止）
    assert choose_split(
        candidates=cands,
        part_embeddings=[(T_VEC, O_VEC), (T_VEC, O_VEC), (T_VEC, T_VEC)],
        ref_target=T_VEC,
        other_centroids=[],
    ) is None

    # 対抗話者 S01 あり：T01 + UNK（第三軸ノイズ）は拒否し、T01 + S01 の境界を採用する
    u_vec = l2_normalize(np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32))
    chosen = choose_split(
        candidates=cands,
        part_embeddings=[(T_VEC, u_vec), (T_VEC, O_VEC), (T_VEC, T_VEC)],
        ref_target=T_VEC,
        other_centroids=[("S01", O_VEC)],
    )
    assert chosen is not None and chosen["boundary_ms"] == 13_400
    assert chosen["left"][0] == "target_candidate" and chosen["right"][0] == "other"
    assert choose_split(
        candidates=cands[:1], part_embeddings=[(T_VEC, T_VEC)], ref_target=T_VEC, other_centroids=[("S01", O_VEC)],
    ) is None


def test_choose_split_uses_contrast_margin_and_prefers_natural_break_on_tie():
    """対象類似度差 dSt ではなく対比マージン差で選び、僅差時は自然な区切りを優先する。"""
    cands = [
        {"boundary_ms": 11_500, "left_text": "端切れ", "right_text": "残り", "gap_ms": 0, "natural_break": False},
        {"boundary_ms": 13_500, "left_text": "前半文。", "right_text": "後半文", "gap_ms": 200, "natural_break": True},
        {"boundary_ms": 14_000, "left_text": "前半文。後半", "right_text": "文", "gap_ms": 0, "natural_break": False},
    ]
    # 候補0: 汚染された端切れ（LはS01混入、Rはstが低いがsoも低い）-> dSt は大きいがマージン差は小さい
    l_polluted = l2_normalize(np.array([0.65, 0.50, 0.57, 0.0], dtype=np.float32))
    r_weak_o = l2_normalize(np.array([0.15, 0.55, 0.82, 0.0], dtype=np.float32))
    # 候補1（自然な区切り）と候補2（語の途中）: どちらも高マージン差で僅差（<=0.05）
    l_clean = l2_normalize(np.array([0.75, 0.20, 0.63, 0.0], dtype=np.float32))
    r_clean = l2_normalize(np.array([0.25, 0.78, 0.57, 0.0], dtype=np.float32))
    l_slightly_higher = l2_normalize(np.array([0.76, 0.19, 0.62, 0.0], dtype=np.float32))
    r_slightly_higher = l2_normalize(np.array([0.24, 0.79, 0.56, 0.0], dtype=np.float32))

    chosen = choose_split(
        candidates=cands,
        part_embeddings=[
            (l_polluted, r_weak_o),
            (l_clean, r_clean),
            (l_slightly_higher, r_slightly_higher),
        ],
        ref_target=T_VEC,
        other_centroids=[("S01", O_VEC)],
    )
    assert chosen is not None and chosen["boundary_ms"] == 13_500


def test_detect_speaker_switch_requires_confident_sides_for_regular_cues():
    """通常cueでは対抗側が OTHER_SIM_THRESHOLD(0.50) 未満の揺れで誤発火しない。"""
    weak_o = l2_normalize(np.array([0.15, 0.42, 0.89, 0.0], dtype=np.float32))
    assert detect_speaker_switch(T_VEC, weak_o, T_VEC, [("S01", O_VEC)], require_confident_sides=False) is True
    assert detect_speaker_switch(T_VEC, weak_o, T_VEC, [("S01", O_VEC)], require_confident_sides=True) is False
    assert detect_speaker_switch(T_VEC, O_VEC, T_VEC, [("S01", O_VEC)], require_confident_sides=True) is True


def test_split_boundary_checks_effective_speech_and_prioritizes_switch_points():
    # 有効発話長が左片 800ms しか無い境界は除外する
    cue = {"index": 1, "start_ms": 0, "end_ms": 6000, "text": "んー これ 次の発話です"}
    words = [
        {"start_ms": 0, "end_ms": 1800, "word": "んー これ"},
        {"start_ms": 1900, "end_ms": 6000, "word": " 次の発話です"},
    ]
    sp = np.zeros(300, dtype=np.float32)  # 20ms/frame
    sp[50:90] = 0.9    # 1000-1800ms (800ms のみ有効発話)
    sp[95:280] = 0.9   # 1900-5600ms (3700ms 有効発話)
    assert split_boundary_candidates(cue=cue, words=words, speech_prob=sp, frame_ms=20.0) == []

    # 12件を超える候補では pyannote 切替点近傍・自然区切りが優先保持される
    long_words = [
        {"start_ms": i * 500, "end_ms": i * 500 + (300 if i == 10 else 480), "word": f"語{i}。" if i == 10 else f"語{i}"}
        for i in range(24)
    ]
    long_cue = {"index": 2, "start_ms": 0, "end_ms": 12_000, "text": "".join(w["word"] for w in long_words)}
    cands = split_boundary_candidates(cue=long_cue, words=long_words, switch_points_ms=[5400])
    assert len(cands) == 12
    assert any(c["boundary_ms"] == 5400 and c["natural_break"] for c in cands)


def test_localize_split_candidates_snaps_to_changepoint_and_rejects_flat_or_far():
    """短窓ANOVA変化点検出が真の切替点へスナップし、遠すぎる境界や非ステップ混在を弾く。"""
    spans = split_window_spans(0, 7500)
    centers = [(s + e) // 2 for s, e in spans]
    # 0〜3400ms が S01、3400〜7500ms が T01 のステップ音声を模擬
    vecs = [O_VEC if c < 3400 else T_VEC for c in centers]
    cands = [
        {"boundary_ms": 1800, "left_text": "遠い", "right_text": "残", "gap_ms": 200, "natural_break": True},
        {"boundary_ms": 3160, "left_text": "ですよ", "right_text": "いやー", "gap_ms": 50, "natural_break": True},
        {"boundary_ms": 3500, "left_text": "ですよ い", "right_text": "やー", "gap_ms": 0, "natural_break": False},
        {"boundary_ms": 3960, "left_text": "ですよ いやー行", "right_text": "きたい", "gap_ms": 0, "natural_break": False},
    ]
    ranked = localize_split_candidates(
        candidates=cands, cue_start_ms=0, cue_end_ms=7500,
        window_centers_ms=centers, window_embeddings=vecs,
        ref_target=T_VEC, other_centroids=[("S01", O_VEC)],
    )
    # 1800ms（dt > 850ms）は除外され、スナップ範囲内の自然区切り 3160ms が最優先（rank=0）
    assert [c["boundary_ms"] for c in ranked] == [3160, 3500, 3960]
    assert ranked[0]["localization_rank"] == 0

    # choose_split は全体2分割の台地上の僅差ズレより localization_rank を優先し、T01+S01 検証を通す
    l_slight_pollute = l2_normalize(np.array([0.20, 0.90, 0.38, 0.0], dtype=np.float32))
    r_clean_t = l2_normalize(np.array([0.92, 0.15, 0.36, 0.0], dtype=np.float32))
    chosen = choose_split(
        candidates=ranked,
        part_embeddings=[
            (l_slight_pollute, r_clean_t),  # rank 0 (3160ms): T01+S01 合格
            (O_VEC, T_VEC),                 # rank 1 (3500ms): 全体dMは高いが rank 1
            (O_VEC, T_VEC),
        ],
        ref_target=T_VEC,
        other_centroids=[("S01", O_VEC)],
    )
    assert chosen is not None and chosen["boundary_ms"] == 3160

    # 話者が交互に何度も入れ替わる（ステップ構造がない R^2 < 0.25）場合は分割候補を出さない
    oscillating = [T_VEC if (i % 2 == 0) else O_VEC for i in range(len(centers))]
    assert localize_split_candidates(
        candidates=cands, cue_start_ms=0, cue_end_ms=7500,
        window_centers_ms=centers, window_embeddings=oscillating,
        ref_target=T_VEC, other_centroids=[("S01", O_VEC)],
    ) == []


def test_split_expands_space_inside_word_and_snaps_trailing_chars_to_space():
    """語内部の空白展開・空白境界の緩和スナップ・直近空白へのテキスト吸着（planA-e8）を検証する。"""
    # 1) 1語トークン内部に空白がある場合も文字数比で按分展開し、空白位置を natural_break 候補にする
    cue = {"index": 475, "start_ms": 0, "end_ms": 7000, "text": "今多分誰も見てない タコピースクイーズ"}
    words = [
        {"start_ms": 0, "end_ms": 1100, "word": "今多分誰も見て"},
        {"start_ms": 1100, "end_ms": 3340, "word": "ない タ"},
        {"start_ms": 3340, "end_ms": 7000, "word": "コピースクイーズ"},
    ]
    cands = split_boundary_candidates(cue=cue, words=words, max_boundaries=None)
    space_cand = next((c for c in cands if c["left_text"] == "今多分誰も見てない"), None)
    assert space_cand is not None
    assert space_cand["right_text"] == "タコピースクイーズ"
    assert space_cand["natural_break"] is True
    assert 1100 < space_cand["boundary_ms"] < 3340

    # 2) 短いcueでポーズを挟み gain_ratio が 0.30〜0.50 の間でも、natural_break は足切りせず語中より優先する
    short_spans = split_window_spans(0, 4540)
    short_centers = [(s + e) // 2 for s, e in short_spans]
    short_vecs = [O_VEC if c < 2550 else T_VEC for c in short_centers]
    short_cands = [
        {"boundary_ms": 2040, "left_text": "実際もそうなっていらっしゃいますね", "right_text": "まあ人間が増えてるかどうか", "gap_ms": 100, "natural_break": True},
        {"boundary_ms": 2740, "left_text": "実際もそうなっていらっしゃいますね ま", "right_text": "あ人間が増えてるかどうか", "gap_ms": 0, "natural_break": False},
    ]
    ranked = localize_split_candidates(
        candidates=short_cands, cue_start_ms=0, cue_end_ms=4540,
        window_centers_ms=short_centers, window_embeddings=short_vecs,
        ref_target=T_VEC, other_centroids=[("S01", O_VEC)],
    )
    assert ranked and ranked[0]["boundary_ms"] == 2040 and ranked[0]["natural_break"] is True

    # 3) 非自然区切りが選ばれた場合でも、左末尾1〜3文字の直前の空白へ本文を吸着し文字を欠落させない
    for left, right, exp_l, exp_r in (
        ("今多分誰も見てない タ", "コピースクイーズ", "今多分誰も見てない", "タコピースクイーズ"),
        ("実際もそうなっていらっしゃいますね ま", "あ人間が増えてるかどうか", "実際もそうなっていらっしゃいますね", "まあ人間が増えてるかどうか"),
        ("やめちゃったこれ こちら", "も神ゆき子は", "やめちゃったこれ", "こちらも神ゆき子は"),
        ("やめちゃったこれ こちらは別", "の話です", "やめちゃったこれ こちらは別", "の話です"),  # 4文字超は吸着しない
    ):
        cand = [{"boundary_ms": 3340, "left_text": left, "right_text": right, "gap_ms": 0, "natural_break": False}]
        chosen = choose_split(
            candidates=cand, part_embeddings=[(O_VEC, T_VEC)], ref_target=T_VEC, other_centroids=[("S01", O_VEC)],
        )
        assert chosen is not None
        assert (chosen["left_text"], chosen["right_text"]) == (exp_l, exp_r)
        assert "".join((chosen["left_text"] + chosen["right_text"]).split()) == "".join((left + right).split())


def _pipeline_request() -> dict:
    cues = [{"index": i, "start_ms": (i - 1) * 4000, "end_ms": (i - 1) * 4000 + 3000, "text": f"対象{i}"} for i in range(1, 6)]
    cues += [{"index": i, "start_ms": (i - 1) * 4000, "end_ms": (i - 1) * 4000 + 3000, "text": f"他話者{i}"} for i in range(6, 10)]
    cues.append({"index": 10, "start_ms": 40_000, "end_ms": 46_000, "text": "前半の発話です後半は別の人"})
    return {
        "standard_cues": cues, "sample_ids": [1, 2, 3], "duration_ms": 50_000,
        "pyannote_model_file": "py.onnx", "wespeaker_model_file": "ws.onnx", "whisper_model_dir": "w",
        "language": "ja", "device": "cpu", "compute_type": "int8",
    }


def test_pipeline_splits_switching_cue_and_keeps_original_once(tmp_path):
    def fake_py(_wav, _mf, _dur):
        return np.full(2500, 0.9, dtype=np.float32), np.zeros(2500, dtype=np.float32), 20.0, [43_000]

    def fake_emb(_wav, _mf, spans):
        out = {}
        for key, s, e in spans:
            if key >= 200_000:
                out[key] = T_VEC if (s + e) / 2 < 43_000 else O_VEC  # 短窓：43sで T01->S01 切替
            elif key >= 100_000:
                out[key] = T_VEC if key % 2 == 0 else O_VEC         # 分割境界：左=対象・右=S01
            elif key < 0:
                out[key] = T_VEC if key % 2 else O_VEC              # 前後半：前半=対象・後半=S01（話者切替）
            elif 6 <= key <= 9:
                out[key] = O_VEC                                    # 対抗話者クラスタ S01 を形成
            else:
                out[key] = T_VEC
        return out

    def fake_reasr(_wav, _cands, *_args, split_cues=None, **_kwargs):
        assert [c["index"] for c in split_cues] == [10]
        return [{"kind": "words", "cue_id": 10, "words": [
            {"start_ms": 40_000, "end_ms": 42_900, "word": "前半の発話です"},
            {"start_ms": 43_100, "end_ms": 46_000, "word": "後半は別の人"},
        ]}]

    res = run_worker_pipeline(tmp_path / "x.wav", _pipeline_request(),
                              pyannote_fn=fake_py, embed_fn=fake_emb, reasr_fn=fake_reasr)
    rows = [e for e in res["standard_events"] if e["cue_id"] == 10]
    assert res["split_count"] == 1
    assert [(r["merge_op"], r["start_ms"], r["end_ms"], r["text"], r["speaker_role"]) for r in rows] == [
        ("split", 40_000, 43_000, "前半の発話です", "target_candidate"),
        ("split", 43_000, 46_000, "後半は別の人", "unknown"),
    ]
    origs = [n for n in res["note_events"] if n["note_kind"] == "orig"]
    assert origs == [{"note_kind": "orig", "cue_id": 10, "start_ms": 40_000, "end_ms": 46_000, "text": "前半の発話です後半は別の人"}]
    # 分割できなかった場合は従来どおり amb=1 の標準行を保つ
    res2 = run_worker_pipeline(tmp_path / "x.wav", _pipeline_request(), pyannote_fn=fake_py, embed_fn=fake_emb,
                               reasr_fn=lambda *_a, **_k: [])
    kept = [e for e in res2["standard_events"] if e["cue_id"] == 10]
    assert len(kept) == 1 and kept[0]["ambiguous_conflict"] and kept[0].get("merge_op", "standard") == "standard"
    assert res2["note_events"] == []


def test_pipeline_split_outputs_other_side_as_unknown(tmp_path):
    """分割の他の人側は話者不明で出し、根拠スコアと対象話者側は残す（2026-12-14 利用者決定）。"""
    def fake_py(_wav, _mf, _dur):
        return np.full(2500, 0.9, dtype=np.float32), np.zeros(2500, dtype=np.float32), 20.0, [43_000]

    def fake_emb(_wav, _mf, spans):
        out = {}
        for key, s, e in spans:
            if key >= 200_000:
                out[key] = T_VEC if (s + e) / 2 < 43_000 else O_VEC
            elif key >= 100_000:
                out[key] = T_VEC if key % 2 == 0 else O_VEC
            elif key < 0:
                out[key] = T_VEC if key % 2 else O_VEC
            else:
                out[key] = O_VEC if 6 <= key <= 9 else T_VEC
        return out

    def fake_reasr(*_args, **_kwargs):
        return [{"kind": "words", "cue_id": 10, "words": [
            {"start_ms": 40_000, "end_ms": 42_900, "word": "前半の発話です"},
            {"start_ms": 43_100, "end_ms": 46_000, "word": "後半は別の人"},
        ]}]

    res = run_worker_pipeline(tmp_path / "x.wav", _pipeline_request(),
                              pyannote_fn=fake_py, embed_fn=fake_emb, reasr_fn=fake_reasr)
    target, other = [e for e in res["standard_events"] if e["cue_id"] == 10]
    assert (target["speaker_role"], target["speaker_id"], target["speaker_quality"]) == ("target_candidate", "T01", "normal")
    assert (other["speaker_role"], other["speaker_id"], other["speaker_quality"]) == ("unknown", None, "uncertain")
    assert other["speaker_short"] is False  # 3秒の片なので「短くて判定できない」扱いにしない
    assert other["sim_target"] is not None and other["sim_other"] is not None


def _meta() -> ExtendedAssMeta:
    return ExtendedAssMeta(
        session_id="s", segment_id="g", segment_no=1, duration_ms=60_000, started_at=None, sync_method=None,
        speech_generation="1-2", speech_from_last_good=False, samples=[], srt_state="valid", sync_offset_ms=0,
        timeline_shift_enabled=True, timeline_shifts=[], media_write_delta_ms=None, received_fallback_count=0,
        outside_comment_count=0, gap_excluded_comment_count=0, collection_gaps=[], result_kind="completed",
        partial_reasons=[], sample_quality_issues=[], models_used={}, speech_language="ja", speech_device="cpu",
        pipeline_version="planA-c1",
    )


def test_render_scores_version_and_check_validates_split(tmp_path):
    ev = ExtendedSpeechEvent("E0001", 0, 1000, "x", standard_cue_id=1, speaker_role="target_candidate",
                             speaker_id="T01", sim_target=0.6234, sim_other=-0.05)
    assert format_speech_effect(ev) == "id=E0001;cue=1;st=0.62;so=-0.05"
    speech = [
        ExtendedSpeechEvent("E0001", 1000, 3000, "前半", standard_cue_id=1, merge_op="split",
                            speaker_role="target_candidate", speaker_id="T01", sim_target=0.7, asr_avg_logprob=-0.9),
        ExtendedSpeechEvent("E0002", 3000, 5000, "後半", standard_cue_id=1, merge_op="split",
                            speaker_role="unknown", speaker_quality="uncertain", sim_target=0.1),
    ]
    assert "asr_lp=" not in format_speech_effect(speech[0])
    assert "asr_lp=" not in format_speech_effect(
        ExtendedSpeechEvent("E0003", 1000, 5000, "補完後", merge_op="partial_complement", asr_avg_logprob=-0.9)
    )
    notes = [
        ExtendedNoteEvent("N0001", 1000, 5000, "前半 後半", note_kind="orig", standard_cue_id=1),
        ExtendedNoteEvent("N0002", 6000, 7000, "unadopted_speech_candidate duration_ms=1000 reason=low_logprob", note_kind="amb"),
    ]
    settings = {"speech_font_size": 48, "comment_font_size": 36, "outline_width": 2, "shadow_width": 1, "font_name": "X"}
    content = render_extended_ass(meta=_meta(), speech_events=speech, note_events=notes, comment_events=[],
                                  width=1920, height=1080, ass_settings=settings).decode("utf-8-sig")
    assert "; pipeline_version=planA-c1" in content
    assert any(line.startswith("; legend_score:") and "確率ではなく" in line for line in content.splitlines())
    parsed = parse_extended_ass(content)
    first = next(e for e in parsed["events"] if e["kind"] == "speech")
    assert first["sim_target"] == 0.7 and first["notes"][0]["note_kind"] == "orig"

    spec = importlib.util.spec_from_file_location(
        "extended_ass_eval", Path(__file__).resolve().parents[1] / "scripts" / "extended_ass_eval.py",
    )
    ev_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ev_mod)
    srt = tmp_path / "speech.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:05,000\n前半 後半\n", encoding="utf-8")
    ass = tmp_path / "a_extended.ass"
    ass.write_text(content, encoding="utf-8-sig")
    assert ev_mod.run_check(ass, srt, None)["ok"] is True
    # 分割本文が原文と食い違えば本文改変として検出する
    ass.write_text(content.replace(",後半\n", ",後半です\n"), encoding="utf-8-sig")
    assert ev_mod.run_check(ass, srt, None)["standard_text_mismatch"] == [1]
