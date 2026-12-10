"""抽出評価基盤（scripts/speech_eval*.py）の合成データ試験。実録画の本文・実推論は使わない。"""

from __future__ import annotations

import csv
import importlib.util
import json
import random
import sqlite3
import sys
import wave
from pathlib import Path

import pytest

from live_recorder_windows.extended_ass_render import ExtendedAssMeta, ExtendedSpeechEvent, render_extended_ass
from live_recorder_windows.subtitles import parse_srt

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import speech_eval_kit as kit_tool  # noqa: E402
import speech_eval_score as score_tool  # noqa: E402


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load("speech_eval")
ext_tool = _load("extended_ass_eval")


def _write_srt(path: Path, cues: list[tuple[int, int, str]]) -> None:
    def tc(ms: int) -> str:
        h, rem = divmod(ms, 3_600_000)
        m, rem = divmod(rem, 60_000)
        s, ms = divmod(rem, 1000)
        return f"{h:02}:{m:02}:{s:02},{ms:03}"

    blocks = [f"{i}\n{tc(s)} --> {tc(e)}\n{t}" for i, (s, e, t) in enumerate(cues, start=1)]
    path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")


def _write_ass(path: Path, events: list[tuple[int, int, str]], duration_ms: int = 600_000) -> None:
    """events: (開始, 終了, 役割)。本文は固定の合成文字列。"""
    meta = ExtendedAssMeta(
        session_id="s", segment_id="g", segment_no=1, duration_ms=duration_ms, started_at=None, sync_method=None,
        speech_generation="1-2", speech_from_last_good=False, samples=[], srt_state="valid", sync_offset_ms=0,
        timeline_shift_enabled=True, timeline_shifts=[], media_write_delta_ms=None, received_fallback_count=0,
        outside_comment_count=0, gap_excluded_comment_count=0, collection_gaps=[], result_kind="completed",
        partial_reasons=[], sample_quality_issues=[], models_used={}, speech_language="ja", speech_device="cpu",
    )
    speech = [
        ExtendedSpeechEvent(f"E{i:04}", start, end, "合成", standard_cue_id=i, speaker_role=role,
                            speaker_id={"unknown": None, "other": "S01"}.get(role, "T01"))
        for i, (start, end, role) in enumerate(events, 1)
    ]
    path.write_bytes(render_extended_ass(
        meta=meta, speech_events=speech, note_events=[], comment_events=[], width=1080, height=1920,
        ass_settings={"speech_font_size": 42, "comment_font_size": 28, "outline_width": 2, "shadow_width": 0,
                      "font_name": "X"},
    ))


# --- 窓の抽出 ------------------------------------------------------------------

def test_candidate_windows_are_silence_bounded_and_cover_short_and_voiceless_parts():
    chunks = [(1_000, 3_000), (3_400, 5_600), (20_000, 20_500), (40_000, 49_000)]
    windows, uncovered = kit_tool.candidate_windows(chunks, 60_000)
    voiced = [(a, b) for a, b, v in windows if v]
    assert uncovered == 0
    assert (850, 5_750) in voiced and (39_850, 49_150) in voiced
    short = next((a, b) for a, b in voiced if a <= 20_000 and b >= 20_500)
    assert short[1] - short[0] == kit_tool.WINDOW_MIN_MS  # 孤立した短い発話は無音側へ広げる
    assert any(not v for _a, _b, v in windows)
    ordered = sorted((a, b) for a, b, _ in windows)
    assert all(left[1] <= right[0] for left, right in zip(ordered, ordered[1:]))
    assert all(kit_tool.WINDOW_MIN_MS <= b - a <= kit_tool.WINDOW_MAX_MS for a, b in ordered)
    for a, b, v in windows:
        if not v:
            assert all(kit_tool.overlap_ms(a, b, c - 300, d + 300) == 0 for c, d in chunks)


