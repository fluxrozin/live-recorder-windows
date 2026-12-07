"""話者の切り替わりで cue を分ける案を比べる開発ツール（製品経路外・CPUのみ）。

  split     方式の出力（強制整列）を、pyannote-seg-3 の話者の切り替わりで分けて別フォルダへ書く。
  speakers  方式A・Bの cue で、製品の話者帰属（未認識発話の再認識は除く）をやり直して比べる。

分割の規則：
  - 切り替わりは10秒窓の中央5秒だけを使う（話者番号は窓の中でだけ一貫する）。単独話者が MIN_TURN_MS 以上
    続く所どうしで話者が替わる点とし、間の無音・重なりは中央で切る。重なりだけでは切らない。
  - cue の中の語の境目で、切り替わりに最も近く SNAP_MS 以内のものを切る。本文は足しも削りもしない。
  - 両側が MIN_PIECE_MS 以上かつ MIN_PIECE_CHARS 文字以上にならない切り方はしない。
  - 語の連結が本文と一致しない cue は分けない。
出力は本文を含むため、Git除外の評価フォルダだけに置く。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import speech_eval_kit as kit_tool  # noqa: E402
import speech_eval_score as score  # noqa: E402

from live_recorder_windows import extended_ass_worker as worker  # noqa: E402
from live_recorder_windows.subtitles import render_speech_srt  # noqa: E402

KIT = Path("local-artifacts/speech-eval")
MIN_TURN_MS = 500
SNAP_MS = 700
MIN_PIECE_MS = 500
MIN_PIECE_CHARS = 2
# powerset の単独話者クラス（0は無声、4〜6は2人の重なり）。
_SINGLE = {1: 0, 2: 1, 3: 2}


def window_changes(classes, frame_ms: float, min_turn_ms: int) -> list[float]:
    """1窓のフレーム別クラスから、単独話者が替わる時刻（窓の先頭からのms）を返す。"""
    runs: list[list] = []  # [話者, 開始フレーム, 終了フレーム]
    for index, value in enumerate(classes):
        speaker = _SINGLE.get(int(value))
        if speaker is None:
            continue
        if runs and runs[-1][0] == speaker and runs[-1][2] == index:
            runs[-1][2] = index + 1
        else:
            runs.append([speaker, index, index + 1])
    turns = [run for run in runs if (run[2] - run[1]) * frame_ms >= min_turn_ms]
    return [(a[2] + b[1]) / 2 * frame_ms for a, b in zip(turns, turns[1:]) if a[0] != b[0]]


def speaker_changes(wav: Path, model_file: Path, min_turn_ms: int) -> list[int]:
    import onnxruntime as ort

    session = worker._cpu_session(ort, model_file)
    name = session.get_inputs()[0].name
    duration = worker.wav_duration_ms(wav)
    found: list[int] = []
    position = 0
    while position < duration:
        samples = worker.read_wav_slice_float32(wav, position, position + 10_000)
        samples = np.pad(samples, (0, max(0, worker.PYANNOTE_WINDOW_SAMPLES - samples.size)))
        logits = session.run(None, {name: samples[None, None, :]})[0][0]
        low = 0 if position == 0 else 2_500
        high = 10_000 if position + 10_000 >= duration else 7_500
        found += [
            round(position + at) for at in window_changes(logits.argmax(axis=-1), 10_000 / len(logits), min_turn_ms)
            if low <= at < high
        ]
        if position + 10_000 >= duration:
            break
        position += 5_000
    return sorted(found)


def split_cue(cue: dict, words: list[tuple[str, int, int]], changes: list[int]) -> list[dict]:
    """cue を語の境目で分ける。words は (表記, 開始ms, 終了ms)。分けないときは [cue]。"""
    text = cue["text"]
    squeeze = re.compile(r"\s+")
    if len(words) < 2 or squeeze.sub("", "".join(w for w, _, _ in words)) != squeeze.sub("", text):
        return [cue]
    # i番目の語の前で切る位置の時刻
    borders = {i: (words[i - 1][2] + words[i][1]) // 2 for i in range(1, len(words))}
    chosen: list[int] = []
    for change in changes:
        if not cue["start_ms"] < change < cue["end_ms"]:
            continue
        index = min(borders, key=lambda i: abs(borders[i] - change))
        if abs(borders[index] - change) > SNAP_MS or index in chosen:
            continue
        cuts = sorted([*chosen, index])
        if all(_long_enough(piece) for piece in _pieces(cue, words, cuts)):
            chosen = cuts
    return _pieces(cue, words, chosen) if chosen else [cue]


def _pieces(cue: dict, words: list, cuts: list[int]) -> list[dict]:
    pieces = []
    edges = [0, *cuts, len(words)]
    for first, last in zip(edges, edges[1:]):
        start = cue["start_ms"] if first == 0 else max(cue["start_ms"], words[first][1])
        end = cue["end_ms"] if last == len(words) else min(cue["end_ms"], words[last - 1][2])
        pieces.append({**cue, "start_ms": start, "end_ms": end,
                       "text": "".join(w for w, _, _ in words[first:last]).strip()})
    return pieces


def _long_enough(piece: dict) -> bool:
    return piece["end_ms"] - piece["start_ms"] >= MIN_PIECE_MS and len(piece["text"]) >= MIN_PIECE_CHARS


def cue_words(cue: dict, dump: dict) -> list[tuple[str, int, int]]:
    """cue の元の区切り（本文が同じで開始が最も近いもの）の語。"""
    raw = cue.get("raw_start_ms", cue["start_ms"])
    same = [
        (abs(segment["start"] * 1000 - raw), words) for segment, words in zip(dump["segments"], dump["words"])
        if segment["text"].strip() == cue["text"]
    ]
    if not same:
        return []
    distance, words = min(same, key=lambda item: item[0])
    return [(w, round(a * 1000), round(z * 1000)) for w, a, z in words] if distance < 1_000 else []


def _clips(split: str) -> list[tuple[str, dict, list[dict]]]:
    kit = kit_tool.load_kit(KIT)
    return [(n, r, r["clips"]) for n, r in kit["recordings"].items() if split == "all" or r["split"] == split]


def run_split(source: Path, out: Path, split: str, model_file: Path, min_turn_ms: int) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    counts = {"cues": 0, "split_cues": 0, "pieces": 0, "changes": 0}
    for _name, _recording, clips in _clips(split):
        for clip in clips:
            key = clip["id"]
            cues = json.loads((source / f"{key}_cues.json").read_text(encoding="utf-8"))["cues"]
            dump = json.loads((source / f"{key}_align.json").read_text(encoding="utf-8"))
            wav = KIT / clip["audio"]
            changes = speaker_changes(wav, model_file, min_turn_ms)
            result = []
            for cue in cues:
                pieces = split_cue(cue, cue_words(cue, dump), changes)
                counts["split_cues"] += len(pieces) > 1
                result.extend(pieces)
            counts["cues"] += len(cues)
            counts["pieces"] += len(result)
            counts["changes"] += len(changes)
            result.sort(key=lambda c: (c["start_ms"], c["end_ms"]))
            (out / f"{key}_speech.srt").write_bytes(render_speech_srt(result, worker.wav_duration_ms(wav)))
            (out / f"{key}_cues.json").write_text(json.dumps({"cues": result}, ensure_ascii=False), encoding="utf-8")
            (out / f"{key}_align.json").write_text(json.dumps(dump, ensure_ascii=False), encoding="utf-8")
    return counts


# --- 話者帰属 ------------------------------------------------------------------

def _sample_wavs(name: str, recording: dict, directory: Path) -> list[dict]:
    """現行の拡張ASSが使った参照サンプルの範囲を、録画（読み取りだけ）から一時WAVへ切り出す。"""
    header = (KIT / "baseline" / f"{name}_extended.ass").read_text(encoding="utf-8-sig")
    line = next(x for x in header.splitlines() if x.startswith("; reference_samples="))
    db = kit_tool.default_data_root() / "data" / "live-recorder.sqlite3"
    connection = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        media = connection.execute("select path from segments where id = ?", (recording["segment_id"],)).fetchone()[0]
    finally:
        connection.close()
    samples = []
    for number, (start, end) in enumerate(re.findall(r"\((\d+)-(\d+)ms\)", line)):
        wav = directory / f"{name}_{number}.wav"
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{int(start) / 1000}", "-i", media,
             "-t", f"{(int(end) - int(start)) / 1000}", "-vn", "-ac", "1", "-ar", "16000", str(wav)], check=True)
        samples.append({"key": 1_000_000 + number, "wav": str(wav)})
    return samples


def attribute(folder: Path, name: str, clips: list[dict], samples: list[dict], directory: Path,
              models: tuple[Path, Path]) -> list[dict]:
    """録画の切り出しをつないで製品の話者帰属を実行し、発話を媒体時刻で返す。"""
    joined = directory / f"{name}.wav"
    cues, spans, offset = [], [], 0
    with wave.open(str(joined), "wb") as out:
        out.setparams((1, 2, 16_000, 0, "NONE", "NONE"))
        for clip in clips:
            with wave.open(str(KIT / clip["audio"]), "rb") as handle:
                frames = handle.getnframes()
                out.writeframes(handle.readframes(frames))
            dump = json.loads((folder / f"{clip['id']}_align.json").read_text(encoding="utf-8"))
            for cue in json.loads((folder / f"{clip['id']}_cues.json").read_text(encoding="utf-8"))["cues"]:
                words = [{"word": w, "start_ms": a + offset, "end_ms": z + offset} for w, a, z in cue_words(cue, dump)]
                cues.append({"index": len(cues) + 1, "start_ms": cue["start_ms"] + offset,
                             "end_ms": cue["end_ms"] + offset, "text": cue["text"], "words": words})
            length = frames * 1000 // 16_000
            spans.append((offset, offset + length, clip["start_ms"]))
            offset += length

    def words_only(_wav, _candidates, *_args, split_cues=None):
        # 再認識はしない。製品の混在cue分割には、固定した本文の語時刻を使う。
        return [{"kind": "words", "cue_id": c["index"], "words": c["words"]} for c in split_cues or []]

    result = worker.run_worker_pipeline(joined, {
        "standard_cues": cues, "sample_ids": [], "external_samples": samples, "duration_ms": offset,
        "pyannote_model_file": str(models[0]), "wespeaker_model_file": str(models[1]),
        "whisper_model_dir": "", "language": "ja", "device": "cpu", "compute_type": "int8",
    }, reasr_fn=words_only)
    events = []
    for event in result["standard_events"]:
        start, _end, media = next(s for s in spans if s[0] <= event["start_ms"] < s[1])
        events.append({"role": event["speaker_role"], "start_ms": event["start_ms"] - start + media,
                       "end_ms": event["end_ms"] - start + media})
    return events


def run_speakers(a: Path, b: Path, split: str, models: tuple[Path, Path]) -> dict:
    kit = kit_tool.load_kit(KIT)
    labels = score.load_labels(KIT / "labels.json")
    methods = [score.Method(), score.Method()]
    with tempfile.TemporaryDirectory(dir=KIT) as temporary:
        directory = Path(temporary)
        for name, recording, clips in _clips(split):
            samples = _sample_wavs(name, recording, directory)
            for method, folder in zip(methods, (a, b)):
                method.events[name] = attribute(folder, name, clips, samples, directory, models)
    names = {n for n, _r, _c in _clips(split)}
    result = {}
    for group, speakers in (("all", ("T", "O", "M", "N")), ("mixed_only", ("M",))):
        windows = [w for w in kit["windows"] if w["recording"] in names and labels[w["id"]]["speaker"] in speakers]
        tables = []
        for method in methods:
            table = {}
            for window in windows:
                label = labels[window["id"]]
                values = score.speaker_values(window, label, method) | score.presence_values(window, label, method)
                if label["speaker"] == "M":
                    # 混在窓は正解の話者が1つに決まらないので、発話時間の帰属の内訳だけを数える。
                    ms = {"T01": 0, "S0x": 0, "UNK": 0}
                    for event in method.events[window["recording"]]:
                        if score.inside_window(event, window["start_ms"], window["end_ms"]):
                            ms[kit_tool.speaker_group(event)] += event["end_ms"] - event["start_ms"]
                    total = sum(ms.values())
                    values |= {f"mixed_share_{k}": (v, total) for k, v in ms.items()}
                table[window["id"]] = values
            tables.append(table)
        result[group] = {"windows": len(windows), "metrics": score.compare_ratios(
            windows, tables, ["A", "B"], replicates=2000, seed=1)}
    return result


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("split", "speakers"))
    parser.add_argument("a", type=Path, help="split: 入力の方式フォルダ / speakers: 方式A")
    parser.add_argument("b", type=Path, help="split: 出力フォルダ / speakers: 方式B")
    parser.add_argument("--split", choices=("dev", "final"), default="dev")
    parser.add_argument("--min-turn-ms", type=int, default=MIN_TURN_MS)
    args = parser.parse_args(argv)
    root = kit_tool.default_data_root() / "data" / "models"
    models = (root / "pyannote-seg-3" / "onnx" / "model.onnx",
              root / "wespeaker-resnet34-lm" / "voxceleb_resnet34_LM.onnx")
    started = time.perf_counter()
    if args.command == "split":
        result = run_split(args.a, args.b, args.split, models[0], args.min_turn_ms)
    else:
        result = run_speakers(args.a, args.b, args.split, models)
    result["seconds"] = round(time.perf_counter() - started, 1)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
