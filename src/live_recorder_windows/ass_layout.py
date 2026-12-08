"""統合ASSと拡張ASSで共有する、生成時の折返し・分割・時刻丸めの規則（要求§7.10）。

libass / VSFilter は空白でしか折り返さないため、日本語は生成時に `\\N` を入れる。
入力は `_escape_ass` / `escape_ass_text` 済みの文字列（バックスラッシュは `\\N` だけ）。
"""

from __future__ import annotations

import unicodedata

_LINE_FILL = 0.9
# 分割した発話1片の最短表示。全体がこれに満たない場合は均等配分になる。
_MIN_PIECE_CS = 100
# この直後は改行位置として優先する（行頭にも置かない）。
_BREAK_AFTER = set("、。，．！？!?…‥）」』】］｝〉》〕)]}")
# 行頭禁則（強制改行でもこの直前では切らない）。
_NOT_AT_LINE_START = _BREAK_AFTER | set("・：；:;,.ーぁぃぅぇぉっゃゅょァィゥェォッャュョ々")
# 行末禁則（開き括弧を行末に残さない。次行の先頭へ回す）。
_OPENING_BRACKETS = set("「『（【［｛〈《〔([{")

Line = tuple[str, bool]  # (行の本文, この行の直後の改行が自動挿入か)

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


def _cluster_width(cluster: str) -> float:
    """1クラスタの見かけの幅（全角相当＝1、半角相当＝0.55）。ZWJ連結・結合文字は先頭文字で判定する。"""
    if len(cluster) == 2 and _is_regional_indicator(cluster[0]) and _is_regional_indicator(cluster[1]):
        return 1.0
    if "\ufe0f" in cluster or "\u20e3" in cluster:
        return 1.0
    return 1.0 if unicodedata.east_asian_width(cluster[0]) in {"W", "F", "A"} else 0.55


def display_width_em(text: str) -> float:
    """見かけの幅の見積もり。ZWJ連結・国旗・絵文字異体字(VS16)・EAW全角/曖昧は1文字幅、結合文字・肌色修飾子は幅0とする。"""
    return sum(_cluster_width(cluster) for cluster in _clusters(text))


def line_width_em(width: int, margin_h: int, font_size: int) -> float:
    """1行に入れる幅。左右余白を除いた幅の約9割。"""
    return max(1.0, (width - margin_h * 2) * _LINE_FILL / max(font_size, 1))


def speech_max_lines(width: int, height: int) -> int:
    return 3 if height > width else 2


def speech_stack_height(width: int, height: int, font_size: int) -> int:
    """コメントレーンの下に確保する発話の高さ（行数上限＋余白）。"""
    return round(font_size * (speech_max_lines(width, height) + 0.8))


def _is_ascii_word(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch in "'_")


def _avoid_opening_bracket_at_end(clusters: list[str], pos: int) -> int:
    """開き括弧が行末（pos直前）に残るなら、行頭へ回すため位置を前へ動かす。"""
    while pos > 1 and clusters[pos - 1] in _OPENING_BRACKETS:
        pos -= 1
    return pos


def _break_position(clusters: list[str], max_em: float) -> int:
    used = 0.0
    fit = 0
    for cluster in clusters:
        used += _cluster_width(cluster)
        if used > max_em and not cluster.isspace():
            break
        fit += 1
    fit = max(1, fit)
    if fit >= len(clusters):
        return len(clusters)

    # 句読点・閉じ括弧・空白の直後。短すぎる行になる位置は使わない。
    for pos in range(fit, 0, -1):
        if sum(_cluster_width(c) for c in clusters[:pos]) < max_em * 0.5:
            break
        prev, nxt = clusters[pos - 1], clusters[pos]
        if (prev in _BREAK_AFTER or prev.isspace()) and not nxt.isspace() and nxt not in _NOT_AT_LINE_START:
            candidate = _avoid_opening_bracket_at_end(clusters, pos)
            if candidate > 0:
                return candidate

    pos = fit
    if _is_ascii_word(clusters[pos - 1]) and _is_ascii_word(clusters[pos]):
        start = pos
        while start > 0 and _is_ascii_word(clusters[start - 1]):
            start -= 1
        if start > 0:
            pos = start
    while pos > 1 and clusters[pos] in _NOT_AT_LINE_START:
        pos -= 1
    return max(1, _avoid_opening_bracket_at_end(clusters, pos))


