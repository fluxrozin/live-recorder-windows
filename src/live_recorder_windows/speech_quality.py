"""音声cueの品質フィルタ、語時刻補正、および診断フラグ（採用本文は変えない）。"""

from __future__ import annotations

import math
import re
import unicodedata
import zlib
from bisect import bisect_left, bisect_right
from collections import Counter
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
# 1〜2文字の繰り返し（相づち・笑い）は、無音らしさが高いか、この文字数以上続くときだけ崩壊とみなす。
_SHORT_LOOP_COLLAPSE_CHARS = 30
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
# 語の空きで cue を中で分けてよい、文・句の切れ目（直前の本文の最後の文字、または分ける位置の空白）。
_IDLE_CUT_ENDS = frozenset("。、！？!?…」』")
_IDLE_CUT_SPACES = (" ", "　")
# 語時刻へ直接合わせるcueの、最後の語の長さの上限、末尾を区切り単位の終了へ戻す上限、
# 開始を区切り単位の開始より前へ出す上限（秒）。新しい録画で再確認するまでの暫定値。
_MAX_LAST_WORD = 1.0
_DIRECT_TAIL = 1.0
_DIRECT_LEAD = 0.5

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

# 「ビデオをご覧いただきありがとうございます」「動画を見てくれてありがとう」系（配信者が実際に言う締めではないが、
# 無音・雑音で出る）。「動画」か「ビデオ」を含まない「見てくれてありがとう」等は実際の発話なので当てない。
# 本文全体がこの句のとき、本文の認識では無音らしさが高いか認識スコアが低ければ除外し、認識し直しの片と
# 拡張ASSの局所再認識では無条件に除外する。新しい録画で再確認するまでの暫定値。
_VIDEO_THANKS = re.compile(
    r"(?:私たちの|この|本日の|今日の)?(?:最後まで)?(?:ビデオ|動画)を(?:最後まで)?"
    r"(?:ご覧(?:いただき|いただいて|頂き|頂いて|くださり|くださって|下さり|下さって)"
    r"|見て(?:くれて|いただいて|頂いて|いただき|頂き|くださって|下さって))"
    r"(?:まして)?(?:誠に|本当に)?ありがとう(?:ございま(?:す|した))?"
)
_VIDEO_THANKS_LOW_LOGPROB = -0.8

# 同じ窓（同じデコード結果）で同じ本文がこの回数以上出て、窓の圧縮率が下の値以上なら反復とみなす。暫定値。
_WINDOW_REPEAT_MIN = 3
# 圧縮率の低い窓の繰り返し（ギフトへのお礼など）は実際の発話として残す。誤認識の実例の窓は2.39。暫定値。
_WINDOW_REPEAT_MIN_COMPRESSION = 2.0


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
    # 認識したデコード窓（faster-whisper の seek）。同じ値の区切りは同じ窓の出力。-1 は不明。
    window: int = -1
    # 認識の段階で付ける品質フラグ（確定発話の `quality_flags` へ引き継ぐ）。
    flags: tuple[str, ...] = ()


