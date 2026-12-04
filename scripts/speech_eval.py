"""音声字幕の認識条件を比べる開発ツール（製品経路外）。

同じ音声に対する認識条件（例：温度の固定 [0.0] と現行の [0.0, 0.2, 0.4, 0.6]）を、
同じ素材・同じ指標で比べるために使う。統合案 U09（docs 外の reports/ を参照）。

サブコマンド:
  run      16kHz モノラル WAV を製品と同じ推論子（live_recorder_windows.speech_worker）で認識し、
           音声SRTと処理内訳（JSON）を書き出す。実音声・GPU推論の許可が要る（AGENTS.md §5）。
           モデルは取得済みのローカルディレクトリを指定し、取得は行わない。
  compare  音声SRT（2本以上）を正解SRTと比べ、窓CER・cue数・境界誤差・正解に無い発話（幻覚候補）を
           出す。ファイルを読むだけで、推論・外部通信は行わない。

指標の注意:
  - 窓CER：正解cueの開始時刻で30秒ごとに区切り、窓ごとの編集距離の合計を正解文字数で割る近似。
    長尺でも計算量を抑えるためで、窓境界をまたぐ発話の扱いで厳密なCERとはわずかにずれる。
  - 境界誤差：時間が重なる正解cueと対応づけ、開始・終了の差（ミリ秒）の中央値と95パーセンタイル。
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import unicodedata
import wave
from pathlib import Path

from live_recorder_windows.subtitles import parse_srt, render_speech_srt

WINDOW_MS = 30_000
_DROP = {"P", "Z", "C", "S"}  # 句読点・空白・制御・記号は文字誤りに数えない


def normalize(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in folded if unicodedata.category(ch)[0] not in _DROP)


def edit_distance(left: str, right: str) -> int:
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for index, char in enumerate(left, 1):
        current = [index]
        for column, other in enumerate(right, 1):
            current.append(min(current[-1] + 1, previous[column] + 1, previous[column - 1] + (char != other)))
        previous = current
    return previous[-1]


def _windows(cues: list[dict]) -> dict[int, str]:
    grouped: dict[int, list[str]] = {}
    for cue in sorted(cues, key=lambda c: (c["start_ms"], c["end_ms"])):
        grouped.setdefault(int(cue["start_ms"]) // WINDOW_MS, []).append(normalize(cue["text"]))
    return {key: "".join(parts) for key, parts in grouped.items()}


def window_cer(reference: list[dict], hypothesis: list[dict]) -> dict:
    ref, hyp = _windows(reference), _windows(hypothesis)
    errors = sum(edit_distance(ref.get(key, ""), hyp.get(key, "")) for key in set(ref) | set(hyp))
    chars = sum(len(text) for text in ref.values())
    return {"errors": errors, "reference_chars": chars, "cer": round(errors / chars, 4) if chars else None}


def _overlap(a: dict, b: dict) -> int:
    return min(a["end_ms"], b["end_ms"]) - max(a["start_ms"], b["start_ms"])


def _percentile(values: list[int], q: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def boundary_and_extras(reference: list[dict], hypothesis: list[dict]) -> dict:
    start_err: list[int] = []
    end_err: list[int] = []
    extras = 0
    for cue in hypothesis:
        best = max(reference, key=lambda ref: _overlap(ref, cue), default=None)
        if best is None or _overlap(best, cue) <= 0:
            extras += 1
            continue
        start_err.append(abs(cue["start_ms"] - best["start_ms"]))
        end_err.append(abs(cue["end_ms"] - best["end_ms"]))
    missed = sum(1 for ref in reference if all(_overlap(ref, cue) <= 0 for cue in hypothesis))
    return {
        "start_median_ms": int(statistics.median(start_err)) if start_err else None,
        "start_p95_ms": _percentile(start_err, 0.95),
        "end_median_ms": int(statistics.median(end_err)) if end_err else None,
        "end_p95_ms": _percentile(end_err, 0.95),
        "extra_cues": extras, "missed_reference_cues": missed,
    }


def compare(reference_path: Path, candidates: list[Path]) -> dict:
    reference = parse_srt(reference_path)
    result = {"reference": str(reference_path), "reference_cues": len(reference), "candidates": []}
    for path in candidates:
        hypothesis = parse_srt(path)
        result["candidates"].append({
            "path": str(path), "cues": len(hypothesis),
            **window_cer(reference, hypothesis), **boundary_and_extras(reference, hypothesis),
        })
    return result


def run(wav: Path, model_dir: Path, out_dir: Path, *, label: str, params: dict, language: str,
        device: str, compute_type: str) -> dict:
    with wave.open(str(wav), "rb") as handle:
        if handle.getframerate() != 16_000 or handle.getnchannels() != 1 or handle.getsampwidth() != 2:
            raise SystemExit("16kHz・モノラル・16bit の WAV を指定してください")
        duration_ms = round(handle.getnframes() * 1000 / 16_000)
    completed = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-m", "live_recorder_windows.speech_worker",
         str(wav), str(model_dir), language, device, compute_type, json.dumps(params)],
        capture_output=True, check=False,
    )
    if completed.returncode != 0:
        raise SystemExit(completed.stderr.decode("utf-8", errors="replace").strip() or f"exit {completed.returncode}")
    payload = json.loads(completed.stdout.decode("utf-8"))
    out_dir.mkdir(parents=True, exist_ok=True)
    srt = out_dir / f"{label}_speech.srt"
    if srt.exists():
        raise SystemExit(f"既存のファイルを上書きしません: {srt}")
    srt.write_bytes(render_speech_srt(payload["cues"], duration_ms))
    summary = {
        "label": label, "params": params, "srt": str(srt), "cues": len(payload["cues"]),
        "raw_cue_count": payload.get("raw_cue_count"), "filter_counts": payload.get("filter_counts"),
        "word_timestamps": payload.get("word_timestamps"), "timings_ms": payload.get("timings_ms"),
        "audio_ms": payload.get("audio_ms"),
    }
    (out_dir / f"{label}_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def _base_params(config: Path) -> dict:
    import tomllib

    speech = tomllib.loads(config.read_text(encoding="utf-8"))["subtitles"]["speech"]
    # 製品と同じ組み立て（subtitles.SubtitlePipeline の推論条件）に揃える。
    return {
        "beam_size": speech.get("advanced", {}).get("beam_size", 5), "temperature": speech.get("temperature", 0.0),
        "condition_on_previous_text": speech.get("condition_on_previous_text", False),
        "vad_filter": speech.get("vad_filter", True), "vad_parameters": speech.get("vad") or None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="推論子で認識し、SRTと内訳を書き出す（実音声・GPUの許可が要る）")
    p_run.add_argument("wav", type=Path)
    p_run.add_argument("model_dir", type=Path)
    p_run.add_argument("out_dir", type=Path)
    p_run.add_argument("--label", required=True)
    p_run.add_argument("--config", type=Path, default=Path("config.toml"), help="既定の認識条件を読むTOML")
    p_run.add_argument("--temperature", help="例: 0.0 または 0.0,0.2,0.4,0.6（TOMLの値を上書き）")
    p_run.add_argument("--language", default="ja")
    p_run.add_argument("--device", default="cuda", choices=("cuda", "cpu"))
    p_run.add_argument("--compute-type", default="float16")
    p_cmp = sub.add_parser("compare", help="正解SRTと候補SRTを比べる（読取のみ）")
    p_cmp.add_argument("reference", type=Path)
    p_cmp.add_argument("candidates", type=Path, nargs="+")
    args = parser.parse_args(argv)
    if args.command == "compare":
        print(json.dumps(compare(args.reference, args.candidates), ensure_ascii=False, indent=2))
        return 0
    params = _base_params(args.config)
    if args.temperature:
        values = [float(item) for item in args.temperature.split(",") if item.strip()]
        params["temperature"] = values[0] if len(values) == 1 else values
    summary = run(args.wav, args.model_dir, args.out_dir, label=args.label, params=params,
                  language=args.language, device=args.device, compute_type=args.compute_type)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
