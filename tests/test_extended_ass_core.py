"""拡張ASS コア層（render / audio / worker）の単体テスト。"""

from __future__ import annotations

import hashlib
import json
import struct
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from live_recorder_windows.extended_ass_audio import (
    agglomerative_cosine_clusters,
    attribute_standard_cues,
    build_speaker_centroids,
    classify_embedding,
    compute_kaldi_fbank,
    compute_rms_dbfs,
    cosine_similarity,
    detect_speaker_switch,
    evaluate_sample_quality,
    filter_reasr_utterance,
    find_unrecognized_candidates,
    is_repetition_loop_text,
    l2_normalize,
    labelled_centroids,
    normalize_for_reasr,
    powerset_to_speech_and_overlap,
    read_wav_slice_float32,
    reasr_rejection_reason,
    speech_balanced_halves,
    split_boundary_candidates,
    wav_duration_ms,
)
from live_recorder_windows.extended_ass_render import (
    EXTENDED_ASS_FORMAT_VERSION,
    ExtendedAssMeta,
    ExtendedCommentEvent,
    ExtendedNoteEvent,
    ExtendedSpeechEvent,
    clamp_ass_cs_pair,
    escape_ass_text,
    format_comment_effect,
    format_note_effect,
    format_speech_effect,
    format_speech_name,
    render_extended_ass,
)
from live_recorder_windows.extended_ass_view import parse_extended_ass
from live_recorder_windows.extended_ass_worker import main as worker_main
from live_recorder_windows.extended_ass_worker import run_worker_pipeline, verify_file_sha256


