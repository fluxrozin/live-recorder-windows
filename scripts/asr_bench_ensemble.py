"""現行・Cohere・Qwen の完成字幕を組み合わせた場合を、保存済みの出力だけで試算する開発用の試作。

多数決は現行の字幕を土台にして、Cohere と Qwen が同じ内容で現行と食い違う文字だけを置き換える
（時刻と区切りは現行のまま）。上限は、評価窓ごとに誤りが最少の方式を正解を見て選んだ値で、
実際には届かない。モデルも GPU も使わない（製品の `.venv`）。出力は Git 除外の
`local-artifacts/asr-bench/ensemble/`。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]

import asr_bench  # noqa: E402
import asr_bench_pipeline as pipeline  # noqa: E402

OUT = asr_bench.BENCH / "ensemble"
OTHERS = (pipeline.OUT / "cohere-2", pipeline.OUT / pipeline.REALIGNED)


def align(base: str, other: str) -> tuple[list[str], list[str]]:
    """編集距離の対応づけ。(土台の各文字に当たる相手の文字。無ければ空, 各文字の前と末尾への挿入)。"""
    rows = [list(range(len(other) + 1))]
    for i, char in enumerate(base, 1):
        row = [i]
        for j, c in enumerate(other, 1):
            row.append(min(rows[-1][j - 1] + (char != c), rows[-1][j] + 1, row[j - 1] + 1))
        rows.append(row)
    matched, inserted = [""] * len(base), [""] * (len(base) + 1)
    i, j = len(base), len(other)
    while i or j:
        if i and j and rows[i][j] == rows[i - 1][j - 1] + (base[i - 1] != other[j - 1]):
            matched[i - 1] = other[j - 1]
            i, j = i - 1, j - 1
        elif i and rows[i][j] == rows[i - 1][j] + 1:
            i -= 1
        else:
            inserted[i] = other[j - 1] + inserted[i]
            j -= 1
    return matched, inserted


def vote(base: str, first: str, second: str) -> tuple[list[str], list[str]]:
    """2つの相手が一致して土台と違う所だけを相手に合わせる。戻り値の形は align と同じ。"""
    a_matched, a_inserted = align(base, first)
    b_matched, b_inserted = align(base, second)
    matched = [a if a == b else own for own, a, b in zip(base, a_matched, b_matched)]
    return matched, [a if a == b else "" for a, b in zip(a_inserted, b_inserted)]


def vote_cues(cues: list[dict], first: str, second: str) -> tuple[list[dict], int]:
    """区間の現行 cue の文字を多数決で直す。句読点と改行は残す。(cue, 変えた文字数)。"""
    places = [(index, position, letter) for index, cue in enumerate(cues)
              for position, char in enumerate(cue["text"]) for letter in pipeline._letters(char)]
    base = "".join(letter for _i, _p, letter in places)
    matched, inserted = vote(base, first, second)
    texts = [list(cue["text"]) for cue in cues]
    changed = 0
    # 後ろから直すと、前の位置がずれない
    for number in range(len(places), -1, -1):
        if number < len(places):
            index, position, letter = places[number]
            if matched[number] != letter:
                texts[index][position] = matched[number]
                changed += 1
        if inserted[number]:
            index, position = (places[number][:2] if number < len(places)
                               else (places[-1][0], places[-1][1] + 1) if places else (None, None))
            if index is not None:
                texts[index].insert(position, inserted[number])
                changed += len(inserted[number])
    result = [{**cue, "text": "".join(text)} for cue, text in zip(cues, texts)]
    return [cue for cue in result if pipeline._letters(cue["text"])], changed


def by_chunk(cues: list[dict], chunks: list[list[float]]) -> list[list[dict]]:
    """cue を、中心が最も近い VAD 区間へ振り分ける。"""
    groups: list[list[dict]] = [[] for _ in chunks]
    for cue in cues:
        middle = (cue["start_ms"] + cue["end_ms"]) / 2000
        nearest = min(range(len(chunks)), key=lambda i: max(chunks[i][0] - middle, middle - chunks[i][1], 0))
        groups[nearest].append(cue)
    return groups


def build_vote(kit: dict, target: Path) -> dict:
    from live_recorder_windows.subtitles import parse_srt, render_speech_srt

    chunks = json.loads((pipeline.OUT / "vad.json").read_text(encoding="utf-8"))["chunks"]
    target.mkdir(parents=True, exist_ok=True)
    totals = {"base_chars": 0, "changed_chars": 0, "added_cues": 0}
    for recording in kit["recordings"].values():
        for clip in recording["clips"]:
            name = f"{clip['id']}_speech.srt"
            base = by_chunk(parse_srt(pipeline.BASELINE_DIR / name), chunks[clip["id"]])
            first, second = (by_chunk(parse_srt(folder / name), chunks[clip["id"]]) for folder in OTHERS)
            rows = []
            for own, a, b in zip(base, first, second):
                a_text, b_text = (pipeline._letters("".join(c["text"] for c in group)) for group in (a, b))
                if own:
                    kept, changed = vote_cues(own, a_text, b_text)
                    rows.extend(kept)
                    totals["changed_chars"] += changed
                    totals["base_chars"] += sum(len(pipeline._letters(c["text"])) for c in own)
                elif a_text and a_text == b_text:  # 現行にない発話を2つが同じ本文で出した
                    rows.extend(a)
                    totals["added_cues"] += len(a)
            rows.sort(key=lambda c: (c["start_ms"], c["end_ms"]))
            (target / name).write_bytes(render_speech_srt(rows, clip["end_ms"] - clip["start_ms"]))
    return totals


def oracle(kit: dict, split: str, reader) -> dict:
    """評価窓ごとに3方式の誤りが最少のものを選んだ場合の CER・読みCER（現行との比較）。"""
    import copy

    from speech_eval_score import compare_ratios, load_labels, load_method, reference_text, text_values

    labels = load_labels(asr_bench.KIT / "labels.json")
    methods = [load_method(folder, kit) for folder in (pipeline.BASELINE_DIR, *OTHERS)]
    windows = [w for w in kit["windows"] if w["split"] == split and labels.get(w["id"], {}).get("speaker")
               and reference_text(labels[w["id"]]) is not None]

    def values(method, window, spoken: bool) -> tuple[float, float]:
        label = labels[window["id"]]
        if spoken:
            method = copy.copy(method)
            method.cues = {n: [{**c, "text": reader(c["text"])} for c in cues] for n, cues in method.cues.items()}
            label = {**label, "text": reader(label.get("text") or "")}
        return text_values(window, label, method)["cer"]

    result = {}
    for key, spoken in (("cer", False), ("reading_cer", True)):
        tables = [{w["id"]: values(m, w, spoken) for w in windows} for m in methods]
        current = {k: {key: v} for k, v in tables[0].items()}
        best = {w["id"]: {key: min((t[w["id"]] for t in tables), key=lambda v: v[0])} for w in windows}
        result.update(compare_ratios(windows, [current, best], ["current", "oracle"], replicates=2000, seed=1))
    return result


def main() -> int:
    from speech_eval_kit import load_kit

    kit = load_kit(asr_bench.KIT)
    counts = build_vote(kit, OUT / "vote")
    scores = pipeline.score(["vote"], OUT)["vote"]
    reader = asr_bench.kana_reader()
    report = {"vote_counts": counts}
    for split in ("dev", "final"):
        text = {**scores[split]["text"], **scores[split]["reading"]}
        report[split] = {
            "vote": {k: text[k] for k in ("cer", "reading_cer", "insertion_rate", "deletion_rate")},
            "oracle": oracle(kit, split, reader),
        }
    asr_bench.write_json(OUT / "report.json", report)
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
