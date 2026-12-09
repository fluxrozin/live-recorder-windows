"""本文固定の語時刻合わせ（強制整列）の区切りと語を書き出す開発用の推論子（製品経路外）。

製品の `speech_worker.main()` をそのまま使い、製品の整列（`speech_worker._align_words`）へ渡した区切りと
返った語時刻（区間へ収める前）を記録する。以前の `current`（`word_timestamps=True` で認識し直す方式）は、
製品が強制整列へ置き換わったため実行できない。過去の比較結果は `docs/extended-ass-design.md` にある。

使い方は `speech_eval.py run --align fixed-text`。直接呼ぶ場合の引数：
  fixed-text <dump_json> <wav> <model_dir> <language> <device> <compute_type> <params_json>
dump_json には本文と語時刻を書くため、Git除外の評価フォルダだけに置く。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

MODES = ("fixed-text",)


def _dump(record: dict, mode: str, path: Path) -> None:
    fields = ("seek", "start", "end", "text", "compression_ratio", "avg_logprob", "no_speech_prob")
    path.write_text(json.dumps({
        "mode": mode, "clip_timestamps": record["clip_timestamps"],
        "segments": [{name: getattr(segment, name) for name in fields} for segment in record["segments"]],
        "words": [[[w["word"], float(w["start"]), float(w["end"])] for w in group] for group in record["words"]],
    }, ensure_ascii=False), encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 8 or argv[0] not in MODES:
        sys.stderr.write(__doc__ or "")
        return 2
    mode, dump_path, worker_args = argv[0], Path(argv[1]), argv[2:]
    from live_recorder_windows import speech_worker

    record: dict = {"clip_timestamps": None, "segments": [], "words": []}
    align = speech_worker._align_words

    def recording(model, audio, segments, language, clip_timestamps):
        words = align(model, audio, segments, language, clip_timestamps)
        # 認識し直した範囲の整列は記録せず、本文全体の整列（最初の呼び出し）だけを残す。
        if not record["segments"]:
            record.update(clip_timestamps=clip_timestamps, segments=segments, words=words)
        return words

    speech_worker._align_words = recording
    sys.argv = ["speech_worker", *worker_args]
    try:
        code = speech_worker.main()
    finally:
        speech_worker._align_words = align
    if code == 0:
        _dump(record, mode, dump_path)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