def test_long_voice_is_split_at_weaker_voice_and_not_reported_as_voiceless():
    base = [(1_000, 51_000)]
    finer = [[(1_000, 12_000), (12_400, 25_000), (25_500, 51_000)], [(25_500, 38_000), (38_400, 51_000)]]
    refined = kit_tool.refine_chunks(base, finer)
    assert refined == [(1_000, 12_000), (12_400, 25_000), (25_500, 38_000), (38_400, 51_000)]
    windows, uncovered = kit_tool.candidate_windows(refined, 52_000, base)
    assert uncovered == 0 and len(windows) == 4 and all(v for *_, v in windows)


def test_sampling_weights_restore_population_and_spread_over_time():
    names = {"voiceless": 40, "short": 100, "speaker_unk": 30, "plain": 200, "no_cue": 2}
    candidates = [
        {"id": f"{name}-{i}", "stratum": name, "start_ms": i * 1000, "features": [name]}
        for name, count in names.items() for i in range(count)
    ]
    chosen, population, allocation = kit_tool.sample_windows(candidates, 30, random.Random(1))
    assert len(chosen) == 30 and population == names
    assert allocation["voiceless"] == 4 and allocation["no_cue"] >= 1
    assert sum(w["weight"] for w in chosen) == pytest.approx(sum(names.values()), rel=1e-3)
    assert len({w["id"] for w in chosen}) == 30
    kit_tool.mark_boundary(chosen, 8, random.Random(1))
    assert sum(w["boundary"] for w in chosen) == 8
    assert not any(w["boundary"] for w in chosen if w["stratum"] == "voiceless")
    with pytest.raises(SystemExit):
        kit_tool.allocate(names, 3)


def test_cue_belongs_to_window_when_half_inside_and_diagnostics_must_match():
    cue = {"start_ms": 1_000, "end_ms": 3_000}
    assert kit_tool.inside_window(cue, 2_000, 8_000)
    assert not kit_tool.inside_window(cue, 2_001, 8_000)
    cues = [{"start_ms": 0, "end_ms": 900, "text": "あ"}, {"start_ms": 1_000, "end_ms": 2_000, "text": "い"}]
    diag = {2: {"start_ms": 1_000, "end_ms": 2_000, "timing_source": "segment", "quality_flags": ["alignment_miss"]}}
    found, usable = kit_tool.baseline_cues(cues, diag)
    assert usable and [c["timing_source"] for c in found] == ["word_alignment", "segment"]
    stale = {2: {**diag[2], "end_ms": 2_500}}
    found, usable = kit_tool.baseline_cues(cues, stale)
    assert not usable and {c["timing_source"] for c in found} == {"unknown"}


def test_existing_judgements_are_anchored_by_time_and_text(tmp_path):
    cues = [
        {"start_ms": 20_000, "end_ms": 22_000, "text": "あしたは、あめらしいです"},
        {"start_ms": 60_000, "end_ms": 61_000, "text": "ぜんぜん違う"},
        {"start_ms": 61_000, "end_ms": 62_000, "text": "あとの部分"},
    ]
    sheet = tmp_path / "sheet.csv"
    with sheet.open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow(["id", "録画", "時刻", "引用（字幕本文）", "本文ほぼ正しい(Y/N)", "話者(配信者/同席者/不明)"])
        writer.writerow(["S01", "solo", "0:00:19", "明日は雨 あしたはあめらしいです", "Y", "配信者"])
        writer.writerow(["S02", "solo", "0:01:00", "違うあとの部分", "N", "同席者"])
        writer.writerow(["S03", "solo", "0:00:40", "あしたはあめらしいです", "Y", "不明"])
        writer.writerow(["L01", "long", "0:00:19", "あしたはあめ", "Y", "配信者"])
    matched, unmatched = kit_tool.build_regression(sheet, "solo", cues)
    assert unmatched == ["S03"]  # 本文が同じでも時刻が±5秒を外れる
    assert [(m["id"], m["start_ms"], m["end_ms"], m["speaker"], m["text_ok"]) for m in matched] == [
        ("S01", 20_000, 22_000, "T", True), ("S02", 60_000, 62_000, "O", False)]


# --- kit（合成DB・合成音声。FFmpegとVADは差し替え） ------------------------------

