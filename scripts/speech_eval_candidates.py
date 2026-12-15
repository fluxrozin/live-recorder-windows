"""配信者プロファイル段階1の追加集計。通常は保存済み順位とラベルのみを読む。"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from statistics import median

import numpy as np

from live_recorder_windows import voice_profiles as vp
from live_recorder_windows.extended_ass_audio import CLUSTER_MAX_CUES, wav_duration_ms
from live_recorder_windows.extended_ass_worker import _extract_embeddings, verify_file_sha256
from live_recorder_windows.files import checked_local_path
from live_recorder_windows.maintenance import list_deleted_voice
from live_recorder_windows.profile_worker import CANDIDATE_LIMIT, CANDIDATE_MAX_MS, CANDIDATE_MIN_MS

LABELS = ("self", "other", "mixed", "unclear")
SEED = 20261215


def inputs(data, answers):
    rows = sorted((r for r in data["rows"] if r["candidate"]), key=lambda r: r["rank"])
    by_index = {r["index"]: r for r in rows}
    if (not rows or len(rows) != data["candidates"] or len(by_index) != len(rows)
            or any(r["rank"] != i or not 0 <= r["start_ms"] < r["end_ms"] for i, r in enumerate(rows, 1))):
        raise ValueError("候補の件数・順位・時刻が不正です")
    by_id = {a["id"]: a["who"] for a in answers}
    if len(by_id) != len(answers) or not set(by_id.values()) <= set(LABELS):
        raise ValueError("試聴ラベルの重複または不正な値があります")
    labels = {}
    for item in data["label_items"]:
        idx = item["index"]
        row = by_index.get(idx)
        if (not row or idx in labels or item["id"] not in by_id
                or any(item[k] != row[k] for k in ("start_ms", "end_ms"))
                or item["in_top"] != (row["rank"] <= CANDIDATE_LIMIT)
                or (item["in_top"] and item["in_random"])):
            raise ValueError("試聴対象と順位表が一致しません")
        labels[idx] = by_id.pop(item["id"])
        row["random_sample"] = item["in_random"]
    if by_id or any(r["index"] not in labels for r in rows[:CANDIDATE_LIMIT]):
        raise ValueError("ラベルの過不足があります")
    return rows, labels


def summary(rows, labels):
    def counts(group):
        c = Counter(labels[r["index"]] for r in group)
        known = c.total() - c["unclear"]
        return {**{key: c[key] for key in LABELS}, "rate": round(c["self"] / known, 4) if known else None}

    top = rows[:CANDIDATE_LIMIT]
    own = [r for r in top if labels[r["index"]] == "self"]
    return {
        "candidates": len(rows),
        "top": {k: counts(top[:k]) for k in (5, 10, 20, 30) if k <= len(top)},
        "milestones": {
            k: {"rank": own[k-1]["rank"], "ms": sum(r["end_ms"] - r["start_ms"] for r in own[:k])}
            if len(own) >= k else None for k in (1, 3, 5)
        },
        "rest_sample": counts(r for r in rows if r.get("random_sample")),
    }


def rank(vectors, samples):
    center = vp._centroid(samples)
    return sorted(vectors, key=lambda i: (-float(np.dot(vectors[i], center)), i))


def bounds(order, labels):
    """上位10件のうち未試聴・判定不能をすべて非本人／本人とした場合の件数。"""
    c = Counter(labels.get(i) for i in order[:10])
    return c["self"], c["self"] + c[None] + c["unclear"]


def compare(rows, labels, vectors, samples):
    if len(samples) < vp.MIN_SAMPLES or set(vectors) != {r["index"] for r in rows}:
        raise ValueError("登録数が不足、または抽出候補が一致しません")
    full = [v for _, v in samples]
    center = vp._centroid(full)
    if any(round(float(np.dot(vectors[r["index"]], center)), 4) != r["sim"]["target"] for r in rows):
        raise ValueError("全件で保存済みの類似度を再現できません")
    reference = rank(vectors, full)
    ref_set = set(reference[:CANDIDATE_LIMIT])

    def trials(pool, n):
        rng = random.Random(SEED)
        low, high, common = [], [], []
        for _ in range(1 if n == len(pool) else 100):
            selected = pool if n == len(pool) else rng.sample(pool, len(pool))[:n]
            order = rank(vectors, selected)
            lo, hi = bounds(order, labels)
            low.append(lo)
            high.append(hi)
            common.append(len(ref_set.intersection(order[:CANDIDATE_LIMIT])))

        def spread(values):
            return [min(values), median(values), max(values)]

        return {"trials": len(low), "lower10": spread(low), "upper10": spread(high),
                "common30": spread(common), "confirmed8": sum(x >= 8 for x in low),
                "possible8": sum(x >= 8 for x in high)}

    groups = defaultdict(list)
    for source, vector in samples:
        groups[source].append(vector)
    return {
        "seed": SEED,
        "same_top30": len(ref_set.intersection(r["index"] for r in rows[:CANDIDATE_LIMIT])),
        "rank_changes": sum(i != r["index"] for i, r in zip(reference, rows, strict=True)),
        "all": {n: trials(full, n) for n in sorted({10, 15, 20, len(full)}) if n <= len(full)},
        "single": [{"available": len(pool), **trials(pool, 10)} for pool in groups.values() if len(pool) >= 10],
    }


def read_profile(db, control, segment, expected):
    """録画の結び付け先だけを読む。評価録画の混入や削除・版更新時は比較しない。"""
    with closing(sqlite3.connect(checked_local_path(db).as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        rows = con.execute(
            """SELECT s.id AS target, p.profile_id, p.id, p.source_session_id, p.embedding, p.embedding_sha256
               FROM segments seg JOIN sessions s ON seg.session_id=s.id
               JOIN broadcasts b ON b.id=s.broadcast_id
               JOIN streamers st ON st.platform=b.platform AND st.normalized_id=b.account
               JOIN speaker_profile_samples p ON p.profile_id=st.speaker_profile_id
               WHERE seg.id=? AND st.registered=1 AND st.archived_at IS NULL
               AND p.model_sha256=? AND p.feature_version=? ORDER BY p.rowid""",
            (segment, vp.MODEL_SHA256, vp.FEATURE_VERSION),
        ).fetchall()
    if len(rows) != expected or not vp.MIN_SAMPLES <= expected <= vp.MAX_SAMPLES:
        raise ValueError("有効な登録件数が保存時と一致しません")
    if rows[0]["profile_id"] in list_deleted_voice(control, "profile"):
        raise ValueError("削除済みの配信者です")
    deleted = list_deleted_voice(control, "sample")
    samples = []
    for row in rows:
        if row["source_session_id"] == row["target"]:
            raise ValueError("評価対象の録画が登録に含まれています")
        blob = row["embedding"]
        if row["id"] in deleted or len(blob) != 1024 or hashlib.sha256(blob).hexdigest() != row["embedding_sha256"]:
            raise ValueError("登録サンプルが削除済みまたは不正です")
        samples.append((row["source_session_id"], np.frombuffer(blob, dtype="<f4")))
    return samples


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="rank.json と s2-labels.json の保存先")
    parser.add_argument("--app-root", type=Path, help="件数比較のみ。許可済みの data・control の親")
    parser.add_argument("--segment", help="評価区間のID")
    parser.add_argument("--wav", type=Path, help="許可済みの同一区間の16kHzモノラルWAV（CPU抽出1回）")
    args = parser.parse_args(argv)
    options = (args.app_root, args.segment, args.wav)
    if any(options) and not all(options):
        parser.error("件数比較には --app-root, --segment, --wav のすべてが必要です")
    directory = checked_local_path(args.directory.absolute())
    data = json.loads((directory / "rank.json").read_text(encoding="utf-8"))
    answers = json.loads((directory / "s2-labels.json").read_text(encoding="utf-8"))["labels"]
    rows, labels = inputs(data, answers)
    report = summary(rows, labels)
    if args.wav:
        root = checked_local_path(args.app_root.absolute())
        samples = read_profile(root / "data/live-recorder.sqlite3", root / "control",
                               args.segment, data["profile_samples"]["target"])
        model = checked_local_path(root / "data/models" / vp.WESPEAKER / "voxceleb_resnet34_LM.onnx")
        if not verify_file_sha256(model, vp.MODEL_SHA256):
            raise ValueError("モデルのハッシュが一致しません")
        wav = checked_local_path(args.wav.absolute())
        duration = wav_duration_ms(wav)
        spans = [(r["index"], r["start_ms"], r["end_ms"]) for r in rows]
        if len(spans) > CLUSTER_MAX_CUES or any(
            end > duration or not CANDIDATE_MIN_MS <= end - start <= CANDIDATE_MAX_MS for _, start, end in spans
        ):
            raise ValueError("候補数または発話範囲が不正です")
        report["comparison"] = compare(rows, labels, _extract_embeddings(wav, model, spans), samples)
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
