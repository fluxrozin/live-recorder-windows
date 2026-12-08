"""保存済みの出力だけで、時刻の改善の原因・文字が落ちる段階・削除の内訳を調べる開発用の試算。

モデルの推論と GPU は使わない（`gaps` の Silero VAD だけ CPU）。製品の `.venv` で実行する。
出力は Git 除外の `local-artifacts/speech-eval/postcheck/`（本文を含む中間物もここだけに置く）。
以下の定義は採点の前に固定し、結果を見た後に変えない。

timing  large-v3 の保存済み語時刻へ、`asr_bench_pipeline` の区切り規則と本文フィルタをそのまま当てる。
        区間は試作と同じ VAD 区間（`pipeline/vad.json`。語は中点が最も近い区間へ入れる）。
        `align-a` の語（2回目の認識の本文）と `align-b` の語（現行と同じ本文）の2通り。
        切り分けとして、large-v3 と Cohere の両方が出した文字だけに絞り、本文・句読点の出所と
        時刻の出所を入れ替えた4通りも作る（語の中の文字の時刻は等分する）。
stage   区切る前の語（区間の本文を語の位置で切り、欠かさない）を cue とみなして採点し、区切った後、
        本文フィルタを通した後と比べる。窓の外へ割り振られた分は、窓の前後 2 秒の語を「落とせる文字」
        として足したときに減る削除の文字数（偶然の一致を含むので上限）。
gaps    削除文字の出所の分類（前回の録画A・Bの分類と同じ基準）と、区切りの中の6字未満の抜けの細分類。
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]

import asr_bench  # noqa: E402
import asr_bench_ensemble as ensemble  # noqa: E402
import asr_bench_pipeline as pipeline  # noqa: E402
from speech_eval_kit import load_kit, normalize, overlap_ms  # noqa: E402
from speech_eval_score import (  # noqa: E402
    Method,
    automatic_metrics,
    compare_boundaries,
    compare_ratios,
    edit_counts,
    load_labels,
    load_method,
    reference_text,
    run_score,
    text_values,
    window_text,
)

KIT = asr_bench.KIT
OUT = KIT / "postcheck"
CURRENT = pipeline.BASELINE_DIR
FIXED = KIT / "align-b"
COHERE = pipeline.OUT / "cohere-2"
SPLITS = ("dev", "final")
OUTSIDE_MARGIN_MS = 2_000
FILLERS = (
    "はい", "うん", "ううん", "うーん", "ええ", "えー", "え", "えっと", "えーと", "あの", "あのー", "あー", "あ", "ああ",
    "まあ", "まぁ", "ま", "なんか", "そう", "そうそう", "へえ", "へー", "ふーん", "ほう", "おお", "おー", "お", "ん", "んー",
    "いや",
)
PARTICLES = (
    "は", "が", "を", "に", "で", "と", "も", "の", "へ", "や", "か", "ね", "よ", "な", "さ", "わ", "ぞ", "ぜ", "し", "て",
    "って", "から", "まで", "より", "けど", "ので", "のに", "です", "ます", "だ", "た", "んだ",
)
Letter = tuple[str, float, float, str]  # (文字, 開始秒, 終了秒, 直後の記号)


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _vad_chunks() -> dict[str, list[list[float]]]:
    return _read(pipeline.OUT / "vad.json")["chunks"]


def nearest_chunk(middle: float, chunks: list[list[float]]) -> int:
    return min(range(len(chunks)), key=lambda i: max(chunks[i][0] - middle, middle - chunks[i][1], 0))


def chunk_rows(words: list, chunks: list[list[float]]) -> tuple[list[dict], int]:
    """媒体の秒の語を VAD 区間ごとの `words.json` の行にする。(行, 区間の外にあった語の数)。"""
    groups: list[list] = [[] for _ in chunks]
    outside = 0
    for word, start, end in words:
        middle = (start + end) / 2
        index = nearest_chunk(middle, chunks)
        outside += not chunks[index][0] <= middle <= chunks[index][1]
        groups[index].append((word, start - chunks[index][0], end - chunks[index][0]))
    rows = [{"start": a, "end": b, "text": "".join(w for w, _s, _e in group).strip(), "words": group}
            for (a, b), group in zip(chunks, groups)]
    return rows, outside


def word_pieces(row: dict) -> list[tuple[str, float, float]]:
    """区間の本文を語の位置で切った (本文の一片, 開始秒, 終了秒)。本文は欠けない。"""
    text, start, end = row["text"], row["start"], row["end"]
    positions, _missed = pipeline.word_positions(text, row["words"])
    if not positions:
        return [(text, start, end)] if text else []
    pieces = []
    for index, (position, begin, finish) in enumerate(positions):
        head = position if index else 0
        tail = positions[index + 1][0] if index + 1 < len(positions) else len(text)
        begin = min(max(start + begin, start), end)
        finish = min(max(start + finish, begin + 0.001), max(end, begin + 0.001))
        pieces.append((text[head:tail], begin, finish))
    return pieces


def timed_letters(rows: list[dict]) -> list[Letter]:
    """本文の文字ごとの時刻（語の中は等分）と、直後の記号。"""
    letters: list[Letter] = []
    for row in rows:
        for piece, begin, end in word_pieces(row):
            count = sum(len(pipeline._letters(char)) for char in piece)
            seen = 0
            for char in piece:
                folded = pipeline._letters(char)
                if not folded:
                    if letters:
                        letter, a, z, tail = letters[-1]
                        letters[-1] = (letter, a, z, tail + char)
                    continue
                for letter in folded:
                    step = (end - begin) / count
                    letters.append((letter, begin + step * seen, begin + step * (seen + 1), ""))
                    seen += 1
    return letters


def common_pairs(a: str, b: str) -> list[tuple[int, int]]:
    """編集距離の対応づけで、同じ文字どうしになった位置の組。"""
    table = [list(range(len(b) + 1))]
    for i, char in enumerate(a, 1):
        row = [i]
        for j, other in enumerate(b, 1):
            row.append(min(table[-1][j - 1] + (char != other), table[-1][j] + 1, row[j - 1] + 1))
        table.append(row)
    pairs, i, j = [], len(a), len(b)
    while i and j:
        if table[i][j] == table[i - 1][j - 1] + (a[i - 1] != b[j - 1]):
            if a[i - 1] == b[j - 1]:
                pairs.append((i - 1, j - 1))
            i, j = i - 1, j - 1
        elif table[i][j] == table[i - 1][j] + 1:
            i -= 1
        else:
            j -= 1
    return pairs[::-1]


def common_rows(first: list[Letter], second: list[Letter], chunks: list[list[float]]) -> dict[str, list[dict]]:
    """両方が出した文字だけの行を、本文の出所×時刻の出所の4通り作る（名前は `text<出所>_time<出所>`）。"""
    grouped = []
    for letters in (first, second):
        groups: list[list[Letter]] = [[] for _ in chunks]
        for item in letters:
            groups[nearest_chunk((item[1] + item[2]) / 2, chunks)].append(item)
        grouped.append(groups)
    result: dict[str, list[dict]] = {f"text{t}_time{s}": [] for t in (0, 1) for s in (0, 1)}
    for index, (start, end) in enumerate(chunks):
        left, right = grouped[0][index], grouped[1][index]
        pairs = common_pairs("".join(x[0] for x in left), "".join(x[0] for x in right))
        chosen = ([left[i] for i, _j in pairs], [right[j] for _i, j in pairs])
        for t in (0, 1):
            for s in (0, 1):
                result[f"text{t}_time{s}"].append({
                    "start": start, "end": end,
                    "text": "".join(x[0] + x[3] for x in chosen[t]),
                    "words": [(x[0], y[1] - start, y[2] - start) for x, y in zip(chosen[t], chosen[s])],
                })
    return result


def _clip_ids(kit: dict) -> list[str]:
    return [clip["id"] for r in kit["recordings"].values() for clip in r["clips"]]


def _whisper_words(folder: Path, clip_id: str) -> list:
    return [tuple(word) for group in _read(folder / f"{clip_id}_align.json")["words"] for word in group]


def _build(name: str, clips: dict[str, list[dict]], out: Path) -> dict:
    """試作の `build` をそのまま使う（区切り・結合・本文フィルタを変えない）。"""
    asr_bench.write_json(out / f"{name}.words.json", {"meta": {"name": name}, "clips": clips})
    return pipeline.build_outputs(name, out)


def _cohere_words(rows: list[dict]) -> list[dict]:
    return [{**row, "words": [tuple(w) for w in row["words"]]} for row in rows]


def build_timing(kit: dict, out: Path) -> dict:
    chunks = _vad_chunks()
    meta: dict = {}
    fixed_rows: dict[str, list[dict]] = {}
    for name, folder in (("large-v3-a", CURRENT), ("large-v3-b", FIXED)):
        clips, outside, total = {}, 0, 0
        for clip_id in _clip_ids(kit):
            words = _whisper_words(folder, clip_id)
            clips[clip_id], missed = chunk_rows(words, chunks[clip_id])
            outside += missed
            total += len(words)
        meta[name] = {**_build(name, clips, out), "words_outside_chunks": outside, "input_words": total}
        if name == "large-v3-b":
            fixed_rows = clips
    cohere = _read(pipeline.OUT / "cohere-2.words.json")["clips"]
    variants: dict[str, dict] = collections.defaultdict(dict)
    for clip_id in _clip_ids(kit):
        rows = common_rows(
            timed_letters(fixed_rows[clip_id]), timed_letters(_cohere_words(cohere[clip_id])), chunks[clip_id])
        for name, value in rows.items():
            variants[name][clip_id] = value
    for name, clips in variants.items():
        meta[name] = _build(name, clips, out)
    # 現行の本文と、align-b の語から作った本文が同じか（区切りだけの比較になるか）
    meta["same_text_as_current"] = sum(
        _clip_text(CURRENT, c) == _clip_text(out / "large-v3-b", c) for c in _clip_ids(kit))
    meta["clips"] = len(_clip_ids(kit))
    return meta


def _clip_text(folder: Path, clip_id: str) -> str:
    from live_recorder_windows.subtitles import parse_srt

    return "".join(normalize(c["text"]) for c in parse_srt(folder / f"{clip_id}_speech.srt"))


def _labelled(kit: dict, labels: dict, split: str, methods: list) -> list[dict]:
    return [w for w in kit["windows"]
            if w["split"] == split and labels.get(w["id"], {}).get("speaker")
            and all(m.covers(w["recording"], w["start_ms"], w["end_ms"]) for m in methods)]


def run_timing() -> dict:
    kit = load_kit(KIT)
    labels_path = KIT / "labels.json"
    labels = load_labels(labels_path)
    reader = asr_bench.kana_reader()
    out = OUT / "timing"
    report: dict = {"build": build_timing(kit, out)}
    cells = {"A": CURRENT, "Ba": out / "large-v3-a", "Bb": out / "large-v3-b", "D": COHERE}
    common = {name: out / name for name in ("text0_time0", "text0_time1", "text1_time0", "text1_time1")}
    groups = {
        "cells": (cells, (("A", "Ba"), ("A", "Bb"), ("A", "D"), ("Ba", "D"), ("Bb", "D"))),
        "common": (common, (("text0_time0", "text0_time1"), ("text1_time0", "text1_time1"),
                            ("text0_time0", "text1_time0"), ("text0_time1", "text1_time1"))),
    }
    for group, (folders, pairs) in groups.items():
        loaded = {name: load_method(folder, kit) for name, folder in folders.items()}
        report[group] = {}
        for split in SPLITS:
            recordings = [n for n, r in kit["recordings"].items() if r["split"] == split]
            windows = _labelled(kit, labels, split, list(loaded.values()))
            entry: dict = {"boundary": compare_boundaries(
                windows, labels, list(loaded.values()), list(loaded), replicates=1, seed=1), "pairs": {}}
            entry["short_cues"] = {
                name: automatic_metrics(kit, m, recordings, list(loaded.values()))["short_cues_lt_1_5s"]
                for name, m in loaded.items()}
            for a, b in pairs:
                scored = run_score(KIT, labels_path, folders[a], folders[b], split=split)
                reading = pipeline.reading_scores(kit, labels, [loaded[a], loaded[b]], ["A", "B"], split, reader)
                entry["pairs"][f"{a}->{b}"] = {
                    "boundary": scored["boundary"], "cer": scored["text"]["cer"], "reading_cer": reading["reading_cer"]}
            report[group][split] = entry
    asr_bench.write_json(OUT / "timing.json", report)
    return report


# --- stage ----------------------------------------------------------------------

def stage_methods(kit: dict, rows_by_clip: dict[str, list[dict]]) -> tuple[dict[str, Method], dict]:
    """(段階→方式, 録画の区分→本文フィルタが落とした文字数)。段階は語・区切り後・フィルタ後。"""
    from live_recorder_windows.speech_quality import SpeechCue, keep_stable

    methods = {stage: Method() for stage in ("words", "cued", "filtered")}
    removed: dict[str, int] = collections.Counter()
    for name, recording in kit["recordings"].items():
        for clip in recording["clips"]:
            cued: list[dict] = []
            words: list[dict] = []
            for row in rows_by_clip[clip["id"]]:
                cues, _missed = pipeline.split_cues(row["text"], row["words"], row["start"], row["end"])
                cued.extend(pipeline.merge_short(cues, pipeline.MIN_CUE_SECONDS, pipeline.MERGE_GAP_SECONDS))
                words.extend({"start": a, "end": z, "text": piece} for piece, a, z in word_pieces(row))
            kept, _counts = keep_stable([SpeechCue(c["start"], c["end"], c["text"]) for c in cued])
            removed[recording["split"]] += (sum(len(normalize(c["text"])) for c in cued)
                                            - sum(len(normalize(c.text)) for c in kept))
            stages = {"words": words, "cued": cued,
                      "filtered": [{"start": c.start, "end": c.end, "text": c.text} for c in kept]}
            for stage, items in stages.items():
                methods[stage].cues.setdefault(name, []).extend(
                    {"start_ms": clip["start_ms"] + round(i["start"] * 1000),
                     "end_ms": clip["start_ms"] + max(round(i["end"] * 1000), round(i["start"] * 1000) + 1),
                     "text": i["text"]}
                    for i in items)
                methods[stage].covered.setdefault(name, []).append((clip["start_ms"], clip["end_ms"]))
    return methods, dict(removed)


def product_filter_removed(kit: dict) -> dict:
    """現行の推論子が認識した区切りのうち、完成字幕に残らなかった文字数。"""
    removed: dict[str, int] = collections.Counter()
    for recording in kit["recordings"].values():
        for clip in recording["clips"]:
            segments = _read(CURRENT / f"{clip['id']}_align.json")["segments"]
            removed[recording["split"]] += (
                sum(len(normalize(s["text"])) for s in segments) - len(_clip_text(CURRENT, clip["id"])))
    return dict(removed)


def outside_text(window: dict, method: Method,margin_ms: int = OUTSIDE_MARGIN_MS) -> tuple[str, str]:
    """窓に掛からない、直前・直後 margin_ms 以内の語の本文。"""
    start, end = window["start_ms"], window["end_ms"]
    cues = sorted(method.cues.get(window["recording"], []), key=lambda c: (c["start_ms"], c["end_ms"]))
    before = "".join(normalize(c["text"]) for c in cues if start - margin_ms < c["end_ms"] <= start)
    after = "".join(normalize(c["text"]) for c in cues if end <= c["start_ms"] < end + margin_ms)
    return before, after


def attribution(windows: list[dict], labels: dict, method: Method) -> dict:
    """窓の語だけの削除と、前後の語を足したときの削除（文字数、重みなし）。"""
    totals = {"reference_chars": 0, "deleted": 0, "deleted_with_neighbours": 0, "windows_helped": 0}
    for window in windows:
        reference = reference_text(labels[window["id"]])
        if not reference:
            continue
        hypothesis, lead, tail = window_text(window, method)
        before, after = outside_text(window, method)
        plain = edit_counts(reference, hypothesis, lead, tail)[2]
        wide = edit_counts(reference, before + hypothesis + after, len(before) + lead, len(after) + tail)[2]
        totals["reference_chars"] += len(reference)
        totals["deleted"] += plain
        totals["deleted_with_neighbours"] += wide
        totals["windows_helped"] += wide < plain
    return totals


def run_stage() -> dict:
    kit = load_kit(KIT)
    labels = load_labels(KIT / "labels.json")
    reader = asr_bench.kana_reader()
    chunks = _vad_chunks()
    sources = {
        "large-v3": {c: chunk_rows(_whisper_words(FIXED, c), chunks[c])[0] for c in _clip_ids(kit)},
        **{name: {c: _cohere_words(rows) for c, rows in _read(folder / f"{file}.words.json")["clips"].items()}
           for name, folder, file in (
               ("cohere-2", pipeline.OUT, "cohere-2"), ("qwen3-asr", pipeline.OUT, "qwen3-asr"),
               ("qwen3-asr+cohere-align", pipeline.OUT, pipeline.REALIGNED),
               ("cohere-2 (before retry)", pipeline.OUT.with_name("pipeline-fixed-rules"), "cohere-2"))},
    }
    current = load_method(CURRENT, kit)
    report: dict = {}
    for name, rows in sources.items():
        methods, removed = stage_methods(kit, rows)
        if name == "large-v3":
            methods["filtered"] = current  # 現行の完成字幕（cue はWhisperの区切り）
            removed = product_filter_removed(kit)
        report[name] = {"filter_removed_chars_clips": removed, "chars_in_clips": {
            stage: sum(len(normalize(c["text"])) for cues in m.cues.values() for c in cues)
            for stage, m in methods.items()}}
        for split in SPLITS:
            windows = [w for w in _labelled(kit, labels, split, list(methods.values()))
                       if reference_text(labels[w["id"]]) is not None]
            entry: dict = {"windows": len(windows), "attribution": attribution(windows, labels, methods["words"])}
            for stage, method in methods.items():
                tables = [{w["id"]: text_values(w, labels[w["id"]], method) for w in windows}]
                values = compare_ratios(windows, tables, ["v"], replicates=1, seed=1)
                entry[stage] = {k: values[k]["v"] for k in ("cer", "deletion_rate", "insertion_rate")}
                if stage != "words":  # 語の断片は読みの変換が崩れるため、読みは cue にした段階だけ
                    reading = pipeline.reading_scores(kit, labels, [method], ["v"], split, reader, replicates=1)
                    entry[stage].update({k: reading[k]["v"] for k in ("reading_cer", "reading_deletion_rate")})
            tables = [{w["id"]: text_values(w, labels[w["id"]], methods[s]) for w in windows}
                      for s in ("words", "filtered")]
            compared = compare_ratios(windows, tables, ["words", "filtered"], replicates=2000, seed=1)
            entry["words->filtered"] = {k: compared[k] for k in ("cer", "deletion_rate")}
            report[name][split] = entry
    asr_bench.write_json(OUT / "stage.json", report)
    return report


# --- gaps -----------------------------------------------------------------------

def align_reference(ref: str, hyp: str, lead: int, tail: int) -> tuple[list[tuple[int, int]], list[str]]:
    """(削除された参照文字の (参照位置, 直後の仮説位置), 参照の各文字の状態 ok/sub/del)。"""
    n, m = len(ref), len(hyp)
    d = [[0] * (m + 1) for _ in range(n + 1)]
    for j in range(m + 1):
        d[0][j] = max(0, j - lead)
    for i in range(1, n + 1):
        d[i][0] = i
        for j in range(1, m + 1):
            d[i][j] = min(d[i - 1][j - 1] + (ref[i - 1] != hyp[j - 1]), d[i][j - 1] + 1, d[i - 1][j] + 1)
    j = min(range(max(0, m - tail), m + 1), key=lambda x: d[n][x])
    i, deleted, states = n, [], ["del"] * n
    while i > 0:
        if j > 0 and d[i][j] == d[i - 1][j - 1] + (ref[i - 1] != hyp[j - 1]):
            states[i - 1] = "ok" if ref[i - 1] == hyp[j - 1] else "sub"
            i, j = i - 1, j - 1
        elif d[i][j] == d[i - 1][j] + 1:
            deleted.append((i - 1, j))
            i -= 1
        else:
            j -= 1
    return deleted[::-1], states


def segmentable(text: str, words: tuple[str, ...]) -> bool:
    reachable = [True] + [False] * len(text)
    for end in range(1, len(text) + 1):
        reachable[end] = any(reachable[end - len(w)] for w in words if len(w) <= end and text[end - len(w):end] == w)
    return bool(text) and reachable[-1]


def word_kind(text: str) -> str:
    """抜けた文字列の種類。固定の語の組み合わせだけで書けるかで決める。"""
    kana = "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in text)
    if segmentable(kana, FILLERS):
        return "相づち・言いよどみ"
    return "助詞・語尾" if segmentable(kana, FILLERS + PARTICLES) else "内容語を含む"


def gap_position(index: int, cue_of_char: list[int]) -> str:
    """index は抜けの直後の仮説位置。cue の境目は、前の末尾と次の先頭のどちらかを本文からは決められない。"""
    if index == 0:
        return "窓の先頭側"
    if index >= len(cue_of_char):
        return "窓の末尾側"
    return "cueの中" if cue_of_char[index - 1] == cue_of_char[index] else "cueの境目"


def agreement(states: list[str]) -> str:
    """large-v3 が落とした1文字を、他の2方式がどう出したか。"""
    ok = states.count("ok")
    if ok:
        return f"他の{ok}方式が正しく出した"
    return "3方式とも脱落" if states.count("del") == 2 else "他の方式は脱落か別の文字"


def _gap_context(kit: dict, clip: dict) -> tuple:
    """切り出し1本の (認識した VAD 区間, 細かい VAD の声, フィルタで落ちた区切り, cue の文字の時刻, cue の範囲)。"""
    import numpy as np
    import speech_eval_split
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    clip_id, offset = clip["id"], clip["start_ms"]
    dump = _read(FIXED / f"{clip_id}_align.json")
    cues = _read(FIXED / f"{clip_id}_cues.json")["cues"]
    edges = dump["clip_timestamps"]
    vad = [(offset + a * 1000, offset + z * 1000) for a, z in zip(edges[::2], edges[1::2])]
    with wave.open(str(KIT / clip["audio"]), "rb") as handle:
        audio = np.frombuffer(handle.readframes(handle.getnframes()), np.int16).astype(np.float32) / 32768
    options = VadOptions(min_silence_duration_ms=300, speech_pad_ms=0, min_speech_duration_ms=0)
    fine = [(offset + c["start"] / 16, offset + c["end"] / 16) for c in get_speech_timestamps(audio, options)]
    kept = collections.Counter(c["text"] for c in cues)
    dropped = []
    for segment in dump["segments"]:
        text = segment["text"].strip()
        if kept[text]:
            kept[text] -= 1
        elif text:
            dropped.append((offset + segment["start"] * 1000, offset + segment["end"] * 1000, text))
    timed = {}
    for cue in cues:
        chars = []
        for word, a, z in speech_eval_split.cue_words(cue, dump):
            count = len(normalize(word))
            chars += [(offset + a + (z - a) * i / count, offset + a + (z - a) * (i + 1) / count) for i in range(count)]
        timed[(offset + cue["start_ms"], offset + cue["end_ms"], cue["text"].replace("\n", ""))] = chars
    return vad, fine, dropped, timed, [(offset + c["start_ms"], offset + c["end_ms"]) for c in cues]


def _cover(spans, start: float, end: float) -> float:
    return sum(max(0, min(end, b) - max(start, a)) for a, b in spans)


SHORT_GAP = "区切りの中の6字未満"


def iter_gaps(kit: dict, labels: dict, split: str):
    """本文固定の整列の出力で削除された文字のまとまりを、窓ごとに分類して返す。"""
    method = load_method(FIXED, kit)
    others = [load_method(folder, kit) for folder in ensemble.OTHERS]
    clips = {c["id"]: c for r in kit["recordings"].values() for c in r["clips"]}
    cache: dict = {}
    for window in kit["windows"]:
        if window["split"] != split:
            continue
        reference = reference_text(labels[window["id"]])
        if not reference:
            continue
        if window["clip"] not in cache:
            cache[window["clip"]] = _gap_context(kit, clips[window["clip"]])
        vad, fine, dropped, timed, spans = cache[window["clip"]]
        hypothesis, lead, tail = window_text(window, method)
        cues = sorted(
            (c for c in method.cues[window["recording"]]
             if overlap_ms(c["start_ms"], c["end_ms"], window["start_ms"], window["end_ms"]) > 0),
            key=lambda c: (c["start_ms"], c["end_ms"]))
        times: list = []
        cue_of_char: list[int] = []
        for number, cue in enumerate(cues):
            count = len(normalize(cue["text"]))
            chars = timed.get((cue["start_ms"], cue["end_ms"], cue["text"].replace("\n", "")), [])
            if len(chars) != count:
                step = (cue["end_ms"] - cue["start_ms"]) / max(1, count)
                chars = [(cue["start_ms"] + step * i, cue["start_ms"] + step * (i + 1)) for i in range(count)]
            times += chars
            cue_of_char += [number] * count
        deleted, _states = align_reference(reference, hypothesis, lead, tail)
        other_states = [align_reference(reference, *window_text(window, m))[1] for m in others]
        groups: dict[int, list[int]] = collections.defaultdict(list)
        for position, index in deleted:
            groups[index].append(position)
        for index, positions in groups.items():
            start = max(window["start_ms"], times[index - 1][1]) if index > 0 else window["start_ms"]
            end = min(window["end_ms"], times[index][0]) if index < len(times) else window["end_ms"]
            end = max(start, end)
            text = "".join(reference[i] for i in positions)
            holes = [(a, b) for a, b in fine if min(b, end) > max(a, start)]
            uncovered = sum(max(0, _cover([(max(a, start), min(b, end))], start, end)
                                - _cover(spans, max(a, start), min(b, end))) for a, b in holes)
            outside = (end - start) - _cover(vad, start, end)
            if any(_cover([(a, b)], start, end) > 0 and len(text) >= 2 and text in normalize(t)
                   for a, b, t in dropped):
                kind = "本文フィルタ"
            elif outside >= 500 or (not cues and _cover(vad, window["start_ms"], window["end_ms"])
                                    < 0.5 * (window["end_ms"] - window["start_ms"])):
                kind = "VADの外"
            elif uncovered >= 500:
                kind = "Whisperが声を飛ばした"
            elif len(positions) >= 6:
                kind = "区切りの中の6字以上"
            else:
                kind = SHORT_GAP
            yield {
                "window": window, "kind": kind, "text": text, "positions": positions, "start_ms": start,
                "end_ms": end, "place": gap_position(index, cue_of_char),
                "states": [[s[p] for p in positions] for s in other_states],  # 方式ごと→文字ごと
            }


def run_gaps() -> dict:
    kit = load_kit(KIT)
    labels = load_labels(KIT / "labels.json")
    report: dict = {}
    for split in SPLITS:
        counts: collections.Counter = collections.Counter()
        kinds_windows: dict[str, set] = collections.defaultdict(set)
        short: dict[str, collections.Counter] = {k: collections.Counter() for k in ("position", "word", "agreement")}
        runs: collections.Counter = collections.Counter()
        reference_chars = sum(
            len(reference_text(labels[w["id"]]) or "") for w in kit["windows"] if w["split"] == split)
        for gap in iter_gaps(kit, labels, split):
            size = len(gap["positions"])
            if gap["kind"] == SHORT_GAP:
                runs["short"] += 1
                short["position"][gap["place"]] += size
                short["word"][word_kind(gap["text"])] += size
                for states in zip(*gap["states"]):
                    short["agreement"][agreement(list(states))] += 1
            counts[gap["kind"]] += size
            kinds_windows[gap["kind"]].add(gap["window"]["id"])
        report[split] = {
            "reference_chars": reference_chars, "deleted": sum(counts.values()),
            "origin": {k: {"chars": n, "windows": len(kinds_windows[k])} for k, n in counts.most_common()},
            "short_runs": runs["short"], "short": {k: dict(v.most_common()) for k, v in short.items()},
        }
    asr_bench.write_json(OUT / "gaps.json", report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("timing", "stage", "gaps"))
    command = parser.parse_args(argv).command
    report = {"timing": run_timing, "stage": run_stage, "gaps": run_gaps}[command]()
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