def _write_test_wav(path: Path, seconds: float = 2.0, freq: float = 440.0, amplitude: float = 0.2) -> None:
    sr = 16_000
    n = int(sr * seconds)
    t = np.arange(n, dtype=np.float32) / sr
    samples = (np.sin(2.0 * np.pi * freq * t) * amplitude * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(samples.tobytes())


@pytest.mark.parametrize("metadata_kib", [0, 4, 16, 64])
def test_render_extended_ass_contract_and_header(metadata_kib: int):
    meta = ExtendedAssMeta(
        session_id="s" * 32,
        segment_id="g" * 32,
        segment_no=1,
        duration_ms=10_000,
        started_at="2026-12-04T00:00:00+00:00",
        sync_method="first_write_observed",
        speech_generation="10-20",
        speech_from_last_good=True,
        samples=[{"cue_id": 1, "start_ms": 1000, "end_ms": 3000}],
        srt_state="valid",
        sync_offset_ms=-250,
        timeline_shift_enabled=True,
        timeline_shifts=[{"media_ms": 5000, "wall_gap_ms": 3000, "kind": "pts_compressed"}],
        media_write_delta_ms=120,
        received_fallback_count=1,
        outside_comment_count=2,
        gap_excluded_comment_count=1,
        collection_gaps=[{
            "job_kind": "recording", "gap_kind": "tail_candidate",
            "started_at": "2026-12-04T00:00:05+00:00", "ended_at": None, "reason": "manual_stop",
        }] * max(1, metadata_kib * 10),
        result_kind="partial",
        partial_reasons=["テスト部分理由"],
        sample_quality_issues=[{"cue_id": 2, "reason": "別話者混入疑い"}],
        models_used={"large-v3": "revA", "pyannote-seg-3": "revB", "wespeaker-resnet34-lm": "revC"},
        speech_language="ja",
        speech_device="cuda",
    )
    speech_events = [
        ExtendedSpeechEvent("E0001", 1000, 3000, "こんにちは\\N{無視}\n次行", standard_cue_id=1, speaker_role="target_sample", speaker_id="T01"),
        ExtendedSpeechEvent("E0002", 4000, 4002, "補完発話", merge_op="new", speaker_role="target_candidate", speaker_id="T01", overlap=True),
        ExtendedSpeechEvent("E0003", 5000, 6000, "別話者", standard_cue_id=2, merge_op="split", speaker_role="other", speaker_id="S01"),
        ExtendedSpeechEvent(
            "E0004", 9998, 10000, "末尾発話", standard_cue_id=3, speaker_role="unknown",
            speaker_quality="uncertain", asr_quality="uncertain", ambiguous_conflict=True, sample_flagged=True,
        ),
        ExtendedSpeechEvent("E0005", 2000, 2500, "   "),  # 空本文は除外
    ]
    note_events = [
        ExtendedNoteEvent("N0001", 5000, 6500, "元標準本文", note_kind="orig", standard_cue_id=2),
        ExtendedNoteEvent("N0002", 7000, 7500, "競合注釈", note_kind="amb"),
        ExtendedNoteEvent("N0003", 7000, 7500, "   "),
    ]
    # 15件のコメントで8レーン上限でも省略ゼロ＆循環割当を確認
    comment_events = [
        ExtendedCommentEvent(f"C{i:04d}", i, 1000, 4000, f"コメント{i}", time_basis="received_fallback" if i == 1 else "posted")
        for i in range(1, 16)
    ] + [ExtendedCommentEvent("C0099", 99, 1000, 2000, "  ")]

    ass_settings = {
        "speech_font_size": 48, "comment_font_size": 36, "outline_width": 2,
        "shadow_width": 1, "font_name": "Noto Sans JP",
    }
    raw = render_extended_ass(
        meta=meta, speech_events=speech_events, note_events=note_events,
        comment_events=comment_events, width=1920, height=1080, ass_settings=ass_settings,
    )
    script_info, rest = raw.split(b"\n\n", 1)
    lines = script_info.splitlines()
    metadata = [line for line in lines if line.startswith(b";")]
    assert sum(len(line) + 1 for line in metadata) > metadata_kib * 1024
    assert b"\n".join(metadata).count(b"reason=manual_stop") == len(meta.collection_gaps)
    assert raw[:256].startswith(b"\xef\xbb\xbf[Script Info]\nScriptType: v4.00+\n")
    assert lines[2:7] == [
        b"PlayResX: 1920", b"PlayResY: 1080", b"WrapStyle: 0",
        b"ScaledBorderAndShadow: yes", b"YCbCr Matrix: None",
    ]
    text = raw.decode("utf-8-sig")
    # 旧順序のファイルでもビューワーのメタデータ・イベントは同じ。
    legacy_text = b"\n".join([lines[0], *metadata, *lines[1:7], b"", rest]).decode("utf-8-sig")
    parsed = parse_extended_ass(text)
    assert parsed == parse_extended_ass(legacy_text)
    parsed_header = parsed["header"].copy()
    assert parsed_header.pop("attribution_summary").startswith("T01(n=2,dur=")
    assert parsed_header == {
        "speech_generation": "10-20",
        "speech_from_last_good": "true",
        "reference_samples": "cue#1(1000-3000ms)",
        "sync_offset_ms": "-250",
        "timeline_shift_enabled": "true",
        "result_kind": "partial",
        "partial_reasons": "テスト部分理由",
        "sample_issues": [{"segment_no": None, "cue_id": 2, "reason": "別話者混入疑い", "excluded": False}],
    }
    header = script_info.decode("utf-8-sig").splitlines()
    # 解析方針（内容・文脈が主、話者推定は補助）を最初のメタデータとして置き、集計・類似度は補助情報の節へまとめる。
    policy_at = header.index("; 解析方針（最初に適用する）")
    assert policy_at < header.index("; 録画と時刻の基準")
    policy = header[policy_at + 1:header.index("; 録画と時刻の基準")]
    assert any("主根拠" in line and "補助情報" in line for line in policy)
    assert any("内容・文脈を優先" in line for line in policy)
    assert any("UNK" in line and "消去法" in line for line in policy)
    aux_at = next(i for i, line in enumerate(header) if line.startswith("; 補助情報："))
    summary_at = next(i for i, line in enumerate(header) if line.startswith("; attribution_summary "))
    st_at = next(i for i, line in enumerate(header) if line.startswith("; legend_score: st "))
    assert aux_at < summary_at < st_at < header.index("; 字幕イベントの凡例")
    assert "; 録画と時刻の基準" in header
    assert any(line.startswith("; 確定媒体長は 0:00:10.000") for line in header)
    assert "; コメントの同期と収録" in header
    assert "; 字幕イベントの凡例" in header
    effect_legend = [line for line in header if line.startswith("; legend_effect:")]
    assert any("part=n/m" in line for line in effect_legend)
    assert any("wr=i.j" in line for line in effect_legend)
    assert all(not ("part=n/m" in line and "wr=i.j" in line) for line in effect_legend)
    assert any("reference_samples" in line and "別区間" in line for line in header if line.startswith("; legend_sample:"))
    assert any("sample_quality_issues" in line and "handling" in line for line in header if line.startswith("; legend_sample:"))
    assert any("sample=1" in line and "UNK" in line and "選択" in line for line in effect_legend)
    assert any("amb=1" in line and "op=amb" in line for line in header if line.startswith("; legend_summary:"))
    comment_legend = "\n".join(line for line in header if line.startswith("; legend_comment:"))
    assert all(value in comment_legend for value in ("Text", "(表示名 | @ID)", "片方", "匿名コメント", "投稿者不明"))
    assert any("Comment" in line and "End" in line and "表示終了" in line for line in header if line.startswith("; legend_time:"))
    assert EXTENDED_ASS_FORMAT_VERSION in text
    assert "ended_at=unconfirmed_end" in text
    assert "sample_quality_issues=cue#2:別話者混入疑い" in text
    assert "speech_from_last_good=true" in text
    # 話者帰属の集計行：T01(sample+candidate)=2, S0x(other)=1, UNK=1（空本文のE0005は数えない）。
    assert "; attribution_summary T01(n=2,dur=" in text
    assert "S0x(n=1,dur=" in text
    assert "UNK(n=1,dur=" in text
    assert "UNK_short=0" in text
    # 標準ASS 10列 Comment: 行（カンマ9個＝10フィールド）
    orig_line = next(line for line in text.splitlines() if line.startswith("Comment: 0,") and "ORIG" in line)
    assert orig_line.count(",") == 9
    assert "id=N0001;cue=2;op=orig" in orig_line
    # 先頭語 id= 非衝突 & 非既定属性のみ出力 & エスケープ
    assert "Dialogue: 1,0:00:01.00,0:00:03.00,Speech,T01:sample,0,0,0,id=E0001;cue=1,こんにちは＼N｛無視｝\\N次行" in text
    assert "T01:cand,0,0,0,id=E0002;op=new;ov=1,補完発話" in text
    assert "S01:cand,0,0,0,id=E0003;cue=2;op=split,別話者" in text
    assert "0:00:09.99,0:00:10.00,Speech,UNK,0,0,0,id=E0004;cue=3;sample=1;sq=unc;aq=unc;amb=1,末尾発話" in text
    # コメント15件全収録・Name空欄・ts=recv個別付与・note -> speech -> comment順
    cmt_lines = [line for line in text.splitlines() if ",Comment,," in line]
    assert len(cmt_lines) == 15
    assert "id=C0001;cid=1;ts=recv,コメント1" in cmt_lines[0]
    assert "ts=recv" not in cmt_lines[1]
    assert text.index("id=N0001") < text.index("id=E0003")
    assert text.index("id=E0001") < text.index("id=C0001")
    # ヘルパー単体境界チェック
    assert clamp_ass_cs_pair(10_000, 10_000, 10_000) == (999, 1000)
    assert clamp_ass_cs_pair(0, 1, 10_000) == (0, 1)
    assert escape_ass_text("a\x00{b}\\c") == "a｛b｝＼c"
    assert format_speech_name(speech_events[0]) == "T01:sample"
    assert format_speech_effect(speech_events[3]).startswith("id=E0004")
    assert format_note_effect(note_events[1]) == "id=N0002;op=amb"
    assert format_comment_effect(comment_events[0]) == "id=C0001;cid=1;ts=recv"

    # timeline_shifts 空・collection_gaps 空のヘッダー表記確認
    meta_empty = ExtendedAssMeta(
        session_id="s", segment_id="g", segment_no=1, duration_ms=5000, started_at=None, sync_method=None,
        speech_generation="1-1", speech_from_last_good=False, samples=[], srt_state="none",
        sync_offset_ms=0, timeline_shift_enabled=False, timeline_shifts=[], media_write_delta_ms=None,
        received_fallback_count=0, outside_comment_count=0, gap_excluded_comment_count=0,
        collection_gaps=[], result_kind="completed", partial_reasons=[], sample_quality_issues=[],
        models_used={}, speech_language="ja", speech_device="cpu",
    )
    txt2 = render_extended_ass(
        meta=meta_empty, speech_events=[], note_events=[], comment_events=[],
        width=720, height=1280, ass_settings=ass_settings,
    ).decode("utf-8-sig")
    assert "; timeline_shifts=none\n" in txt2
    assert "録画に欠落がないことを保証しない" in txt2
    assert "; collection_gaps=none" in txt2


def test_extended_ass_comment_lanes_avoid_overlap_without_omitting():
    """統合ASSと同じ衝突回避を使い、飽和時も省略せず最も早く空くレーンへ重ねる。"""
    import re

    meta = ExtendedAssMeta(
        session_id="s", segment_id="g", segment_no=1, duration_ms=60_000, started_at=None, sync_method=None,
        speech_generation="1-1", speech_from_last_good=False, samples=[], srt_state="valid",
        sync_offset_ms=0, timeline_shift_enabled=False, timeline_shifts=[], media_write_delta_ms=None,
        received_fallback_count=0, outside_comment_count=0, gap_excluded_comment_count=0,
        collection_gaps=[], result_kind="completed", partial_reasons=[], sample_quality_issues=[],
        models_used={}, speech_language="ja", speech_device="cpu",
    )
    ass_settings = {
        "speech_font_size": 48, "comment_font_size": 36, "outline_width": 2,
        "shadow_width": 1, "font_name": "Noto Sans JP",
    }
    # 先行コメントが早く終わる→2件目は同じ最下段へ戻る。長文は複数段を占有し、同時刻の次は上へ逃げる。
    comments = [
        ExtendedCommentEvent("C0001", 1, 1000, 2000, "短い"),
        ExtendedCommentEvent("C0002", 2, 3000, 8000, "長い" * 60),
        ExtendedCommentEvent("C0003", 3, 3000, 8000, "同時"),
    ] + [ExtendedCommentEvent(f"C{i:04d}", i, 20_000, 25_000, f"飽和{i}") for i in range(10, 30)]
    text = render_extended_ass(
        meta=meta, speech_events=[], note_events=[], comment_events=comments,
        width=1920, height=1080, ass_settings=ass_settings,
    ).decode("utf-8-sig")
    margins = {}
    for line in text.splitlines():
        match = re.match(r"Dialogue: 0,[^,]+,[^,]+,Comment,,0,0,(\d+),id=(C\d+);", line)
        if match:
            margins[match.group(2)] = int(match.group(1))
    assert len(margins) == 23  # 省略ゼロ
    assert margins["C0002"] == margins["C0001"]  # 終了済みの最下段を再利用（旧方式は巡回で上段へずれた）
    assert margins["C0003"] > margins["C0002"]  # 長文が占有する段の上へ
    lanes_used = {margins[f"C{i:04d}"] for i in range(10, 30)}
    assert len(lanes_used) == 8  # 横長は8段上限。20件は8段に分散し、捨てない


def test_audio_math_clustering_attribution_and_reasr_filters(tmp_path):
    wav = tmp_path / "test.wav"
    _write_test_wav(wav, seconds=1.5)
    assert abs(wav_duration_ms(wav) - 1500) <= 2
    sl = read_wav_slice_float32(wav, 0, 500)
    assert sl.shape[0] == 8000
    assert read_wav_slice_float32(wav, 1500, 1500).size == 0
    assert compute_rms_dbfs(sl) > -30.0
    assert compute_rms_dbfs(np.zeros(0, dtype=np.float32)) == -120.0
    assert compute_rms_dbfs(np.zeros(100, dtype=np.float32)) == -120.0
    fb = compute_kaldi_fbank(sl)
    assert fb.ndim == 2 and fb.shape[1] == 80 and np.isfinite(fb).all()
    assert compute_kaldi_fbank(np.zeros(10, dtype=np.float32)).shape == (1, 80)

    # 非16kHz WAVは拒否
    bad_wav = tmp_path / "bad.wav"
    with wave.open(str(bad_wav), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(struct.pack("<hh", 0, 0))
    with pytest.raises(ValueError, match="モノラルWAV"):
        read_wav_slice_float32(bad_wav, 0, 100)

    # normalize_for_reasr（上限4.0x・無音保護）
    quiet = np.full(1000, 0.001, dtype=np.float32)
    normed, gain = normalize_for_reasr(quiet)
    assert gain == 4.0 and float(np.max(np.abs(normed))) < 0.01
    assert normalize_for_reasr(np.zeros(0, dtype=np.float32))[1] == 1.0
    assert normalize_for_reasr(np.zeros(100, dtype=np.float32))[1] == 1.0

    # powerset デコード
    logits = np.array([[5.0, 0, 0, 0, 0, 0, 0], [0, 0, 0, 0, 5.0, 0, 0]], dtype=np.float32)
    sp, ov = powerset_to_speech_and_overlap(logits)
    assert sp[0] < 0.1 and sp[1] > 0.9 and ov[1] > 0.9

    # 反復ループ検知
    assert is_repetition_loop_text("ああああああああああああ", 30_000) is True
    assert is_repetition_loop_text("普通の日本語の発話です", 3_000) is False
    assert is_repetition_loop_text("", 1000) is False

    # 埋め込み・クラスタリング・帰属・サンプル品質検査・話者切替検知
    t_vec = l2_normalize(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32))
    o_vec = l2_normalize(np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32))
    m_vec = l2_normalize(np.array([0.7, 0.7, 0.0, 0.0], dtype=np.float32))
    assert cosine_similarity(t_vec, np.zeros(4, dtype=np.float32)) == 0.0
    assert agglomerative_cosine_clusters(np.zeros((0, 4), dtype=np.float32), 0.5) == []

    cues = [
        {"index": 1, "start_ms": 0, "end_ms": 2000, "text": "対象1"},
        {"index": 2, "start_ms": 2500, "end_ms": 4500, "text": "対象2"},
        {"index": 3, "start_ms": 5000, "end_ms": 7000, "text": "対象3"},
        {"index": 4, "start_ms": 7500, "end_ms": 9500, "text": "対象候補"},
        {"index": 5, "start_ms": 10000, "end_ms": 12000, "text": "他話者1"},
        {"index": 6, "start_ms": 12500, "end_ms": 14500, "text": "他話者2"},
        {"index": 7, "start_ms": 15000, "end_ms": 17000, "text": "他話者3"},
        {"index": 8, "start_ms": 17500, "end_ms": 19500, "text": "曖昧発話"},
        {"index": 9, "start_ms": 20000, "end_ms": 25000, "text": "話者切替発話"},
        {"index": 10, "start_ms": 26000, "end_ms": 58000, "text": "ああああああああああああ"},
    ]
    embs = {
        1: t_vec, 2: t_vec, 3: t_vec, 4: t_vec,
        5: o_vec, 6: o_vec, 7: o_vec,
        8: m_vec, 9: m_vec, 10: t_vec,
    }
    res = attribute_standard_cues(
        cues=cues, sample_ids=[1, 2, 3], embeddings=embs,
        subwindow_embeddings={9: (t_vec, o_vec)},
    )
    assert res["sample_issues"] == []
    by_id = {row["cue_id"]: row for row in res["attributed"]}
    assert by_id[1]["speaker_role"] == "target_sample"
    assert by_id[4]["speaker_role"] == "target_candidate" and by_id[4]["speaker_id"] == "T01"
    assert by_id[5]["speaker_role"] == "other" and by_id[5]["speaker_id"] == "S01"
    assert by_id[8]["speaker_role"] == "unknown"
    assert by_id[9]["speaker_role"] == "unknown" and by_id[9]["ambiguous_conflict"] is True
    assert by_id[10]["asr_quality"] == "uncertain" and by_id[10]["speaker_role"] == "unknown"

    # 他話者混入サンプル → 品質異常検知し、異常サンプルを参照から外して残り（過半）で判定を続ける
    poisoned = attribute_standard_cues(cues=cues, sample_ids=[1, 2, 5], embeddings=embs)
    assert poisoned["suppress_target"] is False and poisoned["excluded_sample_ids"] == [5]
    assert any(i["cue_id"] == 5 and i["kind"] == "mismatch" for i in poisoned["sample_issues"])
    p_by_id = {row["cue_id"]: row for row in poisoned["attributed"]}
    assert p_by_id[4]["speaker_role"] == "target_candidate"
    assert p_by_id[5]["speaker_role"] == "unknown" and p_by_id[5]["sample_flagged"] is True
    assert p_by_id[6]["speaker_role"] == "other"
    # 過半を保てない（2件中1件が別話者）→ どちらが正しい参照か断定できず target_candidate を抑制
    halved = attribute_standard_cues(cues=cues, sample_ids=[1, 5], embeddings=embs)
    assert halved["suppress_target"] is True and halved["excluded_sample_ids"] == []
    h_by_id = {row["cue_id"]: row for row in halved["attributed"]}
    assert h_by_id[4]["speaker_role"] == "unknown"
    assert h_by_id[1]["sample_flagged"] is True and h_by_id[5]["sample_flagged"] is True

    # 参照に近いが対象と断定できない自動クラスタ（類似度0.50〜0.65）は判定ガードとして残し、
    # 単独配信フォールバックで声の似た他話者を T01 へ誤帰属しない
    g_vec = l2_normalize(np.array([0.53, float(np.sqrt(1 - 0.53 ** 2)), 0.0, 0.0], dtype=np.float32))
    assert 0.52 <= cosine_similarity(g_vec, t_vec) < 0.55
    g_cues = [{"index": i, "start_ms": i * 3000, "end_ms": i * 3000 + 2000, "text": f"発話{i}"} for i in range(1, 9)]
    g_embs = {1: t_vec, 2: t_vec, 3: t_vec, 4: g_vec, 5: g_vec, 6: g_vec, 7: g_vec, 8: t_vec}
    ref, centroids = build_speaker_centroids(cues=g_cues, embeddings=g_embs, sample_ids=[1, 2, 3])
    assert [sid for sid, _ in centroids] == ["G01"] and labelled_centroids(centroids) == []
    assert classify_embedding(g_vec, ref, []) == ("target_candidate", "T01")  # 修正前の単独配信判定（誤帰属）
    assert classify_embedding(g_vec, ref, centroids) == ("unknown", None)
    guarded = {row["cue_id"]: row for row in attribute_standard_cues(
        cues=g_cues, sample_ids=[1, 2, 3], embeddings=g_embs,
    )["attributed"]}
    assert guarded[7]["speaker_role"] == "unknown" and guarded[7]["speaker_id"] is None
    assert guarded[8]["speaker_role"] == "target_candidate"
    # ガードは話者IDを持つ対抗話者より優先されず、対抗話者に近いcueは従来どおり S01
    mixed_centroids = [("G01", g_vec), ("S01", o_vec)]
    assert classify_embedding(o_vec, t_vec, mixed_centroids) == ("other", "S01")
    assert labelled_centroids(mixed_centroids)[0][0] == "S01"

    # 単独配信フォールバック・極短/混線サンプル検査・切替検知
    assert build_speaker_centroids(cues=cues, embeddings={}, sample_ids=[1]) == (None, [])
    assert classify_embedding(t_vec, None, []) == ("unknown", None)
    assert classify_embedding(t_vec, t_vec, []) == ("target_candidate", "T01")
    assert classify_embedding(o_vec, t_vec, []) == ("unknown", None)
    assert detect_speaker_switch(t_vec, o_vec, None, []) is False
    assert detect_speaker_switch(t_vec, o_vec, t_vec, []) is True
    issues = evaluate_sample_quality(
        cues_by_id={1: {"index": 1, "start_ms": 0, "end_ms": 300}, 2: {"index": 2, "start_ms": 0, "end_ms": 2000}},
        sample_ids=[1, 2, 99],
        embeddings={1: t_vec, 2: t_vec},
        other_centroids=[],
        subwindow_embeddings={2: (t_vec, o_vec)},
    )
    assert {i["kind"] for i in issues} == {"too_short", "mixed", "missing"}

    # 対抗クラスタ有り：前後半の絶対類似度が低くても（無音・BGM・抑揚差）、両半分が対象寄り／中立なら混線扱いしない
    weak_vec = l2_normalize(np.array([0.3, 0.1, 0.95, 0.0], dtype=np.float32))
    assert cosine_similarity(t_vec, weak_vec) < 0.30
    sample_cues = {cid: {"index": cid, "start_ms": 0, "end_ms": 6000} for cid in (1, 2, 3)}
    no_false_mixed = evaluate_sample_quality(
        cues_by_id=sample_cues, sample_ids=[1, 2, 3], embeddings={1: t_vec, 2: t_vec, 3: t_vec},
        other_centroids=[("S01", o_vec)], subwindow_embeddings={2: (t_vec, weak_vec)}, ref_target=t_vec,
    )
    assert no_false_mixed == []
    # 一方が対象・他方が対抗話者へ明確に寄る真の切替は混線として検知
    true_mixed = evaluate_sample_quality(
        cues_by_id=sample_cues, sample_ids=[1, 2, 3], embeddings={1: t_vec, 2: t_vec, 3: t_vec},
        other_centroids=[("S01", o_vec)], subwindow_embeddings={2: (t_vec, o_vec)}, ref_target=t_vec,
    )
    assert [(i["cue_id"], i["kind"]) for i in true_mixed] == [(2, "mixed")]

    # 対抗クラスタ不在：前後半の類似度が低くても両半分が対象話者寄りなら切替としない
    half_a = l2_normalize(np.array([0.75, 0.0, 0.66, 0.0], dtype=np.float32))
    half_b = l2_normalize(np.array([0.6, 0.0, -0.3, 0.74], dtype=np.float32))
    assert cosine_similarity(half_a, half_b) < 0.30
    assert detect_speaker_switch(half_a, half_b, t_vec, []) is False
    assert evaluate_sample_quality(
        cues_by_id=sample_cues, sample_ids=[1, 2, 3], embeddings={1: t_vec, 2: t_vec, 3: t_vec},
        other_centroids=[], subwindow_embeddings={2: (half_a, half_b)}, ref_target=t_vec,
    ) == []

    # 発話量均等な前後半分割：末尾無音を除外し、発話不足cueは検査しない
    frame = 20.0
    sp_prob = np.zeros(1000, dtype=np.float32)
    sp_prob[0:200] = 0.9  # 0-4000ms 発話、4000-10000ms 無音
    assert speech_balanced_halves(0, 10_000, sp_prob, frame) == ((0, 2000), (2000, 4000))
    assert speech_balanced_halves(0, 3_000, sp_prob, frame) is None  # 4s未満
    short_prob = np.zeros(1000, dtype=np.float32)
    short_prob[0:100] = 0.9  # 2s発話のみ（各半分1.5s未満）
    assert speech_balanced_halves(0, 10_000, short_prob, frame) is None
    assert speech_balanced_halves(0, 6_000, np.zeros(0, dtype=np.float32), frame) == ((0, 3000), (3000, 6000))

    # 未認識候補抽出（>=600ms + 隣接標準cue境界クランプ）
    prob = np.zeros(500, dtype=np.float32)
    prob[50:70] = 0.9    # 1000-1400ms (400ms < 600ms -> 除外)
    prob[150:200] = 0.9  # 3000-4000ms (1000ms -> 採用、隣接cue 2900/4100 にクランプ)
    std_cues = [
        {"index": 1, "start_ms": 2000, "end_ms": 2900, "text": "前発話"},
        {"index": 2, "start_ms": 4100, "end_ms": 5000, "text": "まだできない"},
    ]
    cands = find_unrecognized_candidates(speech_prob=prob, frame_ms=20.0, standard_cues=std_cues, duration_ms=10_000)
    assert len(cands) == 1
    assert cands[0]["pad_start_ms"] == 2900  # 3000 - 200 ではなく prev_end=2900 にクランプ
    assert cands[0]["mean_speech_prob"] == pytest.approx(0.9)
    assert cands[0]["pad_end_ms"] == 4100    # 4000 + 200 ではなく next_start=4100 にクランプ

    # 厳格再ASRフィルタ＋古典幻覚除外＋隣接cue重複ガード
    assert filter_reasr_utterance(
        text="実在の発話です", start_ms=3000, end_ms=3800,
        no_speech_prob=0.1, avg_logprob=-0.4, compression_ratio=0.9, standard_cues=std_cues,
    ) is True
    assert filter_reasr_utterance(
        text="お疲れ様でした", start_ms=3000, end_ms=3800,
        no_speech_prob=0.1, avg_logprob=-0.3, compression_ratio=0.8, standard_cues=std_cues,
    ) is False
    assert filter_reasr_utterance(
        text="まだできない", start_ms=3700, end_ms=4050,
        no_speech_prob=0.1, avg_logprob=-0.3, compression_ratio=0.8, standard_cues=std_cues,
    ) is False
    assert filter_reasr_utterance(
        text="高無音", start_ms=3000, end_ms=3800,
        no_speech_prob=0.5, avg_logprob=-0.3, compression_ratio=0.8, standard_cues=std_cues,
    ) is False
    assert filter_reasr_utterance(
        text="低確率", start_ms=3000, end_ms=3800,
        no_speech_prob=0.1, avg_logprob=-0.8, compression_ratio=0.8, standard_cues=std_cues,
    ) is False
    assert filter_reasr_utterance(
        text="高圧縮", start_ms=3000, end_ms=3800,
        no_speech_prob=0.1, avg_logprob=-0.3, compression_ratio=1.5, standard_cues=std_cues,
    ) is False


