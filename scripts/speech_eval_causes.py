"""抜けと切り替えの原因を、聞いてタグ付けするページを作る開発用の道具（製品は変えない）。

`page` はページと音声を作り（製品の `.venv`。推論と GPU は使わない。Silero VAD だけ CPU）、`tally` は
ブラウザが保存した `speech-eval-causes.json` を集計する。ページは本文を含むため Git 除外の
`local-artifacts/speech-eval/cause-review/` だけに置く。新しい正解ラベルは作らない。

以下の抽出規則は結果を見る前に固定し、見た後に変えない。

母集団
    a  large-v3 の「区切りの中の6字未満の抜け」（`speech_eval_offline.iter_gaps`）のうち、
       Cohere か Qwen の少なくとも一方が、抜けた文字をすべて正しく出したもの。
    b  large-v3 の抜け（出所と長さを問わない）のうち、Cohere と Qwen も抜けた文字をすべて落としたもの。
    c  MBR の M1 か M4 が現行以外を選んだ評価窓（`speech_eval_mbr` と同じ候補と規則）。(窓, 選んだ候補)を
       1件とし、読みの誤り文字が現行より少なければ「改善」、多ければ「悪化」。同数は入れない。
層と件数
    録画の区分（調整用の A・B／参考の C）ごとに、a 5件、b 5件、c の改善3件、c の悪化3件（計32件）。
    足りない層はある分だけにし、他の層で埋めない。
選び方
    層ごとに並びを固定の種で混ぜ、先頭から取る。同じ評価窓は全体で1回だけ使い、
    b、c の悪化、c の改善、a の順に取る。表示順と方式の A/B/C も同じ種で混ぜる。
音声
    評価窓の前後 1 秒を、抽出評価の切り出し音声から切る。抜けの位置は語時刻からの推定で、
    ボタンでその前後 1.5 秒だけも再生できる。
"""

from __future__ import annotations

import argparse
import collections
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]

import asr_bench  # noqa: E402
import asr_bench_listen as listen  # noqa: E402
import speech_eval_mbr as mbr  # noqa: E402
import speech_eval_offline as offline  # noqa: E402
from speech_eval_kit import load_kit, normalize, overlap_ms  # noqa: E402
from speech_eval_score import (  # noqa: E402
    Method,
    edit_counts,
    load_labels,
    load_method,
    reference_text,
    window_text,
)

OUT = asr_bench.KIT / "cause-review"
SEED = 20261208
PAD_MS = 1_000
FOCUS_PAD_MS = 1_500
SPLITS = ("dev", "final")
# (層の名前, 件数)。取る順でもある
QUOTAS = (("b", 5), ("c-worsened", 3), ("c-improved", 3), ("a", 5))
SPEAKERS = {"T": "配信者", "O": "他の人", "M": "混在", "N": "発話なし", "?": "判断不能"}
RECORDINGS = {"dev": "録画A・B", "final": "録画C"}
TAGS = (
    ("clear", "はっきり聞こえる発話"), ("filler", "相づち・言いよどみ"), ("quiet", "声が小さい・遠い"),
    ("bgm", "BGM・効果音"), ("background", "後ろの別の人の声"), ("overlap", "声の重なり"),
    ("cut", "区切りの端で切れている"), ("unintelligible", "聞き取れない"), ("label", "正解の文が怪しい"),
    ("other", "その他"),
)
BETTER = ("current", "chosen", "same", "neither", "unclear")


def gap_group(gap: dict) -> str | None:
    """抜けの層。他の2方式の状態（方式ごと→文字ごと）で決める。"""
    if all(state == "del" for states in gap["states"] for state in states):
        return "b"
    if gap["kind"] == offline.SHORT_GAP and any(all(s == "ok" for s in states) for states in gap["states"]):
        return "a"
    return None


def draw(pool: dict[tuple[str, str], list[dict]], seed: int = SEED) -> list[dict]:
    """pool[(層, 録画の区分)] から固定の件数を取り、同じ評価窓は1回だけにする。"""
    used: set[str] = set()
    chosen: list[dict] = []
    for group, count in QUOTAS:
        for split in SPLITS:
            candidates = sorted(pool.get((group, split), []), key=lambda c: c["key"])
            random.Random(f"{seed}|{group}|{split}").shuffle(candidates)
            taken = 0
            for candidate in candidates:
                if taken == count:
                    break
                if candidate["window"]["id"] in used:
                    continue
                used.add(candidate["window"]["id"])
                chosen.append(candidate)
                taken += 1
    random.Random(f"{seed}|order").shuffle(chosen)
    return chosen


