"""音声認識の隔離子プロセス入口（要求§7.9：起動時import禁止・ローカルモデルのみ・暗黙切替なし）。"""

from __future__ import annotations

import inspect
import json
import math
import os
import sys
import time
import wave
from collections import deque
from dataclasses import replace
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace

_DLL_HANDLES: list = []


def _register_cuda_dlls() -> list[Path]:
    """Windows venv 内の NVIDIA CUDA DLL ディレクトリ（bin 優先）を登録し、ハンドルと PATH を子の寿命中保持する。"""
    registered: list[Path] = []
    if sys.platform != "win32":
        return registered
    for pkg in ("nvidia.cublas", "nvidia.cudnn", "nvidia.cuda_nvrtc"):
        try:
            mod = __import__(pkg, fromlist=["__path__"])
            for base in getattr(mod, "__path__", ()):
                for sub in ("bin", "lib"):
                    cand = Path(base) / sub
                    if cand.is_dir():
                        _DLL_HANDLES.append(os.add_dll_directory(str(cand)))
                        registered.append(cand)
        except Exception:
            pass
    if registered:
        # ctranslate2 は Win32 LoadLibraryA を使うため os.add_dll_directory() だけでは解決できず PATH 先頭追加が必要。
        current_path = os.environ.get("PATH", "")
        existing = {p.lower() for p in current_path.split(os.pathsep) if p}
        additions = [str(p) for p in registered if str(p).lower() not in existing]
        if additions:
            os.environ["PATH"] = os.pathsep.join(additions) + (os.pathsep + current_path if current_path else "")
    return registered


def _normalize_temperature(raw) -> float | tuple[float, ...]:
    """温度設定を単一値またはフォールバック列へ正規化する。"""
    if isinstance(raw, (list, tuple)) and raw:
        values = tuple(float(item) for item in raw)
        return values[0] if len(values) == 1 else values
    return float(raw)


SAMPLING_SEED = 1


def _seed_sampling() -> None:
    """CTranslate2 のサンプリング乱数を固定の種へ戻す（各 transcribe の直前に呼ぶ）。"""
    try:
        import ctranslate2

        ctranslate2.set_random_seed(SAMPLING_SEED)
    except Exception:
        pass


def _transcribe_options(language: str, params: dict, *, clips: list[tuple[float, float]] | None = None) -> dict:
    """本文の認識条件。語時刻はここでは取らない（取ると次の窓の開始位置が変わるため、認識後に本文を固定して当てる）。

    clips（声のある区間）を渡すと、区間ごとに認識する。無音を除いてつないだ音声を認識すると、
    除いた無音をまたぐ区切りが元の時刻へ戻ったときに無音の上へ伸びるため、VADは区間を求めるだけに使う。"""
    options = {
        "language": language,
        "beam_size": int(params.get("beam_size", 5)),
        "temperature": _normalize_temperature(params.get("temperature", 0.0)),
        "condition_on_previous_text": bool(params.get("condition_on_previous_text", False)),
        "vad_filter": bool(params.get("vad_filter", True)),
        "vad_parameters": params.get("vad_parameters") or None,
    }
    if clips is not None:
        options["vad_filter"] = False
        options["vad_parameters"] = None
        options["clip_timestamps"] = [edge for clip in clips for edge in clip]
    return options


def _seek_clips(clip_timestamps: list[float] | None, frames_per_second: float, content_frames: int) -> list[tuple[int, int]]:
    """faster-whisper の `generate_segments` と同じく、区間（秒）を特徴量フレームの組にする。"""
    points = [round(edge * frames_per_second) for edge in clip_timestamps or ()] or [0]
    if len(points) % 2:
        points.append(content_frames)
    return [(start, min(end, content_frames)) for start, end in zip(points[::2], points[1::2])]


def _window_size(seek: int, clips: list[tuple[int, int]], content_frames: int, max_frames: int) -> int:
    """本文を認識した窓のフレーム数（窓の開始 `seek` が属する区間の終わりまで、最長30秒）。"""
    end = next((end for start, end in clips if start <= seek < end), content_frames)
    return min(max_frames, content_frames - seek, end - seek)