def test_extended_ass_worker_pipeline_and_cli_exit_codes(tmp_path, monkeypatch):
    wav = tmp_path / "clip.wav"
    _write_test_wav(wav, seconds=6.0)
    py_file = tmp_path / "py.onnx"
    ws_file = tmp_path / "ws.onnx"
    py_file.write_bytes(b"py-model-bytes")
    ws_file.write_bytes(b"ws-model-bytes")
    py_sha = hashlib.sha256(b"py-model-bytes").hexdigest()
    ws_sha = hashlib.sha256(b"ws-model-bytes").hexdigest()
    assert verify_file_sha256(py_file, py_sha) is True
    assert verify_file_sha256(py_file, "0" * 64) is False

    # 引数不足 -> exit 2
    assert worker_main(["only-one"]) == 2

    req_path = tmp_path / "req.json"
    out_path = tmp_path / "out.json"
    base_req = {
        "standard_cues": [
            {"index": 1, "start_ms": 0, "end_ms": 1500, "text": "サンプル発話"},
            {"index": 2, "start_ms": 1800, "end_ms": 5900, "text": "長い発話"},
        ],
        "sample_ids": [1],
        "duration_ms": 6000,
        "pyannote_model_file": str(py_file),
        "pyannote_sha256": py_sha,
        "wespeaker_model_file": str(ws_file),
        "wespeaker_sha256": ws_sha,
        "whisper_model_dir": str(tmp_path / "whisper"),
        "language": "ja",
        "device": "cpu",
        "compute_type": "int8",
    }

    # モデルファイル欠落 -> exit 3 (blocked)
    missing_req = {**base_req, "pyannote_model_file": str(tmp_path / "nope.onnx")}
    req_path.write_text(json.dumps(missing_req), encoding="utf-8")
    assert worker_main([str(wav), str(req_path), str(out_path)]) == 3

    # SHA-256 不一致 -> exit 3 (blocked)
    bad_sha_req = {**base_req, "pyannote_sha256": "f" * 64}
    req_path.write_text(json.dumps(bad_sha_req), encoding="utf-8")
    assert worker_main([str(wav), str(req_path), str(out_path)]) == 3

    # モック注入で run_worker_pipeline の全4段階（pyannote -> WeSpeaker -> 再ASR -> 再照合）を検証
    t_vec = l2_normalize(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32))
    o_vec = l2_normalize(np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32))

    def fake_py(_wav, _mf, _dur):
        sp = np.zeros(300, dtype=np.float32)
        sp[0:75] = 0.9  # 参照サンプル cue 1（0-1500ms）の発話
        sp[80:115] = 0.9  # 未認識 1600-2300ms 付近
        ov = np.zeros(300, dtype=np.float32)
        return sp, ov, 20.0

    def fake_emb(_wav, _mf, spans):
        return {k: (t_vec if k >= 1 else o_vec) for k, *_ in spans}

    def fake_reasr(_wav, _cands, *_args, **_kwargs):
        return [
            {"start_ms": 1520, "end_ms": 1780, "text": "補完された発話"},
            {"kind": "rejected", "start_ms": 2400, "end_ms": 3100, "reason": "low_logprob"},
            {"kind": "rejected", "start_ms": 4000, "end_ms": 4900, "reason": "no_speech"},
        ]

    pipe_res = run_worker_pipeline(
        wav, base_req, pyannote_fn=fake_py, embed_fn=fake_emb, reasr_fn=fake_reasr,
    )
    assert len(pipe_res["standard_events"]) == 2
    # 補完発話は cue2 の直前（20ms）で同一話者のため、cue2 へ反映した部分補完（comp）1行になる
    assert pipe_res["recovered_events"] == []
    comp_row = pipe_res["standard_events"][1]
    assert comp_row["merge_op"] == "partial_complement" and comp_row["text"] == "補完された発話長い発話"
    assert comp_row["speaker_role"] == "target_candidate" and comp_row["start_ms"] == 1520
    assert pipe_res["pipeline_version"] == "planA-e10"
    assert pipe_res["target_suppressed"] is False and pipe_res["sample_excluded_ids"] == []
    # 原文はORIG注釈で1回だけ残し、品質基準を満たさなかった候補だけを NOTE 注釈（op=amb）に残す（no_speech は残さない）
    assert [n["note_kind"] for n in pipe_res["note_events"]] == ["orig", "amb"]
    assert pipe_res["note_events"][0]["text"] == "長い発話" and pipe_res["note_events"][0]["cue_id"] == 2
    assert "reason=low_logprob" in pipe_res["note_events"][1]["text"]

    # 再ASR例外時は reasr_error を記録して標準発話を維持
    def failing_reasr(*_args, **_kwargs):
        raise RuntimeError("whisper boom")

    err_res = run_worker_pipeline(
        wav, base_req, pyannote_fn=fake_py, embed_fn=fake_emb, reasr_fn=failing_reasr,
    )
    assert "whisper boom" in (err_res["reasr_error"] or "")
    assert len(err_res["standard_events"]) == 2

    # CLI 正常終了 (exit 0) & 例外終了 (exit 1)
    req_path.write_text(json.dumps(base_req), encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr("live_recorder_windows.extended_ass_worker.run_worker_pipeline", lambda _w, _r: pipe_res)
        assert worker_main([str(wav), str(req_path), str(out_path)]) == 0
        assert json.loads(out_path.read_text(encoding="utf-8"))["standard_events"][1]["text"] == "補完された発話長い発話"
    with monkeypatch.context() as mp:
        mp.setattr("live_recorder_windows.extended_ass_worker.run_worker_pipeline", lambda _w, _r: (_ for _ in ()).throw(RuntimeError("crash")))
        assert worker_main([str(wav), str(req_path), str(out_path)]) == 1

    # _run_pyannote_timeline / _extract_embeddings / _run_local_reasr の直接単体検証（フェイクSession/Whisper）
    import sys

    from live_recorder_windows.extended_ass_worker import (
        _extract_embeddings,
        _run_local_reasr,
        _run_pyannote_timeline,
    )

    created_options: list = []

    class FakeSessionOptions:
        intra_op_num_threads = 0
        inter_op_num_threads = 0

    class FakeSession:
        def __init__(self, path, sess_options=None, providers=None):
            self.path = str(path)
            created_options.append(sess_options)

        def get_inputs(self):
            return [SimpleNamespace(name="input_values" if "py" in self.path else "feats")]

        def run(self, _out, feeds):
            if "input_values" in feeds:
                logits = np.zeros((1, 50, 7), dtype=np.float32)
                logits[0, :, 1] = 4.0
                return [logits]
            return [np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)]

    class FakeWhisperModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, _wav, **_kwargs):
            seg = SimpleNamespace(
                start=0.05, end=0.55, text="局所再認識の発話",
                no_speech_prob=0.1, avg_logprob=-0.3, compression_ratio=0.8,
            )
            return [seg], SimpleNamespace()

    wav_long = tmp_path / "long.wav"
    _write_test_wav(wav_long, seconds=12.0)
    with monkeypatch.context() as mp:
        mp.setitem(sys.modules, "onnxruntime", SimpleNamespace(
            InferenceSession=FakeSession, SessionOptions=FakeSessionOptions,
        ))
        mp.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=FakeWhisperModel))
        mp.setattr("live_recorder_windows.extended_ass_worker.os.cpu_count", lambda: 16)
        sp, ov, fms = _run_pyannote_timeline(wav_long, py_file, 12_000)
        assert sp.shape[0] >= 50 and fms == 200.0 and float(np.mean(sp)) > 0.8 and ov.shape == sp.shape
        embs = _extract_embeddings(wav_long, ws_file, [(1, 0, 1000), (2, 0, 10)])
        assert 1 in embs and 2 not in embs
        # 録画・コメント取得へCPUを残すため、両セッションともスレッド数を制限する
        assert len(created_options) == 2
        assert all(o.intra_op_num_threads == 8 and o.inter_op_num_threads == 1 for o in created_options)
        mp.setattr("live_recorder_windows.extended_ass_worker.os.cpu_count", lambda: None)
        _extract_embeddings(wav_long, ws_file, [(1, 0, 1000)])
        assert created_options[-1].intra_op_num_threads == 1
        cands = [{"pad_start_ms": 0, "pad_end_ms": 1000}, {"pad_start_ms": 0, "pad_end_ms": 10}]
        rec = _run_local_reasr(wav_long, cands, str(tmp_path), "ja", "cpu", "int8", [])
        assert len(rec) == 1 and rec[0]["text"] == "局所再認識の発話" and rec[0]["kind"] == "recovered"
        assert rec[0]["avg_logprob"] == -0.3
        assert _run_local_reasr(wav_long, [], str(tmp_path), "ja", "cpu", "int8", []) == []

        # EA-R6: 品質属性が None のセグメントはフェイルクローズで除外される
        class NoneAttrWhisperModel:
            def __init__(self, *args, **kwargs):
                pass

            def transcribe(self, _wav, **_kwargs):
                return [
                    SimpleNamespace(
                        start=0.05, end=0.55, text="属性欠損の発話",
                        no_speech_prob=None, avg_logprob=None, compression_ratio=None,
                    )
                ], SimpleNamespace()

        mp.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=NoneAttrWhisperModel))
        none_attr = _run_local_reasr(wav_long, cands, str(tmp_path), "ja", "cpu", "int8", [])
        assert not [r for r in none_attr if r["kind"] == "recovered"]
        assert [r["reason"] for r in none_attr if r["kind"] == "rejected"] == ["no_speech"]

    # EA-R5: duration_ms 端数でも床丸めで End <= duration_ms を厳密保証
    assert clamp_ass_cs_pair(10_006, 10_006, 10_006) == (999, 1000)
    assert clamp_ass_cs_pair(9_995, 10_009, 10_009) == (999, 1000)


