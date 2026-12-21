// 領域の部分更新：[data-region][data-src][data-on]。通知を受けた領域を1件ずつ取得する（single-flight）。
// 入力中・選択中・ダイアログ・押下中・明示操作中は延期し、世代が変わった応答は捨てる。
// 同じ形の HTML なら文字と属性だけを直す（details の開閉・フォーカス・横スクロールを保つ）。
const $$ = (sel, scope = document) => [...scope.querySelectorAll(sel)];
const body = document.body;
const TIMEOUT = (Number(body.dataset.timeout) || 45) * 1000;

export const state = {
  dirty: new Set(), syncing: new Set(), failed: new Set(), pending: new Set(),
  inflight: null, failures: 0, generation: 0, timer: null, connected: false,
};
const pointerRegions = new Map();
const busyChecks = [];
const jsonHandlers = new Map();
const patchedHandlers = [];
const okHandlers = [];
const failHandlers = [];

export const regionEl = (name) => document.querySelector(`[data-region="${CSS.escape(name)}"]`);
export const onBusy = (fn) => busyChecks.push(fn);
export const onJson = (name, fn) => jsonHandlers.set(name, fn);
export const onPatched = (fn) => patchedHandlers.push(fn);
export const onSettled = (ok, fail) => { if (ok) okHandlers.push(ok); if (fail) failHandlers.push(fail); };
export const bump = () => { state.generation += 1; };

function settle() {
  if (state.connected && !state.failed.size && !state.syncing.size && !state.pending.size) okHandlers.forEach((fn) => fn());
}

export function unregister(el) {
  const name = el.dataset.region;
  const blocked = state.failed.has(name) || state.syncing.has(name) || state.pending.has(name);
  if (state.inflight === el) bump();
  for (const set of [state.dirty, state.failed, state.syncing, state.pending]) set.delete(name);
  for (const key of ["region", "src", "on"]) delete el.dataset[key];
  if (!state.failed.size) state.failures = 0;
  // 閉じるだけで最終更新時刻を進めず、残った領域の取得成功時に鮮度を判定する。
  if (blocked) refresh("shell-dock");
  else schedule(0);
}

export function markAll() {
  state.syncing = new Set($$("[data-region]").map((el) => el.dataset.region));
  state.syncing.forEach((name) => state.dirty.add(name));
  schedule(0);
}

export function mark(names) {
  for (const el of $$("[data-region]")) {
    const on = (el.dataset.on || "").split(" ");
    if (names.includes("*") || names.some((name) => on.includes(name))) {
      state.dirty.add(el.dataset.region);
      if (!el.hidden && names.some((n) => n !== "metrics")) state.pending.add(el.dataset.region);
    }
  }
  schedule(0);
}

export function refresh(...names) {
  names.forEach((name) => state.dirty.add(name));
  schedule(0);
}

// ---------- フォーカスの保持（キーで探し直す） ----------
const FOCUS_ATTRS = [
  "data-stop", "data-check", "data-edit", "data-delete", "data-handle", "data-order-mode", "data-open-panel",
  "data-panel-close", "data-toc", "data-setup-prepare", "data-setup-component", "data-setup-cancel", "data-model-download",
  "data-profile-create", "data-profile-rename", "data-profile-delete", "data-profile-unlink", "data-profile-link",
  "data-profile-add", "data-profile-reextract", "data-profile-regen", "data-profile-regen-cancel", "data-sample-delete", "data-sample-play", "data-secret-set", "data-secret-delete",
];
function focusKey(node) {
  if (!(node instanceof Element) || node === document.body) return null;
  if (node.id) return { kind: "id", value: node.id };
  if (node.matches("summary") && node.parentElement.dataset.viewId) return { kind: "summary", value: node.parentElement.dataset.viewId };
  if (node.matches("[data-toggle]")) return { kind: "toggle", value: `${node.dataset.toggle}:${node.dataset.id}` };
  for (const name of FOCUS_ATTRS) if (node.hasAttribute(name)) return { kind: "attr", name, value: node.getAttribute(name) ?? "" };
  if (node.matches("a[href]")) return { kind: "href", value: node.getAttribute("href") };
  return { kind: "lost" };
}
function focusMatches(el, key) {
  if (key.kind === "id") { const f = el.querySelector(`#${CSS.escape(key.value)}`); return f ? [f] : []; }
  if (key.kind === "summary") return $$(`details[data-view-id="${CSS.escape(key.value)}"] > summary`, el);
  if (key.kind === "toggle") {
    const [kind, id] = key.value.split(":");
    return $$(`[data-toggle="${CSS.escape(kind)}"][data-id="${CSS.escape(id)}"]`, el);
  }
  if (key.kind === "attr") return $$(key.value === "" ? `[${key.name}]` : `[${key.name}="${CSS.escape(key.value)}"]`, el);
  if (key.kind === "href") return $$("a[href]", el).filter((n) => n.getAttribute("href") === key.value);
  return [];
}
function restoreFocus(el, key) {
  if (!key || key.kind === "lost") return;
  const active = document.activeElement;
  if (active && active !== document.body && !el.contains(active)) return;
  const matches = focusMatches(el, key);
  let target = matches.length === 1 ? matches[0] : null;
  if (!target && !matches.length && key.kind !== "href") target = el.querySelector("h1[id], h2[id], h3[id]");
  if (!target && !matches.length && key.name === "data-handle") target = document.querySelector("#main h1");
  if (!target) return;
  if (!matches.includes(target)) target.tabIndex = -1;
  target.focus({ preventScroll: true });
}

