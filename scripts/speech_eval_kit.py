"""抽出評価キットの作成（`speech_eval.py kit` の実体。製品経路外・ローカル処理のみ）。

録画から約10分の連続音声を切り出し、Silero VAD（CPU・faster-whisper 同梱）の無音で区切った
評価窓を層別に抽出して、時刻（媒体先頭からのミリ秒）を固定する。cue番号は使わない。
比較の基準は DB の確定発話（`transcript_json`・`transcript_generation`）から作り、手動出力のSRTは使わない。
DB は読み取り専用で開き、録画横の公開物は読むだけで変更しない。
"""

from __future__ import annotations

import csv
import difflib
import json
import math
import os
import random
import re
import shutil
import sqlite3
import tempfile
import unicodedata
import wave
from pathlib import Path

from live_recorder_windows.extended_ass_view import parse_extended_ass
from live_recorder_windows.subtitles import _published_speech_cues, read_transcript, render_speech_srt

RATE = 16_000
CLIP_MS = 600_000
SHORT_MS = 1_500
WINDOW_MIN_MS = 4_000
WINDOW_MAX_MS = 20_000
EDGE_MS = 150  # 窓端と声の間に残す無音。前後の声とは VAD の最小無音 0.3 秒以上離れる
SILENCE_MS = 300
VOICELESS_MAX_MS = 8_000
VOICELESS_SHARE = 0.12
# 優先順。1つの窓は最初に当てはまる層だけに属する（層が重ならないので重みが定まる）。
STRATA = ("voiceless", "no_cue", "overlap_nospeech", "speaker_unk", "short", "unaligned", "plain")
BOOST = {"no_cue": 1.2, "overlap_nospeech": 1.0, "speaker_unk": 1.3, "short": 1.3, "unaligned": 0.9, "plain": 0.7}
_DROP = {"P", "Z", "C", "S"}  # 句読点・空白・制御・記号は文字誤りに数えない
_UNALIGNED_FLAGS = {"alignment_miss", "ambiguous_alignment", "alignment_conflict", "no_word_times"}


def normalize(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in folded if unicodedata.category(ch)[0] not in _DROP)


def overlap_ms(a_start: int, a_end: int, b_start: int, b_end: int) -> int:
    return max(0, min(a_end, b_end) - max(a_start, b_start))


def inside_window(item: dict, start_ms: int, end_ms: int) -> bool:
    """長さの半分以上が窓に入る cue・発話を、その窓の本文とみなす。"""
    length = item["end_ms"] - item["start_ms"]
    return length > 0 and overlap_ms(item["start_ms"], item["end_ms"], start_ms, end_ms) * 2 >= length


def speaker_group(event: dict) -> str:
    if event["role"] in ("target_sample", "target_candidate"):
        return "T01"
    return "S0x" if event["role"] == "other" else "UNK"


# --- 入力 --------------------------------------------------------------------

def default_data_root() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "live-recorder-windows"


def read_segment_row(db: Path, segment_id: str) -> dict:
    """`segment_id`（前方一致可）の区間を読み取り専用で1件読む。本文と世代は同じ行から取る。"""
    connection = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "select * from segments where substr(id, 1, ?) = ?", (len(segment_id), segment_id),
        ).fetchall()
    finally:
        connection.close()
    if len(rows) != 1:
        raise SystemExit(f"区間を一意に特定できません（{len(rows)}件）: {segment_id}")
    return dict(rows[0])


def read_segment(db: Path, segment_id: str) -> dict:
    """文字起こしが完了し、確定発話が保存されている区間を読む。"""
    segment = read_segment_row(db, segment_id)
    if segment["speech_state"] != "completed" or not (read_transcript(segment) and segment.get("transcript_generation")):
        raise SystemExit(f"音声字幕が完成していません（speech_state={segment['speech_state']}）")
    return segment


