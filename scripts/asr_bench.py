"""認識モデル単体の比較（抽出評価の人手ラベルを使う開発用ツール。製品は変えない）。

`download`（モデル取得）、`clips`（評価窓の切り出し）、`run`（1モデルの認識）、`score`（集計）、
`review`（聞き直し用ページ）。出力はすべて Git 除外の `local-artifacts/asr-bench/` に置く。
本文を含むのは `results/` と聞き直し用ページだけで、`score` の出力と画面表示には本文を含めない。

依存は製品の `.venv` へ入れず、モデルの形式ごとの仮想環境で `run` する（`local-artifacts/asr-bench/` の
`.venv-tf` は Cohere、`.venv-qwen` は `qwen-asr`、faster-whisper と `clips`・`score`・`review`・`tally` は
製品の `.venv` を変えずに使う）。読み変換の `fugashi` と `unidic-lite` は `.venv-tf` に入れる。
"""

from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import unicodedata
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / "local-artifacts" / "asr-bench"
KIT = ROOT / "local-artifacts" / "speech-eval"
PAD_MS = 300
BASELINE = "large-v3"
GREEDY = {"beam_size": 1}
# 製品の認識設定（ビーム5・温度の切り替え・区切りを落とすフィルタ）。VAD と長尺処理は含まない
PRODUCT_DECODE = {
    "beam_size": 5, "temperature": (0.0, 0.2, 0.4, 0.6), "no_speech_threshold": 0.6, "log_prob_threshold": -1.0,
    "compression_ratio_threshold": 2.4,
}
SAFEGUARD = "large-v3@product"

# repo が None のモデルは製品の取得済みフォルダを読むだけにする
MODELS: dict[str, dict] = {
    "large-v3": {"backend": "ct2", "repo": None},
    "kotoba-v2.0": {"backend": "ct2", "repo": "kotoba-tech/kotoba-whisper-v2.0-faster",
                    "revision": "f44edd35eaeb2274e85ac7b31fb2c6f59ff1c4bc", "options": {"chunk_length": 15}},
    "large-v3-turbo": {"backend": "ct2", "repo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
                       "revision": "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf"},
    "qwen3-asr": {"backend": "qwen", "repo": "Qwen/Qwen3-ASR-1.7B",
                  "revision": "7278e1e70fe206f11671096ffdd38061171dd6e5"},
    "qwen3-asr-ja": {"backend": "qwen", "repo": "neosophie/Qwen3-ASR-1.7B-JA",
                     "revision": "987bda160f2dabfa6757550bcff7cdda2ba0648c"},
    "cohere-2": {"backend": "cohere", "repo": "CohereLabs/cohere-transcribe-2.0",
                 "revision": "48365bd792a8542f8a833ee468c261106a9dc80d"},
    "cohere-2-nano": {"backend": "cohere", "repo": "CohereLabs/cohere-transcribe-2.0-nano",
                      "revision": "5c711e69110b7a9759876fe2e1ad4d831ab7bdc8"},
}
# 同じモデルを別の設定で動かす参考行（主な比較には入れない）
VARIANTS: dict[str, dict] = {
    "large-v3@beam5": {"model": "large-v3", "options": {"beam_size": 5}},
    "kotoba-v2.0@beam5": {"model": "kotoba-v2.0", "options": {"beam_size": 5}},
    "large-v3-turbo@beam5": {"model": "large-v3-turbo", "options": {"beam_size": 5}},
    "cohere-2@clean": {"model": "cohere-2", "options": {"transcript_mode": "clean"}},
    "large-v3@product": {"model": "large-v3", "options": PRODUCT_DECODE},
    "kotoba-v2.0@product": {"model": "kotoba-v2.0", "options": PRODUCT_DECODE},
    "large-v3-turbo@product": {"model": "large-v3-turbo", "options": PRODUCT_DECODE},
}


def variant(name: str) -> tuple[str, dict]:
    if name in VARIANTS:
        return VARIANTS[name]["model"], VARIANTS[name]["options"]
    if name not in MODELS:
        raise SystemExit(f"未知のモデルです: {name}")
    return name, {}


def model_dir(key: str) -> Path:
    if MODELS[key]["repo"] is None:
        return Path(os.environ["LOCALAPPDATA"]) / "live-recorder-windows" / "data" / "models" / key
    return BENCH / "models" / key


def result_path(out: Path, name: str) -> Path:
    return out / "results" / f"{name.replace('@', '+')}.json"


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