def keep_stable(cues: list[SpeechCue]) -> tuple[list[SpeechCue], dict[str, int]]:
    """反復崩壊・無音定型句・無音低確信などの明らかな幻覚cueを除外し、理由別件数を返す。

    BGM重畳時の実発話を落とさないよう、avg_logprob < -1.0 単独では除外せず
    no_speech_prob >= 0.6 と複合したときだけ除外する。採用した本文は改変しない。
    圧縮率が2.0以上の窓で同じ本文が3回以上出たときは、間に別の本文があっても2回目以降を除外し、
    残した1件に `window_repeat` を付ける。
    """
    cues = list(cues)
    window_counts = _window_counts(cues)
    window_seen: set[tuple[int, str]] = set()
    kept: list[SpeechCue] = []
    counts: dict[str, int] = {}
    previous: str | None = None
    previous_end = 0.0
    repeat_run = 0

    def _drop(reason: str) -> None:
        counts[reason] = counts.get(reason, 0) + 1

    for cue in cues:
        text = cue.text.strip()
        if not text or not math.isfinite(cue.start) or not math.isfinite(cue.end) or cue.end <= cue.start:
            continue
        no_speech_prob = cue.no_speech_prob if math.isfinite(cue.no_speech_prob) else 1.0
        if not math.isfinite(cue.compression_ratio) or cue.compression_ratio > _MAX_COMPRESSION_RATIO:
            _drop("high_compression")
            continue
        if _low_logprob(cue.avg_logprob) and no_speech_prob >= _HIGH_NO_SPEECH:
            _drop("low_logprob_no_speech")
            continue
        if not _has_lexical(text):
            _drop("no_lexical")
            continue
        if _normalize(text) in _HALLUCINATIONS:
            _drop("stock_phrase")
            continue
        if no_speech_prob >= _HIGH_NO_SPEECH and _normalize(text) in _CONDITIONAL_STOCK_PHRASES:
            _drop("stock_phrase_no_speech")
            continue
        if is_video_thanks(text):
            if no_speech_prob >= _HIGH_NO_SPEECH:
                _drop("stock_phrase_no_speech")
                continue
            if cue.avg_logprob is not None and cue.avg_logprob < _VIDEO_THANKS_LOW_LOGPROB:
                _drop("stock_phrase_low_logprob")
                continue
        if _clause_repeats(text, no_speech_prob):
            _drop("repeated_clause")
            continue
        if _char_loop(text, no_speech_prob):
            _drop("char_loop")
            continue
        flags = cue.flags
        if _is_window_repeat(cue, window_counts, no_speech_prob, cue.compression_ratio):
            key = _repeat_key(cue)
            if key in window_seen:
                _drop("window_repeat")
                continue
            window_seen.add(key)
            flags = (*flags, "window_repeat")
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
        kept.append(replace(cue, text=text, flags=flags))
    return kept, counts


def is_video_thanks(text: str) -> bool:
    """本文全体が「ビデオをご覧いただきありがとうございます」「動画を見てくれてありがとう」系の定型句か。"""
    return _VIDEO_THANKS.fullmatch(_normalize(text)) is not None


def _repeat_key(cue: SpeechCue) -> tuple[int, str]:
    return cue.window, _fold(cue.text, compat=True)


def _window_counts(cues: list[SpeechCue]) -> Counter:
    return Counter(_repeat_key(cue) for cue in cues if cue.window >= 0 and cue.text.strip())


def _is_window_repeat(
    cue: SpeechCue, counts: Counter, no_speech_prob: float | None, window_ratio: float,
) -> bool:
    """圧縮率の高い窓で同じ本文が3回以上出たか。1〜2文字の相づちは、崩壊として数える条件（H2）のときだけ。

    `window_ratio` は窓全体の圧縮率。切り出した片の `compression_ratio` は本文だけの値なので使わない。
    """
    if cue.window < 0 or window_ratio < _WINDOW_REPEAT_MIN_COMPRESSION:
        return False
    key = _repeat_key(cue)
    count = counts.get(key, 0)
    return count >= _WINDOW_REPEAT_MIN and bool(key[1]) and _loop_counts(key[1], len(key[1]) * count, no_speech_prob)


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


# 区切りを変えて認識し直す対象（G6）。値は新しい録画で再確認するまでの暫定値。
_RETRY_DROPPED_MIN = 4.0  # 反復・崩壊で除外した区切りは、これ以上の長さだけ
_RETRY_NO_TEXT_MIN = 3.0  # 声の区間で本文が出なかった空きは、これ以上の長さだけ
_RETRY_PAD = 2.0  # 窓を前後の採用発話の手前まで広げる上限
_RETRY_WINDOW_MAX = 30.0
_RETRY_MIN_LENGTH_RATIO = 0.6  # 置き換え後の本文が、元の本文より短くなりすぎないこと
_RETRY_OVERLAP = 0.020  # 残す発話との境界で許容する重なり（秒）
_RETRY_MIN_GAIN = 0.1  # 置き換えに求める平均対数確率の改善の下限（僅差では崩れた本文へ置き換わる。暫定値）
_SALVAGE_MIN_CHARS = 4  # 反復の手前だけを残すときの、本文の最短文字数（区切り記号を除く。暫定値）
_RETRY_PRIORITY = ("dropped", "no_text", "low_confidence")


@dataclass(frozen=True)
class RetryRegion:
    start: float
    end: float
    kind: str  # _RETRY_PRIORITY のいずれか
    segments: tuple[int, ...] = ()  # 置き換える区切りの番号


