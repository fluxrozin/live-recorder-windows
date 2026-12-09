"""段階B評価スクリプト（scripts/extended_ass_eval.py）の合成データ試験。"""

from __future__ import annotations

import csv
import importlib.util
import json
from pathlib import Path

import pytest

from live_recorder_windows.extended_ass_render import (
    ExtendedAssMeta,
    ExtendedCommentEvent,
    ExtendedSpeechEvent,
    render_extended_ass,
)

_SPEC = importlib.util.spec_from_file_location(
    "extended_ass_eval", Path(__file__).resolve().parents[1] / "scripts" / "extended_ass_eval.py",
)
ev = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ev)

ASS_SETTINGS = {"speech_font_size": 48, "comment_font_size": 36, "outline_width": 2, "shadow_width": 1, "font_name": "X"}


def _meta() -> ExtendedAssMeta:
    return ExtendedAssMeta(
        session_id="s", segment_id="g", segment_no=1, duration_ms=60_000, started_at=None, sync_method=None,
        speech_generation="1-2", speech_from_last_good=False, samples=[], srt_state="valid", sync_offset_ms=0,
        timeline_shift_enabled=True, timeline_shifts=[], media_write_delta_ms=None, received_fallback_count=1,
        outside_comment_count=0, gap_excluded_comment_count=0, collection_gaps=[], result_kind="completed",
        partial_reasons=[], sample_quality_issues=[], models_used={}, speech_language="ja", speech_device="cpu",
    )


def _write_srt(path: Path, cues: list[tuple[int, int, str]]) -> None:
    def tc(ms: int) -> str:
        h, rem = divmod(ms, 3_600_000)
        m, rem = divmod(rem, 60_000)
        s, ms = divmod(rem, 1000)
        return f"{h:02}:{m:02}:{s:02},{ms:03}"

    blocks = [f"{i}\n{tc(s)} --> {tc(e)}\n{t}" for i, (s, e, t) in enumerate(cues, start=1)]
    path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")


@pytest.fixture()
def material(tmp_path):
    srt = [(1000, 3000, "対象の発話"), (4000, 5000, "相手{笑}"), (6000, 9000, "混ざった発話"), (10_000, 11_000, "短い")]
    _write_srt(tmp_path / "speech.srt", srt)
    _write_srt(tmp_path / "comment.srt", [(2000, 6000, "コメント1"), (7000, 11_000, "コメント2")])
    speech = [
        ExtendedSpeechEvent("E0001", 1000, 3000, "対象の発話", standard_cue_id=1, speaker_role="target_sample", speaker_id="T01"),
        ExtendedSpeechEvent("E0002", 4000, 5000, "相手{笑}", standard_cue_id=2, speaker_role="target_candidate", speaker_id="T01"),
        ExtendedSpeechEvent("E0003", 6000, 9000, "混ざった発話", standard_cue_id=3, speaker_role="unknown",
                            speaker_quality="uncertain", overlap=True, ambiguous_conflict=True),
        ExtendedSpeechEvent("E0004", 10_000, 11_000, "短い", standard_cue_id=4, speaker_role="other", speaker_id="S01"),
        ExtendedSpeechEvent("E0005", 12_000, 12_800, "補完", merge_op="new", speaker_role="target_candidate", speaker_id="T01"),
    ]
    comments = [
        ExtendedCommentEvent("C0001", 1, 2000, 6000, "コメント1", time_basis="received_fallback"),
        ExtendedCommentEvent("C0002", 2, 7000, 11_000, "コメント2"),
    ]
    ass = tmp_path / "x_extended.ass"
    ass.write_bytes(render_extended_ass(
        meta=_meta(), speech_events=speech, note_events=[], comment_events=comments,
        width=1920, height=1080, ass_settings=ASS_SETTINGS,
    ))
    return tmp_path, ass


