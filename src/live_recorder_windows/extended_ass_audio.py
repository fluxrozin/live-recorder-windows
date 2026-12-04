"""拡張ASS 案A（非PyTorch・ONNX Runtime + faster-whisper）の純粋音声・話者推定アルゴリズム。"""

from __future__ import annotations

import math
import wave
from pathlib import Path

import numpy as np

from .speech_quality import _HALLUCINATIONS, _char_loop, _clause_repeats, _has_lexical, _normalize

SAMPLE_RATE = 16_000
PYANNOTE_WINDOW_SAMPLES = 160_000  # 10.0秒
PYANNOTE_STEP_SAMPLES = 80_000     # 5.0秒（50%オーバーラップ）

# 段階1で確定した内部定数（DESIGN: docs/extended-ass-design.md#extended-ass-poc-decisions）
CLUSTER_MIN_CUE_MS = 1_500
CLUSTER_MAX_CUE_MS = 20_000
CLUSTER_SIM_THRESHOLD = 0.55
CLUSTER_SIM_FALLBACK = 0.50
# 凝集クラスタリングは O(n^3) のため、対象cueを時刻順の等間隔間引きで上限内に収める（重心構築のみに使用）
CLUSTER_MAX_CUES = 2_000
SAMPLE_BLEND_THRESHOLD = 0.65
# 参照との類似度が [TARGET_SIM_THRESHOLD, SAMPLE_BLEND_THRESHOLD) の自動クラスタは、対象とも他話者とも
# 断定できないため話者IDを付けない判定ガードとして保持する（単独配信フォールバックでの誤帰属防止）
GUARD_ID_PREFIX = "G"
TARGET_SIM_THRESHOLD = 0.50
OTHER_SIM_THRESHOLD = 0.50
CONTRAST_MARGIN_THRESHOLD = 0.10
SOLO_SIM_THRESHOLD = 0.52
SOLO_SWITCH_MAX_SIM = 0.30
SWITCH_MIN_CUE_MS = 4_000
SWITCH_MIN_HALF_SPEECH_MS = 1_500
SWITCH_SPEECH_THRESHOLD = 0.50
SAMPLE_MIN_SPEECH_MS = 500
REASR_MIN_DURATION_MS = 600
REASR_PAD_MS = 200
REASR_MAX_GAIN = 4.0
REASR_TARGET_RMS = 0.08
REASR_MAX_NO_SPEECH_PROB = 0.35
REASR_MIN_AVG_LOGPROB = -0.65
REASR_MAX_COMPRESSION_RATIO = 1.2

_REASR_STOCK_PHRASES = _HALLUCINATIONS | frozenset({
    "お疲れ様でした",
    "おつかれさまでした",
    "ありがとうございました",
    "ありがとうございます",
    "おやすみなさい",
    "おやすみです",
    "wwww",
    "www",
    "笑",
})


