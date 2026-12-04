"""音声認識の隔離子プロセス入口（要求§7.9：起動時import禁止・ローカルモデルのみ・暗黙切替なし）。"""

from __future__ import annotations

import json
import os
import sys
import time
import wave
from pathlib import Path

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


def _transcribe_options(language: str, params: dict, *, word_timestamps: bool = False) -> dict:
    """本文用と語時刻用で同じ認識条件を使う。語時刻は探索位置を進めるため別推論にする。"""
    options = {
        "language": language,
        "beam_size": int(params.get("beam_size", 5)),
        "temperature": _normalize_temperature(params.get("temperature", 0.0)),
        "condition_on_previous_text": bool(params.get("condition_on_previous_text", False)),
        "vad_filter": bool(params.get("vad_filter", True)),
        "vad_parameters": params.get("vad_parameters") or None,
    }
    if word_timestamps:
        options["word_timestamps"] = True
    return options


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
        from live_recorder_windows.speech_quality import SpeechCue, collect_speech_words, keep_stable, refine_cue_times

        options = _transcribe_options(language, params)
        segments_iter, _info = model.transcribe(audio, **options)
        raw: list[SpeechCue] = []
        text_count = 0
        for seg in segments_iter:
            text = (seg.text or "").strip()
            if not text:
                continue
            text_count += 1
            try:
                start = float(seg.start)
                end = float(seg.end)
            except (TypeError, ValueError):
                continue
            raw.append(SpeechCue(
                start=start,
                end=end,
                text=text,
                compression_ratio=float(getattr(seg, "compression_ratio", 0.0) or 0.0),
                avg_logprob=float(getattr(seg, "avg_logprob", 0.0) or 0.0),
                no_speech_prob=float(getattr(seg, "no_speech_prob", 0.0) or 0.0),
            ))
        lap("transcribe")
        kept, filter_counts = keep_stable(raw)
        filtered_count = sum(filter_counts.values())
        words: tuple = ()
        word_timestamps = "ok"
        if kept:
            try:
                timed_iter, _timed_info = model.transcribe(
                    audio, **_transcribe_options(language, params, word_timestamps=True),
                )
                collected = []
                for seg in timed_iter:
                    collected.extend(collect_speech_words(getattr(seg, "words", None)))
                words = tuple(collected)
                if not words:
                    word_timestamps = "unavailable"
            except Exception as exc:
                word_timestamps = "skipped"
                sys.stderr.write(f"word timestamps skipped: {exc}\n")
        lap("word_timestamps")
        cues = refine_cue_times(kept, words)
        lap("refine")
        payload = {
            "cues": cues, "raw_cue_count": len(raw), "text_count": text_count,
            "filtered_count": filtered_count, "filter_counts": filter_counts,
            "audio": "ok", "word_timestamps": word_timestamps, "timings_ms": timings,
            "audio_ms": round(audio.size / 16),
        }
        sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        sys.stdout.buffer.flush()
        return 0
    except Exception as exc:
        sys.stderr.write(f"FAILED: transcription error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
