"""拡張ASS 案Aの隔離子プロセス入口（完全オフライン・段階ロード・VRAM解放・終了コード0/1/3）。"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import sys
import wave
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

import numpy as np

from .extended_ass_audio import (
    NOTE_REJECTION_REASONS,
    PIPELINE_VERSION,
    PYANNOTE_STEP_SAMPLES,
    PYANNOTE_WINDOW_SAMPLES,
    SAMPLE_RATE,
    SPLIT_MAX_CUES,
    attribute_standard_cues,
    choose_split,
    classify_embedding,
    compute_kaldi_fbank,
    detect_local_speaker_switches,
    effective_speech_ms,
    embedding_scores,
    find_overlap_candidates,
    find_unrecognized_candidates,
    is_short_unknown,
    l2_normalize,
    labelled_centroids,
    localize_split_candidates,
    merge_partial_complements,
    normalize_for_reasr,
    powerset_to_local_speakers,
    read_wav_slice_from_reader,
    reasr_rejection_reason,
    speech_balanced_halves,
    split_boundary_candidates,
    split_window_spans,
    wav_duration_ms,
)


def verify_file_sha256(path: Path, expected_sha256: str) -> bool:
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower() == expected_sha256.lower()


def _cpu_session(ort, model_file: Path):
    """録画・コメント取得へCPUを残すため、スレッド数を物理コア相当の半分へ制限したCPUセッションを作る。"""
    options = ort.SessionOptions()
    options.intra_op_num_threads = max(1, (os.cpu_count() or 2) // 2)
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(model_file), sess_options=options, providers=["CPUExecutionProvider"])


_SHARED_SESSIONS: ContextVar[dict | None] = ContextVar("shared_cpu_sessions", default=None)


@contextmanager
def _shared_sessions():
    """範囲内では同じモデルのCPUセッションを作り直さず、抜けるときにまとめて解放する。"""
    cache: dict = {}
    token = _SHARED_SESSIONS.set(cache)
    try:
        yield
    finally:
        _SHARED_SESSIONS.reset(token)
        cache.clear()
        gc.collect()


def _session_for(ort, model_file: Path):
    cache = _SHARED_SESSIONS.get()
    if cache is None:
        return _cpu_session(ort, model_file)
    if model_file not in cache:
        cache[model_file] = _cpu_session(ort, model_file)
    return cache[model_file]


def _run_pyannote_timeline_with_switches(
    wav_path: Path, model_file: Path, duration_ms: int,
) -> tuple[np.ndarray, np.ndarray, float, list[int]]:
    """CPU上の pyannote-seg-3 で全編の (speech_prob, overlap_prob, frame_ms, switch_points_ms) を算出する。"""
    import onnxruntime as ort

    sess = _session_for(ort, model_file)
    try:
        input_name = sess.get_inputs()[0].name
        # 10秒窓・5秒ステップで全編をスライス推論してフレーム単位で平均統合する
        probe = np.zeros((1, 1, PYANNOTE_WINDOW_SAMPLES), dtype=np.float32)
        frames_per_window = int(sess.run(None, {input_name: probe})[0].shape[1])
        frame_ms = 10_000.0 / frames_per_window
        total_frames = max(frames_per_window, int(round(duration_ms / frame_ms)) + 2)
        sp_sum = np.zeros(total_frames, dtype=np.float64)
        ov_sum = np.zeros(total_frames, dtype=np.float64)
        counts = np.zeros(total_frames, dtype=np.float64)
        raw_switches: list[int] = []

        step_ms = int(round(PYANNOTE_STEP_SAMPLES * 1000 / SAMPLE_RATE))
        win_ms = int(round(PYANNOTE_WINDOW_SAMPLES * 1000 / SAMPLE_RATE))
        pos_ms = 0
        with wave.open(str(wav_path), "rb") as reader:
            while pos_ms < max(duration_ms, 1):
                wav = read_wav_slice_from_reader(reader, pos_ms, pos_ms + win_ms)
                if wav.size < PYANNOTE_WINDOW_SAMPLES:
                    wav = np.pad(wav, (0, PYANNOTE_WINDOW_SAMPLES - wav.size))
                logits = sess.run(None, {input_name: wav[None, None, :]})[0][0]
                sp, ov, single = powerset_to_local_speakers(logits)
                for sw in detect_local_speaker_switches(single, frame_ms, window_start_ms=pos_ms, min_turn_ms=500):
                    raw_switches.append(int(sw["switch_ms"]))
                start_f = int(round(pos_ms / frame_ms))
                end_f = min(total_frames, start_f + frames_per_window)
                n = end_f - start_f
                if n > 0:
                    sp_sum[start_f:end_f] += sp[:n]
                    ov_sum[start_f:end_f] += ov[:n]
                    counts[start_f:end_f] += 1.0
                if pos_ms + win_ms >= duration_ms:
                    break
                pos_ms += step_ms
        valid = counts > 0
        speech_prob = np.zeros(total_frames, dtype=np.float32)
        overlap_prob = np.zeros(total_frames, dtype=np.float32)
        speech_prob[valid] = (sp_sum[valid] / counts[valid]).astype(np.float32)
        overlap_prob[valid] = (ov_sum[valid] / counts[valid]).astype(np.float32)
        switch_points: list[int] = []
        for t in sorted(raw_switches):
            if not switch_points or t - switch_points[-1] > 300:
                switch_points.append(t)
        return speech_prob, overlap_prob, frame_ms, switch_points
    finally:
        del sess
        gc.collect()


def _run_pyannote_timeline(wav_path: Path, model_file: Path, duration_ms: int) -> tuple[np.ndarray, np.ndarray, float]:
    """CPU上の pyannote-seg-3 で全編の (speech_prob, overlap_prob, frame_ms) を算出する。"""
    sp, ov, frame_ms, _switches = _run_pyannote_timeline_with_switches(wav_path, model_file, duration_ms)
    return sp, ov, frame_ms


def _extract_embeddings(
    wav_path: Path, model_file: Path, spans: list[tuple[int, int, int]],
) -> dict[int, np.ndarray]:
    """CPU上の WeSpeaker ResNet34-LM で指定区間群の L2 正規化256次元埋め込みを抽出する。"""
    import onnxruntime as ort

    sess = _session_for(ort, model_file)
    try:
        input_name = sess.get_inputs()[0].name
        out: dict[int, np.ndarray] = {}
        with wave.open(str(wav_path), "rb") as reader:
            for key, start_ms, end_ms in spans:
                wav = read_wav_slice_from_reader(reader, start_ms, end_ms)
                if wav.size < 400:
                    continue
                feats = compute_kaldi_fbank(wav)[None, :, :]
                emb = sess.run(None, {input_name: feats})[0][0]
                out[key] = l2_normalize(emb)
        return out
    finally:
        del sess
        gc.collect()


def _run_local_reasr(
    wav_path: Path,
    candidates: list[dict],
    whisper_dir: str,
    language: str,
    device: str,
    compute_type: str,
    standard_cues: list[dict],
    split_cues: list[dict] | None = None,
) -> list[dict]:
    """未認識候補区間のみ faster-whisper で局所再ASRし、結果を種別付きの一覧で返す。

    - `kind` 省略または `"recovered"`：厳格フィルタを通過した補完発話。
    - `"rejected"`：発話は検出されたが採用発話が無かった候補（`reason` 付き。標準本文との重複は除く）。
    - `"words"`：`split_cues` の各cueの単語時刻（混在cue分割用、同じモデル読込で実行）。
    """
    if not candidates and not split_cues:
        return []
    if device == "cuda":
        from .speech_worker import _register_cuda_dlls

        _register_cuda_dlls()
    from faster_whisper import WhisperModel

    model = WhisperModel(whisper_dir, device=device, compute_type=compute_type, local_files_only=True)
    results: list[dict] = []
    try:
        with wave.open(str(wav_path), "rb") as reader:
            for cand in candidates:
                pad_s = int(cand["pad_start_ms"])
                pad_e = int(cand["pad_end_ms"])
                raw_wav = read_wav_slice_from_reader(reader, pad_s, pad_e)
                if raw_wav.size < 400:
                    continue
                norm_wav, _gain = normalize_for_reasr(raw_wav)
                segs_iter, _info = model.transcribe(
                    norm_wav,
                    language=language,
                    beam_size=5,
                    temperature=0.0,
                    condition_on_previous_text=False,
                    vad_filter=False,
                )
                accepted = 0
                reasons: list[str] = []
                for seg in segs_iter:
                    text = (seg.text or "").strip()
                    abs_start = max(pad_s, min(pad_e, pad_s + round(float(seg.start) * 1000)))
                    abs_end = max(abs_start, min(pad_e, pad_s + round(float(seg.end) * 1000)))
                    raw_nsp = getattr(seg, "no_speech_prob", None)
                    raw_lp = getattr(seg, "avg_logprob", None)
                    raw_cr = getattr(seg, "compression_ratio", None)
                    reason = reasr_rejection_reason(
                        text=text,
                        start_ms=abs_start,
                        end_ms=abs_end,
                        no_speech_prob=1.0 if raw_nsp is None else float(raw_nsp),
                        avg_logprob=-9.0 if raw_lp is None else float(raw_lp),
                        compression_ratio=9.0 if raw_cr is None else float(raw_cr),
                        standard_cues=standard_cues,
                        mean_speech_prob=cand.get("mean_speech_prob"),
                        inside_cue=bool(cand.get("inside_cue")),
                        overlap_cue_id=cand.get("overlap_cue_id"),
                    )
                    if reason is None:
                        accepted += 1
                        item = {
                            "kind": "recovered", "start_ms": abs_start, "end_ms": abs_end, "text": text,
                            "avg_logprob": float(raw_lp) if raw_lp is not None else None,
                        }
                        if cand.get("overlap_cue_id") is not None:
                            item["overlap_cue_id"] = int(cand["overlap_cue_id"])
                        results.append(item)
                    else:
                        reasons.append(reason)
                # 標準本文の重複として除いた候補は既に標準cueが表しているため注記しない。
                # 重複発話と標準cue内の空きの候補は標準cueが既にある時間帯なので、採用できなくても注記しない
                if (
                    not accepted and "duplicate_of_standard" not in reasons
                    and cand.get("overlap_cue_id") is None and not cand.get("inside_cue")
                ):
                    results.append({
                        "kind": "rejected",
                        "start_ms": int(cand.get("start_ms", pad_s)),
                        "end_ms": int(cand.get("end_ms", pad_e)),
                        "reason": reasons[0] if reasons else "no_text",
                    })
            for cue in split_cues or []:
                c_s, c_e = int(cue["start_ms"]), int(cue["end_ms"])
                raw_wav = read_wav_slice_from_reader(reader, c_s, c_e)
                if raw_wav.size < 400:
                    continue
                segs_iter, _info = model.transcribe(
                    raw_wav,
                    language=language,
                    beam_size=5,
                    temperature=0.0,
                    condition_on_previous_text=False,
                    vad_filter=False,
                    word_timestamps=True,
                )
                words = []
                for seg in segs_iter:
                    for word in getattr(seg, "words", None) or []:
                        w_s = max(c_s, min(c_e, c_s + round(float(word.start) * 1000)))
                        w_e = max(w_s, min(c_e, c_s + round(float(word.end) * 1000)))
                        words.append({"start_ms": w_s, "end_ms": w_e, "word": str(word.word)})
                results.append({"kind": "words", "cue_id": int(cue["index"]), "words": words})
    finally:
        del model
        gc.collect()
    return results


def run_worker_pipeline(
    wav_path: Path,
    request: dict,
    *,
    pyannote_fn=_run_pyannote_timeline_with_switches,
    embed_fn=_extract_embeddings,
    reasr_fn=_run_local_reasr,
) -> dict:
    """案Aパイプラインの段階実行（テスト時は3関数をモック注入可能）。"""
    cues = list(request["standard_cues"])
    sample_ids = [int(x) for x in request["sample_ids"]]
    duration_ms = int(request.get("duration_ms") or wav_duration_ms(wav_path))
    pyannote_file = Path(request["pyannote_model_file"])
    wespeaker_file = Path(request["wespeaker_model_file"])

    # 第1・2段階（別区間サンプルを含む）はモデルを1回ずつ読み、再ASRの前に解放する
    with _shared_sessions():
        # Stage 1: CPU pyannote-seg-3
        py_out = pyannote_fn(wav_path, pyannote_file, duration_ms)
        speech_prob, overlap_prob, frame_ms = py_out[0], py_out[1], py_out[2]
        switch_points: list[int] = list(py_out[3]) if len(py_out) >= 4 else []

        overlap_ratios: dict[int, float] = {}
        n_ov = len(overlap_prob)
        for cue in cues:
            cid = int(cue["index"])
            if n_ov == 0:
                overlap_ratios[cid] = 0.0
                continue
            sf = max(0, min(n_ov - 1, int(cue["start_ms"] / frame_ms)))
            ef = max(sf + 1, min(n_ov, int(cue["end_ms"] / frame_ms) + 1))
            overlap_ratios[cid] = float(np.mean(overlap_prob[sf:ef] >= 0.5)) if ef > sf else 0.0

        # Stage 2: CPU WeSpeaker ResNet34-LM（標準cue＋>=4s cueの発話量均等な前後半サブウィンドウ）。
        # 有効発話長（pyannote 発話フレーム合計）は参照サンプルの極短判定に使う。
        spans = [(int(c["index"]), int(c["start_ms"]), int(c["end_ms"])) for c in cues]
        speech_ms_by_cue = {
            int(c["index"]): effective_speech_ms(int(c["start_ms"]), int(c["end_ms"]), speech_prob, frame_ms)
            for c in cues
        }
        half_spans: list[tuple[int, int, int]] = []
        half_map: dict[int, tuple[int, int]] = {}
        next_key = -1
        for cue in cues:
            cid = int(cue["index"])
            halves = speech_balanced_halves(int(cue["start_ms"]), int(cue["end_ms"]), speech_prob, frame_ms)
            if halves is not None:
                (s1, e1), (s2, e2) = halves
                k1, k2 = next_key, next_key - 1
                next_key -= 2
                half_spans.append((k1, s1, e1))
                half_spans.append((k2, s2, e2))
                half_map[cid] = (k1, k2)
        all_embs = embed_fn(wav_path, wespeaker_file, spans + half_spans)
        cue_embs = {k: v for k, v in all_embs.items() if k >= 1}
        sub_embs = {
            cid: (all_embs[k1], all_embs[k2])
            for cid, (k1, k2) in half_map.items()
            if k1 in all_embs and k2 in all_embs
        }

        # 同じ録画の別区間から切り出した参照サンプル（1件1WAV、0ms起点）。参照と品質検査にだけ使う
        external_cues: dict[int, dict] = {}
        for item in request.get("external_samples") or []:
            key = int(item["key"])
            clip = Path(item["wav"])
            clip_ms = wav_duration_ms(clip)
            if clip_ms <= 0:
                continue
            clip_prob, clip_overlap, clip_frame = pyannote_fn(clip, pyannote_file, clip_ms)[:3]
            external_cues[key] = {"index": key, "start_ms": 0, "end_ms": clip_ms, "text": ""}
            speech_ms_by_cue[key] = effective_speech_ms(0, clip_ms, clip_prob, clip_frame)
            overlap_ratios[key] = (
                float(np.mean(clip_overlap >= 0.5)) if len(clip_overlap) > 0 else 0.0
            )
            clip_spans = [(key, 0, clip_ms)]
            halves = speech_balanced_halves(0, clip_ms, clip_prob, clip_frame)
            if halves is not None:
                (s1, e1), (s2, e2) = halves
                k1, k2 = next_key, next_key - 1
                next_key -= 2
                clip_spans += [(k1, s1, e1), (k2, s2, e2)]
            clip_embs = embed_fn(clip, wespeaker_file, clip_spans)
            if key in clip_embs:
                cue_embs[key] = clip_embs[key]
            if halves is not None and k1 in clip_embs and k2 in clip_embs:
                sub_embs[key] = (clip_embs[k1], clip_embs[k2])
            sample_ids.append(key)

    selection = None
    if "auto_profile" in request:
        from .profile_worker import select_references

        if sample_ids or external_cues:
            raise ValueError("自動選択に手動参照を混ぜることはできません")
        sample_ids, selection = select_references(
            cues, request["auto_profile"], cue_embs, speech_ms_by_cue, overlap_prob, frame_ms, switch_points,
        )
        if not sample_ids:
            return {"auto_selection": None, "standard_events": []}

    attr_result = attribute_standard_cues(
        cues=cues,
        sample_ids=sample_ids,
        embeddings=cue_embs,
        overlap_ratios=overlap_ratios,
        subwindow_embeddings=sub_embs,
        speech_ms=speech_ms_by_cue,
        external_cues=external_cues,
    )
    if selection and (attr_result["sample_issues"] or attr_result["suppress_target"]):
        return {"auto_selection": None, "standard_events": []}
    ref_target = attr_result["ref_target"]
    other_centroids = attr_result["other_centroids"]
    suppress_target = attr_result["suppress_target"]

    # 混在cue（話者切替を検知した amb=1 の標準cue）は、対抗話者 S0x が存在するときだけ単語時刻で分割を試みる。
    # 対象候補を抑制中または対抗話者クラスタ不在時は分割しない
    cues_by_id = {int(c["index"]): c for c in cues}
    can_split = not suppress_target and bool(labelled_centroids(other_centroids))
    split_cues = [] if not can_split else [
        cues_by_id[int(ev["cue_id"])]
        for ev in attr_result["attributed"]
        if ev.get("ambiguous_conflict") and int(ev["cue_id"]) in cues_by_id
    ][:SPLIT_MAX_CUES]

    # Stage 3: 未認識 >=600ms 候補の局所再ASR（同じモデル読込で混在cueの単語時刻も取る）
    candidates = find_unrecognized_candidates(
        speech_prob=speech_prob,
        frame_ms=frame_ms,
        standard_cues=cues,
        duration_ms=duration_ms,
    )
    # 重複発話候補：重なり確率の高い標準cue内の重複区間（サンプル・判定不能cueは除く）
    overlap_candidates = find_overlap_candidates(
        speech_prob=speech_prob,
        overlap_prob=overlap_prob,
        frame_ms=frame_ms,
        standard_cues=cues,
        overlap_ratios=overlap_ratios,
        skip_cue_ids=set(sample_ids) | {
            int(ev["cue_id"]) for ev in attr_result["attributed"] if ev.get("ambiguous_conflict")
        },
    )
    # DB保存済みの語時刻（Cohere整列済み等）を持つ混在cueは再ASRせず既存語時刻を優先利用する。
    db_words_by_cue: dict[int, list[dict]] = {}
    split_cues_need_reasr: list[dict] = []
    for cue in split_cues:
        cid = int(cue["index"])
        raw_words = cue.get("words")
        if isinstance(raw_words, list) and len(raw_words) >= 2:
            converted = [
                {"start_ms": int(w[0]), "end_ms": int(w[1]), "word": str(w[2])}
                for w in raw_words
                if isinstance(w, (list, tuple)) and len(w) >= 3 and str(w[2]).strip()
            ]
            if len(converted) >= 2 and split_boundary_candidates(
                cue=cue, words=converted, speech_prob=speech_prob, frame_ms=frame_ms, switch_points_ms=switch_points,
            ):
                db_words_by_cue[cid] = converted
                continue
        split_cues_need_reasr.append(cue)
    speaker_by_cue = {int(ev["cue_id"]): ev.get("speaker_id") for ev in attr_result["attributed"]}
    reasr_error: str | None = None
    reasr_out: list[dict] = []
    try:
        reasr_out = reasr_fn(
            wav_path,
            candidates + overlap_candidates,
            str(request["whisper_model_dir"]),
            str(request["language"]),
            str(request["device"]),
            str(request["compute_type"]),
            cues,
            split_cues=split_cues_need_reasr,
        )
    except Exception as exc:
        reasr_error = str(exc)[:200]
    recovered_raw = [u for u in reasr_out if u.get("kind", "recovered") == "recovered"]
    rejected_raw = [u for u in reasr_out if u.get("kind") == "rejected"]
    words_by_cue = dict(db_words_by_cue)
    for u in reasr_out:
        if u.get("kind") == "words":
            words_by_cue[int(u["cue_id"])] = list(u["words"])

    # Stage 4: 再ASR通過発話と話者切替位置の WeSpeaker 照合（共有CPUセッション1回で2段バッチ抽出）
    # 4a: 再ASR通過発話＋混在cueの短窓（800ms/150ms）埋め込みを抽出し、ANOVA変化点検出で語境界を精密選抜する
    # 4b: 選抜した上位候補だけ左右全体埋め込みを抽出し、T01 + S0x の最終検証を行う
    extra_embs: dict[int, np.ndarray] = {}
    split_plans: dict[int, list[dict]] = {}
    with _shared_sessions():
        stage4a_requests: list[tuple[int, int, int]] = [
            (i + 1, int(utt["start_ms"]), int(utt["end_ms"]))
            for i, utt in enumerate(recovered_raw)
        ]
        raw_cands_by_cue: dict[int, list[dict]] = {}
        win_keys_by_cue: dict[int, list[tuple[int, int]]] = {}
        win_key = 200_000
        for cid, words in words_by_cue.items():
            cue = cues_by_id[cid]
            all_cands = split_boundary_candidates(
                cue=cue, words=words, speech_prob=speech_prob, frame_ms=frame_ms,
                switch_points_ms=switch_points, max_boundaries=None,
            )
            if not all_cands:
                continue
            raw_cands_by_cue[cid] = all_cands
            entries: list[tuple[int, int]] = []
            for ws, we in split_window_spans(int(cue["start_ms"]), int(cue["end_ms"])):
                stage4a_requests.append((win_key, ws, we))
                entries.append((win_key, (ws + we) // 2))
                win_key += 1
            win_keys_by_cue[cid] = entries
        if stage4a_requests:
            extra_embs.update(embed_fn(wav_path, wespeaker_file, stage4a_requests))

        stage4b_requests: list[tuple[int, int, int]] = []
        part_key = 100_000
        for cid, all_cands in raw_cands_by_cue.items():
            cue = cues_by_id[cid]
            cue_s, cue_e = int(cue["start_ms"]), int(cue["end_ms"])
            win_centers: list[int] = []
            win_vecs: list[np.ndarray] = []
            for wk, center_ms in win_keys_by_cue.get(cid, ()):
                vec = extra_embs.get(wk)
                if vec is not None:
                    win_centers.append(center_ms)
                    win_vecs.append(vec)
            if len(win_vecs) >= 4:
                cands = localize_split_candidates(
                    candidates=all_cands,
                    cue_start_ms=cue_s,
                    cue_end_ms=cue_e,
                    window_centers_ms=win_centers,
                    window_embeddings=win_vecs,
                    ref_target=ref_target,
                    other_centroids=other_centroids,
                )
            else:
                cands = split_boundary_candidates(
                    cue=cue, words=words_by_cue[cid], speech_prob=speech_prob,
                    frame_ms=frame_ms, switch_points_ms=switch_points,
                )
            for cand in cands:
                cand["left_key"], cand["right_key"] = part_key, part_key + 1
                stage4b_requests.append((part_key, cue_s, cand["boundary_ms"]))
                stage4b_requests.append((part_key + 1, cand["boundary_ms"], cue_e))
                part_key += 2
            if cands:
                split_plans[cid] = cands
        if stage4b_requests:
            extra_embs.update(embed_fn(wav_path, wespeaker_file, stage4b_requests))

    recovered_events: list[dict] = []
    overlap_rejected: dict[str, int] = {}
    for i, utt in enumerate(recovered_raw):
        vec = extra_embs.get(i + 1)
        utt_dur = int(utt["end_ms"]) - int(utt["start_ms"])
        sim_t = sim_o = None
        if vec is None:
            role, sid = "unknown", None
        else:
            role, sid = classify_embedding(vec, ref_target, other_centroids, duration_ms=utt_dur)
            sim_t, sim_o = embedding_scores(vec, ref_target, other_centroids)
            if suppress_target and role == "target_candidate":
                role, sid = "unknown", None
        overlap_cue = utt.get("overlap_cue_id")
        if overlap_cue is not None:
            # 重複発話は、両方の話者が確定し、所属cueの話者と別人のときだけ採用する（同じ発話の別読みを重ねない）。
            # 所属cueの話者が不明なら別人と判断できないので、安全側で追加しない
            host_sid = speaker_by_cue.get(int(overlap_cue))
            if sid is None or role == "unknown" or host_sid is None:
                overlap_rejected["unknown_speaker"] = overlap_rejected.get("unknown_speaker", 0) + 1
                continue
            if sid == host_sid:
                overlap_rejected["same_speaker"] = overlap_rejected.get("same_speaker", 0) + 1
                continue
        s_ms, e_ms = int(utt["start_ms"]), int(utt["end_ms"])
        txt = str(utt["text"]).strip()
        # 重なり合う複数親cueから同一の重複発話が二重生成されるのを抑止する（EXT-02）。
        dup_existing = False
        for existing in recovered_events:
            if existing.get("speaker_id") != sid:
                continue
            ov_ms = min(e_ms, int(existing["end_ms"])) - max(s_ms, int(existing["start_ms"]))
            shorter = max(1, min(e_ms - s_ms, int(existing["end_ms"]) - int(existing["start_ms"])))
            if ov_ms >= shorter * 0.5 and str(existing["text"]).strip() == txt:
                dup_existing = True
                break
        if dup_existing:
            if overlap_cue is not None:
                overlap_rejected["duplicate_recovered"] = overlap_rejected.get("duplicate_recovered", 0) + 1
            continue
        recovered_events.append({
            **({"merge_op": "overlap"} if overlap_cue is not None else {}),
            "speaker_short": is_short_unknown(role, utt_dur) and not suppress_target and ref_target is not None,
            "start_ms": s_ms,
            "end_ms": e_ms,
            "text": txt,
            "speaker_role": role,
            "speaker_id": sid,
            "speaker_quality": "normal" if role != "unknown" else "uncertain",
            "asr_quality": "normal",
            "avg_logprob": utt.get("avg_logprob"),
            "overlap": overlap_cue is not None,
            "ambiguous_conflict": False,
            "sim_target": sim_t,
            "sim_other": sim_o,
        })

    # 分割を採用できたcueは、標準行を分割後の2行（op=split）に置き換え、原文を ORIG 注釈で1回だけ残す
    standard_events: list[dict] = []
    note_events: list[dict] = []
    split_count = 0
    for ev in attr_result["attributed"]:
        cid = int(ev["cue_id"])
        plan = None
        if cid in split_plans:
            plan = choose_split(
                candidates=split_plans[cid],
                part_embeddings=[(extra_embs.get(c["left_key"]), extra_embs.get(c["right_key"])) for c in split_plans[cid]],
                ref_target=ref_target,
                other_centroids=other_centroids,
            )
        if plan is None:
            standard_events.append(ev)
            continue
        split_count += 1
        cue = cues_by_id[cid]
        note_events.append({
            "note_kind": "orig", "cue_id": cid,
            "start_ms": int(cue["start_ms"]), "end_ms": int(cue["end_ms"]), "text": str(cue["text"]),
        })
        for (s, e), text, (role, sid, sim_t, sim_o) in (
            ((int(cue["start_ms"]), plan["boundary_ms"]), plan["left_text"], plan["left"]),
            ((plan["boundary_ms"], int(cue["end_ms"])), plan["right_text"], plan["right"]),
        ):
            # 本人の声の片を背景の声へ寄せる誤りがあるため、他の人側は話者不明で出す（2026-12-14 利用者決定）。
            # 分割の採否は choose_split の判定のまま、根拠スコアは残す。伏せた片は声で判定できているので、
            # 「短くて判定できなかった」（short）は元の判定で決める
            judged_role = role
            if role == "other":
                role, sid = "unknown", None
            standard_events.append({
                "cue_id": cid, "start_ms": s, "end_ms": e, "text": text, "merge_op": "split",
                "speaker_role": role, "speaker_id": sid,
                "speaker_short": is_short_unknown(judged_role, e - s) and not suppress_target and ref_target is not None,
                "speaker_quality": "normal" if role != "unknown" else "uncertain",
                "asr_quality": "normal", "overlap": bool(ev.get("overlap")), "ambiguous_conflict": False,
                "sample_flagged": False, "sim_target": sim_t, "sim_other": sim_o,
            })

    # 標準cue境界へ隣接する同一話者の補完発話は、標準行へ反映した1行（部分補完）にし、原文をORIG注釈で1回だけ残す
    standard_events, recovered_events, comp_notes = merge_partial_complements(
        standard_events=standard_events, recovered_events=recovered_events,
    )
    note_events.extend(comp_notes)

    # 分割と同じ理由で、新規補完の他の人も話者不明で出す（2026-12-14 利用者決定）。重複発話の採否と部分補完の併合は
    # 話者IDで決まるので、併合の後で伏せる。根拠スコアと「短くて判定できなかった」は元の判定のまま残す
    for ev in recovered_events:
        if ev.get("merge_op") is None and ev["speaker_role"] == "other":
            ev.update(speaker_role="unknown", speaker_id=None, speaker_quality="uncertain")

    for rej in rejected_raw:
        if rej.get("reason") not in NOTE_REJECTION_REASONS:
            continue
        note_events.append({
            "note_kind": "amb", "cue_id": None,
            "start_ms": int(rej["start_ms"]), "end_ms": int(rej["end_ms"]),
            "text": f"untranscribed_speech reason={rej['reason']}",
        })

    return {
        "pipeline_version": PIPELINE_VERSION,
        **({"auto_selection": selection, "auto_ids": sample_ids} if selection else {}),
        "standard_events": standard_events,
        "recovered_events": recovered_events,
        "note_events": note_events,
        "sample_quality_issues": attr_result["sample_issues"],
        "sample_excluded_ids": attr_result["excluded_sample_ids"],
        "target_suppressed": suppress_target,
        "reasr_candidate_count": len(candidates),
        "overlap_candidate_count": len(overlap_candidates),
        "partial_complement_count": len(comp_notes),
        "overlap_count": sum(1 for ev in recovered_events if ev.get("merge_op") == "overlap"),
        "overlap_rejected_counts": overlap_rejected,
        "split_attempted": len(split_plans),
        "split_count": split_count,
        "reasr_error": reasr_error,
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3:
        sys.stderr.write("usage: extended_ass_worker <wav> <request_json> <result_json>\n")
        return 2
    wav_path, req_path, out_path = Path(args[0]), Path(args[1]), Path(args[2])
    request = json.loads(req_path.read_text(encoding="utf-8"))
    if "auto_profile" in request:
        request["auto_profile"]["centroid"] = sys.stdin.buffer.read(2048).decode("ascii")

    # 完全オフライン・トークン非継承（要求§7.9・拡張ASS安全契約）
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HOME"] = str(Path(request["whisper_model_dir"]).parent / ".hf-home")
    for token_var in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "LIVE_RECORDER_HF_TOKEN"):
        os.environ.pop(token_var, None)

    try:
        import onnxruntime  # noqa: F401
    except Exception as exc:
        sys.stderr.write(f"BLOCKED: onnxruntime unavailable: {exc}\n")
        return 3

    for key, sha_key in (
        ("pyannote_model_file", "pyannote_sha256"),
        ("wespeaker_model_file", "wespeaker_sha256"),
    ):
        model_file = Path(request[key])
        if not model_file.is_file():
            sys.stderr.write(f"BLOCKED: model file missing: {model_file.name}\n")
            return 3
        expected = request.get(sha_key)
        if expected and not verify_file_sha256(model_file, str(expected)):
            sys.stderr.write(f"BLOCKED: model SHA-256 mismatch: {model_file.name}\n")
            return 3

    try:
        result = run_worker_pipeline(wav_path, request)
    except Exception as exc:
        sys.stderr.write(f"FAILED: extended ASS worker error: {exc}\n")
        return 1

    out_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
