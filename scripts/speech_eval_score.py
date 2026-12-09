"""抽出評価の採点（`speech_eval.py score` の実体。ファイルを読むだけで推論・通信をしない）。

方式の出力フォルダは、録画全体の時刻なら `<録画名>_speech.srt`、切り出し音声を認識した結果なら
`<切り出しID>_speech.srt`（時刻は切り出し先頭から）を置く。同じ名前の `_cues.json`（語時刻の出所）と
`_extended.ass`（話者推定）は任意。出力に本文は含めない。
"""

from __future__ import annotations

import difflib
import json
import math
import random
from pathlib import Path

from speech_eval_kit import SHORT_MS, inside_window, load_kit, normalize, overlap_ms, speaker_group

from live_recorder_windows.ass_layout import line_width_em, speech_max_lines, wrap_ass_text
from live_recorder_windows.extended_ass_view import parse_extended_ass
from live_recorder_windows.subtitles import _escape_ass, parse_srt, render_ass

SPEAKER_VALUES = {"T", "O", "M", "N", "?"}
_ASS_DEFAULTS = {
    "speech_font_size": 42, "comment_font_size": 28, "outline_width": 2, "shadow_width": 0, "font_name": "sans",
    "speech_gap_threshold_seconds": 0.4, "speech_seconds_per_character": 0.4,
    "speech_min_duration_seconds": 2.5, "speech_max_duration_seconds": 10.0,
}


# --- 方式の出力 ----------------------------------------------------------------

class Method:
    """1つの方式の出力。時刻は媒体全体の時刻へそろえる。"""

    def __init__(self) -> None:
        self.cues: dict[str, list[dict]] = {}
        self.events: dict[str, list[dict]] = {}
        self.covered: dict[str, list[tuple[int, int]]] = {}
        self.ext_covered: dict[str, list[tuple[int, int]]] = {}

    def covers(self, recording: str, start_ms: int, end_ms: int, *, extended: bool = False) -> bool:
        spans = (self.ext_covered if extended else self.covered).get(recording, [])
        return any(a <= start_ms and end_ms <= b for a, b in spans)

    def window_cues(self, window: dict) -> list[dict]:
        cues = self.cues.get(window["recording"], [])
        return [c for c in cues if inside_window(c, window["start_ms"], window["end_ms"])]

    def add_extended(self, recording: str, path: Path, offset: int, span: tuple[int, int]) -> None:
        parsed = parse_extended_ass(path.read_text(encoding="utf-8-sig"))
        self.events.setdefault(recording, []).extend(
            {**e, "start_ms": e["start_ms"] + offset, "end_ms": e["end_ms"] + offset}
            for e in parsed["events"] if e["kind"] == "speech"
        )
        self.ext_covered.setdefault(recording, []).append(span)


def _read_cues(directory: Path, key: str) -> list[dict]:
    cues = [dict(c) for c in parse_srt(directory / f"{key}_speech.srt")]
    details = directory / f"{key}_cues.json"
    if details.is_file():
        payload = json.loads(details.read_text(encoding="utf-8"))["cues"]
        by_time = {(c["start_ms"], c["end_ms"]): c for c in payload}
        for cue in cues:
            extra = by_time.get((cue["start_ms"], cue["end_ms"]))
            if extra:
                cue["timing_source"] = extra.get("timing_source")
    return cues


def load_method(directory: Path, kit: dict) -> Method:
    if not directory.is_dir():
        raise ValueError(f"方式の出力フォルダがありません: {directory}")
    method = Method()
    for name, recording in kit["recordings"].items():
        whole = (0, recording["duration_ms"])
        if (directory / f"{name}_speech.srt").is_file():
            method.cues[name] = _read_cues(directory, name)
            method.covered[name] = [whole]
        else:
            for clip in recording["clips"]:
                if not (directory / f"{clip['id']}_speech.srt").is_file():
                    continue
                method.cues.setdefault(name, []).extend(
                    {**c, "start_ms": c["start_ms"] + clip["start_ms"], "end_ms": c["end_ms"] + clip["start_ms"]}
                    for c in _read_cues(directory, clip["id"])
                )
                method.covered.setdefault(name, []).append((clip["start_ms"], clip["end_ms"]))
        if (directory / f"{name}_extended.ass").is_file():
            method.add_extended(name, directory / f"{name}_extended.ass", 0, whole)
        else:
            for clip in recording["clips"]:
                path = directory / f"{clip['id']}_extended.ass"
                if path.is_file():
                    method.add_extended(name, path, clip["start_ms"], (clip["start_ms"], clip["end_ms"]))
    return method


# --- ラベル --------------------------------------------------------------------