def retry_regions(
    raw: list[SpeechCue], kept: list[SpeechCue], clips: list[tuple[float, float]] | None,
) -> list[RetryRegion]:
    """認識し直す範囲を優先順で返す。対象は次の3つ。

    反復・崩壊で除外した4秒以上の区切り、声の区間で本文が出なかった3秒以上の空き、
    認識スコアが低く無音らしくない区切り。窓は採用する他の発話に重ねない。
    """
    kept_ids = {cue.segment for cue in kept}
    targets: dict[int, str] = {}
    for cue in raw:
        if cue.segment not in kept_ids:
            broken = (
                cue.no_speech_prob < _HIGH_NO_SPEECH and _has_lexical(cue.text)
                and _normalize(cue.text) not in _HALLUCINATIONS
                and (cue.compression_ratio > _MAX_COMPRESSION_RATIO or looks_repetitive(cue.text, cue.no_speech_prob))
            )
            if broken and cue.end - cue.start >= _RETRY_DROPPED_MIN:
                targets[cue.segment] = "dropped"
        elif low_confidence(cue.avg_logprob) and cue.no_speech_prob < _HIGH_NO_SPEECH:
            targets[cue.segment] = "low_confidence"
    good = [cue for cue in kept if cue.segment not in targets]
    regions: list[RetryRegion] = []
    for cue in raw:
        kind = targets.get(cue.segment)
        if kind is None:
            continue
        low, high = _clip_of(cue.start, clips) if clips else (0.0, float("inf"))
        low = max([low, *(g.end for g in good if g.end <= cue.start + _SEGMENT_EDGE)])
        high = min([high, *(g.start for g in good if g.start >= cue.end - _SEGMENT_EDGE)])
        start = min(cue.start, max(low, cue.start - _RETRY_PAD))
        end = max(cue.end, min(high, cue.end + _RETRY_PAD))
        if end - start > _RETRY_WINDOW_MAX:
            # パディング込みで上限を超える場合は元の cue 範囲へ戻す。cue 自体が上限超なら末尾欠損を防ぐため対象外。
            if cue.end - cue.start > _RETRY_WINDOW_MAX:
                continue
            start, end = max(low, cue.start), min(high, cue.end)
        regions.append(RetryRegion(start, end, kind, (cue.segment,)))
    for clip_start, clip_end in clips or ():
        cursor = clip_start
        spans = sorted((c.start, c.end) for c in raw if c.end > clip_start and c.start < clip_end)
        for span_start, span_end in [*spans, (clip_end, clip_end)]:
            if span_start - cursor >= _RETRY_NO_TEXT_MIN:
                regions.append(RetryRegion(cursor, min(span_start, cursor + _RETRY_WINDOW_MAX), "no_text"))
            cursor = max(cursor, span_end)
    return _merge_regions(regions)


def _merge_regions(regions: list[RetryRegion]) -> list[RetryRegion]:
    """重なる窓を1つにまとめ、優先順（同じ種類は時刻順）で返す。"""
    merged: list[RetryRegion] = []
    for region in sorted(regions, key=lambda r: (r.start, r.end)):
        last = merged[-1] if merged else None
        if last and region.start < last.end and max(last.end, region.end) - last.start <= _RETRY_WINDOW_MAX:
            merged[-1] = RetryRegion(
                last.start, max(last.end, region.end),
                min(last.kind, region.kind, key=_RETRY_PRIORITY.index), last.segments + region.segments,
            )
        elif last and region.start < last.end:
            # 既存 segment を置き換える窓を切り詰めると置換対象音声が欠損するため、no_text 空きだけを切り詰める。
            if not region.segments and region.end > last.end + _SEGMENT_EDGE:
                merged.append(replace(region, start=last.end))
        else:
            merged.append(region)
    return sorted(merged, key=lambda r: (_RETRY_PRIORITY.index(r.kind), r.start))


