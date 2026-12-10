"""配信者プロファイルの隔離子プロセス入口（完全オフライン・CPUのみ・終了コード0/1/3）。

- `extract`: 利用者が確認した発話の切り出し音声から、発話長・重なり・声の特徴量を返す（登録と再抽出）。
- `overlap`: 発話ごとの切り出し音声の重なり率だけを返す（登録前の事前検査。特徴量は取らない）。
- `overlap_timeline`: 区間全体WAVへ pyannote-seg-3 を1回だけ通し、全発話の重なり率を返す（文字起こし直後の自動検査。特徴量は取らない）。
- `rank`: 録画1区間の発話を、プロファイルの重心に近い順へ並べて返す（候補の提示。特徴量は返さない）。

特徴量は子プロセスの結果ファイル（作業用の一時領域）にだけ書き、親が読んだら領域ごと消す。
"""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path

import numpy as np

from .extended_ass_audio import (
    CLUSTER_MAX_CUES,
    effective_speech_ms,
    speech_balanced_halves,
    wav_duration_ms,
)
from .extended_ass_worker import _extract_embeddings, _run_pyannote_timeline, _shared_sessions, verify_file_sha256

CANDIDATE_MIN_MS = 1_500
CANDIDATE_MAX_MS = 10_000
CANDIDATE_MAX_OVERLAP = 0.35
CANDIDATE_LIMIT = 30


def encode_vector(vector: np.ndarray) -> str:
    return base64.b64encode(np.asarray(vector, dtype="<f4").tobytes()).decode("ascii")


def decode_vector(text: str) -> np.ndarray:
    return np.frombuffer(base64.b64decode(text), dtype="<f4").astype(np.float32)


def _overlap_ratio(overlap_prob: np.ndarray, frame_ms: float, start_ms: int, end_ms: int) -> float:
    count = len(overlap_prob)
    if count == 0:
        return 0.0
    first = max(0, min(count - 1, int(start_ms / frame_ms)))
    last = max(first + 1, min(count, int(end_ms / frame_ms) + 1))
    return float(np.mean(overlap_prob[first:last] >= 0.5))


def run_extract(request: dict, *, pyannote_fn=_run_pyannote_timeline, embed_fn=_extract_embeddings) -> dict:
    """切り出し済みの発話WAV（1件1ファイル、0ms起点）ごとの品質検査用の値と特徴量。"""
    pyannote_file = Path(request["pyannote_model_file"])
    wespeaker_file = Path(request["wespeaker_model_file"])
    items = []
    with _shared_sessions():
        for clip in request["clips"]:
            path = Path(clip["wav"])
            duration = wav_duration_ms(path)
            if duration <= 0:
                continue
            speech, overlap, frame_ms = pyannote_fn(path, pyannote_file, duration)
            spans = [(0, 0, duration)]
            halves = speech_balanced_halves(0, duration, speech, frame_ms)
            if halves is not None:
                spans += [(1, *halves[0]), (2, *halves[1])]
            vectors = embed_fn(path, wespeaker_file, spans)
            if 0 not in vectors:
                continue
            items.append({
                "key": int(clip["key"]),
                "speech_ms": effective_speech_ms(0, duration, speech, frame_ms),
                "overlap_ratio": _overlap_ratio(overlap, frame_ms, 0, duration),
                "embedding": encode_vector(vectors[0]),
                "halves": [encode_vector(vectors[1]), encode_vector(vectors[2])] if 1 in vectors and 2 in vectors else None,
            })
    return {"items": items}


def run_overlap(request: dict, *, pyannote_fn=_run_pyannote_timeline) -> dict:
    """発話ごとの切り出しWAVの重なり率。登録時（`run_extract`）と同じ測り方にする。"""
    pyannote_file = Path(request["pyannote_model_file"])
    items = []
    with _shared_sessions():
        for clip in request["clips"]:
            path = Path(clip["wav"])
            duration = wav_duration_ms(path)
            if duration <= 0:
                continue
            _speech, overlap, frame_ms = pyannote_fn(path, pyannote_file, duration)
            items.append({"key": int(clip["key"]), "overlap_ratio": _overlap_ratio(overlap, frame_ms, 0, duration)})
    return {"items": items}