# --- download -------------------------------------------------------------------

def download(keys: list[str]) -> None:
    os.environ["HF_HOME"] = str(BENCH / "models" / "hf-home")
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    from huggingface_hub import snapshot_download

    for key in keys:
        spec = MODELS[key]
        if spec["repo"] is None:
            continue
        snapshot_download(spec["repo"], revision=spec["revision"], local_dir=model_dir(key), token=False,
                          ignore_patterns=["tests/*", "assets/*", "fp8_scales.safetensors"])
        size = sum(p.stat().st_size for p in model_dir(key).rglob("*")
                   if p.is_file() and ".cache" not in p.parts)
        print(f"{key}: {size / 1024 ** 3:.2f} GiB", flush=True)


# --- clips ----------------------------------------------------------------------

def target_windows(kit: dict, labels: dict) -> list[dict]:
    """本文を採点できる窓（聞き取れない・本文未確認を除く。発話なしは含む）。"""
    from speech_eval_score import reference_text

    return [w for w in kit["windows"] if w["id"] in labels and reference_text(labels[w["id"]]) is not None]


def cut_clips(kit_dir: Path, labels_path: Path, out: Path) -> int:
    from speech_eval_kit import load_kit
    from speech_eval_score import load_labels

    kit = load_kit(kit_dir)
    windows = target_windows(kit, load_labels(labels_path))
    sources = {c["id"]: c for r in kit["recordings"].values() for c in r["clips"]}
    (out / "clips").mkdir(parents=True, exist_ok=True)
    for window in windows:
        clip = sources[window["clip"]]
        path = Path(clip["audio"])
        if not path.is_absolute():
            path = kit_dir / path
        with wave.open(str(path), "rb") as source:
            rate = source.getframerate()
            if (rate, source.getnchannels(), source.getsampwidth()) != (16000, 1, 2):
                raise SystemExit(f"16kHz・モノラル・16bit ではありません: {window['clip']}")
            first = max(0, window["start_ms"] - clip["start_ms"] - PAD_MS) * rate // 1000
            last = min(source.getnframes(), (window["end_ms"] - clip["start_ms"] + PAD_MS) * rate // 1000)
            source.setpos(first)
            frames = source.readframes(last - first)
        with wave.open(str(out / "clips" / f"{window['id']}.wav"), "wb") as target:
            target.setnchannels(1)
            target.setsampwidth(2)
            target.setframerate(rate)
            target.writeframes(frames)
    return len(windows)


def read_wave(path: Path):
    import numpy as np

    with wave.open(str(path), "rb") as source:
        data = source.readframes(source.getnframes())
    return np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0


# --- run ------------------------------------------------------------------------

def gpu_used_mib() -> int:
    output = subprocess.run(
        ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
        capture_output=True, text=True, check=True).stdout
    return int(output.splitlines()[0])


def product_speech_busy() -> bool:
    """製品の音声字幕の子プロセスがあれば GPU を使い始めている可能性がある。"""
    command = ("@(Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and "
               "$_.CommandLine -like '*live_recorder_windows.speech_worker*' }).Count")
    output = subprocess.run(["powershell", "-NoProfile", "-Command", command],
                            capture_output=True, text=True, check=True).stdout
    return int(output.strip() or 0) > 0


class VramPeak:
    """他のアプリも含む GPU 全体の使用量を定期的に読み、読み込み前からの増分の最大を測る。"""

    def __init__(self) -> None:
        self.base = gpu_used_mib()
        self.peak = self.base
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._poll, daemon=True)
        self._thread.start()

    def _poll(self) -> None:
        while not self._stop.wait(0.2):
            self.peak = max(self.peak, gpu_used_mib())

    def close(self) -> int:
        self._stop.set()
        self._thread.join()
        self.peak = max(self.peak, gpu_used_mib())
        return self.peak - self.base


def load_ct2(key: str, options: dict):
    import ctranslate2
    from faster_whisper import WhisperModel

    from live_recorder_windows.speech_worker import _register_cuda_dlls

    _register_cuda_dlls()
    model = WhisperModel(str(model_dir(key)), device="cuda", compute_type="float16", local_files_only=True)
    settings = {
        "language": "ja", "temperature": 0.0, "condition_on_previous_text": False, "vad_filter": False,
        # 区切りを落とすフィルタは切り、モデルの出力をそのまま比べる
        "no_speech_threshold": None, "log_prob_threshold": None, "compression_ratio_threshold": None,
        **GREEDY, **MODELS[key].get("options", {}), **options,
    }

    def transcribe(audio) -> str:
        ctranslate2.set_random_seed(1)  # 温度の切り替えが起きても同じ結果にする
        segments, _info = model.transcribe(audio, **settings)
        return "".join(segment.text for segment in segments).strip()

    return transcribe, settings