def log_cue_diagnostics(log_dir: Path, segment_id: str) -> dict[int, dict]:
    """直近の音声認識で製品ログへ出た cue 診断（番号→時刻・時刻の出所・フラグ）。本文は含まれない。"""
    lines: list[str] = []
    for name in ("app.log.5", "app.log.4", "app.log.3", "app.log.2", "app.log.1", "app.log"):
        path = log_dir / name
        if path.is_file():
            lines += path.read_text(encoding="utf-8", errors="replace").splitlines()
    summary = f"音声認識 segment={segment_id} "
    last = max((i for i, line in enumerate(lines) if summary in line), default=None)
    if last is None:
        return {}
    pattern = re.compile(rf"音声cue診断 segment={re.escape(segment_id)} #(\d+) (\d+)-(\d+) (\S+) (\S+)")
    found: dict[int, dict] = {}
    for line in lines[last:]:
        match = pattern.search(line)
        if match:
            found[int(match.group(1))] = {
                "start_ms": int(match.group(2)), "end_ms": int(match.group(3)),
                "timing_source": match.group(4), "quality_flags": match.group(5).split(","),
            }
    return found


def baseline_cues(srt_cues: list[dict], diagnostics: dict[int, dict]) -> tuple[list[dict], bool]:
    """付帯情報を持たない保存結果の cue へログの診断を添える。診断に無い cue は語時刻と対応できたとみなす。

    診断の番号と時刻が cue と食い違う場合は別の世代なので使わず、時刻の出所を unknown にする。
    """
    usable = bool(diagnostics) and all(
        1 <= number <= len(srt_cues)
        and (srt_cues[number - 1]["start_ms"], srt_cues[number - 1]["end_ms"]) == (item["start_ms"], item["end_ms"])
        for number, item in diagnostics.items()
    )
    cues = []
    for number, cue in enumerate(srt_cues, 1):
        item = diagnostics.get(number) if usable else None
        cues.append({
            "start_ms": cue["start_ms"], "end_ms": cue["end_ms"], "text": cue["text"],
            "timing_source": item["timing_source"] if item else ("word_alignment" if usable else "unknown"),
            "quality_flags": item["quality_flags"] if item else [],
        })
    return cues, usable


# --- 音声と VAD ---------------------------------------------------------------

