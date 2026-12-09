"""拡張ASSの段階B評価用の開発ツール（製品経路外・ローカル処理のみ・読取専用）。

docs/extended-ass-design.md#extended-ass-eval の比較試験に使う。生成済みの拡張ASSと、
DBの確定発話（読み取り専用）か保存済みのSRTを読み、ファイル・DB・録画を変更しない。外部通信・推論は行わない。

サブコマンド:
  check     標準音声cueとコメントの非消失・二重発話カウントの不変条件を検査する。--segment はDBの確定発話と
            比べ、拡張ASSの入力世代と文字起こしの世代も照合する。--speech-srt は保存済みの記録との比較
  stats     話者帰属・不確実性フラグ・重複発話の件数と時間を集計する（TSE検討の判断材料）
  template  人手の正解付け用CSV（UTF-8 BOM）を出力する
  score     正解付け済みCSVから誤帰属率・回収率・誤追加率を対で算出する。--windows を指定すると、
            抽出評価（speech_eval.py kit）の評価窓とラベルで、層の重みを付けた推定と95%区間を出す
  compact   LLM比較用の簡潔な文字起こし形式へ変換し、文字数を比較する
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

from live_recorder_windows.extended_ass_render import escape_ass_text
from live_recorder_windows.extended_ass_view import parse_extended_ass
from live_recorder_windows.subtitles import parse_srt, read_transcript

SHORT_MS = 1_500
TRUTH_VALUES = {"T", "O", "M", "N", "?"}
TEMPLATE_FIELDS = ["event_id", "start", "end", "dur_ms", "speaker", "op", "flags", "text", "truth", "memo"]
FLAG_KEYS = (("sample_flagged", "sample"), ("speaker_uncertain", "sq"), ("speaker_short", "short"),
             ("asr_uncertain", "aq"), ("overlap", "ov"), ("ambiguous", "amb"))


def _read_ass(path: Path) -> tuple[dict, list[dict], str]:
    content = path.read_text(encoding="utf-8-sig")
    parsed = parse_extended_ass(content)
    return parsed["header"], parsed["events"], content


def _speech(events: list[dict]) -> list[dict]:
    return [e for e in events if e["kind"] == "speech"]


def _speaker_label(event: dict) -> str:
    role = event["role"]
    if role == "target_sample":
        return "T01:sample"
    if role == "target_candidate":
        return "T01:cand"
    if role == "other":
        return f"{event['speaker_id'] or 'S01'}:cand"
    return "UNK"


def _flags(event: dict) -> str:
    return ";".join(name for key, name in FLAG_KEYS if event.get(key))


def _clock(ms: int, *, decimals: int = 2) -> str:
    total_s, rem = divmod(max(0, int(ms)), 1000)
    h, rest = divmod(total_s, 3600)
    m, s = divmod(rest, 60)
    frac = f".{rem // 10 ** (3 - decimals):0{decimals}d}" if decimals else ""
    return f"{h}:{m:02}:{s:02}{frac}" if h else f"{m:02}:{s:02}{frac}"


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


# --- check -----------------------------------------------------------------

def run_check(
    ass_path: Path, speech_srt: Path | None, comment_srt: Path | None, *, segment: dict | None = None,
) -> dict:
    """segment（DBの区間の行）を渡すとその確定発話を、無ければ speech_srt を標準cueとする。"""
    header, events, _ = _read_ass(ass_path)
    speech = _speech(events)
    if segment is None:
        standard = parse_srt(speech_srt)
    else:
        standard = read_transcript(segment)
        if standard is None:
            raise ValueError("DBに確定発話がありません")
    by_cue: dict[int, list[dict]] = {}
    for event in speech:
        if event["cue_id"] is not None:
            by_cue.setdefault(event["cue_id"], []).append(event)
    missing = sorted(c["index"] for c in standard if c["index"] not in by_cue)
    unknown = sorted(cid for cid in by_cue if cid not in {c["index"] for c in standard})
    double = sorted(
        cid for cid, rows in by_cue.items()
        if len(rows) > 1 and not all(r["op"] in ("split", "partial_complement") for r in rows)
    )
    text_mismatch = []
    for cue in standard:
        rows = by_cue.get(cue["index"], [])
        expected = escape_ass_text(cue["text"]).replace("\\N", "\n").strip()
        for event in rows:
            if event["op"] == "standard" and event["body"] != expected:
                text_mismatch.append(cue["index"])
        split_rows = [r for r in rows if r["op"] == "split"]
        if split_rows:
            # 分割行は ORIG 注釈が1回だけ原文どおりにあり、分割後の本文をつなぐと原文（空白除去）になること
            origs = [n for r in rows for n in r["notes"] if n["note_kind"] == "orig"]
            joined = "".join("".join(r["body"].split()) for r in sorted(split_rows, key=lambda r: r["start_ms"]))
            if len(origs) != 1 or origs[0]["body"] != expected or joined != "".join(expected.split()):
                text_mismatch.append(cue["index"])
        comp_rows = [r for r in rows if r["op"] == "partial_complement"]
        if comp_rows:
            # 部分補完行は ORIG 注釈が1回だけ原文どおりにあり、補完後の本文が原文（空白除去）を含むこと
            origs = [n for r in rows for n in r["notes"] if n["note_kind"] == "orig"]
            body = "".join("".join(r["body"].split()) for r in sorted(comp_rows, key=lambda r: r["start_ms"]))
            if len(origs) != 1 or origs[0]["body"] != expected or "".join(expected.split()) not in body:
                text_mismatch.append(cue["index"])
    result = {
        "standard_cues": len(standard),
        "missing_standard_cues": missing,
        "unknown_cue_ids": unknown,
        "double_counted_cues": double,
        "standard_text_mismatch": sorted(set(text_mismatch)),
        "comment_events": sum(1 for e in events if e["kind"] == "comment"),
    }
    if comment_srt is not None:
        result["comment_srt_cues"] = len(parse_srt(comment_srt))
        result["comment_count_diff"] = result["comment_events"] - result["comment_srt_cues"]
    if segment is not None:
        # 世代が違えば別の文字起こしから作った拡張ASSなので、cueの対応は成り立たない。
        result["speech_generation_matches"] = header.get("speech_generation") == segment.get("transcript_generation")
    result["ok"] = not (
        missing or unknown or double or text_mismatch or result.get("comment_count_diff")
        or result.get("speech_generation_matches") is False
    )
    return result


# --- stats -----------------------------------------------------------------

def run_stats(ass_path: Path) -> dict:
    header, events, _ = _read_ass(ass_path)
    speech = _speech(events)
    total_ms = sum(e["end_ms"] - e["start_ms"] for e in speech)
    by_speaker: Counter = Counter()
    by_speaker_ms: Counter = Counter()
    for event in speech:
        label = _speaker_label(event)
        key = label.split(":")[0] if label.startswith("S") else label
        by_speaker[key] += 1
        by_speaker_ms[key] += event["end_ms"] - event["start_ms"]
    flag_count: Counter = Counter()
    flag_ms: Counter = Counter()
    for event in speech:
        for key, name in FLAG_KEYS:
            if event.get(key):
                flag_count[name] += 1
                flag_ms[name] += event["end_ms"] - event["start_ms"]
    long_speech = [e for e in speech if e["end_ms"] - e["start_ms"] >= SHORT_MS]
    comments = [e for e in events if e["kind"] == "comment"]
    return {
        "result_kind": header.get("result_kind"),
        "speech_events": len(speech),
        "speech_ms": total_ms,
        "speaker_count": dict(by_speaker),
        "speaker_share_ms": {k: _ratio(v, total_ms) for k, v in by_speaker_ms.items()},
        "speaker_count_ge_1_5s": dict(Counter(
            (lbl.split(":")[0] if lbl.startswith("S") else lbl) for lbl in map(_speaker_label, long_speech)
        )),
        "op_count": dict(Counter(e["op"] for e in speech)),
        "flag_count": dict(flag_count),
        "flag_share_ms": {k: _ratio(v, total_ms) for k, v in flag_ms.items()},
        "overlap_unknown_ms": sum(
            e["end_ms"] - e["start_ms"] for e in speech if e["overlap"] and e["role"] == "unknown"
        ),
        "comment_events": len(comments),
        "comment_received_fallback": sum(1 for e in comments if e["received_fallback"]),
    }


# --- template / score ------------------------------------------------------

def run_template(ass_path: Path, out_path: Path) -> int:
    _header, events, _ = _read_ass(ass_path)
    rows = 0
    with out_path.open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=TEMPLATE_FIELDS)
        writer.writeheader()
        for event in _speech(events):
            writer.writerow({
                "event_id": event["event_id"],
                "start": _clock(event["start_ms"]),
                "end": _clock(event["end_ms"]),
                "dur_ms": event["end_ms"] - event["start_ms"],
                "speaker": _speaker_label(event),
                "op": event["op"],
                "flags": _flags(event),
                "text": event["body"].replace("\n", " "),
                "truth": "",
                "memo": "",
            })
            rows += 1
    return rows


def _parse_clock(value: str) -> int:
    parts = [float(p) for p in value.strip().split(":")]
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + part
    return round(seconds * 1000)


def run_score(csv_path: Path) -> dict:
    with csv_path.open(encoding="utf-8-sig", newline="") as fp:
        rows = list(csv.DictReader(fp))
    invalid = [r.get("event_id") or f"row{i + 2}" for i, r in enumerate(rows)
               if (r.get("truth") or "").strip().upper() not in TRUTH_VALUES | {""}]
    if invalid:
        raise ValueError(f"truth は T/O/M/N/? のいずれかです: {', '.join(invalid[:10])}")
    events, missed = [], []
    for row in rows:
        truth = (row.get("truth") or "").strip().upper()
        if not (row.get("event_id") or "").strip():
            if truth in ("T", "O", "M"):
                missed.append(row)
            continue
        dur = int(row.get("dur_ms") or 0) or _parse_clock(row["end"]) - _parse_clock(row["start"])
        events.append({**row, "truth": truth, "dur_ms": dur})

    labelled = [e for e in events if e["truth"] and e["truth"] != "?"]
    candidates = [e for e in labelled if e["speaker"] != "T01:sample"]

    def attribution(rows: list[dict]) -> dict:
        pred_t = [e for e in rows if e["speaker"] == "T01:cand"]
        true_t = [e for e in rows if e["truth"] == "T"]
        tp = [e for e in pred_t if e["truth"] == "T"]
        return {
            "events": len(rows),
            "target_pred": len(pred_t),
            "target_true": len(true_t),
            "target_precision": _ratio(len(tp), len(pred_t)),
            "target_recall": _ratio(len(tp), len(true_t)),
            "target_misattributed": [e["event_id"] for e in pred_t if e["truth"] != "T"],
            "target_to_unknown": _ratio(sum(1 for e in true_t if e["speaker"] == "UNK"), len(true_t)),
            "target_to_other": _ratio(sum(1 for e in true_t if e["speaker"].startswith("S")), len(true_t)),
            "other_true_as_other": _ratio(
                sum(1 for e in rows if e["truth"] == "O" and e["speaker"].startswith("S")),
                sum(1 for e in rows if e["truth"] == "O"),
            ),
        }

    new_rows = [e for e in labelled if e["op"] == "new"]
    new_real = [e for e in new_rows if e["truth"] in ("T", "O", "M")]
    return {
        "labelled": len(labelled),
        "unlabelled": sum(1 for e in events if not e["truth"]),
        "undecidable": sum(1 for e in events if e["truth"] == "?"),
        "samples_not_target": [e["event_id"] for e in labelled if e["speaker"] == "T01:sample" and e["truth"] != "T"],
        "attribution_all": attribution(candidates),
        "attribution_ge_1_5s": attribution([e for e in candidates if e["dur_ms"] >= SHORT_MS]),
        "attribution_lt_1_5s": attribution([e for e in candidates if e["dur_ms"] < SHORT_MS]),
        "new_events": len(new_rows),
        "new_precision": _ratio(len(new_real), len(new_rows)),
        "new_hallucinated": [e["event_id"] for e in new_rows if e["truth"] == "N"],
        "missed_utterances": len(missed),
        "completion_recall": _ratio(len(new_real), len(new_real) + len(missed)),
        "standard_not_speech": [e["event_id"] for e in labelled if e["op"] == "standard" and e["truth"] == "N"],
    }


# --- compact ---------------------------------------------------------------

def render_compact(ass_path: Path) -> str:
    header, events, content = _read_ass(ass_path)
    rules = [line[1:].strip() for line in content.lstrip("﻿").splitlines() if line.startswith("; llm_rules:")]
    lines = [
        "# LiveRecorder compact transcript (derived from extended ASS for evaluation)",
        f"# result_kind={header.get('result_kind', 'unknown')} speech_generation={header.get('speech_generation', '')}",
        "# columns: start(media time)<TAB>who<TAB>flags<TAB>text",
        "# who: T=target(sample/candidate, machine-inferred) S01..=other speaker U=unknown C=viewer comment",
        "# flags: s=user sample u=speaker uncertain a=asr uncertain o=overlap x=ambiguous n=newly recovered r=comment received-time",
        *[f"# {rule}" for rule in rules],
    ]
    short = {"sample_flagged": "s", "speaker_uncertain": "u", "asr_uncertain": "a", "overlap": "o", "ambiguous": "x"}
    for event in events:
        if event["kind"] == "note":
            continue
        text = event["body"].replace("\n", " ").replace("\t", " ")
        if event["kind"] == "comment":
            lines.append(f"{_clock(event['start_ms'], decimals=1)}\tC\t{'r' if event['received_fallback'] else ''}\t{text}")
            continue
        label = _speaker_label(event)
        who = "T" if label.startswith("T01") else ("U" if label == "UNK" else label.split(":")[0])
        flags = "".join(code for key, code in short.items() if event.get(key))
        if event["role"] == "target_sample":
            flags = "s" + flags.replace("s", "")
        if event["op"] == "new":
            flags += "n"
        lines.append(f"{_clock(event['start_ms'], decimals=1)}\t{who}\t{flags}\t{text}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="拡張ASSの段階B評価（読取専用・ローカル）")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("check")
    p.add_argument("ass", type=Path)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--segment", help="DBの区間ID（前方一致可）。確定発話と世代を照合する")
    source.add_argument("--speech-srt", type=Path, help="保存済みの記録と比べる場合の音声SRT")
    p.add_argument("--db", type=Path, help="--segment で読むDB（既定は現在ユーザーのDB。読み取り専用で開く）")
    p.add_argument("--comment-srt", type=Path)
    p = sub.add_parser("stats")
    p.add_argument("ass", type=Path)
    p = sub.add_parser("template")
    p.add_argument("ass", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("score")
    p.add_argument("csv", type=Path, nargs="?")
    p.add_argument("--windows", type=Path, help="評価キットのフォルダ（windows.json がある）")
    p.add_argument("--labels", type=Path, help="ラベルページで保存したJSON")
    p.add_argument("--a", type=Path, help="方式Aの _extended.ass を置いたフォルダ（既定は <windows>/baseline）")
    p.add_argument("--b", type=Path, help="方式Bのフォルダ")
    p.add_argument("--split", choices=("dev", "final", "all"), default="dev")
    p = sub.add_parser("compact")
    p.add_argument("ass", type=Path)
    p.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "template":
        if args.out.exists():
            parser.error(f"既存ファイルを上書きしません: {args.out}")
        print(f"{run_template(args.ass, args.out)} 行を出力しました: {args.out}")
        return 0
    if args.command == "compact":
        if args.out.exists():
            parser.error(f"既存ファイルを上書きしません: {args.out}")
        text = render_compact(args.ass)
        args.out.write_text(text, encoding="utf-8")
        original = len(args.ass.read_text(encoding="utf-8-sig"))
        print(json.dumps({"ass_chars": original, "compact_chars": len(text),
                          "ratio": _ratio(len(text), original)}, ensure_ascii=False))
        return 0
    if args.command == "score" and (args.csv is None) == (args.windows is None):
        parser.error("score は CSV か --windows のどちらか一方を指定します")
    if args.command == "score" and args.windows is not None:
        if args.labels is None:
            parser.error("--windows には --labels が必要です")
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from speech_eval_score import run_speaker_score

        try:
            result = run_speaker_score(
                args.windows, args.labels, args.a or args.windows / "baseline", args.b, split=args.split)
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "check":
        segment = None
        if args.segment is not None:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from speech_eval_kit import default_data_root, read_segment_row

            segment = read_segment_row(args.db or default_data_root() / "data" / "live-recorder.sqlite3", args.segment)
        try:
            result = run_check(args.ass, args.speech_srt, args.comment_srt, segment=segment)
        except ValueError as exc:
            parser.error(str(exc))
    elif args.command == "stats":
        result = run_stats(args.ass)
    else:
        try:
            result = run_score(args.csv)
        except ValueError as exc:
            parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
