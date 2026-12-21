// 録画の字幕（読む／仕上げる）：発話の試聴、参照サンプルと声の登録の選択、コメントの時刻補正、
// 拡張ASS の作成・削除、声の候補・混線・登録、SRT の出力・削除。動画の再生は置かない（2026-12-17 利用者判断）。
// 意味は旧 app.js の字幕ビューワーを移したもの。API は変えない。
import * as back from "../components/back.js";
import * as filters from "../components/filters.js";
import { api, errorText, toast, unclear } from "../core/actions.js";
import { confirmAction, openDialog } from "../core/interaction.js";
import * as regions from "../core/regions.js";
import { jobs } from "./recording.js";

const $ = (sel, scope = document) => scope.querySelector(sel);
const $$ = (sel, scope = document) => [...scope.querySelectorAll(sel)];
const root = $("[data-tl]");
const step = root?.dataset.step || "";
const reread = (names = ["speech", "history"]) => regions.mark(names);
const setText = (el, text) => { if (el && el.textContent !== text) el.textContent = text; };
const store = {
  get(key) { try { return sessionStorage.getItem(key); } catch { return null; } },
  set(key, value) { try { if (value == null) sessionStorage.removeItem(key); else sessionStorage.setItem(key, value); } catch { /* 保存できなくても続ける */ } },
};
const parse = (raw, fallback) => { try { const v = JSON.parse(raw); return v ?? fallback; } catch { return fallback; } };
const notice = (name, text) => { const el = $(`[data-notice="${name}"]`); if (el) el.textContent = text || ""; };

// ---------- 区間の値（状態の印の領域にある data-tl-meta） ----------
function meta() {
  const m = $("[data-tl-meta]");
  if (!m) return null;
  const d = m.dataset;
  const profile = $("[data-voice-profile]");
  return {
    segmentId: d.segmentId, sessionId: d.sessionId, generation: d.speechGeneration || "",
    savedOffset: Number(d.savedOffset), savedShifts: d.savedUseShifts === "1", canSave: d.canSave === "1",
    published: d.extPublished === "1", canGenerate: d.extCanGenerate === "1", sessionActive: d.extSessionActive === "1",
    cannotReason: d.extCannotReason || "", protectedComplete: d.extProtectedComplete === "1", recommendAll: d.extRecommendAll === "1",
    profileId: profile?.dataset.voiceProfile || "", profileName: profile?.dataset.voiceName || "",
    segments: new Map(parse(d.sampleSegments, []).map((s) => [s.id, { no: s.segment_no, generation: s.generation }])),
    restoreItems: parse(d.restoreSamples, []), restoreAuto: d.restoreAuto === "1",
    restoreStale: (d.restoreStale || "").split(",").filter(Boolean).map(Number),
  };
}

// ---------- 発話の試聴（プレイヤーは部分更新の外に1つ。区間＋cue＋字幕世代で探し直す） ----------
const player = $("[data-speech-player]");
const live = $("[data-speech-live]");
let playing = null;
const speechKey = (b) => `${b.dataset.speechPreview}|${b.dataset.extEvent ? `e:${b.dataset.extEvent}` : b.dataset.cue}|${b.dataset.gen}`;
const heardKey = (seg, gen) => `lr:voice-heard:${seg}:${gen}`;
const heard = (seg, gen) => new Set(parse(store.get(heardKey(seg, gen)), []));
function announce(text) { if (!live) return; live.textContent = ""; requestAnimationFrame(() => { live.textContent = text; }); }
function paintSpeech() {
  let found = false;
  for (const b of $$("[data-speech-preview]")) {
    const on = playing !== null && speechKey(b) === playing.key;
    found ||= on;
    b.setAttribute("aria-pressed", on ? "true" : "false");
    b.title = on ? "停止" : "試聴";
    $("use", b)?.setAttribute("href", on ? "#i-stop" : "#i-play");
    b.closest(".lr")?.classList.toggle("is-playing", on);
  }
  return found;
}
function stopSpeech(say = false) {
  const was = playing !== null;
  playing = null;
  if (player) { player.pause(); player.removeAttribute("src"); player.load(); }
  paintSpeech();
  if (say && was) announce("発話の試聴を停止しました");
}
async function speechError(entry) {
  if (!entry || entry.reported) return;
  entry.reported = true;
  if (playing === entry) { playing = null; paintSpeech(); }
  // 音声要素は失敗理由を返さないため、同じ URL を JSON で読み直して理由を出す。
  let message = "試聴用の音声を再生できませんでした";
  try {
    const r = await fetch(entry.url, { cache: "no-store", headers: { Accept: "application/json" } });
    if (!r.ok) message = (await r.json().catch(() => null))?.error?.message || message;
  } catch { /* 既定の文言 */ }
  toast(message, true);
}
async function playSpeech(b) {
  const seg = encodeURIComponent(b.dataset.speechPreview);
  const path = b.dataset.extEvent ? `ass/events/${encodeURIComponent(b.dataset.extEvent)}` : `speech-cues/${encodeURIComponent(b.dataset.cue)}`;
  const entry = {
    key: speechKey(b), gen: b.dataset.gen, segment: b.dataset.speechPreview, reported: false,
    cue: b.dataset.extEvent ? 0 : Number(b.dataset.cue),
    url: `/api/v1/segments/${seg}/${path}/preview?${new URLSearchParams({ generation: b.dataset.gen })}`,
  };
  playing = entry;
  player.src = entry.url;
  paintSpeech();
  try { await player.play(); } catch (error) {
    if (playing !== entry || error?.name === "AbortError") return;
    if (error?.name === "NotAllowedError") { playing = null; paintSpeech(); toast("ブラウザが音声の再生を許可しませんでした", true); } else speechError(entry);
  }
}
function speech() {
  if (!player) return;
  player.addEventListener("playing", () => {
    if (!playing) return;
    if (playing.cue) {
      const h = heard(playing.segment, playing.gen);
      if (!h.has(playing.cue)) { h.add(playing.cue); store.set(heardKey(playing.segment, playing.gen), JSON.stringify([...h])); syncSamples(); }
    }
    announce("発話の試聴を再生しています");
  });
  player.addEventListener("ended", () => { playing = null; paintSpeech(); announce("発話の試聴が終わりました"); });
  player.addEventListener("error", () => { if (playing && player.getAttribute("src") === playing.url) speechError(playing); });
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-speech-preview]");
    if (!b) return;
    if (playing?.key === speechKey(b)) stopSpeech(true); else playSpeech(b);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.defaultPrevented || !playing || $("dialog[open]")) return;
    e.preventDefault();
    stopSpeech(true);
  });
}