def test_cluster_input_is_capped_by_even_time_subsampling(monkeypatch):
    """O(n^3) の凝集クラスタリングへ渡すcue数を上限内へ時刻順の等間隔間引きで抑える。"""
    import live_recorder_windows.extended_ass_audio as audio

    seen: list[int] = []
    real = audio.agglomerative_cosine_clusters

    def spy(mat, threshold):
        seen.append(int(mat.shape[0]))
        return real(mat, threshold)

    monkeypatch.setattr(audio, "CLUSTER_MAX_CUES", 10)
    monkeypatch.setattr(audio, "agglomerative_cosine_clusters", spy)
    t_vec = l2_normalize(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32))
    o_vec = l2_normalize(np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32))
    cues = [{"index": i, "start_ms": i * 3000, "end_ms": i * 3000 + 2000, "text": "x"} for i in range(1, 41)]
    embs = {i: (t_vec if i % 2 else o_vec) for i in range(1, 41)}
    ref, centroids = audio.build_speaker_centroids(cues=cues, embeddings=embs, sample_ids=[1, 3, 5])
    assert seen and all(n == 10 for n in seen)
    # 間引き後も両話者が残り、対抗話者 S01 が構築される
    assert cosine_similarity(ref, t_vec) > 0.99 and [sid for sid, _ in centroids] == ["S01"]


