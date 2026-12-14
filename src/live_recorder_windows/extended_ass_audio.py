"""拡張ASS 案A（非PyTorch・ONNX Runtime + faster-whisper）の純粋音声・話者推定アルゴリズム。"""

from __future__ import annotations

import difflib
import math
import wave
from pathlib import Path

import numpy as np

from .speech_quality import _HALLUCINATIONS, _has_lexical, _normalize, is_video_thanks, looks_repetitive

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
# 同じ録画の別区間から切り出した参照サンプルのキー（標準cueの連番・半区間の負キーと重ならない）
EXTERNAL_SAMPLE_KEY_BASE = 1_000_000
SAMPLE_BLEND_THRESHOLD = 0.65
# 参照との類似度が [TARGET_SIM_THRESHOLD, SAMPLE_BLEND_THRESHOLD) の自動クラスタは、対象とも他話者とも
# 断定できないため話者IDを付けない判定ガードとして保持する（単独配信フォールバックでの誤帰属防止）
GUARD_ID_PREFIX = "G"
TARGET_SIM_THRESHOLD = 0.50
OTHER_SIM_THRESHOLD = 0.50
CONTRAST_MARGIN_THRESHOLD = 0.10
# 複数他話者（S01/S02等）間で最上位と次点が近接するときは誤帰属を避けて unknown に倒す（SPK-03）。
OTHER_INTER_MARGIN_THRESHOLD = 0.05
SOLO_SIM_THRESHOLD = 0.52
# 段階D（2026-12-04）：短い発話は埋め込みが不安定で、同一話者でも参照との類似度の分布が下がる
# （単独配信の対象話者判定の中央値 8秒以上0.70→1.5秒未満0.57）。対象話者の類似度しきい値だけを
# 1.5秒で0、0.5秒以下で最大0.07まで線形に下げる。対比マージン・他話者帰属・混在cue分割は緩めない
SHORT_SPEAKER_MS = 1_500
SHORT_SPEAKER_FLOOR_MS = 500
SHORT_SPEAKER_MAX_RELAX = 0.07
SOLO_SWITCH_MAX_SIM = 0.30
SWITCH_MIN_CUE_MS = 4_000
SWITCH_MIN_HALF_SPEECH_MS = 1_500
SWITCH_SPEECH_THRESHOLD = 0.50
SAMPLE_MIN_SPEECH_MS = 500
# 段階E（2026-12-04）：品質異常のサンプルは参照から外し、残りのサンプルで参照を作り直して再検査する。
# 残りが SAMPLE_MIN_KEPT 件未満、または除外数以下（過半を保てない）なら従来どおり対象候補の付与を控える
SAMPLE_MIN_KEPT = 2
REASR_MIN_DURATION_MS = 600
REASR_PAD_MS = 200
REASR_MAX_GAIN = 4.0
REASR_TARGET_RMS = 0.08
REASR_MAX_NO_SPEECH_PROB = 0.35
REASR_CORROBORATED_NO_SPEECH_LIMIT = 0.36
REASR_CORROBORATING_SPEECH_PROB = 0.90
REASR_CORROBORATED_MIN_LOGPROB = -0.45
REASR_MIN_AVG_LOGPROB = -0.65
REASR_MAX_COMPRESSION_RATIO = 1.2

# 段階C（2026-12-04）：アルゴリズム世代。閾値・特徴量の作り方を変えたら更新し、拡張ASSヘッダーへ出力する
PIPELINE_VERSION = "planA-e10"
# 標準cueの語がこれ未満の間で続く範囲は、本文がある範囲としてまとめる。
COVER_JOIN_GAP_MS = 1000

# 部分補完（comp）：標準cue境界へ隣接する同一話者の補完発話を1つの発話へ反映する
COMP_MAX_GAP_MS = 400
COMP_MAX_PER_CUE = 2
# 重複発話（ovl）：重なり確率の高い標準cue内で、別話者の同時発話だけを局所再ASRで拾う
OVL_MIN_MS = 1_000
OVL_MIN_RATIO = 0.35
OVL_MAX_CANDIDATES = 100
# 有効発話長は pyannote 発話確率 >= 0.50 のフレーム合計（参照サンプルの極短判定に使う）。
# 埋め込みは区間全体の音声で作る：発話部分だけの埋め込みは2人配信の実録画で相手話者クラスタ（17件）を
# 消して他話者帰属を0件にしたため採用しない（段階C診断、docs/extended-ass-design.md）
EFFECTIVE_SPEECH_THRESHOLD = 0.50
# 混在cueの単語時刻分割：各部分の最短長（WeSpeaker安定長1.5s・有効発話長にも適用）、一致率下限、候補上限
SPLIT_MIN_PART_MS = 1_500
SPLIT_NATURAL_MIN_PART_MS = 1_000
SPLIT_MIN_TEXT_RATIO = 0.80
SPLIT_MAX_BOUNDARIES = 12
SPLIT_MAX_CUES = 200
SPLIT_PAUSE_GAP_MS = 120
SPLIT_SWITCH_NEAR_MS = 700
SPLIT_MARGIN_TIE_EPS = 0.05
# planA-e7/e8：短窓スライディング WeSpeaker による1点変化点検出（ANOVA群間平方和）と語境界スナップ定数
SPLIT_WINDOW_MS = 800
SPLIT_HOP_MS = 150
SPLIT_SNAP_WINDOW_MS = 650
SPLIT_MAX_SNAP_OFFSET_MS = 850
SPLIT_SNAP_MIN_GAIN_RATIO = 0.50
SPLIT_NATURAL_SNAP_WINDOW_MS = 800
SPLIT_NATURAL_MAX_SNAP_OFFSET_MS = 1_000
SPLIT_NATURAL_MIN_GAIN_RATIO = 0.30
SPLIT_TEXT_SNAP_LEFT_MAX_CHARS = 3
SPLIT_TEXT_SNAP_RIGHT_MAX_CHARS = 2
SPLIT_MIN_R2 = 0.25
SPLIT_VERIFY_TOP_K = 8
_SPLIT_NONSTARTING_KANA = frozenset("ぁぃぅぇぉっゃゅょゎゕゖァィゥェォッャュョヮヵヶー")
_SPLIT_BOUNDARY_PUNCT = frozenset("。、！？!?…」』）)")
# 未採用候補のうち NOTE 注釈に残す理由。Whisperが発話と認めない候補（no_speech・本文なし）はBGM・物音が大半で
# LLMには雑音になるため残さず、発話として聞き取ったが品質基準を満たさなかった候補だけを残す
NOTE_REJECTION_REASONS = frozenset({"low_logprob", "repetitive"})