def load_labels(path: Path) -> dict[str, dict]:
    labels = json.loads(path.read_text(encoding="utf-8-sig"))["labels"]
    invalid = sorted(k for k, v in labels.items() if v.get("speaker") not in SPEAKER_VALUES | {None, ""})
    if invalid:
        raise ValueError(f"話者は T/O/M/N/? のいずれかです: {', '.join(invalid[:10])}")
    return labels


def reference_text(label: dict) -> str | None:
    """採点に使う正解本文。未確認・聞き取れない窓は None。発話なし（N）は空。"""
    if label.get("unintelligible"):
        return None
    if label.get("speaker") == "N":
        return ""
    return normalize(label.get("text") or "") if label.get("text_confirmed") else None


# --- 窓ごとの値 ----------------------------------------------------------------

def edit_counts(reference: str, hypothesis: str, lead: int = 0, tail: int = 0) -> tuple[int, int, int]:
    """(置換, 挿入, 削除)。仮説の先頭 lead 文字・末尾 tail 文字は、誤りに数えず落とせる。"""
    # (距離, 置換, 挿入, 削除)
    previous = [(max(0, j - lead), 0, max(0, j - lead), 0) for j in range(len(hypothesis) + 1)]
    for i, char in enumerate(reference, 1):
        current = [(i, 0, 0, i)]
        for j, other in enumerate(hypothesis, 1):
            diagonal = previous[j - 1]
            same = char == other
            options = [
                (diagonal[0] + (not same), diagonal[1] + (not same), diagonal[2], diagonal[3]),
                (current[j - 1][0] + 1, current[j - 1][1], current[j - 1][2] + 1, current[j - 1][3]),
                (previous[j][0] + 1, previous[j][1], previous[j][2], previous[j][3] + 1),
            ]
            current.append(min(options, key=lambda item: item[0]))
        previous = current
    _distance, substitutions, insertions, deletions = min(
        previous[max(0, len(hypothesis) - tail):], key=lambda item: item[0])
    return substitutions, insertions, deletions


def window_text(window: dict, method: Method) -> tuple[str, int, int]:
    """(窓に掛かる cue の本文, 先頭で落とせる文字数, 末尾で落とせる文字数)。

    窓端をまたぐ cue は一部だけが窓の発話なので、はみ出した時間の割合ぶんは数えなくてよい文字にする。
    こうしないと、cue の区切り方の違いが聞き逃しや余分な本文に化ける。
    """
    start, end = window["start_ms"], window["end_ms"]
    cues = sorted(
        (c for c in method.cues.get(window["recording"], [])
         if overlap_ms(c["start_ms"], c["end_ms"], start, end) > 0),
        key=lambda c: (c["start_ms"], c["end_ms"]))
    texts = [normalize(c["text"]) for c in cues]
    lead = tail = 0
    if cues:
        first, last = cues[0], cues[-1]
        before = max(0, start - first["start_ms"]) / (first["end_ms"] - first["start_ms"])
        after = max(0, last["end_ms"] - end) / (last["end_ms"] - last["start_ms"])
        lead = math.ceil(len(texts[0]) * before)
        tail = math.ceil(len(texts[-1]) * after)
    return "".join(texts), lead, tail


def text_values(window: dict, label: dict, method: Method) -> dict[str, tuple[float, float]]:
    """指標名→(分子, 分母)。比の分子と分母を窓の重みで足し合わせる。"""
    reference = reference_text(label)
    if reference is None:
        return {}
    hypothesis, lead, tail = window_text(window, method)
    substitutions, insertions, deletions = edit_counts(reference, hypothesis, lead, tail)
    values = {
        "cer": (substitutions + insertions + deletions, len(reference)),
        "insertion_rate": (insertions, len(reference)),
        "deletion_rate": (deletions, len(reference)),
    }
    if reference:
        values["missed_window_rate"] = (int(not hypothesis), 1)
    else:
        # 発話なしの窓は、中心が窓にある cue だけを誤追加とする（またぐ cue の端は数えない）
        values["hallucinated_window_rate"] = (int(bool(method.window_cues(window))), 1)
    return values