def accept_retry(
    region: RetryRegion, replaced: list[SpeechCue], candidates: list[SpeechCue],
) -> tuple[list[SpeechCue], list[SpeechCue]]:
    """認識し直した結果を片ごとに判定し、(採る片, 置き換えて消す元の発話) を返す。採らないときは ([], [])。

    片の条件は、圧縮率が正常、反復・定型句でない、無音らしくない、認識スコアが足りること。
    圧縮率と認識スコアは窓ごとの値なので、窓の圧縮率が高いときは片の本文だけの圧縮率で見直す。
    反復を含む片は、反復の手前の本文が条件を満たすなら、語の境目で切ってそこまでを残す。
    置き換える元の発話があるときは、認識スコアの平均が元より `_RETRY_MIN_GAIN` 以上良く、
    本文が短くなりすぎないことも求める。
    落とした片があるときは、採る片で半分以上覆えない元の発話は残し、それに重なる片は使わない。
    """
    counts = _window_counts(candidates)
    seen: set[tuple[int, str]] = set()
    accepted: list[SpeechCue] = []
    partial = False  # 落とした片、または一部だけ残した片がある
    for candidate in candidates:
        piece = candidate if _acceptable(candidate) else _salvage_prefix(candidate)
        partial = partial or piece is not candidate
        if piece is None:
            continue
        if _is_window_repeat(piece, counts, piece.no_speech_prob, candidate.compression_ratio):
            key = _repeat_key(piece)
            if key in seen:
                partial = True
                continue
            seen.add(key)
            piece = replace(piece, flags=(*piece.flags, "window_repeat"))
        accepted.append(piece)
    removed = list(replaced)
    if partial and replaced:
        preserved = [old for old in replaced if not _covered(old, accepted)]
        accepted = [new for new in accepted if not any(_mostly_inside(new, old) for old in preserved)]
        removed = [old for old in replaced if old not in preserved]
    if not accepted or (replaced and not removed and region.kind == "low_confidence"):
        return [], []
    return _retry_quality(region, removed, accepted)


def _retry_quality(
    region: RetryRegion, removed: list[SpeechCue], accepted: list[SpeechCue],
) -> tuple[list[SpeechCue], list[SpeechCue]]:
    mean = _mean_logprob(accepted)
    if removed:
        before = _mean_logprob(removed)
        old_length = sum(len(_normalize(cue.text)) for cue in removed)
        new_length = sum(len(_normalize(cue.text)) for cue in accepted)
        if before is None or mean < before + _RETRY_MIN_GAIN or new_length < old_length * _RETRY_MIN_LENGTH_RATIO:
            return [], []
    if (region.kind == "dropped" or not removed) and low_confidence(mean):
        return [], []
    return accepted, removed


def _voice_metrics_ok(cue: SpeechCue) -> bool:
    return (
        math.isfinite(cue.no_speech_prob) and cue.no_speech_prob < _HIGH_NO_SPEECH
        and cue.avg_logprob is not None and math.isfinite(cue.avg_logprob) and cue.avg_logprob >= _MIN_AVG_LOGPROB
    )


def _text_compression_ratio(text: str) -> float:
    """faster-whisper と同じ定義の、本文だけの圧縮率。"""
    raw = text.encode("utf-8")
    return len(raw) / len(zlib.compress(raw))


def _acceptable(cue: SpeechCue) -> bool:
    """認識し直した片を採れる品質か。"""
    return (
        _voice_metrics_ok(cue)
        and math.isfinite(cue.compression_ratio)
        and (cue.compression_ratio <= _MAX_COMPRESSION_RATIO
             or _text_compression_ratio(cue.text) <= _MAX_COMPRESSION_RATIO)
        and _has_lexical(cue.text) and not looks_repetitive(cue.text, cue.no_speech_prob)
        and _normalize(cue.text) not in _HALLUCINATIONS | _CONDITIONAL_STOCK_PHRASES
        and not is_video_thanks(cue.text)
    )


def _salvage_prefix(cue: SpeechCue) -> SpeechCue | None:
    """反復を含む片の、反復より前の本文を語の境目で切り出す。語時刻が本文と合わないときは残さない。"""
    if not cue.words or not _voice_metrics_ok(cue):
        return None
    compact = _SEPARATORS.sub("", cue.text)
    if _SEPARATORS.sub("", "".join(word.raw for word in cue.words)) != compact:
        return None
    loop_at = _loop_start(compact, cue.no_speech_prob)
    if not loop_at:
        return None
    kept: list[SpeechWord] = []
    used = 0
    for word in cue.words:
        used += len(_SEPARATORS.sub("", word.raw))
        if used > loop_at:
            break
        kept.append(word)
    text = "".join(word.raw for word in kept).strip()
    if len(_normalize(text)) < _SALVAGE_MIN_CHARS or kept[-1].end <= cue.start:
        return None
    piece = replace(
        cue, text=text, end=min(cue.end, kept[-1].end), words=tuple(kept),
        compression_ratio=_text_compression_ratio(text),
    )
    return piece if _acceptable(piece) else None