// ---------- 参照サンプル（録画全体で1つ）と声の登録（区間ごと）の選択 ----------
const MAX = 20, REC_MIN = 3, REC_MAX = 5, REC_MIN_MS = 10_000, REC_MAX_MS = 60_000, SCALE_MS = 80_000;
const use = step === "voice" ? "voice" : "ass";
const assKey = (m) => `lr:extended-ass-samples:session:${m.sessionId}`;
const clearedKey = (m) => `lr:extended-ass-samples-cleared:session:${m.sessionId}`;
const voiceKey = (m) => `lr:voice-selection:${m.segmentId}`;
const bySample = (a, b) => (a.segment_no - b.segment_no) || (a.cue_id - b.cue_id);
const cap = (items) => items.filter((i) => i && Number.isInteger(i.cue_id) && i.cue_id >= 1).sort(bySample).slice(0, MAX);
const names = (nos) => [...new Set(nos)].sort((a, b) => a - b).map((n) => `区間${n}`).join("・");
let resetNote = "";
let submitting = false;

function assSamples(m) {
  const current = (i) => Boolean(i?.generation) && m.segments.get(i.segment_id)?.generation === i.generation;
  const stored = parse(store.get(assKey(m)), null);
  if (!stored || !Array.isArray(stored.items)) {
    // 未編集の間は公開版の選択に従い、下書きとして保存しない。
    if (store.get(clearedKey(m)) === "1") return [];
    if (m.restoreStale.length) resetNote = `音声字幕の世代が変わったため、${names(m.restoreStale)}のサンプルは引き継いでいません。選び直してください。`;
    return cap(m.restoreItems.filter(current));
  }
  const kept = stored.items.filter(current);
  if (kept.length !== stored.items.length) {
    store.set(assKey(m), JSON.stringify({ items: kept }));
    resetNote = `音声字幕の世代が変わったため、${names(stored.items.filter((i) => !current(i)).map((i) => i.segment_no))}の選択を外しました。選び直してください。`;
  }
  return cap(kept);
}
function voiceSamples(m) {
  const stored = parse(store.get(voiceKey(m)), null);
  if (!stored || !Array.isArray(stored.items)) return [];
  if (!m.generation || stored.generation !== m.generation) { store.set(voiceKey(m), null); resetNote = "音声字幕の世代が変わったため、登録に使う選択を外しました。選び直してください。"; return []; }
  if (stored.profileId !== m.profileId) { store.set(voiceKey(m), null); resetNote = "登録先の配信者が変わったため、登録に使う選択を外しました。選び直してください。"; return []; }
  return cap(stored.items);
}
function save(m, kind, items) {
  if (kind === "voice") { store.set(voiceKey(m), items.length ? JSON.stringify({ generation: m.generation, profileId: m.profileId, items }) : null); return; }
  store.set(assKey(m), items.length ? JSON.stringify({ items }) : null);
  store.set(clearedKey(m), items.length ? null : "1");
}
const current = (m) => (use === "voice" ? voiceSamples(m) : assSamples(m));
const fmtSec = (ms) => { const s = Math.max(0, Number(ms || 0)) / 1000; return s >= 10 ? s.toFixed(1) : s.toFixed(2); };

