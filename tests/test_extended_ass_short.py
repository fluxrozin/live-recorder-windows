"""拡張ASS 段階D：短い発話の対象話者しきい値と short=1 フラグ。"""

from __future__ import annotations

import math

import numpy as np
import pytest

from live_recorder_windows.extended_ass_audio import (
    attribute_standard_cues,
    classify_embedding,
    short_speaker_relax,
)
from live_recorder_windows.extended_ass_render import ExtendedSpeechEvent, format_speech_effect
from live_recorder_windows.extended_ass_view import parse_extended_ass

DIM = 16


def _basis(i: int) -> np.ndarray:
    v = np.zeros(DIM, dtype=np.float32)
    v[i] = 1.0
    return v


def _vec(sim_target: float, sim_other: float = 0.0, *, noise_axis: int = 5) -> np.ndarray:
    """対象軸 e0・対抗軸 e1 とのコサイン類似度を指定した単位ベクトル。"""
    rest = math.sqrt(max(0.0, 1.0 - sim_target**2 - sim_other**2))
    return (sim_target * _basis(0) + sim_other * _basis(1) + rest * _basis(noise_axis)).astype(np.float32)


@pytest.mark.parametrize(
    ("duration_ms", "expected"),
    [(None, 0.0), (5_000, 0.0), (1_500, 0.0), (1_000, 0.035), (500, 0.07), (100, 0.07)],
)
def test_short_speaker_relax_is_linear_below_1_5s(duration_ms, expected):
    assert short_speaker_relax(duration_ms) == pytest.approx(expected)


def test_short_utterance_lowers_only_target_threshold():
    ref = _basis(0)
    # 単独配信（対抗重心なし）：0.48 は 0.52 未満で不明、0.5秒なら 0.45 以上で対象
    vec = _vec(0.48)
    assert classify_embedding(vec, ref, []) == ("unknown", None)
    assert classify_embedding(vec, ref, [], duration_ms=2_000) == ("unknown", None)
    assert classify_embedding(vec, ref, [], duration_ms=1_000) == ("unknown", None)  # 0.485 未満
    assert classify_embedding(vec, ref, [], duration_ms=500) == ("target_candidate", "T01")

    # 対比判定：参照しきい値は下がるがマージン 0.10 は維持する
    others = [("S01", _basis(1))]
    assert classify_embedding(_vec(0.45, 0.20), ref, others, duration_ms=500) == ("target_candidate", "T01")
    assert classify_embedding(_vec(0.45, 0.20), ref, others) == ("unknown", None)
    assert classify_embedding(_vec(0.45, 0.40), ref, others, duration_ms=500) == ("unknown", None)
    # 他話者帰属の条件は緩めない
    assert classify_embedding(_vec(0.20, 0.47), ref, others, duration_ms=500) == ("unknown", None)
    assert classify_embedding(_vec(0.20, 0.55), ref, others, duration_ms=500) == ("other", "S01")


def test_attribution_marks_short_unknown_and_relaxes_short_cues():
    ref = _basis(0)
    cues = [
        {"index": 1, "start_ms": 0, "end_ms": 2_000, "text": "参照1"},
        {"index": 2, "start_ms": 2_000, "end_ms": 4_000, "text": "参照2"},
        {"index": 3, "start_ms": 4_000, "end_ms": 4_800, "text": "短い不明"},
        {"index": 4, "start_ms": 5_000, "end_ms": 8_000, "text": "長い不明"},
        {"index": 5, "start_ms": 8_000, "end_ms": 8_600, "text": "短い対象"},
    ]
    embeddings = {1: ref, 2: ref, 3: _vec(0.40), 4: _vec(0.40, noise_axis=6), 5: _vec(0.48, noise_axis=7)}
    out = attribute_standard_cues(cues=cues, sample_ids=[1, 2], embeddings=embeddings)
    assert out["other_centroids"] == []
    by_id = {ev["cue_id"]: ev for ev in out["attributed"]}
    assert by_id[3]["speaker_role"] == "unknown" and by_id[3]["speaker_short"] is True
    assert by_id[4]["speaker_role"] == "unknown" and by_id[4]["speaker_short"] is False
    assert by_id[5]["speaker_role"] == "target_candidate" and by_id[5]["speaker_short"] is False
    assert "speaker_short" not in by_id[1]  # 参照サンプル行には付けない


def test_short_flag_rendered_only_for_unknown_and_parsed_by_viewer():
    unk = ExtendedSpeechEvent(
        event_id="E0001", start_ms=0, end_ms=800, text="短い", standard_cue_id=3,
        speaker_quality="uncertain", speaker_short=True, sim_target=0.4,
    )
    effect = format_speech_effect(unk)
    assert effect == "id=E0001;cue=3;sq=unc;short=1;st=0.40"
    tgt = ExtendedSpeechEvent(
        event_id="E0002", start_ms=0, end_ms=800, text="短い", standard_cue_id=4,
        speaker_role="target_candidate", speaker_id="T01", speaker_short=True,
    )
    assert "short=1" not in format_speech_effect(tgt)

    content = "\n".join([
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        f"Dialogue: 1,0:00:00.00,0:00:00.80,Speech,UNK,0,0,0,{effect},短い",
    ])
    event = parse_extended_ass(content)["events"][0]
    assert event["speaker_short"] is True and event["speaker_uncertain"] is True
