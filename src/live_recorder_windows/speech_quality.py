"""音声cueの語時刻補正と品質フラグ（本文は変えない。除外フィルタは行わない）。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_MAX_COMPRESSION_RATIO = 2.4
_MIN_AVG_LOGPROB = -1.0
_MIN_REPEAT_CHARS = 12
_REPEAT_WINDOW = 30.0
_MIN_LOOP_UNIT = 4
_LONG_SPAN = 30.0
_HIGH_NO_SPEECH = 0.6
_CLAUSE_SPLIT = re.compile(r"[。．.！!？?、,，]+")
_SEPARATORS = re.compile(r"[\s\u3000。．.！!？?、,，・…]+")
# これ以上空いた語は、同じ発話の塊に入れない。
_SPOKEN_GAP = 1.0
# 境界の丸めで区間の外に出た語は、内側にあるものとして扱う。
_SEGMENT_EDGE = 0.05

# 無音で出やすい定型句。本文全体がこの句だけのときフラグを付ける。削除はしない。
_HALLUCINATIONS = frozenset({
    "ご視聴ありがとうございました",
    "ご視聴ありがとうございます",
    "チャンネル登録よろしくお願いします",
    "thanksforwatching",
})


@dataclass(frozen=True)
class SpeechWord:
    raw: str
    start: float
    end: float

    @property
    def text(self) -> str:
        return self.raw.strip()


@dataclass(frozen=True)
class SpeechCue:
    start: float
    end: float
    text: str
    compression_ratio: float = 0.0
    avg_logprob: float = 0.0
    no_speech_prob: float = 0.0


def collect_speech_words(raw_words) -> tuple[SpeechWord, ...]:
    """faster-whisper の語時刻を、空の語と逆転を除いて取り出す。"""
    collected: list[SpeechWord] = []
    for word in raw_words or ():
        raw = str(getattr(word, "word", "") or "")
        if not raw.strip():
            continue
        try:
            start = float(word.start)
            end = float(word.end)
        except (TypeError, ValueError, AttributeError):
            continue
        if end <= start:
            continue
        collected.append(SpeechWord(raw, start, end))
    return tuple(collected)


def refine_cue_times(cues: list[SpeechCue], words: tuple[SpeechWord, ...]) -> list[dict]:
    """本文の先頭と末尾に合う一塊の語へ開始と終了だけを寄せる。文章は変えない。"""
    ordered = tuple(sorted(words, key=lambda word: (word.start, word.end)))
    previous: str | None = None
    previous_end = 0.0
    refined: list[dict] = []
    for cue in cues:
        text = cue.text.strip()
        if not text or cue.end <= cue.start:
            continue
        start, end, source = cue.start, cue.end, "segment"
        span = _refine_span(cue, ordered) if ordered else None
        if span is not None:
            start, end = span
            source = "word_alignment"
        start_ms, end_ms = _ms_pair(start, end)
        raw_start_ms, raw_end_ms = _ms_pair(cue.start, cue.end)
        flags = _quality_flags(text, start, end, cue, previous, previous_end)
        previous = text
        previous_end = end
        refined.append({
            "start_ms": start_ms,
            "end_ms": end_ms,
            "raw_start_ms": raw_start_ms,
            "raw_end_ms": raw_end_ms,
            "text": text,
            "timing_source": source,
            "avg_logprob": cue.avg_logprob,
            "compression_ratio": cue.compression_ratio,
            "no_speech_prob": cue.no_speech_prob,
            "quality_flags": flags,
        })
    return refined


def quality_counts(cues: list[dict]) -> dict[str, int]:
    """診断用の件数。本文は含めない。"""
    counts: dict[str, int] = {}
    for cue in cues:
        if cue.get("timing_source") == "word_alignment":
            counts["word_alignment"] = counts.get("word_alignment", 0) + 1
        for flag in cue.get("quality_flags") or ():
            if isinstance(flag, str) and flag:
                counts[flag] = counts.get(flag, 0) + 1
    return counts


def _refine_span(cue: SpeechCue, words: tuple[SpeechWord, ...]) -> tuple[float, float] | None:
    inside = [
        word for word in words
        if word.text and word.start >= cue.start - _SEGMENT_EDGE and word.end <= cue.end + _SEGMENT_EDGE
    ]
    span = _aligned_span(cue.text, inside)
    if span is None:
        return None
    start, end = span
    if start < cue.start - _SEGMENT_EDGE or end > cue.end + _SEGMENT_EDGE or end <= start:
        return None
    return start, end


def _aligned_span(text: str, words: list[SpeechWord]) -> tuple[float, float] | None:
    compact = _normalize(text)
    if not compact:
        return None
    for run in _dense_runs(words):
        covered = _cover(compact, run)
        if covered is not None:
            return covered
    return None


def _dense_runs(words: list[SpeechWord]) -> list[list[SpeechWord]]:
    if not words:
        return []
    runs: list[list[SpeechWord]] = [[words[0]]]
    for word in words[1:]:
        if word.start - runs[-1][-1].end >= _SPOKEN_GAP:
            runs.append([word])
        else:
            runs[-1].append(word)
    return runs


def _cover(compact: str, run: list[SpeechWord]) -> tuple[float, float] | None:
    """正規化した本文の先頭から末尾までを、この塊が順に覆うときだけ時刻を返す。"""
    pos = 0
    used: list[SpeechWord] = []
    for word in run:
        token = _normalize(word.text)
        if not token:
            continue
        if pos == len(compact):
            break
        if compact.startswith(token, pos):
            used.append(word)
            pos += len(token)
            continue
        if not used:
            continue
        return None
    if not used or pos != len(compact):
        return None
    return used[0].start, used[-1].end


def _quality_flags(
    text: str, start: float, end: float, cue: SpeechCue, previous: str | None, previous_end: float,
) -> list[str]:
    flags: list[str] = []
    if cue.compression_ratio > _MAX_COMPRESSION_RATIO:
        flags.append("high_compression")
    if cue.avg_logprob < _MIN_AVG_LOGPROB:
        flags.append("low_logprob")
    if not _has_lexical(text):
        flags.append("no_lexical")
    if _normalize(text) in _HALLUCINATIONS:
        flags.append("stock_phrase")
    if _clause_repeats(text):
        flags.append("repeated_clause")
    if _char_loop(text):
        flags.append("char_loop")
    if (
        previous == text
        and len(text) >= _MIN_REPEAT_CHARS
        and start - previous_end < _REPEAT_WINDOW
    ):
        flags.append("repeat_cue")
    if end - start > _LONG_SPAN:
        flags.append("long_span")
    if cue.no_speech_prob >= _HIGH_NO_SPEECH:
        flags.append("high_no_speech")
    return flags


def _has_lexical(text: str) -> bool:
    return any(unicodedata.category(ch)[0] in {"L", "N"} for ch in text)


def _normalize(text: str) -> str:
    return _SEPARATORS.sub("", text).casefold()


def _clause_repeats(text: str) -> bool:
    parts = [part.strip() for part in _CLAUSE_SPLIT.split(text) if part.strip()]
    return len(parts) >= 3 and all(part == parts[0] for part in parts)


def _char_loop(text: str) -> bool:
    compact = _SEPARATORS.sub("", text)
    if len(compact) < _MIN_LOOP_UNIT * 3:
        return False
    limit = len(compact) // 3
    for size in range(_MIN_LOOP_UNIT, limit + 1):
        if len(compact) % size:
            continue
        unit = compact[:size]
        if unit * (len(compact) // size) == compact:
            return True
    return False


def _ms_pair(start: float, end: float) -> tuple[int, int]:
    start_ms = int(round(start * 1000))
    end_ms = int(round(end * 1000))
    if end > start and end_ms <= start_ms:
        end_ms = start_ms + 1
    return start_ms, end_ms
