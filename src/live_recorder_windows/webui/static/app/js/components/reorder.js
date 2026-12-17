// カスタム順の並べ替え：ドラッグ・キーボード・ハンドル選択→移動先クリックの3方式が1つの状態を共有する。
// 状態：idle → editing → saving →（失敗・不明なら）reconciling → idle。移動は約160msの FLIP（動きを減らす設定では即時）。
import { api, errorText, toast, unclear } from "../core/actions.js";
import * as regions from "../core/regions.js";

const $ = (sel, scope = document) => scope.querySelector(sel);
const $$ = (sel, scope = document) => [...scope.querySelectorAll(sel)];
const reduce = matchMedia("(prefers-reduced-motion: reduce)");
export const r = { status: "idle", mode: null, activeId: null, committed: [], draft: [], revision: 0, suppressClick: false };

const lst = () => $("[data-region='streamers'] .lst");
const rows = () => $$("[data-region='streamers'] .lrows > .li[data-sid]");
const announce = (text) => { const el = $("#reorder-live"); if (el) el.textContent = text; };
const idOf = (el) => Number(el.dataset.sid ?? el.dataset.handle);

regions.onBusy((el) => el.dataset.region === "streamers" && r.status !== "idle");

function sync() {
  const editing = r.status === "editing";
  const saving = r.status === "saving" || r.status === "reconciling";
  const bar = $("#reorder-bar");
  bar?.classList.toggle("editing", editing || saving);
  lst()?.classList.toggle("saving", saving);
  const cancel = $("#reorder-cancel");
  const save = $("#reorder-save");
  if (cancel) { cancel.hidden = !(editing || saving); cancel.disabled = saving; }
  if (save) { save.hidden = !(editing || saving); save.disabled = saving; }
  for (const row of rows()) {
    const id = idOf(row);
    const lifted = editing && r.activeId === id;
    row.classList.toggle("lifted", lifted);
    row.classList.toggle("dragging", lifted && r.mode === "drag");
    row.classList.toggle("moved", (editing || saving) && r.committed.indexOf(id) !== r.draft.indexOf(id));
    $("[data-handle]", row)?.setAttribute("aria-pressed", String(lifted));
  }
  window.onbeforeunload = (editing || saving) ? (e) => { e.preventDefault(); } : null;
}

function begin(id, mode) {
  const box = lst();
  if (!box || box.dataset.canReorder !== "true" || r.status !== "idle") return false;
  r.committed = rows().map(idOf);
  r.draft = [...r.committed];
  r.revision = Number(box.dataset.orderRev || 0);
  Object.assign(r, { status: "editing", mode, activeId: id });
  sync();
  return true;
}

const shift = (row) => { const t = getComputedStyle(row).transform; return t && t !== "none" ? new DOMMatrixReadOnly(t).m42 : 0; };
function place(order) {
  const list = $("[data-region='streamers'] .lrows");
  if (!list) return;
  const all = rows();
  const before = new Map(all.map((row) => [row, row.getBoundingClientRect().top]));
  const byId = new Map(all.map((row) => [idOf(row), row]));
  for (const id of order) { const row = byId.get(id); if (row) list.appendChild(row); }
  if (reduce.matches) return;
  for (const row of all) {
    const delta = before.get(row) - (row.getBoundingClientRect().top - shift(row));
    if (Math.abs(delta) < 1) continue;
    row.style.transition = "none";
    row.style.transform = `translateY(${delta}px)`;
    row.getBoundingClientRect();
    row.style.transition = "transform 160ms ease-out";
    row.style.transform = "";
    row.addEventListener("transitionend", () => { row.style.transition = ""; }, { once: true });
  }
}

function move(to) {
  if (r.status !== "editing" || r.activeId === null) return;
  const from = r.draft.indexOf(r.activeId);
  if (from < 0 || to < 0 || to >= r.draft.length || from === to) return;
  r.draft.splice(from, 1);
  r.draft.splice(to, 0, r.activeId);
  place(r.draft);
  sync();
  if (r.mode !== "drag") $(`[data-handle="${r.activeId}"]`)?.focus();
  announce(`${to + 1} 番目へ移動しました（未確定）`);
}

function reset() { Object.assign(r, { status: "idle", mode: null, activeId: null, draft: [] }); sync(); regions.schedule(0); }

export function cancel() {
  if (r.status !== "editing") return;
  const id = r.activeId;
  place(r.committed);
  reset();
  if (id) $(`[data-handle="${id}"]`)?.focus();
  announce("並べ替えを取り消しました");
}