// ---------- 延期の判定 ----------
const nodeEl = (node) => (!node ? null : node.nodeType === 1 ? node : node.parentElement);
function readingSelection(el) {
  const sel = getSelection();
  if (!sel || sel.isCollapsed || !sel.toString()) return false;
  if (!(el.contains(sel.anchorNode) || el.contains(sel.focusNode))) return false;
  const a = nodeEl(sel.anchorNode);
  const button = a?.closest("button");
  return !(button && button.contains(nodeEl(sel.focusNode)));
}
export function busy(el) {
  if ([...pointerRegions.values()].includes(el) || el.querySelector("[data-action-running]")) return true;
  if ($$("dialog[open]").some((d) => el.contains(d.__opener || d))) return true;
  if (busyChecks.some((fn) => fn(el))) return true;
  const active = document.activeElement;
  if (active && el.contains(active) && active.matches("input:not([type=checkbox]):not([type=radio]), select, textarea")) return true;
  return readingSelection(el);
}

// ---------- 同じ形なら差分だけ ----------
function patch(el, html) {
  if (el.querySelector("input:not([type=checkbox]), select, textarea")) return false;
  const next = document.createElement("template");
  next.innerHTML = html;
  const same = (a, b) => {
    if (a.nodeType !== b.nodeType || a.nodeName !== b.nodeName || a.childNodes.length !== b.childNodes.length) return false;
    for (let i = 0; i < a.childNodes.length; i += 1) if (!same(a.childNodes[i], b.childNodes[i])) return false;
    return true;
  };
  if (!same({ nodeType: 1, nodeName: "R", childNodes: el.childNodes }, { nodeType: 1, nodeName: "R", childNodes: next.content.childNodes })) return false;
  const apply = (a, b) => {
    if (a.nodeType !== 1) { if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue; return; }
    for (const { name } of [...a.attributes]) {
      if (!b.hasAttribute(name) && !(name === "open" && a.nodeName === "DETAILS")) a.removeAttribute(name);
    }
    for (const { name, value } of b.attributes) if (a.getAttribute(name) !== value) a.setAttribute(name, value);
    if (a.nodeName === "INPUT" && a.type === "checkbox") a.checked = b.hasAttribute("checked");
    for (let i = 0; i < a.childNodes.length; i += 1) apply(a.childNodes[i], b.childNodes[i]);
  };
  for (let i = 0; i < el.childNodes.length; i += 1) apply(el.childNodes[i], next.content.childNodes[i]);
  return true;
}

export function render(el, html) {
  const scroll = new Map($$("[data-preserve-scroll]", el).map((n) => [n.dataset.preserveScroll, n.scrollLeft]));
  const open = new Set($$("details[data-view-id]", el).filter((n) => n.open && !n.matches(".menu")).map((n) => n.dataset.viewId));
  const active = document.activeElement;
  const held = active && el.contains(active) ? focusKey(active) : null;
  if (!patch(el, html)) el.innerHTML = html;
  for (const n of $$("[data-preserve-scroll]", el)) n.scrollLeft = scroll.get(n.dataset.preserveScroll) ?? 0;
  for (const n of $$("details[data-view-id]", el)) if (!n.matches(".menu")) n.open = open.has(n.dataset.viewId);
  if (held) restoreFocus(el, held);
  patchedHandlers.forEach((fn) => fn(el.dataset.region, el));
}

export function schedule(delay) {
  clearTimeout(state.timer);
  if (!state.dirty.size) return;
  state.timer = setTimeout(flush, delay);
}

async function flush() {
  if (state.inflight || document.hidden) return;
  const name = [...state.dirty].find((n) => { const el = regionEl(n); return el && !busy(el); });
  if (!name) { state.dirty = new Set([...state.dirty].filter((n) => regionEl(n))); return; }
  const el = regionEl(name);
  state.dirty.delete(name);
  state.inflight = el;
  const generation = state.generation;
  const url = el.dataset.src;
  const canApply = () => state.generation === generation && !document.hidden && regionEl(name) === el && el.dataset.src === url && !busy(el);
  try {
    const response = await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(TIMEOUT) });
    const json = el.hasAttribute("data-json");
    const content = await (json ? response.json() : response.text());
    if (!response.ok) throw new Error(String(response.status));
    if (!canApply()) { if (regionEl(name)) state.dirty.add(name); return; }
    if (json) jsonHandlers.get(name)?.(content, el);
    else render(el, content);
    state.failures = 0;
    state.failed.delete(name);
    state.syncing.delete(name);
    if (!state.dirty.has(name)) state.pending.delete(name);
    settle();
  } catch {
    if (regionEl(name)) state.dirty.add(name);
    if (canApply()) {
      state.failed.add(name);
      state.failures += 1;
      failHandlers.forEach((fn) => fn());
    }
  } finally {
    state.inflight = null;
    schedule(state.failures ? Math.min(30000, 1000 * 2 ** state.failures) : 0);
  }
}

// ---------- 押下中・選択中は延期し、離したら再開 ----------
document.addEventListener("pointerdown", (e) => {
  const region = e.target.closest("[data-region]");
  if (region) pointerRegions.set(e.pointerId, region);
}, true);
window.addEventListener("pointerup", (e) => {
  const region = pointerRegions.get(e.pointerId);
  setTimeout(() => { if (pointerRegions.get(e.pointerId) === region) pointerRegions.delete(e.pointerId); schedule(0); }, 80);
}, true);
window.addEventListener("pointercancel", (e) => { pointerRegions.delete(e.pointerId); schedule(0); }, true);
document.addEventListener("click", (e) => { if (pointerRegions.delete(e.pointerId)) schedule(0); });
window.addEventListener("blur", () => { pointerRegions.clear(); schedule(0); });
document.addEventListener("focusout", () => schedule(0));
document.addEventListener("close", () => schedule(0), true);
document.addEventListener("selectionchange", () => {
  if (state.inflight && busy(state.inflight)) bump();
  if (state.dirty.size) schedule(400);
});