def _loop_start(compact: str, no_speech_prob: float | None) -> int | None:
    """区切り記号を除いた本文の中で、反復が始まる位置（`_char_loop`・`_clause_repeats` と同じ数え方）。無ければ None。"""
    for start in range(len(compact)):
        for size in range(1, _MAX_LOOP_UNIT + 1):
            reps = _max_consecutive_repeats(compact, start, size)
            short = size <= 6 and reps >= 6 and size * reps >= 12
            long = size >= _MIN_LOOP_UNIT and reps >= _MIN_LOOP_REPEATS and size * reps >= _MIN_LOOP_TOTAL_CHARS
            if (short or long) and _loop_counts(compact[start:start + size], size * reps, no_speech_prob):
                return start
    return None


def protect_retry(
    region: RetryRegion, kept: list[SpeechCue], accepted: list[SpeechCue], removed: list[SpeechCue],
) -> tuple[list[SpeechCue], list[SpeechCue]]:
    """採用予定の片から、隣の発話や先に採用した別の窓の発話と重なるものを外す。"""
    removed_ids = {cue.segment for cue in removed}
    retained = [
        cue for cue in kept
        if cue.segment not in removed_ids and cue.start < region.end and cue.end > region.start
    ]
    pieces = accepted
    while retained:
        safe = [
            new for new in pieces
            if not any(min(new.end, old.end) - max(new.start, old.start) > _RETRY_OVERLAP + 1e-9 for old in retained)
        ]
        if not safe:
            return [], []
        if len(safe) == len(pieces):
            break
        pieces = safe
        # 片を外すと別の元発話も残す必要が生じる。その発話に対してだけ次の周で再検査する。
        retained = [old for old in removed if not _covered(old, pieces)]
        removed = [old for old in removed if old not in retained]
        if removed_ids and not removed:
            return [], []
    if pieces is accepted:
        return accepted, removed
    return _retry_quality(region, removed, pieces)


def _covered(old: SpeechCue, accepted: list[SpeechCue]) -> bool:
    """元発話の半分以上を覆うか。片どうしが重なる時間は一度だけ数える。"""
    end = old.start
    overlap = 0.0
    for new in sorted(accepted, key=lambda cue: cue.start):
        overlap += max(0.0, min(new.end, old.end) - max(new.start, end))
        end = max(end, new.end)
    return overlap + 1e-9 >= (old.end - old.start) * 0.5


def _mostly_inside(new: SpeechCue, old: SpeechCue) -> bool:
    return min(new.end, old.end) - max(new.start, old.start) > (new.end - new.start) * 0.5


def _mean_logprob(cues: list[SpeechCue]) -> float | None:
    """文字数で重み付けした認識スコアの平均。"""
    rows = [(max(1, len(_normalize(c.text))), c.avg_logprob) for c in cues if c.avg_logprob is not None]
    return sum(n * value for n, value in rows) / sum(n for n, _ in rows) if rows else None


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
        flags = [*cue.flags, *_quality_flags(text, start, end, cue, previous, previous_end)]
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
        if source in {"word_alignment", "approximate_alignment", "wide_word_alignment", "word_direct"}:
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
    direct: list[int] = []
    for i, cue in enumerate(cues):
        if resolved[i][2] != "segment":
            continue
        span = _direct_span(cue, bounds[i])
        if span is not None:
            resolved[i] = (*span, "word_direct", "word_direct")
            direct.append(i)
    # 開始がそろってから、末尾を次のcueの開始まで戻す（語の末尾は早く切れやすい）。
    for i in direct:
        start, end, source, flag = resolved[i]
        later = resolved[i + 1][0] if i + 1 < len(cues) else bounds[i][1]
        restored = min(cues[i].end, bounds[i][1], later, end + _DIRECT_TAIL)
        resolved[i] = (start, max(end, restored), source, flag)
    return resolved


def _direct_span(cue: SpeechCue, bound: tuple[float, float]) -> tuple[float, float] | None:
    """本文の照合に失敗したcueを、同じ区切りへ当てた語（`cue.words`）の先頭と末尾にする。

    末尾は、声の区間の終わりと、最後の語の開始から `_MAX_LAST_WORD` 秒までに締める。
    開始は、区切り単位の開始より `_DIRECT_LEAD` 秒を超えて前へ出さない（先頭の語は手前へ引かれやすい）。
    """
    inside = [word for word in cue.words if word.end > bound[0] and word.start < bound[1]]
    if not inside:
        return None
    start = max(bound[0], inside[0].start, cue.start - _DIRECT_LEAD)
    end = min(bound[1], inside[-1].end, inside[-1].start + _MAX_LAST_WORD)
    return (start, end) if end > start else None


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


