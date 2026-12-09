"""E1-2.0 の整列（`cohere-transcribe-2.0` のエンコーダーと時刻用の頭）を ONNX にして、ONNX Runtime で動かす試作。

PyTorch の別環境を製品に足さずに済むかを調べる開発用の道具（製品経路外、2026-12-09 利用者決定）。
整列の頭はエンコーダーの8層目（CTC の時刻の頭）と24層目（語境界の頭）だけを読むため、48層のうち先頭25層と
二つの頭だけを書き出す（デコーダーと残りの層は要らない）。入力は1区間（パディングなし）の log-mel 特徴量。

  export  `.venv-tf`（PyTorch）で書き出し、PyTorch の出力との差を確かめる。CPU、float32。
  align   `.venv-tf` に入れた ONNX Runtime（製品と同じ版、CPU）で E1 の区間を整列し、
          `<kit>/aligners/cohere-2-onnx.words.json` を書く。特徴量と語時刻への変換は PyTorch 版と同じ processor を使う
          （製品へ入れる場合は、この2つを NumPy へ移す必要がある）。

出力は本文を含むため、Git 除外の評価フォルダとモデル置き場だけに置く。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]

import asr_bench  # noqa: E402

ONNX_DIR = asr_bench.BENCH / "models" / "cohere-2-align-onnx"
NAME = "cohere-2-onnx"
TIMESTAMP_LAYER, BOUNDARY_LAYER = 8, 24


def _load(dtype_name: str = "float32"):
    import torch
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    os.environ["HF_HUB_OFFLINE"] = "1"
    path = str(asr_bench.model_dir("cohere-2"))
    processor = AutoProcessor.from_pretrained(path, local_files_only=True)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(
        path, dtype=getattr(torch, dtype_name), attn_implementation="eager", local_files_only=True, use_kernels=False)
    model.eval()
    return processor, model


def _wrapper(model):
    import torch
    from torch import nn

    head_config = model.config.alignment_head_config
    assert (head_config.word_timestamp_layer, head_config.word_boundary_layer) == (TIMESTAMP_LAYER, BOUNDARY_LAYER)
    encoder = model.model.encoder

    class AlignNet(nn.Module):
        def __init__(self):
            super().__init__()
            self.subsampler = encoder.subsampler
            self.rotary_emb = encoder.rotary_emb
            self.layers = nn.ModuleList(list(encoder.layers)[:BOUNDARY_LAYER + 1])
            self.head = model.alignment_head

        def forward(self, input_features):
            hidden = self.subsampler(input_features, None)
            positions = torch.arange(hidden.shape[1], device=hidden.device)[None]
            embeddings = self.rotary_emb(hidden, positions)
            timestamp_hidden = hidden
            for index, layer in enumerate(self.layers):
                hidden = layer(hidden, attention_mask=None, conv_mask=None, position_embeddings=embeddings)
                if index == TIMESTAMP_LAYER:
                    timestamp_hidden = hidden
            timestamp = self.head.word_timestamp_head[str(TIMESTAMP_LAYER)](timestamp_hidden)
            projected = self.head.projector(hidden, input_features)
            boundary = self.head.word_boundary_head(projected, padding_mask=None)
            return timestamp, boundary

    return AlignNet().eval()


def _features(processor, audio, *, dither: float | None = 0.0):
    if dither is not None:
        processor.feature_extractor.dither = dither
    inputs = processor.apply_transcription_request(audio, language="ja")
    return inputs


def _valid(features, mask, row: int = 0):
    """processor は末尾をパディングする。このONNXはマスクを持たないので、有効なフレームだけを渡す。"""
    return features[row:row + 1, :int(mask[row].sum())]


def _run_rows(run, features, mask):
    """行（長い区間の分割）ごとに有効フレームだけを通し、モデルと同じ形（パディング部は0）へ戻す。"""
    import numpy as np

    total = features.shape[1]
    encoder_frames = -(-total // 8)
    timestamps, boundaries = [], []
    for row in range(features.shape[0]):
        t, b = run(np.ascontiguousarray(_valid(features, mask, row)))
        timestamps.append(np.pad(t[0], ((0, encoder_frames - t.shape[1]), (0, 0))))
        boundaries.append(np.pad(b[0], ((0, total - b.shape[1]), (0, 0))))
    return np.stack(timestamps), np.stack(boundaries)


def export() -> dict:
    import numpy as np
    import torch

    processor, model = _load("float32")
    net = _wrapper(model)
    rng = np.random.default_rng(0)
    audio = (rng.standard_normal(16000 * 7) * 0.05).astype(np.float32)
    inputs = _features(processor, audio)
    features, mask = inputs["input_features"].float(), inputs["attention_mask"]
    with torch.inference_mode():
        valid = _valid(features, mask)
        mine = net(valid)
        encoded = model.model.encoder(features, attention_mask=mask, output_hidden_states=True)
        theirs = model.get_alignment_logits(encoded, features, mask)
    t_frames, b_frames = mine[0].shape[1], mine[1].shape[1]
    wrapper_difference = {
        "timestamp_max_abs": float((mine[0] - theirs.word_timestamp_logits[:, :t_frames]).abs().max()),
        "timestamp_scale": float(theirs.word_timestamp_logits.abs().max()),
        "boundary_max_abs": float((mine[1] - theirs.word_boundary_logits[:, :b_frames]).abs().max()),
        "argmax_agree": float((mine[0].argmax(-1) == theirs.word_timestamp_logits[:, :t_frames].argmax(-1))
                              .float().mean()),
        "frames": [int(mask.shape[1]), int(mask.sum()), t_frames, int(theirs.word_timestamp_logits.shape[1])],
    }
    features = valid
    ONNX_DIR.mkdir(parents=True, exist_ok=True)
    frames = torch.export.Dim("frames", min=64, max=4000)
    started = time.perf_counter()
    torch.onnx.export(
        net, (features,), str(ONNX_DIR / "model.onnx"), input_names=["input_features"],
        output_names=["word_timestamp_logits", "word_boundary_logits"],
        dynamic_shapes={"input_features": {1: frames}}, dynamo=True, external_data=True, opset_version=18,
    )
    seconds = time.perf_counter() - started
    # 長さの違う2本で、書き出した後の比較に使う参照を残す
    reference = {}
    for n, seconds_long in enumerate((3, 25)):
        clip = (rng.standard_normal(16000 * seconds_long) * 0.05).astype(np.float32)
        inputs = _features(processor, clip)
        x = _valid(inputs["input_features"].float(), inputs["attention_mask"])
        with torch.inference_mode():
            t, b = net(x)
        reference |= {f"input{n}": x.numpy(), f"timestamp{n}": t.numpy(), f"boundary{n}": b.numpy()}
    np.savez(ONNX_DIR / "reference.npz", **reference)
    return {"wrapper_vs_model_max_abs": wrapper_difference, "export_seconds": round(seconds, 1),
            "onnx_bytes": sum(p.stat().st_size for p in ONNX_DIR.iterdir())}


def check() -> dict:
    import numpy as np
    import onnxruntime

    session = onnxruntime.InferenceSession(str(ONNX_DIR / "model.onnx"), providers=["CPUExecutionProvider"])
    reference = np.load(ONNX_DIR / "reference.npz")
    result = {}
    for n in range(2):
        t, b = session.run(None, {"input_features": reference[f"input{n}"]})
        result[f"clip{n}"] = {"timestamp_max_abs": float(np.abs(t - reference[f"timestamp{n}"]).max()),
                              "boundary_max_abs": float(np.abs(b - reference[f"boundary{n}"]).max()),
                              "argmax_agree": float((t.argmax(-1) == reference[f"timestamp{n}"].argmax(-1)).mean())}
    return result


def align(kit_dir: Path, out: Path, *, threads: int | None = None, name: str = NAME) -> dict:
    import numpy as np
    import onnxruntime
    import torch

    from speech_eval_realign import SOURCE

    os.environ["HF_HUB_OFFLINE"] = "1"
    from transformers import AutoProcessor

    processor = AutoProcessor.from_pretrained(str(asr_bench.model_dir("cohere-2")), local_files_only=True)
    options = onnxruntime.SessionOptions()
    if threads:
        options.intra_op_num_threads = threads
    started = time.perf_counter()
    session = onnxruntime.InferenceSession(str(ONNX_DIR / "model.onnx"), options, providers=["CPUExecutionProvider"])
    load_seconds = time.perf_counter() - started
    kit = json.loads((kit_dir / "windows.json").read_text(encoding="utf-8"))
    source = json.loads((out / f"{SOURCE}.words.json").read_text(encoding="utf-8"))
    import asr_bench_pipeline as pipeline

    spent = {"features": 0.0, "onnx": 0.0, "words": 0.0}
    failed, audio_seconds, chunk_seconds = 0, 0.0, 0.0
    for clip_id, clip in pipeline._kit_clips(kit):
        audio = asr_bench.read_wave(kit_dir / clip["audio"])
        audio_seconds += len(audio) / 16000
        for row in source["clips"][clip_id]:
            row["words"] = []
            if not pipeline._letters(row["text"]):
                continue
            piece = audio[round(row["start"] * 16000):round(row["end"] * 16000)]
            chunk_seconds += len(piece) / 16000
            begin = time.perf_counter()
            # PyTorch 版（`asr_bench_pipeline.realign`）と同じ processor の既定（dither を含む）で作る
            inputs = processor.apply_transcription_request(piece, language="ja")
            index = inputs.get("audio_chunk_index")
            spent["features"] += time.perf_counter() - begin
            mask = inputs["attention_mask"]
            begin = time.perf_counter()
            timestamp, boundary = _run_rows(lambda x: session.run(None, {"input_features": x}),
                                            inputs["input_features"].float().numpy(), mask.numpy())
            spent["onnx"] += time.perf_counter() - begin
            begin = time.perf_counter()
            from transformers.models.cohere_asr_v2.modeling_cohere_asr_v2 import CohereAsrV2AlignmentLogits

            logits = CohereAsrV2AlignmentLogits(word_timestamp_logits=torch.from_numpy(timestamp),
                                                word_boundary_logits=torch.from_numpy(boundary))
            timed = processor.align_word_timestamps([row["text"]], logits, mask, language="ja", audio_chunk_index=index)
            row["words"] = [(w["text"], *w["timestamp"]) for w in timed[0]["chunks"]]
            spent["words"] += time.perf_counter() - begin
            failed += not row["words"]
        print(f"{clip_id}: 完了", file=sys.stderr, flush=True)
    from speech_eval_aligners import folder_bytes, peak_ram_mib

    meta = {"name": name, "device": "CPU", "peak_ram_mib": peak_ram_mib(), "weight_bytes": folder_bytes(ONNX_DIR), "onnxruntime": onnxruntime.__version__, "threads": threads or os.cpu_count(),
            "load_seconds": round(load_seconds, 1), "audio_seconds": round(audio_seconds, 1),
            "chunk_seconds": round(chunk_seconds, 1), "process_seconds": round(sum(spent.values()), 1),
            **{f"{k}_seconds": round(v, 1) for k, v in spent.items()}, "unaligned_chunks": failed,
            "product_speech_busy": asr_bench.product_speech_busy()}
    asr_bench.write_json(out / f"{name}.words.json", {"meta": meta, "clips": source["clips"]})
    return meta


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("export", "check", "align"))
    parser.add_argument("--kit", type=Path, default=asr_bench.KIT)
    parser.add_argument("--threads", type=int)
    parser.add_argument("--name", default=NAME, help="align の出力名（スレッド数を変えた計測用）")
    args = parser.parse_args(argv)
    if args.command == "export":
        report = export()
    elif args.command == "check":
        report = check()
    else:
        report = align(args.kit, args.kit / "aligners", threads=args.threads, name=args.name)
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