def test_extended_ass_subprocess_runs_below_normal_priority(tmp_path, monkeypatch):
    """拡張ASS推論子は録画・コメント取得を妨げないよう通常未満の優先度で起動する。"""
    import subprocess
    import threading

    import live_recorder_windows.subtitles as subtitles_mod

    launched: dict = {}

    class FakeTools:
        def extract_wav(self, _video, wav, *_args, **_kwargs):
            _write_test_wav(wav, seconds=0.1)

    class FakeProc:
        returncode = 0

        def __init__(self, args, **kwargs):
            launched["creationflags"] = kwargs.get("creationflags", 0)
            Path(args[-1]).write_text(json.dumps({"standard_events": []}), encoding="utf-8")

        def poll(self):
            return 0

    class FakeJob:
        handle = None

        def attach(self, _proc):
            pass

        def close(self):
            pass

    monkeypatch.setattr(subtitles_mod.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(subtitles_mod, "Job", FakeJob)
    fake_self = SimpleNamespace(
        work_dir=str(tmp_path),
        settings={"recording": {"ffmpeg": {"log_level": "error"}}},
        _stop=threading.Event(),
    )
    status, payload, _reason = subtitles_mod.SubtitlePipeline._run_extended_ass_subprocess(
        fake_self, FakeTools(), tmp_path / "video.mp4", {"standard_cues": []}, 30.0,
    )
    assert status == "ok" and payload == {"standard_events": []}
    assert launched["creationflags"] & subprocess.BELOW_NORMAL_PRIORITY_CLASS
    assert launched["creationflags"] & subprocess.CREATE_NO_WINDOW


def test_read_wav_slice_from_reader_matches_path_helper(tmp_path):
    from live_recorder_windows.extended_ass_audio import read_wav_slice_from_reader

    wav_path = tmp_path / "sample.wav"
    _write_test_wav(wav_path, seconds=2.0)
    expected = read_wav_slice_float32(wav_path, 250, 1250)
    with wave.open(str(wav_path), "rb") as reader:
        actual = read_wav_slice_from_reader(reader, 250, 1250)
    assert np.array_equal(actual, expected)


def test_worker_handles_empty_overlap_prob_and_skips_split_without_other_cluster(tmp_path):
    wav_path = tmp_path / "audio.wav"
    _write_test_wav(wav_path, seconds=5.0)
    t_vec = l2_normalize(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32))
    u_vec = l2_normalize(np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32))
    cues = [
        {"index": 1, "start_ms": 0, "end_ms": 2000, "text": "参照1"},
        {"index": 2, "start_ms": 2000, "end_ms": 4000, "text": "参照2"},
        {"index": 3, "start_ms": 4000, "end_ms": 8200, "text": "前半と後半"},
    ]
    req = {
        "standard_cues": cues, "sample_ids": [1, 2], "duration_ms": 9000,
        "pyannote_model_file": "py.onnx", "wespeaker_model_file": "ws.onnx",
        "whisper_model_dir": "w", "language": "ja", "device": "cpu", "compute_type": "int8",
    }

    # 空の overlap_prob でも NaN や例外を起こさないこと
    res_empty = run_worker_pipeline(
        wav_path, req,
        pyannote_fn=lambda *_a: (np.zeros(0, dtype=np.float32), np.zeros(0, dtype=np.float32), 20.0),
        embed_fn=lambda _w, _m, spans: {k: t_vec for k, _, _ in spans},
        reasr_fn=lambda *_a, **_k: [],
    )
    assert len(res_empty["standard_events"]) == 3

    # 対抗話者クラスタ S0x が存在しない場合は T01+UNK へ無理に分割せず、amb=1 の標準行を保つこと
    def fake_embed(_w, _m, spans):
        out = {}
        for k, s, e in spans:
            if k in (1, 2):
                out[k] = t_vec
            elif k == 3:
                out[k] = l2_normalize(t_vec + u_vec)
            elif k < 0:
                out[k] = t_vec if s == 4000 else u_vec
            else:
                out[k] = t_vec if e <= 7000 else u_vec
        return out

    reasr_split_calls: list[int] = []

    def fake_reasr(*_a, split_cues=None, **_k):
        reasr_split_calls.extend(int(c["index"]) for c in (split_cues or []))
        return []

    res_no_split = run_worker_pipeline(
        wav_path, req,
        pyannote_fn=lambda *_a: (np.full(500, 0.9, dtype=np.float32), np.zeros(500, dtype=np.float32), 20.0),
        embed_fn=fake_embed,
        reasr_fn=fake_reasr,
    )
    assert res_no_split["split_count"] == 0
    assert reasr_split_calls == []
    cue3 = [ev for ev in res_no_split["standard_events"] if ev["cue_id"] == 3]
    assert len(cue3) == 1 and cue3[0]["ambiguous_conflict"] is True
    assert cue3[0].get("merge_op", "standard") == "standard"


