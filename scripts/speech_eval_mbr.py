"""評価窓ごとに、正解を見ずに3方式の本文から1つを選ぶ（MBR）開発用の試算（製品は変えない）。

保存済みの出力だけを読み、モデルも GPU も使わない（製品の `.venv`）。出力は Git 除外の
`local-artifacts/speech-eval/postcheck/mbr.json`（本文は含まない集計値）。

以下の規則は採点の前に固定し、結果を見た後に変えない。

候補
    現行 large-v3（`align-a`）、Cohere（`pipeline/cohere-2`）、Qwen を Cohere の整列で時刻合わせした出力。
    この順を優先順にする。候補の本文は、採点と同じ `window_text`（窓に掛かる cue 全部と、先頭・末尾で
    落とせる文字数）。落とせる文字数は cue の時刻だけで決まり、正解を使わない。
正規化
    採点と同じ `normalize`。読みは cue ごとに `asr_bench.kana_reader` で直してから同じ正規化をする。
距離
    2候補の編集距離。どちらの先頭・末尾も、その候補の落とせる文字数までは数えずに落とせる。
空の候補
    「発話なし」の候補として他と同じに扱う（距離は相手の長さから落とせる分を除いた値）。
同点
    優先順が先の候補（現行 → Cohere → Qwen）。本文が現行と同じ候補は現行が選ばれる。
方式
    M0  常に現行。
    M1  文字の距離の和（重みは均等）が最小の候補。
    M2  読みの距離の和が最小の候補。
    M3  文字の距離の和と読みの距離の和を足した値（重みは均等）が最小の候補。
    M4  慎重版。M2 の和が現行より max(2文字, 現行の読みの本文の1割) 以上小さい場合だけ切り替える。
        読みを使うのは、表記の違いで候補間の距離が膨らまないようにするため。
比較
    ROVER は `asr_bench_ensemble.py` の多数決の出力、上限は評価窓ごとに正解を見て誤りが最少の候補
    （指標ごとに選ぶ）。上限との差の回収率 R = (現行 − 方式) / (現行 − 上限)。切り替え率は現行以外を選んだ
    窓の割合、切り替えの的中率は切り替えた窓のうち誤り文字数が減った割合。改善・悪化の文字数は重みなし。
"""

from __future__ import annotations

import copy
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]

import asr_bench  # noqa: E402
import asr_bench_ensemble as ensemble  # noqa: E402
import asr_bench_pipeline as pipeline  # noqa: E402
from speech_eval_kit import load_kit, normalize  # noqa: E402
from speech_eval_score import (  # noqa: E402
    compare_ratios,
    edit_counts,
    load_labels,
    load_method,
    reference_text,
    weighted_ratio,
    window_text,
)

OUT = asr_bench.KIT / "postcheck"
CANDIDATES = (pipeline.BASELINE_DIR, *ensemble.OTHERS)
METHODS = ("M0", "M1", "M2", "M3", "M4")
MARGIN_CHARS = 2
MARGIN_SHARE = 0.1
Hypothesis = tuple[str, int, int]  # (正規化した本文, 先頭で落とせる文字数, 末尾で落とせる文字数)


def distance(a: Hypothesis, b: Hypothesis) -> int:
    """両方の先頭・末尾を、それぞれの落とせる文字数まで数えずに落とせる編集距離。"""
    (x, x_lead, x_tail), (y, y_lead, y_tail) = a, b
    previous = [max(0, j - y_lead) for j in range(len(y) + 1)]
    ends: list[int] = []
    for i in range(len(x) + 1):
        if i:
            current = [max(0, i - x_lead)]
            for j, char in enumerate(y, 1):
                current.append(min(previous[j - 1] + (x[i - 1] != char), current[-1] + 1, previous[j] + 1))
            previous = current
        if i >= len(x) - x_tail:
            ends.append(previous[-1])  # x の残りを落として終える
    ends.extend(previous[max(0, len(y) - y_tail):])  # y の残りを落として終える
    return min(ends)


def totals(candidates: list[Hypothesis]) -> list[int]:
    return [sum(distance(a, b) for b in candidates) for a in candidates]


def select(chars: list[Hypothesis], readings: list[Hypothesis]) -> dict[str, int]:
    """方式名→選んだ候補の番号。候補0が現行。"""
    char_totals, read_totals = totals(chars), totals(readings)
    mixed = [c + r for c, r in zip(char_totals, read_totals)]

    def best(scores: list[int]) -> int:
        return min(range(len(scores)), key=lambda i: (scores[i], i))

    conservative = best(read_totals)
    margin = max(MARGIN_CHARS, math.ceil(len(readings[0][0]) * MARGIN_SHARE))
    if read_totals[0] - read_totals[conservative] < margin:
        conservative = 0
    return {"M0": 0, "M1": best(char_totals), "M2": best(read_totals), "M3": best(mixed), "M4": conservative}


def read_method(method, reader):
    clone = copy.copy(method)
    clone.cues = {name: [{**c, "text": reader(c["text"])} for c in cues] for name, cues in method.cues.items()}
    return clone


def gap_share(base: float, value: float, oracle: float) -> float | None:
    return (base - value) / (base - oracle) if base != oracle else None