function voiceMarks(m) {
  const box = $("[data-voice-segment]");
  const ok = box && m.generation && box.dataset.voiceGen === m.generation;
  return {
    blocked: new Map(ok ? (box.dataset.voiceBlocked || "").split(",").filter(Boolean).map((p) => p.split(":").map(Number)) : []),
    suspect: new Map(ok ? Object.entries(parse(box.dataset.voiceSuspect, {})).map(([k, v]) => [Number(k), v]) : []),
    registered: new Set(ok ? (box.dataset.voiceRegistered || "").split(",").filter(Boolean).map(Number) : []),
    ok: Boolean(ok),
  };
}
function registerTargets(m, items) {
  const marks = voiceMarks(m);
  if (!marks.ok) return [];
  const h = heard(m.segmentId, m.generation);
  return items.map((i) => i.cue_id).filter((id) => h.has(id) && !marks.registered.has(id) && !marks.blocked.has(id));
}
function tag(text, tone = "") { const s = document.createElement("span"); s.className = `tag${tone ? ` ${tone}` : ""}`; s.textContent = text; return s; }
function iconButton(icon, label, data) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "btn sm ic";
  b.setAttribute("aria-label", label);
  b.title = label.split(" ")[0];
  Object.assign(b.dataset, data);
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "ic");
  svg.setAttribute("aria-hidden", "true");
  const u = document.createElementNS("http://www.w3.org/2000/svg", "use");
  u.setAttribute("href", `#i-${icon}`);
  svg.append(u);
  b.append(svg);
  return b;
}
function sampleItem(item, m, marks) {
  const li = document.createElement("li");
  li.className = "sm2";
  const name = use === "ass" ? `区間${item.segment_no} cue#${item.cue_id}` : `cue#${item.cue_id}`;
  const play = iconButton("play", `${name} を試聴`, { speechPreview: item.segment_id, cue: String(item.cue_id), gen: item.generation });
  play.setAttribute("aria-pressed", "false");
  const tx = document.createElement("span");
  tx.className = "tx";
  const code = document.createElement("code");
  code.textContent = name;
  tx.append(code, ` ${item.excerpt || ""}`);
  if (use === "ass") tx.append(tag(item.segment_id === m.segmentId && marks.auto.has(item.cue_id) ? "自動" : "手動"));
  if (item.overlaps) tx.append(tag("他発話と重複", "w"));
  if (item.short) tx.append(tag("極短"));
  const issue = marks.issues.get(`${item.segment_id}:${item.cue_id}`);
  if (issue) tx.append(tag(issue, "w"));
  if (use === "voice") {
    if (marks.blocked.has(item.cue_id)) tx.append(tag(`登録時の実測：声の混線（${marks.blocked.get(item.cue_id)}%）`, "w"));
    if (marks.suspect.has(item.cue_id)) tx.append(tag(marks.suspect.get(item.cue_id), "w"));
    if (marks.registered.has(item.cue_id)) tx.append(tag("登録済み"));
    tx.append(tag(marks.heard.has(item.cue_id) ? "試聴済み" : "未試聴", marks.heard.has(item.cue_id) ? "a" : ""));
  }
  const len = document.createElement("span");
  len.className = "num muted";
  len.title = `${item.start_label}〜${item.end_label}`;
  len.textContent = `${fmtSec(item.duration_ms)}秒`;
  const remove = iconButton("x", `${name} を外す`, { sampleRemove: String(item.cue_id), seg: item.segment_id });
  li.append(play, tx, len, remove);
  return li;
}
let lastSig = "";
function syncSamples() {
  const m = meta();
  if (!m || !$("[data-sample-panel]")) { paintSpeech(); return; }
  const items = current(m);
  const marks = {
    ...voiceMarks(m), heard: heard(m.segmentId, m.generation),
    auto: new Set(m.restoreAuto ? m.restoreItems.filter((i) => i.segment_id === m.segmentId && i.generation === m.generation).map((i) => i.cue_id) : []),
    issues: new Map($$("[data-sample-issue]").map((n) => [n.dataset.sampleIssue, n.dataset.issueLabel])),
  };
  const here = new Set(items.filter((i) => i.segment_id === m.segmentId).map((i) => i.cue_id));
  const sig = JSON.stringify([use, m.generation, items.map((i) => [i.segment_id, i.cue_id, i.generation]), [...marks.blocked], [...marks.suspect], [...marks.registered], [...marks.heard], [...marks.auto], [...marks.issues]]);
  const list = $(`[data-sample-list="${use}"]`);
  if (list && sig !== lastSig) {
    lastSig = sig;
    list.replaceChildren(...items.map((i) => sampleItem(i, m, marks)));
  }
  const empty = $("[data-sample-empty]");
  if (empty) empty.hidden = items.length > 0;
  const warn = $("[data-sample-warn]");
  if (warn) { warn.hidden = !resetNote; setText(warn, resetNote); }
  if (use === "ass") {
    const total = items.reduce((s, i) => s + (Number(i.duration_ms) || 0), 0);
    setText($("[data-sample-count]"), `${items.length} / ${MAX}`);
    setText($("[data-sample-seconds]"), items.length ? fmtSec(total) : "0");
    const fill = $("[data-meter-fill]");
    if (fill) {
      fill.style.width = `${Math.min(100, (total / SCALE_MS) * 100).toFixed(1)}%`;
      const off = items.length > 0 && (items.length < REC_MIN || items.length > REC_MAX || total < REC_MIN_MS || total > REC_MAX_MS);
      fill.style.background = off ? "var(--warn)" : "";
    }
    const draft = $("[data-auto-draft]");
    if (draft) draft.hidden = !marks.auto.size || (marks.auto.size === here.size && [...marks.auto].every((id) => here.has(id)) && items.length === here.size);
    const wrap = $("[data-overwrite-wrap]");
    if (wrap) { wrap.hidden = !m.protectedComplete; if (!m.protectedComplete) $("input", wrap).checked = false; }
    for (const b of $$("[data-generate-extended-ass]")) {
      b.disabled = submitting || !m.canGenerate || !m.generation || !items.length;
      b.hidden = m.sessionActive;
      if (b.hasAttribute("data-all-segments") || $$("[data-generate-extended-ass]").length > 1) b.classList.toggle("pri", b.hasAttribute("data-all-segments") === m.recommendAll);
    }
    const cancel = $("[data-cancel-extended-ass]");
    if (cancel) cancel.hidden = !m.sessionActive;
    const reason = $("[data-cannot-reason]");
    if (reason) { reason.hidden = m.canGenerate || !m.cannotReason; setText(reason, m.canGenerate ? "" : m.cannotReason); }
  } else {
    setText($("[data-voice-count]"), `${items.length}件`);
    const reg = $("[data-voice-register]");
    if (reg) {
      const n = registerTargets(m, items).length;
      // 外部動画の区間からは声を登録できない（初版の対象外）。理由は声の登録の先頭に示し、ボタンは出さない。
      reg.hidden = !m.generation || !m.profileId || Boolean($("[data-voice-external]"));
      reg.disabled = submitting || n === 0;
      setText(reg, n ? `${n}件を${m.profileName || "配信者"}に登録` : `${m.profileName || "配信者"}に登録`);
    }
  }
  for (const b of $$("[data-sample-clear]")) b.disabled = submitting || !items.length;
  for (const c of $$("[data-sample-toggle]")) {
    if (c.dataset.tooLong === "1") continue;
    const on = c.dataset.gen === m.generation && (c.matches("input") ? here.has(Number(c.dataset.cue)) : (use === "ass" && here.has(Number(c.dataset.cue))));
    if (c.matches("input")) {
      c.checked = on;
      c.closest(".lr")?.classList.toggle("is-sample", on);
      // 自動生成で別話者と推定された発話は、拡張ASS の参照に選び直すときだけ選べる。
      if (c.hasAttribute("data-override-other")) c.hidden = use !== "ass";
    } else {
      c.setAttribute("aria-pressed", on ? "true" : "false");
      setText(c, on ? "追加済み" : "追加");
    }
  }
  paintSpeech();
}
function selection() {
  document.addEventListener("click", async (e) => {
    const toggle = e.target.closest("[data-sample-toggle]");
    const m = meta();
    if (toggle && m) {
      if (toggle.disabled || toggle.dataset.tooLong === "1") return;
      if (!m.generation || toggle.dataset.gen !== m.generation) { toast("音声字幕の世代が変わりました。画面を読み直してから選び直してください", true); syncSamples(); return; }
      resetNote = "";
      const cid = Number(toggle.dataset.cue);
      const items = current(m);
      const found = items.find((i) => i.segment_id === m.segmentId && i.cue_id === cid);
      const adding = toggle.matches("input") ? toggle.checked : !found;
      if (!adding) { if (found) save(m, use, items.filter((i) => i !== found)); }
      else if (!found) {
        if (items.length >= MAX) { toast(`サンプルは最大 ${MAX} 件まで選べます`, true); syncSamples(); return; }
        const d = toggle.dataset;
        save(m, use, [...items, {
          segment_id: m.segmentId, segment_no: m.segments.get(m.segmentId)?.no ?? 1, generation: m.generation, cue_id: cid,
          start_ms: Number(d.startMs || 0), end_ms: Number(d.endMs || 0), duration_ms: Number(d.durationMs || 0),
          start_label: d.startLabel || "", end_label: d.endLabel || "", overlaps: d.overlaps === "1", short: d.short === "1", excerpt: d.excerpt || "",
        }].sort(bySample));
      }
      syncSamples();
      return;
    }
    const remove = e.target.closest("[data-sample-remove]");
    if (remove && m) {
      resetNote = "";
      save(m, use, current(m).filter((i) => !(i.segment_id === remove.dataset.seg && i.cue_id === Number(remove.dataset.sampleRemove))));
      $(`[data-sample-list="${use}"]`)?.closest("section")?.querySelector("h3")?.setAttribute("tabindex", "-1");
      syncSamples();
      return;
    }
    if (e.target.closest("[data-sample-clear]") && m) { resetNote = ""; save(m, use, []); syncSamples(); return; }
    if (e.target.closest("[data-reset-auto]") && m) {
      if (assSamples(m).length && !await confirmAction({ title: "公開版の自動選択に戻しますか？", text: "この録画で編集中の選択をすべて外し、開いている区間の自動選択に戻します。公開中の拡張ASSは変わりません。", ok: "自動選択に戻す" })) return;
      resetNote = "";
      store.set(assKey(m), null);
      store.set(clearedKey(m), null);
      syncSamples();
      return;
    }
    const gen = e.target.closest("[data-generate-extended-ass]");
    if (gen && m && !gen.disabled) generate(gen, m);
  });
}
async function generate(button, m) {
  const items = assSamples(m);
  if (!items.length || !m.generation) { toast("対象話者のサンプルを1件以上選んでください", true); return; }
  const all = button.hasAttribute("data-all-segments");
  const payload = {
    speech_generation: m.generation,
    samples: items.map((i) => ({ segment_id: i.segment_id, cue_id: i.cue_id, speech_generation: i.generation })),
    allow_partial_overwrite: Boolean(m.protectedComplete && $("[data-allow-partial-overwrite]")?.checked),
  };
  if (all) payload.all_segments = true;
  submitting = true;
  parkFocus();
  syncSamples();
  notice("ext", "");
  try {
    const r = await api("POST", `/api/v1/segments/${encodeURIComponent(m.segmentId)}/ass`, payload);
    if (r.ok) {
      const skipped = (all && r.json?.skipped) || [];
      toast(all ? `拡張ASSの作成を ${(r.json?.queued || []).length} 区間で受け付けました` : "拡張ASSの作成を受け付けました");
      notice("ext", skipped.map((s) => `区間${s.segment_no}は作成しません（${s.reason}）`).join(" / "));
    } else { notice("ext", errorText(r)); toast(errorText(r), true); }
  } catch { notice("ext", "拡張ASSの作成要求を送れませんでした。"); toast("拡張ASSの作成要求を送れませんでした", true); }
  submitting = false;
  syncSamples();
  reread(["speech", "history"]);
}

