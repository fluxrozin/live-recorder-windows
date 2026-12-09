"""音声字幕の認識条件を比べる開発ツール（製品経路外）。

同じ音声に対する認識条件（例：温度の固定 [0.0] と現行の [0.0, 0.2, 0.4, 0.6]）を、
同じ素材・同じ指標で比べるために使う。統合案 U09（docs 外の reports/ を参照）。

抽出評価（全文に正解を付けず、時刻で固定した評価窓だけに人手ラベルを付ける）は
docs/extended-ass-design.md#speech-sample-eval を参照。

サブコマンド:
  kit       録画1本ぶんの約10分の切り出し音声と評価窓を追加し、時刻を固定する（FFmpeg・CPUのVADのみ）。
  expand    固定済みの窓とラベルを残して、評価窓を増やす。
  refresh   作り直した字幕を比較の基準へ控え直す（窓・重みは変えない。後から expand はできない）。
  labelpage 評価窓の試聴とラベル入力を行う単一のローカルHTMLを作る。
  score     方式A・Bを同じ評価窓で比べる（重み付き推定と95%区間、ラベル不要の自動指標）。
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
import base64
import hashlib
import io
import json
import statistics
import subprocess
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import speech_eval_kit  # noqa: E402
import speech_eval_score  # noqa: E402
from speech_eval_kit import normalize  # noqa: E402

from live_recorder_windows.subtitles import parse_srt, render_speech_srt  # noqa: E402

WINDOW_MS = 30_000
OUT_DIR = Path("local-artifacts/speech-eval")
LABEL_PAD_MS = 2_000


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
        device: str, compute_type: str, align: str | None = None) -> dict:
    with wave.open(str(wav), "rb") as handle:
        if handle.getframerate() != 16_000 or handle.getnchannels() != 1 or handle.getsampwidth() != 2:
            raise SystemExit("16kHz・モノラル・16bit の WAV を指定してください")
        duration_ms = round(handle.getnframes() * 1000 / 16_000)
    out_dir.mkdir(parents=True, exist_ok=True)
    if align is None:
        worker = ["-m", "live_recorder_windows.speech_worker"]
    else:
        # 整列の区切りと語も書き出す開発用の推論子（製品の推論子の main をそのまま呼ぶ）。
        script = Path(__file__).resolve().with_name("speech_eval_align.py")
        worker = [str(script), align, str((out_dir / f"{label}_align.json").resolve())]
    completed = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", *worker,
         str(wav), str(model_dir), language, device, compute_type, json.dumps(params)],
        capture_output=True, check=False,
    )
    if completed.returncode != 0:
        raise SystemExit(completed.stderr.decode("utf-8", errors="replace").strip() or f"exit {completed.returncode}")
    payload = json.loads(completed.stdout.decode("utf-8"))
    srt = out_dir / f"{label}_speech.srt"
    if srt.exists():
        raise SystemExit(f"既存のファイルを上書きしません: {srt}")
    srt.write_bytes(render_speech_srt(payload["cues"], duration_ms))
    # score の「語時刻と対応できた率」に使う。切り出しIDを label にすれば出力フォルダをそのまま比較できる。
    (out_dir / f"{label}_cues.json").write_text(
        json.dumps({"cues": payload["cues"]}, ensure_ascii=False), encoding="utf-8")
    summary = {
        "label": label, "align": align, "params": params, "srt": str(srt), "cues": len(payload["cues"]),
        "raw_cue_count": payload.get("raw_cue_count"), "filter_counts": payload.get("filter_counts"),
        "word_timestamps": payload.get("word_timestamps"), "timings_ms": payload.get("timings_ms"),
        "audio_ms": payload.get("audio_ms"), "retry": payload.get("retry"),
    }
    (out_dir / f"{label}_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def build_label_page(kit_dir: Path, out: Path) -> dict:
    """評価窓の音声（前後2秒を含む）を埋め込んだ単一HTMLを作る。サーバーも外部通信も使わない。"""
    kit = speech_eval_kit.load_kit(kit_dir)
    if not kit["windows"]:
        raise SystemExit(f"評価窓がありません。先に kit を実行してください: {kit_dir}")
    method = speech_eval_score.load_method(kit_dir / "baseline", kit)
    clips = {c["id"]: c for r in kit["recordings"].values() for c in r["clips"]}
    windows = []
    for window in kit["windows"]:
        clip = clips[window["clip"]]
        start = max(clip["start_ms"], window["start_ms"] - LABEL_PAD_MS)
        end = min(clip["end_ms"], window["end_ms"] + LABEL_PAD_MS)
        frames = speech_eval_kit.read_frames(
            kit_dir / clip["audio"], start - clip["start_ms"], end - clip["start_ms"])
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(speech_eval_kit.RATE)
            handle.writeframes(frames)
        cues = sorted(method.window_cues(window), key=lambda c: (c["start_ms"], c["end_ms"]))
        # 層・重み・話者推定はラベル付けの先入観になるのでページへ入れない。
        windows.append({
            "id": window["id"], "recording": window["recording"],
            "start_ms": window["start_ms"], "end_ms": window["end_ms"], "audio_start_ms": start,
            "boundary": window["boundary"], "prefill_text": "\n".join(c["text"] for c in cues),
            "audio": base64.b64encode(buffer.getvalue()).decode("ascii"),
        })
    # 後から足した窓も同じ録画の中に並べる（「次へ」が別の録画へ飛ばないように）。番号は固定順のまま。
    order = {name: index for index, name in enumerate(kit["recordings"])}
    windows.sort(key=lambda w: order[w["recording"]])
    first = next(iter(kit["recordings"].values()))
    # ファイル名はどの録画かを見分けるために出す（ページはGit除外の評価フォルダに置く）。
    recordings = [{
        "key": name, "label": r["label"], "file": r.get("source_name", ""), "duration_ms": r["duration_ms"],
        "final": r["split"] == "final",
    } for name, r in kit["recordings"].items()]
    data = {"kit_id": hashlib.sha256(f"{first['segment_id']}:{first['seed']}".encode()).hexdigest()[:12],
            "recordings": recordings, "windows": windows}
    template = Path(__file__).resolve().with_name("speech_eval_labelpage.html").read_text(encoding="utf-8")
    page = template.replace("__DATA__", json.dumps(data, ensure_ascii=False).replace("<", "\\u003c"))
    out.write_text(page, encoding="utf-8")
    return {"out": str(out), "windows": len(windows), "boundary": sum(w["boundary"] for w in windows),
            "megabytes": round(out.stat().st_size / 1_048_576, 1)}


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
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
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
    p_run.add_argument("--align", choices=("fixed-text",),
                       help="整列の区切りと語も書き出す（speech_eval_align.py。省略時は製品の推論子）")
    p_cmp = sub.add_parser("compare", help="正解SRTと候補SRTを比べる（読取のみ）")
    p_cmp.add_argument("reference", type=Path)
    p_cmp.add_argument("candidates", type=Path, nargs="+")
    p_kit = sub.add_parser("kit", help="録画1本ぶんの切り出し音声と評価窓を追加する")
    p_kit.add_argument("name", help="録画の短い名前（例 long）。出力ファイル名に使う")
    p_kit.add_argument("segment_id", help="DBの区間ID（前方一致可）")
    p_kit.add_argument("--quota", type=int, required=True, help="この録画の評価窓数")
    p_kit.add_argument("--split", choices=("dev", "final"), default="dev", help="final は閾値調整に使わない")
    p_kit.add_argument("--boundary", type=int, help="境界クリックを付ける窓数（既定は約4分の1）")
    p_kit.add_argument("--out", type=Path, default=OUT_DIR)
    p_kit.add_argument("--db", type=Path, help="既定は現在ユーザーのDB（読み取り専用で開く）")
    p_kit.add_argument("--log-dir", type=Path)
    p_kit.add_argument("--ffmpeg-bin", default="")
    p_kit.add_argument("--judge-sheet", type=Path, help="試聴判定済みの引用CSV（回帰確認用）")
    p_kit.add_argument("--seed", type=int, default=20261207)
    p_kit.add_argument("--label", help="ページに出す録画の呼び名（既定はキット内の順に 録画A, 録画B, …）")
    p_expand = sub.add_parser("expand", help="固定済みの窓を残して、録画の評価窓を増やす")
    p_expand.add_argument("name")
    p_expand.add_argument("--quota", type=int, required=True, help="増やした後のこの録画の窓数")
    p_expand.add_argument("--boundary", type=int, help="足す窓のうち境界クリックを付ける数（既定は固定済みと同じ割合）")
    p_expand.add_argument("--kit", type=Path, default=OUT_DIR)
    p_refresh = sub.add_parser("refresh", help="作り直した字幕を比較の基準へ控え直す（窓は変えない）")
    p_refresh.add_argument("name")
    p_refresh.add_argument("--kit", type=Path, default=OUT_DIR)
    p_page = sub.add_parser("labelpage", help="ラベル入力用の単一HTMLを作る")
    p_page.add_argument("--kit", type=Path, default=OUT_DIR)
    p_page.add_argument("--out", type=Path, help="既定は <kit>/labelpage.html（作り直すと置き換える）")
    p_score = sub.add_parser("score", help="方式A（とB）を評価窓で採点する")
    p_score.add_argument("--kit", type=Path, default=OUT_DIR)
    p_score.add_argument("--labels", type=Path, help="省略時はラベル不要の指標と回帰確認だけ")
    p_score.add_argument("--a", type=Path, help="方式Aの出力フォルダ（既定は <kit>/baseline）")
    p_score.add_argument("--b", type=Path, help="方式Bの出力フォルダ")
    p_score.add_argument("--split", choices=("dev", "final", "all"), default="dev")
    p_score.add_argument("--replicates", type=int, default=2000)
    p_score.add_argument("--out", type=Path, help="結果JSONの保存先（本文は含まない）")
    p_score.add_argument("--gate", action="store_true",
                         help="2方式比較で主要指標に悪化判定があれば終了コード1で落とす最小回帰ゲート")
    args = parser.parse_args(argv)
    if args.command == "kit":
        data_root = speech_eval_kit.default_data_root()
        report = speech_eval_kit.run_kit(
            args.out, args.name, args.segment_id, quota=args.quota, split=args.split, boundary=args.boundary,
            db=args.db or data_root / "data" / "live-recorder.sqlite3",
            log_dir=args.log_dir or data_root / "state" / "logs",
            ffmpeg_bin=args.ffmpeg_bin, judge_sheet=args.judge_sheet, seed=args.seed, label=args.label,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "expand":
        report = speech_eval_kit.expand_kit(args.kit, args.name, quota=args.quota, boundary=args.boundary)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "refresh":
        data_root = speech_eval_kit.default_data_root()
        report = speech_eval_kit.refresh_baseline(
            args.kit, args.name, db=data_root / "data" / "live-recorder.sqlite3", log_dir=data_root / "state" / "logs")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "labelpage":
        report = build_label_page(args.kit, args.out or args.kit / "labelpage.html")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "score":
        try:
            result = speech_eval_score.run_score(
                args.kit, args.labels, args.a or args.kit / "baseline", args.b,
                split=args.split, replicates=args.replicates)
        except ValueError as exc:
            parser.error(str(exc))
        exit_code = 0
        if args.gate:
            gate = speech_eval_score.regression_gate(result)
            result["regression_gate"] = gate
            if not gate["passed"]:
                exit_code = 1
        text = json.dumps(result, ensure_ascii=False, indent=2)
        if args.out:
            args.out.write_text(text, encoding="utf-8")
        print(text)
        return exit_code
    if args.command == "compare":
        print(json.dumps(compare(args.reference, args.candidates), ensure_ascii=False, indent=2))
        return 0
    params = _base_params(args.config)
    if args.temperature:
        values = [float(item) for item in args.temperature.split(",") if item.strip()]
        params["temperature"] = values[0] if len(values) == 1 else values
    summary = run(args.wav, args.model_dir, args.out_dir, label=args.label, params=params,
                  language=args.language, device=args.device, compute_type=args.compute_type, align=args.align)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