def gap_pool(kit: dict, labels: dict) -> dict[tuple[str, str], list[dict]]:
    pool: dict = collections.defaultdict(list)
    for split in SPLITS:
        for gap in offline.iter_gaps(kit, labels, split):
            group = gap_group(gap)
            if group:
                pool[(group, split)].append({
                    **gap, "group": group, "split": split,
                    "key": f"{group}|{gap['window']['id']}|{gap['positions'][0]}",
                })
    return pool


def mbr_pool(kit: dict, labels: dict, reader) -> tuple[dict[tuple[str, str], list[dict]], dict]:
    """(層→候補, 区分→M1・M4が切り替えた窓の数)。"""
    plain = [load_method(folder, kit) for folder in mbr.CANDIDATES]
    spoken = [mbr.read_method(m, reader) for m in plain]
    pool: dict = collections.defaultdict(list)
    switched: dict = {split: collections.Counter() for split in SPLITS}
    for window in kit["windows"]:
        split, label = window["split"], labels.get(window["id"], {})
        if not label.get("speaker") or reference_text(label) is None:
            continue
        if not all(m.covers(window["recording"], window["start_ms"], window["end_ms"]) for m in plain):
            continue
        readings = [window_text(window, m) for m in spoken]
        picks = mbr.select([window_text(window, m) for m in plain], readings)
        reference = "" if label.get("speaker") == "N" else normalize(reader(label.get("text") or ""))
        errors = [sum(edit_counts(reference, *item)) for item in readings]
        by_candidate: dict[int, list[str]] = collections.defaultdict(list)
        for name in ("M1", "M4"):
            if picks[name]:
                switched[split][name] += 1
                by_candidate[picks[name]].append(name)
        for index, names in by_candidate.items():
            if errors[index] == errors[0]:
                continue
            case = "improved" if errors[index] < errors[0] else "worsened"
            pool[(f"c-{case}", split)].append({
                "group": "c", "case": case, "split": split, "window": window, "chosen": index, "mbr": names,
                "key": f"c|{window['id']}|{index}",
            })
    return pool, {split: dict(count) for split, count in switched.items()}


def marked_text(raw: str, positions: list[int]) -> list[list]:
    """正規化後の位置を元の本文へ戻し、[[文字列, 抜けかどうか], ...] にする。"""
    wanted = set(positions)
    pieces: list[list] = []
    done = 0
    for index, char in enumerate(raw):
        length = len(normalize(raw[: index + 1]))
        flag = any(p in wanted for p in range(done, length))
        done = max(done, length)
        if pieces and pieces[-1][1] == flag:
            pieces[-1][0] += char
        else:
            pieces.append([char, flag])
    return pieces


def span_text(window: dict, method: Method) -> str:
    cues = sorted(
        (c for c in method.cues.get(window["recording"], [])
         if overlap_ms(c["start_ms"], c["end_ms"], window["start_ms"], window["end_ms"]) > 0),
        key=lambda c: (c["start_ms"], c["end_ms"]))
    return " ／ ".join(c["text"].replace("\n", "") for c in cues)


def clock(milliseconds: float) -> str:
    seconds = milliseconds / 1000
    return f"{int(seconds // 60)}:{seconds % 60:04.1f}"


def item_of(candidate: dict, label: dict, methods: list[Method], audio: str, begin_ms: int, seed: int = SEED) -> dict:
    """ページ1件分。methods は (large-v3, Cohere, Qwen) の順で、画面では順を混ぜる。"""
    window = candidate["window"]
    order = [0, 1, 2]
    random.Random(f"{seed}|{candidate['key']}").shuffle(order)
    gap = candidate["group"] != "c"
    raw = "" if label.get("speaker") == "N" else (label.get("text") or "")
    item = {
        "key": candidate["key"], "group": candidate["group"], "case": candidate.get("case"),
        "split": candidate["split"], "kind": candidate.get("kind"), "mbr": candidate.get("mbr"),
        "recording": RECORDINGS[candidate["split"]], "audio": audio,
        "time": f"{clock(window['start_ms'])}–{clock(window['end_ms'])}",
        "speaker": SPEAKERS.get(label.get("speaker"), "なし"),
        "reference": marked_text(raw, candidate["positions"] if gap else []),
        "models": [("large-v3", "cohere", "qwen")[i] for i in order],
        "texts": [span_text(window, methods[i]) for i in order],
        "window": [(window["start_ms"] - begin_ms) / 1000, (window["end_ms"] - begin_ms) / 1000],
        "focus": None, "asked": None,
    }
    if gap:
        item["focus"] = [max(candidate["start_ms"] - FOCUS_PAD_MS - begin_ms, 0) / 1000,
                         (candidate["end_ms"] + FOCUS_PAD_MS - begin_ms) / 1000]
    else:
        item["asked"] = sorted("ABC"[order.index(i)] for i in (0, candidate["chosen"]))
        item["chosen_model"] = ("large-v3", "cohere", "qwen")[candidate["chosen"]]
    return item