export async function commit() {
  if (r.status !== "editing") return;
  if (!r.draft.some((id, i) => id !== r.committed[i])) { cancel(); return; }
  const focusId = r.activeId;
  r.status = "saving";
  sync();
  let result;
  try { result = await api("PUT", "/api/v1/streamers/order", { ordered_ids: r.draft, revision: r.revision }); } catch { result = null; }
  if (result?.ok) {
    const box = lst();
    if (box) box.dataset.orderRev = String(result.json.order_revision);
    r.committed = [...r.draft];
    reset();
    if (focusId) $(`[data-handle="${focusId}"]`)?.focus();
    announce("並び順を保存しました");
    toast("配信者の並び順を保存しました");
    regions.mark(["streamers"]);
    return;
  }
  // 失敗・不明：サーバーの並びを読み直して合わせる
  r.status = "reconciling";
  sync();
  const current = await api("GET", "/api/v1/streamers").catch(() => null);
  if (current?.ok) {
    const latest = current.json.items.map((item) => item.id);
    const same = latest.length === r.committed.length && latest.every((id) => r.committed.includes(id));
    place(same ? latest : r.committed);
    toast(unclear(result) ? "最新の並び順を照合しました" : errorText(result), !unclear(result));
  } else {
    place(r.committed);
    toast("並び順の結果は未確認です。ページを開き直して確認してください", true);
  }
  reset();
  regions.mark(["streamers"]);
}

export function start() {
  document.addEventListener("dragstart", (event) => {
    const handle = event.target.closest?.("[data-handle]");
    if (!handle) return;
    if (!begin(idOf(handle), "drag")) { event.preventDefault(); return; }
    r.suppressClick = true;
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", handle.dataset.handle);
    const row = handle.closest(".li");
    if (row) {
      const rect = row.getBoundingClientRect();
      event.dataTransfer.setDragImage(row, event.clientX - rect.left, event.clientY - rect.top);
    }
  });
  document.addEventListener("dragover", (event) => {
    if (r.status !== "editing" || r.mode !== "drag") return;
    const row = event.target.closest?.(".lrows > .li[data-sid]");
    if (!row) return;
    event.preventDefault();
    const from = r.draft.indexOf(r.activeId);
    const over = r.draft.indexOf(idOf(row));
    if (from < 0 || over < 0) return;
    const rect = row.getBoundingClientRect();
    const after = event.clientY > rect.top - shift(row) + rect.height / 2;
    let at = over + (after ? 1 : 0);
    if (from < at) at -= 1;
    if (at !== from) move(at);
  });
  document.addEventListener("drop", (event) => {
    if (r.status !== "editing" || r.mode !== "drag" || !event.target.closest?.(".lrows")) return;
    event.preventDefault();
    commit();
  });
  document.addEventListener("dragend", () => {
    if (r.status === "editing" && r.mode === "drag") cancel();
    setTimeout(() => { r.suppressClick = false; }, 120);
  });
  document.addEventListener("keydown", (event) => {
    const handle = event.target.closest?.("[data-handle]");
    if (!handle) {
      if (event.key === "Escape" && r.status === "editing") { event.preventDefault(); event.stopPropagation(); cancel(); }
      return;
    }
    const id = idOf(handle);
    if (event.key === " " || event.key === "Enter") {
      event.preventDefault();
      if (r.status === "idle") { if (begin(id, "keyboard")) announce("並べ替えを開始しました。上下の矢印で移動、Enterで確定、Escapeで取消"); }
      else if (r.status === "editing") commit();
    } else if (event.key === "Escape" && r.status === "editing") {
      event.preventDefault(); event.stopPropagation(); cancel();
    } else if ((event.key === "ArrowUp" || event.key === "ArrowDown") && r.status === "editing" && r.activeId === id) {
      event.preventDefault();
      move(r.draft.indexOf(id) + (event.key === "ArrowUp" ? -1 : 1));
    }
  }, true);
  document.addEventListener("click", (event) => {
    if (event.target.closest("#reorder-save")) { commit(); return; }
    if (event.target.closest("#reorder-cancel")) { cancel(); return; }
    const handle = event.target.closest("[data-handle]");
    if (handle) {
      // キーボードの Space/Enter はボタンの click も起こすため、keydown 側で処理済みなら何もしない
      if (r.suppressClick || event.detail === 0) return;
      const id = idOf(handle);
      if (r.status === "idle") { if (begin(id, "pointer")) announce("移動先の行をクリックするか「順序を保存」を押してください"); }
      else if (r.activeId === id) cancel();
      else move(r.draft.indexOf(id));
      return;
    }
    if (r.status === "editing" && r.mode === "pointer") {
      const row = event.target.closest(".lrows > .li[data-sid]");
      if (row && !event.target.closest("button, input, label, summary, details")) {
        event.preventDefault();
        const at = r.draft.indexOf(idOf(row));
        if (at >= 0) { move(at); commit(); }
      }
    }
  }, true);
}