def _rstrip_width(clusters: list[str]) -> float:
    end = len(clusters)
    while end > 0 and clusters[end - 1].isspace():
        end -= 1
    return sum(_cluster_width(c) for c in clusters[:end])


def _rebalance_tail(lines: list[Line], max_em: float) -> list[Line]:
    """行数が上限内に収まるとき、最終行に1〜3文字だけ残る分割を避けて行の長さをそろえる。"""
    if len(lines) < 2:
        return lines
    last_text, _ = lines[-1]
    stripped_last = last_text.rstrip()
    if not stripped_last or len(stripped_last) > 3:
        return lines
    prev_text, _ = lines[-2]
    combined = _clusters(prev_text + last_text)
    total = sum(_cluster_width(c) for c in combined)
    target = max(1.0, total / 2)
    cap = min(max_em, target)
    pos = _break_position(combined, cap)
    if pos <= 0 or pos >= len(combined):
        return lines
    if sum(_cluster_width(c) for c in combined[:pos]) > max_em:
        return lines
    if _rstrip_width(combined[pos:]) > max_em:
        return lines
    new_last = "".join(combined[pos:])
    if len(new_last.rstrip()) <= 3:
        return lines
    new_first = "".join(combined[:pos])
    return lines[:-2] + [(new_first, True), (new_last, lines[-1][1])]


def _wrap_paragraph(paragraph: str, max_em: float, max_lines: int | None) -> list[Line]:
    rest = _clusters(paragraph)
    out: list[Line] = []
    while _rstrip_width(rest) > max_em:
        pos = _break_position(rest, max_em)
        if pos >= len(rest):
            break
        out.append(("".join(rest[:pos]), True))
        rest = rest[pos:]
    out.append(("".join(rest), False))
    if max_lines and 1 < len(out) <= max_lines:
        out = _rebalance_tail(out, max_em)
    return out


def wrap_ass_text(escaped: str, max_em: float, max_lines: int | None = None) -> list[Line]:
    """折返し後の行。空白は行末に残すので、自動改行を除いて連結すると元の本文に戻る。

    max_lines を渡すと、折返し後の行数がその上限内に収まる場合に限り、最終行に1〜3文字だけ
    残る分割を避けて行の長さをそろえる（上限を超える発話は `split_speech` で複数片へ分ける）。
    """
    lines: list[Line] = []
    for paragraph in escaped.split("\\N"):
        if not paragraph.strip():
            continue
        lines.extend(_wrap_paragraph(paragraph, max_em, max_lines))
    return lines


def join_ass_lines(lines: list[Line]) -> str:
    return "\\N".join(text for text, _ in lines)


def auto_break_indexes(lines: list[Line]) -> list[int]:
    """`join_ass_lines` の結果のうち、自動で入れた `\\N` の順番（0始まり）。"""
    return [index for index, (_, auto) in enumerate(lines[:-1]) if auto]


def split_speech(lines: list[Line], max_lines: int, start_cs: int, end_cs: int) -> list[tuple[int, int, list[Line]]]:
    """行数上限を超える発話を、時間順に連続する片へ分ける。

    自動改行で生じた末尾の1〜3文字は、可能なら前の行と同じ片に入れる。
    時間は空白を除く文字数に比例させる。最短1秒（全体が足りなければ均等）に満たない片は
    最短へ固定し、残りを他の片へ比例配分する。片数がセンチ秒数を超える極端な場合だけ、
    本文を落とさないため行数上限を超えてまとめる。
    """
    if not lines:
        return []
    total = max(1, end_cs - start_cs)
    per_piece = max_lines
    while -(-len(lines) // per_piece) > total:
        per_piece += 1
    pieces = [lines[i:i + per_piece] for i in range(0, len(lines), per_piece)]
    if len(pieces) > 1 and len(pieces[-1]) == 1 and len(pieces[-2]) > 1:
        tail_text, _ = pieces[-1][0]
        _, auto_break = pieces[-2][-1]
        if auto_break and len(_clusters(tail_text.strip())) <= 3:
            pieces[-1].insert(0, pieces[-2].pop())
    weights = [max(1, sum(len("".join(text.split())) for text, _ in piece)) for piece in pieces]
    floor = max(1, min(_MIN_PIECE_CS, total // len(pieces)))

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
