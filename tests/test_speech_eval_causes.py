"""原因のタグ付けページの抽出・表示・集計の試験（合成データ。モデル・GPUは使わない）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import speech_eval_causes as causes  # noqa: E402
import speech_eval_offline as offline  # noqa: E402
from speech_eval_score import Method  # noqa: E402


def test_gap_group_uses_what_the_other_models_produced():
    def gap(states, kind=offline.SHORT_GAP):
        return {"states": states, "kind": kind}

    assert causes.gap_group(gap([["ok", "ok"], ["del", "del"]])) == "a"
    assert causes.gap_group(gap([["del"], ["del"]], "区切りの中の6字以上")) == "b"
    assert causes.gap_group(gap([["ok", "del"], ["del", "ok"]])) is None
    assert causes.gap_group(gap([["ok"], ["ok"]], "区切りの中の6字以上")) is None


def _candidate(group: str, split: str, number: int, window: str) -> dict:
    return {"key": f"{group}|{split}|{number}", "window": {"id": window}, "split": split}


def test_draw_takes_fixed_counts_and_never_reuses_a_window():
    pool = {(group, split): [_candidate(group, split, i, f"{split}-{i}") for i in range(20)]
            for group, _count in causes.QUOTAS for split in causes.SPLITS}
    chosen = causes.draw(pool)
    assert len(chosen) == 2 * sum(count for _group, count in causes.QUOTAS)
    assert len({c["window"]["id"] for c in chosen}) == len(chosen)
    assert chosen == causes.draw(pool)


def test_draw_does_not_backfill_a_short_stratum():
    pool = {("b", "dev"): [_candidate("b", "dev", 1, "w1")],
            ("a", "dev"): [_candidate("a", "dev", i, f"x{i}") for i in range(9)]}
    keys = [c["key"].split("|")[0] for c in causes.draw(pool)]
    assert (keys.count("b"), keys.count("a")) == (1, 5)


def test_marked_text_maps_normalized_positions_to_the_raw_text():
    assert causes.marked_text("はい、そうＡだ。", [2, 3, 4]) == [["はい、", False], ["そうＡ", True], ["だ。", False]]


def _methods(texts: list[str]) -> list[Method]:
    methods = []
    for text in texts:
        method = Method()
        method.cues = {"r": [{"start_ms": 1000, "end_ms": 2000, "text": text}]}
        methods.append(method)
    return methods


def test_item_shuffles_models_and_asks_about_current_and_chosen():
    candidate = {"key": "c|w1|2", "group": "c", "case": "improved", "split": "dev", "chosen": 2, "mbr": ["M1"],
                 "window": {"id": "w1", "recording": "r", "start_ms": 1000, "end_ms": 5000}}
    item = causes.item_of(candidate, {"speaker": "T", "text": "てすと"}, _methods(["現", "こ", "き"]), "a.wav", 0)
    assert [item["texts"][item["models"].index(m)] for m in ("large-v3", "cohere", "qwen")] == ["現", "こ", "き"]
    assert sorted(item["models"]["ABC".index(letter)] for letter in item["asked"]) == ["large-v3", "qwen"]
    assert item["focus"] is None
    assert "</script>" not in causes.render_page([{**item, "key": "</script>"}]).split("const items = ")[1].split("\n")[0]


def test_tally_restores_the_chosen_side_and_skips_unjudged_items():
    row = {"group": "c", "case": "worsened", "split": "dev", "asked": ["A", "B"], "models": ["qwen", "large-v3", "x"]}
    report = causes.tally([
        {**row, "answer": {"tags": ["bgm"], "better": "A"}},
        {**row, "answer": {"tags": ["bgm", "clear"], "better": "B"}},
        {**row, "answer": None},
    ])
    entry = report["c-worsened"]["dev"]
    assert (entry["items"], entry["judged"]) == (3, 2)
    assert entry["tags"] == {"bgm": 2, "clear": 1}
    assert entry["better"] == {"chosen": 1, "current": 1}
    assert report["c-worsened"]["all"] == entry
