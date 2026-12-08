"""時刻の出所を替える比較の試験（合成データ。モデル・GPUは使わない）。"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import speech_eval_aligners as aligners  # noqa: E402

VOCAB = {"<unk>": 0, "で": 1, "す": 2, "です": 3, "あ": 4}


def emissions(path: list[int], size: int = 5) -> np.ndarray:
    table = np.full((len(path), size), np.log(0.01))
    table[np.arange(len(path)), path] = np.log(0.96)
    return table


def test_tokenize_skips_unknown_letters_and_uses_longest_piece():
    assert aligners.tokenize("です漢あ", VOCAB, False) == [("で", 1), ("す", 2), ("あ", 4)]
    assert aligners.tokenize("です漢あ", VOCAB, True) == [("です", 3), ("あ", 4)]


def test_viterbi_spans_cover_only_non_blank_frames():
    table = emissions([0, 1, 1, 0, 0, 2, 0])
    assert aligners.viterbi_spans(table, [1, 2]) == [(1, 3), (5, 6)]


def test_viterbi_spans_need_a_blank_between_repeated_tokens():
    assert aligners.viterbi_spans(emissions([4, 4, 0, 4]), [4, 4]) == [(0, 2), (3, 4)]
    assert aligners.viterbi_spans(emissions([4, 4]), [4, 4]) is None


def test_viterbi_spans_move_directly_between_different_tokens():
    assert aligners.viterbi_spans(emissions([1, 2]), [1, 2]) == [(0, 1), (1, 2)]


def test_ctc_words_remove_the_padding_and_stay_inside_the_chunk():
    path = [0] * 60
    path[10], path[30], path[59] = 1, 2, 4
    words = aligners.ctc_words(emissions(path), "です漢あ", VOCAB, False, 0.5)
    assert words == [("で", 0.0, 0.0), ("す", 0.1, 0.12), ("あ", 0.5, 0.5)]


def test_prepare_input_pads_and_normalizes():
    result = aligners.prepare_input(np.ones(1600, dtype=np.float32))
    assert result.shape == (1, 1600 + 16000)
    assert result.dtype == np.float32
    assert abs(float(result.mean())) < 1e-4 and abs(float(result.var()) - 1) < 1e-3


def test_common_labels_keep_only_utterances_every_method_matched():
    from speech_eval_score import Method

    first, second = Method(), Method()
    first.cues["r"] = [{"start_ms": 0, "end_ms": 1000}, {"start_ms": 2000, "end_ms": 3000}]
    second.cues["r"] = [{"start_ms": 0, "end_ms": 1000}]
    window = {"id": "w", "recording": "r"}
    labels = {"w": {"speaker": "T", "boundaries": [[0, 900], [2000, 2900]]}}
    assert aligners.common_labels([window], labels, [first, second])["w"]["boundaries"] == [[0, 900]]


def test_evaluate_next_plan_follows_prefixed_adoption_and_nano_rules():
    def _pair(start_med="改善", end_med="改善", ge1s="差は不明", start_p95="差は不明", end_p95="差は不明"):
        return {"boundary_common": {
            "start_median_ms": {"verdict": start_med},
            "end_median_ms": {"verdict": end_med},
            "edges_ge_1000ms_count": {"verdict": ge1s},
            "start_p95_ms": {"verdict": start_p95},
            "end_p95_ms": {"verdict": end_p95},
        }}

    # 両方通過・nano に 2.0 からの悪化なし → nano を選択
    both_ok = aligners.evaluate_next_plan({
        "A->cohere-2": _pair(),
        "A->cohere-2-nano": _pair(),
        "cohere-2->cohere-2-nano": _pair(start_med="差は不明", end_med="差は不明"),
    })
    assert both_ok["adopt_e1"] is True and both_ok["selected_candidate"] == "cohere-2-nano"

    # 両方通過だが nano が 1秒以上件数で 2.0 より悪化 → 2.0 を選択
    nano_worse = aligners.evaluate_next_plan({
        "A->cohere-2": _pair(),
        "A->cohere-2-nano": _pair(),
        "cohere-2->cohere-2-nano": _pair(start_med="差は不明", end_med="差は不明", ge1s="悪化"),
    })
    assert nano_worse["adopt_e1"] is True and nano_worse["selected_candidate"] == "cohere-2"
    assert nano_worse["nano_regressed_vs_2_0"] == ["edges_ge_1000ms_count"]

    # nano が本文不一致で失格なら 2.0 へフォールバック
    disq = aligners.evaluate_next_plan(
        {"A->cohere-2": _pair(), "A->cohere-2-nano": _pair()},
        disqualified={"cohere-2-nano": ["c1"]},
    )
    assert disq["selected_candidate"] == "cohere-2"
    assert disq["checks"]["cohere-2-nano"]["disqualified"] is True

    # 両方とも中央値の改善条件を満たさない → 不採用
    none_ok = aligners.evaluate_next_plan({
        "A->cohere-2": _pair(end_med="差は不明"),
        "A->cohere-2-nano": _pair(ge1s="悪化"),
    })
    assert none_ok["adopt_e1"] is False and none_ok["selected_candidate"] is None


def test_new_kit_build_and_score_end_to_end_without_ctc(tmp_path):
    import json

    from live_recorder_windows.subtitles import render_speech_srt

    kit_dir = tmp_path / "new-kit"
    base_dir = kit_dir / "align-a"
    out_dir = kit_dir / "aligners"
    base_dir.mkdir(parents=True)
    out_dir.mkdir(parents=True)

    # 6窓（境界あり・タグ付き）。現行 align-a は開始・終了とも +1.0秒ずれ、E1-2.0 / E1-nano は正解一致。
    windows = []
    labels = {}
    base_cues = []
    chunk_rows = []
    for i in range(6):
        w_start = i * 20_000
        w_end = w_start + 8_000
        t_start = w_start + 1_000
        t_end = w_start + 4_000
        wid = f"w{i}"
        windows.append({
            "id": wid, "recording": "new1", "clip": "new1_c1",
            "start_ms": w_start, "end_ms": w_end, "stratum": "plain",
            "weight": 1.0, "boundary": True, "split": "dev", "features": [],
        })
        tags = ["bgm", "overlap"] if i % 2 == 0 else ["quiet"]
        labels[wid] = {
            "speaker": "T", "text": "あいうえお", "text_confirmed": True,
            "boundaries": [[t_start, t_end]], "tags": tags,
        }
        base_cues.append({"start_ms": t_start + 1_000, "end_ms": t_end + 1_000, "text": "あいうえお"})
        chunk_rows.append({
            "start": w_start / 1000.0, "end": w_end / 1000.0,
            "text": "あいうえお", "owners": [i] * 5,
            "words": [("あいうえお", 1.0, 4.0)],
        })

    kit = {
        "version": 1, "windows": windows,
        "recordings": {"new1": {
            "label": "新録画1", "split": "dev", "duration_ms": 130_000, "width": 1080, "height": 1920,
            "clips": [{"id": "new1_c1", "start_ms": 0, "end_ms": 130_000, "audio": "audio/new1_c1.wav"}],
        }},
    }
    (kit_dir / "windows.json").write_text(json.dumps(kit, ensure_ascii=False), encoding="utf-8")
    (kit_dir / "labels.json").write_text(json.dumps({"labels": labels}, ensure_ascii=False), encoding="utf-8")
    (base_dir / "new1_c1_speech.srt").write_bytes(render_speech_srt(base_cues, 130_000))
    (base_dir / "new1_c1_cues.json").write_text(json.dumps({"cues": base_cues}, ensure_ascii=False), encoding="utf-8")

    for name in ("cohere-2", "cohere-2-nano"):
        (out_dir / f"{name}.words.json").write_text(json.dumps({
            "meta": {"name": name, "device": "GPU"},
            "clips": {"new1_c1": chunk_rows},
        }, ensure_ascii=False), encoding="utf-8")

    built = aligners.build(out_dir, kit_dir=kit_dir)
    assert set(built) == {"cohere-2", "cohere-2-nano"}
    assert built["cohere-2"]["clips_with_identical_text"] == 1
    assert built["cohere-2-nano"]["clips_with_identical_text"] == 1

    scored = aligners.score(out_dir, kit_dir=kit_dir, splits=("dev",), replicates=200)
    assert scored["disqualified"] == {}
    dev = scored["dev"]
    assert dev["by_tag"]["bgm"]["windows"] == 3
    assert dev["by_tag"]["quiet"]["windows"] == 3
    assert dev["by_tag"]["bg_voice"]["windows"] == 0
    assert dev["next_plan_decision"]["adopt_e1"] is True
    assert dev["next_plan_decision"]["selected_candidate"] == "cohere-2-nano"

    # nano の SRT 本文を1文字でも改変すると失格になり、2.0 のみが選ばれる
    bad_cues = [{**base_cues[0], "text": "あいうえX"}, *base_cues[1:]]
    (out_dir / "cohere-2-nano" / "new1_c1_speech.srt").write_bytes(render_speech_srt(bad_cues, 130_000))
    rescored = aligners.score(out_dir, kit_dir=kit_dir, splits=("dev",), replicates=200)
    assert rescored["disqualified"] == {"cohere-2-nano": ["new1_c1"]}
    assert rescored["dev"]["next_plan_decision"]["selected_candidate"] == "cohere-2"