def test_extended_ass_external_samples_use_slice_extraction_without_full_decode(tmp_path, monkeypatch):
    """別区間サンプル抽出は extract_wav_slice を使い、元区間の全編 WAV デコードを行わない。"""
    import threading

    import live_recorder_windows.subtitles as subtitles_mod

    full_extracts: list[Path] = []
    slice_extracts: list[tuple[Path, int, int]] = []

    class FakeTools:
        def extract_wav(self, video, wav, *_args, **_kwargs):
            full_extracts.append(Path(video))
            _write_test_wav(wav, seconds=0.1)

        def extract_wav_slice(self, video, wav, start_ms, end_ms, *_args, **_kwargs):
            slice_extracts.append((Path(video), start_ms, end_ms))
            _write_test_wav(wav, seconds=(end_ms - start_ms) / 1000)

    class FakeProc:
        returncode = 0

        def __init__(self, args, **_kwargs):
            Path(args[-1]).write_text(json.dumps({"standard_events": []}), encoding="utf-8")

        def poll(self):
            return 0

    class FakeJob:
        handle = None

        def attach(self, _proc):
            pass

        def close(self):
            pass

    monkeypatch.setattr(subtitles_mod.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(subtitles_mod, "Job", FakeJob)
    fake_self = SimpleNamespace(
        work_dir=str(tmp_path),
        settings={"recording": {"ffmpeg": {"log_level": "error"}}},
        _stop=threading.Event(),
    )
    source_video = tmp_path / "seg1.mp4"
    target_video = tmp_path / "seg2.mp4"
    status, _payload, _reason = subtitles_mod.SubtitlePipeline._run_extended_ass_subprocess(
        fake_self,
        FakeTools(),
        target_video,
        {
            "standard_cues": [],
            "external_samples": [
                {"key": 1_000_001, "video": str(source_video), "start_ms": 1000, "end_ms": 3000},
                {"key": 1_000_002, "video": str(source_video), "start_ms": 5000, "end_ms": 7000},
            ],
        },
        30.0,
    )
    assert status == "ok"
    assert full_extracts == [target_video]
    assert slice_extracts == [(source_video, 1000, 3000), (source_video, 5000, 7000)]


def test_speech_worker_subprocess_runs_below_normal_priority(tmp_path, monkeypatch):
    """音声SRT推論子も拡張ASS子プロセスと同様に通常未満の優先度で起動する。"""
    import subprocess
    import threading

    import live_recorder_windows.subtitles as subtitles_mod

    launched: dict = {}

    class FakeTools:
        def extract_wav(self, _video, wav, *_args, **_kwargs):
            _write_test_wav(wav, seconds=0.1)

    class FakeProc:
        returncode = 0

        def __init__(self, _args, **kwargs):
            launched["creationflags"] = kwargs.get("creationflags", 0)
            kwargs["stdout"].write(json.dumps({"cues": []}).encode("utf-8"))
            kwargs["stdout"].flush()

        def poll(self):
            return 0

    class FakeJob:
        handle = None

        def attach(self, _proc):
            pass

        def close(self):
            pass

    monkeypatch.setattr(subtitles_mod.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(subtitles_mod, "Job", FakeJob)
    fake_self = SimpleNamespace(
        work_dir=str(tmp_path),
        models=SimpleNamespace(is_ready=lambda _m: True, model_path=lambda _m: tmp_path / "model"),
        settings={
            "recording": {"ffmpeg": {"log_level": "error"}},
            "subtitles": {"speech": {
                "temperature": [0.0], "condition_on_previous_text": False, "vad_filter": True, "vad": {},
                "advanced": {"cuda_compute_type": "float16", "cpu_compute_type": "int8",
                             "worker_timeout_seconds": 30, "beam_size": 5},
            }},
        },
        _stop=threading.Event(),
    )
    status, cues, _reason = subtitles_mod.SubtitlePipeline._run_worker_subprocess(
        fake_self, FakeTools(), tmp_path / "v.mp4", "large-v3", "ja", "cpu", "seg1",
    )
    assert status == "completed" and cues == []
    assert launched["creationflags"] & subprocess.BELOW_NORMAL_PRIORITY_CLASS
    assert launched["creationflags"] & subprocess.CREATE_NO_WINDOW


def test_attribute_standard_cues_caches_clustering_across_sample_exclusions(monkeypatch):
    """異常サンプル除外ループでも凝集クラスタリングは1回しか実行しない。"""
    import live_recorder_windows.extended_ass_audio as audio

    calls = 0
    real = audio.agglomerative_cosine_clusters

    def spy(mat, threshold):
        nonlocal calls
        calls += 1
        return real(mat, threshold)

    monkeypatch.setattr(audio, "agglomerative_cosine_clusters", spy)
    t_vec = l2_normalize(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32))
    o_vec = l2_normalize(np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32))
    cues = [{"index": i, "start_ms": i * 3000, "end_ms": i * 3000 + 2500, "text": f"発話{i}"} for i in range(1, 11)]
    # cue 1..3 は対象話者、cue 4..10 は対抗話者。サンプルに誤って cue 4 を混ぜても除外ループでクラスタリングは1回のみ。
    embs = {i: (t_vec if i <= 3 else o_vec) for i in range(1, 11)}
    res = attribute_standard_cues(cues=cues, sample_ids=[1, 2, 3, 4], embeddings=embs)
    assert res["excluded_sample_ids"] == [4]
    assert calls == 1