def run_overlap_timeline(wav_path: Path, request: dict, *, pyannote_fn=_run_pyannote_timeline) -> dict:
    """区間全体のWAVに pyannote-seg-3 を1回だけ通し、各cueの重なり率をまとめて返す。"""
    pyannote_file = Path(request["pyannote_model_file"])
    duration = wav_duration_ms(wav_path)
    if duration <= 0:
        return {"items": []}
    with _shared_sessions():
        _speech, overlap, frame_ms = pyannote_fn(wav_path, pyannote_file, duration)
    items = []
    for cue in request.get("cues") or ():
        start_ms = int(cue["start_ms"])
        end_ms = int(cue["end_ms"])
        if end_ms <= start_ms:
            continue
        items.append({
            "key": int(cue["index"]),
            "overlap_ratio": round(_overlap_ratio(overlap, frame_ms, start_ms, end_ms), 4),
        })
    return {"items": items}


def run_rank(
    wav_path: Path, request: dict, *, pyannote_fn=_run_pyannote_timeline, embed_fn=_extract_embeddings,
) -> dict:
    """重心との類似度の順位で候補を返す。絶対値の閾値は使わず、上位だけを並べる。"""
    pyannote_file = Path(request["pyannote_model_file"])
    wespeaker_file = Path(request["wespeaker_model_file"])
    centroid = decode_vector(request["centroid"])
    duration = wav_duration_ms(wav_path)
    with _shared_sessions():
        _speech, overlap, frame_ms = pyannote_fn(wav_path, pyannote_file, duration)
        spans = [
            (int(cue["index"]), int(cue["start_ms"]), int(cue["end_ms"]))
            for cue in request["cues"]
            if CANDIDATE_MIN_MS <= int(cue["end_ms"]) - int(cue["start_ms"]) <= CANDIDATE_MAX_MS
            and _overlap_ratio(overlap, frame_ms, int(cue["start_ms"]), int(cue["end_ms"])) < CANDIDATE_MAX_OVERLAP
        ]
        if len(spans) > CLUSTER_MAX_CUES:
            picks = np.unique(np.linspace(0, len(spans) - 1, CLUSTER_MAX_CUES).round().astype(int))
            spans = [spans[int(i)] for i in picks]
        vectors = embed_fn(wav_path, wespeaker_file, spans) if spans else {}
    ranked = sorted(
        ((float(np.dot(vector, centroid)), cue_id) for cue_id, vector in vectors.items()),
        key=lambda item: (-item[0], item[1]),
    )
    return {"cue_ids": [cue_id for _score, cue_id in ranked[:CANDIDATE_LIMIT]], "compared": len(vectors)}


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        sys.stderr.write("usage: profile_worker <request_json> <result_json>\n")
        return 2
    request = json.loads(Path(args[0]).read_text(encoding="utf-8"))

    # 完全オフライン・トークン非継承（拡張ASSの安全契約と同じ）
    os.environ["HF_HUB_OFFLINE"] = "1"
    for token_var in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "LIVE_RECORDER_HF_TOKEN"):
        os.environ.pop(token_var, None)

    try:
        import onnxruntime  # noqa: F401
    except Exception as exc:
        sys.stderr.write(f"BLOCKED: onnxruntime unavailable: {exc}\n")
        return 3
    required_models = [("pyannote_model_file", "pyannote_sha256")]
    if request.get("op") in ("extract", "rank"):
        required_models.append(("wespeaker_model_file", "wespeaker_sha256"))
    for key, sha_key in required_models:
        model_file = Path(request[key])
        if not model_file.is_file() or not verify_file_sha256(model_file, str(request[sha_key])):
            sys.stderr.write(f"BLOCKED: model file missing or SHA-256 mismatch: {model_file.name}\n")
            return 3
    try:
        if request["op"] == "extract":
            result = run_extract(request)
        elif request["op"] == "overlap":
            result = run_overlap(request)
        elif request["op"] == "overlap_timeline":
            result = run_overlap_timeline(Path(request["wav"]), request)
        elif request["op"] == "rank":
            result = run_rank(Path(request["wav"]), request)
        else:
            raise ValueError("unknown operation")
    except Exception as exc:
        sys.stderr.write(f"FAILED: profile worker error: {type(exc).__name__}\n")
        return 1
    Path(args[1]).write_text(json.dumps(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