// ---------- コメントの時刻補正（プレビューは時系列だけを差し替え、保存は期待値つき） ----------
const SYNC_RE = /^-?\d+$/;
let syncDraft = null; // { base, baseShifts }：編集を始めた時点の保存値
let syncCheck = null; // 結果未確認または競合。保存後に同じ区間の状態を取得するまで再送しない。
let syncResultNotice = ""; // 照合後も直前の操作結果と、別タブでも変わる現在値を区別する。
function offsetField() { return $("[data-sync-offset]"); }
function shiftsBox() { return $("[data-use-timeline-shifts]"); }
function readOffset() {
  const raw = (offsetField()?.value || "").trim();
  const v = SYNC_RE.test(raw) ? Number(raw) : NaN;
  return Number.isSafeInteger(v) && v >= -600000 && v <= 600000 ? v : null;
}
function paintDirty() {
  const f = offsetField(), box = shiftsBox();
  const dirty = Boolean(f && (f.value !== f.dataset.base || (box && box.checked !== (box.dataset.baseShifts === "1"))));
  const previewing = new URLSearchParams(location.search).has("sync_offset_ms") || new URLSearchParams(location.search).has("use_timeline_shifts");
  const mark = $("[data-sync-dirty]");
  if (mark) mark.hidden = !dirty && !previewing;
  if (dirty && !syncDraft) syncDraft = { base: Number(f.dataset.base), baseShifts: box ? box.dataset.baseShifts === "1" : null };
  if (!dirty && !previewing) syncDraft = null;
}
// 表示中の領域と一覧の URL に補正のプレビューを載せる（null なら外す）。
function withPreview(url, offset, shifts) {
  const u = new URL(url, location.origin);
  if (offset === null) u.searchParams.delete("sync_offset_ms"); else u.searchParams.set("sync_offset_ms", String(offset));
  if (shifts === null) u.searchParams.delete("use_timeline_shifts"); else u.searchParams.set("use_timeline_shifts", shifts ? "1" : "0");
  return u.pathname + u.search + u.hash;
}
function applyPreview(offset, shifts) {
  for (const el of $$("[data-region]", root)) if (el.dataset.src.startsWith("/partials/timeline/")) el.dataset.src = withPreview(el.dataset.src, offset, shifts);
  const form = $("form.cmd");
  for (const [name, value] of [["sync_offset_ms", offset], ["use_timeline_shifts", shifts === null ? null : (shifts ? "1" : "0")]]) {
    let input = form?.querySelector(`input[name="${name}"]`);
    if (value === null) input?.remove();
    else if (form) { if (!input) { input = document.createElement("input"); input.type = "hidden"; input.name = name; form.append(input); } input.value = String(value); }
  }
  history.replaceState(history.state, "", withPreview(location.pathname + location.search + location.hash, offset, shifts));
}
async function previewOffset(button) {
  const f = offsetField(), box = shiftsBox();
  const offset = readOffset();
  if (offset === null) { toast("時刻補正は -600000〜600000 の整数ミリ秒で指定してください", true); return; }
  const saved = Number(f.dataset.base);
  const savedShifts = box ? box.dataset.baseShifts === "1" : null;
  const shifts = box && box.checked !== savedShifts ? box.checked : null;
  applyPreview(offset === saved ? null : offset, shifts);
  const rows = regions.regionEl("tl-rows");
  if (rows) { const u = new URL(rows.dataset.src, location.origin); u.searchParams.set("page", "1"); rows.dataset.src = u.pathname + u.search; }
  button.disabled = true;
  regions.refresh("tl-rows", "tl-status", "tl-steps");
  setTimeout(() => { button.disabled = false; }, 400);
  paintDirty();
}
async function saveOffset(button) {
  const m = meta(), f = offsetField(), box = shiftsBox();
  const offset = readOffset();
  if (!m || !f || syncCheck || button.disabled || m.segmentId !== $("#sync-form").dataset.sync) return;
  if (offset === null) { toast("時刻補正は -600000〜600000 の整数ミリ秒で指定してください", true); return; }
  const saved = m.savedOffset, savedShifts = box ? m.savedShifts : null;
  syncResultNotice = "";
  if (syncDraft && (syncDraft.base !== saved || (box && syncDraft.baseShifts !== savedShifts))) {
    syncDraft.base = saved;
    if (box) syncDraft.baseShifts = savedShifts;
    notice("sync", `いまの保存値は ${saved} ms${box ? `（時間の飛びの補正：${savedShifts ? "有効" : "無効"}）` : ""} です。この入力で保存するなら、もう一度押してください。`);
    return;
  }
  const payload = { sync_offset_ms: offset, expected_sync_offset_ms: syncDraft?.base ?? saved };
  if (box) { payload.use_timeline_shifts = box.checked; payload.expected_use_timeline_shifts = syncDraft?.baseShifts ?? savedShifts; }
  button.disabled = true;
  button.dataset.actionRunning = "";
  // 保存開始前の応答は、保存後も同じURLで返ることがある。
  if (regions.state.inflight?.dataset.region.startsWith("tl-")) regions.bump();
  let r = null;
  try { r = await api("POST", `/api/v1/segments/${encodeURIComponent(m.segmentId)}/comment-sync`, payload); } catch { /* 下で扱う */ }
  delete button.dataset.actionRunning;
  const confirmed = r?.ok && r.json?.saved === true && r.json.segment_id === m.segmentId &&
    r.json.sync_offset_ms === offset && (!box || r.json.timeline_shift_enabled === payload.use_timeline_shifts);
  if (unclear(r) || (r.ok && !confirmed) || r.status === 409) {
    const conflict = r?.status === 409 ? errorText(r) : "";
    syncCheck = { payload, conflict };
    const message = conflict || "時刻補正の保存結果は未確認です。";
    notice("sync", message + " 現在の保存値を確認しています。");
    reread();
    return;
  }
  button.disabled = !m.canSave;
  if (confirmed) {
    const savedMeta = $("[data-tl-meta]").dataset;
    savedMeta.savedOffset = f.dataset.base = String(offset);
    $("[data-saved-ms]").textContent = offset.toLocaleString("ja-JP");
    if (box) savedMeta.savedUseShifts = box.dataset.baseShifts = payload.use_timeline_shifts ? "1" : "0";
    syncDraft = null;
    notice("sync", "");
    applyPreview(null, null);
    const ex = r.json.excluded, rc = r.json.received_fallback;
    const extra = typeof ex === "number" && typeof rc === "number" && (ex || rc) ? `（範囲外 ${ex} 件、受信時刻 ${rc} 件）` : "";
    if (["failed", "held"].includes(r.json.srt_state) || r.json.sibling_failures?.length) {
      toast(`時刻補正を保存しました${extra}。コメントSRTの再出力が必要です。${r.json.sibling_failures?.length ? "概要で該当区間を確かめてください。" : (r.json.error || "")}`, true);
    } else toast(`時刻補正を保存しました${extra}`);
  } else {
    notice("sync", errorText(r));
    toast(errorText(r), true);
  }
  paintDirty();
  reread(["speech", "history"]);
}
function sync() {
  const form = $("#sync-form");
  if (!form) return;
  regions.onBusy((el) => el.dataset.region.startsWith("tl-") && !!$("[data-save-offset][data-action-running]"));
  form.addEventListener("submit", (e) => e.preventDefault());
  form.addEventListener("input", paintDirty);
  form.addEventListener("change", paintDirty);
  form.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b || b.disabled) return;
    const f = offsetField();
    if (b.dataset.offsetStep) {
      const v = readOffset();
      if (v === null) { toast("時刻補正は -600000〜600000 の整数ミリ秒で指定してください", true); return; }
      f.value = String(Math.max(-600000, Math.min(600000, v + Number(b.dataset.offsetStep))));
      paintDirty();
    } else if (b.hasAttribute("data-offset-reset")) { f.value = "0"; paintDirty(); }
    else if (b.hasAttribute("data-preview-offset")) previewOffset(b);
    else if (b.hasAttribute("data-save-offset")) saveOffset(b);
  });
  // 別のタブなどで保存値が変わったら、未編集なら入力を合わせ、編集中なら知らせる。
  regions.onPatched((name) => {
    if (name !== "tl-status") return;
    const m = meta(), f = offsetField(), box = shiftsBox();
    if (!m || !f || m.segmentId !== form.dataset.sync || !Number.isSafeInteger(m.savedOffset)) return;
    const save = $("[data-save-offset]");
    if (!save || save.hasAttribute("data-action-running")) return;
    save.disabled = !m.canSave;
    const unchanged = String(m.savedOffset) === f.dataset.base && (!box || m.savedShifts === (box.dataset.baseShifts === "1"));
    if (syncCheck) {
      const { payload, conflict } = syncCheck;
      syncCheck = null;
      const matches = payload.sync_offset_ms === m.savedOffset && (!box || payload.use_timeline_shifts === m.savedShifts);
      if (!conflict && matches) {
        // 応答を待つ間の再編集を残し、次回の期待値だけ最新にする。
        syncDraft = null;
        if (readOffset() === m.savedOffset && (!box || box.checked === m.savedShifts)) applyPreview(null, null);
      }
      syncResultNotice = conflict || "直前の保存結果は未確認です。";
    } else if (unchanged) return;
    else if (!syncDraft) {
      f.value = String(m.savedOffset);
      if (box) box.checked = m.savedShifts;
    }
    const current = `${m.savedOffset} ms${box ? `（時間の飛びの補正：${m.savedShifts ? "有効" : "無効"}）` : ""}`;
    if (syncResultNotice) notice("sync", `${syncResultNotice} 現在の保存値は ${current} です。`);
    else if (syncDraft) notice("sync", `保存値が ${current} に変わりました。`);
    f.dataset.base = String(m.savedOffset);
    $("[data-saved-ms]").textContent = m.savedOffset.toLocaleString("ja-JP");
    if (box) box.dataset.baseShifts = m.savedShifts ? "1" : "0";
    paintDirty();
  });
  paintDirty();
}

