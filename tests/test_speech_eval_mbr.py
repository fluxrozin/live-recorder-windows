"""正解を使わない候補選択（MBR）の試験（合成データ）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import speech_eval_mbr as mbr  # noqa: E402


def _plain(*texts: str) -> list:
    return [(text, 0, 0) for text in texts]


def test_distance_ignores_droppable_edges_of_both_sides():
    assert mbr.distance(("あいう", 0, 0), ("あえう", 0, 0)) == 1
    assert mbr.distance(("ああい", 2, 0), ("い", 0, 0)) == 0
    assert mbr.distance(("い", 0, 0), ("いうう", 0, 2)) == 0
    assert mbr.distance(("かいう", 1, 0), ("いうえ", 0, 1)) == 0
    assert mbr.distance(("", 0, 0), ("あい", 1, 0)) == 1


def test_select_prefers_current_on_tie_and_follows_agreement():
    same = _plain("はれ", "はれ", "はれ")
    assert set(mbr.select(same, same).values()) == {0}
    outlier = _plain("あめかぜゆき", "はれ", "はれ")
    picked = mbr.select(outlier, outlier)
    assert (picked["M0"], picked["M1"], picked["M2"], picked["M3"], picked["M4"]) == (0, 1, 1, 1, 1)


def test_conservative_keeps_current_below_margin():
    chars = _plain("はれです", "はれでし", "はれでし")
    picked = mbr.select(chars, chars)
    assert picked["M2"] == 1
    assert picked["M4"] == 0


def test_empty_candidates_can_win():
    texts = _plain("ごしちょう", "", "")
    assert mbr.select(texts, texts)["M1"] == 1


def test_gap_share_of_oracle():
    assert abs(mbr.gap_share(0.5, 0.4, 0.3) - 0.5) < 1e-9
    assert mbr.gap_share(0.3, 0.3, 0.3) is None