def read_frames(path: Path, start_ms: int, end_ms: int) -> bytes:
    with wave.open(str(path), "rb") as handle:
        total = handle.getnframes()
        first = min(total, max(0, start_ms * RATE // 1000))
        handle.setpos(first)
        return handle.readframes(max(0, min(total, end_ms * RATE // 1000) - first))


def write_wav(path: Path, frames: bytes) -> None:
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        handle.writeframes(frames)


def refine_chunks(
    base: list[tuple[int, int]], finer_levels: list[list[tuple[int, int]]],
) -> list[tuple[int, int]]:
    """窓に収まらない長い声の区間だけを、より厳しい基準の無音（0.3秒以上）で区切り直す。"""
    limit = WINDOW_MAX_MS - 2 * EDGE_MS
    refined = list(base)
    for finer in finer_levels:
        result: list[tuple[int, int]] = []
        for a, b in refined:
            parts = [(max(a, c), min(b, d)) for c, d in finer if min(b, d) > max(a, c)] if b - a > limit else []
            result += parts or [(a, b)]
        refined = result
    return refined


def vad_chunks(wav: Path) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """(声の区間, 窓の区切りに使う区間)。ミリ秒。方式どうしの比較に使う cue には依存しない。

    BGMや掛け合いでは0.3秒の無音が20秒以上現れないことがあるため、長い区間は声らしさの低い所でも区切る。
    声なし窓の判定には、区切り直す前の区間を使う。
    """
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    from live_recorder_windows.speech_worker import _load_wav_float32

    audio = _load_wav_float32(wav)

    def detect(threshold: float, neg_threshold: float | None) -> list[tuple[int, int]]:
        options = VadOptions(
            threshold=threshold, neg_threshold=neg_threshold, min_speech_duration_ms=0,
            min_silence_duration_ms=SILENCE_MS, speech_pad_ms=0,
        )
        return [(c["start"] * 1000 // RATE, c["end"] * 1000 // RATE) for c in get_speech_timestamps(audio, options)]

    base = detect(0.5, None)
    return base, refine_chunks(base, [detect(0.8, 0.65), detect(0.95, 0.85)])


def candidate_windows(
    chunks: list[tuple[int, int]], clip_ms: int, voiced_chunks: list[tuple[int, int]] | None = None,
) -> tuple[list[tuple[int, int, bool]], int]:
    """(開始, 終了, 声あり) の重ならない候補窓と、窓にできなかった声の長さを返す。

    声のある窓は4秒に達するまで近い声を足し、足りなければ周囲の無音へ広げる。
    声のない窓は、声の区間（voiced_chunks）が無い長い所から作る（幻覚と聞き逃しの確認用）。
    """
    windows: list[tuple[int, int, bool]] = []
    uncovered = 0
    previous_end = 0  # 直前の窓の終端
    index = 0
    while index < len(chunks):
        last = index
        first_start = chunks[index][0]
        while (
            last + 1 < len(chunks)
            and chunks[last][1] - first_start < WINDOW_MIN_MS - 2 * EDGE_MS
            and chunks[last + 1][1] - first_start <= WINDOW_MAX_MS - 2 * EDGE_MS
            and chunks[last + 1][0] - chunks[last][1] < 2_000
        ):
            last += 1
        start = max(0, first_start - EDGE_MS)
        end = min(clip_ms, chunks[last][1] + EDGE_MS)
        if end - start < WINDOW_MIN_MS:
            low = max(previous_end, chunks[index - 1][1] + EDGE_MS if index else 0)
            high = chunks[last + 1][0] - EDGE_MS if last + 1 < len(chunks) else clip_ms
            need = WINDOW_MIN_MS - (end - start)
            left = min(need // 2, start - low)
            right = min(need - left, high - end)
            left = min(need - right, start - low)
            start, end = start - left, end + right
        if WINDOW_MIN_MS <= end - start <= WINDOW_MAX_MS and start >= previous_end:
            windows.append((start, end, True))
            previous_end = end
        else:
            uncovered += sum(b - a for a, b in chunks[index:last + 1])
        index = last + 1

    voice = chunks if voiced_chunks is None else voiced_chunks
    occupied = sorted([(a - SILENCE_MS, b + SILENCE_MS) for a, b in voice] + [(a, b) for a, b, _ in windows])
    cursor = 0
    for a, b in [*occupied, (clip_ms, clip_ms)]:
        gap = a - cursor
        if gap >= WINDOW_MIN_MS:
            count = max(1, gap // VOICELESS_MAX_MS)
            size = min(VOICELESS_MAX_MS, gap // count)
            for step in range(count):
                start = cursor + step * (gap // count)
                windows.append((start, start + size, False))
        cursor = max(cursor, b)
    return sorted(windows), uncovered


def clip_starts(duration_ms: int) -> list[tuple[int, int]]:
    """約10分の連続区間を2〜3か所。長い録画は後半を厚くする（既存ラベルは前半に偏る）。"""
    if duration_ms <= CLIP_MS:
        return [(0, duration_ms)]
    if duration_ms < 2 * CLIP_MS:
        half = duration_ms // 2
        return [(0, half), (half, duration_ms)]
    fractions = (0.1, 0.55, 0.9) if duration_ms >= 35 * 60_000 else (0.0, 1.0)
    spans: list[tuple[int, int]] = []
    for fraction in fractions:
        start = round((duration_ms - CLIP_MS) * fraction / 1000) * 1000
        if spans:
            start = max(start, spans[-1][1])
        spans.append((start, min(duration_ms, start + CLIP_MS)))
    return spans


# --- 層別抽出 -----------------------------------------------------------------

def window_features(start_ms: int, end_ms: int, voiced: bool, cues: list[dict], events: list[dict]) -> list[str]:
    """窓に当てはまる性質（複数）。層はこのうち優先順で最初の1つ。"""
    inside = [cue for cue in cues if inside_window(cue, start_ms, end_ms)]
    features: list[str] = []
    if not voiced:
        features.append("voiceless")
    elif not inside:
        features.append("no_cue")
    overlapped = any(
        overlap_ms(a["start_ms"], a["end_ms"], b["start_ms"], b["end_ms"]) > 0
        for i, a in enumerate(inside) for b in inside[i + 1:]
    )
    if overlapped or any({"overlap", "high_no_speech"} & set(cue["quality_flags"]) for cue in inside):
        features.append("overlap_nospeech")
    by_speaker: dict[str, int] = {}
    for event in events:
        if inside_window(event, start_ms, end_ms):
            group = speaker_group(event)
            by_speaker[group] = by_speaker.get(group, 0) + event["end_ms"] - event["start_ms"]
    if by_speaker and max(by_speaker, key=by_speaker.get) != "T01":
        features.append("speaker_unk")
    if any(cue["end_ms"] - cue["start_ms"] < SHORT_MS for cue in inside):
        features.append("short")
    if any(cue["timing_source"] == "segment" or _UNALIGNED_FLAGS & set(cue["quality_flags"]) for cue in inside):
        features.append("unaligned")
    return features


def stratum_of(features: list[str]) -> str:
    return next((name for name in STRATA if name in features), "plain")


def allocate(population: dict[str, int], quota: int) -> dict[str, int]:
    """空でない層へ最低1窓。声なしは約12%、残りは母数の平方根×重視度で配る。"""
    present = [name for name in STRATA if population.get(name)]
    quota = min(quota, sum(population.values()))
    if quota < len(present):
        raise SystemExit(f"窓数 {quota} が層の数 {len(present)} より少なく、重みを付けられません")
    allocation = {name: 1 for name in present}
    if "voiceless" in allocation:
        share = max(1, round(quota * VOICELESS_SHARE))
        allocation["voiceless"] = min(population["voiceless"], share, quota - len(present) + 1)
    while sum(allocation.values()) < quota:
        open_strata = [n for n in present if n != "voiceless" and allocation[n] < population[n]]
        if not open_strata:
            open_strata = [n for n in present if allocation[n] < population[n]]
        best = max(open_strata, key=lambda n: BOOST.get(n, 1.0) * math.sqrt(population[n]) / allocation[n])
        allocation[best] += 1
    return allocation


def sample_windows(candidates: list[dict], quota: int, rng: random.Random) -> tuple[list[dict], dict, dict]:
    """層ごとに時刻順の系統抽出（時間に散らす）。重み＝層の母数÷抽出数。"""
    by_stratum: dict[str, list[dict]] = {}
    for item in sorted(candidates, key=lambda c: c["start_ms"]):
        by_stratum.setdefault(item["stratum"], []).append(item)
    population = {name: len(items) for name, items in by_stratum.items()}
    allocation = allocate(population, quota)
    chosen: list[dict] = []
    for name, count in allocation.items():
        items = by_stratum[name]
        step = len(items) / count
        offset = rng.random() * step
        for k in range(count):
            picked = items[min(len(items) - 1, int(offset + k * step))]
            chosen.append({**picked, "weight": round(len(items) / count, 4)})
    return sorted(chosen, key=lambda c: c["start_ms"]), population, allocation


def mark_boundary(windows: list[dict], count: int, rng: random.Random) -> None:
    """境界クリック（段3）を付ける窓を、声のある窓から無作為に選ぶ。"""
    eligible = [w for w in windows if "voiceless" not in w["features"]]
    chosen = {w["id"] for w in rng.sample(eligible, min(count, len(eligible)))}
    for window in windows:
        window["boundary"] = window["id"] in chosen


# --- 既存ラベルの対応づけ ------------------------------------------------------

def _clock_ms(value: str) -> int:
    seconds = 0.0
    for part in value.strip().split(":"):
        seconds = seconds * 60 + float(part)
    return round(seconds * 1000)


def match_quote(quote: str, at_ms: int, cues: list[dict]) -> tuple[int, int] | None:
    """時刻±5秒で、記号と空白を除いた部分一致か類似度0.6以上の cue（連続3個まで）を探す。"""
    wanted = normalize(quote)
    if not wanted:
        return None
    ordered = sorted(cues, key=lambda c: (c["start_ms"], c["end_ms"]))
    best: tuple[tuple, int, int] | None = None
    for i, first in enumerate(ordered):
        if first["start_ms"] > at_ms + 5_000:
            break
        if not (abs(first["start_ms"] - at_ms) <= 5_000 or first["start_ms"] <= at_ms <= first["end_ms"]):
            continue
        for size in (1, 2, 3):
            group = ordered[i:i + size]
            if len(group) < size:
                break
            text = normalize("".join(c["text"] for c in group))
            if not text:
                continue
            contains = wanted in text or (len(text) >= 4 and text in wanted)
            score = difflib.SequenceMatcher(None, wanted, text, autojunk=False).ratio()
            if not contains and score < 0.6:
                continue
            rank = (wanted in text, score, -size, -abs(first["start_ms"] - at_ms))
            if best is None or rank > best[0]:
                best = (rank, first["start_ms"], max(c["end_ms"] for c in group))
    return (best[1], best[2]) if best else None


def build_regression(sheet: Path, recording: str, cues: list[dict]) -> tuple[list[dict], list[str]]:
    """利用者が試聴して判定した引用を、現行の音声SRTの時刻へ固定する（回帰確認用。推定には使わない）。"""
    with sheet.open(encoding="utf-8-sig", newline="") as fp:
        reader = csv.DictReader(fp)
        columns = {key: next((c for c in reader.fieldnames or () if c.startswith(prefix)), None) for key, prefix in (
            ("quote", "引用"), ("text_ok", "本文ほぼ正しい"), ("speaker", "話者"),
        )}
        if not all(columns.values()):
            raise SystemExit(f"判定シートの列が想定と違います: {sheet}")
        rows = [row for row in reader if row.get("録画") == recording]
    matched: list[dict] = []
    unmatched: list[str] = []
    for row in rows:
        span = match_quote(row[columns["quote"]], _clock_ms(row["時刻"]), cues)
        if span is None:
            unmatched.append(row["id"])
            continue
        matched.append({
            "id": row["id"], "recording": recording, "start_ms": span[0], "end_ms": span[1],
            "quote": row[columns["quote"]], "text_ok": row[columns["text_ok"]].strip().upper() == "Y",
            "speaker": {"配信者": "T", "同席者": "O"}.get(row[columns["speaker"]].strip()),
        })
    return matched, unmatched


# --- kit ----------------------------------------------------------------------

def _generation(segment: dict) -> str:
    return str(segment["transcript_generation"])


def transcript_baseline(segment: dict, log_dir: Path) -> tuple[list[dict], bytes, bool]:
    """確定発話から (比較用の cue, 手動出力と同じ内容のSRT, 時刻の出所の有無) を作る。"""
    duration_ms = int(segment["duration_ms"])
    published = list(_published_speech_cues(read_transcript(segment), duration_ms))
    if all("timing_source" in cue for cue in published):
        cues, diagnosed = [{
            "start_ms": cue["start_ms"], "end_ms": cue["end_ms"], "text": cue["text"],
            "timing_source": cue["timing_source"], "quality_flags": list(cue.get("quality_flags") or ()),
        } for cue in published], True
    else:
        cues, diagnosed = baseline_cues(published, log_cue_diagnostics(log_dir, segment["id"]))
    return cues, render_speech_srt(published, duration_ms), diagnosed


def copy_baseline(segment: dict, name: str, baseline_dir: Path, log_dir: Path) -> tuple[list, list, str, bool]:
    """現行の出力を控える（方式A・比較の基準。公開物は読むだけ）。(cue, 拡張ASSの発話, 状態, 診断の有無)。"""
    cues, srt, diagnosed = transcript_baseline(segment, log_dir)
    (baseline_dir / f"{name}_speech.srt").write_bytes(srt)
    _write_json(baseline_dir / f"{name}_cues.json", {"cues": cues})
    events: list[dict] = []
    state = "none"
    extended = segment.get("ass_path") if segment.get("ass_kind") == "extended" else None
    if extended and Path(extended).is_file():
        shutil.copyfile(extended, baseline_dir / f"{name}_extended.ass")
        parsed = parse_extended_ass(Path(extended).read_text(encoding="utf-8-sig"))
        events = [e for e in parsed["events"] if e["kind"] == "speech"]
        state = "current" if parsed["header"].get("speech_generation") == _generation(segment) else "stale"
    return cues, events, state, diagnosed


def clip_candidates(
    name: str, clip: dict, clip_path: Path, cues: list[dict], events: list[dict],
) -> tuple[list[dict], int, int]:
    """切り出し1本の候補窓。(候補, 窓にできなかった声のms, 声のms)。"""
    offset = clip["start_ms"]
    base, chunks = vad_chunks(clip_path)
    found, missed = candidate_windows(chunks, clip["end_ms"] - offset, base)
    candidates = []
    for a, b, voiced in found:
        features = window_features(offset + a, offset + b, voiced, cues, events)
        if voiced and any(c < edge < d for edge in (a, b) for c, d in base):
            features.append("soft_edge")  # 声らしさの低い所で区切った窓
        candidates.append({
            "id": f"{name}-{offset + a:08d}", "recording": name, "clip": clip["id"],
            "start_ms": offset + a, "end_ms": offset + b,
            "features": features, "stratum": stratum_of(features),
        })
    return candidates, missed, sum(b - a for a, b in chunks)


def extend_sample(
    candidates: list[dict], existing: list[dict], quota: int, rng: random.Random,
) -> tuple[list[dict], dict]:
    """固定済みの窓を残し、同じ層の未抽出の候補から系統抽出で足す。重みは合計の抽出数で付け直す。"""
    by_stratum: dict[str, list[dict]] = {}
    for item in sorted(candidates, key=lambda c: c["start_ms"]):
        by_stratum.setdefault(item["stratum"], []).append(item)
    allocation = allocate({n: len(v) for n, v in by_stratum.items()}, quota)
    taken = {w["id"] for w in existing}
    added: list[dict] = []
    for name, count in allocation.items():
        kept = [w for w in existing if w["stratum"] == name]
        rest = [c for c in by_stratum[name] if c["id"] not in taken]
        extra = count - len(kept)
        if extra < 0:
            raise SystemExit(f"層 {name} は固定済みの窓数が新しい配分を超えます")
        step = len(rest) / extra if extra else 0
        offset = rng.random() * step
        added += [dict(rest[min(len(rest) - 1, int(offset + k * step))]) for k in range(extra)]
        for window in kept + added:
            if window["stratum"] == name:
                window["weight"] = round(len(by_stratum[name]) / count, 4)
    return sorted(added, key=lambda c: c["start_ms"]), allocation


def expand_kit(out: Path, name: str, *, quota: int, boundary: int | None = None) -> dict:
    """録画の評価窓を quota 個まで増やす。固定済みの窓のIDと時刻（付けたラベル）は変えない。

    層は固定時と同じでなければならないので、現行出力を控え直す（refresh）前の控えから作り直して照合する。
    """
    kit = load_kit(out)
    recording = kit["recordings"].get(name)
    if recording is None:
        raise SystemExit(f"{name} の評価窓がありません")
    if recording.get("refreshed"):
        raise SystemExit("控えを更新した後は層を再現できないため、窓を増やせません")
    baseline = out / "baseline"
    cues = json.loads((baseline / f"{name}_cues.json").read_text(encoding="utf-8"))["cues"]
    events: list[dict] = []
    if recording["extended"] != "none":  # 固定時に無かった拡張ASSは層に使っていない
        parsed = parse_extended_ass((baseline / f"{name}_extended.ass").read_text(encoding="utf-8-sig"))
        events = [e for e in parsed["events"] if e["kind"] == "speech"]
    candidates = [c for clip in recording["clips"]
                  for c in clip_candidates(name, clip, out / clip["audio"], cues, events)[0]]
    existing = [w for w in kit["windows"] if w["recording"] == name]
    population: dict[str, int] = {}
    for item in candidates:
        population[item["stratum"]] = population.get(item["stratum"], 0) + 1
    by_id = {c["id"]: c for c in candidates}
    if population != recording["population"] or any(
        w["id"] not in by_id or (w["stratum"], w["end_ms"]) != (by_id[w["id"]]["stratum"], by_id[w["id"]]["end_ms"])
        for w in existing
    ):
        raise SystemExit("固定時の候補窓を再現できません。控えや音声が変わっています")
    if quota <= len(existing):
        raise SystemExit(f"{name} は固定済みが{len(existing)}窓です")
    rng = random.Random(f"{recording['seed']}:{name}:{quota}")
    added, allocation = extend_sample(candidates, existing, quota, rng)
    marked = sum(w["boundary"] for w in existing)
    mark_boundary(added, round(len(added) * marked / len(existing)) if boundary is None else boundary, rng)
    for window in added:
        window["split"] = recording["split"]
    recording["allocation"] = allocation
    kit["windows"] += added
    _write_json(out / "windows.json", kit)
    return {
        "recording": name, "windows": len(existing) + len(added), "added": len(added),
        "boundary": marked + sum(w["boundary"] for w in added), "allocation": allocation,
    }


def refresh_baseline(out: Path, name: str, *, db: Path, log_dir: Path) -> dict:
    """利用者が字幕を作り直したとき、控えを現行出力へ置き換える。窓・重み・ラベルは変えない。

    最初の控えは `baseline-sampled/` に残す（層を決めた根拠）。
    """
    kit = load_kit(out)
    recording = kit["recordings"].get(name)
    if recording is None:
        raise SystemExit(f"{name} の評価窓がありません")
    segment = read_segment(db, recording["segment_id"])
    baseline, sampled = out / "baseline", out / "baseline-sampled"
    sampled.mkdir(exist_ok=True)
    for path in baseline.glob(f"{name}_*"):
        if not (sampled / path.name).exists():
            shutil.copyfile(path, sampled / path.name)
    _cues, _events, state, diagnosed = copy_baseline(segment, name, baseline, log_dir)
    recording.update(
        refreshed=True, speech_source="transcript", speech_generation=_generation(segment), extended_now=state,
        cue_diagnostics=diagnosed)
    _write_json(out / "windows.json", kit)
    return {"recording": name, "extended": state, "cue_diagnostics": diagnosed}

def load_kit(out: Path) -> dict:
    path = out / "windows.json"
    if not path.is_file():
        return {"version": 1, "recordings": {}, "windows": []}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, value) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def run_kit(
    out: Path, name: str, segment_id: str, *, quota: int, split: str, boundary: int | None, db: Path, log_dir: Path,
    ffmpeg_bin: str, judge_sheet: Path | None, seed: int, label: str | None = None,
) -> dict:
    """録画1本ぶんの切り出し・評価窓・現行出力の控えを追加する。固定済みの窓は作り直さない。"""
    from live_recorder_windows.media import MediaTools

    if not re.fullmatch(r"[a-z0-9]{1,16}", name):
        raise SystemExit("録画名は英小文字と数字の16文字以内です")
    kit = load_kit(out)
    if name in kit["recordings"]:
        raise SystemExit(f"{name} の評価窓は固定済みです。作り直す場合は別の出力先を指定してください")
    segment = read_segment(db, segment_id)
    source = Path(segment["path"])
    duration_ms = int(segment["duration_ms"])
    audio_dir, baseline_dir = out / "audio", out / "baseline"
    audio_dir.mkdir(parents=True, exist_ok=True)
    baseline_dir.mkdir(parents=True, exist_ok=True)

    cues, events, extended_state, diagnosed = copy_baseline(segment, name, baseline_dir, log_dir)
    generation = _generation(segment)

    tools = MediaTools.resolve(ffmpeg_bin)
    width, height, _has_audio = tools.probe_geometry(source, 30.0)
    clips: list[dict] = []
    candidates: list[dict] = []
    uncovered = voiced_ms = 0
    with tempfile.TemporaryDirectory(dir=out, prefix=".kit-") as temporary:
        full = Path(temporary) / "full.wav"
        tools.extract_wav(source, full, 1800.0)  # 製品の音声認識と同じ時刻基準
        for number, (start_ms, end_ms) in enumerate(clip_starts(duration_ms), 1):
            clip_id = f"{name}_c{number}"
            clip_path = audio_dir / f"{clip_id}.wav"
            write_wav(clip_path, read_frames(full, start_ms, end_ms))
            clips.append({"id": clip_id, "start_ms": start_ms, "end_ms": end_ms, "audio": f"audio/{clip_id}.wav"})
            found, missed, voiced = clip_candidates(name, clips[-1], clip_path, cues, events)
            candidates += found
            voiced_ms += voiced
            uncovered += missed

    rng = random.Random(f"{seed}:{name}")
    chosen, population, allocation = sample_windows(candidates, quota, rng)
    mark_boundary(chosen, round(len(chosen) / 4) if boundary is None else boundary, rng)
    for window in chosen:
        window["split"] = split
    # 別のキットでも録画の呼び名を通しで揃えられるよう、明示した表示名を優先する。
    label = label or f"録画{chr(ord('A') + len(kit['recordings']))}"
    kit["recordings"][name] = {
        "label": label, "segment_id": segment["id"], "source_name": source.stem, "split": split,
        "duration_ms": duration_ms,
        "width": width, "height": height, "speech_source": "transcript", "speech_generation": generation,
        "extended": extended_state,
        "cue_diagnostics": diagnosed, "seed": seed, "clips": clips,
        "population": population, "allocation": allocation,
        "voiced_ms": voiced_ms, "uncovered_voiced_ms": uncovered,
    }
    kit["windows"] += chosen
    _write_json(out / "windows.json", kit)

    regression_report = None
    if judge_sheet is not None:
        matched, unmatched = build_regression(judge_sheet, name, cues)
        if matched or unmatched:
            path = out / "regression.json"
            existing = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
            _write_json(path, [r for r in existing if r["recording"] != name] + matched)
            regression_report = {"matched": len(matched), "unmatched": unmatched}
    return {
        "recording": name, "label": label, "windows": len(chosen), "boundary": sum(w["boundary"] for w in chosen),
        "population": population, "allocation": allocation, "extended": extended_state,
        "cue_diagnostics": diagnosed, "uncovered_voiced_share": round(uncovered / voiced_ms, 4) if voiced_ms else None,
        "window_seconds": round(sum(w["end_ms"] - w["start_ms"] for w in chosen) / 1000, 1),
        "regression": regression_report,
    }
