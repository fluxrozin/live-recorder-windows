"""E1（large-v3 の本文と区切りのまま時刻だけ差し替える）の時刻の出所を3つの整列で比べる開発用の試作。

`prepare`（製品の `.venv`）→ `export`（`local-artifacts/asr-bench/.venv-tf`、1回だけ）→
`cohere cohere-2` と `cohere cohere-2-nano`（`.venv-tf`、GPU）→ `ctc`（製品の `.venv`、CPU の ONNX Runtime）→
`build` → `score`（製品の `.venv`）の順に実行する。出力は本文を含むため Git 除外の
`local-artifacts/speech-eval/aligners/`。以下の規則は整列の実行前に固定し、結果を見た後に変えない。

本文・区間・時刻の付け直し  `speech_eval_realign` の E1 と同じ。
Cohere   `asr_bench_pipeline.realign`（エンコーダーだけの整列）。モデルだけを替える。
CTC      `reazon-research/japanese-wav2vec2-large-rs35kh` を ONNX にし、区間の前後に 0.5 秒の無音を足して
         （モデルカードの推奨）正規化し、CTC の Viterbi で強制整列する。時刻は非 blank のフレームだけで、
         1フレームは 20ms。本文は正規化した文字（文字と数字だけ）。語彙にない文字は整列から外し、時刻を
         付けない（E1 の Cohere で時刻の付かない文字と同じ扱い。cue は残りの文字の時刻を使う）。
         ctc-chars   1文字ずつの語彙を目標にする（主の方式）
         ctc-pieces  モデルのトークナイザと同じ最長一致の語彙片を目標にし、片の時間は文字数で等分する（参考）
比較     全方式で対応が付いた発話だけで、現行（A）と Cohere 2.0 に対する2者比較（95%区間）。
"""

from __future__ import annotations

import argparse
import collections
import ctypes
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]

import asr_bench  # noqa: E402
import asr_bench_pipeline as pipeline  # noqa: E402
import speech_eval_realign as e1  # noqa: E402

OUT = asr_bench.KIT / "aligners"
CTC_REPO = "reazon-research/japanese-wav2vec2-large-rs35kh"
CTC_REVISION = "2162c9edb97f362f7623d6b3a2e417458e879bca"
CTC_SOURCE = asr_bench.BENCH / "models" / "wav2vec2-rs35kh"
CTC_ONNX = asr_bench.BENCH / "models" / "wav2vec2-rs35kh-onnx"
COHERE = ("cohere-2", "cohere-2-nano")
CTC = ("ctc-chars", "ctc-pieces")
ALIGNERS = (*COHERE, *CTC)
REFERENCE = "cohere-2"
WINDOW_TAGS = ("bgm", "bg_voice", "overlap", "quiet")
BLANK = 0  # config.json の pad_token_id（語彙では "<unk>" の位置）
RATE = 16000
FRAME_SECONDS = 320 / RATE
PAD_SECONDS = 0.5


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def peak_ram_mib() -> int:
    """このプロセスのワーキングセットの最大。"""

    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [
            (name, ctypes.c_size_t) for name in (
                "peak_working_set", "working_set", "peak_paged", "paged", "peak_nonpaged", "nonpaged",
                "pagefile", "peak_pagefile")]

    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    kernel32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError()
    return round(counters.peak_working_set / 1024 ** 2)


def folder_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and ".cache" not in p.parts)


# --- CTC の整列 -----------------------------------------------------------------

def tokenize(letters: str, vocab: dict[str, int], pieces: bool) -> list[tuple[str, int]]:
    """正規化した文字列を (語彙片, 番号) にする。語彙にない文字は飛ばす。

    pieces=False は1文字ずつ。True は左から最長一致（モデルのトークナイザの追加語彙と同じ）。
    """
    longest = max(map(len, vocab), default=1) if pieces else 1
    found, position = [], 0
    while position < len(letters):
        for size in range(min(longest, len(letters) - position), 0, -1):
            piece = letters[position:position + size]
            if vocab.get(piece, BLANK) != BLANK:
                found.append((piece, vocab[piece]))
                position += size
                break
        else:
            position += 1
    return found