def speaker_values(window: dict, label: dict, method: Method) -> dict[str, tuple[float, float]]:
    """話者は発話時間（ミリ秒）で数える。混在・発話なし・不明の窓と、参照サンプル行は除く。"""
    truth = label.get("speaker")
    if truth not in ("T", "O"):
        return {}
    ms = {"T01": 0, "S0x": 0, "UNK": 0}
    for event in method.events.get(window["recording"], []):
        if event["role"] != "target_sample" and inside_window(event, window["start_ms"], window["end_ms"]):
            ms[speaker_group(event)] += event["end_ms"] - event["start_ms"]
    total = sum(ms.values())
    if not total:
        # 発話がある窓でイベントが0件（完全欠落）のとき、空辞書で分母から除外すると
        # recall が過大評価される。窓長を分母にして recall=0 を計上し、欠落率も記録する。
        window_ms = max(1, int(window["end_ms"]) - int(window["start_ms"]))
        values = {
            "speaker_misattribution": (0, 0),
            "speaker_recall": (0, window_ms),
            "unk_abstention": (0, 0),
            "target_misattribution": (0, 0),
            "speaker_missed_window_rate": (1, 1),
        }
        if truth == "T":
            values["target_recall"] = (0, window_ms)
        return values
    wrong = ms["S0x"] if truth == "T" else ms["T01"]
    right = ms["T01"] if truth == "T" else ms["S0x"]
    values = {
        "speaker_misattribution": (wrong, ms["T01"] + ms["S0x"]),
        "speaker_recall": (right, total),
        "unk_abstention": (ms["UNK"], total),
        "target_misattribution": (ms["T01"] if truth == "O" else 0, ms["T01"]),
        "speaker_missed_window_rate": (0, 1),
    }
    if truth == "T":
        values["target_recall"] = (ms["T01"], total)
    return values