# 整列する窓の最小フレーム数。`find_alignment` は特徴量フレーム数の半分（`num_frames // 2`）を
# 時間方向の長さとして使うため、1フレーム以下では0になり、整列が IndexError で落ちる。
# 区間の終わりの1フレーム手前から認識した窓（faster-whisper 1.2.1 の実例：区間 (41816, 47195)、seek 47194）がこれに当たる。
# 2フレームは落ちない最小値で、それ未満の窓は当てずに語を空にする（時間方向が0〜1の窓に語の位置は決められない）。
MIN_ALIGN_FRAMES = 2


def _align_words(model, audio, segments: list, language: str, clip_timestamps: list[float] | None) -> list[list[dict]]:
    """本文の認識で得たトークンを固定し、認識したときと同じ窓へ当てて、区切りごとの語時刻を返す。

    faster-whisper の `add_word_timestamps`（クロスアテンション＋DTW の `find_alignment`）を使う。
    本文は認識し直さない。音声は無音を除かずに渡して認識していること（区切りの窓位置が一致する）。
    整列できない窓（`MIN_ALIGN_FRAMES` 未満、または窓ごとの失敗）はその窓の区切りだけ語を空にし、他の窓は続ける。
    戻り値は `segments` と同じ長さ。"""
    from faster_whisper.audio import pad_or_trim
    from faster_whisper.tokenizer import Tokenizer
    from faster_whisper.utils import get_end

    tokenizer = Tokenizer(model.hf_tokenizer, model.model.is_multilingual, task="transcribe", language=language)
    defaults = inspect.signature(model.transcribe).parameters
    punctuations = (defaults["prepend_punctuations"].default, defaults["append_punctuations"].default)
    features = model.feature_extractor(audio)
    content_frames = features.shape[-1] - 1
    clips = _seek_clips(clip_timestamps, model.frames_per_second, content_frames)
    words: list[list[dict]] = []
    last_speech = 0.0
    # 同じ窓（seek）の区切りは、認識時と同じくまとめて当てる。
    for seek, group in groupby(segments, key=lambda segment: segment.seek):
        rows = [{"seek": seek, "start": s.start, "end": s.end, "tokens": s.tokens} for s in group]
        size = _window_size(seek, clips, content_frames, model.feature_extractor.nb_max_frames)
        if size < MIN_ALIGN_FRAMES:
            words.extend([] for _ in rows)
            continue
        try:
            encoded = model.encode(pad_or_trim(features[:, seek : seek + size]))
            model.add_word_timestamps([rows], tokenizer, encoded, size, *punctuations, last_speech_timestamp=last_speech)
        except Exception as exc:
            sys.stderr.write(f"word alignment skipped for window seek={seek} size={size}: {exc}\n")
            words.extend([] for _ in rows)
            continue
        end = get_end(rows)
        if end is not None:
            last_speech = end
        words.extend(row.get("words", []) for row in rows)
    return words


# 区切りを変えた認識し直しの上限（区間1件あたり）。範囲の件数、認識し直す音声の合計秒数、経過秒数。
# 値は新しい録画で再確認するまでの暫定値。
RETRY_MAX_REGIONS = 80
RETRY_MAX_AUDIO_SECONDS = 600.0
RETRY_MAX_SECONDS = 180.0

# 認識し直す条件（試す順）。同じ設定の繰り返しは同じ反復を再現するため、反復の抑制を加える。
# 何も採れなければ窓の先頭へ無音を足して区切り位置をずらす（無音を足すと拾えない発話があるので先には足さない）。
# 温度を上げる最後の条件は、反復・崩壊で除外した範囲だけで使う。暫定値。
# (先頭へ足す無音の秒数, 設定に上書きする認識条件)
RETRY_ATTEMPTS: tuple[tuple[float, dict], ...] = (
    (0.0, {"repetition_penalty": 1.1}),
    (0.5, {"repetition_penalty": 1.1}),
    (0.0, {"repetition_penalty": 1.1, "temperature": (0.4, 0.6, 0.8)}),
)


def _segment_cue(seg, bounds: tuple[float, float], index: int):
    """認識した区切りを SpeechCue にする。"""
    from live_recorder_windows.speech_quality import SpeechCue

    raw_logprob = getattr(seg, "avg_logprob", None)
    logprob = float(raw_logprob) if raw_logprob is not None else None
    raw_compression = float(getattr(seg, "compression_ratio", 0.0) or 0.0)
    raw_no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
    return SpeechCue(
        start=bounds[0],
        end=bounds[1],
        text=(seg.text or "").strip(),
        compression_ratio=raw_compression if math.isfinite(raw_compression) else float("inf"),
        avg_logprob=logprob if logprob is not None and math.isfinite(logprob) else None,
        no_speech_prob=raw_no_speech if math.isfinite(raw_no_speech) else 1.0,
        segment=index,
        window=int(getattr(seg, "seek", -1)),
    )


