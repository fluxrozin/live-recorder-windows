"""本文固定の語時刻合わせ（強制整列）の区切りと語を書き出す開発用の推論子（製品経路外）。

製品の `speech_worker.main()` をそのまま使い、製品の整列（`speech_worker._align_words`）へ渡した区切りと
返った語時刻（区間へ収める前）を記録する。区切りを変えて認識し直した範囲（G6）の整列も、録画の時刻へ直して
後ろへ足す（置き換えられた元の区切りも残るが、cue との対応は本文と開始時刻で取るため影響しない）。以前の `current`（`word_timestamps=True` で認識し直す方式）は、
製品が強制整列へ置き換わったため実行できない。過去の比較結果は `docs/extended-ass-design.md` にある。

使い方は `speech_eval.py run --align fixed-text`。直接呼ぶ場合の引数：
  fixed-text <dump_json> <wav> <model_dir> <language> <device> <compute_type> <params_json>
dump_json には本文と語時刻を書くため、Git除外の評価フォルダだけに置く。
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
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
    calls: list[dict] = []
    align, shifted = speech_worker._align_words, speech_worker._shifted_words

    def recording(model, audio, segments, language, clip_timestamps):
        words = align(model, audio, segments, language, clip_timestamps)
        # 1回目は本文全体の整列。2回目以降は区切りを変えて認識し直した範囲（G6）の整列で、
        # 時刻は範囲の先頭からの秒なので、直後の `_shifted_words` に渡る範囲の開始で録画の時刻へ直す。
        calls.append({"clip_timestamps": clip_timestamps, "segments": segments, "words": words,
                      "offset": 0.0 if not calls else None})
        return words

    def shifting(group, offset, clips):
        if calls and calls[-1]["offset"] is None:
            calls[-1]["offset"] = float(offset)
        return shifted(group, offset, clips)

    speech_worker._align_words, speech_worker._shifted_words = recording, shifting
    sys.argv = ["speech_worker", *worker_args]
    try:
        code = speech_worker.main()
    finally:
        speech_worker._align_words, speech_worker._shifted_words = align, shifted
    if code == 0:
        if calls:
            record["clip_timestamps"] = calls[0]["clip_timestamps"]
        for call in calls:
            offset = call["offset"] or 0.0
            for segment in call["segments"]:
                record["segments"].append(
                    replace(segment, start=segment.start + offset, end=segment.end + offset) if offset else segment)
            for group in call["words"]:
                record["words"].append([{**w, "start": w["start"] + offset, "end": w["end"] + offset} for w in group])
            # 語の無い区切り（整列の結果が区切りより短い）も、区切りと語の対応を保つ。
            missing = len(call["segments"]) - len(call["words"])
            record["words"] += [[] for _ in range(max(0, missing))]
        _dump(record, mode, dump_path)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