def viterbi_spans(log_probs, tokens: list[int], blank: int = BLANK) -> list[tuple[int, int]] | None:
    """CTC の強制整列。目標の各 token が出るフレームの [最初, 最後+1)。長さが足りなければ None。"""
    import numpy as np

    frames, count = len(log_probs), len(tokens)
    if not count or not frames:
        return None
    labels = np.full(2 * count + 1, blank)
    labels[1::2] = tokens
    states = len(labels)
    # 2つ前（blank を飛ばす）から来られるのは、直前の token と異なる token の状態だけ
    skip = np.zeros(states, dtype=bool)
    skip[3::2] = labels[3::2] != labels[1:-2:2]
    score = np.full(states, -np.inf)
    score[:2] = log_probs[0, labels[:2]]
    back = np.zeros((frames, states), dtype=np.int8)
    options = np.empty((3, states))
    for frame in range(1, frames):
        options[0] = score
        options[1, 0], options[1, 1:] = -np.inf, score[:-1]
        options[2, :2], options[2, 2:] = -np.inf, score[:-2]
        options[2, ~skip] = -np.inf
        back[frame] = options.argmax(axis=0)
        score = options.max(axis=0) + log_probs[frame, labels]
    state = states - 1 if score[-1] >= score[-2] else states - 2
    if not np.isfinite(score[state]):
        return None
    spans: list[list[int] | None] = [None] * count
    for frame in range(frames - 1, -1, -1):
        if state % 2:
            index = state // 2
            if spans[index] is None:
                spans[index] = [frame, frame + 1]
            else:
                spans[index][0] = frame
        state -= int(back[frame, state])
    return [tuple(span) for span in spans] if all(spans) else None


def ctc_words(log_probs, letters: str, vocab: dict[str, int], pieces: bool, seconds: float) -> list[tuple]:
    """区間内の秒の (語彙片, 開始, 終了)。log_probs は前後に無音を足した音声のもの。"""
    found = tokenize(letters, vocab, pieces)
    spans = viterbi_spans(log_probs, [number for _piece, number in found])
    if spans is None:
        return []
    return [
        (piece, *(round(min(max(f * FRAME_SECONDS - PAD_SECONDS, 0.0), seconds), 3) for f in span))
        for (piece, _number), span in zip(found, spans)
    ]


def prepare_input(audio):
    """前後に無音を足し、モデルの前処理（平均0・分散1）をする。"""
    import numpy as np

    padded = np.pad(audio, int(PAD_SECONDS * RATE))
    return ((padded - padded.mean()) / np.sqrt(padded.var() + 1e-7)).astype(np.float32)[None]


# --- export ---------------------------------------------------------------------