def test_attribution_summary_includes_amb_and_other_ids_and_viewer_parses_it():
    from live_recorder_windows.extended_ass_view import parse_extended_ass

    meta = ExtendedAssMeta(
        session_id="s" * 32, segment_id="g" * 32, segment_no=1, duration_ms=10_000, started_at=None, sync_method=None,
        speech_generation="1-2", speech_from_last_good=False, samples=[], srt_state="valid", sync_offset_ms=0,
        timeline_shift_enabled=False, timeline_shifts=[], media_write_delta_ms=None, received_fallback_count=0,
        outside_comment_count=0, gap_excluded_comment_count=0, collection_gaps=[], result_kind="completed",
        partial_reasons=[], sample_quality_issues=[], models_used={}, speech_language="ja", speech_device="cpu",
    )
    ass_settings = {"speech_font_size": 42, "comment_font_size": 28, "outline_width": 2, "shadow_width": 0, "font_name": "X"}
    raw = render_extended_ass(
        meta=meta,
        speech_events=[
            ExtendedSpeechEvent("E0001", 0, 2000, "本人", standard_cue_id=1, speaker_role="target_candidate", speaker_id="T01"),
            ExtendedSpeechEvent("E0002", 2000, 4000, "相手", standard_cue_id=2, speaker_role="other", speaker_id="S01"),
            ExtendedSpeechEvent("E0003", 4000, 6000, "混在", standard_cue_id=3, speaker_role="unknown", ambiguous_conflict=True),
        ],
        note_events=[], comment_events=[], width=1920, height=1080, ass_settings=ass_settings,
    ).decode("utf-8-sig")
    parsed = parse_extended_ass(raw)
    summary = parsed["header"]["attribution_summary"]
    assert "amb=1" in summary and "other_ids=S01" in summary
    assert "\nYCbCr Matrix: None\n" in raw.replace("\r\n", "\n")
    assert "; legend_summary:" in raw and "other_ids=" in raw.split("; legend_summary:", 1)[1]

    solo = render_extended_ass(
        meta=meta,
        speech_events=[
            ExtendedSpeechEvent("E0001", 0, 2000, "本人", standard_cue_id=1, speaker_role="target_candidate", speaker_id="T01"),
            ExtendedSpeechEvent("E0002", 2000, 3000, "不明", standard_cue_id=2, speaker_role="unknown", speaker_short=True),
        ],
        note_events=[], comment_events=[], width=1920, height=1080, ass_settings=ass_settings,
    ).decode("utf-8-sig")
    solo_summary = parse_extended_ass(solo)["header"]["attribution_summary"]
    # 他話者0件でも「配信者だけ」と読める表記にしない
    assert "other_ids=none" in solo_summary and "T01_only" not in solo


def test_packet_start_uses_minimum_pts_across_b_frame_reordering(monkeypatch, tmp_path):
    from live_recorder_windows.media import MediaTools

    tools = MediaTools(ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe"), release="", https=False)
    monkeypatch.setattr(
        MediaTools, "_probe_json",
        lambda *_a, **_k: {"packets": [{"pts_time": "0.133"}, {"pts_time": "0.067"}, {"pts_time": "0.000"}]},
    )
    assert tools._packet_start(tmp_path / "bframes.mp4", "v:0", 5.0) == 0.0


def test_extended_ass_view_filters_by_individual_other_speaker_and_unk_reason():
    from live_recorder_windows.extended_ass_view import filter_events, is_valid_speaker_filter

    assert is_valid_speaker_filter("S01") and is_valid_speaker_filter("target_sample") and is_valid_speaker_filter("target_candidate")
    assert not is_valid_speaker_filter("S1") and not is_valid_speaker_filter("T01") and not is_valid_speaker_filter("comment")
    events = [
        {"kind": "speech", "role": "target_candidate", "speaker_id": "T01", "speaker_short": False,
         "op": "standard", "speaker_uncertain": False, "asr_uncertain": False, "overlap": False,
         "ambiguous": False, "sample_flagged": False, "body": "本人"},
        {"kind": "speech", "role": "other", "speaker_id": "S01", "speaker_short": False,
         "op": "standard", "speaker_uncertain": False, "asr_uncertain": False, "overlap": False,
         "ambiguous": False, "sample_flagged": False, "body": "同席1"},
        {"kind": "speech", "role": "other", "speaker_id": "S02", "speaker_short": False,
         "op": "standard", "speaker_uncertain": False, "asr_uncertain": False, "overlap": False,
         "ambiguous": False, "sample_flagged": False, "body": "同席2"},
        {"kind": "speech", "role": "unknown", "speaker_id": None, "speaker_short": True,
         "op": "standard", "speaker_uncertain": True, "asr_uncertain": False, "overlap": False,
         "ambiguous": False, "sample_flagged": False, "body": "短い不明"},
        {"kind": "speech", "role": "unknown", "speaker_id": None, "speaker_short": False,
         "op": "standard", "speaker_uncertain": True, "asr_uncertain": False, "overlap": False,
         "ambiguous": True, "sample_flagged": False, "body": "競合不明"},
    ]
    assert [e["body"] for e in filter_events(events, speaker="S01")] == ["同席1"]
    assert [e["body"] for e in filter_events(events, speaker="S02")] == ["同席2"]
    assert [e["body"] for e in filter_events(events, speaker="unknown", tag="speaker_short")] == ["短い不明"]
    assert [e["body"] for e in filter_events(events, speaker="unknown", tag="speaker_uncertain")] == ["競合不明"]
    assert [e["body"] for e in filter_events(events, speaker="unknown", tag="ambiguous")] == ["競合不明"]


@pytest.mark.parametrize(
    ("mean_speech_prob", "no_speech_prob", "avg_logprob", "reason"),
    [
        (0.96, 0.3555, -0.43, None),
        (None, 0.3555, -0.43, "no_speech"),
        (0.75, 0.3555, -0.43, "no_speech"),
        (0.96, 0.37, -0.43, "no_speech"),
        (0.96, 0.3555, -0.56, "no_speech"),
    ],
)
def test_local_reasr_requires_strong_speech_evidence_near_no_speech_limit(
    mean_speech_prob, no_speech_prob, avg_logprob, reason,
):
    assert reasr_rejection_reason(
        text="次の電車を待ちます",
        start_ms=1000,
        end_ms=3000,
        no_speech_prob=no_speech_prob,
        avg_logprob=avg_logprob,
        compression_ratio=1.15,
        standard_cues=[],
        mean_speech_prob=mean_speech_prob,
    ) == reason


def test_split_boundary_skips_a_small_kana_but_keeps_a_later_word_boundary():
    cue = {"start_ms": 0, "end_ms": 6000, "text": "いいなぁ 次の話です"}
    words = [
        {"word": "いいな", "start_ms": 0, "end_ms": 1800},
        {"word": "ぁ", "start_ms": 1800, "end_ms": 3000},
        {"word": "次の話です", "start_ms": 3000, "end_ms": 6000},
    ]

    cands = split_boundary_candidates(cue=cue, words=words)
    assert [(c["boundary_ms"], c["left_text"], c["right_text"]) for c in cands] == [
        (3000, "いいなぁ", "次の話です")
    ]
    assert cands[0]["natural_break"] is True


def test_external_sample_overlap_ratio_is_evaluated_in_worker(tmp_path):
    """別区間参照サンプルでも pyannote の重なり率を破棄せず品質検査へ渡す。"""
    import wave

    import numpy as np

    from live_recorder_windows.extended_ass_worker import run_worker_pipeline

    def _make_wav(path: Path, seconds: float = 4.0) -> Path:
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"\x00\x00" * int(16000 * seconds))
        return path

    main_wav = _make_wav(tmp_path / "main.wav", 6.0)
    ext_wav = _make_wav(tmp_path / "ext.wav", 4.0)

    def fake_pyannote(path: Path, _model: Path, dur_ms: int):
        n = max(1, int(dur_ms / 16.0))
        speech = np.ones(n, dtype=np.float32)
        overlap = np.ones(n, dtype=np.float32) if path == ext_wav else np.zeros(n, dtype=np.float32)
        return speech, overlap, 16.0

    def fake_embed(_path: Path, _model: Path, spans):
        return {key: np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32) for key, _s, _e in spans}

    request = {
        "pyannote_model_file": str(tmp_path / "p.onnx"),
        "wespeaker_model_file": str(tmp_path / "w.onnx"),
        "whisper_model_dir": str(tmp_path / "whisper"),
        "language": "ja",
        "device": "cpu",
        "compute_type": "int8",
        "standard_cues": [{"index": 1, "start_ms": 0, "end_ms": 3000, "text": "こんにちは"}],
        "sample_ids": [],
        "external_samples": [{"key": 100001, "wav": str(ext_wav)}],
        "duration_ms": 6000,
    }
    out = run_worker_pipeline(
        main_wav,
        request,
        pyannote_fn=fake_pyannote,
        embed_fn=fake_embed,
        reasr_fn=lambda *_a, **_k: [],
    )
    assert any(issue["cue_id"] == 100001 and issue["kind"] == "mixed" for issue in out["sample_quality_issues"])


