"""完成した音声字幕を、方式名を伏せて音声と同期して見比べるページを作る開発用の試作。

`page` は切り出し音声から約30秒の区間を録画ごとに同数選び、現行・Cohere・Qwen（Cohere の整列）の
音声SRTを A/B/C に伏せて並べる（製品の `.venv`）。判定は「一番良い」「一番悪い」で、`tally` が
2方式ずつの勝敗に数え直す。出力は本文を含むため Git 除外の `local-artifacts/asr-bench/subtitle-review/`。
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]

import asr_bench  # noqa: E402
import asr_bench_pipeline as pipeline  # noqa: E402

OUT = asr_bench.BENCH / "subtitle-review"
METHODS = {
    "current": pipeline.BASELINE_DIR,
    "cohere": pipeline.OUT / "cohere-2",
    "qwen": pipeline.OUT / pipeline.REALIGNED,
}
SECTION_SECONDS = 30.0   # 区間の上限
MIN_SPAN_SECONDS = 15.0
MIN_VOICED_SECONDS = 8.0
PAD_SECONDS = 0.3
PER_RECORDING = 8


def candidate_sections(chunks: list[list[float]]) -> list[tuple[float, float]]:
    """VAD の区間を順に束ねた、発話の途中で切れない区間（切り出し内の秒）。"""
    found, group = [], []

    def close() -> None:
        if group:
            start, end = group[0][0], group[-1][1]
            if end - start >= MIN_SPAN_SECONDS and sum(b - a for a, b in group) >= MIN_VOICED_SECONDS:
                found.append((start, end))
            group.clear()

    for start, end in chunks:
        if group and end - group[0][0] > SECTION_SECONDS:
            close()
        group.append((start, end))
    close()
    return found


def choose_sections(kit: dict, chunks: dict, per_recording: int = PER_RECORDING, seed: int = 1) -> list[dict]:
    """録画ごとに同数を無作為に選び、録画が交互になるように並べる（途中でやめても偏らない）。"""
    picked = []
    for name, recording in kit["recordings"].items():
        pool = [(clip["id"], start, end) for clip in recording["clips"]
                for start, end in candidate_sections(chunks[clip["id"]])]
        chosen = random.Random(f"{seed}|{name}").sample(pool, min(per_recording, len(pool)))
        picked.append([{"recording": name, "split": recording["split"], "clip": clip, "start": start, "end": end}
                       for clip, start, end in chosen])
    return [group[i] for i in range(per_recording) for group in picked if i < len(group)]


def section_cues(cues: list[dict], begin: float, finish: float) -> list[list]:
    """区間に掛かる cue を [開始秒, 終了秒, 本文]（区間の先頭から）にする。"""
    return [[round(max(c["start_ms"] / 1000 - begin, 0), 3), round(min(c["end_ms"] / 1000, finish) - begin, 3),
             c["text"]]
            for c in cues if c["end_ms"] / 1000 > begin and c["start_ms"] / 1000 < finish]


def cut_wave(source: Path, target: Path, begin: float, finish: float) -> None:
    with wave.open(str(source), "rb") as reader:
        rate = reader.getframerate()
        reader.setpos(round(begin * rate))
        frames = reader.readframes(round((finish - begin) * rate))
        params = reader.getparams()
    target.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(target), "wb") as writer:
        writer.setparams(params)
        writer.writeframes(frames)


_PAGE = """<!doctype html>
<html lang="ja"><meta charset="utf-8"><title>字幕の聞き比べ</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{font-family:sans-serif;max-width:1100px;margin:16px auto;padding:0 12px}
audio{width:100%}
#tracks{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:10px;margin:10px 0}
.track h2{margin:4px 0;font-size:16px}
.stage{background:#111;color:#fff;height:150px;border-radius:8px;display:flex;flex-direction:column;
justify-content:flex-end;align-items:center;padding:8px;text-align:center;font-size:19px;white-space:pre-wrap;overflow:hidden}
.cues{height:260px;overflow:auto;border:1px solid #ccc;border-radius:8px;margin-top:6px;padding:4px;font-size:14px}
.cues div{padding:2px 4px;cursor:pointer;white-space:pre-wrap}
.cues div.on{background:#ffe58a}
.cues small{color:#666;margin-right:6px}
fieldset{border:1px solid #ccc;border-radius:8px;margin:8px 0}label{margin-right:16px}
button{padding:6px 14px}#nav button{min-width:38px;padding:4px}#nav button.done{background:#cdebc5}
#nav button.here{outline:3px solid #2563eb}
</style>
<h1>字幕の聞き比べ</h1>
<p>音声を再生すると、3つの字幕が同じ時刻で表示されます。字幕として<b>一番良い</b>ものと<b>一番悪い</b>ものを選びます。
A・B・C がどの方式かは区間ごとに入れ替わります。途中の選択はこのブラウザに残るので、一部だけ判定して保存しても使えます。</p>
<div id="nav"></div>
<p><button id="prev">前へ</button> <button id="next">次へ</button> <button id="restart">最初から再生</button>
<button id="save">判定を保存</button> <span id="count"></span></p>
<audio id="audio" controls preload="auto"></audio>
<div id="tracks"></div>
<div id="form"></div>
<script>
const items = __ITEMS__;
const store = "asr-bench-subtitle-review";
const answers = JSON.parse(localStorage.getItem(store) || "{}");
const letters = ["A","B","C"];
const $ = id => document.getElementById(id);
const el = (tag, parent, text) => { const e = document.createElement(tag); if (text !== undefined) e.textContent = text; parent.appendChild(e); return e; };
const done = key => { const a = answers[key]; return !!a && (a.skip || (!!a.best && !!a.worst)); };
const audio = $("audio");
let at = Math.max(0, items.findIndex(i => !done(i.key)));
let tracks = [];

function refresh() {
  $("count").textContent = items.filter(i => done(i.key)).length + " / " + items.length + " 区間";
  [...$("nav").children].forEach((b, i) => b.className = (done(items[i].key) ? "done" : "") + (i === at ? " here" : ""));
}

function paint() {
  const t = audio.currentTime;
  tracks.forEach(track => {
    const active = track.cues.map((c, i) => c[0] <= t && t < c[1] ? i : -1).filter(i => i >= 0);
    const state = active.join(",");
    if (state === track.state) return;
    track.state = state;
    track.stage.textContent = active.map(i => track.cues[i][2]).join("\\n");
    [...track.list.children].forEach((row, i) => row.classList.toggle("on", active.includes(i)));
    if (active.length) track.list.scrollTop = track.list.children[active[0]].offsetTop - track.list.offsetTop - 80;
  });
}
const loop = () => { paint(); if (!audio.paused) requestAnimationFrame(loop); };
audio.addEventListener("play", loop);
audio.addEventListener("seeked", paint);
audio.addEventListener("timeupdate", paint);

function save(key, change) {
  answers[key] = {...(answers[key] || {}), ...change};
  localStorage.setItem(store, JSON.stringify(answers));
  refresh();
}

function show(index) {
  at = Math.min(Math.max(index, 0), items.length - 1);
  const item = items[at];
  audio.pause(); audio.src = item.audio;
  $("tracks").textContent = "";
  tracks = item.tracks.map((cues, i) => {
    const box = el("div", $("tracks")); box.className = "track";
    el("h2", box, letters[i]);
    const stage = el("div", box); stage.className = "stage";
    const list = el("div", box); list.className = "cues";
    cues.forEach(c => {
      const row = el("div", list); el("small", row, c[0].toFixed(1) + "–" + c[1].toFixed(1)); row.append(c[2]);
      row.onclick = () => { audio.currentTime = c[0]; audio.play(); };
    });
    return {cues, stage, list, state: null};
  });
  const form = $("form"); form.textContent = "";
  const answer = answers[item.key] || {};
  const radios = {};
  [["best", "一番良い"], ["worst", "一番悪い"]].forEach(([field, title]) => {
    const set = el("fieldset", form); el("legend", set, (at + 1) + "番の区間：" + title);
    radios[field] = {};
    [...letters, "none"].forEach(value => {
      const label = el("label", set); const input = el("input", label);
      input.type = "radio"; input.name = field; input.checked = answer[field] === value;
      label.append(" " + (value === "none" ? "差がない" : value));
      radios[field][value] = input;
      input.onchange = () => {
        const other = field === "best" ? "worst" : "best";
        const change = {[field]: value};
        if (value !== "none" && (answers[item.key] || {})[other] === value) {
          change[other] = null; radios[other][value].checked = false;
        }
        save(item.key, change);
      };
    });
  });
  const set = el("fieldset", form); el("legend", set, "決め手（任意・複数可）と除外");
  [["text", "文字の正しさ"], ["split", "区切り"], ["timing", "出るタイミング"]].forEach(([value, title]) => {
    const label = el("label", set); const input = el("input", label); input.type = "checkbox";
    input.checked = (answer.reasons || []).includes(value); label.append(" " + title);
    input.onchange = () => {
      const reasons = new Set((answers[item.key] || {}).reasons || []);
      input.checked ? reasons.add(value) : reasons.delete(value);
      save(item.key, {reasons: [...reasons]});
    };
  });
  const label = el("label", set); const skip = el("input", label); skip.type = "checkbox"; skip.checked = !!answer.skip;
  label.append(" この区間は判定しない（聞き取れないなど）");
  skip.onchange = () => save(item.key, {skip: skip.checked});
  refresh();
}

items.forEach((_, i) => el("button", $("nav"), String(i + 1)).onclick = () => show(i));
$("prev").onclick = () => show(at - 1);
$("next").onclick = () => show(at + 1);
$("restart").onclick = () => { audio.currentTime = 0; audio.play(); };
$("save").onclick = () => {
  const rows = items.map(i => ({key: i.key, split: i.split, methods: i.methods, answer: answers[i.key] || null}));
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([JSON.stringify(rows, null, 2)], {type: "application/json"}));
  link.download = "asr-subtitle-review.json"; link.click();
};
show(at);
</script></html>
"""


def render_page(items: list[dict]) -> str:
    return _PAGE.replace("__ITEMS__", json.dumps(items, ensure_ascii=False).replace("<", "\\u003c"))


def section_item(section: dict, cues: dict[str, list[dict]], audio: str, seed: int = 1) -> dict:
    begin, finish = max(section["start"] - PAD_SECONDS, 0), section["end"] + PAD_SECONDS
    key = f"{section['clip']}@{round(section['start'] * 1000)}"
    order = list(cues)
    random.Random(f"{seed}|{key}").shuffle(order)  # 作り直しても割り当ては同じで、保存済みの判定が使える
    return {"key": key, "split": section["split"], "audio": audio, "methods": order,
            "tracks": [section_cues(cues[name], begin, finish) for name in order]}


def build_page(out: Path) -> dict:
    from live_recorder_windows.subtitles import parse_srt

    kit = json.loads((asr_bench.KIT / "windows.json").read_text(encoding="utf-8"))
    chunks = json.loads((pipeline.OUT / "vad.json").read_text(encoding="utf-8"))["chunks"]
    audio_of = {clip["id"]: asr_bench.KIT / clip["audio"]
                for r in kit["recordings"].values() for clip in r["clips"]}
    items = []
    for number, section in enumerate(choose_sections(kit, chunks), start=1):
        cues = {name: parse_srt(folder / f"{section['clip']}_speech.srt") for name, folder in METHODS.items()}
        audio = f"audio/{number:02d}.wav"
        cut_wave(audio_of[section["clip"]], out / audio,
                 max(section["start"] - PAD_SECONDS, 0), section["end"] + PAD_SECONDS)
        items.append(section_item(section, cues, audio))
    page = out / "index.html"
    page.write_text(render_page(items), encoding="utf-8")
    seconds = sum(max(c[1] for t in i["tracks"] for c in t) for i in items if any(i["tracks"]))
    return {"page": str(page), "sections": len(items), "minutes": round(seconds / 60, 1)}


def sign_test(wins: int, losses: int) -> float | None:
    """引き分けを除いた両側の符号検定。"""
    total = wins + losses
    if not total:
        return None
    tail = sum(math.comb(total, k) for k in range(min(wins, losses) + 1)) / 2 ** total
    return min(1.0, 2 * tail)


def tally(rows: list[dict]) -> dict:
    """「一番良い・一番悪い」を順位にして、2方式ずつの勝敗を録画の分け方ごとに数える。"""
    pairs = [("cohere", "current"), ("qwen", "current"), ("cohere", "qwen")]
    report: dict = {}
    for split in ("dev", "final", "all"):
        counts = {f"{a} vs {b}": {a: 0, b: 0, "same": 0} for a, b in pairs}
        judged, reasons = 0, {}
        for row in rows:
            answer = row.get("answer") or {}
            if (split != "all" and row["split"] != split) or answer.get("skip"):
                continue
            if not answer.get("best") or not answer.get("worst"):
                continue
            judged += 1
            for reason in answer.get("reasons") or []:
                reasons[reason] = reasons.get(reason, 0) + 1
            rank = dict.fromkeys(row["methods"], 1)
            for field, value in (("best", 2), ("worst", 0)):
                if answer[field] != "none":
                    rank[row["methods"]["ABC".index(answer[field])]] = value
            for a, b in pairs:
                counts[f"{a} vs {b}"][a if rank[a] > rank[b] else b if rank[b] > rank[a] else "same"] += 1
        for a, b in pairs:
            pair = counts[f"{a} vs {b}"]
            pair["p"] = sign_test(pair[a], pair[b])
        report[split] = {"judged": judged, "reasons": reasons, "pairs": counts}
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