// ---------- 声の候補・混線・登録 ----------
async function voiceRequest(url, payload, where, timeout) {
  notice(where, "");
  try {
    const r = await api("POST", url, payload, timeout);
    if (r.ok) return r.json || {};
    notice(where, errorText(r));
    toast(errorText(r), true);
  } catch { toast("結果を確認できませんでした。状態を読み直してください", true); }
  return null;
}
function voice() {
  document.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-voice-candidates], [data-voice-overlap], [data-voice-register]");
    if (!b || b.disabled) return;
    const m = meta();
    if (!m?.generation) return;
    if (b.dataset.voiceOverlap || b.dataset.voiceCandidates) {
      const overlap = Boolean(b.dataset.voiceOverlap);
      b.disabled = true;
      const r = await voiceRequest(`/api/v1/segments/${encodeURIComponent(m.segmentId)}/${overlap ? "voice-overlap" : "voice-candidates"}`, { speech_generation: m.generation }, overlap ? "voice" : "ext");
      if (r) { toast(overlap ? "声の混線を調べ始めました" : "候補の抽出を始めました"); reread(["speech"]); } else b.disabled = false;
      return;
    }
    const ids = registerTargets(m, voiceSamples(m));
    if (!ids.length || !m.profileId) return;
    if (!await confirmAction({
      title: "配信者プロファイルに登録しますか？",
      text: `「${m.profileName}」に、試聴した発話 ${ids.length} 件の声の特徴量を保存します。本人の声だけが単独で聞こえることを確かめてください。音声は保存しません。登録は配信者の画面から削除できます。`,
      ok: "確かめて登録する",
    })) return;
    submitting = true;
    parkFocus();
    syncSamples();
    const r = await voiceRequest(`/api/v1/segments/${encodeURIComponent(m.segmentId)}/voice-samples`, { profile_id: m.profileId, speech_generation: m.generation, cue_ids: ids.slice(0, MAX) }, "voice", 600_000);
    submitting = false;
    if (r) {
      const rejected = r.rejected || [];
      toast(`${(r.accepted || []).length} 件を登録しました${rejected.length ? `（${rejected.length} 件は登録できません）` : ""}`, !(r.accepted || []).length);
      notice("voice", rejected.map((x) => `cue#${x.cue_id}は登録していません（${x.reason}）`).join(" / "));
      reread(["speech", "streamers"]);
    }
    syncSamples();
  });
}