def _shifted_words(group: list[dict], offset: float, clips: list[tuple[float, float]] | None) -> tuple:
    """整列で得た語を録画の時刻へ直し、声の区間へ収める。"""
    from live_recorder_windows.speech_quality import SpeechWord, clamp_to_clip, collect_speech_words

    collected = []
    for word in collect_speech_words(SimpleNamespace(**item) for item in group):
        bounds = clamp_to_clip(word.start + offset, word.end + offset, clips)
        if bounds is not None:
            collected.append(SpeechWord(word.raw, *bounds))
    return tuple(collected)


def _retry_regions(
    model, audio, language: str, params: dict, clips, raw: list, kept: list, aligned: list[tuple], align: bool,
) -> tuple[list, dict]:
    """認識が崩れた・弱い・抜けた範囲だけ、条件を変えて認識し直し、良くなった場合に置き換える。

    採否は片ごと（`accept_retry`）。反復の手前だけを残すには語時刻が要るため、判定の前に整列する。
    置き換えた本文も、本文を固定した整列の語時刻を持つ。`aligned` は区切り番号ごとの語で、追記・消去する。
    """
    from live_recorder_windows.speech_quality import accept_retry, protect_retry, retry_regions

    began = time.perf_counter()
    regions = retry_regions(raw, kept, clips)
    stats = {
        "regions": len(regions), "attempted": 0, "attempts": 0, "replaced": 0, "added": 0,
        "salvaged": 0, "rejected": 0, "audio_ms": 0, "by_kind": {},
    }
    base_options = _transcribe_options(language, {**params, "vad_filter": False})
    pending = deque((region, 0) for region in regions)
    while pending:
        region, resume = pending.popleft()
        if time.perf_counter() - began > RETRY_MAX_SECONDS:
            break
        if not resume and stats["attempted"] >= RETRY_MAX_REGIONS:
            continue  # すでに数えた範囲の続きは残り予算で試せる。
        seconds = region.end - region.start
        clip_audio = audio[int(region.start * 16000):int(region.end * 16000)]
        attempts = RETRY_ATTEMPTS if region.kind == "dropped" else RETRY_ATTEMPTS[:2]
        started = resume > 0
        for attempt_index in range(resume, len(attempts)):
            lead, overrides = attempts[attempt_index]
            if stats["audio_ms"] / 1000 + seconds > RETRY_MAX_AUDIO_SECONDS:
                break  # 残りに収まる短い範囲は、後の順番で認識する
            if started and time.perf_counter() - began > RETRY_MAX_SECONDS:
                break
            if not started:
                started = True
                stats["attempted"] += 1
            stats["attempts"] += 1
            stats["audio_ms"] += round(seconds * 1000)
            if clip_audio.size < 1600:
                break
            window = _with_lead(clip_audio, lead)
            _seed_sampling()
            segments = list(model.transcribe(window, **{**base_options, **overrides})[0])
            groups = _align_words(model, window, segments, language, None) if align and segments else []
            candidates = []
            for position, seg in enumerate(segments):
                if not (seg.text or "").strip():
                    continue
                bounds = (
                    region.start + max(0.0, float(seg.start) - lead),
                    min(region.end, region.start + float(seg.end) - lead),
                )
                if bounds[1] > bounds[0]:
                    group = groups[position] if position < len(groups) else []
                    words = _shifted_words(group, region.start - lead, [(region.start, region.end)])
                    candidates.append(replace(_segment_cue(seg, bounds, position), words=words))
            replaced = [cue for cue in kept if cue.segment in region.segments]
            accepted, removed = accept_retry(region, replaced, candidates)
            passed_quality = bool(accepted)
            if accepted:
                accepted, removed = protect_retry(region, kept, accepted, removed)
            texts = {cue.segment: cue.text for cue in candidates}
            stats["rejected"] += len(candidates) - len(accepted)
            if not accepted:
                # 境界保護で全片を外した場合だけ、残りの試行を他の範囲の後へ回す。
                if passed_quality and not resume and attempt_index + 1 < len(attempts):
                    pending.append((region, attempt_index + 1))
                    break
                continue
            stats["salvaged"] += sum(cue.text != texts[cue.segment] for cue in accepted)
            preserved = {cue.segment for cue in replaced} - {cue.segment for cue in removed}
            dropped_ids = set(region.segments) - preserved
            for index in dropped_ids:
                aligned[index] = ()
            kept = [cue for cue in kept if cue.segment not in dropped_ids]
            for cue in accepted:
                kept.append(replace(cue, segment=len(aligned)))
                aligned.append(cue.words)
            stats["replaced" if removed else "added"] += 1
            stats["by_kind"][region.kind] = stats["by_kind"].get(region.kind, 0) + 1
            break
    return sorted(kept, key=lambda cue: (cue.start, cue.end)), stats