# 要確認の印と拡張ASSの `aq=unc` のしきい値。録画A・Bで選んだ暫定値で、新しい録画で確かめるまで固定しない。
# 録画A・B（dev）では、認識スコア < -0.5 または（無音確率 >= 0.6 かつ認識スコア < -0.3）の発話が全体の13%で、
# ラベルとの食い違いが、印のない発話の約6倍だった。録画C（final）は向きの確認だけに使った。
REVIEW_LOW_LOGPROB = -0.5
REVIEW_HIGH_NO_SPEECH = _HIGH_NO_SPEECH
REVIEW_QUIET_LOGPROB = -0.3
# 本文か時刻が疑わしい品質フラグ。語時刻の対応の失敗は `timing_source`、無音確率は値で別に見る。
_REVIEW_ANOMALY_FLAGS = frozenset({
    "high_compression", "no_lexical", "stock_phrase", "stock_phrase_no_speech", "repeated_clause",
    "char_loop", "repeat_cue", "window_repeat", "long_span", "sparse_span", "unaligned_long", "no_word_times",
    "idle_gap",
})


def low_confidence(avg_logprob: float | None) -> bool:
    return avg_logprob is not None and avg_logprob < REVIEW_LOW_LOGPROB


def review_marks(cue: dict) -> list[str]:
    """保存済みの発話から、聞き直す理由の印を返す（本文は変えない。以前の保存結果は持つ項目だけで判定する）。"""
    marks = []
    if low_confidence(cue.get("avg_logprob")):
        marks.append("low_confidence")
    if cue.get("timing_source") == "segment":
        marks.append("unaligned")
    if (cue.get("no_speech_prob") or 0.0) >= REVIEW_HIGH_NO_SPEECH:
        marks.append("no_speech")
    if _REVIEW_ANOMALY_FLAGS.intersection(cue.get("quality_flags") or ()):
        marks.append("anomaly")
    return marks


def asr_uncertain(cue: dict) -> bool:
    """拡張ASSの `aq=unc`：低い平均対数確率、高い無音確率と弱めの低確信の組、語時刻に合わせられないまま長い区間、
    3秒以上の空きを含んだまま長い区間のいずれか。"""
    logprob = cue.get("avg_logprob")
    long_span = int(cue.get("end_ms", 0)) - int(cue.get("start_ms", 0)) > _SPARSE_MIN_SECONDS * 1000
    return (
        low_confidence(logprob)
        or ((cue.get("no_speech_prob") or 0.0) >= REVIEW_HIGH_NO_SPEECH
            and (logprob is None or logprob < REVIEW_QUIET_LOGPROB))
        or (long_span and (cue.get("timing_source") == "segment" or "idle_gap" in (cue.get("quality_flags") or ())))
    )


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


_TIME_FLAGS = frozenset({"long_span", "sparse_span", "repeat_cue", "unaligned_long", "no_word_times", "idle_gap", "overlap"})


def reflag_after_retime(cues: list[dict]) -> list[dict]:
    """時刻を付け直した cue 列の、時刻に依存する品質フラグを新しい時刻で判定し直す（本文・語・他のフラグは変えない）。

    時刻を替えた cue（`timing_aligner` あり）は、長さ（long_span・sparse_span）、直前の同じ本文（repeat_cue）、
    区切りの時刻のままか（unaligned_long）、語との空き（no_word_times・idle_gap）を判定し直す。
    すべての cue で、他の cue との重なり（overlap）を判定し直す。cue は新しい dict で返す。"""
    return _reflag(cues, [bool(cue.get("timing_aligner")) for cue in cues])