def load_qwen(key: str, options: dict):
    import torch
    from qwen_asr import Qwen3ASRModel

    settings = {"language": "Japanese", "max_new_tokens": 256, "dtype": "bfloat16", **options}
    model = Qwen3ASRModel.from_pretrained(
        str(model_dir(key)), dtype=torch.bfloat16, device_map="cuda:0",
        max_new_tokens=settings["max_new_tokens"], local_files_only=True)
    generation = model.model.generation_config
    generation.do_sample, generation.num_beams = False, 1

    def transcribe(audio) -> str:
        return model.transcribe(audio=(audio, 16000), language=settings["language"])[0].text.strip()

    return transcribe, {**settings, "beam_size": 1}


def load_cohere(key: str, options: dict):
    import torch
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    settings = {"language": "ja", "transcript_mode": "verbatim", "max_new_tokens": 256, **options}
    processor = AutoProcessor.from_pretrained(str(model_dir(key)), local_files_only=True)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(
        # Hub の追加GPUコード（kernels）は取得せず、transformers 本体の実装で動かす
        str(model_dir(key)), dtype=torch.bfloat16, device_map="cuda:0", local_files_only=True, use_kernels=False)

    def transcribe(audio) -> str:
        inputs = processor.apply_transcription_request(
            audio, language=settings["language"], transcript_mode=settings["transcript_mode"])
        chunks = inputs.get("audio_chunk_index")
        inputs = inputs.to(model.device, dtype=model.dtype)
        with torch.inference_mode():
            output = model.generate(**inputs, do_sample=False, num_beams=1,
                                    max_new_tokens=settings["max_new_tokens"])
        return processor.decode(output, skip_special_tokens=True, audio_chunk_index=chunks)[0].strip()

    return transcribe, {**settings, "beam_size": 1, "dtype": "bfloat16"}


def run_model(name: str, out: Path) -> dict:
    key, options = variant(name)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HOME"] = str(BENCH / "models" / "hf-home")
    clips = sorted((out / "clips").glob("*.wav"))
    if not clips:
        raise SystemExit("先に clips を実行してください")
    if product_speech_busy():
        raise SystemExit("製品の音声字幕が実行中です。終わってから実行してください")
    vram = VramPeak()
    started = time.perf_counter()
    transcribe, settings = {"ct2": load_ct2, "qwen": load_qwen, "cohere": load_cohere}[
        MODELS[key]["backend"]](key, options)
    load_seconds = time.perf_counter() - started
    transcribe(read_wave(clips[0]))  # 初回だけの準備時間を速度に含めない
    results, audio_seconds, spent = {}, 0.0, 0.0
    for path in clips:
        audio = read_wave(path)
        begin = time.perf_counter()
        text = transcribe(audio)
        elapsed = time.perf_counter() - begin
        audio_seconds += len(audio) / 16000
        spent += elapsed
        results[path.stem] = {"text": text, "seconds": round(elapsed, 3)}
    summary = {
        "name": name, "settings": settings, "windows": len(results), "load_seconds": round(load_seconds, 1),
        "audio_seconds": round(audio_seconds, 1), "process_seconds": round(spent, 1),
        "seconds_per_audio_second": round(spent / audio_seconds, 4), "peak_vram_mib": vram.close(),
    }
    write_json(result_path(out, name), {"meta": summary, "results": results})
    return summary


# --- 読み（カタカナ） -------------------------------------------------------------

_VOWELS = {
    "ア": "アァカガサザタダナハバパマヤャラワヮ", "イ": "イィキギシジチヂニヒビピミリヰ",
    "ウ": "ウゥクグスズツヅヌフブプムユュルヴ", "エ": "エェケゲセゼテデネヘベペメレヱ",
    "オ": "オォコゴソゾトドノホボポモヨョロヲ",
}
_VOWEL_OF = {char: vowel for vowel, chars in _VOWELS.items() for char in chars}


def canonical_kana(text: str) -> str:
    """表記の違いだけになりやすい読みをそろえる（長音・ヲ・ヂ・ヅ・オウ・エイ）。"""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in text)
    text = text.translate(str.maketrans("ヲヂヅ", "オジズ"))
    result: list[str] = []
    for char in text:
        previous = _VOWEL_OF.get(result[-1]) if result else None
        if previous and (char == "ー" or (previous, char) in (("オ", "ウ"), ("エ", "イ"))):
            char = previous
        result.append(char)
    return "".join(result)