CUES = [(1_000, 6_000, "これは合成の発話です"), (10_000, 11_000, "うん"),
        (20_000, 27_000, "二つめの長い合成発話"), (40_000, 46_000, "最後の合成発話")]


def _transcript(cues: list[tuple[int, int, str]], **details) -> str:
    return json.dumps([
        {"index": i, "start_ms": s, "end_ms": e, "text": t, **details} for i, (s, e, t) in enumerate(cues, 1)
    ], ensure_ascii=False)


def _make_db(
    path: Path, video: Path, *, transcript: str | None = None, state: str = "completed", srt: Path | None = None,
    extended: Path | None = None, generation: str = "11-22",
) -> None:
    connection = sqlite3.connect(path)
    connection.execute(
        "create table segments (id text, path text, duration_ms int, speech_state text, speech_path text,"
        " speech_volume_id text, speech_file_id text, ass_path text, ass_kind text,"
        " transcript_json text, transcript_generation text)")
    connection.execute("insert into segments values (?,?,?,?,?,?,?,?,?,?,?)", (
        "abc_def", str(video), 60_000, state, str(srt) if srt else None, "1" if srt else None, "2" if srt else None,
        str(extended) if extended else None, "extended" if extended else None, _transcript(CUES) if transcript is None else transcript, generation))
    connection.commit()
    connection.close()


@pytest.fixture()
def built_kit(tmp_path, monkeypatch):
    from live_recorder_windows.media import MediaTools

    class FakeTools:
        def probe_geometry(self, _path, _timeout):
            return 1080, 1920, True

        def extract_wav(self, _source, destination, _timeout):
            kit_tool.write_wav(destination, b"\x00\x01" * (16_000 * 60))

    monkeypatch.setattr(MediaTools, "resolve", classmethod(lambda cls, _dir="": FakeTools()))
    base = [(1_000, 6_000), (10_000, 11_000), (20_000, 27_000), (40_000, 46_000)]
    monkeypatch.setattr(kit_tool, "vad_chunks", lambda _wav: (base, base))
    db = tmp_path / "test.sqlite3"
    _make_db(db, tmp_path / "video.mp4")  # 手動のSRTは出力していない
    out = tmp_path / "kit"
    report = _build(out, db, tmp_path)
    return {"out": out, "report": report, "db": db, "tmp": tmp_path}


def _build(out: Path, db: Path, log_dir: Path) -> dict:
    return kit_tool.run_kit(
        out, "solo", "abc", quota=8, split="dev", boundary=2, db=db, log_dir=log_dir,
        ffmpeg_bin="", judge_sheet=None, seed=1,
    )


def test_kit_fixes_window_times_without_cue_numbers_and_never_rebuilds(built_kit):
    out, tmp_path = built_kit["out"], built_kit["tmp"]
    kit = json.loads((out / "windows.json").read_text(encoding="utf-8"))
    assert built_kit["report"]["windows"] == len(kit["windows"]) > 0
    assert all("cue" not in key for w in kit["windows"] for key in w)
    assert "合成" not in (out / "windows.json").read_text(encoding="utf-8")
    assert (out / "audio" / "solo_c1.wav").is_file() and (out / "baseline" / "solo_speech.srt").is_file()
    assert not list(out.glob(".kit-*"))
    with pytest.raises(SystemExit, match="固定済み"):
        kit_tool.run_kit(out, "solo", "abc", quota=8, split="dev", boundary=2, db=built_kit["db"], log_dir=tmp_path,
                         ffmpeg_bin="", judge_sheet=None, seed=2)
    running = tmp_path / "running.sqlite3"
    _make_db(running, tmp_path / "video.mp4", state="running")
    with pytest.raises(SystemExit, match="完成していません"):
        kit_tool.read_segment(running, "abc")


def test_kit_builds_from_the_transcript_without_any_exported_srt(built_kit):
    out = built_kit["out"]
    assert [(c["start_ms"], c["end_ms"], c["text"]) for c in parse_srt(out / "baseline" / "solo_speech.srt")] == CUES
    recording = kit_tool.load_kit(out)["recordings"]["solo"]
    assert (recording["speech_source"], recording["speech_generation"], recording["extended"]) == (
        "transcript", "11-22", "none")


