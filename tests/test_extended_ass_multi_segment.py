"""拡張ASS：同じ録画の別区間のサンプル再利用（全区間をまとめて生成）の合成データ試験。"""

from __future__ import annotations

import json
import struct
import sys
import wave
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import sqlalchemy as sa

from live_recorder_windows import extended_ass_audio, extended_ass_worker, subtitles
from live_recorder_windows.database import segments
from live_recorder_windows.extended_ass_audio import l2_normalize
from live_recorder_windows.extended_ass_render import ExtendedAssMeta, render_extended_ass
from live_recorder_windows.extended_ass_worker import run_worker_pipeline
from live_recorder_windows.files import file_identity
from live_recorder_windows.subtitles import _cut_wav, sample_label
from test_extended_ass_stage3 import _install_fake_ready_models, _make_service, _seed_recording

SID, SEG1, SEG2, SEG3 = "a" * 32, "b" * 32, "c" * 32, "d" * 32


def _add_segment(engine, recording: Path, seg_id: str, segment_no: int, *, with_speech: bool = True) -> Path:
    folder = recording / "streamer-s3" / "2026-12-04"
    video = folder / f"{seg_id}.mp4"
    video.write_bytes(b"stub-mp4")
    values = {
        "id": seg_id, "session_id": SID, "state": "valid", "temporary_path": str(video.with_suffix(".part")),
        "path": str(video), "volume_id": str(file_identity(video)[0]), "file_id": str(file_identity(video)[1]),
        "duration_ms": 2000, "started_at": datetime(2026, 12, 4, 1, 5, tzinfo=UTC).isoformat(),
        "sync_method": "first_write_observed", "size_bytes": 8, "raw_retained": False, "segment_no": segment_no,
        "srt_state": "valid", "speech_state": "completed" if with_speech else "none", "ass_state": "completed",
    }
    if with_speech:
        srt = folder / f"{seg_id}_speech.srt"
        srt.write_text("1\n00:00:00,100 --> 00:00:01,000\n別区間の発話\n", encoding="utf-8")
        sid = file_identity(srt)
        values.update(speech_path=str(srt), speech_volume_id=str(sid[0]), speech_file_id=str(sid[1]), speech_cue_count=1,
                      transcript_json=json.dumps(subtitles.parse_srt(srt)), transcript_generation=f"{sid[0]}-{sid[1]}")
    with engine.begin() as conn:
        conn.execute(segments.insert().values(**values))
    return video


def _snapshot(engine, seg_id: str) -> tuple[str, dict]:
    with engine.connect() as conn:
        row = conn.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
    return row.extended_ass_state, json.loads(row.extended_ass_attempt_snapshot_json or "{}")


def test_external_sample_key_base_matches_worker():
    assert subtitles.EXTERNAL_SAMPLE_KEY_BASE == extended_ass_audio.EXTERNAL_SAMPLE_KEY_BASE


def test_all_segments_queues_peers_with_source_samples_and_skips_ineligible(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18321)
    try:
        video1, gen = _seed_recording(engine, recording, session_id=SID, segment_id=SEG1)
        _add_segment(engine, recording, SEG2, 2)
        _add_segment(engine, recording, SEG3, 3, with_speech=False)
        _install_fake_ready_models(service.models)
        service.settings["subtitles"]["speech"]["speech_device"] = "cpu"

        result = service.subtitles.request_extended_ass(SEG1, speech_generation_id=gen, cue_ids=[1, 2], all_segments=True)
        assert [q["segment_no"] for q in result["queued"]] == [1, 2]
        assert [(s["segment_no"], s["reason"]) for s in result["skipped"]] == [(3, "音声字幕がありません")]
        state1, snap1 = _snapshot(engine, SEG1)
        state2, snap2 = _snapshot(engine, SEG2)
        state3, _ = _snapshot(engine, SEG3)
        assert (state1, state2) == ("pending", "pending") and state3 in (None, "none")
        assert snap1["cue_ids"] == [1, 2] and "external_samples" not in snap1
        assert snap2["cue_ids"] == []
        ext = snap2["external_samples"]
        assert [(e["segment_no"], e["cue_id"], e["start_ms"], e["end_ms"]) for e in ext] == [(1, 1, 200, 1200), (1, 2, 1300, 1900)]
        assert [e["key"] for e in ext] == [subtitles.EXTERNAL_SAMPLE_KEY_BASE + 1, subtitles.EXTERNAL_SAMPLE_KEY_BASE + 2]
        assert snap2["samples"] == ext  # ヘッダーと状態表示は元区間の番号付きで出す

        # 待機中の区間がある間は新しい要求を受けない（同じセッションは1件ずつ）
        try:
            service.subtitles.request_extended_ass(SEG1, speech_generation_id=gen, cue_ids=[1], all_segments=True)
            raise AssertionError("expected RuntimeError")
        except RuntimeError:
            pass

        # 区間2：ワーカーへ元区間の動画と範囲を渡し、品質異常のキーを元区間のcueへ戻す
        seen: list[dict] = []

        def worker(_video, req):
            seen.append(req)
            return "ok", {
                "standard_events": [{"cue_id": 1, "start_ms": 100, "end_ms": 1000, "text": "別区間の発話",
                                     "speaker_role": "target_candidate", "speaker_id": "T01"}],
                "recovered_events": [],
                "sample_quality_issues": [{"cue_id": subtitles.EXTERNAL_SAMPLE_KEY_BASE + 2, "reason": "too_short"}],
                "target_suppressed": False,
                "reasr_error": None,
            }, ""

        service.subtitles.extended_ass_worker_fn = worker
        res2 = service.subtitles._run_extended_ass_for_segment(SEG2)
        assert res2["extended_ass_state"] == "completed", res2
        req = seen[0]
        assert req["sample_ids"] == []
        assert [(e["video"], e["start_ms"], e["end_ms"]) for e in req["external_samples"]] == [
            (str(video1), 200, 1200), (str(video1), 1300, 1900),
        ]
        content = (recording / "streamer-s3" / "2026-12-04" / f"{SEG2}.ass").read_text(encoding="utf-8-sig")
        assert "seg1:cue#1(200-1200ms)" in content and "reference_samples_source=segN:cue#M" in content
        issue_line = next(line for line in content.splitlines() if "sample_quality" in line)
        assert "seg1:cue#2" in issue_line
    finally:
        engine.dispose()