def _with_lead(clip_audio, lead: float):
    """窓の先頭へ無音を足す（区切り位置をずらして、同じ認識の繰り返しを避ける）。"""
    if lead <= 0:
        return clip_audio
    import numpy as np

    return np.concatenate([np.zeros(int(lead * 16000), dtype=clip_audio.dtype), clip_audio])


def _speech_clips(audio, params: dict) -> list[tuple[float, float]] | None:
    """基本VADで声のある区間（秒）を求める。VADを使わない設定、またはVADを読めない・実行に失敗したときは None。
    None のとき呼び出し側は vad_filter=False で全体を認識する（内部VADも同じ原因で失敗しうるため使わない）。"""
    if not bool(params.get("vad_filter", True)):
        return None
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        chunks = get_speech_timestamps(audio, VadOptions(**(params.get("vad_parameters") or {})))
    except Exception as exc:
        sys.stderr.write(f"speech clips unavailable: {exc}\n")
        return None
    return [(chunk["start"] / 16000, chunk["end"] / 16000) for chunk in chunks]


def _align_chunks(audio, params: dict) -> list[list[float]] | None:
    """時刻合わせ用の区間（秒、最長30秒）。基本VADの設定へ、区間の最長だけを足して求める。失敗したときは None。"""
    from live_recorder_windows.speech_realign import MAX_CHUNK_SECONDS

    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        options = VadOptions(**{**(params.get("vad_parameters") or {}), "max_speech_duration_s": MAX_CHUNK_SECONDS})
        return [[chunk["start"] / 16000, chunk["end"] / 16000] for chunk in get_speech_timestamps(audio, options)]
    except Exception as exc:
        sys.stderr.write(f"align chunks unavailable: {exc}\n")
        return None