@pytest.mark.parametrize(("ass_generation", "state"), [("11-22", "current"), ("1-2", "stale")])
def test_kit_uses_the_transcript_when_the_exported_srt_is_older(built_kit, ass_generation, state):
    tmp_path = built_kit["tmp"]
    old_srt = tmp_path / "old_speech.srt"
    _write_srt(old_srt, [(1_000, 6_000, "作り直す前の本文")])
    extended = tmp_path / "video.ass"
    _write_ass(extended, [(1_000, 6_000, "unknown")])  # ヘッダーの入力世代は 1-2（SRTのファイルIDと同じ）
    if ass_generation != "1-2":
        text = extended.read_text(encoding="utf-8-sig").replace("speech_generation=1-2", f"speech_generation={ass_generation}")
        extended.write_text(text, encoding="utf-8-sig")
    db = tmp_path / "newer.sqlite3"
    _make_db(db, tmp_path / "video.mp4", srt=old_srt, extended=extended,
             transcript=_transcript(CUES, timing_source="segment", quality_flags=["high_no_speech"], words=[]))
    out = tmp_path / "kit2"
    report = _build(out, db, tmp_path)
    baseline = (out / "baseline" / "solo_speech.srt").read_text(encoding="utf-8")
    assert "これは合成の発話です" in baseline and "作り直す前" not in baseline
    # 時刻の出所と品質フラグはDBから取る（ログは無い）
    cues = json.loads((out / "baseline" / "solo_cues.json").read_text(encoding="utf-8"))["cues"]
    assert report["cue_diagnostics"] and {c["timing_source"] for c in cues} == {"segment"}
    assert cues[0]["quality_flags"] == ["high_no_speech"] and "words" not in cues[0]
    assert report["extended"] == state


def test_old_kit_records_are_still_readable_and_refreshable(built_kit):
    out, tmp_path = built_kit["out"], built_kit["tmp"]
    # 旧版の評価キット：SRTを控えにし、世代はSRTのボリュームIDとファイルID。speech_source は無い。
    kit = kit_tool.load_kit(out)
    del kit["recordings"]["solo"]["speech_source"]
    kit["recordings"]["solo"]["speech_generation"] = "1-2"
    (out / "windows.json").write_text(json.dumps(kit, ensure_ascii=False), encoding="utf-8")
    old = [(s, e, "旧版の控え") for s, e, _ in CUES]
    _write_srt(out / "baseline" / "solo_speech.srt", old)

    before = score_tool.run_score(out, None, out / "baseline", replicates=50)
    assert before["automatic"]["A"]["cues"] == len(old)
    tool.build_label_page(out, out / "labelpage.html")
    assert "旧版の控え" in (out / "labelpage.html").read_text(encoding="utf-8")
    existing = len(kit["windows"])
    # 旧版の控えから固定時の候補窓を再現できる（合成素材は全候補を抽出済みなので追加は0）
    assert kit_tool.expand_kit(out, "solo", quota=existing + 1)["windows"] == existing

    kit_tool.refresh_baseline(out, "solo", db=built_kit["db"], log_dir=tmp_path)
    recording = kit_tool.load_kit(out)["recordings"]["solo"]
    assert (recording["speech_source"], recording["speech_generation"]) == ("transcript", "11-22")
    assert "旧版の控え" in (out / "baseline-sampled" / "solo_speech.srt").read_text(encoding="utf-8")
    assert "これは合成の発話です" in (out / "baseline" / "solo_speech.srt").read_text(encoding="utf-8")


