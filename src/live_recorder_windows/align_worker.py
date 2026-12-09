"""字幕の時刻合わせの隔離子プロセス（別実行環境 `align-env` の Python で動かす。#subtitle-alignment）。

製品の依存を import しない（標準ライブラリと、`align-env` の torch・transformers だけ）。
使い方：`align_worker.py <wav> <model_dir> <request.json>`。request は `{"chunks": [{"start", "end", "text"}]}`
（秒、本文は区間ごと）。標準出力は `{"chunks": [{"words": [[語, 開始秒, 終了秒]]}], ...}`（時刻は区間の先頭から）。
本文は変えず、Cohere 2.0 のエンコーダーの整列機能で語の時刻だけを付ける。モデルはローカルから
オフラインで読む。GPU（CUDA）が無ければ動かさない（終了コード3）。区間ごとの失敗はその区間だけ語を空にする。
"""

from __future__ import annotations

import json
import os
import sys
import time
import wave
from pathlib import Path

RATE = 16000


def _load_wav(path: str):
    import numpy as np

    with wave.open(path, "rb") as stream:
        raw = stream.readframes(stream.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0 if raw else np.zeros(0, dtype=np.float32)


def align_chunk(torch, processor, model, audio, text: str, language: str = "ja") -> list[list]:
    """1区間の語の時刻 [[語, 開始, 終了]]。処理は評価の `asr_bench_pipeline.realign` と同じ。"""
    inputs = processor.apply_transcription_request(audio, language=language)
    index = inputs.get("audio_chunk_index")
    inputs = inputs.to(model.device, dtype=model.dtype)
    with torch.inference_mode():
        encoded = model.model.encoder(
            inputs["input_features"], attention_mask=inputs["attention_mask"], output_hidden_states=True)
        logits = model.get_alignment_logits(encoded, inputs["input_features"], inputs["attention_mask"])
    timed = processor.align_word_timestamps(
        [text], logits, inputs["attention_mask"], language=language, audio_chunk_index=index)
    return [[w["text"], float(w["timestamp"][0]), float(w["timestamp"][1])] for w in timed[0]["chunks"]]


def main() -> int:
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) != 4:
        sys.stderr.write("usage: align_worker <wav> <model_dir> <request.json>\n")
        return 2
    wav_path, model_dir, request_path = sys.argv[1:]
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    for token_var in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "LIVE_RECORDER_HF_TOKEN"):
        os.environ.pop(token_var, None)
    began = time.perf_counter()
    try:
        import torch
        from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

        if not torch.cuda.is_available():
            sys.stderr.write("BLOCKED: CUDA is not available to the alignment environment\n")
            return 3
        processor = AutoProcessor.from_pretrained(model_dir, local_files_only=True)
        model = AutoModelForSpeechSeq2Seq.from_pretrained(
            model_dir, dtype=torch.bfloat16, device_map="cuda:0", local_files_only=True, use_kernels=False)
    except Exception as exc:
        sys.stderr.write(f"BLOCKED: alignment model load failed: {type(exc).__name__}: {exc}\n")
        return 3
    loaded = time.perf_counter()
    try:
        request = json.loads(Path(request_path).read_text(encoding="utf-8"))
        language = str(request.get("language") or "ja").strip() or "ja"
        audio = _load_wav(wav_path)
        torch.cuda.reset_peak_memory_stats()
        results, failed = [], 0
        for chunk in request["chunks"]:
            words: list[list] = []
            piece = audio[round(float(chunk["start"]) * RATE):round(float(chunk["end"]) * RATE)]
            if piece.size and str(chunk["text"]).strip():
                try:
                    words = align_chunk(torch, processor, model, piece, str(chunk["text"]), language=language)
                except Exception as exc:
                    # 本文は出さず、種類だけ残す。この区間だけ語を空にし、残りは続ける。
                    sys.stderr.write(f"alignment failed for one chunk: {type(exc).__name__}\n")
                    torch.cuda.empty_cache()
            failed += not words
            results.append({"words": words})
        payload = {
            "chunks": results, "failed_chunks": failed, "audio_seconds": round(audio.size / RATE, 1),
            "load_seconds": round(loaded - began, 1), "process_seconds": round(time.perf_counter() - loaded, 1),
            "peak_vram_mib": round(torch.cuda.max_memory_allocated() / 1024 ** 2),
        }
        sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        sys.stdout.buffer.flush()
        return 0
    except Exception as exc:
        sys.stderr.write(f"FAILED: alignment error: {type(exc).__name__}: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