def boundary_signed_errors(window: dict, label: dict, method: Method) -> list[tuple[int, int] | None]:
    """正解の発話ごとの符号付き (開始の差, 終了の差)（負=早い、正=遅い）。重なる cue が無ければ None。"""
    cues = method.cues.get(window["recording"], [])
    result: list[tuple[int, int] | None] = []
    for start, end in label.get("boundaries") or []:
        hits = [c for c in cues if overlap_ms(c["start_ms"], c["end_ms"], start, end) > min(100, (end - start) // 2)]
        result.append(
            (min(c["start_ms"] for c in hits) - start, max(c["end_ms"] for c in hits) - end) if hits else None
        )
    return result


def boundary_errors(window: dict, label: dict, method: Method) -> list[tuple[int, int] | None]:
    """正解の発話ごとの (開始の差, 終了の差) の絶対値。重なる cue が無ければ None。"""
    return [
        None if item is None else (abs(item[0]), abs(item[1]))
        for item in boundary_signed_errors(window, label, method)
    ]


def boundary_fragmentation(window: dict, label: dict, method: Method) -> list[tuple[int, float] | None]:
    """正解の発話ごとの (重なったcue数, 最長一致cueとのIoU)。過剰分割の検出漏れを防ぐ補助指標。"""
    cues = method.cues.get(window["recording"], [])
    result: list[tuple[int, float] | None] = []
    for start, end in label.get("boundaries") or []:
        hits = [c for c in cues if overlap_ms(c["start_ms"], c["end_ms"], start, end) > min(100, (end - start) // 2)]
        if not hits:
            result.append(None)
            continue
        best_iou = 0.0
        for cue in hits:
            inter = overlap_ms(cue["start_ms"], cue["end_ms"], start, end)
            union = max(cue["end_ms"], end) - min(cue["start_ms"], start)
            if union > 0:
                best_iou = max(best_iou, inter / union)
        result.append((len(hits), best_iou))
    return result


def alignment_values(window: dict, method: Method) -> dict[str, tuple[float, float]]:
    """窓の cue のうち語時刻と対応できた割合（ラベル不要。出所が分かる cue だけを数える）。"""
    sources = [c.get("timing_source") for c in method.window_cues(window)]
    known = [source for source in sources if source and source != "unknown"]
    return {"word_aligned_share": (sum(source != "segment" for source in known), len(known))}


# --- 推定 ----------------------------------------------------------------------

LOWER_IS_BETTER = {
    "cer", "insertion_rate", "deletion_rate", "hallucinated_window_rate", "missed_window_rate",
    "speaker_misattribution", "target_misattribution", "speaker_missed_window_rate",
    "start_median_ms", "start_p75_ms", "start_p95_ms", "start_max_ms",
    "end_median_ms", "end_p75_ms", "end_p95_ms", "end_max_ms",
    "start_ge_1000ms_count", "end_ge_1000ms_count", "edges_ge_1000ms_count",
    "start_ge_2000ms_count", "end_ge_2000ms_count", "edges_ge_2000ms_count",
    "reading_cer", "reading_insertion_rate", "reading_deletion_rate",
}
HIGHER_IS_BETTER = {
    "speaker_recall", "target_recall", "word_aligned_share",
    "start_within_250ms_share", "end_within_250ms_share",
    "start_within_500ms_share", "end_within_500ms_share",
}
MIN_WINDOWS = 5


def verdict(name: str, low: float | None, high: float | None, windows: int) -> str:
    """誤差の幅が0をまたがない場合だけ「改善」「悪化」と言う。"""
    if low is None or windows < MIN_WINDOWS:
        return "件数不足"
    if low <= 0 <= high:
        return "差は不明"
    if name in LOWER_IS_BETTER:
        return "改善" if high < 0 else "悪化"
    if name in HIGHER_IS_BETTER:
        return "改善" if low > 0 else "悪化"
    return "増加" if low > 0 else "減少"  # 棄権率はそれだけでは良否を決めない


def weighted_ratio(rows: list[tuple[float, float, float]]) -> float | None:
    denominator = sum(w * d for w, _n, d in rows)
    return sum(w * n for w, n, _d in rows) / denominator if denominator else None


def weighted_percentile(rows: list[tuple[float, float]], q: float) -> float | None:
    if not rows:
        return None
    ordered = sorted(rows, key=lambda r: r[1])
    target = q * sum(w for w, _ in ordered)
    running = 0.0
    for weight, value in ordered:
        running += weight
        if running >= target:
            return value
    return ordered[-1][1]


def _groups(windows: list[dict]) -> list[list[dict]]:
    """ブートストラップは層の中で再抽出する。1窓だけの層は録画ごとにまとめる。"""
    strata: dict[tuple[str, str], list[dict]] = {}
    for window in windows:
        strata.setdefault((window["recording"], window["stratum"]), []).append(window)
    singles: dict[str, list[dict]] = {}
    groups = []
    for (recording, _stratum), items in strata.items():
        if len(items) == 1:
            singles.setdefault(recording, []).extend(items)
        else:
            groups.append(items)
    return groups + list(singles.values())


def interval(windows: list[dict], statistic, *, replicates: int, seed: int) -> tuple[float | None, float | None]:
    rng = random.Random(seed)
    groups = _groups(windows)
    values = []
    for _ in range(replicates):
        sample = [rng.choice(group) for group in groups for _ in group]
        value = statistic(sample)
        if value is not None:
            values.append(value)
    if len(values) < replicates // 2:
        return None, None
    values.sort()
    return values[int(0.025 * (len(values) - 1))], values[int(round(0.975 * (len(values) - 1)))]


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 4)


def compare_ratios(
    windows: list[dict], values: list[dict[str, dict]], names: list[str], *, replicates: int, seed: int,
) -> dict:
    """values[m][窓id][指標] = (分子, 分母)。方式が2つなら同じ窓どうしの差と95%区間を出す。"""
    metrics = sorted({metric for table in values for row in table.values() for metric in row})
    result = {}
    for metric in metrics:
        # 全方式で値がある窓だけを使う（対の比較）
        used = [w for w in windows if all(metric in table.get(w["id"], {}) for table in values)]
        if not used:
            continue

        def estimate(sample, table, metric=metric):
            return weighted_ratio([(w["weight"], *table[w["id"]][metric]) for w in sample])

        entry = {"windows": len(used)}
        for name, table in zip(names, values):
            entry[name] = _round(estimate(used, table))
        if len(values) == 2:
            def difference(sample, estimate=estimate):
                a, b = estimate(sample, values[0]), estimate(sample, values[1])
                return None if a is None or b is None else b - a

            low, high = interval(used, difference, replicates=replicates, seed=seed)
            entry["diff_b_minus_a"] = _round(difference(used))
            entry["ci95"] = [_round(low), _round(high)]
            informative = sum(1 for w in used if any(t[w["id"]][metric][1] for t in values))
            entry["verdict"] = verdict(metric, low, high, informative)
        result[metric] = entry
    return result


def compare_boundaries(
    windows: list[dict], labels: dict, methods: list[Method], names: list[str], *, replicates: int, seed: int,
) -> dict:
    marked = [w for w in windows if labels[w["id"]].get("boundaries") and labels[w["id"]].get("speaker") != "N"]
    signed = [{w["id"]: boundary_signed_errors(w, labels[w["id"]], m) for w in marked} for m in methods]
    errors = [
        {wid: [None if item is None else (abs(item[0]), abs(item[1])) for item in items] for wid, items in table.items()}
        for table in signed
    ]
    if not marked:
        return {}
    matched = sum(
        1 for w in marked if any(all(t[w["id"]][i] is not None for t in errors) for i in range(len(errors[0][w["id"]])))
    )
    result: dict = {
        "windows": len(marked), "utterances": sum(len(labels[w["id"]]["boundaries"]) for w in marked),
        "unmatched": {n: sum(1 for w in marked for e in table[w["id"]] if e is None) for n, table in zip(names, errors)},
    }

    def _compare_metric(metric_name: str, tables: list[dict], estimator, *, round_output: bool = False) -> dict:
        entry: dict = {
            name: (_round(estimator(marked, table)) if round_output else estimator(marked, table))
            for name, table in zip(names, tables)
        }
        if len(methods) == 2 and entry[names[0]] is not None:
            def difference(sample, estimator=estimator):
                a, b = estimator(sample, tables[0]), estimator(sample, tables[1])
                return None if a is None or b is None else b - a

            low, high = interval(marked, difference, replicates=replicates, seed=seed)
            diff_val = difference(marked)
            entry["diff_b_minus_a"] = _round(diff_val) if round_output else diff_val
            entry["ci95"] = [_round(low), _round(high)] if round_output else [low, high]
            entry["verdict"] = verdict(metric_name, low, high, matched)
        return entry

    def _matched_rows(sample: list[dict], table: dict, position: int) -> list[tuple[float, int]]:
        rows: list[tuple[float, int]] = []
        for window in sample:
            wid = window["id"]
            for index, item in enumerate(table[wid]):
                if item is not None and all(t[wid][index] is not None for t in errors):
                    rows.append((window["weight"], item[position]))
        return rows

    for edge, position in (("start", 0), ("end", 1)):
        for suffix, q in (("median_ms", 0.5), ("p75_ms", 0.75), ("p95_ms", 0.95)):
            result[f"{edge}_{suffix}"] = _compare_metric(
                f"{edge}_{suffix}", errors,
                lambda sample, table, pos=position, q=q: weighted_percentile(_matched_rows(sample, table, pos), q),
            )
        result[f"{edge}_max_ms"] = _compare_metric(
            f"{edge}_max_ms", errors,
            lambda sample, table, pos=position: (
                max((val for _, val in rows), default=None) if (rows := _matched_rows(sample, table, pos)) else None
            ),
        )
        result[f"{edge}_signed_median_ms"] = _compare_metric(
            f"{edge}_signed_median_ms", signed,
            lambda sample, table, pos=position: weighted_percentile(_matched_rows(sample, table, pos), 0.5),
        )
        for threshold_ms in (250, 500):
            metric_name = f"{edge}_within_{threshold_ms}ms_share"
            result[metric_name] = _compare_metric(
                metric_name, errors,
                lambda sample, table, pos=position, thr=threshold_ms: (
                    (sum(w for w, v in rows if v <= thr) / total_w)
                    if (rows := _matched_rows(sample, table, pos)) and (total_w := sum(w for w, _ in rows))
                    else None
                ),
                round_output=True,
            )
        for threshold_ms in (1000, 2000):
            metric_name = f"{edge}_ge_{threshold_ms}ms_count"
            result[metric_name] = _compare_metric(
                metric_name, errors,
                lambda sample, table, pos=position, thr=threshold_ms: (
                    sum(1 for _, v in rows if v >= thr) if (rows := _matched_rows(sample, table, pos)) else None
                ),
            )

    for threshold_ms in (1000, 2000):
        metric_name = f"edges_ge_{threshold_ms}ms_count"

        def _edges_over(sample: list[dict], table: dict, thr: int = threshold_ms) -> int | None:
            s_rows = _matched_rows(sample, table, 0)
            e_rows = _matched_rows(sample, table, 1)
            if not s_rows and not e_rows:
                return None
            return sum(1 for _, v in s_rows if v >= thr) + sum(1 for _, v in e_rows if v >= thr)

        result[metric_name] = _compare_metric(metric_name, errors, _edges_over)

    # 参考：方式ごとに対応が付いた全発話（他方式との積集合を取らない全体母集団）の値
    per_method: dict[str, dict] = {}
    for name, table in zip(names, errors):
        s_all = [(w["weight"], item[0]) for w in marked for item in table[w["id"]] if item is not None]
        e_all = [(w["weight"], item[1]) for w in marked for item in table[w["id"]] if item is not None]
        per_method[name] = {
            "matched_utterances": len(s_all),
            "start_median_ms": weighted_percentile(s_all, 0.5),
            "start_p95_ms": weighted_percentile(s_all, 0.95),
            "end_median_ms": weighted_percentile(e_all, 0.5),
            "end_p95_ms": weighted_percentile(e_all, 0.95),
            "edges_ge_1000ms_count": (
                (sum(1 for _, v in s_all if v >= 1000) + sum(1 for _, v in e_all if v >= 1000)) if s_all else None
            ),
        }
    result["per_method_all_matched"] = per_method

    # 補助：1正解発話あたりの対応cue数（断片化率）と最長一致IoU（全方式で対応が付いた発話）
    frag_tables = [{w["id"]: boundary_fragmentation(w, labels[w["id"]], m) for w in marked} for m in methods]
    fragmentation: dict[str, dict] = {}
    for name, ftable in zip(names, frag_tables):
        items = [
            ftable[w["id"]][idx]
            for w in marked
            for idx in range(len(ftable[w["id"]]))
            if ftable[w["id"]][idx] is not None and all(t[w["id"]][idx] is not None for t in errors)
        ]
        if items:
            fragmentation[name] = {
                "mean_cues_per_utterance": round(sum(c for c, _ in items) / len(items), 3),
                "multi_cue_utterances": sum(1 for c, _ in items if c >= 2),
                "mean_best_iou": round(sum(iou for _, iou in items) / len(items), 4),
            }
        else:
            fragmentation[name] = {"mean_cues_per_utterance": None, "multi_cue_utterances": 0, "mean_best_iou": None}
    result["fragmentation"] = fragmentation
    return result


# --- 段0（ラベル不要） ----------------------------------------------------------

def automatic_metrics(
    kit: dict, method: Method, recordings: list[str], peers: list[Method] | None = None,
) -> dict:
    """切り出した区間の cue だけで数える。比べる全方式（peers）が持つ区間に限り、母集団をそろえる。"""
    settings = _ASS_DEFAULTS
    peers = peers or [method]
    total = aligned = known = overlaps = short_display = overflow = displayed = short_cues = 0
    rates: list[float] = []
    ext_events = ext_unk = ext_ms = ext_unk_ms = 0
    for name in recordings:
        recording = kit["recordings"][name]
        width, height = recording["width"], recording["height"]
        scale = min(width, height) / 1080.0
        em = line_width_em(width, max(20, round(width * 0.04)), max(12, round(settings["speech_font_size"] * scale)))
        for clip in recording["clips"]:
            def within(item, clip=clip):
                return clip["start_ms"] <= (item["start_ms"] + item["end_ms"]) // 2 < clip["end_ms"]

            if all(m.covers(name, clip["start_ms"], clip["end_ms"]) for m in peers):
                cues = sorted((c for c in method.cues.get(name, []) if within(c)),
                              key=lambda c: (c["start_ms"], c["end_ms"]))
                total += len(cues)
                latest_end = 0
                overlapped: set[int] = set()
                latest = -1
                for index, cue in enumerate(cues):
                    if cue["start_ms"] < latest_end:
                        overlapped.update((latest, index))
                    if cue["end_ms"] > latest_end:
                        latest_end, latest = cue["end_ms"], index
                    short_cues += cue["end_ms"] - cue["start_ms"] < SHORT_MS
                    seconds = (cue["end_ms"] - cue["start_ms"]) / 1000
                    rates.append(len(normalize(cue["text"])) / seconds)
                    source = cue.get("timing_source")
                    if source and source != "unknown":
                        known += 1
                        aligned += source != "segment"
                    overflow += len(wrap_ass_text(_escape_ass(cue["text"]), em)) > speech_max_lines(width, height)
                overlaps += len(overlapped)
                ass, _omitted = render_ass(
                    speech_cues=cues, comment_cues=[], duration_ms=recording["duration_ms"],
                    width=width, height=height, ass_settings=settings,
                )
                for line in ass.decode("utf-8-sig").splitlines():
                    if line.startswith("Dialogue:"):
                        _layer, start, end = line.split(",", 3)[:3]
                        displayed += 1
                        short_display += _ass_seconds(end) - _ass_seconds(start) < 0.995
            if all(m.covers(name, clip["start_ms"], clip["end_ms"], extended=True) for m in peers):
                for event in filter(within, method.events.get(name, [])):
                    length = event["end_ms"] - event["start_ms"]
                    ext_events += 1
                    ext_ms += length
                    if speaker_group(event) == "UNK":
                        ext_unk += 1
                        ext_unk_ms += length
    rates.sort()
    return {
        "cues": total,
        "word_aligned_share": _round(aligned / known) if known else None,
        "word_aligned_known_cues": known,
        "overlapping_cues": overlaps,
        "short_cues_lt_1_5s": short_cues,
        "display_events": displayed,
        "display_lt_1s": short_display,
        "line_overflow_cues": overflow,
        "chars_per_second_median": _round(rates[len(rates) // 2]) if rates else None,
        "chars_per_second_p95": _round(rates[round(0.95 * (len(rates) - 1))]) if rates else None,
        "extended_events": ext_events,
        "extended_unk_share": _round(ext_unk / ext_events) if ext_events else None,
        "extended_unk_time_share": _round(ext_unk_ms / ext_ms) if ext_ms else None,
    }


def _ass_seconds(value: str) -> float:
    hours, minutes, seconds = value.split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


# --- 既存ラベルの回帰確認 -------------------------------------------------------

def regression_check(rows: list[dict], methods: list[Method], names: list[str]) -> dict:
    """試聴済みの引用が、各方式で本文と話者を保っているか。重み付き推定には入れない。"""
    outcomes: list[dict[str, dict]] = [{} for _ in methods]
    for table, method in zip(outcomes, methods):
        for row in rows:
            start, end, recording = row["start_ms"], row["end_ms"], row["recording"]
            result: dict = {}
            if all(m.covers(recording, start, end) for m in methods):
                text = normalize("".join(
                    c["text"] for c in sorted(method.cues.get(recording, []), key=lambda c: c["start_ms"])
                    if overlap_ms(c["start_ms"], c["end_ms"], start, end) > 0
                ))
                quote = normalize(row["quote"])
                found = quote in text or difflib.SequenceMatcher(None, quote, text, autojunk=False).ratio() >= 0.6
                result["quote_present"] = found
            if row["speaker"] and all(m.covers(recording, start, end, extended=True) for m in methods):
                ms: dict[str, int] = {}
                for event in method.events.get(recording, []):
                    shared = overlap_ms(event["start_ms"], event["end_ms"], start, end)
                    if shared:
                        group = speaker_group(event)
                        ms[group] = ms.get(group, 0) + shared
                if ms:
                    predicted = max(ms, key=ms.get)
                    expected = "T01" if row["speaker"] == "T" else "S0x"
                    result["speaker"] = "correct" if predicted == expected else (
                        "unknown" if predicted == "UNK" else "wrong")
            table[row["id"]] = result
    report: dict = {"rows": len(rows), "note": "引用された明瞭な発話に偏るため、推定には使わず回帰の確認だけに使う"}
    for name, table in zip(names, outcomes):
        text_ok = [table[r["id"]]["quote_present"] for r in rows if r["text_ok"] and "quote_present" in table[r["id"]]]
        text_bad = [table[r["id"]]["quote_present"] for r in rows if not r["text_ok"] and "quote_present" in table[r["id"]]]
        speakers = [table[r["id"]]["speaker"] for r in rows if "speaker" in table[r["id"]]]
        report[name] = {
            "correct_text_kept": f"{sum(text_ok)}/{len(text_ok)}",
            "wrong_text_remaining": f"{sum(text_bad)}/{len(text_bad)}",
            "speaker": {key: speakers.count(key) for key in ("correct", "wrong", "unknown")},
        }
    if len(methods) == 2:
        a, b = outcomes
        report["regressed_text_ids"] = [
            r["id"] for r in rows if r["text_ok"] and a[r["id"]].get("quote_present") and b[r["id"]].get("quote_present") is False
        ]
        report["regressed_speaker_ids"] = [
            r["id"] for r in rows
            if a[r["id"]].get("speaker") == "correct" and b[r["id"]].get("speaker") in ("wrong", "unknown")
        ]
    return report


# --- 拡張ASSの話者推定だけの採点 --------------------------------------------------

def presence_values(window: dict, label: dict, method: Method) -> dict[str, tuple[float, float]]:
    """拡張ASSに発話があるか。発話なしの窓の誤追加と、発話のある窓の取りこぼし。"""
    present = any(
        inside_window(e, window["start_ms"], window["end_ms"]) for e in method.events.get(window["recording"], []))
    if label.get("speaker") == "N":
        return {"hallucinated_window_rate": (int(present), 1)}
    if label.get("speaker") in ("T", "O", "M"):
        return {"missed_window_rate": (int(not present), 1)}
    return {}


def run_speaker_score(
    kit_dir: Path, labels_path: Path, method_a: Path, method_b: Path | None = None, *,
    split: str = "dev", replicates: int = 2000, seed: int = 1,
) -> dict:
    """音声SRTを持たないフォルダ（`_extended.ass` だけ）でも、話者推定を評価窓で重み付き推定する。"""
    kit = load_kit(kit_dir)
    names = ["A", "B"] if method_b else ["A"]
    methods = [load_method(path, kit) for path in (method_a, method_b) if path]
    labels = load_labels(labels_path)
    windows = [
        w for w in kit["windows"]
        if (split == "all" or w["split"] == split) and labels.get(w["id"], {}).get("speaker")
        and all(m.covers(w["recording"], w["start_ms"], w["end_ms"], extended=True) for m in methods)
    ]
    tables = [{
        w["id"]: speaker_values(w, labels[w["id"]], m) | presence_values(w, labels[w["id"]], m) for w in windows
    } for m in methods]
    truths = [labels[w["id"]]["speaker"] for w in windows]
    return {
        "split": split,
        "windows": {"used": len(windows), **{key: truths.count(value) for key, value in (
            ("target", "T"), ("other", "O"), ("mixed", "M"), ("no_speech", "N"), ("undecidable", "?"))}},
        "metrics": compare_ratios(windows, tables, names, replicates=replicates, seed=seed),
    }


GATE_METRICS: tuple[tuple[str, str], ...] = (
    ("text", "cer"),
    ("text", "hallucinated_window_rate"),
    ("text", "missed_window_rate"),
    ("boundary", "start_median_ms"),
    ("boundary", "end_median_ms"),
    ("boundary", "start_p95_ms"),
    ("boundary", "end_p95_ms"),
    ("boundary", "edges_ge_1000ms_count"),
    ("speaker", "target_misattribution"),
    ("speaker", "speaker_misattribution"),
    ("speaker", "target_recall"),
    ("speaker", "speaker_recall"),
)


def regression_gate(
    score_result: dict, *, metrics: tuple[tuple[str, str], ...] = GATE_METRICS,
) -> dict:
    """2方式比較の結果で主要指標に「悪化」判定が無いかを検査する最小回帰ゲート。"""
    checked: list[str] = []
    regressed: list[str] = []
    insufficient: list[str] = []
    for section, name in metrics:
        entry = (score_result.get(section) or {}).get(name)
        if not isinstance(entry, dict) or "verdict" not in entry:
            continue
        label = f"{section}.{name}"
        checked.append(label)
        if entry["verdict"] == "悪化":
            regressed.append(label)
        elif entry["verdict"] == "件数不足":
            insufficient.append(label)
    passed = bool(checked) and not regressed and len(insufficient) < len(checked)
    return {"passed": passed, "regressed": regressed, "insufficient": insufficient, "checked": checked}


# --- score ----------------------------------------------------------------------

def run_score(
    kit_dir: Path, labels_path: Path | None, method_a: Path, method_b: Path | None = None, *,
    split: str = "dev", replicates: int = 2000, seed: int = 1,
) -> dict:
    kit = load_kit(kit_dir)
    if not kit["windows"]:
        raise ValueError(f"評価窓がありません: {kit_dir}")
    names = ["A", "B"] if method_b else ["A"]
    methods = [load_method(path, kit) for path in (method_a, method_b) if path]
    labels = load_labels(labels_path) if labels_path else {}
    recordings = [n for n, r in kit["recordings"].items() if split == "all" or r["split"] == split]
    selected = [w for w in kit["windows"] if w["recording"] in recordings]
    covered = [w for w in selected if all(m.covers(w["recording"], w["start_ms"], w["end_ms"]) for m in methods)]
    labelled = [w for w in covered if labels.get(w["id"], {}).get("speaker")]
    speaker_windows = [
        w for w in labelled
        if all(m.covers(w["recording"], w["start_ms"], w["end_ms"], extended=True) for m in methods)
    ]

    def table(function, windows, method):
        return {w["id"]: function(w, labels[w["id"]], method) for w in windows}

    result: dict = {
        "split": split, "recordings": [kit["recordings"][n]["label"] for n in recordings],
        "windows": {
            "selected": len(selected), "covered_by_all_methods": len(covered), "labelled": len(labelled),
            "text_scorable": sum(reference_text(labels[w["id"]]) is not None for w in labelled),
            "with_speaker_estimate": len(speaker_windows),
            "mixed": sum(labels[w["id"]]["speaker"] == "M" for w in labelled),
            "undecidable": sum(labels[w["id"]]["speaker"] == "?" for w in labelled),
            "prefilled_text": sum(bool(labels[w["id"]].get("prefill")) for w in labelled),
        },
        "text": compare_ratios(
            labelled, [table(text_values, labelled, m) for m in methods], names, replicates=replicates, seed=seed),
        "speaker": compare_ratios(
            speaker_windows, [table(speaker_values, speaker_windows, m) for m in methods], names,
            replicates=replicates, seed=seed),
        "boundary": compare_boundaries(labelled, labels, methods, names, replicates=replicates, seed=seed),
        "alignment": compare_ratios(
            covered, [{w["id"]: alignment_values(w, m) for w in covered} for m in methods], names,
            replicates=replicates, seed=seed),
        "automatic": {n: automatic_metrics(kit, m, recordings, methods) for n, m in zip(names, methods)},
    }
    regression = kit_dir / "regression.json"
    if regression.is_file():
        rows = [r for r in json.loads(regression.read_text(encoding="utf-8")) if r["recording"] in recordings]
        if rows:
            result["regression_existing_labels"] = regression_check(rows, methods, names)
    return result
