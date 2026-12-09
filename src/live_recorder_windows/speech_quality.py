"""音声cueの品質フィルタ、語時刻補正、および診断フラグ（採用本文は変えない）。"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace

_MAX_COMPRESSION_RATIO = 2.4
_MIN_AVG_LOGPROB = -1.0
_MIN_REPEAT_CHARS = 12
_REPEAT_WINDOW = 30.0
_MAX_SHORT_REPEAT_RUN = 4
_MIN_LOOP_UNIT = 4
_MAX_LOOP_UNIT = 20
_MIN_LOOP_REPEATS = 3
_MIN_LOOP_TOTAL_CHARS = 18
_LONG_SPAN = 30.0
_SPARSE_MIN_SECONDS = 8.0
_SPARSE_SECONDS_PER_CHAR = 1.5
_HIGH_NO_SPEECH = 0.6
_APPROX_MIN_CHARS = 8
_APPROX_MAX_SPAN = 4
_APPROX_MAX_DISTANCE = 2
_CLAUSE_SPLIT = re.compile(r"[。．.！!？?、,，]+")
_SEPARATORS = re.compile(r"[\s\u3000。．.！!？?、,，・…]+")
# これ以上空いた語は、同じ発話の塊に入れない。
_SPOKEN_GAP = 1.0
# 境界の丸めで区間の外に出た語は、内側にあるものとして扱う。
_SEGMENT_EDGE = 0.05
_WIDE_ALIGNMENT_EDGE = 3.0
_WIDE_ALIGNMENT_MIN_CHARS = 3
# 端や語の間にこれより長い空きがあるcueは、時刻を動かさずフラグだけ付ける。
_IDLE_GAP = 3.0

# 無音で出やすい定型句。本文全体がこの句だけのとき除外・フラグ対象にする。
_HALLUCINATIONS = frozenset({
    "thanksforwatching",
})

# 無音らしさが高い（no_speech_prob >= 0.6）ときだけ除外する定型句。実際の挨拶・反応を守るため、
# 無音確率が低いときは除外しない（拡張ASSの局所再認識は `extended_ass_audio._REASR_STOCK_PHRASES` で無条件に除外する）。
_CONDITIONAL_STOCK_PHRASES = frozenset({
    "ご視聴ありがとうございました",
    "ご視聴ありがとうございます",
    "チャンネル登録よろしくお願いします",
    "お疲れ様でした",
    "おつかれさまでした",
    "ありがとうございました",
    "ありがとうございます",
    "おやすみなさい",
    "おやすみです",
    "wwww",
    "www",
    "笑",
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
    avg_logprob: float | None = None
    no_speech_prob: float = 0.0
    # 本文の認識の何番目の区切りか。この区切りのトークンに当てた語時刻を words に持たせる。
    segment: int = -1
    words: tuple[SpeechWord, ...] = ()


def keep_stable(cues: list[SpeechCue]) -> tuple[list[SpeechCue], dict[str, int]]:
    """反復崩壊・無音定型句・無音低確信などの明らかな幻覚cueを除外し、理由別件数を返す。

    BGM重畳時の実発話を落とさないよう、avg_logprob < -1.0 単独では除外せず
    no_speech_prob >= 0.6 と複合したときだけ除外する。採用した本文は改変しない。
    """
    kept: list[SpeechCue] = []
    counts: dict[str, int] = {}
    previous: str | None = None
    previous_end = 0.0
    repeat_run = 0

    def _drop(reason: str) -> None:
        counts[reason] = counts.get(reason, 0) + 1

    for cue in cues:
        text = cue.text.strip()
        if not text or cue.end <= cue.start:
            continue
        if cue.compression_ratio > _MAX_COMPRESSION_RATIO:
            _drop("high_compression")
            continue
        if _low_logprob(cue.avg_logprob) and cue.no_speech_prob >= _HIGH_NO_SPEECH:
            _drop("low_logprob_no_speech")
            continue
        if not _has_lexical(text):
            _drop("no_lexical")
            continue
        if _normalize(text) in _HALLUCINATIONS:
            _drop("stock_phrase")
            continue
        if cue.no_speech_prob >= _HIGH_NO_SPEECH and _normalize(text) in _CONDITIONAL_STOCK_PHRASES:
            _drop("stock_phrase_no_speech")
            continue
        if _clause_repeats(text):
            _drop("repeated_clause")
            continue
        if _char_loop(text):
            _drop("char_loop")
            continue
        if previous == text and cue.start - previous_end < _REPEAT_WINDOW:
            repeat_run += 1
            previous_end = max(previous_end, cue.end)
            if len(text) >= _MIN_REPEAT_CHARS or repeat_run > _MAX_SHORT_REPEAT_RUN:
                _drop("repeat_cue")
                continue
        else:
            previous = text
            previous_end = cue.end
            repeat_run = 1
        kept.append(replace(cue, text=text))
    return kept, counts


def clamp_to_clip(start: float, end: float, clips: list[tuple[float, float]] | None) -> tuple[float, float] | None:
    """開始が属する声の区間へ収める。区間と区間の間で始まり次の区間へ重なる場合は次の区間へ収める。

    clips が None（区間に分けずに認識した）ときはそのまま返す。どの区間にも重ならなければ None。"""
    if not clips:
        return (start, end) if clips is None else None
    index = max(0, bisect_right(clips, start + _SEGMENT_EDGE, key=lambda clip: clip[0]) - 1)
    clip_start, clip_end = clips[index]
    clamped = (max(start, clip_start), min(end, clip_end))
    if clamped[1] > clamped[0]:
        return clamped
    if index + 1 < len(clips):
        next_start, next_end = clips[index + 1]
        clamped_next = (max(start, next_start), min(end, next_end))
        if clamped_next[1] > clamped_next[0]:
            return clamped_next
    return None


def _clip_of(start: float, clips: list[tuple[float, float]]) -> tuple[float, float]:
    """開始が属する声の区間（区間の開始で二分探索し、毎回の配列作成をしない）。clips は空でないこと。"""
    index = max(0, bisect_right(clips, start + _SEGMENT_EDGE, key=lambda clip: clip[0]) - 1)
    return clips[index]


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


def refine_cue_times(
    cues: list[SpeechCue], words: tuple[SpeechWord, ...], clips: list[tuple[float, float]] | None = None,
) -> list[dict]:
    """本文の先頭と末尾に合う一塊の語へ開始と終了だけを寄せる。文章は変えない。

    clips（声のある区間ごとに認識したときの区間）を渡すと、通常・拡大の探索とも cue が属する区間の語だけを使う。
    区間ごとの認識では本文と語が同じ区間から出るため、別の区間の語は必ず別の発話である。"""
    ordered = tuple(sorted(words, key=lambda word: (word.start, word.end)))
    cues = [cue for cue in cues if cue.text.strip() and cue.end > cue.start]
    alignments = _resolve_alignments(cues, ordered, clips or None)
    previous: str | None = None
    previous_end = 0.0
    refined: list[dict] = []
    for cue, (start, end, source, extra) in zip(cues, alignments):
        text = cue.text.strip()
        start_ms, end_ms = _ms_pair(start, end)
        raw_start_ms, raw_end_ms = _ms_pair(cue.start, cue.end)
        flags = _quality_flags(text, start, end, cue, previous, previous_end)
        if extra:
            flags.append(extra)
        if source == "segment" and end - start > _SPARSE_MIN_SECONDS:
            flags.append("unaligned_long")
        window_flag = _word_window_flag(start, end, ordered)
        if window_flag:
            flags.append(window_flag)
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
        if cue.words:
            refined[-1]["words"] = [[*_ms_pair(word.start, word.end), word.raw] for word in cue.words]
    _flag_overlaps(refined)
    return refined


def quality_counts(cues: list[dict]) -> dict[str, int]:
    """診断用の件数。本文は含めない。"""
    counts: dict[str, int] = {}
    for cue in cues:
        source = cue.get("timing_source")
        if source in {"word_alignment", "approximate_alignment", "wide_word_alignment"}:
            counts[source] = counts.get(source, 0) + 1
        for flag in cue.get("quality_flags") or ():
            if isinstance(flag, str) and flag and flag != source:
                counts[flag] = counts.get(flag, 0) + 1
    return counts


def _resolve_alignments(
    cues: list[SpeechCue], words: tuple[SpeechWord, ...], clips: list[tuple[float, float]] | None = None,
) -> list[tuple[float, float, str, str | None]]:
    """Keep established alignments and resolve wider matches together.

    With clips, every search window is cut to the clip the cue starts in."""
    bounds = [_clip_of(cue.start, clips) if clips else (float("-inf"), float("inf")) for cue in cues]
    resolved = [_select_alignment(cue, words, bound) for cue, bound in zip(cues, bounds)]
    fixed = [i for i, match in enumerate(resolved) if match[2] != "segment"]
    wider: dict[int, tuple[float, float]] = {}
    for index, cue in enumerate(cues):
        if resolved[index][3] != "alignment_miss":
            continue
        compact = _fold(cue.text, compat=True)
        if len(compact) < _WIDE_ALIGNMENT_MIN_CHARS:
            continue
        low, high = bounds[index]
        inside = _words_in_window(
            words, max(0.0, cue.start - _WIDE_ALIGNMENT_EDGE, low), min(cue.end + _WIDE_ALIGNMENT_EDGE, high),
        )
        matches = _unique_spans([
            span for run in _dense_runs(inside) for span in _covers(compact, run, compat=True)
            if span[1] > span[0]
        ])
        if len(matches) == 1:
            wider[index] = matches[0]
        elif len(matches) > 1:
            resolved[index] = (cue.start, cue.end, "segment", "ambiguous_alignment")

    # Use original chronology, including stable ordering for identical boundaries.
    order = sorted(range(len(cues)), key=lambda i: (cues[i].start, cues[i].end, i))
    rank = {index: position for position, index in enumerate(order)}

    def conflicts(i: int, a: tuple[float, float], j: int, b: tuple[float, float]) -> bool:
        return a[1] > b[0] if rank[i] < rank[j] else b[1] > a[0]

    rejected: set[int] = set()
    for i, span in wider.items():
        if any(conflicts(i, span, j, resolved[j][:2]) for j in fixed):
            rejected.add(i)
        for j, other in wider.items():
            if j > i and conflicts(i, span, j, other):
                rejected.update((i, j))
    for i, (start, end) in wider.items():
        if i in rejected:
            resolved[i] = (cues[i].start, cues[i].end, "segment", "alignment_conflict")
        else:
            resolved[i] = (start, end, "wide_word_alignment", "wide_word_alignment")
    return resolved


def _words_in_window(words: tuple[SpeechWord, ...], start: float, end: float) -> list[SpeechWord]:
    first = bisect_left(words, start, key=lambda word: word.start)
    last = bisect_right(words, end, key=lambda word: word.start)
    return [word for word in words[first:last] if word.text and word.end <= end]


def _select_alignment(
    cue: SpeechCue, words: tuple[SpeechWord, ...], bound: tuple[float, float] = (float("-inf"), float("inf")),
) -> tuple[float, float, str, str | None]:
    """完全一致、互換正規化、一箇所の近似の順。候補が複数なら寄せない。bound は探索してよい区間。"""
    if not words:
        return cue.start, cue.end, "segment", None
    inside = _words_in_window(words, max(cue.start - _SEGMENT_EDGE, bound[0]), min(cue.end + _SEGMENT_EDGE, bound[1]))
    runs = _dense_runs(inside)
    exact = _unique_spans(_exact_spans(cue, runs, compat=False))
    if len(exact) > 1:
        return cue.start, cue.end, "segment", "ambiguous_alignment"
    if len(exact) == 1:
        return exact[0][0], exact[0][1], "word_alignment", None
    folded = _unique_spans(_exact_spans(cue, runs, compat=True))
    if len(folded) > 1:
        return cue.start, cue.end, "segment", "ambiguous_alignment"
    if len(folded) == 1:
        return folded[0][0], folded[0][1], "word_alignment", None
    compact = _fold(cue.text, compat=True)
    if len(compact) >= _APPROX_MIN_CHARS:
        approximate = _unique_spans(_approximate_spans(compact, runs, cue))
        if len(approximate) > 1:
            return cue.start, cue.end, "segment", "ambiguous_alignment"
        if len(approximate) == 1:
            return approximate[0][0], approximate[0][1], "approximate_alignment", "approximate_alignment"
    return cue.start, cue.end, "segment", "alignment_miss"


def _exact_spans(cue: SpeechCue, runs: list[list[SpeechWord]], *, compat: bool) -> list[tuple[float, float]]:
    compact = _fold(cue.text, compat=compat)
    if not compact:
        return []
    found = []
    for run in runs:
        for span in _covers(compact, run, compat=compat):
            if _span_inside(cue, span):
                found.append(span)
    return found


def _approximate_spans(
    compact: str, runs: list[list[SpeechWord]], cue: SpeechCue,
) -> list[tuple[float, float]]:
    found = []
    for run in runs:
        pieces = [(word, _fold(word.text, compat=True)) for word in run]
        pieces = [(word, token) for word, token in pieces if token]
        for start in range(len(pieces)):
            for end in range(start + 1, len(pieces) + 1):
                tokens = "".join(token for _, token in pieces[start:end])
                if not _one_mismatch(compact, tokens):
                    continue
                span = (pieces[start][0].start, pieces[end - 1][0].end)
                if _span_inside(cue, span):
                    found.append(span)
    return found


def _unique_spans(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    unique: dict[tuple[int, int], tuple[float, float]] = {}
    for start, end in spans:
        unique[(int(round(start * 1000)), int(round(end * 1000)))] = (start, end)
    return list(unique.values())


def _span_inside(cue: SpeechCue, span: tuple[float, float]) -> bool:
    start, end = span
    return start >= cue.start - _SEGMENT_EDGE and end <= cue.end + _SEGMENT_EDGE and end > start


def _one_mismatch(cue: str, tokens: str) -> bool:
    """完全一致は除外し、食い違いが一箇所・各4文字以内・編集距離2以内のときだけ真。"""
    if not cue or not tokens or cue == tokens:
        return False
    prefix = 0
    limit = min(len(cue), len(tokens))
    while prefix < limit and cue[prefix] == tokens[prefix]:
        prefix += 1
    suffix = 0
    while (
        suffix < len(cue) - prefix
        and suffix < len(tokens) - prefix
        and cue[-1 - suffix] == tokens[-1 - suffix]
    ):
        suffix += 1
    cue_span = cue[prefix:len(cue) - suffix]
    token_span = tokens[prefix:len(tokens) - suffix]
    if not cue_span or not token_span:
        # 片側だけ1文字の挿入・削除。それ以外の空区間は寄せない。
        return len(cue_span or token_span) == 1
    if len(cue_span) > _APPROX_MAX_SPAN or len(token_span) > _APPROX_MAX_SPAN:
        return False
    return _edit_distance(cue_span, token_span) <= _APPROX_MAX_DISTANCE


def _edit_distance(left: str, right: str) -> int:
    if abs(len(left) - len(right)) > _APPROX_MAX_DISTANCE:
        return _APPROX_MAX_DISTANCE + 1
    previous = list(range(len(right) + 1))
    for index, char in enumerate(left, 1):
        current = [index]
        for column, other in enumerate(right, 1):
            current.append(min(
                current[-1] + 1,
                previous[column] + 1,
                previous[column - 1] + (char != other),
            ))
        previous = current
    return previous[-1]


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


def _covers(compact: str, run: list[SpeechWord], *, compat: bool) -> list[tuple[float, float]]:
    """同じ塊のすべての開始位置から、本文全体を順に覆う区間を返す。"""
    pieces = [(word, _fold(word.text, compat=compat)) for word in run]
    pieces = [(word, token) for word, token in pieces if token]
    found: list[tuple[float, float]] = []
    for start in range(len(pieces)):
        pos = 0
        used: list[SpeechWord] = []
        for word, token in pieces[start:]:
            if not compact.startswith(token, pos):
                break
            used.append(word)
            pos += len(token)
            if pos == len(compact):
                found.append((used[0].start, used[-1].end))
                break
    return found


def _word_window_flag(start: float, end: float, words: tuple[SpeechWord, ...]) -> str | None:
    """語が無いことと、語の間の長い空きを別のフラグにする。時刻は変えない。"""
    inside = _words_in_window(words, start - _SEGMENT_EDGE, end + _SEGMENT_EDGE)
    if not inside:
        return "no_word_times"
    if inside[0].start - start > _IDLE_GAP or end - inside[-1].end > _IDLE_GAP:
        return "idle_gap"
    if any(nxt.start - prev.end > _IDLE_GAP for prev, nxt in zip(inside, inside[1:])):
        return "idle_gap"
    return None


_DIAGNOSTIC_FLAGS = frozenset({"unaligned_long", "ambiguous_alignment", "no_word_times", "overlap", "alignment_miss", "alignment_conflict"})


def abnormal_cue_summaries(cues: list[dict]) -> list[str]:
    """本文を出さず、診断が必要なcueの番号・時刻・フラグだけを返す。"""
    summaries: list[str] = []
    for index, cue in enumerate(cues, 1):
        flags = [flag for flag in cue.get("quality_flags") or () if isinstance(flag, str) and flag]
        if not _DIAGNOSTIC_FLAGS.intersection(flags):
            continue
        summaries.append(
            f"#{index} {cue.get('start_ms')}-{cue.get('end_ms')} {cue.get('timing_source')} {','.join(flags)}"
            f" raw={cue.get('raw_start_ms')}-{cue.get('raw_end_ms')}"
        )
    return summaries


def _flag_overlaps(cues: list[dict]) -> None:
    """時刻が重なるcueすべてに印を付ける（端点接触は含めない）。

    隣どうしではなく、それまでで最も遅い終了のcueと比べる（長いcueに含まれる後続も拾う）。
    """
    longest: dict | None = None
    for current in sorted(cues, key=lambda cue: (cue["start_ms"], cue["end_ms"])):
        if longest is not None and current["start_ms"] < longest["end_ms"]:
            for cue in (longest, current):
                if "overlap" not in cue["quality_flags"]:
                    cue["quality_flags"].append("overlap")
        if longest is None or current["end_ms"] > longest["end_ms"]:
            longest = current


def _low_logprob(value: float | None) -> bool:
    return value is not None and value < _MIN_AVG_LOGPROB


def _quality_flags(
    text: str, start: float, end: float, cue: SpeechCue, previous: str | None, previous_end: float,
) -> list[str]:
    flags: list[str] = []
    if cue.compression_ratio > _MAX_COMPRESSION_RATIO:
        flags.append("high_compression")
    if _low_logprob(cue.avg_logprob):
        flags.append("low_logprob")
    if not _has_lexical(text):
        flags.append("no_lexical")
    if _normalize(text) in _HALLUCINATIONS:
        flags.append("stock_phrase")
    elif cue.no_speech_prob >= _HIGH_NO_SPEECH and _normalize(text) in _CONDITIONAL_STOCK_PHRASES:
        flags.append("stock_phrase_no_speech")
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
    if end - start > _SPARSE_MIN_SECONDS and (end - start) / max(len(text), 1) > _SPARSE_SECONDS_PER_CHAR:
        flags.append("sparse_span")
    if cue.no_speech_prob >= _HIGH_NO_SPEECH:
        flags.append("high_no_speech")
    return flags


def _has_lexical(text: str) -> bool:
    return any(unicodedata.category(ch)[0] in {"L", "N"} for ch in text)


def _normalize(text: str) -> str:
    return _fold(text, compat=False)


def _fold(text: str, *, compat: bool) -> str:
    if compat:
        text = unicodedata.normalize("NFKC", text)
    return _SEPARATORS.sub("", text).casefold()


def looks_repetitive(text: str) -> bool:
    """本文フィルタと同じ定義で、節の反復または文字列の反復ループを含むなら真（サンプル候補の判定などで共有する）。"""
    return _clause_repeats(text) or _char_loop(text)


def _clause_repeats(text: str) -> bool:
    """前後に別の節が付いていても、2文字以上の同じ節が3回以上連続したら真。"""
    parts = [part.strip() for part in _CLAUSE_SPLIT.split(text) if part.strip()]
    run = 1
    for previous, current in zip(parts, parts[1:]):
        run = run + 1 if current == previous else 1
        if run >= 3 and len(current) >= 2:
            return True
    return False


def _max_consecutive_repeats(compact: str, start: int, size: int) -> int:
    n = len(compact)
    unit = compact[start:start + size]
    reps = 1
    pos = start + size
    while pos + size <= n and compact[pos:pos + size] == unit:
        reps += 1
        pos += size
    return reps


def _char_loop(text: str) -> bool:
    """全体が単位の反復、短い単位（1〜6文字）の6回以上連続、または4〜20文字の単位が3回以上連続
    （合計18文字以上）で文中に出れば真（前後に別の文言があっても検出する）。"""
    compact = _SEPARATORS.sub("", text)
    n = len(compact)
    if n < _MIN_LOOP_UNIT * _MIN_LOOP_REPEATS:
        return False
    # 全体が単位の反復で割り切れる場合（合計文字数の下限は問わない）。
    limit = n // _MIN_LOOP_REPEATS
    for size in range(_MIN_LOOP_UNIT, limit + 1):
        if n % size:
            continue
        unit = compact[:size]
        if unit * (n // size) == compact:
            return True
    # 短い単位（1〜6文字）が文中で6回以上連続（反復部分の合計12文字以上）。
    for size in range(1, 7):
        if size * 6 > n:
            break
        for start in range(0, n - size * 6 + 1):
            reps = _max_consecutive_repeats(compact, start, size)
            if reps >= 6 and size * reps >= 12:
                return True
    # 4〜20文字の単位が文中で3回以上連続（合計18文字以上）。
    for size in range(_MIN_LOOP_UNIT, _MAX_LOOP_UNIT + 1):
        if size * _MIN_LOOP_REPEATS > n:
            break
        for start in range(0, n - size * _MIN_LOOP_REPEATS + 1):
            reps = _max_consecutive_repeats(compact, start, size)
            if reps >= _MIN_LOOP_REPEATS and size * reps >= _MIN_LOOP_TOTAL_CHARS:
                return True
    return False


def _ms_pair(start: float, end: float) -> tuple[int, int]:
    start_ms = int(round(start * 1000))
    end_ms = int(round(end * 1000))
    if end > start and end_ms <= start_ms:
        end_ms = start_ms + 1
    return start_ms, end_ms