// ---------- 拡張ASS の削除・SRT の出力と削除 ----------
function files() {
  const dialog = $("#ext-del-dialog");
  if (dialog) {
    const err = $("#xd-err"), submit = $("#xd-submit");
    document.addEventListener("click", (e) => {
      const b = e.target.closest("[data-delete-extended-ass]");
      if (!b || b.disabled) return;
      dialog.dataset.segment = b.dataset.deleteExtendedAss;
      dialog.dataset.generation = b.dataset.generation;
      err.textContent = "";
      openDialog(dialog, b);
    });
    $("#ext-del-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (submit.disabled) return;
      submit.disabled = true;
      let r = null;
      try { r = await api("DELETE", `/api/v1/segments/${encodeURIComponent(dialog.dataset.segment)}/ass`, { generation: dialog.dataset.generation }); } catch { /* 下で扱う */ }
      submit.disabled = false;
      if (r?.ok) {
        dialog.close("");
        toast(r.json?.standard_restored ? "拡張ASSを削除し、標準ASSを作り直しました" : "拡張ASSを削除しました");
        if (new URLSearchParams(location.search).get("view") === "extended") {
          const u = new URL(location.href); u.searchParams.delete("view"); location.assign(u.pathname + u.search); return;
        }
        reread(["speech", "history"]);
      } else err.textContent = r ? errorText(r) : "拡張ASSの削除要求を送れませんでした。状態を読み直してください";
    });
  }
  document.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-export-srt], [data-delete-srt]");
    if (!b || b.disabled) return;
    const group = b.closest("[data-srt-actions]");
    if (group?.hasAttribute("data-action-running")) return;
    const { segmentId: id, deleteSrt, exportSrt, generation, file, segmentNo } = b.dataset;
    const kind = deleteSrt || exportSrt;
    const label = kind === "comment" ? "コメントSRT" : "音声SRT";
    const output = group && $("[data-export-srt]", group);
    const note = kind === "speech" && output?.disabled ? "保存済みの文字起こしがないため、出し直すには再文字起こしが必要です。" : "次に手動で出力するまで自動では作り直しません。";
    if (deleteSrt) {
      b.closest("details")?.removeAttribute("open");
      if (!await confirmAction({ title: `区間${segmentNo}の${label}を削除しますか？`, text: `「${file}」だけを削除します。元に戻せません。動画・コメント・保存済みの発話・ほかの字幕は残ります。ファイルが既にないときは出力の記録だけを外します。${note}`, ok: "削除する", danger: true })) return;
    }
    group?.setAttribute("data-action-running", "");
    const buttons = group ? $$("button:not(:disabled)", group) : [b];
    buttons.forEach((x) => { x.disabled = true; });
    const url = `/api/v1/segments/${encodeURIComponent(id)}/${kind}-srt`;
    try {
      const r = deleteSrt ? await api("DELETE", url, { generation }) : await api("POST", url, {});
      const state = r.json?.export_state ?? r.json?.srt_state;
      if (!r.ok) toast(errorText(r), true);
      else if (deleteSrt && state === "unexported") toast(r.json.removed ? `${label}を削除しました` : `${label}の出力の記録を外しました`);
      else if (deleteSrt) toast("SRTの削除結果を確認できませんでした", true);
      else if (state === "valid") toast(`${label}を録画フォルダに出力しました`);
      else if (state === "none") toast("出力する字幕がありません。前に出力したSRTは残します");
      else toast(r.json?.error || "SRTを出力できませんでした", true);
    } catch { toast(deleteSrt ? "SRTの削除結果を確認できませんでした" : "SRTの出力結果を確認できませんでした", true); }
    buttons.forEach((x) => { x.disabled = false; });
    group?.removeAttribute("data-action-running");
    reread(["history", "speech"]);
  });
}