def tighten_idle_gaps(cues: list[dict]) -> tuple[list[dict], int]:
    """語時刻がある cue の、3秒以上の語の空きのうち文・句の切れ目で本文を分け、空きの端は語の範囲へ縮める
    （本文は変えない）。

    中で分けるのは、直前の本文が `_IDLE_CUT_ENDS` で終わるか、分ける位置に空白がある空きだけ。
    言葉の途中の空きは、時刻合わせが語を無音の上へ引き伸ばしたものが多いので分けない（`idle_gap` は残る）。
    分ける位置は空きの後の語の始まり。本文に対応する語が見つからない位置では分けず、cue の先頭・末尾の文字に
    当たる語が無い側は縮めない。変えた cue は時刻に依存する品質フラグを判定し直す。戻り値は (cue 列, 変えた cue 数)。"""
    result: list[dict] = []
    changed: list[bool] = []
    count = 0
    for cue in cues:
        pieces = _idle_pieces(cue)
        if pieces is None:
            result.append(cue)
            changed.append(False)
            continue
        count += 1
        result.extend(pieces)
        changed.extend([True] * len(pieces))
    return (_reflag(result, changed), count) if count else (cues, 0)


def _is_phrase_break(text: str, position: int) -> bool:
    """本文の `position` の手前が、文・句の切れ目か。

    `position` は前後の空白を除いた語の始まりなので、分ける位置の空白は必ず手前にある。"""
    head = text[:position]
    stripped = head.rstrip()
    return head.endswith(_IDLE_CUT_SPACES) or (bool(stripped) and stripped[-1] in _IDLE_CUT_ENDS)


def _idle_pieces(cue: dict) -> list[dict] | None:
    """`tighten_idle_gaps` の1件分。変える必要が無ければ None。"""
    words = [word for word in cue.get("words") or () if len(word) >= 3]
    if not words:
        return None
    text = str(cue["text"])
    positions: list[tuple[int, int] | None] = []  # 語が本文で始まる位置と終わる位置
    cursor = 0
    for word in words:
        token = str(word[2]).strip()
        at = text.find(token, cursor) if token else -1
        positions.append(None if at < 0 else (at, at + len(token)))
        cursor = cursor if at < 0 else at + len(token)
    gap_ms = round(_IDLE_GAP * 1000)
    cuts: list[tuple[int, int]] = []  # (分ける語の番号, 本文の位置)
    latest = int(words[0][1])
    for number in range(1, len(words)):
        at = positions[number]
        previous_cut = cuts[-1][1] if cuts else 0
        if (
            int(words[number][0]) - latest >= gap_ms and at is not None
            and _is_phrase_break(text, at[0])
            and _has_lexical(text[previous_cut:at[0]]) and _has_lexical(text[at[0]:])
        ):
            cuts.append((number, at[0]))
        latest = max(latest, int(words[number][1]))
    groups = list(zip([(0, 0), *cuts], [*cuts, (len(words), len(text))]))
    found = [at for at in positions if at is not None]
    head_matched = bool(found) and positions[0] is not None and not _has_lexical(text[:positions[0][0]])
    tail_matched = bool(found) and positions[-1] is not None and not _has_lexical(text[positions[-1][1]:])
    start_ms, end_ms = int(cue["start_ms"]), int(cue["end_ms"])
    pieces = []
    for index, ((first, text_from), (stop, text_to)) in enumerate(groups):
        group = words[first:stop]
        start = int(group[0][0]) if index else start_ms
        if not index and head_matched and int(group[0][0]) - start_ms >= gap_ms:
            start = int(group[0][0])
        last_word_end = max(int(word[1]) for word in group)
        end = last_word_end if index < len(groups) - 1 else end_ms
        if index == len(groups) - 1 and tail_matched and end_ms - last_word_end >= gap_ms:
            end = last_word_end
        start = max(start_ms, min(start, end_ms - 1))
        end = min(end_ms, max(end, start + 1))
        pieces.append({
            **cue, "start_ms": start, "end_ms": end, "text": text[text_from:text_to].strip(), "words": group,
        })
    if len(pieces) == 1 and (pieces[0]["start_ms"], pieces[0]["end_ms"]) == (start_ms, end_ms):
        return None
    return pieces


