"""統合ASSと拡張ASSで共有する、生成時の折返し・分割・時刻丸めの規則（要求§7.10）。

libass / VSFilter は空白でしか折り返さないため、日本語は生成時に `\\N` を入れる。
入力は `_escape_ass` / `escape_ass_text` 済みの文字列（バックスラッシュは `\\N` だけ）。
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from difflib import SequenceMatcher
from itertools import accumulate

_LINE_FILL = 0.9
# 途中で改行しない並び：URL、`@ID`、数字（小数・時刻・桁区切り・百分率）。
_UNBREAKABLE_RE = re.compile(
    r"https?://[!-~]+|@[A-Za-z0-9_.:\-]*[A-Za-z0-9_]|[0-9０-９]+(?:[.,:．，：][0-9０-９]+)*[%％]?",
    re.IGNORECASE,
)
# 分割した発話1片の最短表示。全体がこれに満たない場合は均等配分になる。
_MIN_PIECE_CS = 100
# この直後は改行位置として優先する（行頭にも置かない）。
_BREAK_AFTER = set("、。，．！？!?…‥）」』】］｝〉》〕)]}")
# 行頭禁則（強制改行でもこの直前では切らない）。
_NOT_AT_LINE_START = _BREAK_AFTER | set("・：；:;,.ーぁぃぅぇぉっゃゅょァィゥェォッャュョ々")
# 行末禁則（開き括弧を行末に残さない。次行の先頭へ回す）。
_OPENING_BRACKETS = set("「『（【［｛〈《〔([{")

Line = tuple[str, bool]  # (行の本文, この行の直後の改行が自動挿入か)
WordBreaks = dict[int, tuple[int, bool]]  # 空白を除く文字数の位置 → (次の語の開始ms, 直前に間があるか)

# 語の間がこれ以上なら、改行と分割の位置に優先する。
_PAUSE_MS = 400
# 語の連結が本文のこの割合以上を覆わなければ、語時刻を使わない。
_MIN_WORD_MATCH = 0.8
_WORD_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_COMBINING_CATEGORIES = ("Mn", "Mc", "Me")
_VARIATION_SELECTORS = ("︎", "️")
_ZWJ = "‍"


def _is_skin_tone_modifier(ch: str) -> bool:
    return "\U0001f3fb" <= ch <= "\U0001f3ff"


def _is_regional_indicator(ch: str) -> bool:
    return "\U0001f1e6" <= ch <= "\U0001f1ff"


def _clusters(text: str) -> list[str]:
    """見た目の1文字（結合文字・異体字セレクタ・肌色修飾子・ZWJ連結・国旗の地域指示子対）単位へ分ける。"""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        j = i + 1
        if _is_regional_indicator(text[i]) and j < n and _is_regional_indicator(text[j]):
            j += 1
        while j < n:
            ch = text[j]
            if unicodedata.category(ch) in _COMBINING_CATEGORIES or ch in _VARIATION_SELECTORS or _is_skin_tone_modifier(ch):
                j += 1
                continue
            if ch == _ZWJ and j + 1 < n:
                j += 2
                continue
            break
        out.append(text[i:j])
        i = j
    return out


def _cluster_units(cluster: str) -> int:
    """1クラスタの見かけの幅を1/100文字で返す（全角相当＝100、半角相当＝55）。ZWJ連結・結合文字は先頭文字で判定する。

    整数にするのは、累積幅の引き算で丸め誤差を出さないため。
    """
    if len(cluster) == 2 and _is_regional_indicator(cluster[0]) and _is_regional_indicator(cluster[1]):
        return 100
    if "\ufe0f" in cluster or "\u20e3" in cluster:
        return 100
    return 100 if unicodedata.east_asian_width(cluster[0]) in {"W", "F", "A"} else 55


def _cumulative_units(clusters: list[str]) -> list[int]:
    """`result[i]` は先頭から i クラスタ分の幅。"""
    return list(accumulate(map(_cluster_units, clusters), initial=0))


def display_width_em(text: str) -> float:
    """見かけの幅の見積もり。ZWJ連結・国旗・絵文字異体字(VS16)・EAW全角/曖昧は1文字幅、結合文字・肌色修飾子は幅0とする。"""
    return sum(map(_cluster_units, _clusters(text))) / 100


def line_width_em(width: int, margin_h: int, font_size: int) -> float:
    """1行に入れる幅。左右余白を除いた幅の約9割。"""
    return max(1.0, (width - margin_h * 2) * _LINE_FILL / max(font_size, 1))


def scaled_border(value: int, scale: float) -> str:
    """1080p基準の縁取り・影の太さを文字サイズと同じ倍率で拡縮する（小数2桁まで、0超は下限0.5）。"""
    if value <= 0:
        return "0"
    return f"{max(0.5, value * scale):.2f}".rstrip("0").rstrip(".")


def speech_max_lines(width: int, height: int) -> int:
    return 3 if height > width else 2


def speech_stack_height(width: int, height: int, font_size: int) -> int:
    """コメントレーンの下に確保する発話の高さ（行数上限＋余白）。"""
    return round(font_size * (speech_max_lines(width, height) + 0.8))


def _is_ascii_word(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch in "'_")


def _locked_positions(clusters: list[str], widths: list[int], max_em: float) -> set[int]:
    """URL・`@ID`・数字の並びの内側にあたる改行位置。1つで1行の幅を超えるものは含めない。"""
    starts = list(accumulate(map(len, clusters), initial=0))
    locked: set[int] = set()
    for match in _UNBREAKABLE_RE.finditer("".join(clusters)):
        first = bisect_right(starts, match.start()) - 1
        end = bisect_left(starts, match.end())
        if widths[end] - widths[first] <= max_em * 100:
            locked.update(range(first + 1, end))
    return locked


def _avoid_opening_bracket_at_end(clusters: list[str], start: int, pos: int) -> int:
    """開き括弧が行末（pos直前）に残るなら、行頭へ回すため位置を前へ動かす。"""
    while pos > start + 1 and clusters[pos - 1] in _OPENING_BRACKETS:
        pos -= 1
    return pos


def word_breaks(escaped: str, words) -> WordBreaks | None:
    """語の境目の位置（空白と改行を除いた文字数）→（次の語の開始ms, 直前に0.4秒以上の間があるか）。

    words は `[開始ms, 終了ms, 語]` の配列。語の連結が本文と大きく食い違うときは None（語時刻を使わない）。
    長さ0の語は保存時に落ちるため、一致する部分だけを対応づける。
    """
    text = "".join(escaped.replace("\\N", " ").split())
    tokens: list[tuple[int, int, str]] = []
    for start, end, raw in words or ():
        token = _WORD_CONTROL_RE.sub("", str(raw)).replace("\\", "＼").replace("{", "｛").replace("}", "｝")
        token = "".join(token.split())
        if token:
            tokens.append((int(start), int(end), token))
    if not text or len(tokens) < 2:
        return None
    joined = "".join(token for _, _, token in tokens)
    blocks = SequenceMatcher(None, joined, text, autojunk=False).get_matching_blocks()
    if sum(block.size for block in blocks) < len(text) * _MIN_WORD_MATCH:
        return None
    found: WordBreaks = {}
    offset = len(tokens[0][2])
    previous_end = tokens[0][1]
    for start, end, token in tokens[1:]:
        # この語の先頭の文字が本文にある位置。
        position = next((b.b + offset - b.a for b in blocks if b.a <= offset < b.a + b.size), None)
        if position is not None and position > 0:
            found[position] = (start, start - previous_end >= _PAUSE_MS)
        offset += len(token)
        previous_end = end
    return found or None


def _cluster_offsets(clusters: list[str], base: int) -> list[int]:
    """`result[i]` は i 番目のクラスタの手前までの、空白を除く文字数（base からの通し）。"""
    return list(accumulate((len("".join(c.split())) for c in clusters), initial=base))


def _break_position(
    clusters: list[str], widths: list[int], locked: set[int], start: int, max_em: float,
    pauses: frozenset[int] | set[int] = frozenset(), boundaries: frozenset[int] | set[int] = frozenset(),
) -> int:
    """`start` から始まる行を切る位置（次の行の先頭の index）。

    pauses・boundaries は語時刻の間と境目にあたる位置。句読点の次に間、その次に語の境目を優先する。
    """
    max_units = max_em * 100
    fit = start
    while fit < len(clusters) and (widths[fit + 1] - widths[start] <= max_units or clusters[fit].isspace()):
        fit += 1
    fit = max(start + 1, fit)
    if fit >= len(clusters):
        return len(clusters)

    # 句読点・閉じ括弧・空白の直後。短すぎる行になる位置は使わない。
    for pos in range(fit, start, -1):
        if widths[pos] - widths[start] < max_units * 0.5:
            break
        prev, nxt = clusters[pos - 1], clusters[pos]
        if (prev in _BREAK_AFTER or prev.isspace()) and not nxt.isspace() and nxt not in _NOT_AT_LINE_START:
            candidate = _avoid_opening_bracket_at_end(clusters, start, pos)
            if candidate not in locked:
                return candidate

    # 語時刻の間、次に語の境目。短すぎる行になる位置は使わない。
    for preferred in (pauses, boundaries):
        for pos in range(fit, start, -1):
            if widths[pos] - widths[start] < max_units * 0.5:
                break
            if (
                pos in preferred and pos not in locked and clusters[pos] not in _NOT_AT_LINE_START
                and clusters[pos - 1] not in _OPENING_BRACKETS
                and not (_is_ascii_word(clusters[pos - 1]) and _is_ascii_word(clusters[pos]))
            ):
                return pos

    pos = fit
    if _is_ascii_word(clusters[pos - 1]) and _is_ascii_word(clusters[pos]):
        word = pos
        while word > start and _is_ascii_word(clusters[word - 1]):
            word -= 1
        if word > start:
            pos = word
    while pos > start + 1 and (pos in locked or clusters[pos] in _NOT_AT_LINE_START):
        pos -= 1
    pos = _avoid_opening_bracket_at_end(clusters, start, pos)
    if pos not in locked:
        return pos
    # 禁則より、分割しない並びを優先する。手前に切れる位置が無ければ、その並びの後ろで切る。
    for pos in range(fit, start, -1):
        if pos not in locked:
            return pos
    pos = fit + 1
    while pos in locked:
        pos += 1
    return pos


def _preferred_positions(clusters: list[str], base: int, breaks: WordBreaks | None) -> tuple[set[int], set[int]]:
    """語時刻の間と境目を、クラスタの位置へ直す。"""
    if not breaks:
        return set(), set()
    offsets = _cluster_offsets(clusters, base)
    pauses: set[int] = set()
    boundaries: set[int] = set()
    for pos in range(1, len(clusters)):
        found = breaks.get(offsets[pos])
        # 空白は直前の行に残すため、空白の後ろの位置だけを使う。
        if found is None or clusters[pos].isspace():
            continue
        boundaries.add(pos)
        if found[1]:
            pauses.add(pos)
    return pauses, boundaries


def _rebalance_tail(lines: list[Line], max_em: float, base: int = 0, breaks: WordBreaks | None = None) -> list[Line]:
    """行数が上限内に収まるとき、最終行に1〜3文字だけ残る分割を避けて行の長さをそろえる。"""
    if len(lines) < 2:
        return lines
    last_text, _ = lines[-1]
    stripped_last = last_text.rstrip()
    if not stripped_last or len(_clusters(stripped_last)) > 3:
        return lines
    prev_text, _ = lines[-2]
    combined = _clusters(prev_text + last_text)
    widths = _cumulative_units(combined)
    cap = min(max_em, max(1.0, widths[-1] / 200))
    before = base + sum(len("".join(text.split())) for text, _ in lines[:-2])
    pos = _break_position(
        combined, widths, _locked_positions(combined, widths, max_em), 0, cap,
        *_preferred_positions(combined, before, breaks),
    )
    if pos >= len(combined):
        return lines
    if widths[pos] > max_em * 100:
        return lines
    new_first = "".join(combined[:pos])
    new_last = "".join(combined[pos:])
    if display_width_em(new_last.rstrip()) > max_em:
        return lines
    if len(_clusters(new_last.rstrip())) <= 3:
        return lines
    return lines[:-2] + [(new_first, True), (new_last, lines[-1][1])]


def _wrap_paragraph(
    paragraph: str, max_em: float, max_lines: int | None, base: int = 0, breaks: WordBreaks | None = None,
) -> list[Line]:
    clusters = _clusters(paragraph)
    widths = _cumulative_units(clusters)
    locked = _locked_positions(clusters, widths, max_em)
    pauses, boundaries = _preferred_positions(clusters, base, breaks)
    end = len(clusters)
    while end > 0 and clusters[end - 1].isspace():
        end -= 1
    out: list[Line] = []
    start = 0
    while start < end and widths[end] - widths[start] > max_em * 100:
        pos = _break_position(clusters, widths, locked, start, max_em, pauses, boundaries)
        if pos >= len(clusters):
            break
        out.append(("".join(clusters[start:pos]), True))
        start = pos
    out.append(("".join(clusters[start:]), False))
    if max_lines and 1 < len(out) <= max_lines:
        out = _rebalance_tail(out, max_em, base, breaks)
    return out


def wrap_ass_text(
    escaped: str, max_em: float, max_lines: int | None = None, breaks: WordBreaks | None = None,
) -> list[Line]:
    """折返し後の行。空白は行末に残すので、自動改行を除いて連結すると元の本文に戻る。

    max_lines を渡すと、折返し後の行数がその上限内に収まる場合に限り、最終行に1〜3文字だけ
    残る分割を避けて行の長さをそろえる（上限を超える発話は `split_speech` で複数片へ分ける）。
    breaks（`word_breaks`）を渡すと、改行位置に語時刻の間と語の境目を優先する。
    """
    lines: list[Line] = []
    base = 0
    for paragraph in escaped.split("\\N"):
        if not paragraph.strip():
            continue
        lines.extend(_wrap_paragraph(paragraph, max_em, max_lines, base, breaks))
        base += len("".join(paragraph.split()))
    return lines


def join_ass_lines(lines: list[Line]) -> str:
    return "\\N".join(text for text, _ in lines)


def auto_break_indexes(lines: list[Line]) -> list[int]:
    """`join_ass_lines` の結果のうち、自動で入れた `\\N` の順番（0始まり）。"""
    return [index for index, (_, auto) in enumerate(lines[:-1]) if auto]


def _group_lines(lines: list[Line], per_piece: int, breaks: WordBreaks | None) -> list[list[Line]]:
    """行を片へまとめる。語時刻の間があるときは、片数を増やさない範囲で間の位置で切る。"""
    ends = list(accumulate(len("".join(text.split())) for text, _ in lines))
    pieces: list[list[Line]] = []
    first = 0
    while first < len(lines):
        take = min(per_piece, len(lines) - first)
        rest = len(lines) - first
        if breaks and rest > per_piece and not (breaks.get(ends[first + take - 1]) or (0, False))[1]:
            needed = -(-rest // per_piece)
            for shorter in range(take - 1, 0, -1):
                paused = (breaks.get(ends[first + shorter - 1]) or (0, False))[1]
                if paused and 1 + -(-(rest - shorter) // per_piece) <= needed:
                    take = shorter
                    break
        pieces.append(lines[first:first + take])
        first += take
    return pieces


def _word_boundaries_cs(
    pieces: list[list[Line]], breaks: WordBreaks, start_cs: int, end_cs: int, floor: int,
) -> list[int] | None:
    """各片の切り替え時刻を語の境目に合わせる。対応する語が無ければ None。"""
    offsets = list(accumulate(sum(len("".join(text.split())) for text, _ in piece) for piece in pieces))
    positions = sorted(breaks)
    out: list[int] = []
    previous = start_cs
    for index, offset in enumerate(offsets[:-1]):
        at = bisect_left(positions, offset)
        near = positions[max(0, at - 1):at + 1]
        if not near:
            return None
        position = min(near, key=lambda p: (abs(p - offset), p))
        cut = round(breaks[position][0] / 10)
        cut = max(previous + floor, min(end_cs - floor * (len(pieces) - 1 - index), cut))
        out.append(cut)
        previous = cut
    return out


def split_speech(
    lines: list[Line], max_lines: int, start_cs: int, end_cs: int, breaks: WordBreaks | None = None,
) -> list[tuple[int, int, list[Line]]]:
    """行数上限を超える発話を、時間順に連続する片へ分ける。

    自動改行で生じた末尾の1〜3文字は、可能なら前の行と同じ片に入れる。
    breaks（`word_breaks`）があれば、切り替えを語の開始時刻に合わせる（0.4秒以上の間がある位置を優先）。
    無ければ、時間は空白を除く文字数に比例させる。最短1秒（全体が足りなければ均等）に満たない片は
    最短へ固定し、残りを他の片へ比例配分する。片数がセンチ秒数を超える極端な場合だけ、
    本文を落とさないため行数上限を超えてまとめる。
    """
    if not lines:
        return []
    total = max(1, end_cs - start_cs)
    per_piece = max_lines
    while -(-len(lines) // per_piece) > total:
        per_piece += 1
    pieces = _group_lines(lines, per_piece, breaks)
    if len(pieces) > 1 and len(pieces[-1]) == 1 and len(pieces[-2]) > 1:
        tail_text, _ = pieces[-1][0]
        _, auto_break = pieces[-2][-1]
        if auto_break and len(_clusters(tail_text.strip())) <= 3:
            pieces[-1].insert(0, pieces[-2].pop())
    weights = [max(1, sum(len("".join(text.split())) for text, _ in piece)) for piece in pieces]
    floor = max(1, min(_MIN_PIECE_CS, total // len(pieces)))

    if breaks and len(pieces) > 1:
        cuts = _word_boundaries_cs(pieces, breaks, start_cs, start_cs + total, floor)
        if cuts is not None:
            edges = [start_cs, *cuts, start_cs + total]
            return [(edges[i], edges[i + 1], piece) for i, piece in enumerate(pieces)]

    pinned: set[int] = set()
    while True:
        remaining = total - floor * len(pinned)
        weight_sum = sum(w for i, w in enumerate(weights) if i not in pinned)
        short = {i for i, w in enumerate(weights) if i not in pinned and remaining * w < floor * weight_sum}
        if not short:
            break
        pinned |= short

    out: list[tuple[int, int, list[Line]]] = []
    fixed = used = 0
    cursor = start_cs
    for index, piece in enumerate(pieces):
        if index in pinned:
            fixed += floor
        else:
            used += weights[index]
        # 累積値から境界を求め、丸め誤差を溜めない。
        end = start_cs + fixed + (remaining * used // weight_sum if weight_sum else 0)
        if index == len(pieces) - 1:
            end = start_cs + total
        out.append((cursor, end, piece))
        cursor = end
    return out


def format_ass_cs(cs: int) -> str:
    """センチ秒を ASS の `H:MM:SS.CC` 時刻表記へ変換する。"""
    cs = max(0, int(cs))
    s, cs = divmod(cs, 100)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02}:{s:02}.{cs:02}"


def clamp_ass_cs_pair(start_ms: int, end_ms: int, duration_ms: int) -> tuple[int, int]:
    """10ms単位（センチ秒）丸め後も Start < End（最低10ms）かつ媒体長以内を保証する。"""
    max_cs = max(1, int(duration_ms) // 10)
    start_cs = max(0, min(max_cs, round(max(0, int(start_ms)) / 10)))
    end_cs = max(0, min(max_cs, round(max(0, int(end_ms)) / 10)))
    if end_cs <= start_cs:
        if start_cs < max_cs:
            end_cs = start_cs + 1
        else:
            end_cs = max_cs
            start_cs = max(0, end_cs - 1)
    return start_cs, end_cs