// ---------- キーボード用の移動：作業パネルへ／時系列へ戻る（最後にチェックや試聴をした行へ） ----------
let lastRow = "";
// 送信中はパネルのボタンが使えなくなる。Chrome は無効になったボタンから focusout を出さないため、先にフォーカスをパネル自体へ移す。
function parkFocus() {
  const a = document.activeElement;
  if (a === document.body || (a instanceof HTMLButtonElement && a.closest("#work"))) $("#work")?.focus();
}
function skips() {
  document.addEventListener("click", (e) => {
    const row = e.target.closest(".lr[data-key]");
    if (row && e.target.closest("[data-sample-toggle], [data-speech-preview]")) lastRow = row.dataset.key;
    const work = e.target.closest("[data-skip-work]");
    const back = e.target.closest("[data-skip-back]");
    if (!work && !back) return;
    e.preventDefault();
    if (work) { $("#work")?.focus(); return; }
    const row2 = lastRow && $(`.lr[data-key="${CSS.escape(lastRow)}"]`);
    const target = row2 && $("[data-sample-toggle], [data-speech-preview]", row2);
    if (target) { target.focus(); target.scrollIntoView({ block: "center" }); return; }
    // 戻り先の行がなければ時系列の先頭へ（長い一覧で途中に着かないよう、先頭をそろえてから移す）
    const list = $("#tl-list");
    list?.focus({ preventScroll: true });
    list?.scrollIntoView({ block: "start" });
  });
}