def evaluate(kit: dict, labels: dict, split: str, reader) -> dict:
    plain = [load_method(folder, kit) for folder in CANDIDATES]
    vote = load_method(ensemble.OUT / "vote", kit)
    spoken = [read_method(m, reader) for m in plain]
    spoken_vote = read_method(vote, reader)
    windows = [
        w for w in kit["windows"]
        if w["split"] == split and labels.get(w["id"], {}).get("speaker")
        and reference_text(labels[w["id"]]) is not None
        and all(m.covers(w["recording"], w["start_ms"], w["end_ms"]) for m in (*plain, vote))
    ]
    # 指標の接頭辞 → 方式名 → 窓id → (置換, 挿入, 削除, 参照の長さ)
    errors: dict = {prefix: {name: {} for name in (*METHODS, "rover", "oracle")} for prefix in ("", "reading_")}
    chosen: dict[str, dict[str, int]] = {name: {} for name in METHODS}
    for window in windows:
        label = labels[window["id"]]
        references = {"": reference_text(label), "reading_": normalize(reader(label.get("text") or ""))}
        if label.get("speaker") == "N":
            references["reading_"] = ""
        texts = {"": [window_text(window, m) for m in plain], "reading_": [window_text(window, m) for m in spoken]}
        picks = select(texts[""], texts["reading_"])
        for name, index in picks.items():
            chosen[name][window["id"]] = index
        for prefix, method in (("", vote), ("reading_", spoken_vote)):
            reference = references[prefix]

            def count(item, reference=reference):
                return (*edit_counts(reference, *item), len(reference))

            rows = [count(item) for item in texts[prefix]]
            for name, index in picks.items():
                errors[prefix][name][window["id"]] = rows[index]
            errors[prefix]["rover"][window["id"]] = count(window_text(window, method))
            errors[prefix]["oracle"][window["id"]] = min(rows, key=lambda r: sum(r[:3]))
    return summarize(windows, errors, chosen)


def summarize(windows: list[dict], errors: dict, chosen: dict) -> dict:
    result: dict = {"windows": len(windows)}
    for name in (*METHODS, "rover", "oracle"):
        entry: dict = {}
        for prefix in ("", "reading_"):
            table, base = errors[prefix][name], errors[prefix]["M0"]

            def rate(rows, positions, table=table):
                return weighted_ratio([(w["weight"], sum(table[w["id"]][i] for i in positions), table[w["id"]][3])
                                       for w in rows])

            values = {
                f"{prefix}cer": rate(windows, (0, 1, 2)), f"{prefix}substitution_rate": rate(windows, (0,)),
                f"{prefix}insertion_rate": rate(windows, (1,)), f"{prefix}deletion_rate": rate(windows, (2,)),
            }
            entry.update({k: round(v, 4) for k, v in values.items()})
            delta = [sum(table[w["id"]][:3]) - sum(base[w["id"]][:3]) for w in windows]
            entry[f"{prefix}chars_improved"] = -sum(d for d in delta if d < 0)
            entry[f"{prefix}chars_worsened"] = sum(d for d in delta if d > 0)
            entry[f"{prefix}chars_net_improved"] = -sum(delta)
            oracle_rate = weighted_ratio([
                (w["weight"], sum(errors[prefix]["oracle"][w["id"]][:3]), errors[prefix]["oracle"][w["id"]][3])
                for w in windows])
            base_rate = weighted_ratio([(w["weight"], sum(base[w["id"]][:3]), base[w["id"]][3]) for w in windows])
            share = gap_share(base_rate, values[f"{prefix}cer"], oracle_rate)
            entry[f"{prefix}oracle_gap_recovered"] = None if share is None else round(share, 3)
            if name != "M0":
                key = f"{prefix}cer"
                tables = [{w["id"]: {key: (sum(t[w["id"]][:3]), t[w["id"]][3])} for w in windows}
                          for t in (base, table)]
                compared = compare_ratios(windows, tables, ["M0", name], replicates=2000, seed=1)[key]
                entry[f"{prefix}cer_ci95"] = compared["ci95"]
                entry[f"{prefix}cer_verdict"] = compared["verdict"]
            if name in chosen and name != "M0":
                switched = [w["id"] for w in windows if chosen[name][w["id"]] != 0]
                helped = sum(sum(table[i][:3]) < sum(base[i][:3]) for i in switched)
                hurt = sum(sum(table[i][:3]) > sum(base[i][:3]) for i in switched)
                entry["switched_windows"] = len(switched)
                entry["switch_rate"] = round(len(switched) / len(windows), 3)
                entry[f"{prefix}switch_precision"] = round(helped / len(switched), 3) if switched else None
                entry[f"{prefix}switch_worse_share"] = round(hurt / len(switched), 3) if switched else None
        if name in chosen:
            entry["chosen"] = [sum(v == i for v in chosen[name].values()) for i in range(len(CANDIDATES))]
        result[name] = entry
    return result


def main() -> int:
    kit = load_kit(asr_bench.KIT)
    labels = load_labels(asr_bench.KIT / "labels.json")
    reader = asr_bench.kana_reader()
    report = {split: evaluate(kit, labels, split, reader) for split in ("dev", "final")}
    asr_bench.write_json(OUT / "mbr.json", report)
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