_PAGE = """<!doctype html>
<html lang="ja"><meta charset="utf-8"><title>原因のタグ付け</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{font-family:sans-serif;max-width:820px;margin:16px auto;padding:0 12px;line-height:1.6}
audio{width:100%}
.box{border:1px solid #ccc;border-radius:8px;padding:8px 12px;margin:10px 0}
.box p{margin:4px 0}mark{background:#ffd54a;padding:0 2px}
fieldset{border:1px solid #ccc;border-radius:8px;margin:10px 0}label{display:inline-block;margin:2px 16px 2px 0}
button{padding:6px 14px}#nav button{min-width:38px;padding:4px;margin:1px}#nav button.done{background:#cdebc5}
#nav button.here{outline:3px solid #2563eb}small{color:#555}
</style>
<h1>原因のタグ付け</h1>
<p>音声を聞き、当てはまる原因をすべて選びます。黄色の部分は large-v3 が落とした文字です。A・B・C がどの方式かは
問題ごとに入れ替わります。各方式の本文は区間に掛かる字幕全体なので、前後の言葉を含むことがあります。
途中の選択はこのブラウザに残るので、一部だけ判定して保存しても使えます。</p>
<div id="nav"></div>
<p><button id="prev">前へ</button> <button id="next">次へ</button> <button id="save">判定を保存</button>
<span id="count"></span></p>
<div id="head" class="box"></div>
<audio id="audio" controls preload="auto"></audio>
<p><button id="all">全体を再生</button> <button id="span">区間だけ再生</button> <button id="focus">抜けの付近を再生</button></p>
<div id="texts" class="box"></div>
<div id="form"></div>
<script>
const items = __ITEMS__;
const tags = __TAGS__;
const store = "speech-eval-causes";
const answers = JSON.parse(localStorage.getItem(store) || "{}");
const letters = ["A","B","C"];
const $ = id => document.getElementById(id);
const el = (tag, parent, text) => { const e = document.createElement(tag); if (text !== undefined) e.textContent = text; parent.appendChild(e); return e; };
const done = item => { const a = answers[item.key]; return !!a && !!(a.tags || []).length && (!item.asked || !!a.better); };
const audio = $("audio");
let at = Math.max(0, items.findIndex(i => !done(i)));
let stopAt = null;
audio.addEventListener("timeupdate", () => { if (stopAt !== null && audio.currentTime >= stopAt) { audio.pause(); stopAt = null; } });
const play = (from, to) => { stopAt = to; audio.currentTime = from; audio.play(); };

function refresh() {
  $("count").textContent = items.filter(done).length + " / " + items.length + " 件";
  [...$("nav").children].forEach((b, i) => b.className = (done(items[i]) ? "done" : "") + (i === at ? " here" : ""));
}

function save(key, change) {
  answers[key] = {...(answers[key] || {}), ...change};
  localStorage.setItem(store, JSON.stringify(answers));
  refresh();
}

function show(index) {
  at = Math.min(Math.max(index, 0), items.length - 1);
  const item = items[at];
  audio.pause(); stopAt = null; audio.src = item.audio;
  const head = $("head"); head.textContent = "";
  el("p", head, (at + 1) + "番　" + item.recording + "　" + item.time + "　話者ラベル: " + item.speaker);
  const reference = el("p", head, "正解の文: ");
  if (!item.reference.length) reference.append("（発話なし）");
  item.reference.forEach(([text, gap]) => gap ? el("mark", reference, text) : reference.append(text));
  const texts = $("texts"); texts.textContent = "";
  item.texts.forEach((text, i) => el("p", texts, letters[i] + ": " + (text || "（出力なし）")));
  $("focus").hidden = !item.focus;
  $("focus").onclick = () => play(item.focus[0], item.focus[1]);
  $("span").onclick = () => play(item.window[0], item.window[1]);
  $("all").onclick = () => play(0, null);
  const form = $("form"); form.textContent = "";
  const answer = answers[item.key] || {};
  const set = el("fieldset", form);
  el("legend", set, item.focus ? "黄色の部分が落ちた原因（複数可）" : "この区間の聞こえ方（複数可）");
  tags.forEach(([value, title]) => {
    const label = el("label", set); const input = el("input", label); input.type = "checkbox";
    input.checked = (answer.tags || []).includes(value); label.append(" " + title);
    input.onchange = () => {
      const chosen = new Set((answers[item.key] || {}).tags || []);
      input.checked ? chosen.add(value) : chosen.delete(value);
      save(item.key, {tags: [...chosen]});
    };
  });
  if (item.asked) {
    const [x, y] = item.asked;
    const box = el("fieldset", form); el("legend", box, x + " と " + y + " では、実際の発話に近いのはどちらか");
    [[x, x + " が近い"], [y, y + " が近い"], ["same", "同じ程度"], ["neither", "どちらも違う"], ["unclear", "聞き取れない"]]
      .forEach(([value, title]) => {
        const label = el("label", box); const input = el("input", label); input.type = "radio"; input.name = "better";
        input.checked = answer.better === value; label.append(" " + title);
        input.onchange = () => save(item.key, {better: value});
      });
  }
  refresh();
}

items.forEach((_, i) => el("button", $("nav"), String(i + 1)).onclick = () => show(i));
$("prev").onclick = () => show(at - 1);
$("next").onclick = () => show(at + 1);
$("save").onclick = () => {
  const rows = items.map(i => ({key: i.key, group: i.group, case: i.case, split: i.split, kind: i.kind, mbr: i.mbr,
    models: i.models, asked: i.asked, chosen_model: i.chosen_model || null, answer: answers[i.key] || null}));
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([JSON.stringify(rows, null, 2)], {type: "application/json"}));
  link.download = "speech-eval-causes.json"; link.click();
};
show(at);
</script></html>
"""