// ---------- 1100px以下の仕上げる：手順と作業パネルを時系列の上に置く ----------
// CSS の order だけで入れ替えると Tab の順が見た目とずれるため、パネル（#work）の要素そのものを行の前へ移す。
// 要素を作り直さないので、部分更新の領域・入力中の値は残る。移すとブラウザーがフォーカスと範囲選択を外すため、
// 移す前に覚えて移した後に戻す（パネルの中のフォーカスと入力欄のカーソル位置、時系列やパネルで選んだ文字）。
// moveBefore が使えるブラウザーはそれで移す（それでも範囲選択は外れるので同じく戻す）。読むと2列表示は行が先。
const STACK = window.matchMedia("(max-width: 1100px)");
function moveKeepingFocus(node, parent, ref) {
  const a = document.activeElement;
  const inside = a && a !== document.body && node.contains(a);
  let caret = null;
  try { if (inside && typeof a.selectionStart === "number") caret = [a.selectionStart, a.selectionEnd, a.selectionDirection || "none"]; } catch { /* 選択を持たない欄 */ }
  const sel = getSelection();
  const text = sel && sel.rangeCount && !sel.isCollapsed && sel.anchorNode && !sel.anchorNode.closest?.("input, textarea")
    ? [sel.anchorNode, sel.anchorOffset, sel.focusNode, sel.focusOffset] : null;
  let moved = false;
  if (typeof parent.moveBefore === "function") {
    try { parent.moveBefore(node, ref); moved = true; } catch { /* 挿し直しへ */ }
  }
  if (!moved) parent.insertBefore(node, ref);
  if (inside && document.activeElement !== a) {
    a.focus({ preventScroll: true });
    if (caret) { try { a.setSelectionRange(...caret); } catch { /* 戻せない欄は位置を戻さない */ } }
  }
  if (text && text[0].isConnected && text[2].isConnected && sel.isCollapsed) {
    try { sel.setBaseAndExtent(...text); } catch { /* 戻せなければそのまま */ }
  }
}
function stackFinish() {
  const ws = $(".ws[data-finish]");
  const work = ws && $("#work", ws), list = ws && $("#tl-list", ws);
  if (!work || !list) return;
  const place = () => {
    const top = STACK.matches;
    // 位置が変わらないときは何もしない
    if (top && work.nextElementSibling !== list) moveKeepingFocus(work, list.parentNode, list);
    if (!top && list.nextElementSibling !== work) moveKeepingFocus(work, list.parentNode, list.nextSibling);
    ws.classList.toggle("top", top);
  };
  STACK.addEventListener("change", place);
  place();
}

export function start() {
  back.start();
  if (!root) return;
  stackFinish();
  skips();
  filters.start();
  jobs();
  speech();
  selection();
  sync();
  voice();
  files();
  regions.onPatched((name) => {
    if (!name?.startsWith("tl-")) return;
    syncSamples();
    // 字幕の世代が変わったら試聴を止める。
    if (playing && !paintSpeech() && $$("[data-speech-preview]").some((b) => b.dataset.speechPreview === playing.segment && b.dataset.gen !== playing.gen)) stopSpeech();
  });
  syncSamples();
  $("#at")?.scrollIntoView({ block: "center" });
}