def _reflag(cues: list[dict], changed: list[bool]) -> list[dict]:
    pool = tuple(sorted(
        (SpeechWord(str(w[2]), w[0] / 1000, w[1] / 1000) for cue in cues for w in cue.get("words") or ()),
        key=lambda word: (word.start, word.end),
    ))
    result: list[dict] = []
    previous: str | None = None
    previous_end = 0.0
    for cue, retimed in zip(cues, changed):
        start, end = cue["start_ms"] / 1000, cue["end_ms"] / 1000
        text = str(cue["text"])
        if not retimed:
            # 時刻を替えなかった cue は、重なりだけを判定し直す（他のフラグはそのまま）。
            result.append({**cue, "quality_flags": [f for f in cue.get("quality_flags") or () if f != "overlap"]})
            previous, previous_end = text, end
            continue
        flags = [flag for flag in cue.get("quality_flags") or () if flag not in _TIME_FLAGS]
        if previous == text and len(text) >= _MIN_REPEAT_CHARS and start - previous_end < _REPEAT_WINDOW:
            flags.append("repeat_cue")
        if end - start > _LONG_SPAN:
            flags.append("long_span")
        if end - start > _SPARSE_MIN_SECONDS and (end - start) / max(len(text), 1) > _SPARSE_SECONDS_PER_CHAR:
            flags.append("sparse_span")
        if cue.get("timing_source") == "segment" and end - start > _SPARSE_MIN_SECONDS:
            flags.append("unaligned_long")
        window_flag = _word_window_flag(start, end, pool)
        if window_flag:
            flags.append(window_flag)
        previous, previous_end = text, end
        result.append({**cue, "quality_flags": flags})
    _flag_overlaps(result)
    return result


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
    if _clause_repeats(text, cue.no_speech_prob):
        flags.append("repeated_clause")
    if _char_loop(text, cue.no_speech_prob):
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


def looks_repetitive(text: str, no_speech_prob: float | None = None) -> bool:
    """本文フィルタと同じ定義で、節の反復または文字列の反復ループを含むなら真（サンプル候補の判定などで共有する）。

    no_speech_prob を渡すと、1〜2文字の繰り返し（相づち・笑い）は無音らしさが高いときだけ数える。
    """
    return _clause_repeats(text, no_speech_prob) or _char_loop(text, no_speech_prob)


def _loop_counts(unit: str, chars: int, no_speech_prob: float | None) -> bool:
    """この反復を崩壊として数えるか。声があるとみられる1〜2文字の繰り返しは、長く続くものだけ数える。"""
    if no_speech_prob is None or no_speech_prob >= _HIGH_NO_SPEECH or chars >= _SHORT_LOOP_COLLAPSE_CHARS:
        return True
    # unit が1〜2文字の並びの繰り返し（「うんうん」「はは」など）でなければ数える。
    return not any((unit[:size] * len(unit))[:len(unit)] == unit for size in (1, 2))


def _clause_repeats(text: str, no_speech_prob: float | None = None) -> bool:
    """前後に別の節が付いていても、2文字以上の同じ節が3回以上連続したら真。"""
    parts = [part.strip() for part in _CLAUSE_SPLIT.split(text) if part.strip()]
    run = 1
    for previous, current in zip(parts, parts[1:]):
        run = run + 1 if current == previous else 1
        if run >= 3 and len(current) >= 2 and _loop_counts(current, len(current) * run, no_speech_prob):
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


def _char_loop(text: str, no_speech_prob: float | None = None) -> bool:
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
        if unit * (n // size) == compact and _loop_counts(unit, n, no_speech_prob):
            return True
    # 短い単位（1〜6文字）が文中で6回以上連続（反復部分の合計12文字以上）。
    for size in range(1, 7):
        if size * 6 > n:
            break
        for start in range(0, n - size * 6 + 1):
            reps = _max_consecutive_repeats(compact, start, size)
            if reps >= 6 and size * reps >= 12 and _loop_counts(compact[start:start + size], size * reps, no_speech_prob):
                return True
    # 4〜20文字の単位が文中で3回以上連続（合計18文字以上）。
    for size in range(_MIN_LOOP_UNIT, _MAX_LOOP_UNIT + 1):
        if size * _MIN_LOOP_REPEATS > n:
            break
        for start in range(0, n - size * _MIN_LOOP_REPEATS + 1):
            reps = _max_consecutive_repeats(compact, start, size)
            if (
                reps >= _MIN_LOOP_REPEATS and size * reps >= _MIN_LOOP_TOTAL_CHARS
                and _loop_counts(compact[start:start + size], size * reps, no_speech_prob)
            ):
                return True
    return False

def _ms_pair(start: float, end: float) -> tuple[int, int]:
    start_ms = int(round(start * 1000))
    end_ms = int(round(end * 1000))
    if end > start and end_ms <= start_ms:
        end_ms = start_ms + 1
    return start_ms, end_ms
