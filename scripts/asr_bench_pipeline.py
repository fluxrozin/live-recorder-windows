"""候補の認識モデルを録画の流れ全体で比べる開発用の試作（製品は変えない）。

抽出評価の切り出し音声（約10分×8）を、`vad`（製品の `.venv`。製品と同じVAD設定に上限30秒を足す）→
`run`（モデルの仮想環境。区間ごとに認識して語時刻を付ける）→ `build`（製品の `.venv`。句読点と無音で
cue に区切り、製品の本文フィルタを通して音声SRTにする）→ `score`（製品の現行出力 `align-a` と比べる）。
区切りの規則は調整用の録画だけで選んだ値（1.5秒未満の cue が現行以下になる中で、結合が控えめなもの）。出力は Git 除外の `local-artifacts/asr-bench/pipeline/`。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import tomllib
import unicodedata
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]

import asr_bench  # noqa: E402

OUT = asr_bench.BENCH / "pipeline"
BASELINE_DIR = asr_bench.KIT / "align-a"  # 現行の製品の推論子で切り出しを認識した出力
MODELS = ("cohere-2", "qwen3-asr")
# Qwen の本文に Cohere の整列機能で時刻を付け直す切り分け用（認識と時刻合わせのどちらの差かを見る）
REALIGNED = "qwen3-asr+cohere-align"
MAX_CHUNK_SECONDS = 30
RETRY_DEPTH = 2  # 暴走した区間を分けて認識し直す回数の上限（30秒→15秒→約8秒）
SENTENCE_END = "。！？!?"
CLAUSE_END = "、,，"
GAP_SECONDS = 0.5   # これ以上の無音で区切る
SOFT_CHARS = 20     # これより長ければ読点で区切る
HARD_CHARS = 40     # 句読点も無音もなくても区切る
HARD_SECONDS = 8.0
MIN_CUE_SECONDS = 1.0   # これより短い cue は隣へ結合する（0 は結合しない）
MERGE_GAP_SECONDS = 1.0  # 結合してよい無音の長さ


def _kit_clips(kit: dict) -> list[tuple[str, dict]]:
    return [(clip["id"], clip) for r in kit["recordings"].values() for clip in r["clips"]]


# --- vad ------------------------------------------------------------------------

def run_vad(out: Path, kit_dir: Path | None = None) -> dict:
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    from speech_eval_kit import load_kit

    kit_root = kit_dir or asr_bench.KIT
    speech = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))["subtitles"]["speech"]
    options = VadOptions(**speech["vad"], max_speech_duration_s=MAX_CHUNK_SECONDS)
    chunks, seconds = {}, {}
    for clip_id, clip in _kit_clips(load_kit(kit_root)):
        audio = asr_bench.read_wave(kit_root / clip["audio"])
        begin = time.perf_counter()
        spans = get_speech_timestamps(audio, options)
        seconds[clip_id] = round(time.perf_counter() - begin, 3)
        chunks[clip_id] = [[span["start"] / 16000, span["end"] / 16000] for span in spans]
    asr_bench.write_json(out / "vad.json", {"chunks": chunks, "seconds": seconds})
    lengths = [end - start for spans in chunks.values() for start, end in spans]
    return {"clips": len(chunks), "chunks": len(lengths), "longest_seconds": round(max(lengths), 1) if lengths else 0.0,
            "speech_seconds": round(sum(lengths), 1)}


# --- run ------------------------------------------------------------------------

def is_runaway(text: str, words: list) -> bool:
    """繰り返しの暴走。圧縮率は Whisper と同じ上限で、本文があるのに語時刻が1つも付かない場合も含む。"""
    from live_recorder_windows.speech_quality import _MAX_COMPRESSION_RATIO, _char_loop

    data = text.encode("utf-8")
    if not data:
        return False
    return len(data) / len(zlib.compress(data)) > _MAX_COMPRESSION_RATIO or _char_loop(text) or not words


def quiet_split(audio, rate: int = 16000) -> int:
    """区間の中ほど（30〜70%）で最も静かな0.1秒の中央の位置（サンプル）。"""
    frame = rate // 10
    low, high = int(len(audio) * 0.3), int(len(audio) * 0.7)
    starts = range(low, max(low + 1, high - frame), frame // 2)
    best = min(starts, key=lambda i: float((audio[i:i + frame] ** 2).sum()))
    return best + frame // 2


def recognize_with_retry(recognize, audio, start: float, depth: int = RETRY_DEPTH) -> list[dict]:
    """暴走した区間は静かな所で二つに分けて認識し直す（製品の温度の切り替えに当たる救済）。"""
    text, words = recognize(audio)
    end = start + len(audio) / 16000
    if depth and len(audio) >= 2 * 16000 and is_runaway(text, words):
        cut = quiet_split(audio)
        return (recognize_with_retry(recognize, audio[:cut], start, depth - 1)
                + recognize_with_retry(recognize, audio[cut:], start + cut / 16000, depth - 1))
    return [{"start": start, "end": end, "text": text, "words": words, "retried": depth < RETRY_DEPTH}]


def _load_cohere():
    import torch
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    path = str(asr_bench.model_dir("cohere-2"))
    processor = AutoProcessor.from_pretrained(path, local_files_only=True)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(
        path, dtype=torch.bfloat16, device_map="cuda:0", local_files_only=True, use_kernels=False)

    def recognize(audio) -> tuple[str, list[tuple[str, float, float]]]:
        inputs = processor.apply_transcription_request(audio, language="ja", transcript_mode="verbatim")
        index = inputs.get("audio_chunk_index")
        inputs = inputs.to(model.device, dtype=model.dtype)
        with torch.inference_mode():
            output = model.generate(**inputs, do_sample=False, num_beams=1, max_new_tokens=448,
                                    return_alignment_logits=True)
        texts = processor.decode(output.sequences, skip_special_tokens=True)
        timed = processor.align_word_timestamps(
            texts, output.alignment_logits, inputs["attention_mask"], language="ja", audio_chunk_index=index)
        text = processor.decode(output.sequences, skip_special_tokens=True, audio_chunk_index=index)[0]
        return text.strip(), [(w["text"], *w["timestamp"]) for w in timed[0]["chunks"]]

    return recognize


def _load_qwen():
    import torch
    from qwen_asr import Qwen3ASRModel

    options = {"dtype": torch.bfloat16, "device_map": "cuda:0", "local_files_only": True}
    model = Qwen3ASRModel.from_pretrained(
        str(asr_bench.model_dir("qwen3-asr")), max_new_tokens=512,
        forced_aligner=str(asr_bench.BENCH / "models" / "qwen3-aligner"), forced_aligner_kwargs=options, **options)
    generation = model.model.generation_config
    generation.do_sample, generation.num_beams = False, 1

    def recognize(audio) -> tuple[str, list[tuple[str, float, float]]]:
        result = model.transcribe(audio=(audio, 16000), language="Japanese", return_time_stamps=True)[0]
        items = result.time_stamps.items if result.time_stamps else []
        return result.text.strip(), [(i.text, i.start_time, i.end_time) for i in items]

    return recognize


def realign(
    out: Path, source_name: str = "qwen3-asr", name: str = REALIGNED, model_key: str = "cohere-2", *,
    kit_dir: Path | None = None,
) -> dict:
    """認識し直さず、別の方式（既定は Qwen）の区間本文へ Cohere の整列で語時刻を付ける。"""
    import torch
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    kit_root = kit_dir or asr_bench.KIT
    os.environ["HF_HUB_OFFLINE"] = "1"
    kit = json.loads((kit_root / "windows.json").read_text(encoding="utf-8"))
    source = json.loads((out / f"{source_name}.words.json").read_text(encoding="utf-8"))
    if asr_bench.product_speech_busy():
        raise SystemExit("製品の音声字幕が実行中です。終わってから実行してください")
    vram = asr_bench.VramPeak()
    started = time.perf_counter()
    path = str(asr_bench.model_dir(model_key))
    processor = AutoProcessor.from_pretrained(path, local_files_only=True)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(
        path, dtype=torch.bfloat16, device_map="cuda:0", local_files_only=True, use_kernels=False)
    load_seconds = time.perf_counter() - started
    spent, failed, audio_seconds = 0.0, 0, 0.0
    for clip_id, clip in _kit_clips(kit):
        audio = asr_bench.read_wave(kit_root / clip["audio"])
        audio_seconds += len(audio) / 16000
        for row in source["clips"][clip_id]:
            row["words"] = []
            if not _letters(row["text"]):
                continue
            begin = time.perf_counter()
            inputs = processor.apply_transcription_request(
                audio[round(row["start"] * 16000):round(row["end"] * 16000)], language="ja")
            index = inputs.get("audio_chunk_index")
            inputs = inputs.to(model.device, dtype=model.dtype)
            with torch.inference_mode():
                encoded = model.model.encoder(
                    inputs["input_features"], attention_mask=inputs["attention_mask"], output_hidden_states=True)
                logits = model.get_alignment_logits(encoded, inputs["input_features"], inputs["attention_mask"])
            timed = processor.align_word_timestamps(
                [row["text"]], logits, inputs["attention_mask"], language="ja", audio_chunk_index=index)
            row["words"] = [(w["text"], *w["timestamp"]) for w in timed[0]["chunks"]]
            spent += time.perf_counter() - begin
            failed += not row["words"]
    meta = {"name": name, "process_seconds": round(spent, 1), "unaligned_chunks": failed,
            "load_seconds": round(load_seconds, 1), "audio_seconds": round(audio_seconds, 1),
            "peak_vram_mib": vram.close()}
    asr_bench.write_json(out / f"{name}.words.json", {"meta": meta, "clips": source["clips"]})
    return meta


def run_model(name: str, out: Path) -> dict:
    # モデルの仮想環境には製品の依存がないので、評価窓の定義は直接読む
    kit = json.loads((asr_bench.KIT / "windows.json").read_text(encoding="utf-8"))
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HOME"] = str(asr_bench.BENCH / "models" / "hf-home")
    chunks = json.loads((out / "vad.json").read_text(encoding="utf-8"))["chunks"]
    if asr_bench.product_speech_busy():
        raise SystemExit("製品の音声字幕が実行中です。終わってから実行してください")
    vram = asr_bench.VramPeak()
    started = time.perf_counter()
    recognize = {"cohere-2": _load_cohere, "qwen3-asr": _load_qwen}[name]()
    load_seconds = time.perf_counter() - started
    clips, spent, audio_seconds = {}, 0.0, 0.0
    for clip_id, clip in _kit_clips(kit):
        audio = asr_bench.read_wave(asr_bench.KIT / clip["audio"])
        audio_seconds += len(audio) / 16000
        rows = []
        for start, end in chunks[clip_id]:
            begin = time.perf_counter()
            rows.extend(recognize_with_retry(recognize, audio[round(start * 16000):round(end * 16000)], start))
            spent += time.perf_counter() - begin
        clips[clip_id] = rows
        print(f"{clip_id}: {len(rows)} 区間", file=sys.stderr, flush=True)
    rows = [row for clip_rows in clips.values() for row in clip_rows]
    meta = {"name": name, "load_seconds": round(load_seconds, 1), "process_seconds": round(spent, 1),
            "retried_pieces": sum(row["retried"] for row in rows),
            "still_runaway": sum(is_runaway(row["text"], row["words"]) for row in rows),
            "audio_seconds": round(audio_seconds, 1), "peak_vram_mib": vram.close()}
    asr_bench.write_json(out / f"{name}.words.json", {"meta": meta, "clips": clips})
    return meta


# --- build ----------------------------------------------------------------------

def _letters(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return "".join(c for c in folded if unicodedata.category(c)[0] in "LN")


def word_positions(text: str, words: list) -> tuple[list[tuple[int, float, float]], int]:
    """語を本文の位置へ順に対応づける。(本文の開始位置, 開始秒, 終了秒) と、対応できなかった語の数。

    整列モデルの語は句読点を含まないため、区切りと本文の復元には認識した本文の方を使う。
    """
    # 本文の1文字が正規化で複数文字になっても、元の位置へ戻せるようにする
    folded = [(index, c) for index, char in enumerate(text) for c in _letters(char)]
    haystack = "".join(c for _index, c in folded)
    positions, cursor, missed = [], 0, 0
    for word, start, end in words:
        needle = _letters(word)
        found = haystack.find(needle, cursor) if needle else -1
        if found < 0 or found - cursor > 20:
            missed += 1
            continue
        positions.append((folded[found][0], float(start), float(end)))
        cursor = found + len(needle)
    return positions, missed


def split_cues(
    text: str, words: list, start: float, end: float, *, gap: float = GAP_SECONDS,
) -> tuple[list[dict], int]:
    """区間の本文を、文末の句読点・無音・長さで cue に区切る。時刻は区間内の秒を媒体の秒へ直す。"""
    positions, missed = word_positions(text, words)
    if not positions:
        return ([{"start": start, "end": end, "text": text, "timed": False}] if text else []), missed
    cues: list[dict] = []
    head, first = 0, 0  # いまの cue が始まる本文の位置と語の番号
    for index in range(1, len(positions) + 1):
        if index < len(positions):
            position, next_start, _next_end = positions[index]
            piece = text[head:position].rstrip()
            silence = next_start - positions[index - 1][2]
            length = len(_letters(piece))
            if not (piece.endswith(tuple(SENTENCE_END)) or silence >= gap
                    or (length >= SOFT_CHARS and piece.endswith(tuple(CLAUSE_END)))
                    or length >= HARD_CHARS or positions[index - 1][2] - positions[first][1] >= HARD_SECONDS):
                continue
        else:
            position, piece = len(text), text[head:].rstrip()
        begin = start + positions[first][1]
        finish = start + max(p[2] for p in positions[first:index])
        begin = min(max(begin, start), end)
        finish = min(max(finish, begin + 0.1), max(end, begin + 0.1))
        if piece.strip():
            cues.append({"start": begin, "end": finish, "text": piece.strip(), "timed": True})
        head, first = position, index
    return cues, missed


def merge_short(cues: list[dict], min_seconds: float, merge_gap: float) -> list[dict]:
    """短すぎる cue を、近い方の隣へ結合する（結合後も長さの上限を超えない場合だけ）。"""
    cues = [dict(c) for c in cues]
    index = 0
    while index < len(cues):
        cue = cues[index]
        if cue["end"] - cue["start"] >= min_seconds:
            index += 1
            continue
        options = []
        for left in (index - 1, index):
            if left < 0 or left + 1 >= len(cues):
                continue
            a, b = cues[left], cues[left + 1]
            gap = b["start"] - a["end"]
            if (gap <= merge_gap and b["end"] - a["start"] <= HARD_SECONDS
                    and len(_letters(a["text"] + b["text"])) <= HARD_CHARS):
                options.append((gap, left))
        if not options:
            index += 1
            continue
        _gap, left = min(options)
        a, b = cues[left], cues[left + 1]
        cues[left:left + 2] = [{"start": a["start"], "end": max(a["end"], b["end"]), "text": a["text"] + b["text"],
                                "timed": a["timed"] and b["timed"]}]
        index = left
    return cues


def build_outputs(
    name: str, out: Path, *, gap: float = GAP_SECONDS, min_seconds: float = MIN_CUE_SECONDS,
    merge_gap: float = MERGE_GAP_SECONDS, target: Path | None = None,
) -> dict:
    from speech_eval_kit import load_kit

    from live_recorder_windows.speech_quality import SpeechCue, keep_stable
    from live_recorder_windows.subtitles import render_speech_srt

    payload = json.loads((out / f"{name}.words.json").read_text(encoding="utf-8"))
    kit = load_kit(asr_bench.KIT)
    target = target or out / name
    target.mkdir(parents=True, exist_ok=True)
    totals = {"cues": 0, "words": 0, "unplaced_words": 0, "untimed_chunks": 0, "empty_chunks": 0}
    filtered: dict[str, int] = {}
    for clip_id, clip in _kit_clips(kit):
        pieces: list[dict] = []
        for row in payload["clips"][clip_id]:
            cues, missed = split_cues(row["text"], row["words"], row["start"], row["end"], gap=gap)
            pieces.extend(merge_short(cues, min_seconds, merge_gap))
            totals["words"] += len(row["words"])
            totals["unplaced_words"] += missed
            totals["untimed_chunks"] += any(not c["timed"] for c in cues)
            totals["empty_chunks"] += not cues
        kept, counts = keep_stable([SpeechCue(c["start"], c["end"], c["text"]) for c in pieces])
        for reason, count in counts.items():
            filtered[reason] = filtered.get(reason, 0) + count
        sources = {(c["start"], c["end"]): "word_alignment" if c["timed"] else "segment" for c in pieces}
        rows = [{"start_ms": round(c.start * 1000), "end_ms": round(c.end * 1000), "text": c.text,
                 "timing_source": sources[(c.start, c.end)]} for c in kept]
        totals["cues"] += len(rows)
        duration_ms = clip["end_ms"] - clip["start_ms"]
        (target / f"{clip_id}_speech.srt").write_bytes(render_speech_srt(rows, duration_ms))
        asr_bench.write_json(target / f"{clip_id}_cues.json", {"cues": rows})
    summary = {**totals, "filtered": filtered}
    asr_bench.write_json(target / "build.json", summary)
    return summary


# --- score ----------------------------------------------------------------------

def reading_scores(
    kit: dict, labels: dict, methods: list, names: list[str], split: str, reader, *, replicates: int = 2000,
) -> dict:
    """本文を読み（カタカナ）へ直してから、抽出評価と同じ採点（窓端の許容を含む）をする。"""
    import copy

    from speech_eval_score import compare_ratios, reference_text, text_values

    windows = [
        w for w in kit["windows"]
        if w["split"] == split and labels.get(w["id"], {}).get("speaker")
        and all(m.covers(w["recording"], w["start_ms"], w["end_ms"]) for m in methods)
    ]
    spoken = {w["id"]: {**labels[w["id"]], "text": reader(labels[w["id"]].get("text") or "")}
              for w in windows if reference_text(labels[w["id"]]) is not None}
    read_methods = []
    for method in methods:
        clone = copy.copy(method)
        clone.cues = {name: [{**c, "text": reader(c["text"])} for c in cues] for name, cues in method.cues.items()}
        read_methods.append(clone)
    tables = [{
        w["id"]: {f"reading_{k}": v for k, v in text_values(w, spoken[w["id"]], m).items()}
        for w in windows if w["id"] in spoken
    } for m in read_methods]
    return compare_ratios(windows, tables, names, replicates=replicates, seed=1)


def score(names: list[str], out: Path) -> dict:
    from speech_eval_kit import load_kit
    from speech_eval_score import load_labels, load_method, run_score

    labels_path = asr_bench.KIT / "labels.json"
    kit, labels = load_kit(asr_bench.KIT), load_labels(labels_path)
    reader = asr_bench.kana_reader()
    base = load_method(BASELINE_DIR, kit)
    report: dict = {}
    for name in names:
        candidate = load_method(out / name, kit)
        report[name] = {}
        for split in ("dev", "final"):
            result = run_score(asr_bench.KIT, labels_path, BASELINE_DIR, out / name, split=split)
            result.pop("regression_existing_labels", None)
            result.pop("speaker", None)
            result["reading"] = reading_scores(kit, labels, [base, candidate], ["A", "B"], split, reader)
            report[name][split] = result
    asr_bench.write_json(out / "score.json", report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("vad")
    commands.add_parser("run").add_argument("model", choices=MODELS)
    commands.add_parser("realign")
    commands.add_parser("build").add_argument("model", choices=(*MODELS, REALIGNED))
    commands.add_parser("score").add_argument("models", nargs="+", choices=(*MODELS, REALIGNED))
    for sub in commands.choices.values():
        sub.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args(argv)
    if args.command == "vad":
        print(json.dumps(run_vad(args.out), ensure_ascii=False))
    elif args.command == "run":
        print(json.dumps(run_model(args.model, args.out), ensure_ascii=False))
    elif args.command == "realign":
        print(json.dumps(realign(args.out), ensure_ascii=False))
    elif args.command == "build":
        print(json.dumps(build_outputs(args.model, args.out), ensure_ascii=False))
    else:
        score(args.models, args.out)
        print(f"{args.out / 'score.json'} を書きました")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
