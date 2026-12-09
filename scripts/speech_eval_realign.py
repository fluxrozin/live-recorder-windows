"""large-v3 の本文を変えず、Cohere の整列機能で時刻だけを付け直した場合を比べる開発用の試作。

`prepare`（製品の `.venv`）→ `align`（`local-artifacts/asr-bench/.venv-tf`、GPU）→ `build` → `score`
（製品の `.venv`）の順に実行する。出力は本文を含むため Git 除外の `local-artifacts/speech-eval/realign/`。
モデルは取得済みのものだけを使う。以下の規則は整列の実行前に固定し、結果を見た後に変えない。

本文    現行の完成字幕（`align-a` の音声SRT）の本文をそのまま使う。
区間    第2段と同じ VAD 区間（`pipeline/vad.json`、最長30秒）。本文は語単位で区間へ分け、分け先は本文固定の
        整列（`align-b`。本文は現行と同じ）の語の中点が最も近い区間にする。この時刻は分け先だけに使う。
整列    `asr_bench_pipeline.realign`（Qwen の本文へ時刻を付けたのと同じ処理）。
E1      現行の cue の区切りと本文のまま、開始はその cue の文字に付いた時刻の最小、終了は最大にする。語の中の
        文字の時刻は等分する。時刻の付いた文字がない cue は現行の時刻のまま。終了は開始の 0.1 秒後以上。
E2      整列した語へ第2段の区切り規則と結合を当てる。本文を変えないため、本文フィルタは当てず、当てた場合に
        落ちる文字数だけを数える。
比較    現行、B1・B2（large-v3 の語＋第2段の区切り。`speech_eval_offline.py timing` の出力）、Cohere の試作、
        E1、E2。時刻の差の表は全方式で対応が付いた発話の値、判定は2方式ずつの抽出評価と同じ95%区間。
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]

import asr_bench  # noqa: E402
import asr_bench_pipeline as pipeline  # noqa: E402

OUT = asr_bench.KIT / "realign"
SOURCE = "large-v3"
ALIGNED = "large-v3+cohere-align"
RETIMED = "e1-current-cues"
RULED = "e2-prototype-rules"
MIN_SECONDS = 0.1
PAIRS = (("A", "E1"), ("A", "E2"), ("B2", "E1"), ("B2", "E2"), ("B1", "E2"), ("D", "E1"), ("D", "E2"), ("E1", "E2"))


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def folded_length(text: str) -> int:
    """`pipeline.word_positions` と同じ数え方（1文字ずつ正規化した文字数）。"""
    return sum(len(pipeline._letters(char)) for char in text)


def chunk_texts(cue_words: list[list[tuple[str, float, float]]], chunks: list[list[float]]) -> list[dict]:
    """cue ごとの語 (語, 開始秒, 終了秒) を区間へ分ける。owners は本文の各文字がどの cue か。"""
    from speech_eval_offline import nearest_chunk

    rows = [{"start": a, "end": b, "text": "", "words": [], "owners": []} for a, b in chunks]
    for number, words in enumerate(cue_words):
        for word, start, end in words:
            row = rows[nearest_chunk((start + end) / 2, chunks)]
            row["text"] += word
            row["owners"] += [number] * folded_length(word)
    for row in rows:
        row["text"] = row["text"].strip()
    return rows


def letter_times(text: str, words: list) -> tuple[list[tuple[float, float] | None], int]:
    """本文の文字（正規化後）ごとの時刻と、本文に対応できなかった語の数。探し方は `word_positions` と同じ。"""
    haystack = "".join(pipeline._letters(char) for char in text)
    times: list[tuple[float, float] | None] = [None] * len(haystack)
    cursor = missed = 0
    for word, start, end in words:
        needle = pipeline._letters(word)
        found = haystack.find(needle, cursor) if needle else -1
        if found < 0 or found - cursor > 20:
            missed += 1
            continue
        step = (float(end) - float(start)) / len(needle)
        for offset in range(len(needle)):
            times[found + offset] = (float(start) + step * offset, float(start) + step * (offset + 1))
        cursor = found + len(needle)
    return times, missed


def retime(cues: list[dict], rows: list[dict]) -> tuple[list[dict], dict]:
    """cue の本文と区切りは変えず、開始・終了だけを整列した文字の時刻にする（時刻は区間内の秒）。

    cue 先頭または末尾の文字に時刻が付かない場合は、一部文字だけで区間を不当に切り詰めないよう
    安全側で現行 cue の時刻をそのまま維持する。
    """
    slots: dict[int, list[tuple[float, float] | None]] = collections.defaultdict(list)
    for row in rows:
        times, _missed = letter_times(row["text"], row["words"])
        low, high = row["start"], row["end"]
        for owner, time in zip(row["owners"], times):
            if time is None:
                slots[owner].append(None)
            else:
                slots[owner].append(tuple(min(max(low + t, low), high) for t in time))
    result, counts = [], {"cues": len(cues), "kept_current_time": 0, "floored_end": 0}
    for number, cue in enumerate(cues):
        cue_slots = slots.get(number)
        if not cue_slots or cue_slots[0] is None or cue_slots[-1] is None:
            counts["kept_current_time"] += 1
            result.append({**cue, "timing_source": "segment"})
            continue
        found = [item for item in cue_slots if item is not None]
        start = round(min(a for a, _z in found) * 1000)
        end = round(max(z for _a, z in found) * 1000)
        if end < start + round(MIN_SECONDS * 1000):
            end = start + round(MIN_SECONDS * 1000)
            counts["floored_end"] += 1
        result.append({"start_ms": start, "end_ms": end, "text": cue["text"], "timing_source": "word_alignment"})
    return result, counts


def verify_identical_cue_texts(kit: dict, baseline_dir: Path, method_dir: Path) -> list[str]:
    """確定出力 SRT の cue 本文列が現行（baseline）と順序含め完全一致しない切り出しID一覧を返す。"""
    from live_recorder_windows.subtitles import parse_srt

    mismatched: list[str] = []
    for clip_id, _clip in pipeline._kit_clips(kit):
        base_srt = baseline_dir / f"{clip_id}_speech.srt"
        cand_srt = method_dir / f"{clip_id}_speech.srt"
        if not base_srt.is_file() or not cand_srt.is_file():
            mismatched.append(clip_id)
            continue
        if [c["text"] for c in parse_srt(cand_srt)] != [c["text"] for c in parse_srt(base_srt)]:
            mismatched.append(clip_id)
    return mismatched


def alignment_summary(rows: list[dict]) -> dict:
    """整列の語と本文の文字のうち、時刻が付かない・長さ0のもの。"""
    totals = {"words": 0, "zero_length_words": 0, "unplaced_words": 0, "letters": 0, "untimed_letters": 0,
              "zero_length_letters": 0}
    for row in rows:
        times, missed = letter_times(row["text"], row["words"])
        totals["words"] += len(row["words"])
        totals["zero_length_words"] += sum(float(end) <= float(start) for _w, start, end in row["words"])
        totals["unplaced_words"] += missed
        totals["letters"] += len(times)
        totals["untimed_letters"] += sum(t is None for t in times)
        totals["zero_length_letters"] += sum(t is not None and t[1] <= t[0] for t in times)
    return totals


# --- prepare --------------------------------------------------------------------

def _current_cues(clip_id: str, baseline_dir: Path | None = None) -> list[dict]:
    from live_recorder_windows.subtitles import parse_srt

    root = baseline_dir or pipeline.BASELINE_DIR
    return parse_srt(root / f"{clip_id}_speech.srt")


def prepare(
    out: Path,
    kit_dir: Path | None = None,
    *,
    vad_path: Path | None = None,
    baseline_dir: Path | None = None,
    align_dir: Path | None = None,
) -> dict:
    from speech_eval_kit import load_kit
    from speech_eval_split import cue_words

    kit_root = kit_dir or asr_bench.KIT
    kit = load_kit(kit_root)
    base_dir = baseline_dir or (kit_root / "align-a")
    # `run --align fixed-text` は製品の出力と整列の記録を同じフォルダへ書くため、align-b が無ければ align-a を読む。
    fixed = align_dir or (kit_root / "align-b" if (kit_root / "align-b").is_dir() else base_dir)
    vad_file = vad_path or (out / "vad.json" if (out / "vad.json").is_file() else pipeline.OUT / "vad.json")
    chunks = _read(vad_file)["chunks"]
    clips, count = {}, 0
    for clip_id, _clip in pipeline._kit_clips(kit):
        details = {(c["start_ms"], c["end_ms"], c["text"]): c
                   for c in _read(base_dir / f"{clip_id}_cues.json")["cues"]}
        dump = _read(fixed / f"{clip_id}_align.json")
        words = []
        for cue in _current_cues(clip_id, base_dir):
            found = cue_words(details[(cue["start_ms"], cue["end_ms"], cue["text"])], dump)
            if "".join(w for w, _a, _z in found).strip() != cue["text"]:
                raise SystemExit(f"{clip_id}: 本文固定の整列に同じ本文がありません（{cue['start_ms']}ms）")
            words.append([(w, a / 1000, z / 1000) for w, a, z in found])
        count += len(words)
        clips[clip_id] = chunk_texts(words, chunks[clip_id])
    asr_bench.write_json(out / f"{SOURCE}.words.json", {"meta": {"name": SOURCE}, "clips": clips})
    rows = [row for items in clips.values() for row in items]
    return {"clips": len(clips), "cues": count, "chunks_with_text": sum(bool(r["text"]) for r in rows),
            "letters": sum(len(r["owners"]) for r in rows)}


# --- build ----------------------------------------------------------------------

def build(out: Path) -> dict:
    from speech_eval_kit import load_kit, normalize

    from live_recorder_windows.speech_quality import SpeechCue, keep_stable
    from live_recorder_windows.subtitles import render_speech_srt

    kit = load_kit(asr_bench.KIT)
    payload = _read(out / f"{ALIGNED}.words.json")
    totals: dict = {RETIMED: collections.Counter(), RULED: collections.Counter()}
    identical = {RETIMED: 0, RULED: 0}
    clips = list(pipeline._kit_clips(kit))
    for clip_id, clip in clips:
        current = _current_cues(clip_id)
        rows = payload["clips"][clip_id]
        retimed, counts = retime(current, rows)
        totals[RETIMED].update(counts)
        ruled: list[dict] = []
        for row in rows:
            cues, _missed = pipeline.split_cues(row["text"], row["words"], row["start"], row["end"])
            ruled.extend(pipeline.merge_short(cues, pipeline.MIN_CUE_SECONDS, pipeline.MERGE_GAP_SECONDS))
        kept, _counts = keep_stable([SpeechCue(c["start"], c["end"], c["text"]) for c in ruled])
        totals[RULED].update({
            "cues": len(ruled), "untimed_cues": sum(not c["timed"] for c in ruled),
            "chars_filter_would_remove": (sum(len(normalize(c["text"])) for c in ruled)
                                          - sum(len(normalize(c.text)) for c in kept)),
        })
        outputs = {
            RETIMED: retimed,
            RULED: [{"start_ms": round(c["start"] * 1000), "end_ms": round(c["end"] * 1000), "text": c["text"],
                     "timing_source": "word_alignment" if c["timed"] else "segment"} for c in ruled],
        }
        from live_recorder_windows.subtitles import parse_srt

        expected = collections.Counter("".join(normalize(c["text"]) for c in current))
        for name, cues in outputs.items():
            target = out / name
            target.mkdir(parents=True, exist_ok=True)
            data = render_speech_srt(cues, clip["end_ms"] - clip["start_ms"])
            srt_path = target / f"{clip_id}_speech.srt"
            srt_path.write_bytes(data)
            asr_bench.write_json(target / f"{clip_id}_cues.json", {"cues": cues})
            # 確定SRTを読み戻して検証：E1はcue本文列が順序含め完全一致、E2は正規化文字の過不足なし
            rendered = parse_srt(srt_path)
            if name == RETIMED:
                identical[name] += [c["text"] for c in rendered] == [c["text"] for c in current]
            else:
                identical[name] += collections.Counter("".join(normalize(c["text"]) for c in rendered)) == expected
    report = {
        "alignment": alignment_summary([row for items in payload["clips"].values() for row in items]),
        "clips": len(clips), "clips_with_identical_text": identical,
        "build": {name: dict(value) for name, value in totals.items()},
    }
    asr_bench.write_json(out / "build.json", report)
    return report


# --- score ----------------------------------------------------------------------

def score(out: Path) -> dict:
    from speech_eval_kit import load_kit
    from speech_eval_score import automatic_metrics, compare_boundaries, load_labels, load_method, run_score

    labels_path = asr_bench.KIT / "labels.json"
    kit, labels = load_kit(asr_bench.KIT), load_labels(labels_path)
    reader = asr_bench.kana_reader()
    timing = asr_bench.KIT / "postcheck" / "timing"
    folders = {
        "A": pipeline.BASELINE_DIR, "B1": timing / "large-v3-a", "B2": timing / "large-v3-b",
        "D": pipeline.OUT / "cohere-2", "E1": out / RETIMED, "E2": out / RULED,
    }
    disqualified: dict[str, list[str]] = {}
    e1_mismatched = verify_identical_cue_texts(kit, pipeline.BASELINE_DIR, folders["E1"])
    if e1_mismatched:
        disqualified["E1"] = e1_mismatched
        folders.pop("E1")
    loaded = {name: load_method(folder, kit) for name, folder in folders.items()}
    report: dict = {"run": _read(out / f"{ALIGNED}.words.json")["meta"], "disqualified": disqualified}
    for split in ("dev", "final"):
        recordings = [n for n, r in kit["recordings"].items() if r["split"] == split]
        windows = [w for w in kit["windows"]
                   if w["split"] == split and labels.get(w["id"], {}).get("speaker")
                   and all(m.covers(w["recording"], w["start_ms"], w["end_ms"]) for m in loaded.values())]
        entry: dict = {"boundary": compare_boundaries(
            windows, labels, list(loaded.values()), list(loaded), replicates=1, seed=1), "pairs": {}}
        entry["automatic"] = {}
        for name, method in loaded.items():
            values = automatic_metrics(kit, method, recordings, list(loaded.values()))
            entry["automatic"][name] = {k: values[k] for k in ("cues", "short_cues_lt_1_5s", "overlapping_cues")}
        for a, b in PAIRS:
            if a not in loaded or b not in loaded:
                continue
            scored = run_score(asr_bench.KIT, labels_path, folders[a], folders[b], split=split)
            reading = pipeline.reading_scores(kit, labels, [loaded[a], loaded[b]], ["A", "B"], split, reader)
            entry["pairs"][f"{a}->{b}"] = {
                "boundary": scored["boundary"], "cer": scored["text"]["cer"], "reading_cer": reading["reading_cer"]}
        report[split] = entry
    asr_bench.write_json(out / "score.json", report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("prepare", "align", "build", "score"))
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args(argv)
    if args.command == "align":
        report = pipeline.realign(args.out, SOURCE, ALIGNED)
    else:
        report = {"prepare": prepare, "build": build, "score": score}[args.command](args.out)
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