def kanji_number(digits: str) -> str:
    """算用数字を漢数字にして、「12」と「十二」の書き分けを読みの差にしない。"""
    names = "〇一二三四五六七八九"
    if len(digits) > 12 or (len(digits) > 1 and digits[0] == "0"):
        return "".join(names[int(d)] for d in digits)
    value, parts = int(digits), []
    if not value:
        return "ゼロ"
    for unit in ("", "万", "億"):
        value, group = divmod(value, 10000)
        text = "".join(
            (names[n] if n > 1 or not place else "") + place
            for n, place in ((group // 10 ** i % 10, p) for i, p in ((3, "千"), (2, "百"), (1, "十"), (0, ""))) if n)
        if text:
            parts.append(text + unit)
    return "".join(reversed(parts))


def kana_reader():
    """MeCab（unidic-lite）の発音形でカタカナにする関数を返す。辞書にない語は表層のまま。"""
    # `score`・`review` は製品の .venv で動かし、辞書だけを評価用の環境から読む
    sys.path.append(str(BENCH / ".venv-tf" / "Lib" / "site-packages"))
    import fugashi
    import unidic_lite

    tagger = fugashi.Tagger(f'-d "{unidic_lite.DICDIR}"')

    def read(text: str) -> str:
        parts = []
        folded = unicodedata.normalize("NFKC", text)
        for word in tagger(re.sub(r"[0-9]+", lambda m: kanji_number(m.group()), folded)):
            sound = getattr(word.feature, "pron", None)
            parts.append(sound if sound and sound != "*" else word.surface)
        return canonical_kana("".join(parts))

    return read


# --- score ----------------------------------------------------------------------

def window_values(reference: str, hypothesis: str, reader) -> dict[str, tuple[float, float]]:
    """指標名→(分子, 分母)。reference・hypothesis は正規化前の本文。"""
    from speech_eval_kit import normalize
    from speech_eval_score import edit_counts

    plain_ref, plain_hyp = normalize(reference), normalize(hypothesis)
    values: dict[str, tuple[float, float]] = {}
    for prefix, ref, hyp in (("", plain_ref, plain_hyp),
                             ("reading_", normalize(reader(reference)), normalize(reader(hypothesis)))):
        substitutions, insertions, deletions = edit_counts(ref, hyp)
        values[f"{prefix}cer"] = (substitutions + insertions + deletions, len(ref))
        values[f"{prefix}insertion_rate"] = (insertions, len(ref))
        values[f"{prefix}deletion_rate"] = (deletions, len(ref))
    if plain_ref:
        values["missed_window_rate"] = (int(not plain_hyp), 1)
    else:
        values["hallucinated_window_rate"] = (int(bool(plain_hyp)), 1)
    return values


def load_results(out: Path) -> dict[str, dict]:
    loaded = {}
    for path in sorted((out / "results").glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        loaded[payload["meta"]["name"]] = payload
    return loaded


def score_results(
    windows: list[dict], labels: dict, results: dict[str, dict], reader, *,
    baseline: str = BASELINE, replicates: int = 2000, seed: int = 1,
) -> dict:
    """録画の分割ごとに、基準モデルと同じ窓どうしの差と95%区間を出す（本文は出力しない）。"""
    from speech_eval_score import compare_ratios, reference_text

    if baseline not in results:
        raise ValueError(f"基準の結果がありません: {baseline}")
    tables: dict[str, dict] = {}
    for name, payload in results.items():
        rows = payload["results"]
        missing = [w["id"] for w in windows if w["id"] not in rows]
        if missing:
            raise ValueError(f"{name} に認識結果のない窓があります: {len(missing)}件")
        tables[name] = {}
        for window in windows:
            label = labels[window["id"]]
            reference = "" if reference_text(label) == "" else label["text"]
            tables[name][window["id"]] = window_values(reference, rows[window["id"]]["text"], reader)
    report: dict = {"baseline": baseline, "splits": {}}
    for split in ("dev", "final"):
        selected = [w for w in windows if w["split"] == split]
        if not selected:
            continue
        spoken = [w for w in selected if reference_text(labels[w["id"]]) != ""]
        entry: dict = {"windows": len(selected), "no_speech_windows": len(selected) - len(spoken)}
        # models が主の比較。他は、発話なし窓の定型句や繰り返し暴走が結論を左右していないかの確認
        views = [("models", selected, baseline), ("speech_only", spoken, baseline)]
        if SAFEGUARD in results:
            views += [("vs_product_decode", selected, SAFEGUARD),
                      ("speech_only_vs_product_decode", spoken, SAFEGUARD)]
        for view, chosen, base in views:
            entry[view] = {}
            for name in results:
                names = [base, name] if name != base else [base]
                entry[view][name] = compare_ratios(
                    chosen, [tables[n] for n in names], names, replicates=replicates, seed=seed)
        report["splits"][split] = entry
    report["runs"] = {name: payload["meta"] for name, payload in results.items()}
    return report


# --- review ---------------------------------------------------------------------

def disagreements(windows: list[dict], labels: dict, results: dict, models: list[str], reader) -> list[dict]:
    """製品設定の large-v3 と読みが食い違った窓。どの指標で差が出たかを、窓ごとの誤り数で示す。

    調整用の録画を先に、誤り数の差が大きい順に並べる。
    """
    from speech_eval_kit import normalize
    from speech_eval_score import reference_text

    rows = []
    for window in windows:
        key = window["id"]
        reference = "" if reference_text(labels[key]) == "" else labels[key]["text"]
        base_text = results[SAFEGUARD]["results"][key]["text"]
        base = window_values(reference, base_text, reader)
        for model in models:
            text = results[model]["results"][key]["text"]
            if normalize(reader(text)) == normalize(reader(base_text)):
                continue
            other = window_values(reference, text, reader)
            rows.append({
                "window": key, "split": window["split"], "model": model,
                "baseline_cer_errors": base["cer"][0], "model_cer_errors": other["cer"][0],
                "baseline_reading_errors": base["reading_cer"][0], "model_reading_errors": other["reading_cer"][0],
                "reference_chars": base["cer"][1],
            })
    rows.sort(key=lambda r: (r["split"] != "dev", -abs(r["model_reading_errors"] - r["baseline_reading_errors"])))
    return rows


_PAGE = """<!doctype html>
<html lang="ja"><meta charset="utf-8"><title>認識結果の聞き直し</title>
<style>body{font-family:sans-serif;max-width:760px;margin:24px auto;padding:0 12px}
section{border:1px solid #ccc;border-radius:8px;padding:12px;margin:12px 0}
audio{width:100%}p{margin:6px 0}label{margin-right:14px}button{padding:8px 16px}</style>
<h1>認識結果の聞き直し</h1>
<p>音声を聞き、実際の発話に近い方を選びます。AとBがどのモデルかは窓ごとに入れ替わります。
選び終えたら「判定を保存」を押してください（途中の選択はこのブラウザに残ります）。</p>
<p><button id="save">判定を保存</button> <span id="count"></span></p>
<div id="list"></div>
<script>
const items = __ITEMS__;
const store = "asr-bench-review";
const answers = JSON.parse(localStorage.getItem(store) || "{}");
const choices = [["A","Aが近い"],["B","Bが近い"],["same","同じ程度"],["neither","どちらも違う"],["unclear","聞き取れない"]];
const list = document.getElementById("list");
const count = () => document.getElementById("count").textContent =
  items.filter(i => answers[i.key]).length + " / " + items.length + " 件";
items.forEach((item, index) => {
  const box = document.createElement("section");
  const add = (tag, text) => { const e = document.createElement(tag); e.textContent = text; box.appendChild(e); return e; };
  add("h2", (index + 1) + ". " + item.window);
  const audio = add("audio", ""); audio.controls = true; audio.preload = "none"; audio.src = item.audio;
  add("p", "A: " + (item.a || "（出力なし）"));
  add("p", "B: " + (item.b || "（出力なし）"));
  const row = add("p", "");
  choices.forEach(([value, caption]) => {
    const label = document.createElement("label");
    const input = document.createElement("input");
    input.type = "radio"; input.name = item.key; input.checked = answers[item.key] === value;
    input.onchange = () => { answers[item.key] = value; localStorage.setItem(store, JSON.stringify(answers)); count(); };
    label.append(input, " " + caption); row.appendChild(label);
  });
  list.appendChild(box);
});
document.getElementById("save").onclick = () => {
  const rows = items.map(i => ({window: i.window, model: i.model, a_is: i.aIs, choice: answers[i.key] || null}));
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([JSON.stringify(rows, null, 2)], {type: "application/json"}));
  link.download = "asr-review.json"; link.click();
};
count();
</script></html>
"""


def previous_assignments(path: Path) -> dict[str, str]:
    """作り直し前のページで「A」だったモデル。ブラウザに残る判定の意味を変えないために引き継ぐ。"""
    if not path.is_file():
        return {}
    found = re.search(r"^const items = (.*);$", path.read_text(encoding="utf-8"), re.MULTILINE)
    return {item["key"]: item["aIs"] for item in json.loads(found.group(1))} if found else {}


def review_page(rows: list[dict], results: dict, previous: dict[str, str] | None = None, seed: int = 1) -> str:
    items = []
    for row in rows:
        key = f"{row['window']}|{row['model']}"
        pair = [SAFEGUARD, row["model"]]
        random.Random(f"{seed}|{key}").shuffle(pair)  # 件数や並びが変わっても割り当ては同じ
        if (previous or {}).get(key) == pair[1]:
            pair.reverse()
        items.append({
            "key": key, "window": row["window"], "model": row["model"],
            "audio": f"clips/{row['window']}.wav", "aIs": pair[0],
            "a": results[pair[0]]["results"][row["window"]]["text"],
            "b": results[pair[1]]["results"][row["window"]]["text"],
        })
    data = json.dumps(items, ensure_ascii=False).replace("<", "\\u003c")
    return _PAGE.replace("__ITEMS__", data)


def tally_review(path: Path) -> dict:
    """保存した判定を、モデルごとに基準との勝ち負けへ数え直す。"""
    totals: dict[str, dict[str, int]] = {}
    for row in json.loads(path.read_text(encoding="utf-8-sig")):
        counts = totals.setdefault(row["model"], dict.fromkeys(
            ("model_better", "baseline_better", "same", "neither", "unclear", "unanswered"), 0))
        choice = row["choice"]
        if choice in ("A", "B"):
            chosen = row["a_is"] if choice == "A" else next(
                m for m in (SAFEGUARD, row["model"]) if m != row["a_is"])
            counts["model_better" if chosen == row["model"] else "baseline_better"] += 1
        else:
            counts[choice or "unanswered"] += 1
    return totals


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("download").add_argument("models", nargs="+", choices=list(MODELS))
    commands.add_parser("clips")
    commands.add_parser("run").add_argument("models", nargs="+", choices=[*MODELS, *VARIANTS])
    commands.add_parser("score")
    review = commands.add_parser("review")
    review.add_argument("models", nargs="+", choices=[*MODELS, *VARIANTS])
    review.add_argument("--split", choices=("dev", "final", "all"), default="all")
    commands.add_parser("tally").add_argument("answers", type=Path)
    for sub in commands.choices.values():
        sub.add_argument("--out", type=Path, default=BENCH)
        sub.add_argument("--kit", type=Path, default=KIT)
    args = parser.parse_args(argv)

    if args.command == "download":
        download(args.models)
        return 0
    if args.command == "run":
        if len(args.models) == 1:
            print(json.dumps(run_model(args.models[0], args.out), ensure_ascii=False), flush=True)
            return 0
        # 前のモデルの GPU メモリが残ると VRAM を測れないので、モデルごとに別プロセスにする
        for name in args.models:
            subprocess.run([sys.executable, __file__, "run", name, "--out", str(args.out)], check=True)
        return 0
    if args.command == "tally":
        print(json.dumps(tally_review(args.answers), ensure_ascii=False, indent=2))
        return 0
    labels_path = args.kit / "labels.json"
    if args.command == "clips":
        print(f"{cut_clips(args.kit, labels_path, args.out)} 窓を切り出しました")
        return 0

    from speech_eval_kit import load_kit
    from speech_eval_score import load_labels

    labels = load_labels(labels_path)
    windows = target_windows(load_kit(args.kit), labels)
    results = load_results(args.out)
    if args.command == "score":
        report = score_results(windows, labels, results, kana_reader())
        write_json(args.out / "score.json", report)
        print(f"{args.out / 'score.json'} を書きました")
        return 0
    if args.split != "all":
        windows = [w for w in windows if w["split"] == args.split]
    rows = disagreements(windows, labels, results, args.models, kana_reader())
    write_json(args.out / "review.json", rows)
    page = args.out / "review.html"
    page.write_text(review_page(rows, results, previous_assignments(page)), encoding="utf-8")
    print(f"{len(rows)} 件を {html.escape(str(page))} に書きました")
    return 0


if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]
    raise SystemExit(main())
