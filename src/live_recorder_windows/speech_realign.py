"""音声字幕の cue の時刻だけを、Cohere 2.0 の強制整列で付け直す純粋な処理（#subtitle-alignment）。

本文と cue の区切りは変えない。PyTorch を使う推論は別実行環境（`align-env`）の `align_worker` が行い、
ここは標準ライブラリだけで、区間への本文の振り分け・文字の時刻・cue の開始と終了の付け直しを持つ。
評価の `scripts/speech_eval_realign.py`（prepare・chunk_texts・letter_times・retime）と同じ規則。
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from pathlib import Path

ALIGNER_LABEL = "cohere-2.0"
MIN_CUE_MS = 100
# 語を本文へ順に対応づけるとき、直前から離れてよい文字数の上限（これを超える語は対応できないとみなす）。
MAX_WORD_GAP = 20
# 整列する区間の最長（秒）。基本VADの区間を、評価と同じくこの長さで切る。
MAX_CHUNK_SECONDS = 30
# アプリ同梱の読取専用定義ディレクトリ（pyproject.toml / uv.lock）。
ENV_ROOT = Path(__file__).resolve().parents[2] / "align-env"


def definition_dir() -> Path:
    """`align-env` の定義（pyproject.toml / uv.lock）を置く読取専用ディレクトリ。"""
    return ENV_ROOT


def lock_sha256(def_dir: Path | None = None) -> str | None:
    """`align-env/uv.lock` の SHA-256 を返す。ファイルが無いときは None。"""
    lock_file = (def_dir or ENV_ROOT) / "uv.lock"
    if not lock_file.is_file():
        return None
    try:
        return hashlib.sha256(lock_file.read_bytes()).hexdigest().lower()
    except OSError:
        return None


def runtime_dir(data_dir: Path) -> Path:
    """書込可能な data_dir 配下の `align-env` 実体ディレクトリ。"""
    return Path(data_dir) / "runtimes" / "align-env"


def legacy_align_python() -> Path:
    """開発ツリー直下に手動作成した旧 `align-env` の Python（フォールバック用）。"""
    return ENV_ROOT / ".venv" / "Scripts" / "python.exe"


def read_runtime_manifest(data_dir: Path) -> dict | None:
    """`data_dir/runtimes/align-env/manifest.json` と実体 Python の存在を照合する。"""
    base = runtime_dir(data_dir)
    manifest_file = base / "manifest.json"
    if not manifest_file.is_file():
        return None
    try:
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("complete") is not True or data.get("component") != "align-env":
        return None
    py = base / ".venv" / "Scripts" / "python.exe"
    if not py.is_file():
        return None
    return data


def environment_source(data_dir: Path | None = None) -> str:
    """`align-env` の解決元を返す（managed / legacy / missing）。"""
    if data_dir is not None and read_runtime_manifest(data_dir) is not None:
        return "managed"
    if legacy_align_python().is_file():
        return "legacy"
    return "missing"


def align_python(data_dir: Path | None = None) -> Path:
    """別実行環境の Python を返す（`data_dir` 管理実体を優先し、未作成時のみ開発ツリー側へフォールバック）。"""
    if data_dir is not None:
        if read_runtime_manifest(data_dir) is not None:
            return runtime_dir(data_dir) / ".venv" / "Scripts" / "python.exe"
        if legacy_align_python().is_file():
            return legacy_align_python()
        return runtime_dir(data_dir) / ".venv" / "Scripts" / "python.exe"
    return legacy_align_python()


def environment_ready(data_dir: Path | None = None) -> bool:
    """整列用の別実行環境が利用可能かを返す。"""
    if data_dir is not None:
        return environment_source(data_dir) != "missing"
    return legacy_align_python().is_file()


def letters(text: str) -> str:
    """文字と数字だけを NFKC・大小無視で並べる（整列の語と本文を突き合わせる単位）。"""
    folded = unicodedata.normalize("NFKC", text).casefold()
    return "".join(c for c in folded if unicodedata.category(c)[0] in "LN")


def folded_length(text: str) -> int:
    # 1文字ずつではなく語単位で NFKC 正規化し、半角カナ＋濁点（ｶﾞ→ガ）の結合ずれを防ぐ。
    return len(letters(text))


def nearest_chunk(middle: float, chunks: list[list[float]]) -> int:
    return min(range(len(chunks)), key=lambda i: max(chunks[i][0] - middle, middle - chunks[i][1], 0))


def cue_word_list(cue: dict) -> list[tuple[str, float, float]]:
    """cue の語 (語, 開始秒, 終了秒)。語を連結した本文が cue の本文と違うときは、cue 全体を1語にする。"""
    text = str(cue["text"])
    words = [(str(w[2]), int(w[0]) / 1000, int(w[1]) / 1000) for w in cue.get("words") or () if len(w) >= 3]
    if words and "".join(raw for raw, _a, _z in words).strip() == text:
        return words
    return [(text, int(cue["start_ms"]) / 1000, int(cue["end_ms"]) / 1000)]


def chunk_rows(cues: list[dict], chunks: list[list[float]]) -> list[dict]:
    """cue の本文を、語の中点が最も近い区間へ振り分ける。owners は本文の各文字（正規化後）がどの cue か。"""
    rows = [{"start": float(a), "end": float(b), "text": "", "words": [], "owners": []} for a, b in chunks]
    if not rows:
        return rows
    for number, cue in enumerate(cues):
        for word, start, end in cue_word_list(cue):
            row = rows[nearest_chunk((start + end) / 2, chunks)]
            row["text"] += word
            row["owners"] += [number] * folded_length(word)
    for row in rows:
        row["text"] = row["text"].strip()
    return rows


def letter_times(text: str, words: list) -> tuple[list[tuple[float, float] | None], int]:
    """本文の文字（正規化後）ごとの時刻と、本文に対応できなかった語の数。語内の文字の時刻は等分する。"""
    haystack = letters(text)
    times: list[tuple[float, float] | None] = [None] * len(haystack)
    cursor = missed = 0
    for word, start, end in words:
        needle = letters(word)
        found = haystack.find(needle, cursor) if needle else -1
        if found < 0 or found - cursor > MAX_WORD_GAP:
            missed += 1
            continue
        step = (float(end) - float(start)) / len(needle)
        for offset in range(len(needle)):
            times[found + offset] = (float(start) + step * offset, float(start) + step * (offset + 1))
        cursor = found + len(needle)
    return times, missed


def retime(cues: list[dict], rows: list[dict]) -> tuple[list[dict], dict]:
    """cue の本文と区切りは変えず、開始・終了だけを整列した文字の時刻にする。

    rows は `chunk_rows` の結果へ、整列の語 `words`（区間内の秒）を入れたもの。cue の先頭または末尾の文字に
    時刻が付かないとき（区間の整列が失敗した場合を含む）は、一部の文字だけで区間を不当に切り詰めないよう、
    その cue を現在の時刻のまま残す。"""
    slots: dict[int, list[tuple[float, float] | None]] = {}
    for row in rows:
        times, _missed = letter_times(row["text"], row.get("words") or [])
        low, high = row["start"], row["end"]
        for owner, time in zip(row["owners"], times):
            slots.setdefault(owner, []).append(
                None if time is None else tuple(min(max(low + t, low), high) for t in time),
            )
    result: list[dict] = []
    counts = {"cues": len(cues), "retimed": 0, "kept_current_time": 0, "floored_end": 0}
    for number, cue in enumerate(cues):
        cue_slots = slots.get(number)
        if not cue_slots or cue_slots[0] is None or cue_slots[-1] is None:
            counts["kept_current_time"] += 1
            result.append(cue)
            continue
        found = [item for item in cue_slots if item is not None]
        start = round(min(a for a, _z in found) * 1000)
        end = round(max(z for _a, z in found) * 1000)
        if end < start + MIN_CUE_MS:
            end = start + MIN_CUE_MS
            counts["floored_end"] += 1
        counts["retimed"] += 1
        retimed = {
            **cue, "start_ms": start, "end_ms": end, "timing_source": "word_alignment", "timing_aligner": ALIGNER_LABEL,
        }
        words = _aligned_words(cue, cue_slots, start, end)
        if words is not None:
            retimed["words"] = words
        result.append(retimed)
    return result, counts


def _aligned_words(cue: dict, slots: list, start: int, end: int) -> list[list] | None:
    """cue の語 `[開始ms, 終了ms, 語]` を、整列した文字の時刻で付け直す（語の文字の時刻の最小と最大）。

    語は cue の本文の文字へ、`letter_times` と同じく前から順に対応づける。語の文字に時刻が付かない語と、
    本文に対応できない語は、元の時刻を cue の範囲へ収めて残す。長さ0になる語は落とす。cue に語が無いときは None。"""
    original = cue.get("words")
    if not original:
        return None
    haystack = letters(str(cue["text"]))
    if len(haystack) != len(slots):
        return None
    result, cursor = [], 0
    for word in original:
        needle = letters(str(word[2]))
        found = haystack.find(needle, cursor) if needle else -1
        span = []
        if found >= 0 and found - cursor <= MAX_WORD_GAP:
            span = [item for item in slots[found:found + len(needle)] if item is not None]
            cursor = found + len(needle)
        if span:
            low, high = round(min(a for a, _z in span) * 1000), round(max(z for _a, z in span) * 1000)
        else:
            low, high = int(word[0]), int(word[1])
        low, high = min(max(low, start), end), min(max(high, start), end)
        if high > low:
            result.append([low, high, word[2]])
    return result