def _load_wav_float32(path: str | Path):
    """16kHz モノラル WAV を numpy float32 配列へ読込（faster-whisper 1.2.1 + PyAV 19 非互換を回避）。"""
    import numpy as np

    with wave.open(str(path), "rb") as w:
        raw = w.readframes(w.getnframes())
    if not raw:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def main() -> int:
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) != 7:
        sys.stderr.write("usage: speech_worker <wav> <model_dir> <language> <device> <compute_type> <params_json>\n")
        return 2
    wav_path, model_dir, language, device, compute_type, params_json = sys.argv[1:]
    params = json.loads(params_json)
    # 処理内訳（ミリ秒）。区間ごとに推論子を起動する費用と推論本体を分けて測る（U09・ウォームワーカー判断の根拠）。
    timings: dict[str, int] = {}
    mark = time.perf_counter()

    def lap(name: str) -> None:
        nonlocal mark
        now = time.perf_counter()
        timings[name] = round((now - mark) * 1000)
        mark = now
    # ライブラリ既定キャッシュやトークンを継承せず完全オフライン読込を強制する（要求§7.9）
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HOME"] = str(Path(model_dir).parent / ".hf-home")
    for token_var in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "LIVE_RECORDER_HF_TOKEN"):
        os.environ.pop(token_var, None)
    lap("worker_setup")
    if device == "cuda":
        _register_cuda_dlls()
        lap("cuda_setup")
    try:
        from faster_whisper import WhisperModel
    except Exception as exc:
        sys.stderr.write(f"BLOCKED: faster-whisper unavailable: {exc}\n")
        return 3
    lap("import")
    try:
        model = WhisperModel(model_dir, device=device, compute_type=compute_type, local_files_only=True)
    except Exception as exc:
        sys.stderr.write(f"BLOCKED: model load failed ({device}/{compute_type}): {exc}\n")
        return 3
    lap("model_load")
    try:
        audio = _load_wav_float32(wav_path)
        lap("audio_read")
        if audio.size == 0:
            sys.stdout.buffer.write(json.dumps(
                {
                    "cues": [], "raw_cue_count": 0, "text_count": 0,
                    "filtered_count": 0, "filter_counts": {},
                    "audio": "empty", "word_timestamps": "ok", "timings_ms": timings,
                },
                ensure_ascii=False,
            ).encode("utf-8"))
            sys.stdout.buffer.flush()
            return 0
        from live_recorder_windows.speech_quality import SpeechCue, clamp_to_clip, keep_stable, refine_cue_times

        clips = _speech_clips(audio, params)
        if clips is None and bool(params.get("vad_filter", True)):
            params = {**params, "vad_filter": False}  # 基本VADが使えない。全体を認識する（内部VADも使わない）
        lap("vad")
        raw: list[SpeechCue] = []
        text_count = 0
        # 本文はあるが、属する区間へ収めると空になった（区間の後の無音にだけ出た）セグメント。診断用。
        clip_dropped = 0
        # 温度フォールバック時のサンプリングを再現可能にするため乱数シードを固定する。
        _seed_sampling()
        # 声のある区間が無ければ認識しない（全体を渡すと無音から幻覚が出やすい）。
        options = _transcribe_options(language, params, clips=clips)
        segments_iter = model.transcribe(audio, **options)[0] if clips != [] else ()
        # 認識した区切りすべて（語時刻は窓ごとの全トークンへ当てる）。
        recognized: list = []
        for seg in segments_iter:
            recognized.append(seg)
            text = (seg.text or "").strip()
            if not text:
                continue
            text_count += 1
            try:
                bounds = clamp_to_clip(float(seg.start), float(seg.end), clips)
            except (TypeError, ValueError):
                continue
            if bounds is None:
                clip_dropped += 1
                continue
            raw.append(_segment_cue(seg, bounds, len(recognized) - 1))
        lap("transcribe")
        kept, filter_counts = keep_stable(raw)
        filtered_count = sum(filter_counts.values())
        words: tuple = ()
        word_timestamps = "ok"
        aligned: list[tuple] = [()] * len(recognized)
        if kept:
            try:
                groups = _align_words(model, audio, recognized, language, options.get("clip_timestamps"))
                aligned = [_shifted_words(group, 0.0, clips) for group in groups]
                if not any(aligned):
                    word_timestamps = "unavailable"
            except Exception as exc:
                word_timestamps = "skipped"
                sys.stderr.write(f"word timestamps skipped: {exc}\n")
        lap("word_timestamps")
        retry: dict = {}
        if clips != []:
            before = list(aligned)
            try:
                kept, retry = _retry_regions(
                    model, audio, language, params, clips, raw, kept, aligned, word_timestamps != "skipped",
                )
            except Exception as exc:
                aligned = before
                retry = {"error": str(exc)[:200]}
                sys.stderr.write(f"speech retry skipped: {exc}\n")
        lap("retry")
        words = tuple(word for group in aligned for word in group)
        if words:
            kept = [replace(cue, words=aligned[cue.segment]) for cue in kept]
        cues = refine_cue_times(kept, words, clips)
        lap("refine")
        payload = {
            "cues": cues, "raw_cue_count": len(raw), "text_count": text_count,
            "filtered_count": filtered_count, "filter_counts": filter_counts,
            "audio": "ok", "word_timestamps": word_timestamps, "timings_ms": timings,
            "audio_ms": round(audio.size / 16),
            # 区間ごとに認識したか（"clips"）、全体を認識したか（"whole"）と区間の数、区間の外へ出て捨てた本文の数。
            # 親（subtitles.py）が診断ログへ出す。
            "recognition": "whole" if clips is None else "clips", "clip_count": None if clips is None else len(clips),
            "clip_dropped": clip_dropped,
            "retry": retry,
        }
        if params.get("align_chunks"):
            payload["align_chunks"] = _align_chunks(audio, params)
        sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        sys.stdout.buffer.flush()
        return 0
    except Exception as exc:
        sys.stderr.write(f"FAILED: transcription error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
