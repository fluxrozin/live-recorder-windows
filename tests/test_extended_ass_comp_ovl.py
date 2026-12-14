"""拡張ASS 部分補完（op=comp）・重複発話（op=ovl）の合成データ試験。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np

from live_recorder_windows.extended_ass_audio import (
    find_overlap_candidates,
    l2_normalize,
    merge_partial_complements,
)
from live_recorder_windows.extended_ass_render import (
    ExtendedAssMeta,
    ExtendedNoteEvent,
    ExtendedSpeechEvent,
    render_extended_ass,
)
from live_recorder_windows.extended_ass_view import filter_events, parse_extended_ass
from live_recorder_windows.extended_ass_worker import run_worker_pipeline

T_VEC = l2_normalize(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32))
O_VEC = l2_normalize(np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32))
FRAME_MS = 20.0


def _request() -> dict:
    cues = [
        {"index": i, "start_ms": (i - 1) * 4000, "end_ms": (i - 1) * 4000 + 3000, "text": f"発話{i}"}
        for i in range(1, 13)
    ]
    return {
        "standard_cues": cues, "sample_ids": [1, 2, 3], "duration_ms": 48_000,
        "pyannote_model_file": "py.onnx", "wespeaker_model_file": "ws.onnx", "whisper_model_dir": "w",
        "language": "ja", "device": "cpu", "compute_type": "int8",
    }


def _fake_py(_wav, _mf, _dur):
    overlap = np.zeros(2400, dtype=np.float32)
    overlap[1200:1350] = 0.9  # cue7（話者O）内の重複
    overlap[2000:2150] = 0.9  # cue11（話者T）内の重複
    return np.full(2400, 0.9, dtype=np.float32), overlap, FRAME_MS


UTT_VEC = {15_100: T_VEC, 31_100: T_VEC, 40_500: O_VEC, 24_500: O_VEC}


def _fake_emb(_wav, _mf, spans):
    out = {}
    for key, start, _end in spans:
        if key >= 1 and start == (key - 1) * 4000:  # 標準cue
            out[key] = T_VEC if key in (1, 2, 3, 4, 11) else O_VEC
        elif start in UTT_VEC:
            out[key] = UTT_VEC[start]
        else:
            out[key] = T_VEC
    return out


def _fake_reasr(_wav, cands, *_a, **_k):
    out = [
        {"kind": "recovered", "start_ms": 15_100, "end_ms": 15_700, "text": "の補完"},   # cue4（T）の直後・同一話者
        {"kind": "recovered", "start_ms": 31_100, "end_ms": 31_700, "text": "別人の補完"},  # cue8（O）の直後だが話者Tの声
    ]
    for cand in cands:
        if cand.get("overlap_cue_id") == 11:
            out.append({"kind": "recovered", "start_ms": 40_500, "end_ms": 41_500,
                        "text": "相づち", "overlap_cue_id": 11, "avg_logprob": -0.4})
        if cand.get("overlap_cue_id") == 7:
            out.append({"kind": "recovered", "start_ms": 24_500, "end_ms": 25_500,
                        "text": "同じ声の別読み", "overlap_cue_id": 7})
    return out


def test_pipeline_makes_partial_complement_and_overlap(tmp_path):
    res = run_worker_pipeline(tmp_path / "x.wav", _request(), pyannote_fn=_fake_py,
                              embed_fn=_fake_emb, reasr_fn=_fake_reasr)
    std = {e["cue_id"]: e for e in res["standard_events"]}
    # 部分補完：標準cue4へ同一話者の補完を反映した1行。原文はORIG注釈で1回だけ
    assert std[4]["merge_op"] == "partial_complement"
    assert (std[4]["start_ms"], std[4]["end_ms"], std[4]["text"]) == (12_000, 15_700, "発話4の補完")
    origs = [n for n in res["note_events"] if n["note_kind"] == "orig"]
    assert origs == [{"note_kind": "orig", "cue_id": 4, "start_ms": 12_000, "end_ms": 15_000, "text": "発話4"}]
    assert len(res["standard_events"]) == 12 and res["partial_complement_count"] == 1
    # 標準発話の原文は全件残る（補完されなかったcueは標準のまま）
    assert std[5].get("merge_op", "standard") == "standard" and std[5]["text"] == "発話5"
    # 別話者の補完は結合せず新規発話、同じ声の別読みは重複発話にしない、別話者の同時発話だけ重複発話
    ops = [(e.get("merge_op", "new"), e["text"]) for e in res["recovered_events"]]
    assert ops == [("new", "別人の補完"), ("overlap", "相づち")] or sorted(ops) == sorted(
        [("new", "別人の補完"), ("overlap", "相づち")]
    )
    ovl = next(e for e in res["recovered_events"] if e.get("merge_op") == "overlap")
    assert ovl["overlap"] is True and ovl["speaker_id"] == "S01" and res["overlap_count"] == 1
    assert ovl["avg_logprob"] == -0.4
    assert res["overlap_candidate_count"] >= 2


def test_new_complement_outputs_other_speaker_as_unknown(tmp_path):
    """新規補完の他の人は話者不明で出し、根拠スコアは残す。重複発話は話者IDを保つ（2026-12-14 利用者決定）。"""

    def reasr_with_other_voice(wav, cands, *args, **kwargs):
        # 24.5秒は他の人の声（O_VEC）。重複発話ではない新規補完にする
        return [*_fake_reasr(wav, cands, *args, **kwargs),
                {"kind": "recovered", "start_ms": 24_500, "end_ms": 26_500, "text": "他の人の新規"}]

    res = run_worker_pipeline(tmp_path / "x.wav", _request(), pyannote_fn=_fake_py,
                              embed_fn=_fake_emb, reasr_fn=reasr_with_other_voice)
    rows = {e["text"]: e for e in res["recovered_events"]}
    new = rows["他の人の新規"]
    assert "merge_op" not in new
    assert (new["speaker_role"], new["speaker_id"], new["speaker_quality"]) == ("unknown", None, "uncertain")
    assert new["speaker_short"] is False  # 2秒の発話なので「短くて判定できない」扱いにしない
    assert new["sim_target"] is not None and new["sim_other"] is not None
    assert (rows["相づち"]["speaker_role"], rows["相づち"]["speaker_id"]) == ("other", "S01")


def test_overlap_is_not_added_when_host_cue_speaker_is_unknown(tmp_path):
    """所属cueの話者が不明なら別人と判断できないので、重複発話を足さない（R-3、安全側）。"""

    def emb_without_cue11(wav, mf, spans):
        out = _fake_emb(wav, mf, spans)
        out.pop(11, None)  # cue11 の埋め込みが取れず、話者不明になる
        return out

    res = run_worker_pipeline(tmp_path / "x.wav", _request(), pyannote_fn=_fake_py,
                              embed_fn=emb_without_cue11, reasr_fn=_fake_reasr)
    std = {e["cue_id"]: e for e in res["standard_events"]}
    assert std[11]["speaker_id"] is None
    assert res["overlap_candidate_count"] >= 1
    assert not [e for e in res["recovered_events"] if e.get("merge_op") == "overlap"]
    assert res["overlap_count"] == 0
    assert "相づち" not in [e["text"] for e in res["recovered_events"]]


def test_merge_partial_complements_guards():
    base = {"cue_id": 1, "start_ms": 1000, "end_ms": 2000, "text": "あ", "speaker_role": "target_candidate",
            "speaker_id": "T01", "asr_quality": "normal", "ambiguous_conflict": False}
    utt = {"start_ms": 2100, "end_ms": 2600, "text": "い", "speaker_role": "target_candidate", "speaker_id": "T01"}
    evs, rest, notes = merge_partial_complements(standard_events=[base], recovered_events=[utt])
    assert evs[0]["text"] == "あい" and evs[0]["end_ms"] == 2600 and rest == [] and notes[0]["text"] == "あ"
    # 離れすぎ・話者不明・別話者・判定不能・サンプル・重複発話は結合しない
    far = dict(utt, start_ms=2600, end_ms=3000)
    for bad_utt, bad_ev in [
        (far, base), (dict(utt, speaker_role="unknown", speaker_id=None), base),
        (dict(utt, speaker_id="S01"), base), (utt, dict(base, ambiguous_conflict=True)),
        (utt, dict(base, speaker_role="target_sample")), (dict(utt, merge_op="overlap"), base),
    ]:
        evs, rest, notes = merge_partial_complements(standard_events=[bad_ev], recovered_events=[bad_utt])
        assert rest == [bad_utt] and notes == [] and evs[0]["text"] == "あ"


def test_find_overlap_candidates_limits():
    sp = np.full(500, 0.9, dtype=np.float32)
    ov = np.zeros(500, dtype=np.float32)
    ov[100:160] = 0.9  # 1200ms
    ov[300:320] = 0.9  # 400ms（短すぎる）
    cues = [{"index": 1, "start_ms": 1000, "end_ms": 4000, "text": "a"}, {"index": 2, "start_ms": 5800, "end_ms": 7000, "text": "b"}]
    got = find_overlap_candidates(speech_prob=sp, overlap_prob=ov, frame_ms=FRAME_MS, standard_cues=cues,
                                  overlap_ratios={1: 0.5, 2: 0.5})
    assert [(c["overlap_cue_id"], c["start_ms"], c["end_ms"]) for c in got] == [(1, 2000, 3200)]
    assert find_overlap_candidates(speech_prob=sp, overlap_prob=ov, frame_ms=FRAME_MS, standard_cues=cues,
                                   overlap_ratios={1: 0.1}) == []
    assert find_overlap_candidates(speech_prob=sp, overlap_prob=ov, frame_ms=FRAME_MS, standard_cues=cues,
                                   overlap_ratios={1: 0.5}, skip_cue_ids={1}) == []


def test_five_ops_are_distinguishable_in_file_view_and_check(tmp_path):
    meta = ExtendedAssMeta(
        session_id="s", segment_id="g", segment_no=1, duration_ms=60_000, started_at=None, sync_method=None,
        speech_generation="1-2", speech_from_last_good=False, samples=[], srt_state="valid", sync_offset_ms=0,
        timeline_shift_enabled=True, timeline_shifts=[], media_write_delta_ms=None, received_fallback_count=0,
        outside_comment_count=0, gap_excluded_comment_count=0, collection_gaps=[], result_kind="completed",
        partial_reasons=[], sample_quality_issues=[], models_used={}, speech_language="ja", speech_device="cpu",
    )
    kw = {"speaker_role": "target_candidate", "speaker_id": "T01"}
    speech = [
        ExtendedSpeechEvent("E0001", 1000, 2000, "標準", standard_cue_id=1, **kw),
        ExtendedSpeechEvent("E0002", 3000, 4000, "分割前", standard_cue_id=2, merge_op="split", **kw),
        ExtendedSpeechEvent("E0003", 4000, 5000, "分割後", standard_cue_id=2, merge_op="split", **kw),
        ExtendedSpeechEvent("E0004", 6000, 8000, "補完済み本文", standard_cue_id=3, merge_op="partial_complement", **kw),
        ExtendedSpeechEvent("E0005", 9000, 10000, "新規", merge_op="new", **kw),
        ExtendedSpeechEvent("E0006", 6500, 7500, "相づち", merge_op="overlap", overlap=True,
                            speaker_role="other", speaker_id="S01"),
    ]
    notes = [
        ExtendedNoteEvent("N0001", 3000, 5000, "分割前分割後", note_kind="orig", standard_cue_id=2),
        ExtendedNoteEvent("N0002", 6000, 7000, "補完済み", note_kind="orig", standard_cue_id=3),
    ]
    settings = {"speech_font_size": 48, "comment_font_size": 36, "outline_width": 2, "shadow_width": 1, "font_name": "X"}
    content = render_extended_ass(meta=meta, speech_events=speech, note_events=notes, comment_events=[],
                                  width=1920, height=1080, ass_settings=settings).decode("utf-8-sig")
    assert "op=comp" in content and "op=ovl" in content and "op=split" in content and "op=new" in content
    events = parse_extended_ass(content)["events"]
    ops = {e["event_id"]: e["op"] for e in events if e["kind"] == "speech"}
    assert ops == {"E0001": "standard", "E0002": "split", "E0003": "split", "E0004": "partial_complement",
                   "E0005": "new", "E0006": "overlap"}
    comp = next(e for e in events if e.get("event_id") == "E0004")
    assert [n["body"] for n in comp["notes"]] == ["補完済み"]  # 原文は1回だけ併記
    edited = filter_events(events, tag="edited")
    assert {e["event_id"] for e in edited} == {"E0002", "E0003", "E0004", "E0005", "E0006"}
    assert {e["event_id"] for e in filter_events(events, tag="partial_complement")} == {"E0004"}
    assert {e["event_id"] for e in filter_events(events, tag="overlap_op")} == {"E0006"}

    spec = importlib.util.spec_from_file_location(
        "extended_ass_eval", Path(__file__).resolve().parents[1] / "scripts" / "extended_ass_eval.py",
    )
    ev_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ev_mod)
    srt = tmp_path / "speech.srt"
    srt.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n標準\n\n2\n00:00:03,000 --> 00:00:05,000\n分割前分割後\n\n"
        "3\n00:00:06,000 --> 00:00:07,000\n補完済み\n",
        encoding="utf-8",
    )
    ass = tmp_path / "a_extended.ass"
    ass.write_text(content, encoding="utf-8-sig")
    result = ev_mod.run_check(ass, srt, None)
    assert result["ok"] is True, result