def test_classify_embedding_requires_margin_between_other_speakers():
    import numpy as np

    from live_recorder_windows.extended_ass_audio import classify_embedding

    ref_t = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    s01 = np.array([0.0, 1.0, 0.0], dtype=np.float32)
    s02 = np.array([0.0, 0.0, 1.0], dtype=np.float32)
    # S01 と S02 にほぼ等距離（差 < 0.05）なら unknown に倒す（SPK-03）。
    ambiguous = np.array([0.0, 0.72, 0.69], dtype=np.float32)
    ambiguous /= np.linalg.norm(ambiguous)
    assert classify_embedding(ambiguous, ref_t, [("S01", s01), ("S02", s02)]) == ("unknown", None)
    clear_s01 = np.array([0.0, 0.90, 0.43], dtype=np.float32)
    clear_s01 /= np.linalg.norm(clear_s01)
    assert classify_embedding(clear_s01, ref_t, [("S01", s01), ("S02", s02)]) == ("other", "S01")


def test_reasr_overlap_allows_same_text_for_host_cue_until_speaker_check():
    from live_recorder_windows.extended_ass_audio import reasr_rejection_reason

    std = [{"index": 1, "start_ms": 1000, "end_ms": 3000, "text": "はい"}]
    # 通常候補は標準本文と重複除外されるが、overlap_cue_id=1 は Stage 4 の別人確認へ通す（EXT-01）。
    assert reasr_rejection_reason(
        text="はい", start_ms=1200, end_ms=2000, no_speech_prob=0.1, avg_logprob=-0.2,
        compression_ratio=1.0, standard_cues=std,
    ) == "duplicate_of_standard"
    assert reasr_rejection_reason(
        text="はい", start_ms=1200, end_ms=2000, no_speech_prob=0.1, avg_logprob=-0.2,
        compression_ratio=1.0, standard_cues=std, overlap_cue_id=1,
    ) is None


def test_merge_partial_complements_blocks_across_other_speaker_and_propagates_uncertain():
    from live_recorder_windows.extended_ass_audio import merge_partial_complements

    std = [
        {"cue_id": 1, "start_ms": 1000, "end_ms": 2000, "text": "えっと", "speaker_id": "T01",
         "speaker_role": "target_candidate", "asr_quality": "normal"},
        {"cue_id": 2, "start_ms": 2050, "end_ms": 2200, "text": "うん", "speaker_id": "S01",
         "speaker_role": "other", "asr_quality": "normal"},
    ]
    rec_blocked = [{"start_ms": 2250, "end_ms": 2600, "text": "それで", "speaker_id": "T01",
                    "speaker_role": "target_candidate", "avg_logprob": -0.2}]
    out_std, rem, notes = merge_partial_complements(standard_events=std, recovered_events=rec_blocked)
    assert len(rem) == 1 and not notes  # S01 を跨ぐため結合しない（EXT-03）

    std_solo = [std[0]]
    rec_low = [{"start_ms": 2100, "end_ms": 2600, "text": "それで", "speaker_id": "T01",
                "speaker_role": "target_candidate", "avg_logprob": -0.6}]
    out_std2, rem2, notes2 = merge_partial_complements(standard_events=std_solo, recovered_events=rec_low)
    assert not rem2 and len(notes2) == 1
    assert out_std2[0]["asr_quality"] == "uncertain"  # 補完側の低信頼を引き継ぐ（EXT-04）


def test_render_invariant_and_parse_part_validation():
    import pytest

    from live_recorder_windows.extended_ass_render import ExtendedAssMeta, ExtendedSpeechEvent, render_extended_ass
    from live_recorder_windows.extended_ass_view import parse_extended_ass

    meta = ExtendedAssMeta(
        session_id="s", segment_id="g", segment_no=1, duration_ms=10_000, started_at=None, sync_method=None,
        speech_generation="1-2", speech_from_last_good=False, samples=[], srt_state="valid", sync_offset_ms=0,
        timeline_shift_enabled=True, timeline_shifts=[], media_write_delta_ms=None, received_fallback_count=0,
        outside_comment_count=0, gap_excluded_comment_count=0, collection_gaps=[], result_kind="completed",
        partial_reasons=[], sample_quality_issues=[], models_used={}, speech_language="ja", speech_device="cpu",
    )
    ass_settings = {"speech_font_size": 42, "comment_font_size": 28, "outline_width": 2, "shadow_width": 0, "font_name": "X"}
    with pytest.raises(ValueError, match="重複"):
        render_extended_ass(
            meta=meta,
            speech_events=[
                ExtendedSpeechEvent("E0001", 0, 1000, "あ", standard_cue_id=1),
                ExtendedSpeechEvent("E0001", 1000, 2000, "い", standard_cue_id=2),
            ],
            note_events=[], comment_events=[], width=1920, height=1080, ass_settings=ass_settings,
        )

    broken_ass = (
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 1,0:00:00.00,0:00:01.00,Speech,T01:cand,0,0,0,id=E0001;part=1/2,前半\n"
        "Dialogue: 1,0:00:00.00,0:00:01.00,Speech,T01:cand,0,0,0,id=E0001;part=1/2,前半\n"
    )
    parsed = parse_extended_ass(broken_ass)
    assert parsed["events"][0]["body"] == "前半"
    assert any("duplicate_part=1" in msg for msg in parsed["part_issues"])
    assert any("parts=[1]/2" in msg for msg in parsed["part_issues"])