def render_page(items: list[dict]) -> str:
    def embed(value) -> str:
        return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c")

    return _PAGE.replace("__TAGS__", embed(TAGS)).replace("__ITEMS__", embed(items))


def build_page(out: Path) -> dict:
    kit = load_kit(asr_bench.KIT)
    labels = load_labels(asr_bench.KIT / "labels.json")
    pool = gap_pool(kit, labels)
    switching, switched = mbr_pool(kit, labels, asr_bench.kana_reader())
    pool.update(switching)
    chosen = draw(pool)
    # 抜けの層は抜けの定義（本文固定の整列）、c は MBR の候補（現行）を large-v3 の本文にする
    others = [load_method(folder, kit) for folder in mbr.CANDIDATES[1:]]
    fixed = [load_method(offline.FIXED, kit), *others]
    current = [load_method(mbr.CANDIDATES[0], kit), *others]
    clips = {c["id"]: c for r in kit["recordings"].values() for c in r["clips"]}
    items = []
    for number, candidate in enumerate(chosen, start=1):
        window, clip = candidate["window"], clips[candidate["window"]["clip"]]
        begin = max(window["start_ms"] - PAD_MS, clip["start_ms"])
        finish = min(window["end_ms"] + PAD_MS, clip["end_ms"])
        audio = f"audio/{number:02d}.wav"
        listen.cut_wave(asr_bench.KIT / clip["audio"], out / audio,
                        (begin - clip["start_ms"]) / 1000, (finish - clip["start_ms"]) / 1000)
        methods = current if candidate["group"] == "c" else fixed
        items.append(item_of(candidate, labels[window["id"]], methods, audio, begin))
    page = out / "index.html"
    page.write_text(render_page(items), encoding="utf-8")
    drawn = collections.Counter(
        f"{i['group']}{'-' + i['case'] if i['case'] else ''}/{i['split']}" for i in items)
    return {
        "page": str(page), "items": len(items), "drawn": dict(sorted(drawn.items())),
        "pool": {f"{g}/{s}": len(v) for (g, s), v in sorted(pool.items())}, "mbr_switched_windows": switched,
    }


def tally(rows: list[dict]) -> dict:
    """層と録画の区分ごとのタグ数。c は「近い方」を現行・切り替え先に戻して数える。"""
    report: dict = {}
    for row in rows:
        group = row["group"] + (f"-{row['case']}" if row.get("case") else "")
        for split in (row["split"], "all"):
            entry = report.setdefault(group, {}).setdefault(
                split, {"items": 0, "judged": 0, "tags": {}, "better": {}})
            entry["items"] += 1
            answer = row.get("answer") or {}
            tags, better = answer.get("tags") or [], answer.get("better")
            if not tags and not better:
                continue
            entry["judged"] += 1
            for tag in tags:
                entry["tags"][tag] = entry["tags"].get(tag, 0) + 1
            if row.get("asked") and better:
                if better in ("A", "B", "C"):
                    better = "current" if row["models"]["ABC".index(better)] == "large-v3" else "chosen"
                if better not in BETTER:
                    raise ValueError(f"近い方の値が不正です: {better}")
                entry["better"][better] = entry["better"].get(better, 0) + 1
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("page").add_argument("--out", type=Path, default=OUT)
    commands.add_parser("tally").add_argument("answers", type=Path)
    args = parser.parse_args(argv)
    if args.command == "page":
        print(json.dumps(build_page(args.out), ensure_ascii=False))
    else:
        rows = json.loads(args.answers.read_text(encoding="utf-8-sig"))
        print(json.dumps(tally(rows), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