def export() -> dict:
    """`.venv-tf` で ONNX を作り、製品側で照合できるよう合成音の PyTorch の出力を残す。"""
    import numpy as np
    import torch
    from transformers import Wav2Vec2ForCTC

    os.environ["HF_HUB_OFFLINE"] = "1"
    model = Wav2Vec2ForCTC.from_pretrained(
        str(CTC_SOURCE), dtype=torch.float32, local_files_only=True, attn_implementation="eager").eval()

    class Logits(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.model = model

        def forward(self, input_values):
            return self.model(input_values).logits

    CTC_ONNX.mkdir(parents=True, exist_ok=True)
    target = CTC_ONNX / "model.onnx"
    torch.onnx.export(
        Logits().eval(), (torch.zeros(1, 5 * RATE),), str(target), input_names=["input_values"],
        output_names=["logits"], dynamic_axes={"input_values": {1: "samples"}, "logits": {1: "frames"}},
        opset_version=17, dynamo=False)
    rng = np.random.default_rng(1)
    reference = {}
    for number, seconds in enumerate((3, 11)):
        audio = prepare_input(rng.standard_normal(seconds * RATE).astype(np.float32) * 0.1)
        with torch.inference_mode():
            reference[f"input{number}"] = audio
            reference[f"logits{number}"] = model(torch.from_numpy(audio)).logits.numpy()
    np.savez(CTC_ONNX / "reference.npz", **reference)
    (CTC_ONNX / "vocab.json").write_bytes((CTC_SOURCE / "vocab.json").read_bytes())
    return {"repo": CTC_REPO, "revision": CTC_REVISION, "onnx_bytes": folder_bytes(CTC_ONNX)}


# --- ctc ------------------------------------------------------------------------

def ctc(out: Path) -> dict:
    """製品の `.venv` の ONNX Runtime（CPU）で整列する。PyTorch と transformers は読み込まない。"""
    import numpy as np
    import onnxruntime

    busy = asr_bench.product_speech_busy()  # CPU の速さに影響するので記録する
    kit = _read(asr_bench.KIT / "windows.json")
    clips = _read(out / f"{e1.SOURCE}.words.json")["clips"]
    vocab = _read(CTC_ONNX / "vocab.json")
    started = time.perf_counter()
    session = onnxruntime.InferenceSession(str(CTC_ONNX / "model.onnx"), providers=["CPUExecutionProvider"])
    load_seconds = time.perf_counter() - started
    check = np.load(CTC_ONNX / "reference.npz")
    difference = max(
        float(np.abs(session.run(None, {"input_values": check[f"input{n}"]})[0] - check[f"logits{n}"]).max())
        for n in range(2))
    results = {name: json.loads(json.dumps(clips)) for name in CTC}
    spent = {name: 0.0 for name in ("emission", *CTC)}
    audio_seconds, chunk_seconds, missing = 0.0, 0.0, collections.Counter()
    for clip_id, clip in pipeline._kit_clips(kit):
        audio = asr_bench.read_wave(asr_bench.KIT / clip["audio"])
        audio_seconds += len(audio) / RATE
        for index, row in enumerate(clips[clip_id]):
            letters = "".join(pipeline._letters(char) for char in row["text"])
            for name in CTC:
                results[name][clip_id][index]["words"] = []
            if not letters:
                continue
            piece = audio[round(row["start"] * RATE):round(row["end"] * RATE)]
            begin = time.perf_counter()
            logits = session.run(None, {"input_values": prepare_input(piece)})[0][0]
            top = logits.max(axis=1, keepdims=True)
            log_probs = logits - top - np.log(np.exp(logits - top).sum(axis=1, keepdims=True))
            spent["emission"] += time.perf_counter() - begin
            chunk_seconds += len(piece) / RATE
            missing["letters"] += len(letters)
            missing["out_of_vocab"] += sum(vocab.get(c, BLANK) == BLANK for c in letters)
            for name in CTC:
                begin = time.perf_counter()
                words = ctc_words(log_probs, letters, vocab, name == "ctc-pieces", len(piece) / RATE)
                spent[name] += time.perf_counter() - begin
                results[name][clip_id][index]["words"] = words
                missing[f"unaligned_chunks_{name}"] += not words
        print(f"{clip_id}: 完了", file=sys.stderr, flush=True)
    meta = {
        "audio_seconds": round(audio_seconds, 1), "chunk_seconds": round(chunk_seconds, 1),
        "load_seconds": round(load_seconds, 1), "peak_ram_mib": peak_ram_mib(), "device": "CPU",
        "logical_cpus": os.cpu_count(), "onnxruntime": onnxruntime.__version__,
        "torch_loaded": "torch" in sys.modules or "transformers" in sys.modules,
        "max_logit_difference_from_pytorch": round(difference, 5), "product_speech_busy": busy, **missing,
    }
    for name in CTC:
        run = {**meta, "name": name, "process_seconds": round(spent["emission"] + spent[name], 1),
               "viterbi_seconds": round(spent[name], 1)}
        asr_bench.write_json(out / f"{name}.words.json", {"meta": run, "clips": results[name]})
    return {**meta, "emission_seconds": round(spent["emission"], 1),
            **{f"viterbi_seconds_{name}": round(spent[name], 1) for name in CTC}}


def cohere(out: Path, name: str, kit_dir: Path | None = None) -> dict:
    os.environ["HF_HOME"] = str(asr_bench.BENCH / "models" / "hf-home")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    pipeline.realign(out, e1.SOURCE, name, model_key=name, kit_dir=kit_dir)
    path = out / f"{name}.words.json"
    payload = _read(path)
    payload["meta"] |= {"device": "GPU", "peak_ram_mib": peak_ram_mib(),
                        "weight_bytes": folder_bytes(asr_bench.model_dir(name))}
    asr_bench.write_json(path, payload)
    return payload["meta"]


def _active_aligners(out: Path, aligners: tuple[str, ...] | None = None) -> tuple[str, ...]:
    if aligners is not None:
        return aligners
    present = tuple(name for name in ALIGNERS if (out / f"{name}.words.json").is_file())
    return present or COHERE


# --- build ----------------------------------------------------------------------

def build(out: Path, kit_dir: Path | None = None, *, aligners: tuple[str, ...] | None = None) -> dict:
    from speech_eval_kit import load_kit

    from live_recorder_windows.subtitles import parse_srt, render_speech_srt

    kit_root = kit_dir or asr_bench.KIT
    baseline_dir = kit_root / "align-a"
    kit = load_kit(kit_root)
    report: dict = {}
    for name in _active_aligners(out, aligners):
        payload = _read(out / f"{name}.words.json")
        totals: collections.Counter = collections.Counter()
        identical = 0
        for clip_id, clip in pipeline._kit_clips(kit):
            current = e1._current_cues(clip_id, baseline_dir)
            cues, counts = e1.retime(current, payload["clips"][clip_id])
            totals.update(counts)
            target = out / name
            target.mkdir(parents=True, exist_ok=True)
            srt_path = target / f"{clip_id}_speech.srt"
            srt_path.write_bytes(render_speech_srt(cues, clip["end_ms"] - clip["start_ms"]))
            asr_bench.write_json(target / f"{clip_id}_cues.json", {"cues": cues})
            # 確定SRTを読み戻し、順序含め現行と1文字も違わないことを検証する
            identical += [c["text"] for c in parse_srt(srt_path)] == [c["text"] for c in current]
        report[name] = {
            "alignment": e1.alignment_summary([row for rows in payload["clips"].values() for row in rows]),
            "clips_with_identical_text": identical, **totals,
        }
    asr_bench.write_json(out / "build.json", report)
    return report


# --- score ----------------------------------------------------------------------

def common_labels(windows: list[dict], labels: dict, methods: list) -> dict:
    """全方式で対応が付いた発話の境界だけを残したラベル（2者比較の母集団を表とそろえる）。"""
    from speech_eval_score import boundary_errors

    result = {}
    for window in windows:
        label = labels[window["id"]]
        errors = [boundary_errors(window, label, m) for m in methods]
        keep = [pair for i, pair in enumerate(label.get("boundaries") or []) if all(e[i] is not None for e in errors)]
        result[window["id"]] = {**label, "boundaries": keep}
    return result


def evaluate_next_plan(pairs: dict, disqualified: dict[str, list[str]] | None = None) -> dict:
    """2026-12-08 事前固定計画（#speech-next-eval-plan）の採用条件・2.0/nano 選定を機械判定する。"""
    bad = disqualified or {}
    checks: dict[str, dict] = {}
    for name in COHERE:
        pair = pairs.get(f"A->{name}")
        boundary = (pair or {}).get("boundary_common") or {}
        if name in bad or not boundary:
            checks[name] = {
                "eligible": False, "disqualified": name in bad, "passes": False,
                "median_improved": False, "ge_1000ms_not_worse": False, "p95_not_worse": False,
            }
            continue
        median_improved = (
            boundary.get("start_median_ms", {}).get("verdict") == "改善"
            and boundary.get("end_median_ms", {}).get("verdict") == "改善"
        )
        ge_keys = [k for k in ("edges_ge_1000ms_count", "start_ge_1000ms_count", "end_ge_1000ms_count") if k in boundary]
        ge_not_worse = bool(ge_keys) and all(boundary[k].get("verdict") != "悪化" for k in ge_keys)
        p95_not_worse = (
            boundary.get("start_p95_ms", {}).get("verdict") != "悪化"
            and boundary.get("end_p95_ms", {}).get("verdict") != "悪化"
        )
        checks[name] = {
            "eligible": True, "disqualified": False,
            "median_improved": median_improved,
            "ge_1000ms_not_worse": ge_not_worse,
            "p95_not_worse": p95_not_worse,
            "passes": median_improved and ge_not_worse and p95_not_worse,
        }
    pass_20 = checks["cohere-2"]["passes"]
    pass_nano = checks["cohere-2-nano"]["passes"]
    nano_regressed_metrics: list[str] = []
    if pass_20 and pass_nano:
        head_to_head = (pairs.get("cohere-2->cohere-2-nano") or {}).get("boundary_common") or {}
        for key in (
            "start_median_ms", "end_median_ms", "start_p95_ms", "end_p95_ms",
            "edges_ge_1000ms_count", "start_ge_1000ms_count", "end_ge_1000ms_count",
        ):
            if head_to_head.get(key, {}).get("verdict") == "悪化":
                nano_regressed_metrics.append(key)
        selected = "cohere-2" if nano_regressed_metrics else "cohere-2-nano"
    elif pass_nano:
        selected = "cohere-2-nano"
    elif pass_20:
        selected = "cohere-2"
    else:
        selected = None
    return {
        "adopt_e1": selected is not None,
        "selected_candidate": selected,
        "checks": checks,
        "nano_regressed_vs_2_0": nano_regressed_metrics,
    }


def describe_by_tags(windows: list[dict], labels: dict, methods: list, names: list[str]) -> dict:
    """窓タグ（BGM・背景の声・重なり・小声）ごとの境界誤差の記述集計（判定には使わない）。"""
    from speech_eval_score import compare_boundaries

    extra = sorted({
        tag for w in windows for tag in (labels.get(w["id"], {}).get("tags") or []) if tag not in WINDOW_TAGS
    })
    summary: dict[str, dict] = {}
    for tag in (*WINDOW_TAGS, *extra):
        subset = [w for w in windows if tag in (labels.get(w["id"], {}).get("tags") or [])]
        boundary = compare_boundaries(subset, labels, methods, names, replicates=1, seed=1) if subset else {}
        summary[tag] = {"windows": len(subset), "boundary": boundary}
    return summary


def score(
    out: Path,
    kit_dir: Path | None = None,
    *,
    aligners: tuple[str, ...] | None = None,
    splits: tuple[str, ...] = ("dev", "final"),
    replicates: int = 2000,
) -> dict:
    from speech_eval_kit import load_kit
    from speech_eval_score import automatic_metrics, compare_boundaries, load_labels, load_method, run_score

    kit_root = kit_dir or asr_bench.KIT
    baseline_dir = kit_root / "align-a"
    labels_path = kit_root / "labels.json"
    kit, labels = load_kit(kit_root), load_labels(labels_path)
    reader = asr_bench.kana_reader()
    active = _active_aligners(out, aligners)
    folders = {"A": baseline_dir}
    disqualified: dict[str, list[str]] = {}
    eligible_aligners: list[str] = []
    for name in active:
        mismatched = e1.verify_identical_cue_texts(kit, baseline_dir, out / name)
        if mismatched:
            disqualified[name] = mismatched
        else:
            folders[name] = out / name
            eligible_aligners.append(name)
    loaded = {name: load_method(folder, kit) for name, folder in folders.items()}
    methods = list(loaded.values())
    pairs = [
        (base, name) for base in ("A", REFERENCE) for name in eligible_aligners
        if base in loaded and name != base
    ]
    report: dict = {
        "runs": {
            name: _read(out / f"{name}.words.json")["meta"]
            for name in active if (out / f"{name}.words.json").is_file()
        },
        "disqualified": disqualified,
    }
    for split in splits:
        recordings = [n for n, r in kit["recordings"].items() if split == "all" or r["split"] == split]
        windows = [w for w in kit["windows"]
                   if (split == "all" or w["split"] == split) and labels.get(w["id"], {}).get("speaker")
                   and all(m.covers(w["recording"], w["start_ms"], w["end_ms"]) for m in methods)]
        shared = common_labels(windows, labels, methods)
        entry: dict = {
            "boundary": compare_boundaries(windows, labels, methods, list(loaded), replicates=1, seed=1),
            "common_utterances": sum(
                len(v["boundaries"]) for w, v in ((w, shared[w["id"]]) for w in windows) if v.get("speaker") != "N"),
            "by_tag": describe_by_tags(windows, labels, methods, list(loaded)),
            "automatic": {}, "pairs": {},
        }
        for name, method in loaded.items():
            values = automatic_metrics(kit, method, recordings, methods)
            entry["automatic"][name] = {k: values[k] for k in ("cues", "short_cues_lt_1_5s", "overlapping_cues")}
        for a, b in pairs:
            scored = run_score(kit_root, labels_path, folders[a], folders[b], split=split, replicates=replicates)
            reading = pipeline.reading_scores(kit, labels, [loaded[a], loaded[b]], ["A", "B"], split, reader)
            boundary = compare_boundaries(
                windows, shared, [loaded[a], loaded[b]], ["A", "B"], replicates=replicates, seed=1)
            entry["pairs"][f"{a}->{b}"] = {
                "boundary_common": boundary, "boundary_pairwise": scored["boundary"],
                "cer": scored["text"]["cer"], "reading_cer": reading["reading_cer"]}
        entry["next_plan_decision"] = evaluate_next_plan(entry["pairs"], disqualified)
        report[split] = entry
    asr_bench.write_json(out / "score.json", report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("vad", "prepare", "export", "cohere", "ctc", "build", "score"))
    parser.add_argument("model", nargs="?", choices=COHERE)
    parser.add_argument("--kit", type=Path, default=asr_bench.KIT, help="評価キットのフォルダ（新規録画時は別フォルダを指定）")
    parser.add_argument("--out", type=Path, help="整列出力先（既定は <kit>/aligners）")
    parser.add_argument("--aligners", help="対象の整列器をカンマ区切りで指定（省略時は出力済みのものを自動検出）")
    parser.add_argument("--split", choices=("dev", "final", "all"), help="score の対象 split（省略時は dev と final）")
    args = parser.parse_args(argv)
    if (args.command == "cohere") != (args.model is not None):
        parser.error("モデル名は cohere だけで指定します")
    out = args.out or (args.kit / "aligners")
    aligners = tuple(item.strip() for item in args.aligners.split(",") if item.strip()) if args.aligners else None
    if args.command == "export":
        report = export()
    elif args.command == "vad":
        report = pipeline.run_vad(out, kit_dir=args.kit)
    elif args.command == "prepare":
        report = e1.prepare(out, kit_dir=args.kit)
    elif args.command == "cohere":
        report = cohere(out, args.model, kit_dir=args.kit)
    elif args.command == "ctc":
        report = ctc(out)
    elif args.command == "build":
        report = build(out, kit_dir=args.kit, aligners=aligners)
    else:
        splits = (args.split,) if args.split else ("dev", "final")
        report = score(out, kit_dir=args.kit, aligners=aligners, splits=splits)
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