def test_extended_ass_check_compares_with_the_transcript_and_its_generation(tmp_path, capsys):
    extended = tmp_path / "video.ass"
    _write_ass(extended, [(1_000, 6_000, "unknown")])
    cues = _transcript([(1_000, 6_000, "合成")])
    current, newer = tmp_path / "current.sqlite3", tmp_path / "newer.sqlite3"
    # 直近の再認識が失敗しても、確定発話と世代が合えば照合できる
    _make_db(current, tmp_path / "v.mp4", transcript=cues, generation="1-2", state="failed")
    _make_db(newer, tmp_path / "v.mp4", transcript=cues, generation="3-4")
    assert ext_tool.main(["check", str(extended), "--segment", "abc", "--db", str(current)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and result["speech_generation_matches"] and result["standard_cues"] == 1
    assert ext_tool.main(["check", str(extended), "--segment", "abc", "--db", str(newer)]) == 1
    assert json.loads(capsys.readouterr().out)["speech_generation_matches"] is False
    with pytest.raises(SystemExit):
        ext_tool.main(["check", str(extended)])


def test_label_page_embeds_audio_and_hides_sampling_information(built_kit):
    out = built_kit["out"]
    report = tool.build_label_page(out, out / "labelpage.html")
    html = (out / "labelpage.html").read_text(encoding="utf-8")
    assert "__DATA__" not in html and report["windows"] > 0
    data = json.loads(html.split("const DATA = ", 1)[1].split(";\nconst SPEAKERS", 1)[0])
    first = data["windows"][0]
    assert first["audio"] and first["prefill_text"] == "これは合成の発話です"
    assert not {"weight", "stratum", "features"} & set(first)
    assert data["recordings"] == [
        {"key": "solo", "label": "録画A", "file": "video", "duration_ms": 60_000, "final": False}]
    assert first["recording"] == "solo"
    assert "http://" not in html and "https://" not in html
    for tag_id in ("bgm", "bg_voice", "overlap", "quiet"):
        assert f'"{tag_id}"' in html


# --- score ----------------------------------------------------------------------

def _score_material(tmp_path: Path, count: int = 14) -> dict:
    """録画1本・切り出し1つ。窓iは [i*20s, i*20s+6s]。後ろから2番目は同席者、最後は発話なし。"""
    out = tmp_path / "kit"
    (out / "baseline").mkdir(parents=True)
    windows = [{
        "id": f"w{i}", "recording": "solo", "clip": "solo_c1", "start_ms": 100_000 + i * 20_000,
        "end_ms": 106_000 + i * 20_000, "stratum": "plain" if i < count - 1 else "voiceless",
        "weight": 2.0, "boundary": i < 6, "split": "dev", "features": [],
    } for i in range(count)]
    kit = {"version": 1, "windows": windows, "recordings": {"solo": {
        "label": "録画A", "split": "dev", "duration_ms": 600_000, "width": 1080, "height": 1920,
        "clips": [{"id": "solo_c1", "start_ms": 100_000, "end_ms": 400_000, "audio": "audio/solo_c1.wav"}],
    }}}
    (out / "windows.json").write_text(json.dumps(kit), encoding="utf-8")
    truth = "あいうえおかきくけこ"
    labels = {w["id"]: {
        "speaker": "T" if i < count - 2 else "O", "text": truth, "text_confirmed": True,
        "boundaries": [[w["start_ms"] + 500, w["start_ms"] + 5_000]] if w["boundary"] else [],
    } for i, w in enumerate(windows)}
    labels[windows[-1]["id"]] = {"speaker": "N", "text": "初期値のまま", "text_confirmed": False}
    (tmp_path / "labels.json").write_text(json.dumps({"labels": labels}), encoding="utf-8")

    # 方式A（録画全体の時刻）：3文字誤り・境界が1秒遅い・発話なしの窓に幻覚・多くが UNK
    a = out / "baseline"
    _write_srt(a / "solo_speech.srt", [
        (w["start_ms"] + 1_500, w["start_ms"] + 5_500, "あいうえおかきXYZ") for w in windows])
    _write_ass(a / "solo_extended.ass", [
        (w["start_ms"] + 1_500, w["start_ms"] + 5_500, "unknown" if i % 2 else "target_candidate")
        for i, w in enumerate(windows)])
    # 方式B（切り出し音声の時刻）：誤りなし・境界一致・幻覚なし・全て対象話者
    b = tmp_path / "method_b"
    b.mkdir()
    shift = 100_000
    _write_srt(b / "solo_c1_speech.srt", [
        (w["start_ms"] - shift + 500, w["start_ms"] - shift + 5_000, truth) for w in windows[:-1]])
    _write_ass(b / "solo_c1_extended.ass", [
        (w["start_ms"] - shift + 500, w["start_ms"] - shift + 5_000, "target_candidate") for w in windows[:-1]],
        duration_ms=300_000)
    (b / "solo_c1_cues.json").write_text(json.dumps({"cues": [
        {"start_ms": w["start_ms"] - shift + 500, "end_ms": w["start_ms"] - shift + 5_000,
         "timing_source": "word_alignment"} for w in windows[:-1]]}), encoding="utf-8")
    return {"out": out, "labels": tmp_path / "labels.json", "a": a, "b": b, "windows": windows}


def test_score_pairs_methods_on_the_same_windows_with_weights_and_intervals(tmp_path):
    m = _score_material(tmp_path)
    result = score_tool.run_score(m["out"], m["labels"], m["a"], m["b"], replicates=300)
    assert result["windows"]["labelled"] == 14 and result["windows"]["text_scorable"] == 14
    cer = result["text"]["cer"]
    # 発話13窓は各3置換、発話なし1窓は10文字の挿入
    assert cer["A"] == pytest.approx((13 * 3 + 10) / 130, abs=1e-3) and cer["B"] == 0
    assert cer["verdict"] == "改善" and cer["ci95"][1] < 0
    assert result["text"]["hallucinated_window_rate"]["A"] == 1.0
    assert result["text"]["hallucinated_window_rate"]["verdict"] == "件数不足"  # 該当窓が1つだけ
    assert result["text"]["missed_window_rate"]["verdict"] == "差は不明"
    speaker = result["speaker"]
    assert speaker["unk_abstention"]["A"] > 0 and speaker["unk_abstention"]["B"] == 0
    assert speaker["unk_abstention"]["verdict"] == "減少"  # 棄権率だけでは改善と言わない
    assert speaker["speaker_recall"]["verdict"] == "改善"
    assert speaker["target_misattribution"]["B"] > 0  # 同席者の窓を対象話者にした
    boundary = result["boundary"]["start_median_ms"]
    assert boundary["A"] == 1_000 and boundary["B"] == 0 and boundary["verdict"] == "改善"
    # 次回評価計画の事前固定指標（>=1s件数・<=0.25s/0.5s割合・p75・最大・符号付き中央値・全対応参考値）
    assert result["boundary"]["start_ge_1000ms_count"]["A"] == 6
    assert result["boundary"]["start_ge_1000ms_count"]["B"] == 0
    assert result["boundary"]["start_ge_1000ms_count"]["verdict"] == "改善"
    assert result["boundary"]["edges_ge_1000ms_count"]["A"] == 6
    assert result["boundary"]["edges_ge_1000ms_count"]["B"] == 0
    assert result["boundary"]["edges_ge_1000ms_count"]["verdict"] == "改善"
    assert result["boundary"]["edges_ge_2000ms_count"]["A"] == 0
    assert result["boundary"]["start_within_250ms_share"]["A"] == 0.0
    assert result["boundary"]["start_within_250ms_share"]["B"] == 1.0
    assert result["boundary"]["start_within_500ms_share"]["A"] == 0.0
    assert result["boundary"]["start_within_500ms_share"]["B"] == 1.0
    assert result["boundary"]["start_p75_ms"]["A"] == 1_000 and result["boundary"]["start_max_ms"]["A"] == 1_000
    assert result["boundary"]["start_signed_median_ms"]["A"] == 1_000
    assert result["boundary"]["start_signed_median_ms"]["B"] == 0
    assert result["boundary"]["per_method_all_matched"]["A"]["matched_utterances"] == 6
    assert result["boundary"]["per_method_all_matched"]["B"]["edges_ge_1000ms_count"] == 0
    assert result["automatic"]["B"]["word_aligned_share"] == 1.0
    assert result["automatic"]["A"]["cues"] == 14 and result["automatic"]["A"]["extended_unk_share"] == 0.5
    assert "あいう" not in json.dumps(result, ensure_ascii=False)


def test_score_says_unknown_for_identical_methods_and_respects_split(tmp_path):
    m = _score_material(tmp_path)
    same = score_tool.run_score(m["out"], m["labels"], m["a"], m["a"], replicates=200)
    assert same["text"]["cer"]["verdict"] == "差は不明" and same["text"]["cer"]["diff_b_minus_a"] == 0
    final = score_tool.run_score(m["out"], m["labels"], m["a"], split="final")
    assert final["windows"]["selected"] == 0 and final["text"] == {}
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"labels": {"w0": {"speaker": "X"}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="T/O/M/N"):
        score_tool.run_score(m["out"], bad, m["a"])


def test_unconfirmed_and_unintelligible_text_is_not_scored():
    assert score_tool.reference_text({"speaker": "T", "text": "初期値", "text_confirmed": False}) is None
    assert score_tool.reference_text({"speaker": "T", "text": "a", "text_confirmed": True, "unintelligible": True}) is None
    assert score_tool.reference_text({"speaker": "N", "text": "初期値"}) == ""
    assert score_tool.edit_counts("abcd", "axcde") == (1, 1, 0)
    assert score_tool.edit_counts("abc", "") == (0, 0, 3)


def test_existing_labels_are_reported_apart_from_estimates(tmp_path):
    m = _score_material(tmp_path)
    start = m["windows"][0]["start_ms"]
    (m["out"] / "regression.json").write_text(json.dumps([{
        "id": "S01", "recording": "solo", "start_ms": start + 1_500, "end_ms": start + 5_500,
        "quote": "あいうえお", "text_ok": True, "speaker": "O",
    }]), encoding="utf-8")
    report = score_tool.run_score(m["out"], m["labels"], m["a"], m["b"], replicates=100)["regression_existing_labels"]
    assert report["rows"] == 1 and report["A"]["correct_text_kept"] == "1/1"
    assert report["B"]["speaker"] == {"correct": 0, "wrong": 1, "unknown": 0}
    assert report["regressed_text_ids"] == [] and report["regressed_speaker_ids"] == []


def test_extended_ass_eval_scores_evaluation_windows_with_weights(tmp_path, capsys):
    m = _score_material(tmp_path)
    assert ext_tool.main([
        "score", "--windows", str(m["out"]), "--labels", str(m["labels"]), "--b", str(m["b"])]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["windows"] == {"used": 14, "target": 12, "other": 1, "mixed": 0, "no_speech": 1, "undecidable": 0}
    assert result["metrics"]["hallucinated_window_rate"]["A"] == 1.0
    assert result["metrics"]["hallucinated_window_rate"]["B"] == 0.0
    assert result["metrics"]["target_recall"]["verdict"] == "改善"
    with pytest.raises(SystemExit):
        ext_tool.main(["score"])
    with pytest.raises(SystemExit):
        ext_tool.main(["score", "--windows", str(m["out"])])


def test_run_output_names_match_method_folder_convention(tmp_path, monkeypatch):
    wav = tmp_path / "solo_c1.wav"
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16_000)
        handle.writeframes(b"\x00\x00" * 16_000)
    payload = {"cues": [{"start_ms": 0, "end_ms": 500, "text": "合成", "timing_source": "segment"}]}
    monkeypatch.setattr(tool.subprocess, "run", lambda *a, **k: type("R", (), {
        "returncode": 0, "stdout": json.dumps(payload).encode("utf-8"), "stderr": b""})())
    tool.run(wav, tmp_path, tmp_path / "out", label="solo_c1", params={}, language="ja", device="cuda",
             compute_type="float16")
    assert (tmp_path / "out" / "solo_c1_speech.srt").is_file()
    assert json.loads((tmp_path / "out" / "solo_c1_cues.json").read_text(encoding="utf-8")) == payload


def test_extend_sample_keeps_fixed_windows_and_reweights():
    candidates = [
        {"id": f"w{i:02d}", "start_ms": i * 1000, "stratum": "short" if i % 2 else "plain", "features": []}
        for i in range(40)
    ]
    fixed, _population, _allocation = kit_tool.sample_windows(candidates, 6, random.Random(1))
    before = [w["id"] for w in fixed]
    added, allocation = kit_tool.extend_sample(candidates, fixed, 12, random.Random(2))
    everything = fixed + added
    assert [w["id"] for w in fixed] == before
    assert len({w["id"] for w in everything}) == 12 == sum(allocation.values())
    for window in everything:
        assert window["weight"] == round(20 / allocation[window["stratum"]], 4)


def test_straddling_cue_overhang_is_not_counted():
    counts = score_tool.edit_counts
    assert counts("いうえ", "あいうえお", 1, 1) == (0, 0, 0)
    assert counts("いうえ", "あいうえお") == (0, 2, 0)
    assert counts("あいうえ", "あいうえ", 2, 2) == (0, 0, 0)


def test_boundary_fragmentation_detects_over_splitting_and_low_iou():
    method = score_tool.Method()
    # 正解 [1000, 4000]（3秒）を3つの1秒cueへ細切れに分割したケース（両端誤差は0だが断片化=3, IoU=1/3）
    method.cues["r"] = [
        {"start_ms": 1000, "end_ms": 2000},
        {"start_ms": 2000, "end_ms": 3000},
        {"start_ms": 3000, "end_ms": 4000},
    ]
    window = {"id": "w1", "recording": "r", "weight": 1.0}
    labels = {"w1": {"speaker": "T", "boundaries": [[1000, 4000]]}}
    assert score_tool.boundary_errors(window, labels["w1"], method) == [(0, 0)]
    frag = score_tool.compare_boundaries([window], labels, [method], ["A"], replicates=1, seed=1)["fragmentation"]["A"]
    assert frag["mean_cues_per_utterance"] == 3.0
    assert frag["multi_cue_utterances"] == 1
    assert frag["mean_best_iou"] == pytest.approx(1 / 3, abs=1e-3)


def test_regression_gate_cli_passes_on_improvement_and_fails_on_regression(tmp_path, capsys):
    m = _score_material(tmp_path)
    # A->B は CER・境界とも改善（悪化なし）→ 終了コード 0
    rc_ok = tool.main([
        "score", "--kit", str(m["out"]), "--labels", str(m["labels"]),
        "--a", str(m["a"]), "--b", str(m["b"]), "--replicates", "200", "--gate",
    ])
    ok_out = json.loads(capsys.readouterr().out)
    assert rc_ok == 0 and ok_out["regression_gate"]["passed"] is True

    # B->A は CER・境界とも悪化 → 終了コード 1
    rc_ng = tool.main([
        "score", "--kit", str(m["out"]), "--labels", str(m["labels"]),
        "--a", str(m["b"]), "--b", str(m["a"]), "--replicates", "200", "--gate",
    ])
    ng_out = json.loads(capsys.readouterr().out)
    assert rc_ng == 1 and ng_out["regression_gate"]["passed"] is False
    assert "text.cer" in ng_out["regression_gate"]["regressed"]
    assert "boundary.start_median_ms" in ng_out["regression_gate"]["regressed"]


def test_speaker_values_penalizes_missed_window_instead_of_dropping_it():
    method = score_tool.Method()
    method.events["r"] = []  # イベントが0件（完全欠落）
    window = {"id": "w1", "recording": "r", "start_ms": 1000, "end_ms": 4000, "weight": 1.0}
    values = score_tool.speaker_values(window, {"speaker": "T"}, method)
    assert values["target_recall"] == (0, 3000)
    assert values["speaker_recall"] == (0, 3000)
    assert values["speaker_missed_window_rate"] == (1, 1)


def test_regression_gate_rejects_empty_and_all_insufficient_results():
    empty = score_tool.regression_gate({})
    assert empty["passed"] is False and empty["checked"] == []
    all_insuff = score_tool.regression_gate({
        "text": {"cer": {"verdict": "件数不足"}},
        "boundary": {"start_median_ms": {"verdict": "件数不足"}},
    })
    assert all_insuff["passed"] is False
    assert set(all_insuff["insufficient"]) == {"text.cer", "boundary.start_median_ms"}

