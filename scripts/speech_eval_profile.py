"""配信者プロファイル段階0：録画をまたぐ本人／別人の分離とアンカー選択を測る開発ツール（製品経路外・CPUのみ）。

  prepare  録画D・Eの全編WAV・発話確率・全cue（＋前後半）埋め込みをキャッシュする。A〜Cは既存キャッシュを使う。
  measure  下記の固定手順で測り、本文を含まないJSONを出す。

手順（2026-12-10、測定前に固定）
- 入力：各録画の評価キット控え（`baseline/{name}_speech.srt` の cue と、`{name}_extended.ass` ヘッダーの
  利用者が選んだ参照サンプル）。埋め込みは製品の WeSpeaker 抽出（`_extract_embeddings`）。
- プロファイル：録画Xの利用者サンプルを、製品の `attribute_standard_cues` の品質検査に通して残ったものの埋め込み。
  重心はその平均（L2正規化）。登録は人が選んだサンプルだけ、という製品案と同じ。
- まとまり：録画Yのクリーンcue（1.5〜20秒・重なり<0.50）を製品と同じ定数・関数でクラスタリングし、所属も残す。
- 正解のまとまり（oracle）：録画Y自身の利用者サンプル（品質検査後）の重心に最も近いまとまり。
  ラベル窓（T=本人のみ／O=他者のみ）に重なる cue の所属件数も併記して整合を確かめる。
- 組：同じ配信者は C↔D（陽性2組）。A・B・(C/D)・E は互いに別の配信者（陰性）。自己組 X→X は録画内の上限の参考。
- 各組で：各まとまりとプロファイル重心の類似度、最良と次点の差、サンプル支持数（最も近いまとまりがそこになる
  プロファイルサンプル数）。陽性では最良＝oracle かを判定。陰性では最良類似度が「受入れてしまう値」になる。
- cue単位：プロファイル重心と Y の各クリーンcue の類似度分布（陽性は oracle 所属 vs 非所属、陰性は全cue）。
- 帰属への影響（陽性のみ）：最良まとまりから自動で選んだ参照5件（1.5〜10秒・重なり<0.35・まとまり重心と
  プロファイルに近い順・60秒以上離す）で製品の帰属を実行し、利用者サンプルでの帰属と比べる。局所再ASRなし。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import speech_eval_kit as kit_tool  # noqa: E402
import speech_eval_speakers as spk  # noqa: E402

from live_recorder_windows import extended_ass_audio as audio  # noqa: E402

KIT_ABC = Path("local-artifacts/speech-eval")
KIT_DE = Path("local-artifacts/speech-eval-de")
OUT = Path("local-artifacts/profile-eval")
# 名前: (表示, キット, 配信者の同一性キー)
RECORDINGS = {
    "long": ("A", KIT_ABC, "pA"),
    "solo": ("B", KIT_ABC, "pB"),
    "third": ("C", KIT_ABC, "pCD"),
    "d": ("D", KIT_DE, "pCD"),
    "e": ("E", KIT_DE, "pE"),
}
AUTO_SAMPLES = 5
AUTO_MIN_MS, AUTO_MAX_MS, AUTO_MAX_OVERLAP, AUTO_SPACING_MS = 1_500, 10_000, 0.35, 60_000


def _use_kit(kit: Path) -> None:
    spk.KIT = kit
    spk.CACHE = kit / "speakers"


class Rec:
    def __init__(self, name: str) -> None:
        self.name = name
        self.label, kit, self.person = RECORDINGS[name]
        _use_kit(kit)
        self.raw = spk.load_recording(name)
        self.cues = self.raw.cues
        speech, overlap, frame_ms = self.raw.timeline
        n = len(overlap)
        self.overlap: dict[int, float] = {}
        self.speech_ms: dict[int, int] = {}
        for c in self.cues:
            cid, s, e = int(c["index"]), int(c["start_ms"]), int(c["end_ms"])
            sf = max(0, min(n - 1, int(s / frame_ms)))
            ef = max(sf + 1, min(n, int(e / frame_ms) + 1))
            self.overlap[cid] = float(np.mean(overlap[sf:ef] >= 0.5)) if n else 0.0
            self.speech_ms[cid] = audio.effective_speech_ms(s, e, speech, frame_ms)
        self.kit = kit

    def ensure_embeddings(self, model: Path) -> None:
        speech, _overlap, frame_ms = self.raw.timeline
        spans = [(int(c["index"]), int(c["start_ms"]), int(c["end_ms"])) for c in self.cues]
        key = -1
        for c in self.cues:
            halves = audio.speech_balanced_halves(int(c["start_ms"]), int(c["end_ms"]), speech, frame_ms)
            if halves is not None:
                (s1, e1), (s2, e2) = halves
                spans += [(key, s1, e1), (key - 1, s2, e2)]
                key -= 2
        _use_kit(self.kit)
        before = len(self.raw.vectors)
        self.raw.embed(self.raw.wav, model, spans)
        if len(self.raw.vectors) != before:
            spk.save_cache(self.raw)

    def embeddings(self) -> dict[int, np.ndarray]:
        out = {}
        for c in self.cues:
            vec = self.raw.vectors.get((int(c["start_ms"]), int(c["end_ms"])))
            if vec is not None:
                out[int(c["index"])] = vec
        return out

    def subwindows(self) -> dict[int, tuple[np.ndarray, np.ndarray]]:
        speech, _overlap, frame_ms = self.raw.timeline
        out = {}
        for c in self.cues:
            halves = audio.speech_balanced_halves(int(c["start_ms"]), int(c["end_ms"]), speech, frame_ms)
            if halves is None:
                continue
            first, second = (self.raw.vectors.get(h) for h in halves)
            if first is not None and second is not None:
                out[int(c["index"])] = (first, second)
        return out

    def attribute(self, sample_ids: list[int]) -> dict:
        return audio.attribute_standard_cues(
            cues=self.cues, sample_ids=list(sample_ids), embeddings=self.embeddings(),
            overlap_ratios=self.overlap, subwindow_embeddings=self.subwindows(), speech_ms=self.speech_ms,
        )

    def clusters(self) -> list[dict]:
        """製品の `_cluster_clean_embeddings` と同じ選別・定数で、所属つきのまとまりを返す。"""
        emb = self.embeddings()
        clean = [
            int(c["index"]) for c in self.cues
            if int(c["index"]) in emb
            and audio.CLUSTER_MIN_CUE_MS <= int(c["end_ms"]) - int(c["start_ms"]) <= audio.CLUSTER_MAX_CUE_MS
            and self.overlap.get(int(c["index"]), 0.0) < 0.50
        ]
        if len(clean) < 3:
            return []
        if len(clean) > audio.CLUSTER_MAX_CUES:
            picks = np.unique(np.linspace(0, len(clean) - 1, audio.CLUSTER_MAX_CUES).round().astype(int))
            clean = [clean[int(i)] for i in picks]
        min_size = max(3, min(15, int(len(clean) * 0.08)))
        mat = np.stack([emb[cid] for cid in clean])
        groups = [g for g in audio.agglomerative_cosine_clusters(mat, audio.CLUSTER_SIM_THRESHOLD) if len(g) >= min_size]
        if not groups:
            groups = [g for g in audio.agglomerative_cosine_clusters(mat, audio.CLUSTER_SIM_FALLBACK)
                      if len(g) >= min_size]
        return [{"members": [clean[i] for i in g], "centroid": audio.l2_normalize(np.mean(mat[g], axis=0))}
                for g in groups]

    def clean_ids(self) -> list[int]:
        emb = self.embeddings()
        return [int(c["index"]) for c in self.cues if int(c["index"]) in emb
                and audio.CLUSTER_MIN_CUE_MS <= int(c["end_ms"]) - int(c["start_ms"]) <= audio.CLUSTER_MAX_CUE_MS
                and self.overlap.get(int(c["index"]), 0.0) < 0.50]


def window_labels(rec: Rec) -> dict[int, str]:
    """T／O ラベル窓に重なる cue → 'T' / 'O'（両方に重なる cue は除く）。"""
    kit = kit_tool.load_kit(rec.kit)
    labels = json.loads((rec.kit / "labels.json").read_text(encoding="utf-8"))["labels"]
    spans = [(w["start_ms"], w["end_ms"], labels[w["id"]]["speaker"]) for w in kit["windows"]
             if w["recording"] == rec.name and w["id"] in labels and labels[w["id"]]["speaker"] in ("T", "O")]
    out: dict[int, str] = {}
    for c in rec.cues:
        hits = {lab for s, e, lab in spans if int(c["start_ms"]) < e and int(c["end_ms"]) > s}
        if len(hits) == 1:
            out[int(c["index"])] = hits.pop()
    return out


def profile_of(rec: Rec) -> dict:
    result = rec.attribute(rec.raw.sample_ids)
    excluded = set(result["excluded_sample_ids"])
    emb = rec.embeddings()
    kept = [cid for cid in rec.raw.sample_ids if cid not in excluded and cid in emb]
    if result["suppress_target"]:
        kept = []
    vecs = np.stack([emb[cid] for cid in kept]) if kept else np.zeros((0, 256), dtype=np.float32)
    return {"kept": kept, "excluded": sorted(excluded), "suppressed": bool(result["suppress_target"]),
            "vectors": vecs, "centroid": audio.l2_normalize(vecs.mean(axis=0)) if len(vecs) else None,
            "own_result": result}


def _q(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    arr = np.array(values)
    return {"n": len(values), "p05": round(float(np.quantile(arr, 0.05)), 3), "p25": round(float(np.quantile(arr, 0.25)), 3),
            "median": round(float(np.median(arr)), 3), "p75": round(float(np.quantile(arr, 0.75)), 3),
            "p95": round(float(np.quantile(arr, 0.95)), 3), "max": round(float(arr.max()), 3)}


def auc(pos: list[float], neg: list[float]) -> float | None:
    if not pos or not neg:
        return None
    p, n = np.array(pos), np.array(neg)
    greater = (p[:, None] > n[None, :]).sum() + 0.5 * (p[:, None] == n[None, :]).sum()
    return round(float(greater / (len(p) * len(n))), 4)


def eer(pos: list[float], neg: list[float]) -> dict | None:
    if not pos or not neg:
        return None
    p, n = np.array(pos), np.array(neg)
    best = None
    for t in np.unique(np.concatenate([p, n])):
        frr, far = float(np.mean(p < t)), float(np.mean(n >= t))
        gap = abs(frr - far)
        if best is None or gap < best[0]:
            best = (gap, float(t), frr, far)
    return {"threshold": round(best[1], 3), "frr": round(best[2], 3), "far": round(best[3], 3)}


def auto_samples(rec: Rec, cluster: dict, centroid: np.ndarray) -> list[int]:
    emb = rec.embeddings()
    by_id = {int(c["index"]): c for c in rec.cues}
    scored = []
    for cid in cluster["members"]:
        c = by_id[cid]
        dur = int(c["end_ms"]) - int(c["start_ms"])
        if not (AUTO_MIN_MS <= dur <= AUTO_MAX_MS) or rec.overlap.get(cid, 0.0) >= AUTO_MAX_OVERLAP:
            continue
        score = audio.cosine_similarity(emb[cid], cluster["centroid"]) + audio.cosine_similarity(emb[cid], centroid)
        scored.append((score, cid))
    picked: list[int] = []
    for _score, cid in sorted(scored, reverse=True):
        start = int(by_id[cid]["start_ms"])
        if all(abs(start - int(by_id[p]["start_ms"])) >= AUTO_SPACING_MS for p in picked):
            picked.append(cid)
        if len(picked) == AUTO_SAMPLES:
            break
    return sorted(picked)


def summarize_attribution(rec: Rec, result: dict, labels: dict[int, str]) -> dict:
    total = sum(int(e["end_ms"]) - int(e["start_ms"]) for e in result["attributed"]) or 1
    t01 = [e for e in result["attributed"] if e.get("speaker_id") == "T01"]
    t_time = sum(int(e["end_ms"]) - int(e["start_ms"]) for e in t01)
    roles = {int(e["cue_id"]): e.get("speaker_id") for e in result["attributed"]}
    t_lab = [cid for cid, lab in labels.items() if lab == "T"]
    o_lab = [cid for cid, lab in labels.items() if lab == "O"]
    return {
        "t01_cues": len(t01), "t01_time_share": round(t_time / total, 3),
        "suppressed": bool(result["suppress_target"]), "excluded_samples": len(result["excluded_sample_ids"]),
        "label_T_cues": len(t_lab), "label_T_as_T01": sum(1 for c in t_lab if roles.get(c) == "T01"),
        "label_O_cues": len(o_lab), "label_O_as_T01": sum(1 for c in o_lab if roles.get(c) == "T01"),
        "_roles": roles,
    }


def measure(names: list[str]) -> dict:
    recs = {n: Rec(n) for n in names}
    model = spk._models()[1]
    for rec in recs.values():
        rec.ensure_embeddings(model)
    profiles = {n: profile_of(r) for n, r in recs.items()}
    clusters = {n: r.clusters() for n, r in recs.items()}
    labels = {n: window_labels(r) for n, r in recs.items()}

    out: dict = {"recordings": {}, "pairs": [], "cue_level": {}, "attribution": []}
    oracle: dict[str, int | None] = {}
    for n, rec in recs.items():
        prof, cls = profiles[n], clusters[n]
        sims = [audio.cosine_similarity(prof["centroid"], c["centroid"]) for c in cls] if prof["centroid"] is not None else []
        oracle[n] = int(np.argmax(sims)) if sims else None
        out["recordings"][n] = {
            "label": rec.label, "person": rec.person, "cues": len(rec.cues), "clean_cues": len(rec.clean_ids()),
            "samples": len(rec.raw.sample_ids), "profile_kept": len(prof["kept"]), "profile_excluded": prof["excluded"],
            "profile_suppressed": prof["suppressed"],
            "clusters": [{
                "size": len(c["members"]),
                "sim_to_own_samples": round(sims[i], 3) if sims else None,
                "label_T": sum(1 for m in c["members"] if labels[n].get(m) == "T"),
                "label_O": sum(1 for m in c["members"] if labels[n].get(m) == "O"),
                "own_samples_inside": sum(1 for m in c["members"] if m in prof["kept"]),
            } for i, c in enumerate(cls)],
            "oracle_cluster": oracle[n],
            "label_T_cues": sum(1 for v in labels[n].values() if v == "T"),
            "label_O_cues": sum(1 for v in labels[n].values() if v == "O"),
        }

    for x, rx in recs.items():
        prof = profiles[x]
        if prof["centroid"] is None:
            continue
        for y, ry in recs.items():
            cls = clusters[y]
            if not cls:
                out["pairs"].append({"profile": rx.label, "target": ry.label, "clusters": 0})
                continue
            sims = [audio.cosine_similarity(prof["centroid"], c["centroid"]) for c in cls]
            order = np.argsort(sims)[::-1]
            support = [0] * len(cls)
            for vec in prof["vectors"]:
                support[int(np.argmax([audio.cosine_similarity(vec, c["centroid"]) for c in cls]))] += 1
            best = int(order[0])
            kind = "self" if x == y else ("positive" if rx.person == ry.person else "negative")
            out["pairs"].append({
                "profile": rx.label, "target": ry.label, "kind": kind, "clusters": len(cls),
                "best_sim": round(sims[best], 3),
                "second_sim": round(sims[int(order[1])], 3) if len(cls) > 1 else None,
                "margin": round(sims[best] - sims[int(order[1])], 3) if len(cls) > 1 else None,
                "best_size": len(cls[best]["members"]), "best_support": f"{support[best]}/{len(prof['vectors'])}",
                "best_is_oracle": (best == oracle[y]) if kind != "negative" else None,
                "all_sims": [round(s, 3) for s in sims],
            })

    # cue 単位：プロファイル重心と Y のクリーン cue の類似度
    for x, rx in recs.items():
        prof = profiles[x]
        if prof["centroid"] is None:
            continue
        pos_in, pos_out, neg = [], [], []
        for y, ry in recs.items():
            if y == x:
                continue
            emb = ry.embeddings()
            members = set(clusters[y][oracle[y]]["members"]) if oracle[y] is not None else set()
            for cid in ry.clean_ids():
                s = audio.cosine_similarity(prof["centroid"], emb[cid])
                if ry.person != rx.person:
                    neg.append(s)
                elif cid in members:
                    pos_in.append(s)
                else:
                    pos_out.append(s)
        out["cue_level"][rx.label] = {
            "same_person_oracle_cluster": _q(pos_in), "same_person_other_clusters": _q(pos_out),
            "other_streamers": _q(neg), "auc_oracle_vs_other_streamers": auc(pos_in, neg),
            "eer_oracle_vs_other_streamers": eer(pos_in, neg),
        }

    # 帰属への影響（陽性の組）
    for x, rx in recs.items():
        for y, ry in recs.items():
            if x == y or rx.person != ry.person or profiles[x]["centroid"] is None or not clusters[y]:
                continue
            cls = clusters[y]
            sims = [audio.cosine_similarity(profiles[x]["centroid"], c["centroid"]) for c in cls]
            picked = auto_samples(ry, cls[int(np.argmax(sims))], profiles[x]["centroid"])
            manual = summarize_attribution(ry, profiles[y]["own_result"], labels[y])
            auto = summarize_attribution(ry, ry.attribute(picked), labels[y])
            roles_m, roles_a = manual.pop("_roles"), auto.pop("_roles")
            both = [c for c in roles_m if c in roles_a]
            out["attribution"].append({
                "profile": rx.label, "target": ry.label, "auto_samples": len(picked),
                "auto_samples_in_own_selection": sum(1 for c in picked if c in ry.raw.sample_ids),
                "manual": manual, "auto": auto,
                "t01_agreement": round(sum(1 for c in both if (roles_m[c] == "T01") == (roles_a[c] == "T01")) / max(1, len(both)), 3),
            })
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("prepare", "measure"))
    parser.add_argument("--recordings", nargs="+", default=list(RECORDINGS))
    args = parser.parse_args(argv)
    if args.command == "prepare":
        model = spk._models()[1]
        for name in args.recordings:
            rec = Rec(name)
            rec.ensure_embeddings(model)
            print(f"{rec.label}: cues={len(rec.cues)} vectors={len(rec.raw.vectors)}")
        return 0
    OUT.mkdir(parents=True, exist_ok=True)
    result = measure(args.recordings)
    path = OUT / "stage0.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