def read_wav_slice_float32(wav_path: Path, start_ms: int, end_ms: int) -> np.ndarray:
    """16kHz 16bit モノラル中間WAVから整数サンプル番号で正確にスライスする。"""
    with wave.open(str(wav_path), "rb") as reader:
        sr = reader.getframerate()
        ch = reader.getnchannels()
        sw = reader.getsampwidth()
        if sr != SAMPLE_RATE or ch != 1 or sw != 2:
            raise ValueError(f"16kHz 16bit モノラルWAVではありません: sr={sr} ch={ch} sw={sw}")
        total_frames = reader.getnframes()
        start_frame = max(0, min(total_frames, (int(start_ms) * sr) // 1000))
        end_frame = max(start_frame, min(total_frames, (int(end_ms) * sr) // 1000))
        reader.setpos(start_frame)
        raw = reader.readframes(end_frame - start_frame)
    if not raw:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def wav_duration_ms(wav_path: Path) -> int:
    with wave.open(str(wav_path), "rb") as reader:
        return round(reader.getnframes() * 1000 / reader.getframerate())


def _hz_to_mel_kaldi(hz: np.ndarray | float) -> np.ndarray | float:
    return 1127.0 * np.log(1.0 + np.asarray(hz, dtype=np.float64) / 700.0)


def _mel_filterbank_kaldi(num_bins: int = 80, n_fft: int = 512, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    fft_bin_width = sample_rate / n_fft
    mel_low = float(_hz_to_mel_kaldi(20.0))
    mel_high = float(_hz_to_mel_kaldi(sample_rate / 2.0))
    mel_delta = (mel_high - mel_low) / (num_bins + 1)
    freqs = np.arange(n_fft // 2 + 1, dtype=np.float64) * fft_bin_width
    mels = _hz_to_mel_kaldi(freqs)
    fb = np.zeros((n_fft // 2 + 1, num_bins), dtype=np.float32)
    for b in range(num_bins):
        left = mel_low + b * mel_delta
        center = mel_low + (b + 1) * mel_delta
        right = mel_low + (b + 2) * mel_delta
        fb[:, b] = np.maximum(0.0, np.minimum((mels - left) / (center - left), (right - mels) / (right - center))).astype(np.float32)
    return fb


_FBANK_MATRIX = _mel_filterbank_kaldi()


def compute_kaldi_fbank(waveform: np.ndarray, *, preemphasis: float = 0.97, cmvn: bool = True) -> np.ndarray:
    """WeSpeaker ResNet34-LM 用の Kaldi 互換80次元ログメルFbank (T, 80) を純NumPyで算出する。"""
    x = np.asarray(waveform, dtype=np.float32).reshape(-1)
    frame_len, frame_shift = 400, 160
    if x.size < frame_len:
        x = np.pad(x, (0, frame_len - x.size))
    x = x * 32768.0
    num_frames = 1 + (x.size - frame_len) // frame_shift
    strides = (x.strides[0] * frame_shift, x.strides[0])
    frames = np.lib.stride_tricks.as_strided(x, shape=(num_frames, frame_len), strides=strides).copy()
    frames -= frames.mean(axis=1, keepdims=True)
    if preemphasis > 0.0:
        shifted = np.empty_like(frames)
        shifted[:, 0] = frames[:, 0]
        shifted[:, 1:] = frames[:, :-1]
        frames = frames - preemphasis * shifted
    n = np.arange(frame_len, dtype=np.float32)
    povey = np.power(0.5 - 0.5 * np.cos(2.0 * math.pi * n / (frame_len - 1)), 0.85)
    frames *= povey[None, :]
    spec = np.fft.rfft(frames, n=512, axis=1)
    power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)
    feats = np.log(np.maximum(power @ _FBANK_MATRIX, np.finfo(np.float32).eps)).astype(np.float32)
    if cmvn and feats.shape[0] > 0:
        feats -= feats.mean(axis=0, keepdims=True)
    return feats


def powerset_to_speech_and_overlap(logits_7: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """pyannote-segmentation-3.0 の7クラスロジットから (speech_prob, overlap_prob) を算出する。"""
    shifted = logits_7 - np.max(logits_7, axis=-1, keepdims=True)
    exp = np.exp(shifted)
    probs = exp / np.sum(exp, axis=-1, keepdims=True)
    speech_prob = 1.0 - probs[:, 0]
    overlap_prob = probs[:, 4] + probs[:, 5] + probs[:, 6]
    return speech_prob.astype(np.float32), overlap_prob.astype(np.float32)


def l2_normalize(vector: np.ndarray) -> np.ndarray:
    v = np.asarray(vector, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(v))
    return v / norm if norm > 1e-12 else v


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    va = np.asarray(a, dtype=np.float32).reshape(-1)
    vb = np.asarray(b, dtype=np.float32).reshape(-1)
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb))
    return float(np.dot(va, vb) / denom) if denom > 1e-12 else 0.0


def compute_rms_dbfs(waveform: np.ndarray) -> float:
    x = np.asarray(waveform, dtype=np.float32).reshape(-1)
    if x.size == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(x * x)))
    return 20.0 * math.log10(rms) if rms > 1e-9 else -120.0


def normalize_for_reasr(waveform: np.ndarray, *, max_gain: float = REASR_MAX_GAIN) -> tuple[np.ndarray, float]:
    """局所再ASR用にゲイン上限（4.0x）付きで音量を正規化する。"""
    x = np.asarray(waveform, dtype=np.float32).reshape(-1)
    if x.size == 0:
        return x, 1.0
    rms = float(np.sqrt(np.mean(x * x)))
    if rms <= 1e-6:
        return x, 1.0
    gain = min(float(max_gain), max(0.5, REASR_TARGET_RMS / rms))
    scaled = np.clip(x * gain, -0.98, 0.98).astype(np.float32)
    return scaled, round(gain, 2)


def is_repetition_loop_text(text: str, duration_ms: int) -> bool:
    """標準SRTに含まれる長尺反復ループ等を speech_quality の規則で検知する。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if _clause_repeats(cleaned) or _char_loop(cleaned):
        return True
    if int(duration_ms) >= 25_000 and len(cleaned) >= 20:
        norm = _normalize(cleaned)
        if len(norm) >= 12 and len(set(norm)) <= 4:
            return True
    return False


def speech_balanced_halves(
    start_ms: int,
    end_ms: int,
    speech_prob: np.ndarray,
    frame_ms: float,
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """>=4s cueの話者切替検査用に、発話量が等しい前半／後半区間を返す。

    cue時間の単純2分割では末尾の無音・BGMが片側へ偏り、同一話者でも埋め込みが乖離する。
    pyannote発話確率で前後の非発話を除き、発話フレーム数が半々になる位置で分割する。
    各半分の発話が SWITCH_MIN_HALF_SPEECH_MS 未満なら埋め込みが不安定なため検査しない。
    """
    if end_ms - start_ms < SWITCH_MIN_CUE_MS:
        return None
    n_frames = int(speech_prob.shape[0])
    if n_frames == 0 or frame_ms <= 0:
        mid = (start_ms + end_ms) // 2
        return (start_ms, mid), (mid, end_ms)
    sf = max(0, min(n_frames, int(math.floor(start_ms / frame_ms))))
    ef = max(sf, min(n_frames, int(math.ceil(end_ms / frame_ms))))
    active = np.flatnonzero(speech_prob[sf:ef] >= SWITCH_SPEECH_THRESHOLD)
    if active.size * frame_ms < 2 * SWITCH_MIN_HALF_SPEECH_MS:
        return None
    first_f = sf + int(active[0])
    last_f = sf + int(active[-1]) + 1
    split_f = sf + int(active[active.size // 2])
    s_ms = max(start_ms, round(first_f * frame_ms))
    e_ms = min(end_ms, round(last_f * frame_ms))
    mid_ms = max(s_ms, min(e_ms, round(split_f * frame_ms)))
    if mid_ms <= s_ms or e_ms <= mid_ms:
        return None
    return (s_ms, mid_ms), (mid_ms, e_ms)


def agglomerative_cosine_clusters(embeddings: np.ndarray, threshold: float) -> list[list[int]]:
    """L2正規化重心同士のコサイン類似度で併合する貪欲凝集クラスタリング（大きいクラスタ順）。

    併合ごとに重心の類似度行列を再計算するため O(n^3)。呼び出し側で件数上限を設ける。
    """
    n = int(embeddings.shape[0])
    if n == 0:
        return []
    normed = np.stack([l2_normalize(embeddings[i]) for i in range(n)], axis=0)
    clusters: list[list[int]] = [[i] for i in range(n)]
    centroids: list[np.ndarray] = [normed[i] for i in range(n)]
    while len(clusters) > 1:
        mat = np.stack(centroids, axis=0)
        sim = mat @ mat.T
        np.fill_diagonal(sim, -2.0)
        flat = int(np.argmax(sim))
        i, j = divmod(flat, len(clusters))
        if float(sim[i, j]) < threshold:
            break
        if i > j:
            i, j = j, i
        merged = clusters[i] + clusters[j]
        clusters[i] = merged
        centroids[i] = l2_normalize(np.mean(normed[merged], axis=0))
        clusters.pop(j)
        centroids.pop(j)
    clusters.sort(key=len, reverse=True)
    return clusters


def build_speaker_centroids(
    *,
    cues: list[dict],
    embeddings: dict[int, np.ndarray],
    sample_ids: list[int],
    overlap_ratios: dict[int, float] | None = None,
) -> tuple[np.ndarray | None, list[tuple[str, np.ndarray]]]:
    """利用者サンプルを必須アンカー ref_target とし、対抗話者クラスタ重心を構築する。

    戻り値の重心一覧には、話者IDを付ける対抗話者 `S0x` と、参照に近いが対象と断定できない
    判定ガード `G0x` が含まれる（`labelled_centroids` で `S0x` だけを取り出せる）。
    """
    sample_vecs = [embeddings[cid] for cid in sample_ids if cid in embeddings]
    if not sample_vecs:
        return None, []
    ref_target = l2_normalize(np.mean(sample_vecs, axis=0))

    clean_ids = [
        int(c["index"])
        for c in cues
        if int(c["index"]) in embeddings
        and CLUSTER_MIN_CUE_MS <= (int(c["end_ms"]) - int(c["start_ms"])) <= CLUSTER_MAX_CUE_MS
        and (overlap_ratios or {}).get(int(c["index"]), 0.0) < 0.50
    ]
    if len(clean_ids) < 3:
        return ref_target, []
    if len(clean_ids) > CLUSTER_MAX_CUES:
        picks = np.unique(np.linspace(0, len(clean_ids) - 1, CLUSTER_MAX_CUES).round().astype(int))
        clean_ids = [clean_ids[int(i)] for i in picks]

    min_size = max(3, min(15, int(len(clean_ids) * 0.08)))
    mat = np.stack([embeddings[cid] for cid in clean_ids], axis=0)
    clusters = [cls for cls in agglomerative_cosine_clusters(mat, CLUSTER_SIM_THRESHOLD) if len(cls) >= min_size]
    if not clusters:
        clusters = [cls for cls in agglomerative_cosine_clusters(mat, CLUSTER_SIM_FALLBACK) if len(cls) >= min_size]

    other_centroids: list[tuple[str, np.ndarray]] = []
    target_blend: list[np.ndarray] = list(sample_vecs)
    other_idx = 1
    guard_idx = 1
    for cls in clusters:
        centroid = l2_normalize(np.mean(mat[cls], axis=0))
        sim_to_ref = cosine_similarity(centroid, ref_target)
        if sim_to_ref >= SAMPLE_BLEND_THRESHOLD:
            target_blend.append(centroid)
        elif sim_to_ref < TARGET_SIM_THRESHOLD:
            other_centroids.append((f"S{other_idx:02d}", centroid))
            other_idx += 1
        else:
            other_centroids.append((f"{GUARD_ID_PREFIX}{guard_idx:02d}", centroid))
            guard_idx += 1
    final_target = l2_normalize(np.mean(target_blend, axis=0))
    return final_target, other_centroids


def labelled_centroids(centroids: list[tuple[str, np.ndarray]]) -> list[tuple[str, np.ndarray]]:
    """判定ガード `G0x` を除き、話者IDを付ける対抗話者 `S0x` の重心だけを返す。"""
    return [(sid, vec) for sid, vec in centroids if not sid.startswith(GUARD_ID_PREFIX)]


def evaluate_sample_quality(
    *,
    cues_by_id: dict[int, dict],
    sample_ids: list[int],
    embeddings: dict[int, np.ndarray],
    other_centroids: list[tuple[str, np.ndarray]],
    subwindow_embeddings: dict[int, tuple[np.ndarray, np.ndarray]] | None = None,
    ref_target: np.ndarray | None = None,
) -> list[dict]:
    """参照サンプルの有効長・話者切替・LOO一貫性・対抗クラスタ優位を検査し異常一覧を返す。

    混線（話者切替）は通常cueと同じ段階1検証済みの前半／後半マージン比較で判定する。
    参照は自己混入を避けるため他サンプル重心（LOO）を優先し、単一サンプル時のみ ref_target を使う。
    """
    issues: list[dict] = []
    valid_vecs = {cid: embeddings[cid] for cid in sample_ids if cid in embeddings}
    for cid in sample_ids:
        cue = cues_by_id.get(cid)
        if cue is None or cid not in valid_vecs:
            issues.append({"cue_id": cid, "kind": "missing", "reason": "参照音声を取得できません"})
            continue
        dur = int(cue["end_ms"]) - int(cue["start_ms"])
        if dur < SAMPLE_MIN_SPEECH_MS:
            issues.append({"cue_id": cid, "kind": "too_short", "reason": f"有効発話長が不足しています（{dur}ms）"})
            continue
        if subwindow_embeddings and cid in subwindow_embeddings:
            first_v, second_v = subwindow_embeddings[cid]
            rest_vecs = [vec for other_id, vec in valid_vecs.items() if other_id != cid]
            switch_ref = l2_normalize(np.mean(rest_vecs, axis=0)) if rest_vecs else ref_target
            if detect_speaker_switch(first_v, second_v, switch_ref, other_centroids):
                issues.append({"cue_id": cid, "kind": "mixed", "reason": "単一サンプル内で声の変化・混線が疑われます"})
                continue
        if len(valid_vecs) >= 2:
            rest = [vec for other_id, vec in valid_vecs.items() if other_id != cid]
            rest_centroid = l2_normalize(np.mean(rest, axis=0))
            sim_rest = cosine_similarity(valid_vecs[cid], rest_centroid)
            max_other = max((cosine_similarity(valid_vecs[cid], vec) for _, vec in other_centroids), default=-1.0)
            if max_other >= OTHER_SIM_THRESHOLD and (max_other - sim_rest) >= 0.15:
                issues.append({"cue_id": cid, "kind": "mismatch", "reason": "他話者クラスタに近く別話者混入の疑いがあります"})
            elif sim_rest < 0.35:
                issues.append({"cue_id": cid, "kind": "mismatch", "reason": f"他サンプルとの声の一致度が低い状態です（sim={sim_rest:.2f}）"})
    return issues


def classify_embedding(
    vec: np.ndarray,
    ref_target: np.ndarray | None,
    other_centroids: list[tuple[str, np.ndarray]],
) -> tuple[str, str | None]:
    """単一埋め込みを (speaker_role, speaker_id) へ分類する。

    判定ガード `G0x` が1件でもあれば単独配信フォールバックを使わず対比マージン判定とし、
    最も近い重心がガードの場合は話者IDを付けず unknown とする。
    """
    if ref_target is None:
        return "unknown", None
    sim_t = cosine_similarity(vec, ref_target)
    if not other_centroids:
        return ("target_candidate", "T01") if sim_t >= SOLO_SIM_THRESHOLD else ("unknown", None)
    best_other_id, best_other_sim = max(
        ((sid, cosine_similarity(vec, cvec)) for sid, cvec in other_centroids),
        key=lambda item: item[1],
    )
    margin = sim_t - best_other_sim
    if sim_t >= TARGET_SIM_THRESHOLD and margin >= CONTRAST_MARGIN_THRESHOLD:
        return "target_candidate", "T01"
    if (
        best_other_sim >= OTHER_SIM_THRESHOLD
        and margin <= -CONTRAST_MARGIN_THRESHOLD
        and not best_other_id.startswith(GUARD_ID_PREFIX)
    ):
        return "other", best_other_id
    return "unknown", None


def detect_speaker_switch(
    first_vec: np.ndarray,
    second_vec: np.ndarray,
    ref_target: np.ndarray | None,
    other_centroids: list[tuple[str, np.ndarray]],
) -> bool:
    """4秒以上cueの前半／後半で真の話者切替が起きているか判定する。"""
    if ref_target is None:
        return False
    if other_centroids:
        def _margin(v: np.ndarray) -> float:
            s_t = cosine_similarity(v, ref_target)
            s_o = max(cosine_similarity(v, cvec) for _, cvec in other_centroids)
            return s_t - s_o
        m1, m2 = _margin(first_vec), _margin(second_vec)
        return (m1 >= CONTRAST_MARGIN_THRESHOLD and m2 <= -CONTRAST_MARGIN_THRESHOLD) or (
            m1 <= -CONTRAST_MARGIN_THRESHOLD and m2 >= CONTRAST_MARGIN_THRESHOLD
        )
    # 対抗クラスタ不在（単独配信）：短い半区間同士の絶対類似度は同一話者でも0.3前後まで揺れるため、
    # 一方が対象話者に一致し、他方が背景話者水準（段階1実測の最大 sim_T=+0.298）まで離れた場合のみ切替とする。
    if cosine_similarity(first_vec, second_vec) >= SOLO_SWITCH_MAX_SIM:
        return False
    s1, s2 = cosine_similarity(first_vec, ref_target), cosine_similarity(second_vec, ref_target)
    return max(s1, s2) >= SOLO_SIM_THRESHOLD and min(s1, s2) < SOLO_SWITCH_MAX_SIM


def attribute_standard_cues(
    *,
    cues: list[dict],
    sample_ids: list[int],
    embeddings: dict[int, np.ndarray],
    overlap_ratios: dict[int, float] | None = None,
    subwindow_embeddings: dict[int, tuple[np.ndarray, np.ndarray]] | None = None,
) -> dict:
    """全標準cueの品質検査・話者帰属を実行し、イベント属性とサンプル品質異常を返す。"""
    cues_by_id = {int(c["index"]): c for c in cues}
    sample_set = set(sample_ids)
    ref_target, other_centroids = build_speaker_centroids(
        cues=cues, embeddings=embeddings, sample_ids=sample_ids, overlap_ratios=overlap_ratios,
    )
    # サンプル品質検査と話者切替検知は従来どおり話者IDを持つ対抗クラスタだけで判定する（ガードは帰属判定専用）
    speaker_centroids = labelled_centroids(other_centroids)
    sample_issues = evaluate_sample_quality(
        cues_by_id=cues_by_id,
        sample_ids=sample_ids,
        embeddings=embeddings,
        other_centroids=speaker_centroids,
        subwindow_embeddings=subwindow_embeddings,
        ref_target=ref_target,
    )
    suppress_target = bool(sample_issues)
    issue_by_cue = {int(item["cue_id"]): item for item in sample_issues}

    attributed: list[dict] = []
    for cue in cues:
        cid = int(cue["index"])
        dur = int(cue["end_ms"]) - int(cue["start_ms"])
        ov_flag = (overlap_ratios or {}).get(cid, 0.0) >= 0.35
        loop_flag = is_repetition_loop_text(str(cue.get("text", "")), dur)

        if loop_flag:
            attributed.append({
                "cue_id": cid,
                "start_ms": int(cue["start_ms"]),
                "end_ms": int(cue["end_ms"]),
                "text": str(cue["text"]),
                "speaker_role": "unknown",
                "speaker_id": None,
                "speaker_quality": "uncertain",
                "asr_quality": "uncertain",
                "overlap": ov_flag,
                "ambiguous_conflict": False,
                "sample_flagged": cid in sample_set,
            })
            continue

        if cid in sample_set:
            issue = issue_by_cue.get(cid)
            if issue and issue["kind"] in ("mixed", "mismatch"):
                role, sid, sq, flagged = "unknown", None, "uncertain", True
            elif issue:
                role, sid, sq, flagged = "target_sample", "T01", "uncertain", False
            else:
                role, sid, sq, flagged = "target_sample", "T01", "normal", False
            attributed.append({
                "cue_id": cid,
                "start_ms": int(cue["start_ms"]),
                "end_ms": int(cue["end_ms"]),
                "text": str(cue["text"]),
                "speaker_role": role,
                "speaker_id": sid,
                "speaker_quality": sq,
                "asr_quality": "normal",
                "overlap": ov_flag,
                "ambiguous_conflict": False,
                "sample_flagged": flagged,
            })
            continue

        if dur >= SWITCH_MIN_CUE_MS and subwindow_embeddings and cid in subwindow_embeddings:
            v1, v2 = subwindow_embeddings[cid]
            if detect_speaker_switch(v1, v2, ref_target, speaker_centroids):
                attributed.append({
                    "cue_id": cid,
                    "start_ms": int(cue["start_ms"]),
                    "end_ms": int(cue["end_ms"]),
                    "text": str(cue["text"]),
                    "speaker_role": "unknown",
                    "speaker_id": None,
                    "speaker_quality": "uncertain",
                    "asr_quality": "normal",
                    "overlap": ov_flag,
                    "ambiguous_conflict": True,
                    "sample_flagged": False,
                })
                continue

        vec = embeddings.get(cid)
        if vec is None:
            role, sid = "unknown", None
        else:
            role, sid = classify_embedding(vec, ref_target, other_centroids)
            if suppress_target and role == "target_candidate":
                role, sid = "unknown", None
        attributed.append({
            "cue_id": cid,
            "start_ms": int(cue["start_ms"]),
            "end_ms": int(cue["end_ms"]),
            "text": str(cue["text"]),
            "speaker_role": role,
            "speaker_id": sid,
            "speaker_quality": "normal" if role != "unknown" else "uncertain",
            "asr_quality": "normal",
            "overlap": ov_flag,
            "ambiguous_conflict": False,
            "sample_flagged": False,
        })

    return {
        "ref_target": ref_target,
        "other_centroids": other_centroids,
        "sample_issues": sample_issues,
        "suppress_target": suppress_target,
        "attributed": attributed,
    }


def find_unrecognized_candidates(
    *,
    speech_prob: np.ndarray,
    frame_ms: float,
    standard_cues: list[dict],
    duration_ms: int,
    speech_threshold: float = 0.50,
    min_duration_ms: int = REASR_MIN_DURATION_MS,
    pad_ms: int = REASR_PAD_MS,
) -> list[dict]:
    """pyannote発話区間から標準SRTと非重複の >=600ms 候補を抽出し、隣接標準cue境界へクランプする。"""
    n_frames = int(speech_prob.shape[0])
    if n_frames == 0 or duration_ms <= 0:
        return []
    active = speech_prob >= speech_threshold
    # 標準SRTで既にカバーされているフレームを除外
    covered = np.zeros(n_frames, dtype=bool)
    ordered_cues = sorted(standard_cues, key=lambda c: (int(c["start_ms"]), int(c["end_ms"])))
    for cue in ordered_cues:
        s_f = max(0, int(math.floor(int(cue["start_ms"]) / frame_ms)))
        e_f = min(n_frames, int(math.ceil(int(cue["end_ms"]) / frame_ms)))
        if e_f > s_f:
            covered[s_f:e_f] = True
    unrecognized = active & (~covered)

    candidates: list[dict] = []
    idx = 0
    while idx < n_frames:
        if not unrecognized[idx]:
            idx += 1
            continue
        start_f = idx
        while idx < n_frames and unrecognized[idx]:
            idx += 1
        end_f = idx
        start_ms = max(0, min(duration_ms, round(start_f * frame_ms)))
        end_ms = max(start_ms, min(duration_ms, round(end_f * frame_ms)))
        if end_ms - start_ms < min_duration_ms:
            continue
        prev_end = max((int(c["end_ms"]) for c in ordered_cues if int(c["end_ms"]) <= start_ms), default=0)
        next_start = min((int(c["start_ms"]) for c in ordered_cues if int(c["start_ms"]) >= end_ms), default=duration_ms)
        # 隣接標準cue境界へ厳密クランプ（境界にじみ二重認識の防止）
        pad_start_ms = max(prev_end, start_ms - pad_ms)
        pad_end_ms = min(next_start, end_ms + pad_ms)
        if pad_end_ms <= pad_start_ms:
            continue
        candidates.append({
            "start_ms": start_ms,
            "end_ms": end_ms,
            "pad_start_ms": pad_start_ms,
            "pad_end_ms": pad_end_ms,
            "duration_ms": end_ms - start_ms,
        })
    return candidates


def filter_reasr_utterance(
    *,
    text: str,
    start_ms: int,
    end_ms: int,
    no_speech_prob: float,
    avg_logprob: float,
    compression_ratio: float,
    standard_cues: list[dict],
) -> bool:
    """段階1確定の厳格フィルタ＋古典幻覚除外＋隣接標準cueテキスト重複ガード。"""
    cleaned = (text or "").strip()
    if not cleaned or end_ms <= start_ms:
        return False
    if no_speech_prob > REASR_MAX_NO_SPEECH_PROB:
        return False
    if avg_logprob < REASR_MIN_AVG_LOGPROB:
        return False
    if compression_ratio > REASR_MAX_COMPRESSION_RATIO:
        return False
    if not _has_lexical(cleaned):
        return False
    norm = _normalize(cleaned)
    if norm in _REASR_STOCK_PHRASES or _clause_repeats(cleaned) or _char_loop(cleaned):
        return False
    # 隣接500ms以内の標準cueと本文が重複・包含関係なら二重発話として除外
    for cue in standard_cues:
        if int(cue["end_ms"]) + 500 < start_ms or int(cue["start_ms"]) - 500 > end_ms:
            continue
        cue_norm = _normalize(str(cue.get("text", "")))
        if cue_norm and (norm == cue_norm or (len(norm) >= 4 and (norm in cue_norm or cue_norm in norm))):
            return False
    return True