def test_peer_fails_when_source_video_is_gone(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18322)
    try:
        video1, gen = _seed_recording(engine, recording, session_id=SID, segment_id=SEG1)
        _add_segment(engine, recording, SEG2, 2)
        _install_fake_ready_models(service.models)
        service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
        service.subtitles.request_extended_ass(SEG1, speech_generation_id=gen, cue_ids=[1], all_segments=True)
        video1.unlink()
        called: list[int] = []
        service.subtitles.extended_ass_worker_fn = lambda *_a: called.append(1) or ("failed", None, "x")
        res = service.subtitles._run_extended_ass_for_segment(SEG2)
        assert res["extended_ass_state"] == "failed" and res["error"] == "サンプル元の区間1の録画を利用できません"
        assert called == []
    finally:
        engine.dispose()


def _write_wav(path: Path, ms: int, rate: int = 16_000) -> None:
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(b"".join(struct.pack("<h", i % 1000) for i in range(rate * ms // 1000)))


def test_cut_wav_keeps_format_and_clamps_range(tmp_path):
    src = tmp_path / "src.wav"
    _write_wav(src, 3000)
    out = tmp_path / "out.wav"
    _cut_wav(src, out, 1000, 2500)
    with wave.open(str(out), "rb") as reader:
        assert (reader.getframerate(), reader.getnchannels(), reader.getnframes()) == (16_000, 1, 24_000)
        first = struct.unpack("<h", reader.readframes(1))[0]
    assert first == 16_000 % 1000
    _cut_wav(src, out, 2500, 9000)  # 末尾を超える範囲は元の長さに丸める
    with wave.open(str(out), "rb") as reader:
        assert reader.getnframes() == 8_000


def test_sample_label_and_header_prefix():
    assert sample_label({"cue_id": 3}) == "cue#3"
    assert sample_label({"cue_id": 3, "segment_no": 2}) == "区間2 cue#3"
    meta = ExtendedAssMeta(
        session_id="s", segment_id="g", segment_no=2, duration_ms=10_000, started_at=None, sync_method=None,
        speech_generation="1-2", speech_from_last_good=False,
        samples=[{"cue_id": 4, "segment_no": 1, "start_ms": 100, "end_ms": 2100}],
        srt_state="valid", sync_offset_ms=0, timeline_shift_enabled=True, timeline_shifts=[], media_write_delta_ms=None,
        received_fallback_count=0, outside_comment_count=0, gap_excluded_comment_count=0, collection_gaps=[],
        result_kind="completed", partial_reasons=[], sample_quality_issues=[], models_used={}, speech_language="ja",
        speech_device="cpu",
    )
    settings = {"speech_font_size": 48, "comment_font_size": 36, "outline_width": 2, "shadow_width": 1, "font_name": "X"}
    content = render_extended_ass(meta=meta, speech_events=[], note_events=[], comment_events=[],
                                  width=1920, height=1080, ass_settings=settings).decode("utf-8-sig")
    assert "seg1:cue#4(100-2100ms)" in content and "reference_samples_source=" in content


T_VEC = l2_normalize(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32))
O_VEC = l2_normalize(np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32))


def test_worker_uses_external_clips_as_reference(tmp_path):
    """自区間のサンプルなしで、別区間の切り出しWAVだけを参照にして対象話者を判定する。"""
    clips = []
    for index in (1, 2, 3):
        clip = tmp_path / f"sample_{index}.wav"
        _write_wav(clip, 3000)
        clips.append({"key": extended_ass_audio.EXTERNAL_SAMPLE_KEY_BASE + index, "wav": str(clip)})
    cues = [{"index": i, "start_ms": (i - 1) * 4000, "end_ms": (i - 1) * 4000 + 3000, "text": f"発話{i}"} for i in range(1, 7)]
    request = {
        "standard_cues": cues, "sample_ids": [], "duration_ms": 24_000, "external_samples": clips,
        "pyannote_model_file": "py.onnx", "wespeaker_model_file": "ws.onnx", "whisper_model_dir": "w",
        "language": "ja", "device": "cpu", "compute_type": "int8",
    }
    py_calls: list[int] = []

    def fake_py(_wav, _mf, dur):
        py_calls.append(dur)
        frames = max(1, dur // 20)
        return np.full(frames, 0.9, dtype=np.float32), np.zeros(frames, dtype=np.float32), 20.0

    def fake_emb(wav, _mf, spans):
        external = Path(wav).name.startswith("sample_")
        out = {}
        for key, start, _end in spans:
            if external:
                out[key] = T_VEC
            elif key >= 1 and start == (key - 1) * 4000:
                out[key] = T_VEC if key in (1, 2) else O_VEC
            else:
                out[key] = T_VEC
        return out

    res = run_worker_pipeline(tmp_path / "x.wav", request, pyannote_fn=fake_py, embed_fn=fake_emb,
                              reasr_fn=lambda *_a, **_k: [])
    std = {e["cue_id"]: e for e in res["standard_events"]}
    assert py_calls.count(3000) == 3  # 切り出しWAVごとに音声区間を推定する
    assert std[1]["speaker_id"] == "T01" and std[2]["speaker_id"] == "T01"
    assert std[1]["speaker_role"] == "target_candidate"  # 自区間のcueはサンプル扱いにしない
    assert std[3]["speaker_id"] != "T01"
    assert all(e["cue_id"] < extended_ass_audio.EXTERNAL_SAMPLE_KEY_BASE for e in res["standard_events"])


def test_external_samples_do_not_reload_models(tmp_path, monkeypatch):
    """別区間サンプルが複数あってもモデルの読込は各1回で、使い回しの有無で結果は変わらない。"""
    loads: list[str] = []

    class FakeSession:
        def __init__(self, path, sess_options=None, providers=None):
            self.path = str(path)
            loads.append(Path(self.path).name)

        def get_inputs(self):
            return [SimpleNamespace(name="input")]

        def run(self, _out, feeds):
            if "py" in self.path:
                logits = np.zeros((1, 50, 7), dtype=np.float32)
                logits[0, :, 1] = 4.0
                return [logits]
            return [np.array([[1.0, float(feeds["input"].shape[1] % 7), 0.0, 0.0]], dtype=np.float32)]

    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(
        InferenceSession=FakeSession, SessionOptions=lambda: SimpleNamespace()))
    wav = tmp_path / "x.wav"
    _write_wav(wav, 12_000)
    clips = []
    for index in range(1, 6):
        clip = tmp_path / f"sample_{index}.wav"
        _write_wav(clip, 2000 + index * 500)
        clips.append({"key": extended_ass_audio.EXTERNAL_SAMPLE_KEY_BASE + index, "wav": str(clip)})
    request = {
        "standard_cues": [{"index": 1, "start_ms": 0, "end_ms": 5000, "text": "発話"}], "sample_ids": [],
        "duration_ms": 12_000, "external_samples": clips,
        "pyannote_model_file": "py.onnx", "wespeaker_model_file": "ws.onnx", "whisper_model_dir": "w",
        "language": "ja", "device": "cpu", "compute_type": "int8",
    }

    shared = run_worker_pipeline(wav, request, reasr_fn=lambda *_a, **_k: [])
    assert sorted(loads) == ["py.onnx", "ws.onnx"]

    loads.clear()
    monkeypatch.setattr(extended_ass_worker, "_shared_sessions", nullcontext)
    assert run_worker_pipeline(wav, request, reasr_fn=lambda *_a, **_k: []) == shared
    assert loads.count("py.onnx") == 6 and loads.count("ws.onnx") == 6
