"""拡張ASSの話者帰属を比べる開発ツール（製品経路外・CPUのみ・再認識なし）。

  prepare  録画（読み取りだけ）から16kHz WAVを作り、発話確率と埋め込みをキャッシュする。
  sources  評価窓の誤帰属と、本人を `UNK` にした時間の出所を分類する。
  sweep    対象話者のしきい値とマージンを掃引する。
  compare  基準と案を同じ作り方で出力し、評価窓で採点する。

cue と参照サンプルは現行出力の控え（`baseline/`）に固定し、帰属は製品の `run_worker_pipeline` を呼ぶ。
局所再認識はしないため、補完発話・分割行は控えの時刻を使い、同じ参照で分類し直す。
出力は本文を含まず、キャッシュはGit除外の評価フォルダだけに置く。
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import speech_eval_kit as kit_tool  # noqa: E402
import speech_eval_score as score  # noqa: E402

from live_recorder_windows import extended_ass_audio as audio  # noqa: E402
from live_recorder_windows import extended_ass_worker as worker  # noqa: E402
from live_recorder_windows.extended_ass_view import parse_extended_ass  # noqa: E402
from live_recorder_windows.media import MediaTools  # noqa: E402
from live_recorder_windows.subtitles import parse_srt  # noqa: E402

KIT = Path("local-artifacts/speech-eval")
CACHE = KIT / "speakers"
METRICS = ("target_misattribution", "target_recall", "unk_abstention", "speaker_misattribution", "speaker_recall")


# --- 入力とキャッシュ -----------------------------------------------------------

def _models() -> tuple[Path, Path]:
    root = kit_tool.default_data_root() / "data" / "models"
    return (root / "pyannote-seg-3" / "onnx" / "model.onnx",
            root / "wespeaker-resnet34-lm" / "voxceleb_resnet34_LM.onnx")


def _media_path(segment_id: str) -> Path:
    db = kit_tool.default_data_root() / "data" / "live-recorder.sqlite3"
    connection = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return Path(connection.execute("select path from segments where id = ?", (segment_id,)).fetchone()[0])
    finally:
        connection.close()


class Recording:
    """1録画の固定入力と、発話確率・埋め込みのキャッシュ。"""

    def __init__(self, name: str, cues: list[dict], sample_ids: list[int], events: list[dict],
                 timeline: tuple, vectors: dict, wav: Path | None = None) -> None:
        self.name, self.cues, self.sample_ids, self.events = name, cues, sample_ids, events
        self.timeline, self.vectors, self.wav = timeline, vectors, wav

    def pyannote(self, _wav, _model, _duration_ms):
        return self.timeline

    def embed(self, wav, model_file, spans):
        missing = [(i, s, e) for i, (_key, s, e) in enumerate(spans) if (s, e) not in self.vectors]
        if missing:
            found = worker._extract_embeddings(wav, model_file, missing)
            for index, start, end in missing:
                self.vectors[(start, end)] = found.get(index)
        return {key: self.vectors[(s, e)] for key, s, e in spans if self.vectors[(s, e)] is not None}


def load_recording(name: str) -> Recording:
    kit = kit_tool.load_kit(KIT)
    text = (KIT / "baseline" / f"{name}_extended.ass").read_text(encoding="utf-8-sig")
    header = next(x for x in text.splitlines() if x.startswith("; reference_samples="))
    sample_ids = [int(x) for x in re.findall(r"cue#(\d+)\(", header)]
    events = [e for e in parse_extended_ass(text)["events"] if e["kind"] == "speech"]
    cues = [dict(c) for c in parse_srt(KIT / "baseline" / f"{name}_speech.srt")]
    cache = CACHE / f"{name}.npz"
    wav = (CACHE / f"{name}.wav").resolve()
    if cache.is_file():
        data = np.load(cache)
        timeline = (data["speech"], data["overlap"], float(data["frame_ms"]))
        vectors = {(int(s), int(e)): v for (s, e), v in zip(data["spans"], data["vectors"])}
    else:
        if not wav.is_file():
            CACHE.mkdir(parents=True, exist_ok=True)
            MediaTools.resolve().extract_wav(_media_path(kit["recordings"][name]["segment_id"]), wav, 900.0, "error")
        timeline = worker._run_pyannote_timeline(wav, _models()[0], worker.wav_duration_ms(wav))
        vectors = {}
    return Recording(name, cues, sample_ids, events, timeline, vectors, wav)


def save_cache(recording: Recording) -> None:
    items = [(key, vec) for key, vec in recording.vectors.items() if vec is not None]
    np.savez_compressed(
        CACHE / f"{recording.name}.npz", speech=recording.timeline[0], overlap=recording.timeline[1],
        frame_ms=recording.timeline[2], spans=np.array([k for k, _ in items]), vectors=np.stack([v for _, v in items]))


# --- 案 ------------------------------------------------------------------------

@contextlib.contextmanager
def _patched(values: dict):
    saved = {key: getattr(audio, key) for key in values}
    for key, value in values.items():
        setattr(audio, key, value)
    try:
        yield
    finally:
        for key, value in saved.items():
            setattr(audio, key, value)


class Variant:
    """製品の帰属処理へ差し込む変更。何も指定しなければ現行と同じ。

    thresholds: 分類のしきい値だけを差し替える（まとまりの作り方は現行のまま）。
    constants: 帰属処理の全体で定数を差し替える。
    centroids: `(現行の関数, 呼び出し引数) -> (参照, 対抗重心)`。
    veto: `(発話) -> bool`。真の `T01` 候補は `UNK` にする。
    as_norm: True のとき AS-Norm 較正分類を使う。コホートは録画内で参照サンプルから遠いcueの埋め込みだけ
        （`audio.build_as_norm_cohort`）。足りなければ通常の判定へ戻し、件数を `captured["as_norm_cohort"]` に残す。
    postprocess: `(events) -> events`。帰属後の時間連続性スムージング等。
    """

    def __init__(self, name: str, *, thresholds: dict | None = None, constants: dict | None = None,
                 centroids=None, veto=None, as_norm: bool = False, postprocess=None) -> None:
        self.name, self.thresholds, self.constants = name, thresholds or {}, constants or {}
        self.centroids, self.veto, self.as_norm, self.postprocess = centroids, veto, as_norm, postprocess

    @contextlib.contextmanager
    def applied(self, captured: dict, cohort_fn=None):
        originals = (audio.classify_embedding, audio.build_speaker_centroids, worker.attribute_standard_cues)
        classify, build, attribute = originals

        def classify_with(*args, **kwargs):
            with _patched(self.thresholds):
                if self.as_norm and cohort_fn is not None:
                    # 埋め込みがそろった最初の判定の時点で、1回だけコホートを作る
                    if "as_norm_cohort" not in captured:
                        cohort = cohort_fn()
                        captured["_cohort"] = cohort
                        captured["as_norm_cohort"] = 0 if cohort is None else int(cohort.shape[0])
                    cohort = captured.get("_cohort")
                    if cohort is not None:
                        return audio.classify_embedding_as_norm(*args, cohort=cohort, **kwargs)
                return classify(*args, **kwargs)

        def build_with(**kwargs):
            if "stats" in inspect.signature(self.centroids).parameters:
                return self.centroids(build, kwargs, stats=captured.setdefault("centroid_stats", {}))
            return self.centroids(build, kwargs)

        def attribute_capture(**kwargs):
            captured.update(attribute(**kwargs))
            return captured

        audio.classify_embedding = captured["classify"] = classify_with
        if self.centroids:
            audio.build_speaker_centroids = build_with
        worker.attribute_standard_cues = attribute_capture
        try:
            with _patched(self.constants):
                yield
        finally:
            audio.classify_embedding, audio.build_speaker_centroids, worker.attribute_standard_cues = originals


def replay(recording: Recording, variant: Variant, models: tuple[Path, Path] | None = None) -> tuple[list[dict], dict]:
    """(発話の一覧, 帰属の内部値)。発話は媒体時刻で、控えの発話と同じ区切り。"""
    models = models or _models()
    duration = round(len(recording.timeline[0]) * recording.timeline[2])
    captured: dict = {}
    with variant.applied(captured, cohort_fn=lambda: as_norm_cohort(recording)):
        result = worker.run_worker_pipeline(recording.wav, {
            "standard_cues": recording.cues, "sample_ids": recording.sample_ids, "duration_ms": duration,
            "pyannote_model_file": str(models[0]), "wespeaker_model_file": str(models[1]),
            "whisper_model_dir": "", "language": "ja", "device": "cpu", "compute_type": "int8",
        }, pyannote_fn=recording.pyannote, embed_fn=recording.embed, reasr_fn=lambda *_a, **_k: [])
        standard = {int(e["cue_id"]): e for e in result["standard_events"]}
        cues = {int(c["index"]): c for c in recording.cues}
        ref, others = captured["ref_target"], captured["other_centroids"]
        events = []
        for base in recording.events:
            op, cue_id = base["op"], base["cue_id"]
            start, end = base["start_ms"], base["end_ms"]
            if op in ("standard", "comp"):
                found = standard[int(cue_id)]
                cue = cues[int(cue_id)]
                span = (int(cue["start_ms"]), int(cue["end_ms"]))
                role, sid = found["speaker_role"], found["speaker_id"]
                ambiguous = bool(found.get("ambiguous_conflict"))
            else:
                span, ambiguous = (start, end), False
                vec = recording.embed(recording.wav, models[1], [(1, *span)]).get(1)
                role, sid = "unknown", None
                if vec is not None:
                    # 分割行は製品の choose_split と同じく、短い発話の緩和を使わない
                    duration_ms = None if op == "split" else end - start
                    role, sid = captured["classify"](vec, ref, others, duration_ms=duration_ms)
                    if captured["suppress_target"] and role == "target_candidate":
                        role, sid = "unknown", None
                    # 製品（planA-e10）と同じく、分割の他の人側と新規補完の他の人は話者不明で出す
                    if op in ("split", "new") and role == "other":
                        role, sid = "unknown", None
            vec = recording.vectors.get(span)
            sim_t, sim_o = (None, None) if vec is None else audio.embedding_scores(vec, ref, others)
            other_id = None if vec is None or ref is None else audio.nearest_other_id(vec, others)
            event = {
                "role": role, "speaker_id": sid, "start_ms": start, "end_ms": end, "op": op, "cue_id": cue_id,
                "overlap": bool(base["overlap"]), "ambiguous": ambiguous, "sim_target": sim_t, "sim_other": sim_o,
                "other_id": other_id, "span": span,
            }
            if variant.veto and role == "target_candidate" and variant.veto(event, recording, captured):
                event["role"], event["speaker_id"] = "unknown", None
            events.append(event)
    if variant.postprocess:
        events = variant.postprocess(events)
    captured.pop("_cohort", None)
    return events, captured


def as_norm_cohort(recording: Recording) -> np.ndarray | None:
    """参照サンプルのcueの埋め込みの平均から遠いcueだけを AS-Norm のコホートにする（採点対象の自身は採点時に外す）。"""
    wanted = set(recording.sample_ids)
    samples = [
        recording.vectors.get((int(c["start_ms"]), int(c["end_ms"])))
        for c in recording.cues if int(c["index"]) in wanted
    ]
    samples = [v for v in samples if v is not None]
    if not samples:
        return None
    reference = audio.l2_normalize(np.mean(samples, axis=0))
    return audio.build_as_norm_cohort(list(recording.vectors.values()), reference)


def samples_only_reference(build, kwargs):
    """自動クラスタを参照へ足さず、利用者のサンプルだけを参照にする。"""
    ref, others = build(**kwargs)
    vectors = [kwargs["embeddings"][i] for i in kwargs["sample_ids"] if i in kwargs["embeddings"]]
    return (audio.l2_normalize(np.mean(vectors, axis=0)) if vectors else ref), others


def drop_outlier_sample(build, kwargs):
    """他のサンプルの平均から最も遠い参照サンプルを1件外す（3件以上のとき）。"""
    vectors = {i: kwargs["embeddings"][i] for i in kwargs["sample_ids"] if i in kwargs["embeddings"]}
    if len(vectors) >= 3:
        def agreement(key):
            rest = np.mean([v for k, v in vectors.items() if k != key], axis=0)
            return audio.cosine_similarity(vectors[key], rest)

        worst = min(vectors, key=agreement)
        kwargs = {**kwargs, "sample_ids": [k for k in vectors if k != worst]}
    return build(**kwargs)


def short_or_overlap(event, _recording, _captured) -> bool:
    return event["overlap"] or event["end_ms"] - event["start_ms"] < audio.SHORT_SPEAKER_MS


def anchor_guided_average(_build, kwargs, stats=None):
    return audio.build_anchor_guided_centroids(
        cues=kwargs["cues"], embeddings=kwargs["embeddings"], sample_ids=kwargs["sample_ids"],
        overlap_ratios=kwargs.get("overlap_ratios"), linkage="average", stats=stats,
    )


def anchor_guided_complete(_build, kwargs, stats=None):
    return audio.build_anchor_guided_centroids(
        cues=kwargs["cues"], embeddings=kwargs["embeddings"], sample_ids=kwargs["sample_ids"],
        overlap_ratios=kwargs.get("overlap_ratios"), linkage="complete", stats=stats,
    )


VARIANTS = {v.name: v for v in (
    Variant("base"),
    Variant("short-overlap-unk", veto=short_or_overlap),
    Variant("samples-only-ref", centroids=samples_only_reference),
    Variant("drop-outlier-sample", centroids=drop_outlier_sample),
    Variant("cluster-0.60", constants={"CLUSTER_SIM_THRESHOLD": 0.60, "CLUSTER_SIM_FALLBACK": 0.55}),
    Variant("cluster-0.65", constants={"CLUSTER_SIM_THRESHOLD": 0.65, "CLUSTER_SIM_FALLBACK": 0.60}),
    # 掃引の代表点（現行のまとまりと、分けたまとまり）
    Variant("target-0.45", thresholds={"TARGET_SIM_THRESHOLD": 0.45, "SOLO_SIM_THRESHOLD": 0.47}),
    Variant("cluster-0.60+target-0.45", constants={"CLUSTER_SIM_THRESHOLD": 0.60, "CLUSTER_SIM_FALLBACK": 0.55},
            thresholds={"TARGET_SIM_THRESHOLD": 0.45, "SOLO_SIM_THRESHOLD": 0.47}),
    Variant("cluster-0.60+target-0.45+margin-0.20",
            constants={"CLUSTER_SIM_THRESHOLD": 0.60, "CLUSTER_SIM_FALLBACK": 0.55},
            thresholds={"TARGET_SIM_THRESHOLD": 0.45, "SOLO_SIM_THRESHOLD": 0.47, "CONTRAST_MARGIN_THRESHOLD": 0.20}),
    # Step 3-2 試作候補（アンカー誘導クラスタリング・AS-Norm・安全側時間連続性スムージング）
    Variant("anchor-avg", centroids=anchor_guided_average),
    Variant("anchor-complete", centroids=anchor_guided_complete),
    Variant("anchor-avg+smooth", centroids=anchor_guided_average, postprocess=audio.smooth_short_unknowns_temporally),
    Variant("anchor-avg+asnorm", centroids=anchor_guided_average, as_norm=True),
    # 現行の重心のまま AS-Norm だけを使う（アンカー誘導の影響と切り分ける）
    Variant("asnorm", as_norm=True),
    Variant("anchor-avg+asnorm+smooth", centroids=anchor_guided_average, as_norm=True,
            postprocess=audio.smooth_short_unknowns_temporally),
)}


def source_reason(event: dict) -> str:
    """1発話の主な理由（上から順に最初に当てはまるもの）。"""
    if event["ambiguous"]:
        return "話者切替(amb)"
    if event["end_ms"] - event["start_ms"] < audio.SHORT_SPEAKER_MS:
        return "1.5秒未満"
    if event["overlap"]:
        return "重なり(ov)"
    sim_t, sim_o = event["sim_target"], event["sim_other"]
    if sim_t is None:
        return "埋め込みなし"
    if sim_o is not None and sim_t >= audio.TARGET_SIM_THRESHOLD and sim_t - sim_o < audio.CONTRAST_MARGIN_THRESHOLD:
        return "対抗との差が不足"
    if sim_t >= 0.65:
        return "類似度0.65以上"
    if sim_t >= audio.TARGET_SIM_THRESHOLD:
        return "類似度0.50-0.65"
    if sim_t >= 0.40:
        return "類似度0.40-0.50"
    return "類似度0.40未満"


def source_table(windows: list[dict], labels: dict, events: dict[str, list[dict]]) -> dict:
    """誤帰属（正解Oを `T01`）と、本人の棄権（正解Tを `UNK`）の重み付き発話時間と件数の内訳。"""
    groups = {"misattributed": ("O", "T01"), "target_unk": ("T", "UNK")}
    result = {}
    for key, (truth, predicted) in groups.items():
        picked = [
            (w, e) for w in windows if labels[w["id"]]["speaker"] == truth
            for e in events[w["recording"]]
            if e["role"] != "target_sample" and kit_tool.speaker_group(e) == predicted
            and kit_tool.inside_window(e, w["start_ms"], w["end_ms"])
        ]
        total = sum(w["weight"] * (e["end_ms"] - e["start_ms"]) for w, e in picked)

        def share(matches, picked=picked, total=total):
            items = [(w, e) for w, e in picked if matches(w, e)]
            time_share = sum(w["weight"] * (e["end_ms"] - e["start_ms"]) for w, e in items) / total if total else 0
            return {"utterances": len(items), "time_share": round(time_share, 3)}

        result[key] = {
            "utterances": len(picked), "windows": len({w["id"] for w, _ in picked}),
            "reason": {r: share(lambda _w, e, r=r: source_reason(e) == r)
                       for r in sorted({source_reason(e) for _w, e in picked})},
            "flags": {
                "short": share(lambda _w, e: e["end_ms"] - e["start_ms"] < audio.SHORT_SPEAKER_MS),
                "overlap": share(lambda _w, e: e["overlap"]),
                "overlap_or_nospeech_window": share(lambda w, _e: "overlap_nospeech" in w["features"]),
            },
        }
    return result


def sweep(recordings: dict[str, Recording], split: str, cluster: str) -> list[dict]:
    """対象話者の類似度しきい値（単独配信は+0.02）とマージンを掃引する。点推定だけ。"""
    names, windows, labels = labelled_windows(split)
    base = VARIANTS[cluster]
    rows = []
    for target in (0.45, 0.50, 0.55, 0.60, 0.65, 0.70):
        for margin in (0.0, 0.10, 0.20, 0.30):
            variant = Variant("sweep", constants=base.constants, thresholds={
                "TARGET_SIM_THRESHOLD": target, "SOLO_SIM_THRESHOLD": round(target + 0.02, 2),
                "CONTRAST_MARGIN_THRESHOLD": margin,
            })
            events = {n: replay(recordings[n], variant)[0] for n in names}
            table = tables_for(windows, labels, events)
            rows.append({"target": target, "margin": margin, "regression_O": regression_speakers(names, events)["O"],
                         **{m: round(v, 4) for m in METRICS[:3] if (v := ratio(windows, table, m)) is not None}})
    return rows


# --- 採点 ----------------------------------------------------------------------

def tables_for(windows: list[dict], labels: dict, events: dict[str, list[dict]]) -> dict:
    method = score.Method()
    method.events = events
    return {w["id"]: score.speaker_values(w, labels[w["id"]], method) for w in windows}


def ratio(windows: list[dict], table: dict, metric: str) -> float | None:
    return score.weighted_ratio([(w["weight"], *table[w["id"]][metric]) for w in windows if metric in table[w["id"]]])


def regression_speakers(split_names: list[str], events: dict[str, list[dict]]) -> dict:
    """試聴済みの引用の帰属（重み付き推定には入れない）。正解の話者ごとに T01/S0x/UNK の件数。"""
    reg_path = KIT / "regression.json"
    counts = {truth: {"T01": 0, "S0x": 0, "UNK": 0} for truth in ("T", "O")}
    if not reg_path.is_file():
        return counts
    rows = json.loads(reg_path.read_text(encoding="utf-8"))
    for row in rows:
        if row["recording"] not in split_names or row["speaker"] not in counts:
            continue
        shared: dict[str, int] = {}
        for event in events[row["recording"]]:
            ms = kit_tool.overlap_ms(event["start_ms"], event["end_ms"], row["start_ms"], row["end_ms"])
            if ms:
                shared[kit_tool.speaker_group(event)] = shared.get(kit_tool.speaker_group(event), 0) + ms
        if shared:
            counts[row["speaker"]][max(shared, key=shared.get)] += 1
    return counts


def labelled_windows(split: str) -> tuple[list[str], list[dict], dict]:
    kit = kit_tool.load_kit(KIT)
    labels = score.load_labels(KIT / "labels.json")
    names = [n for n, r in kit["recordings"].items() if r["split"] == split]
    return names, [w for w in kit["windows"] if w["recording"] in names], labels


def compare(recordings: dict[str, Recording], variants: list[Variant], split: str) -> dict:
    """先頭の案を基準に、各案を同じ窓どうしで比べる。"""
    names, windows, labels = labelled_windows(split)
    outputs = {}
    diagnostics: dict[str, dict] = {}
    for variant in variants:
        events = {}
        for n in names:
            events[n], captured = replay(recordings[n], variant)
            # 変種の内部値（AS-Norm のコホート件数、アンカー誘導の除外・破棄・補助統合の件数）
            info = {key: captured[key] for key in ("as_norm_cohort", "centroid_stats") if key in captured}
            if info:
                diagnostics.setdefault(variant.name, {})[n] = info
        outputs[variant.name] = (events, tables_for(windows, labels, events))
    base_name = variants[0].name
    result = {}
    for variant in variants:
        events, table = outputs[variant.name]
        entry: dict = {"regression": regression_speakers(names, events)}
        if variant.name in diagnostics:
            entry["diagnostics"] = diagnostics[variant.name]
        entry["recording_time_share"] = time_share(events)
        if variant.name != base_name:
            compared = score.compare_ratios(windows, [outputs[base_name][1], table], ["A", "B"],
                                            replicates=2000, seed=1)
            entry["metrics"] = {m: compared[m] for m in METRICS if m in compared}
        else:
            entry["metrics"] = {m: {"B": round(v, 4)} for m in METRICS if (v := ratio(windows, table, m)) is not None}
        result[variant.name] = entry
    return result


def time_share(events: dict[str, list[dict]]) -> dict:
    ms = {"T01": 0, "S0x": 0, "UNK": 0}
    for items in events.values():
        for event in items:
            ms[kit_tool.speaker_group(event)] += event["end_ms"] - event["start_ms"]
    total = sum(ms.values())
    return {key: round(value / total, 4) for key, value in ms.items()} if total else {}


def main(argv: list[str] | None = None) -> int:
    global KIT, CACHE
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("prepare", "sources", "sweep", "compare"))
    parser.add_argument("--kit", type=Path, default=KIT, help="評価キットのフォルダ（新規録画時は別フォルダを指定）")
    parser.add_argument("--split", choices=("dev", "final"), default="dev")
    parser.add_argument("--variants", nargs="+", choices=sorted(VARIANTS), default=list(VARIANTS))
    parser.add_argument("--cluster", choices=("base", "cluster-0.60", "cluster-0.65"), default="base",
                        help="sweep で使うまとまりの作り方")
    args = parser.parse_args(argv)
    KIT = args.kit
    CACHE = KIT / "speakers"
    started = time.perf_counter()
    names, _windows, _labels = labelled_windows(args.split)
    recordings = {name: load_recording(name) for name in names}
    result: dict = {}
    if args.command == "prepare":
        for name, recording in recordings.items():
            events, captured = replay(recording, VARIANTS["base"])
            baseline = {(e["start_ms"], e["end_ms"], e["op"]): e["role"] for e in recording.events}
            result[name] = {
                "events": len(events),
                "same_role_as_baseline": sum(
                    baseline[(e["start_ms"], e["end_ms"], e["op"])] == e["role"] for e in events),
                "clusters": [sid for sid, _ in captured["other_centroids"]],
                "excluded_samples": len(captured["excluded_sample_ids"]),
            }
    elif args.command == "sources":
        events = {n: replay(r, VARIANTS["base"])[0] for n, r in recordings.items()}
        result = source_table(_windows, _labels, events)
    elif args.command == "sweep":
        result["rows"] = sweep(recordings, args.split, args.cluster)
    else:
        chosen = ["base", *[v for v in args.variants if v != "base"]]
        result = compare(recordings, [VARIANTS[v] for v in chosen], args.split)
    for recording in recordings.values():
        save_cache(recording)
    result["seconds"] = round(time.perf_counter() - started, 1)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
