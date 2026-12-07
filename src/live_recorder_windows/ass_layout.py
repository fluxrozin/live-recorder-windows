"""統合ASSと拡張ASSで共有する、生成時の折返し・分割の規則（要求§7.10）。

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

Line = tuple[str, bool]  # (行の本文, この行の直後の改行が自動挿入か)


def display_width_em(text: str) -> float:
    """見かけの幅の見積もり（全角＝1、半角＝0.55）。"""
    return sum(1.0 if unicodedata.east_asian_width(ch) in {"W", "F"} else 0.55 for ch in text)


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


def _joins_previous(text: str, pos: int) -> bool:
    """結合文字・異体字セレクタ・ZWJ連結など、直前の文字と分けてはいけない位置か。"""
    ch = text[pos]
    return (
        unicodedata.category(ch).startswith("M")
        or ch == "\u200d"
        or text[pos - 1] == "\u200d"
        or "\U0001f3fb" <= ch <= "\U0001f3ff"
    )


def _break_position(text: str, max_em: float) -> int:
    used = 0.0
    fit = 0
    for ch in text:
        used += display_width_em(ch)
        if used > max_em and not ch.isspace():
            break
        fit += 1
    fit = max(1, fit)
    if fit >= len(text):
        return len(text)

    # 句読点・閉じ括弧・空白の直後。短すぎる行になる位置は使わない。
    for pos in range(fit, 0, -1):
        if display_width_em(text[:pos]) < max_em * 0.5:
            break
        prev, nxt = text[pos - 1], text[pos]
        if (prev in _BREAK_AFTER or prev.isspace()) and not nxt.isspace() and nxt not in _NOT_AT_LINE_START:
            return pos

    pos = fit
    if _is_ascii_word(text[pos - 1]) and _is_ascii_word(text[pos]):
        start = pos
        while start > 0 and _is_ascii_word(text[start - 1]):
            start -= 1
        if start > 0:
            return start
    while pos > 1 and (text[pos] in _NOT_AT_LINE_START or _joins_previous(text, pos)):
        pos -= 1
    return pos


def wrap_ass_text(escaped: str, max_em: float) -> list[Line]:
    """折返し後の行。空白は行末に残すので、自動改行を除いて連結すると元の本文に戻る。"""
    lines: list[Line] = []
    for paragraph in escaped.split("\\N"):
        rest = paragraph
        if not rest.strip():
            continue
        while display_width_em(rest.rstrip()) > max_em:
            pos = _break_position(rest, max_em)
            if pos >= len(rest):
                break
            lines.append((rest[:pos], True))
            rest = rest[pos:]
        lines.append((rest, False))
    return lines


def join_ass_lines(lines: list[Line]) -> str:
    return "\\N".join(text for text, _ in lines)


def auto_break_indexes(lines: list[Line]) -> list[int]:
    """`join_ass_lines` の結果のうち、自動で入れた `\\N` の順番（0始まり）。"""
    return [index for index, (_, auto) in enumerate(lines[:-1]) if auto]


def split_speech(lines: list[Line], max_lines: int, start_cs: int, end_cs: int) -> list[tuple[int, int, list[Line]]]:
    """行数上限を超える発話を、時間順に連続する片へ分ける。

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