_REASR_STOCK_PHRASES = _HALLUCINATIONS | frozenset({
    "ご視聴ありがとうございました",
    "ご視聴ありがとうございます",
    "チャンネル登録よろしくお願いします",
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


def read_wav_slice_from_reader(reader: wave.Wave_read, start_ms: int, end_ms: int) -> np.ndarray:
    """開済みの16kHz 16bit モノラルWAVリーダーから整数サンプル番号で正確にスライスする。"""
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


def read_wav_slice_float32(wav_path: Path, start_ms: int, end_ms: int) -> np.ndarray:
    """16kHz 16bit モノラル中間WAVから整数サンプル番号で正確にスライスする。"""
    with wave.open(str(wav_path), "rb") as reader:
        return read_wav_slice_from_reader(reader, start_ms, end_ms)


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


def powerset_to_local_speakers(logits_7: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """pyannote-segmentation-3.0 の7クラスロジットから (speech_prob, overlap_prob, single_speaker_probs) を算出する。

    `single_speaker_probs` は形状 (T, 3) で、クラス 1〜3（局所話者1・2・3の純粋単一話者確率）を保持する。
    """
    shifted = logits_7 - np.max(logits_7, axis=-1, keepdims=True)
    exp = np.exp(shifted)
    probs = exp / np.sum(exp, axis=-1, keepdims=True)
    speech_prob = 1.0 - probs[:, 0]
    overlap_prob = probs[:, 4] + probs[:, 5] + probs[:, 6]
    single_speaker_probs = probs[:, 1:4]
    return (
        speech_prob.astype(np.float32),
        overlap_prob.astype(np.float32),
        single_speaker_probs.astype(np.float32),
    )


def powerset_to_speech_and_overlap(logits_7: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """pyannote-segmentation-3.0 の7クラスロジットから (speech_prob, overlap_prob) を算出する。"""
    speech_prob, overlap_prob, _ = powerset_to_local_speakers(logits_7)
    return speech_prob, overlap_prob


def extract_pure_speaker_segments(
    single_speaker_probs: np.ndarray,
    frame_ms: float,
    *,
    window_start_ms: int = 0,
    min_prob: float = 0.50,
    min_duration_ms: int = 1_000,
    merge_gap_ms: int = 150,
) -> list[dict]:
    """powerset の単一話者確率 (T, 3) から、連続した純粋単一話者サブ区間を抽出する。

    WeSpeaker ONNX はフレーム重み入力を持たないため、不連続フレームの継ぎ接ぎではなく
    連続した単一話者区間（>= min_duration_ms）単位で埋め込み抽出できるよう区間を返す。
    """
    if single_speaker_probs.ndim != 2 or single_speaker_probs.shape[1] != 3 or single_speaker_probs.shape[0] == 0:
        return []
    n_frames = int(single_speaker_probs.shape[0])
    dom_spk = np.argmax(single_speaker_probs, axis=1)
    dom_prob = single_speaker_probs[np.arange(n_frames), dom_spk]
    active = np.where(dom_prob >= min_prob, dom_spk, -1)

    raw_runs: list[list[int]] = []
    idx = 0
    while idx < n_frames:
        spk = int(active[idx])
        if spk < 0:
            idx += 1
            continue
        start_f = idx
        while idx < n_frames and int(active[idx]) == spk:
            idx += 1
        raw_runs.append([spk, start_f, idx])

    merged: list[list[int]] = []
    max_gap_frames = max(0, int(round(merge_gap_ms / frame_ms)))
    for spk, start_f, end_f in raw_runs:
        if merged and merged[-1][0] == spk and start_f - merged[-1][2] <= max_gap_frames:
            merged[-1][2] = end_f
        else:
            merged.append([spk, start_f, end_f])

    out: list[dict] = []
    for spk, start_f, end_f in merged:
        s_ms = window_start_ms + round(start_f * frame_ms)
        e_ms = window_start_ms + round(end_f * frame_ms)
        if e_ms - s_ms < min_duration_ms:
            continue
        out.append({
            "local_speaker": spk,
            "start_ms": s_ms,
            "end_ms": e_ms,
            "mean_prob": round(float(np.mean(single_speaker_probs[start_f:end_f, spk])), 4),
        })
    return out


def detect_local_speaker_switches(
    single_speaker_probs: np.ndarray,
    frame_ms: float,
    *,
    window_start_ms: int = 0,
    min_prob: float = 0.50,
    min_turn_ms: int = 500,
) -> list[dict]:
    """powerset の単一話者確率 (T, 3) から任意位置の局所話者切替点を検出する。"""
    turns = extract_pure_speaker_segments(
        single_speaker_probs, frame_ms,
        window_start_ms=window_start_ms, min_prob=min_prob, min_duration_ms=min_turn_ms,
    )
    switches: list[dict] = []
    for left, right in zip(turns, turns[1:]):
        if left["local_speaker"] != right["local_speaker"]:
            switches.append({
                "switch_ms": (int(left["end_ms"]) + int(right["start_ms"])) // 2,
                "from_speaker": int(left["local_speaker"]),
                "to_speaker": int(right["local_speaker"]),
            })
    return switches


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


def is_repetition_loop_text(text: str, duration_ms: int, no_speech_prob: float | None = None) -> bool:
    """標準SRTに含まれる長尺反復ループ等を speech_quality の規則で検知する。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if looks_repetitive(cleaned, no_speech_prob):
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


def effective_speech_ms(
    start_ms: int,
    end_ms: int,
    speech_prob: np.ndarray,
    frame_ms: float,
) -> int:
    """区間内の有効発話長（pyannote 発話確率 >= 0.50 のフレーム合計、区間内に丸める）。

    発話確率が無い場合は区間長を返す。
    """
    start_ms, end_ms = int(start_ms), int(end_ms)
    if end_ms <= start_ms:
        return 0
    n_frames = int(speech_prob.shape[0])
    if n_frames == 0 or frame_ms <= 0:
        return end_ms - start_ms
    sf = max(0, min(n_frames, int(math.floor(start_ms / frame_ms))))
    ef = max(sf, min(n_frames, int(math.ceil(end_ms / frame_ms))))
    total = 0
    for f in np.flatnonzero(speech_prob[sf:ef] >= EFFECTIVE_SPEECH_THRESHOLD) + sf:
        total += max(0, min(end_ms, round((f + 1) * frame_ms)) - max(start_ms, round(f * frame_ms)))
    return total


def agglomerative_cosine_clusters(embeddings: np.ndarray, threshold: float) -> list[list[int]]:
    """L2正規化重心同士のコサイン類似度で併合する貪欲凝集クラスタリング（大きいクラスタ順）。

    類似度行列を最初に1回だけ作り、併合ごとに併合先の行・列だけを増分更新する（併合ごとの全再計算はしない）。
    併合対象の選択順（行優先の最初の最大値）は全再計算方式と同じ。
    """
    n = int(embeddings.shape[0])
    if n == 0:
        return []
    normed = np.stack([l2_normalize(embeddings[i]) for i in range(n)], axis=0)
    members: list[list[int] | None] = [[i] for i in range(n)]
    centroids = normed.copy()
    sim = centroids @ centroids.T
    np.fill_diagonal(sim, -2.0)
    alive = n
    mask = np.ones(n, dtype=bool)
    while alive > 1:
        flat = int(np.argmax(sim))
        i, j = divmod(flat, n)
        if float(sim[i, j]) < threshold:
            break
        if i > j:
            i, j = j, i
        merged = members[i] + members[j]
        members[i] = merged
        members[j] = None
        centroids[i] = l2_normalize(np.mean(normed[merged], axis=0))
        mask[j] = False
        row = centroids @ centroids[i]
        row[~mask] = -np.inf
        sim[i, :] = row
        sim[:, i] = row
        sim[i, i] = -2.0
        sim[j, :] = -np.inf
        sim[:, j] = -np.inf
        alive -= 1
    clusters = [m for m in members if m is not None]
    clusters.sort(key=len, reverse=True)
    return clusters


def _cluster_clean_embeddings(
    *,
    cues: list[dict],
    embeddings: dict[int, np.ndarray],
    overlap_ratios: dict[int, float] | None = None,
) -> list[np.ndarray]:
    """クリーン発話から凝集クラスタ重心一覧を1回だけ算出する（参照サンプルに依存しない）。"""
    clean_ids = [
        int(c["index"])
        for c in cues
        if int(c["index"]) in embeddings
        and CLUSTER_MIN_CUE_MS <= (int(c["end_ms"]) - int(c["start_ms"])) <= CLUSTER_MAX_CUE_MS
        and (overlap_ratios or {}).get(int(c["index"]), 0.0) < 0.50
    ]
    if len(clean_ids) < 3:
        return []
    if len(clean_ids) > CLUSTER_MAX_CUES:
        picks = np.unique(np.linspace(0, len(clean_ids) - 1, CLUSTER_MAX_CUES).round().astype(int))
        clean_ids = [clean_ids[int(i)] for i in picks]

    min_size = max(3, min(15, int(len(clean_ids) * 0.08)))
    mat = np.stack([embeddings[cid] for cid in clean_ids], axis=0)
    clusters = [cls for cls in agglomerative_cosine_clusters(mat, CLUSTER_SIM_THRESHOLD) if len(cls) >= min_size]
    if not clusters:
        clusters = [cls for cls in agglomerative_cosine_clusters(mat, CLUSTER_SIM_FALLBACK) if len(cls) >= min_size]
    return [l2_normalize(np.mean(mat[cls], axis=0)) for cls in clusters]


def build_speaker_centroids(
    *,
    cues: list[dict],
    embeddings: dict[int, np.ndarray],
    sample_ids: list[int],
    overlap_ratios: dict[int, float] | None = None,
    precomputed_cluster_centroids: list[np.ndarray] | None = None,
) -> tuple[np.ndarray | None, list[tuple[str, np.ndarray]]]:
    """利用者サンプルを必須アンカー ref_target とし、対抗話者クラスタ重心を構築する。

    戻り値の重心一覧には、話者IDを付ける対抗話者 `S0x` と、参照に近いが対象と断定できない
    判定ガード `G0x` が含まれる（`labelled_centroids` で `S0x` だけを取り出せる）。
    参照へ補助統合する自動クラスタの寄与はサンプル件数分までに抑え、人手の参照が自動補助に負けないようにする。
    （有効発話長による重心の重み付けは、単独配信の実録画で対象話者の判定を減らしたため採用しない。）
    """
    sample_vecs = [embeddings[cid] for cid in sample_ids if cid in embeddings]
    if not sample_vecs:
        return None, []
    ref_target = l2_normalize(np.mean(sample_vecs, axis=0))

    cluster_centroids = (
        _cluster_clean_embeddings(cues=cues, embeddings=embeddings, overlap_ratios=overlap_ratios)
        if precomputed_cluster_centroids is None
        else precomputed_cluster_centroids
    )
    if not cluster_centroids:
        return ref_target, []

    other_centroids: list[tuple[str, np.ndarray]] = []
    blend: list[np.ndarray] = []
    other_idx = 1
    guard_idx = 1
    for centroid in cluster_centroids:
        sim_to_ref = cosine_similarity(centroid, ref_target)
        if sim_to_ref >= SAMPLE_BLEND_THRESHOLD:
            blend.append(centroid)
        elif sim_to_ref < TARGET_SIM_THRESHOLD:
            other_centroids.append((f"S{other_idx:02d}", centroid))
            other_idx += 1
        else:
            other_centroids.append((f"{GUARD_ID_PREFIX}{guard_idx:02d}", centroid))
            guard_idx += 1
    if not blend:
        return ref_target, other_centroids
    # 段階1は「サンプル各1票＋自動クラスタ各1票」の平均。自動側の票数をサンプル件数で頭打ちにする
    # （自動クラスタがサンプル件数以下なら段階1と同一の参照になる）
    auto_votes = float(min(len(blend), len(sample_vecs)))
    auto_centroid = l2_normalize(np.mean(blend, axis=0))
    final_target = l2_normalize(np.sum(sample_vecs, axis=0) + auto_centroid * auto_votes)
    return final_target, other_centroids


def agglomerative_linkage_clusters(
    embeddings: np.ndarray, threshold: float, *, linkage: str = "average",
) -> list[list[int]]:
    """平均連結（UPGMA）または完全連結（Complete Linkage）の凝集クラスタリング（大きいクラスタ順）。

    重心連結（centroid linkage）で起きやすいノイジー発話経由の連鎖併合を抑止する。
    """
    if linkage not in ("average", "complete"):
        raise ValueError(f"未対応の連結方式です: {linkage}")
    n = int(embeddings.shape[0])
    if n == 0:
        return []
    normed = np.stack([l2_normalize(embeddings[i]) for i in range(n)], axis=0)
    sim = (normed @ normed.T).astype(np.float64)
    np.fill_diagonal(sim, -2.0)
    members: list[list[int] | None] = [[i] for i in range(n)]
    sizes = np.ones(n, dtype=np.float64)
    mask = np.ones(n, dtype=bool)
    # 行ごとの最大値と列番号を保持し、併合のたびに n×n 全体を走査しない（結果は全体走査と同じ順序）
    best_j = np.argmax(sim, axis=1)
    best_s = sim[np.arange(n), best_j]
    alive = n
    while alive > 1:
        i = int(np.argmax(best_s))
        j = int(best_j[i])
        if float(best_s[i]) < threshold:
            break
        if i > j:
            i, j = j, i
        si, sj = sizes[i], sizes[j]
        members[i] = members[i] + members[j]  # type: ignore[operator]
        members[j] = None
        sizes[i] = si + sj
        mask[j] = False
        if linkage == "average":
            new_row = (sim[i, :] * si + sim[j, :] * sj) / (si + sj)
        else:
            new_row = np.minimum(sim[i, :], sim[j, :])
        new_row[~mask] = -np.inf
        sim[i, :] = new_row
        sim[:, i] = new_row
        sim[i, i] = -2.0
        sim[j, :] = -np.inf
        sim[:, j] = -np.inf
        best_s[j] = -np.inf
        alive -= 1
        stale = mask & ((best_j == i) | (best_j == j))
        stale[i] = True
        for k in np.flatnonzero(stale):
            best_j[k] = int(np.argmax(sim[k]))
            best_s[k] = sim[k, best_j[k]]
        col = sim[:, i]
        better = mask & ((col > best_s) | ((col == best_s) & (best_j > i)))
        better[i] = False
        best_j[better] = i
        best_s[better] = col[better]
    clusters = [m for m in members if m is not None]
    clusters.sort(key=len, reverse=True)
    return clusters


def build_anchor_guided_centroids(
    *,
    cues: list[dict],
    embeddings: dict[int, np.ndarray],
    sample_ids: list[int],
    overlap_ratios: dict[int, float] | None = None,
    linkage: str = "average",
    cluster_threshold: float = 0.60,
    cluster_fallback: float = 0.55,
    target_exclusion_sim: float = 0.55,
    blend_threshold: float = 0.70,
    blend_margin: float = 0.25,
    max_blend_weight: float = 0.30,
    stats: dict | None = None,
) -> tuple[np.ndarray | None, list[tuple[str, np.ndarray]]]:
    """利用者参照サンプルをアンカーに、非対象候補群だけで対抗クラスタを構築する半教師あり重心構築。

    `stats` を渡すと、調査用に `target_excluded`（参照に近いため対抗クラスタの材料から外したcue数）、
    `dropped_clusters`（参照に近すぎて S0x にもガードにもしなかったクラスタ数）、`blended`（参照へ補助統合したcue数）を書く。
    参照サンプルが短い・質が悪いと、声の近い同席者が `target_excluded` 側に入り対抗クラスタを作れない点に注意する。

    1) 参照サンプル平均 ref_raw を先に算出する。
    2) ref_raw と類似度が target_exclusion_sim 未満のクリーン発話だけを対象に UPGMA / 完全連結で
       対抗クラスタを構築するため、配信者と同席者が連鎖併合して S01 が消滅する事故を構造的に防ぐ。
    3) 参照への自動補助統合は、超高純度（>= blend_threshold）・高マージン（>= blend_margin）・
       長時間（>= 2.5s）・低重複（< 0.10）のcueのみに限定し、重みも max_blend_weight 以下へ抑える。
    """
    report = stats if stats is not None else {}
    report.update({"target_excluded": 0, "dropped_clusters": 0, "blended": 0})
    sample_vecs = [embeddings[cid] for cid in sample_ids if cid in embeddings]
    if not sample_vecs:
        return None, []
    ref_raw = l2_normalize(np.mean(sample_vecs, axis=0))

    clean_cues = [
        c for c in cues
        if int(c["index"]) in embeddings
        and CLUSTER_MIN_CUE_MS <= (int(c["end_ms"]) - int(c["start_ms"])) <= CLUSTER_MAX_CUE_MS
        and (overlap_ratios or {}).get(int(c["index"]), 0.0) < 0.50
    ]
    if len(clean_cues) < 3:
        return ref_raw, []

    non_target_ids = [
        int(c["index"]) for c in clean_cues
        if cosine_similarity(embeddings[int(c["index"])], ref_raw) < target_exclusion_sim
    ]
    report["target_excluded"] = len(clean_cues) - len(non_target_ids)
    other_centroids: list[tuple[str, np.ndarray]] = []
    if len(non_target_ids) >= 3:
        if len(non_target_ids) > CLUSTER_MAX_CUES:
            picks = np.unique(np.linspace(0, len(non_target_ids) - 1, CLUSTER_MAX_CUES).round().astype(int))
            non_target_ids = [non_target_ids[int(i)] for i in picks]
        min_size = max(3, min(8, int(len(non_target_ids) * 0.08)))
        mat = np.stack([embeddings[cid] for cid in non_target_ids], axis=0)
        clusters = [cls for cls in agglomerative_linkage_clusters(mat, cluster_threshold, linkage=linkage) if len(cls) >= min_size]
        if not clusters:
            clusters = [cls for cls in agglomerative_linkage_clusters(mat, cluster_fallback, linkage=linkage) if len(cls) >= min_size]
        other_idx = 1
        guard_idx = 1
        for cls in clusters:
            centroid = l2_normalize(np.mean(mat[cls], axis=0))
            sim_to_ref = cosine_similarity(centroid, ref_raw)
            if sim_to_ref < TARGET_SIM_THRESHOLD:
                other_centroids.append((f"S{other_idx:02d}", centroid))
                other_idx += 1
            elif sim_to_ref < SAMPLE_BLEND_THRESHOLD:
                other_centroids.append((f"{GUARD_ID_PREFIX}{guard_idx:02d}", centroid))
                guard_idx += 1
            else:
                report["dropped_clusters"] += 1

    if max_blend_weight <= 0.0:
        return ref_raw, other_centroids

    pure_target_vecs: list[np.ndarray] = []
    for c in clean_cues:
        cid = int(c["index"])
        dur = int(c["end_ms"]) - int(c["start_ms"])
        if dur < 2_500 or (overlap_ratios or {}).get(cid, 0.0) >= 0.10:
            continue
        vec = embeddings[cid]
        sim_t = cosine_similarity(vec, ref_raw)
        if sim_t < blend_threshold:
            continue
        if other_centroids:
            best_o = max(cosine_similarity(vec, ovec) for _, ovec in other_centroids)
            if sim_t - best_o < blend_margin:
                continue
        pure_target_vecs.append(vec)
    report["blended"] = len(pure_target_vecs)
    if not pure_target_vecs:
        return ref_raw, other_centroids
    aux_centroid = l2_normalize(np.mean(pure_target_vecs, axis=0))
    weight = min(float(max_blend_weight), len(pure_target_vecs) / (len(sample_vecs) + len(pure_target_vecs)))
    final_target = l2_normalize(ref_raw * (1.0 - weight) + aux_centroid * weight)
    return final_target, other_centroids


AS_NORM_SELF_SIM = 0.9999


def build_as_norm_cohort(
    vectors: list[np.ndarray],
    reference: np.ndarray,
    *,
    max_reference_sim: float = 0.30,
    min_size: int = 5,
) -> np.ndarray | None:
    """AS-Norm のコホート（非対象の埋め込みの群）を作る。参照との類似度が低いものだけを使う。

    足りない（`min_size` 未満）ときは None を返し、呼び出し側は通常の判定へ戻す。
    """
    ref = l2_normalize(reference)
    picked = [l2_normalize(v) for v in vectors if v is not None and cosine_similarity(v, ref) < max_reference_sim]
    if len(picked) < min_size:
        return None
    return np.stack(picked, axis=0)


def as_norm_score(
    vec: np.ndarray,
    centroid: np.ndarray,
    cohort: np.ndarray,
    *,
    top_k: int = 30,
) -> float:
    """適応的対称スコア正規化（AS-Norm）による較正類似度。

    BGM・チャンネル特性・短発話による生コサイン類似度の全体シフトを相殺する。
    コホートは別人（非対象）の埋め込みの群とする（`build_as_norm_cohort`）。対象話者の発話を含めると、
    本物の対象ほど z 値が下がる。採点する埋め込み自身（類似度≒1）はここでコホートから外す。
    """
    raw = cosine_similarity(vec, centroid)
    if cohort.ndim != 2 or cohort.shape[0] < 3:
        return raw
    v = l2_normalize(vec)
    c = l2_normalize(centroid)
    to_v = cohort @ v
    keep = to_v < AS_NORM_SELF_SIM
    if int(np.count_nonzero(keep)) < 3:
        return raw
    pool = cohort[keep]
    k = min(max(2, int(top_k)), int(pool.shape[0]))
    s_c = np.sort(pool @ c)[-k:]
    s_v = np.sort(to_v[keep])[-k:]
    mu_c, std_c = float(np.mean(s_c)), max(float(np.std(s_c)), 1e-4)
    mu_v, std_v = float(np.mean(s_v)), max(float(np.std(s_v)), 1e-4)
    return 0.5 * ((raw - mu_c) / std_c + (raw - mu_v) / std_v)


def classify_embedding_as_norm(
    vec: np.ndarray,
    ref_target: np.ndarray | None,
    other_centroids: list[tuple[str, np.ndarray]],
    cohort: np.ndarray,
    *,
    duration_ms: int | None = None,
    top_k: int = 30,
    min_raw_target: float = 0.42,
    min_raw_other: float = 0.42,
    as_norm_target_threshold: float = 1.8,
    as_norm_other_threshold: float = 1.8,
    as_norm_margin: float = 0.8,
) -> tuple[str, str | None]:
    """生コサイン下限と AS-Norm スコア・マージンを併用した話者判定。"""
    if ref_target is None:
        return "unknown", None
    if cohort.ndim != 2 or cohort.shape[0] < 5:
        return classify_embedding(vec, ref_target, other_centroids, duration_ms=duration_ms)
    raw_t = cosine_similarity(vec, ref_target)
    z_t = as_norm_score(vec, ref_target, cohort, top_k=top_k)
    relax = short_speaker_relax(duration_ms)
    if not other_centroids:
        if raw_t >= max(min_raw_target, SOLO_SIM_THRESHOLD - relax) and z_t >= as_norm_target_threshold:
            return "target_candidate", "T01"
        return "unknown", None
    scored_others = [(sid, cosine_similarity(vec, ovec), as_norm_score(vec, ovec, cohort, top_k=top_k))
                     for sid, ovec in other_centroids]
    best_sid, best_raw_o, best_z_o = max(scored_others, key=lambda item: item[2])
    margin_z = z_t - best_z_o
    if raw_t >= max(min_raw_target, TARGET_SIM_THRESHOLD - relax) and z_t >= as_norm_target_threshold and margin_z >= as_norm_margin:
        return "target_candidate", "T01"
    if not best_sid.startswith(GUARD_ID_PREFIX) and best_raw_o >= min_raw_other and best_z_o >= as_norm_other_threshold and -margin_z >= as_norm_margin:
        return "other", best_sid
    return "unknown", None


def smooth_short_unknowns_temporally(
    events: list[dict],
    *,
    max_gap_ms: int = 350,
    max_short_ms: int = SHORT_SPEAKER_MS,
    min_anchor_sim: float = 0.65,
    min_short_sim: float = 0.38,
) -> list[dict]:
    """前後を同一の高確信話者に挟まれた短い継続 UNK 発話だけを安全側で補完する。

    対抗話者側が優位な発話、重複（overlap）、混在（ambiguous）には一切適用しない。
    `S0x` に挟まれた場合は、`sim_other` が直前の話者の重心との類似度であることを確かめるため、
    発話に最も近い対抗重心のID（`other_id`、`nearest_other_id` で求める）が前後とも同じ `S0x` のときだけ補完する。
    発話の形は評価の形（`role`・`ambiguous`）と製品ワーカーの形（`speaker_role`・`ambiguous_conflict`）の両方を受け付ける。
    """
    ordered = [dict(ev) for ev in events]
    n = len(ordered)
    if n < 3:
        return ordered
    role_key = "speaker_role" if ordered and "role" not in ordered[0] and "speaker_role" in ordered[0] else "role"

    def ambiguous(ev: dict) -> bool:
        return bool(ev.get("ambiguous") or ev.get("ambiguous_conflict"))

    for i in range(1, n - 1):
        cur = ordered[i]
        if cur.get(role_key) != "unknown" or cur.get("overlap") or ambiguous(cur):
            continue
        dur = int(cur["end_ms"]) - int(cur["start_ms"])
        if dur > max_short_ms:
            continue
        prev_ev, next_ev = ordered[i - 1], ordered[i + 1]
        prev_sid, next_sid = prev_ev.get("speaker_id"), next_ev.get("speaker_id")
        if not prev_sid or prev_sid != next_sid:
            continue
        if int(cur["start_ms"]) - int(prev_ev["end_ms"]) > max_gap_ms:
            continue
        if int(next_ev["start_ms"]) - int(cur["end_ms"]) > max_gap_ms:
            continue
        sim_t, sim_o = cur.get("sim_target"), cur.get("sim_other")
        if prev_sid == "T01":
            prev_sim = prev_ev.get("sim_target") if prev_ev.get(role_key) != "target_sample" else 1.0
            next_sim = next_ev.get("sim_target") if next_ev.get(role_key) != "target_sample" else 1.0
            if (prev_sim or 0.0) < min_anchor_sim or (next_sim or 0.0) < min_anchor_sim:
                continue
            if sim_t is None or sim_t < min_short_sim:
                continue
            if sim_o is not None and sim_t <= sim_o:
                continue
            cur[role_key] = "target_candidate"
            cur["speaker_id"] = "T01"
        else:
            if any(ev.get("other_id") != prev_sid for ev in (prev_ev, cur, next_ev)):
                continue
            prev_sim = prev_ev.get("sim_other")
            next_sim = next_ev.get("sim_other")
            if (prev_sim or 0.0) < min_anchor_sim or (next_sim or 0.0) < min_anchor_sim:
                continue
            if sim_o is None or sim_o < min_short_sim:
                continue
            if sim_t is not None and sim_o <= sim_t:
                continue
            cur[role_key] = "other"
            cur["speaker_id"] = prev_sid
    return ordered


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
    speech_ms: dict[int, int] | None = None,
    overlap_ratios: dict[int, float] | None = None,
) -> list[dict]:
    """参照サンプルの有効長・話者切替・LOO一貫性・対抗クラスタ優位を検査し異常一覧を返す。

    有効長は `speech_ms`（pyannote 発話フレーム合計）があればそれを、無ければcue長を使う。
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
        if speech_ms and cid in speech_ms:
            dur = int(speech_ms[cid])
        if dur < SAMPLE_MIN_SPEECH_MS:
            issues.append({"cue_id": cid, "kind": "too_short", "reason": f"有効発話長が不足しています（{dur}ms）"})
            continue
        if overlap_ratios and float(overlap_ratios.get(cid, 0.0)) >= 0.35:
            issues.append({
                "cue_id": cid, "kind": "mixed",
                "reason": f"他話者との重なりが多い区間です（{round(float(overlap_ratios[cid]) * 100)}%）",
            })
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


def short_speaker_relax(duration_ms: int | None) -> float:
    """短い発話の対象話者しきい値の引き下げ幅（1.5秒以上・長さ不明は0、0.5秒以下は最大0.07）。"""
    if duration_ms is None or duration_ms >= SHORT_SPEAKER_MS:
        return 0.0
    span = SHORT_SPEAKER_MS - SHORT_SPEAKER_FLOOR_MS
    ratio = min(1.0, (SHORT_SPEAKER_MS - max(0, int(duration_ms))) / span)
    return round(SHORT_SPEAKER_MAX_RELAX * ratio, 4)


def is_short_unknown(role: str, duration_ms: int) -> bool:
    """埋め込み判定で話者不明となった1.5秒未満の発話（声が一致しないのではなく、短く判定できない可能性が高い）。"""
    return role == "unknown" and int(duration_ms) < SHORT_SPEAKER_MS


def classify_embedding(
    vec: np.ndarray,
    ref_target: np.ndarray | None,
    other_centroids: list[tuple[str, np.ndarray]],
    *,
    duration_ms: int | None = None,
) -> tuple[str, str | None]:
    """単一埋め込みを (speaker_role, speaker_id) へ分類する。

    判定ガード `G0x` が1件でもあれば単独配信フォールバックを使わず対比マージン判定とし、
    最も近い重心がガードの場合は話者IDを付けず unknown とする。
    `duration_ms` を渡すと、1.5秒未満では対象話者の類似度しきい値だけを発話長に応じて下げる。
    """
    if ref_target is None:
        return "unknown", None
    relax = short_speaker_relax(duration_ms)
    sim_t = cosine_similarity(vec, ref_target)
    if not other_centroids:
        return ("target_candidate", "T01") if sim_t >= SOLO_SIM_THRESHOLD - relax else ("unknown", None)
    scored_others = sorted(
        ((sid, cosine_similarity(vec, cvec)) for sid, cvec in other_centroids),
        key=lambda item: item[1],
        reverse=True,
    )
    best_other_id, best_other_sim = scored_others[0]
    second_other_sim = scored_others[1][1] if len(scored_others) >= 2 else -1.0
    margin = sim_t - best_other_sim
    if sim_t >= TARGET_SIM_THRESHOLD - relax and margin >= CONTRAST_MARGIN_THRESHOLD:
        return "target_candidate", "T01"
    if (
        best_other_sim >= OTHER_SIM_THRESHOLD
        and margin <= -CONTRAST_MARGIN_THRESHOLD
        and (best_other_sim - second_other_sim) >= OTHER_INTER_MARGIN_THRESHOLD
        and not best_other_id.startswith(GUARD_ID_PREFIX)
    ):
        return "other", best_other_id
    return "unknown", None


def embedding_scores(
    vec: np.ndarray,
    ref_target: np.ndarray | None,
    other_centroids: list[tuple[str, np.ndarray]],
) -> tuple[float | None, float | None]:
    """判定根拠の (対象参照との類似度, 最も近い対抗重心との類似度) を小数2桁で返す（確率ではない）。"""
    if ref_target is None:
        return None, None
    sim_t = round(cosine_similarity(vec, ref_target), 2)
    if not other_centroids:
        return sim_t, None
    return sim_t, round(max(cosine_similarity(vec, cvec) for _, cvec in other_centroids), 2)


def nearest_other_id(vec: np.ndarray, other_centroids: list[tuple[str, np.ndarray]]) -> str | None:
    """`embedding_scores` の `so` と同じ重心（ガード `G0x` を含む最も近い対抗重心）のIDを返す。"""
    if not other_centroids:
        return None
    return max(other_centroids, key=lambda item: cosine_similarity(vec, item[1]))[0]


def detect_speaker_switch(
    first_vec: np.ndarray,
    second_vec: np.ndarray,
    ref_target: np.ndarray | None,
    other_centroids: list[tuple[str, np.ndarray]],
    *,
    require_confident_sides: bool = False,
) -> bool:
    """4秒以上cueの前半／後半で真の話者切替が起きているか判定する。

    `require_confident_sides=True`（通常cueの混在検知）では、対抗クラスタ存在時に
    マージン反転だけでなく T01 側 >= TARGET_SIM_THRESHOLD・対抗側 >= OTHER_SIM_THRESHOLD を要求し、
    どちらも確信未満の揺れによる誤発火を抑止する。参照サンプルの混線検査では安全側（False）を使う。
    """
    if ref_target is None:
        return False
    if other_centroids:
        def _scores(v: np.ndarray) -> tuple[float, float, float]:
            s_t = cosine_similarity(v, ref_target)
            s_o = max(cosine_similarity(v, cvec) for _, cvec in other_centroids)
            return s_t, s_o, s_t - s_o
        s1_t, s1_o, m1 = _scores(first_vec)
        s2_t, s2_o, m2 = _scores(second_vec)
        t_then_o = m1 >= CONTRAST_MARGIN_THRESHOLD and m2 <= -CONTRAST_MARGIN_THRESHOLD
        o_then_t = m1 <= -CONTRAST_MARGIN_THRESHOLD and m2 >= CONTRAST_MARGIN_THRESHOLD
        if not require_confident_sides:
            return t_then_o or o_then_t
        return (
            (t_then_o and s1_t >= TARGET_SIM_THRESHOLD and s2_o >= OTHER_SIM_THRESHOLD)
            or (o_then_t and s2_t >= TARGET_SIM_THRESHOLD and s1_o >= OTHER_SIM_THRESHOLD)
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
    speech_ms: dict[int, int] | None = None,
    external_cues: dict[int, dict] | None = None,
) -> dict:
    """全標準cueの品質検査・話者帰属を実行し、イベント属性とサンプル品質異常を返す。

    `external_cues` は同じ録画の別区間から切り出した参照サンプル（キーは `EXTERNAL_SAMPLE_KEY_BASE` 以上）。
    参照・品質検査にだけ使い、この区間のイベントにはしない。

    埋め込みで判定した発話には根拠スコア `sim_target` / `sim_other`（小数2桁のコサイン類似度）を添える。
    品質異常のサンプルは参照から外して残りで参照を作り直し、異常が無くなるまで再検査する。残りが
    `SAMPLE_MIN_KEPT` 件未満または除外数以下になった場合だけ、全サンプルの参照のまま対象候補の付与を控える。
    """
    cues_by_id = {int(c["index"]): c for c in cues}
    cues_by_id.update({int(key): cue for key, cue in (external_cues or {}).items()})
    sample_set = set(sample_ids)
    active = list(sample_ids)
    sample_issues: list[dict] = []
    initial: tuple | None = None
    suppress_target = False
    cached_clusters = _cluster_clean_embeddings(cues=cues, embeddings=embeddings, overlap_ratios=overlap_ratios)
    while True:
        ref_target, other_centroids = build_speaker_centroids(
            cues=cues, embeddings=embeddings, sample_ids=active, overlap_ratios=overlap_ratios,
            precomputed_cluster_centroids=cached_clusters,
        )
        # サンプル品質検査と話者切替検知は従来どおり話者IDを持つ対抗クラスタだけで判定する（ガードは帰属判定専用）
        speaker_centroids = labelled_centroids(other_centroids)
        if initial is None:
            initial = (ref_target, other_centroids, speaker_centroids)
        issues = evaluate_sample_quality(
            cues_by_id=cues_by_id,
            sample_ids=active,
            embeddings=embeddings,
            other_centroids=speaker_centroids,
            subwindow_embeddings=subwindow_embeddings,
            ref_target=ref_target,
            speech_ms=speech_ms,
            overlap_ratios=overlap_ratios,
        )
        if not issues:
            break
        sample_issues.extend(issues)
        flagged = {int(item["cue_id"]) for item in issues}
        active = [cid for cid in active if cid not in flagged]
        if len(active) < SAMPLE_MIN_KEPT or len(active) <= len(sample_ids) - len(active):
            # 過半を保てない：どれが正しい参照か断定できないため、全サンプルの参照で対象候補を控える
            suppress_target = True
            ref_target, other_centroids, speaker_centroids = initial
            break
    excluded_ids = [] if suppress_target else [cid for cid in sample_ids if cid not in active]
    issue_by_cue = {int(item["cue_id"]): item for item in sample_issues}

    attributed: list[dict] = []
    for cue in cues:
        cid = int(cue["index"])
        dur = int(cue["end_ms"]) - int(cue["start_ms"])
        ov_flag = (overlap_ratios or {}).get(cid, 0.0) >= 0.35
        loop_flag = is_repetition_loop_text(str(cue.get("text", "")), dur, cue.get("no_speech_prob"))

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
            if detect_speaker_switch(v1, v2, ref_target, speaker_centroids, require_confident_sides=True):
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
        sim_t: float | None = None
        sim_o: float | None = None
        if vec is None:
            role, sid = "unknown", None
        else:
            role, sid = classify_embedding(vec, ref_target, other_centroids, duration_ms=dur)
            sim_t, sim_o = embedding_scores(vec, ref_target, other_centroids)
            if suppress_target and role == "target_candidate":
                role, sid = "unknown", None
        attributed.append({
            "sim_target": sim_t,
            "sim_other": sim_o,
            # サンプル品質異常で対象候補を抑制した場合は短さが理由ではないため付けない
            "speaker_short": is_short_unknown(role, dur) and not suppress_target and ref_target is not None,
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
        "excluded_sample_ids": excluded_ids,
        "suppress_target": suppress_target,
        "attributed": attributed,
    }


def _covered_spans(cue: dict) -> list[tuple[int, int]]:
    """標準cueのうち本文がある範囲。語時刻があれば語の並び（間が1秒未満なら連結）、無ければcue全体。"""
    start, end = int(cue["start_ms"]), int(cue["end_ms"])
    words = sorted(
        (max(start, int(word[0])), min(end, int(word[1])))
        for word in cue.get("words") or ()
        if min(end, int(word[1])) > max(start, int(word[0]))
    )
    if not words:
        return [(start, end)]
    runs = [list(words[0])]
    for word_start, word_end in words[1:]:
        if word_start - runs[-1][1] < COVER_JOIN_GAP_MS:
            runs[-1][1] = max(runs[-1][1], word_end)
        else:
            runs.append([word_start, word_end])
    if runs[0][0] - start < COVER_JOIN_GAP_MS:
        runs[0][0] = start
    if end - runs[-1][1] < COVER_JOIN_GAP_MS:
        runs[-1][1] = end
    return [(low, high) for low, high in runs]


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
    """pyannote発話区間から、標準発話の本文がある範囲と重ならない >=600ms 候補を抽出し、その範囲の端へクランプする。

    本文がある範囲は `_covered_spans`。標準cueの内側の長い空きから出た候補には `inside_cue` を付ける。
    """
    n_frames = int(speech_prob.shape[0])
    if n_frames == 0 or duration_ms <= 0:
        return []
    active = speech_prob >= speech_threshold
    # 標準発話の本文がある範囲のフレームを除外
    covered = np.zeros(n_frames, dtype=bool)
    ordered_cues = sorted(standard_cues, key=lambda c: (int(c["start_ms"]), int(c["end_ms"])))
    spans = sorted(span for cue in ordered_cues for span in _covered_spans(cue))
    for low, high in spans:
        s_f = max(0, int(math.floor(low / frame_ms)))
        e_f = min(n_frames, int(math.ceil(high / frame_ms)))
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
        prev_end = max((high for _, high in spans if high <= start_ms), default=0)
        next_start = min((low for low, _ in spans if low >= end_ms), default=duration_ms)
        # 隣接する本文の範囲へ厳密クランプ（境界にじみ二重認識の防止）
        pad_start_ms = max(prev_end, start_ms - pad_ms)
        pad_end_ms = min(next_start, end_ms + pad_ms)
        if pad_end_ms <= pad_start_ms:
            continue
        inside = any(int(c["start_ms"]) < end_ms and int(c["end_ms"]) > start_ms for c in ordered_cues)
        candidates.append({
            "start_ms": start_ms,
            "end_ms": end_ms,
            "pad_start_ms": pad_start_ms,
            "pad_end_ms": pad_end_ms,
            "duration_ms": end_ms - start_ms,
            "mean_speech_prob": float(np.mean(speech_prob[start_f:end_f], dtype=np.float64)),
            **({"inside_cue": True} if inside else {}),
        })
    return candidates


def find_overlap_candidates(
    *,
    speech_prob: np.ndarray,
    overlap_prob: np.ndarray,
    frame_ms: float,
    standard_cues: list[dict],
    overlap_ratios: dict[int, float],
    skip_cue_ids: set[int] | None = None,
    min_duration_ms: int = OVL_MIN_MS,
    pad_ms: int = REASR_PAD_MS,
    max_candidates: int = OVL_MAX_CANDIDATES,
) -> list[dict]:
    """重なり確率の高い標準cue内の連続重複区間（>=1.0s）を局所再ASR候補にする（重複発話 `overlap` 用）。

    候補は所属cueの範囲内へクランプし、`overlap_cue_id` で所属cueを示す。サンプル指定cueと反復ループcueは対象外。
    """
    n_frames = min(int(speech_prob.shape[0]), int(overlap_prob.shape[0]))
    skip = skip_cue_ids or set()
    hot = (speech_prob[:n_frames] >= 0.50) & (overlap_prob[:n_frames] >= 0.50)
    out: list[dict] = []
    for cue in standard_cues:
        cid = int(cue["index"])
        c_s, c_e = int(cue["start_ms"]), int(cue["end_ms"])
        if cid in skip or overlap_ratios.get(cid, 0.0) < OVL_MIN_RATIO:
            continue
        if is_repetition_loop_text(str(cue.get("text", "")), c_e - c_s, cue.get("no_speech_prob")):
            continue
        s_f = max(0, int(math.floor(c_s / frame_ms)))
        e_f = min(n_frames, int(math.ceil(c_e / frame_ms)))
        idx = s_f
        while idx < e_f:
            if not hot[idx]:
                idx += 1
                continue
            run_s = idx
            while idx < e_f and hot[idx]:
                idx += 1
            start_ms = max(c_s, round(run_s * frame_ms))
            end_ms = min(c_e, round(idx * frame_ms))
            if end_ms - start_ms < min_duration_ms:
                continue
            out.append({
                "start_ms": start_ms,
                "end_ms": end_ms,
                "pad_start_ms": max(c_s, start_ms - pad_ms),
                "pad_end_ms": min(c_e, end_ms + pad_ms),
                "duration_ms": end_ms - start_ms,
                "overlap_cue_id": cid,
            })
    out.sort(key=lambda item: -item["duration_ms"])
    return sorted(out[:max_candidates], key=lambda item: item["start_ms"])


def _join_complement(first: str, second: str) -> str:
    """補完本文を標準本文へつなぐ。英数字どうしが接する場合だけ空白を挟む。"""
    first, second = first.strip(), second.strip()
    if first and second and first[-1].isascii() and first[-1].isalnum() and second[0].isascii() and second[0].isalnum():
        return f"{first} {second}"
    return f"{first}{second}"


def merge_partial_complements(
    *,
    standard_events: list[dict],
    recovered_events: list[dict],
    max_gap_ms: int = COMP_MAX_GAP_MS,
) -> tuple[list[dict], list[dict], list[dict]]:
    """標準cue境界へ隣接する同一話者の補完発話を、標準行へ反映した1行（`partial_complement`）にする。

    戻り値は (標準側イベント, 補完しきれず新規発話として残る補完発話, 元の標準cue原文の ORIG 注釈)。
    話者が確定していない（話者不明）・別話者・サンプル行・判定不能／反復ループの標準行へは結合しない。
    """
    events = [dict(ev) for ev in standard_events]
    originals: dict[int, dict] = {}
    merged_count: dict[int, int] = {}
    remaining: list[dict] = []
    for utt in sorted(recovered_events, key=lambda item: int(item["start_ms"])):
        sid = utt.get("speaker_id")
        if utt.get("merge_op") == "overlap" or not sid or utt.get("speaker_role") == "unknown":
            remaining.append(utt)
            continue
        u_s, u_e = int(utt["start_ms"]), int(utt["end_ms"])
        best: tuple[int, dict, bool] | None = None
        for ev in events:
            if (
                ev.get("speaker_id") != sid
                or ev.get("speaker_role") == "target_sample"
                or ev.get("sample_flagged")
                or ev.get("ambiguous_conflict")
                or ev.get("asr_quality") != "normal"
                or ev.get("merge_op") == "split"
                or merged_count.get(int(ev["cue_id"]), 0) >= COMP_MAX_PER_CUE
            ):
                continue
            e_s, e_e = int(ev["start_ms"]), int(ev["end_ms"])
            before = u_e <= e_s + 50 and e_s - u_e <= max_gap_ms
            after = u_s >= e_e - 50 and u_s - e_e <= max_gap_ms
            if not (before or after):
                continue
            gap = max(0, e_s - u_e) if before else max(0, u_s - e_e)
            if gap > 0:
                gap_s, gap_e = (u_e, e_s) if before else (e_e, u_s)
                # 間に別話者（または不明話者）の発話が割り込んでいる場合は話者交代を跨いで結合しない（EXT-03）。
                if any(
                    other is not ev
                    and other.get("speaker_id") != sid
                    and int(other["start_ms"]) < gap_e
                    and int(other["end_ms"]) > gap_s
                    for other in events
                ):
                    continue
            if best is None or gap < best[0]:
                best = (gap, ev, before)
        if best is None:
            remaining.append(utt)
            continue
        _gap, ev, before = best
        cid = int(ev["cue_id"])
        originals.setdefault(cid, {
            "note_kind": "orig", "cue_id": cid,
            "start_ms": int(ev["start_ms"]), "end_ms": int(ev["end_ms"]), "text": str(ev["text"]),
        })
        merged_count[cid] = merged_count.get(cid, 0) + 1
        text = str(utt["text"])
        if before:
            ev["text"] = _join_complement(text, str(ev["text"]))
            ev["start_ms"] = min(int(ev["start_ms"]), u_s)
        else:
            ev["text"] = _join_complement(str(ev["text"]), text)
            ev["end_ms"] = max(int(ev["end_ms"]), u_e)
        ev["merge_op"] = "partial_complement"
        ev["overlap"] = bool(ev.get("overlap")) or bool(utt.get("overlap"))
        # 補完側の認識信頼が低い場合は結合後イベントの asr_quality へ引き継ぐ（EXT-04）。
        utt_lp = utt.get("avg_logprob")
        if utt.get("asr_quality") == "uncertain" or (utt_lp is not None and float(utt_lp) < -0.5):
            ev["asr_quality"] = "uncertain"
    return events, remaining, list(originals.values())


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
    return reasr_rejection_reason(
        text=text, start_ms=start_ms, end_ms=end_ms, no_speech_prob=no_speech_prob,
        avg_logprob=avg_logprob, compression_ratio=compression_ratio, standard_cues=standard_cues,
    ) is None


def reasr_rejection_reason(
    *,
    text: str,
    start_ms: int,
    end_ms: int,
    no_speech_prob: float,
    avg_logprob: float,
    compression_ratio: float,
    standard_cues: list[dict],
    mean_speech_prob: float | None = None,
    inside_cue: bool = False,
    overlap_cue_id: int | None = None,
) -> str | None:
    """厳格フィルタで不採用になる理由コード（採用なら None）。`NOTE` 注釈の理由に使う。

    inside_cue（標準cueの内側の空きから出た候補）は、重なる標準本文に含まれる語を短くても重複とする。
    overlap_cue_id 指定時は、親cueと別人が同時に同じ相づちを発話するケースを Stage 4 の話者別判定へ
    渡すため、親cue自身に対する本文重複除外をここでは行わない（EXT-01）。
    """
    cleaned = (text or "").strip()
    if not cleaned or end_ms <= start_ms:
        return "empty"
    if not (math.isfinite(no_speech_prob) and math.isfinite(avg_logprob) and math.isfinite(compression_ratio)):
        return "repetitive"
    no_speech_limit = REASR_MAX_NO_SPEECH_PROB
    if (
        mean_speech_prob is not None
        and mean_speech_prob >= REASR_CORROBORATING_SPEECH_PROB
        and avg_logprob >= REASR_CORROBORATED_MIN_LOGPROB
    ):
        no_speech_limit = REASR_CORROBORATED_NO_SPEECH_LIMIT
    if no_speech_prob > no_speech_limit:
        return "no_speech"
    if avg_logprob < REASR_MIN_AVG_LOGPROB:
        return "low_logprob"
    if compression_ratio > REASR_MAX_COMPRESSION_RATIO:
        return "repetitive"
    if not _has_lexical(cleaned):
        return "no_lexical"
    norm = _normalize(cleaned)
    if norm in _REASR_STOCK_PHRASES or is_video_thanks(cleaned) or looks_repetitive(cleaned, no_speech_prob):
        return "stock_phrase"
    # 隣接500ms以内の標準cueと本文が重複・包含関係なら二重発話として除外
    for cue in standard_cues:
        if overlap_cue_id is not None and int(cue.get("index", -1)) == overlap_cue_id:
            continue
        if int(cue["end_ms"]) + 500 < start_ms or int(cue["start_ms"]) - 500 > end_ms:
            continue
        cue_norm = _normalize(str(cue.get("text", "")))
        if cue_norm and (norm == cue_norm or (len(norm) >= 4 and (norm in cue_norm or cue_norm in norm))):
            return "duplicate_of_standard"
        overlapping = int(cue["start_ms"]) < end_ms and int(cue["end_ms"]) > start_ms
        if inside_cue and overlapping and norm in cue_norm:
            return "duplicate_of_standard"
    return None


def _strip_spaces(text: str) -> tuple[str, list[int]]:
    """空白を除いた文字列と、各文字の元位置を返す。"""
    chars: list[str] = []
    positions: list[int] = []
    for pos, ch in enumerate(text):
        if not ch.isspace():
            chars.append(ch)
            positions.append(pos)
    return "".join(chars), positions


def _expand_words_on_spaces(words: list[dict]) -> list[dict]:
    """語トークンの内部に空白を含む場合（例：`\"ない タ\"`）、文字数比で時刻を按分して展開する。"""
    expanded: list[dict] = []
    for w in words:
        raw = str(w.get("word", ""))
        parts = raw.split()
        if len(parts) <= 1:
            expanded.append(w)
            continue
        s_ms, e_ms = int(w["start_ms"]), int(w["end_ms"])
        total_chars = sum(len(p) for p in parts)
        if total_chars <= 0 or e_ms <= s_ms:
            expanded.append(w)
            continue
        acc = 0
        for part in parts:
            p_s = s_ms + round((e_ms - s_ms) * acc / total_chars)
            acc += len(part)
            p_e = s_ms + round((e_ms - s_ms) * acc / total_chars)
            expanded.append({"start_ms": p_s, "end_ms": max(p_s, p_e), "word": part})
    return expanded


def _snap_split_text_to_break(left: str, right: str) -> tuple[str, str, bool]:
    """語中カットの直近（左末尾1〜3文字／右先頭1〜2文字）に空白・句読点があれば本文境界をそこへ吸着する。

    元の標準本文の文字を落とさず、余計な文字も足さない（空白除去連結は不変）。
    """
    best: tuple[int, int, str, str] | None = None
    # 1) 左片の末尾 1〜3 文字の直前に空白または句読点がある場合（例："...見てない タ" | "コピー..."）
    max_back = min(SPLIT_TEXT_SNAP_LEFT_MAX_CHARS, len(left) - 1)
    for k in range(1, max_back + 1):
        split_idx = len(left) - k
        prev_ch = left[split_idx - 1]
        if prev_ch.isspace() or prev_ch in _SPLIT_BOUNDARY_PUNCT:
            new_left = left[:split_idx].strip()
            tail = left[split_idx:]
            if new_left and tail and not any(ch.isspace() for ch in tail):
                new_right = tail + right
                if prev_ch.isspace() or new_right[0] not in _SPLIT_NONSTARTING_KANA:
                    best = (k, 0, new_left, new_right)
                    break
    # 2) 右片の先頭 1〜2 文字の直後に空白または句読点がある場合（例："...されます" | "ね 見てくれ"）
    max_fwd = min(SPLIT_TEXT_SNAP_RIGHT_MAX_CHARS, len(right) - 1)
    for k in range(1, max_fwd + 1):
        ch = right[k]
        if ch.isspace():
            head = right[:k]
            new_right = right[k:].strip()
            if head and new_right and not any(c.isspace() for c in head):
                cand = (k, 1, left + head, new_right)
                if best is None or (cand[0], cand[1]) < (best[0], best[1]):
                    best = cand
                break
        if right[k - 1] in _SPLIT_BOUNDARY_PUNCT:
            head = right[:k]
            new_right = right[k:].strip()
            if head and new_right and new_right[0] not in _SPLIT_NONSTARTING_KANA:
                cand = (k, 1, left + head, new_right)
                if best is None or (cand[0], cand[1]) < (best[0], best[1]):
                    best = cand
                break
    if best is None:
        return left, right, False
    return best[2], best[3], True


def split_boundary_candidates(
    *,
    cue: dict,
    words: list[dict],
    speech_prob: np.ndarray | None = None,
    frame_ms: float = 0.0,
    switch_points_ms: list[int] | None = None,
    max_boundaries: int | None = SPLIT_MAX_BOUNDARIES,
) -> list[dict]:
    """混在cueの分割境界候補（単語境界）を、標準本文の分割位置へ対応づけて返す。

    再認識本文と標準本文（空白除去）の一致率が `SPLIT_MIN_TEXT_RATIO` 未満なら候補なし。
    語内部に空白を含むトークンは按分展開し、一致ブロック内の境界を標準本文へ対応づける。
    語中境界は両側 `SPLIT_MIN_PART_MS`（1.5s）以上、明示的な空白・句読点境界は
    `SPLIT_NATURAL_MIN_PART_MS`（1.0s）以上（`speech_prob` 指定時は有効発話長も同様）を採る。
    """
    start_ms, end_ms = int(cue["start_ms"]), int(cue["end_ms"])
    std_text = str(cue.get("text", ""))
    std_compact, std_pos = _strip_spaces(std_text)
    expanded_words = _expand_words_on_spaces(words)
    word_texts = [_strip_spaces(str(w.get("word", "")))[0] for w in expanded_words]
    asr_compact = "".join(word_texts)
    if not std_compact or not asr_compact or len(expanded_words) < 2:
        return []
    matcher = difflib.SequenceMatcher(None, asr_compact, std_compact, autojunk=False)
    if matcher.ratio() < SPLIT_MIN_TEXT_RATIO:
        return []
    blocks = matcher.get_matching_blocks()
    check_eff = speech_prob is not None and len(speech_prob) > 0 and frame_ms > 0
    switches = [int(t) for t in (switch_points_ms or ()) if start_ms <= int(t) <= end_ms]
    candidates: list[dict] = []
    offset = 0
    for i in range(len(expanded_words) - 1):
        offset += len(word_texts[i])
        std_index = None
        for a, b, size in blocks:
            if size and a < offset < a + size:
                std_index = b + (offset - a)
                break
            if size and offset == a + size and offset < len(asr_compact):
                std_index = b + size
                break
        if std_index is None or std_index <= 0 or std_index >= len(std_compact):
            continue
        cut = std_pos[std_index]
        left, right = std_text[:cut].strip(), std_text[cut:].strip()
        if not left or not right:
            continue
        if right[0] in _SPLIT_NONSTARTING_KANA and not std_text[cut - 1].isspace():
            continue
        natural_break = bool(left[-1] in _SPLIT_BOUNDARY_PUNCT or std_text[cut - 1].isspace())
        min_part_ms = SPLIT_NATURAL_MIN_PART_MS if natural_break else SPLIT_MIN_PART_MS
        boundary_ms = int(round((int(expanded_words[i]["end_ms"]) + int(expanded_words[i + 1]["start_ms"])) / 2))
        if boundary_ms - start_ms < min_part_ms or end_ms - boundary_ms < min_part_ms:
            continue
        if check_eff and (
            effective_speech_ms(start_ms, boundary_ms, speech_prob, frame_ms) < min_part_ms
            or effective_speech_ms(boundary_ms, end_ms, speech_prob, frame_ms) < min_part_ms
        ):
            continue
        gap_ms = max(0, int(expanded_words[i + 1]["start_ms"]) - int(expanded_words[i]["end_ms"]))
        switch_dist_ms = min((abs(boundary_ms - sw) for sw in switches), default=None)
        candidates.append({
            "boundary_ms": boundary_ms,
            "left_text": left,
            "right_text": right,
            "gap_ms": gap_ms,
            "natural_break": natural_break,
            "switch_dist_ms": switch_dist_ms,
        })
    if max_boundaries is not None and len(candidates) > max_boundaries:
        # 切替点近傍・空白/句読点・語間ポーズを優先して上位枠を確保し、残りを時間均等で補完する
        def _priority(idx: int) -> tuple:
            c = candidates[idx]
            sd = c["switch_dist_ms"]
            near_sw = sd is not None and sd <= SPLIT_SWITCH_NEAR_MS
            return (
                1 if near_sw else 0,
                1 if c["natural_break"] else 0,
                1 if c["gap_ms"] >= SPLIT_PAUSE_GAP_MS else 0,
                c["gap_ms"],
                -(sd if sd is not None else 10**9),
            )
        ranked = sorted(range(len(candidates)), key=_priority, reverse=True)
        priority_cap = max(1, max_boundaries - 4)
        selected = set(ranked[:priority_cap])
        remaining = [i for i in range(len(candidates)) if i not in selected]
        need = max_boundaries - len(selected)
        if remaining and need > 0:
            picks = np.unique(np.linspace(0, len(remaining) - 1, min(need, len(remaining))).round().astype(int))
            selected.update(remaining[int(p)] for p in picks)
        candidates = [candidates[i] for i in sorted(selected)]
    return candidates


def split_window_spans(
    start_ms: int,
    end_ms: int,
    *,
    window_ms: int = SPLIT_WINDOW_MS,
    hop_ms: int = SPLIT_HOP_MS,
) -> list[tuple[int, int]]:
    """混在cueの音響変化点検出用に、固定長短窓の (開始ms, 終了ms) 一覧を返す。"""
    start_ms, end_ms = int(start_ms), int(end_ms)
    if end_ms - start_ms < window_ms:
        return []
    spans: list[tuple[int, int]] = []
    pos = start_ms
    while pos + window_ms <= end_ms:
        spans.append((pos, pos + window_ms))
        pos += hop_ms
    if spans and spans[-1][1] < end_ms and end_ms - window_ms > spans[-1][0]:
        spans.append((end_ms - window_ms, end_ms))
    return spans


def _anova_split_gain(centers: np.ndarray, margins: np.ndarray, boundary_ms: int) -> float:
    """短窓対比マージン列を `boundary_ms` で2分したときの ANOVA 群間平方和（異符号制約付き）。"""
    left = margins[centers < boundary_ms]
    right = margins[centers >= boundary_ms]
    if left.size == 0 or right.size == 0:
        return 0.0
    ml, mr = float(np.mean(left)), float(np.mean(right))
    if (ml >= 0.0 and mr >= 0.0) or (ml <= 0.0 and mr <= 0.0):
        return 0.0
    return float((left.size * right.size / margins.size) * ((ml - mr) ** 2))


def localize_split_candidates(
    *,
    candidates: list[dict],
    cue_start_ms: int,
    cue_end_ms: int,
    window_centers_ms: list[int],
    window_embeddings: list[np.ndarray],
    ref_target: np.ndarray | None,
    other_centroids: list[tuple[str, np.ndarray]],
    top_k: int = SPLIT_VERIFY_TOP_K,
) -> list[dict]:
    """短窓スライディング WeSpeaker の1点変化点検出（ANOVA）で音響切替点を特定し、近傍の語境界へ絞る。

    全体2分割の対比マージン差は長い側へ引っ張られて真の切替点から大きくずれやすいため、
    固定長短窓（800ms/150ms）の対比マージン列からシフト不変の最適変化点 `t*` を先に求める。
    明確な1回切替（説明分散比 `R^2 >= SPLIT_MIN_R2`）が立たない場合や、`t*` から
    `SPLIT_MAX_SNAP_OFFSET_MS` 以内に妥当な語境界が無い場合は空一覧を返す。
    """
    if not candidates or ref_target is None or not labelled_centroids(other_centroids):
        return []
    if len(window_centers_ms) < 4 or len(window_centers_ms) != len(window_embeddings):
        return []
    centers = np.asarray(window_centers_ms, dtype=np.int64)
    margins = np.asarray([
        cosine_similarity(vec, ref_target) - max(cosine_similarity(vec, cvec) for _, cvec in other_centroids)
        for vec in window_embeddings
    ], dtype=np.float64)
    total_sse = float(np.sum((margins - float(np.mean(margins))) ** 2))
    if total_sse <= 1e-9:
        return []

    min_t = int(cue_start_ms) + SPLIT_MIN_PART_MS
    max_t = int(cue_end_ms) - SPLIT_MIN_PART_MS
    # 許容範囲内の短窓中点グリッドと語境界から最大 ANOVA ゲイン（最適音響切替点 t*）を求める
    probe_times = [
        int((centers[i] + centers[i + 1]) // 2)
        for i in range(len(centers) - 1)
        if min_t <= int((centers[i] + centers[i + 1]) // 2) <= max_t
    ]
    probe_times.extend(int(c["boundary_ms"]) for c in candidates)
    if not probe_times:
        return []
    best_t, max_gain = max(((t, _anova_split_gain(centers, margins, t)) for t in probe_times), key=lambda item: item[1])
    if max_gain <= 0.0 or (max_gain / total_sse) < SPLIT_MIN_R2:
        return []

    scored: list[tuple[tuple, dict]] = []
    for cand in candidates:
        b_ms = int(cand["boundary_ms"])
        is_natural = bool(cand.get("natural_break"))
        max_offset = SPLIT_NATURAL_MAX_SNAP_OFFSET_MS if is_natural else SPLIT_MAX_SNAP_OFFSET_MS
        snap_window = SPLIT_NATURAL_SNAP_WINDOW_MS if is_natural else SPLIT_SNAP_WINDOW_MS
        min_gain_ratio = SPLIT_NATURAL_MIN_GAIN_RATIO if is_natural else SPLIT_SNAP_MIN_GAIN_RATIO
        dt = abs(b_ms - best_t)
        if dt > max_offset:
            continue
        gain_ratio = _anova_split_gain(centers, margins, b_ms) / max_gain
        if gain_ratio < min_gain_ratio:
            continue
        in_snap = dt <= snap_window
        gap_ms = int(cand.get("gap_ms") or 0)
        # スナップ範囲内では空白・句読点（natural_break）と無音ポーズを優先し、
        # 同じ区分内では音響ゲイン比が高く t* に近い境界を選ぶ
        acoustic_score = gain_ratio - 0.15 * (dt / max(1, snap_window))
        rank_key = (
            1 if in_snap else 0,
            1 if (in_snap and is_natural) else 0,
            1 if (in_snap and gap_ms >= SPLIT_PAUSE_GAP_MS) else 0,
            round(acoustic_score, 6),
            gap_ms,
            -dt,
        )
        scored.append((rank_key, {
            **cand,
            "changepoint_ms": best_t,
            "anova_gain_ratio": round(gain_ratio, 4),
        }))
    if not scored:
        return []
    scored.sort(key=lambda item: item[0], reverse=True)
    return [
        {**item, "localization_rank": rank}
        for rank, (_, item) in enumerate(scored[:max(1, int(top_k))])
    ]


def choose_split(
    *,
    candidates: list[dict],
    part_embeddings: list[tuple[np.ndarray | None, np.ndarray | None]],
    ref_target: np.ndarray | None,
    other_centroids: list[tuple[str, np.ndarray]],
) -> dict | None:
    """各境界の左右埋め込みから、片側が T01・他側が明確な S0x となる最良の分割を選ぶ。

    対抗話者 `S0x` が存在しない録画（単独配信・クラスタ未成立）では分割しない。
    短窓変化点検出（`localize_split_candidates`）で順位付け済みの候補が渡された場合は、
    左右全体埋め込みで `T01 + S0x` を最終検証し、通過した中で変化点順位が最良の境界を採用する。
    未順位付け候補の場合は左右の対比マージン差＋僅差時の自然区切り優先で選ぶ。
    """
    if ref_target is None or not labelled_centroids(other_centroids):
        return None
    valid: list[tuple[float, dict]] = []
    for cand, (left_vec, right_vec) in zip(candidates, part_embeddings, strict=True):
        if left_vec is None or right_vec is None:
            continue
        sides = []
        margins: list[float] = []
        for vec in (left_vec, right_vec):
            role, sid = classify_embedding(vec, ref_target, other_centroids)
            sim_t, sim_o = embedding_scores(vec, ref_target, other_centroids)
            raw_t = cosine_similarity(vec, ref_target)
            raw_o = max(cosine_similarity(vec, cvec) for _, cvec in other_centroids)
            sides.append((role, sid, sim_t, sim_o))
            margins.append(raw_t - raw_o)
        roles = [s[0] for s in sides]
        if roles.count("target_candidate") != 1 or roles.count("other") != 1:
            continue
        margin_gap = abs(margins[0] - margins[1])
        valid.append((margin_gap, {**cand, "left": sides[0], "right": sides[1]}))
    if not valid:
        return None
    if all("localization_rank" in item for _, item in valid):
        _, chosen = min(valid, key=lambda pair: (int(pair[1]["localization_rank"]), -pair[0]))
    else:
        best_margin = max(gap for gap, _ in valid)
        near_best = [(gap, item) for gap, item in valid if gap >= best_margin - SPLIT_MARGIN_TIE_EPS]
        _, chosen = max(
            near_best,
            key=lambda pair: (
                1 if pair[1].get("natural_break") else 0,
                1 if int(pair[1].get("gap_ms") or 0) >= SPLIT_PAUSE_GAP_MS else 0,
                int(pair[1].get("gap_ms") or 0),
                pair[0],
            ),
        )
    if not chosen.get("natural_break"):
        snapped_l, snapped_r, snapped = _snap_split_text_to_break(str(chosen["left_text"]), str(chosen["right_text"]))
        if snapped:
            chosen = {**chosen, "left_text": snapped_l, "right_text": snapped_r, "natural_break": True}
    return chosen
