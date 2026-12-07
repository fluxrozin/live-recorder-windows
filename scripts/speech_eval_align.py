"""本文を固定した語時刻の合わせ直し（強制整列）を試す開発用の推論子（製品経路外）。

製品の `speech_worker.main()` はそのまま使い、モデルの語時刻の求め方だけをこのプロセス内で差し替える。
VAD、区間ごとの認識、幻覚フィルタ、`refine_cue_times` は製品と同じになる。

  current     製品と同じ（本文の後に `word_timestamps=True` で認識し直す）。乱数の種だけ固定する。
  fixed-text  本文の認識で得たトークンを固定し、同じ音声の窓へ `add_word_timestamps`
              （内部は `find_alignment` のクロスアテンション＋DTW）を当てて語時刻だけを求める。

使い方は `speech_eval.py run --align ...`。直接呼ぶ場合の引数：
  <current|fixed-text> <dump_json> <wav> <model_dir> <language> <device> <compute_type> <params_json>
dump_json には本文と語時刻を書くため、Git除外の評価フォルダだけに置く。
"""

from __future__ import annotations

import inspect
import json
import os
import sys
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace

MODES = ("current", "fixed-text")
# 温度の切り替え（0より大きい温度は乱数を使う）で、比べる2方式の本文が変わらないようにする。
SEED = 20261208


def seek_clips(clip_timestamps, frames_per_second: float, content_frames: int) -> list[tuple[int, int]]:
    """faster-whisper の `generate_segments` と同じく、区間（秒）を特徴量フレームの組にする。"""
    edges = [] if clip_timestamps in (None, "0") else list(clip_timestamps)
    points = [round(edge * frames_per_second) for edge in edges] or [0]
    if len(points) % 2:
        points.append(content_frames)
    return [(start, min(end, content_frames)) for start, end in zip(points[::2], points[1::2])]


def window_size(seek: int, clips: list[tuple[int, int]], content_frames: int, max_frames: int) -> int:
    """本文を認識した窓のフレーム数（窓の開始 `seek` が属する区間の終わりまで、最長30秒）。"""
    end = next((end for start, end in clips if start <= seek < end), content_frames)
    return min(max_frames, content_frames - seek, end - seek)


def align_segments(
    model, tokenizer, features, segments, clip_timestamps, *, pad, last_end, punctuations: tuple[str, str],
) -> list[list[dict]]:
    """本文の区切りを窓（同じ seek）ごとにまとめ、トークンを固定して語時刻を求める。区切りごとの語を返す。"""
    content_frames = features.shape[-1] - 1
    clips = seek_clips(clip_timestamps, model.frames_per_second, content_frames)
    words: list[list[dict]] = []
    last_speech = 0.0
    for seek, group in groupby(segments, key=lambda segment: segment.seek):
        rows = [{"seek": seek, "start": s.start, "end": s.end, "tokens": s.tokens} for s in group]
        size = window_size(seek, clips, content_frames, model.feature_extractor.nb_max_frames)
        encoded = model.encode(pad(features[:, seek : seek + size]))
        model.add_word_timestamps([rows], tokenizer, encoded, size, *punctuations, last_speech_timestamp=last_speech)
        end = last_end(rows)
        if end is not None:
            last_speech = end
        words.extend(row.get("words", []) for row in rows)
    return words


def make_model_class(base, mode: str, record: dict):
    """`WhisperModel` を、語時刻の求め方だけを差し替えて記録も残すクラスにする。"""

    class EvalModel(base):
        def transcribe(self, audio, **options):
            if not options.get("word_timestamps"):
                segments, info = super().transcribe(audio, **options)
                record["options"] = options

                def passthrough():
                    for segment in segments:
                        record["segments"].append(segment)
                        yield segment

                return passthrough(), info
            if mode == "current":
                segments, info = super().transcribe(audio, **options)
                timed = list(segments)
                record["words"] = [list(segment.words or ()) for segment in timed]
                return iter(timed), info
            from faster_whisper.audio import pad_or_trim
            from faster_whisper.tokenizer import Tokenizer
            from faster_whisper.utils import get_end

            if options.get("vad_filter"):
                raise ValueError("強制整列は、区間を指定した認識か全体の認識だけに対応する")
            tokenizer = Tokenizer(
                self.hf_tokenizer, self.model.is_multilingual, task="transcribe", language=options["language"])
            defaults = inspect.signature(base.transcribe).parameters
            words = align_segments(
                self, tokenizer, self.feature_extractor(audio), record["segments"],
                options.get("clip_timestamps"), pad=pad_or_trim, last_end=get_end,
                punctuations=(defaults["prepend_punctuations"].default, defaults["append_punctuations"].default),
            )
            timed = [SimpleNamespace(words=[SimpleNamespace(**word) for word in group]) for group in words]
            record["words"] = [segment.words for segment in timed]
            return iter(timed), None

    return EvalModel


def _dump(record: dict, mode: str, path: Path) -> None:
    fields = ("seek", "start", "end", "text", "compression_ratio", "avg_logprob", "no_speech_prob")
    path.write_text(json.dumps({
        "mode": mode, "clip_timestamps": record.get("options", {}).get("clip_timestamps"),
        "segments": [{name: getattr(segment, name) for name in fields} for segment in record["segments"]],
        "words": [[[w.word, float(w.start), float(w.end)] for w in group] for group in record["words"]],
    }, ensure_ascii=False), encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 8 or argv[0] not in MODES:
        sys.stderr.write(__doc__ or "")
        return 2
    mode, dump_path, worker_args = argv[0], Path(argv[1]), argv[2:]
    # faster-whisper を読み込む前に、製品の推論子と同じオフライン条件と DLL を整える。
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HOME"] = str(Path(worker_args[1]).parent / ".hf-home")
    for token_var in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "LIVE_RECORDER_HF_TOKEN"):
        os.environ.pop(token_var, None)
    from live_recorder_windows import speech_worker

    if worker_args[3] == "cuda":
        speech_worker._register_cuda_dlls()
    import ctranslate2
    import faster_whisper

    ctranslate2.set_random_seed(SEED)
    record: dict = {"segments": [], "words": []}
    faster_whisper.WhisperModel = make_model_class(faster_whisper.WhisperModel, mode, record)
    sys.argv = ["speech_worker", *worker_args]
    code = speech_worker.main()
    if code == 0:
        _dump(record, mode, dump_path)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