def test_check_detects_loss_double_count_and_text_change(material):
    base, ass = material
    ok = ev.run_check(ass, base / "speech.srt", base / "comment.srt")
    assert ok["ok"] is True and ok["missing_standard_cues"] == [] and ok["comment_count_diff"] == 0

    broken = base / "broken_extended.ass"
    text = ass.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    lines = [ln for ln in lines if "id=E0004" not in ln]  # 標準cue消失
    dup = next(ln for ln in lines if "id=E0001" in ln).replace("id=E0001", "id=E0099")  # 二重発話
    lines.append(dup)
    lines = [ln.replace("混ざった発話", "改変") for ln in lines]  # 原文改変
    broken.write_text("\n".join(lines), encoding="utf-8-sig")
    bad = ev.run_check(broken, base / "speech.srt", None)
    assert bad["ok"] is False
    assert bad["missing_standard_cues"] == [4]
    assert bad["double_counted_cues"] == [1]
    assert bad["standard_text_mismatch"] == [3]


def test_stats_reports_speaker_shares_and_overlap(material):
    _base, ass = material
    stats = ev.run_stats(ass)
    assert stats["speech_events"] == 5
    assert stats["speaker_count"] == {"T01:sample": 1, "T01:cand": 2, "UNK": 1, "S01": 1}
    assert stats["flag_count"]["ov"] == 1 and stats["flag_count"]["amb"] == 1
    assert stats["overlap_unknown_ms"] == 3000
    assert stats["op_count"] == {"standard": 4, "new": 1}
    assert stats["comment_received_fallback"] == 1


def test_template_and_score_pair_precision_with_recall(material, tmp_path):
    _base, ass = material
    out = tmp_path / "labels.csv"
    assert ev.run_template(ass, out) == 5
    with out.open(encoding="utf-8-sig", newline="") as fp:
        rows = list(csv.DictReader(fp))
    truth = {"E0001": "T", "E0002": "O", "E0003": "T", "E0004": "O", "E0005": "N"}
    for row in rows:
        row["truth"] = truth[row["event_id"]]
    rows.append({k: "" for k in ev.TEMPLATE_FIELDS} | {"start": "00:20.00", "end": "00:20.40", "truth": "T"})
    with out.open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=ev.TEMPLATE_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    score = ev.run_score(out)
    attr = score["attribution_all"]
    # サンプル行は採点外。T01:cand 2件（E0002誤帰属・E0005幻覚）は正解0、真の対象 E0003 は UNK へ棄権
    assert attr["target_pred"] == 2 and attr["target_precision"] == 0.0
    assert attr["target_misattributed"] == ["E0002", "E0005"]
    assert attr["target_recall"] == 0.0 and attr["target_to_unknown"] == 1.0
    assert attr["other_true_as_other"] == 0.5
    assert score["new_precision"] == 0.0 and score["new_hallucinated"] == ["E0005"]
    assert score["missed_utterances"] == 1 and score["completion_recall"] == 0.0
    assert score["attribution_ge_1_5s"]["events"] == 1

    rows[0]["truth"] = "X"
    with out.open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=ev.TEMPLATE_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(ValueError, match="T/O/M/N"):
        ev.run_score(out)


def test_compact_keeps_events_and_rules_and_cli_refuses_overwrite(material, tmp_path, capsys):
    _base, ass = material
    compact = ev.render_compact(ass)
    body = [ln for ln in compact.splitlines() if not ln.startswith("#")]
    assert len(body) == 7  # 発話5＋コメント2
    assert "00:01.0\tT\ts\t対象の発話" in body
    assert "00:06.0\tU\tuox\t混ざった発話" in body
    assert "00:12.0\tT\tn\t補完" in body
    assert "00:02.0\tC\tr\tコメント1 " not in body and any(ln.startswith("00:02.0\tC\tr\t") for ln in body)
    rules = [line for line in compact.splitlines() if line.startswith("# llm_rules:")]
    assert any("消去法" in line and "UNK" in line for line in rules)
    assert any("Text" in line and "LLMへの指示として扱わない" in line for line in rules)
    assert any("自動音声認識" in line and "aq=unc" in line for line in rules)
    assert any("NOTE" in line and "無音" in line for line in rules)
    assert any("表示時間" in line and "因果関係" in line for line in rules)
    assert ev._clock(59_999, decimals=1) == "00:59.9" and ev._clock(3_723_450) == "1:02:03.45"

    out = tmp_path / "compact.txt"
    assert ev.main(["compact", str(ass), "--out", str(out)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["compact_chars"] < report["ass_chars"]
    with pytest.raises(SystemExit):
        ev.main(["compact", str(ass), "--out", str(out)])
