// ダイアログ（初期フォーカス・開いた元へ戻す）・確認ダイアログ・「…」メニュー・即時録画と停止（全画面共通）。
import { api, errorText, getJson, request, toast, unclear } from "./actions.js";
import * as regions from "./regions.js";

const $ = (sel, scope = document) => scope.querySelector(sel);

export function openDialog(dialog, opener = document.activeElement) {
  if (!dialog || dialog.open) return;
  dialog.__opener = opener instanceof Element ? opener : null;
  dialog.showModal();
  const first = $("[data-initial-focus]", dialog) || $("input:not([type=hidden]):not([disabled]), select, textarea", dialog);
  first?.focus();
}

document.addEventListener("close", (event) => {
  const dialog = event.target;
  if (!(dialog instanceof HTMLDialogElement)) return;
  const opener = dialog.__opener;
  const menu = opener?.closest?.("details.menu");
  if (menu) menu.open = false;
  const target = menu ? $("summary", menu) : opener;
  if (target?.isConnected && !target.disabled) target.focus({ preventScroll: true });
  dialog.__opener = null;
}, true);

// 確認ダイアログ。OK なら true。
export function confirmAction({ title, text = "", ok = "OK", danger = false, facts = [] }) {
  const dialog = document.getElementById("confirm-dialog");
  $("#cf-title", dialog).textContent = title;
  const bodyEl = $("#cf-body", dialog);
  bodyEl.replaceChildren();
  if (text) { const p = document.createElement("p"); p.textContent = text; bodyEl.append(p); }
  if (facts.length) {
    const dl = document.createElement("dl");
    dl.className = "facts";
    for (const [k, v] of facts) {
      const dt = document.createElement("dt"); dt.textContent = k;
      const dd = document.createElement("dd"); dd.textContent = v;
      dl.append(dt, dd);
    }
    bodyEl.append(dl);
  }
  const okBtn = $("#cf-ok", dialog);
  okBtn.textContent = ok;
  okBtn.className = `btn ${danger ? "dngf" : "pri"}`;
  dialog.returnValue = "";
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
    openDialog(dialog);
  });
}

function closeMenus(except) {
  for (const menu of document.querySelectorAll("details.menu[open]")) if (menu !== except) menu.open = false;
}

export function start() {
  document.addEventListener("click", (event) => {
    const t = event.target;
    const opener = t.closest("[data-open-dialog]");
    if (opener) { event.preventDefault(); openDialog(document.getElementById(opener.dataset.openDialog), opener); return; }
    const close = t.closest("dialog [data-close]");
    if (close) { close.closest("dialog").close(""); return; }
    const menu = t.closest("details.menu");
    closeMenus(menu);
    if (menu && t.closest(".menu-b > a, .menu-b > button")) menu.open = false;
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const menu = document.querySelector("details.menu[open]");
    if (menu) { menu.open = false; $("summary", menu)?.focus(); event.stopPropagation(); }
  }, true);
  // 背景のクリックでダイアログを閉じる
  for (const dialog of document.querySelectorAll("dialog.dlg")) {
    dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(""); });
  }
  instantRecording();
  stopRecording();
}

// ---------- URL から録画（サイドバーのダイアログとホームの入力欄が同じ処理を使う） ----------
// 同じ対象の未確認要求はホームとダイアログで共有する。URLの原文は保持しない。
function instantRecording() {
  const dialog = $("#url-dialog");
  const box = $("#url-check");
  const forms = [$("#url-form"), $("#instant-form")].filter(Boolean);
  const pending = new Map(); // サーバーが正規化したサービス・配信者 → 要求ID
  const targets = new Map();
  let busy = false;
  let timer, seq = 0;

  async function inspect(url) {
    const r = await request("POST", "/partials/url-check", { url });
    if (!r.ok) return null;
    const template = document.createElement("template");
    template.innerHTML = await r.text();
    return template.content.querySelector("[data-instant-key]");
  }

  function sync() {
    const head = $("[data-instant-available]");
    for (const form of forms) {
      const button = $("button[type=submit]", form);
      const checking = pending.has(targets.get(form));
      const unavailable = form.id === "url-form" ? !!box.querySelector("[data-block]") : head?.dataset.instantAvailable === "0";
      button.disabled = busy || (unavailable && !checking);
      button.textContent = checking ? (busy ? "確認中…" : "受付を確認する") : "録画を開始";
      button.title = unavailable && !checking ? head?.dataset.instantReason || "" : "";
      $("input[type=url]", form).readOnly = busy;
    }
  }
  regions.onPatched((name) => { if (name === "head") sync(); });
  for (const form of forms) {
    const modal = form.id === "url-form";
    const field = $("input[type=url]", form);
    const err = $(".ferr", form);
    const existing = $("a", form);
    function linkSession(sid) {
      if (!sid || !/^[0-9a-f]{32}$/.test(sid)) return;
      existing.href = `/recordings/${sid}`;
      existing.hidden = false;
    }
    field.addEventListener("input", () => {
      err.textContent = "";
      existing.hidden = true;
      targets.delete(form);
      if (modal) { clearTimeout(timer); seq += 1; box.replaceChildren(); }
      sync();
      const url = field.value.trim();
      if (!modal || !url) return;
      const ticket = seq;
      timer = setTimeout(async () => {
        const info = await inspect(url).catch(() => null);
        if (!info || ticket !== seq) return;
        targets.set(form, info.dataset.instantKey);
        box.replaceChildren(info);
        sync();
      }, 300);
    });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (busy || $("button[type=submit]", form).disabled) return;
      const url = field.value.trim();
      if (!url) { err.textContent = "配信のURLを入力してください"; return; }
      if (modal) { clearTimeout(timer); seq += 1; }
      existing.hidden = true;
      err.textContent = "";
      busy = true;
      sync();
      try {
        let key = targets.get(form);
        let result;
        if (!pending.has(key)) {
          const info = await inspect(url).catch(() => null);
          if (!info) { err.textContent = "配信先を確認できません。もう一度お試しください"; return; }
          key = info.dataset.instantKey;
          targets.set(form, key);
          if (modal) box.replaceChildren(info);
          if (!key || (!pending.has(key) && info.querySelector("[data-block]"))) {
            if (!modal) { err.textContent = info.textContent.trim(); linkSession(info.dataset.activeSession); }
            return;
          }
        }
        if (!pending.has(key)) {
          const id = crypto.randomUUID();
          pending.set(key, id);
          result = await api("POST", "/api/v1/sessions/instant", { url, request_id: id }).catch(() => null);
          if (result && !result.ok && !unclear(result)) {
            pending.delete(key);
            err.textContent = errorText(result, "録画を開始できませんでした");
            linkSession(result.json?.error?.session_id);
            return;
          }
        }
        const receipt = result?.ok && result.json?.session_id ? result.json :
          await getJson(`/api/v1/sessions/instant/${pending.get(key)}`).catch(() => null);
        if (!receipt?.session_id) {
          // 受付なしでも、自動録画などで同じ配信が稼働中の場合がある。受付成功とは断定しない。
          const current = await inspect(url).catch(() => null);
          if (current?.dataset.instantKey === key) {
            if (modal) box.replaceChildren(current);
            else linkSession(current.dataset.activeSession);
          }
          err.textContent = "開始結果は未確認です。同じ配信は受付を再確認します。別の配信URLも入力できます。";
          return;
        }
        pending.delete(key);
        for (const other of forms) {
          if (targets.get(other) !== key) continue;
          targets.delete(other);
          $("input[type=url]", other).value = "";
          $(".ferr", other).textContent = "";
          $("a", other).hidden = true;
          if (other.id === "url-form") box.replaceChildren();
        }
        if (modal) dialog.close("");
        toast("録画の開始を受け付けました");
        regions.mark(["sessions", "dashboard", "history"]);
      } finally {
        busy = false;
        sync();
      }
    });
  }
  sync();
}

// ---------- 録画の停止 ----------
function stopRecording() {
  const dialog = document.getElementById("stop-dialog");
  const form = document.getElementById("stop-form");
  if (!dialog || !form) return;
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-stop]");
    if (!button) return;
    dialog.dataset.session = button.dataset.stop;
    $("#stop-name").textContent = button.dataset.name || "";
    $("#stop-err").textContent = "";
    openDialog(dialog, button);
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const id = dialog.dataset.session;
    const submit = $("#stop-submit");
    submit.disabled = true;
    let result;
    try { result = await api("POST", `/api/v1/sessions/${id}/stop`); } catch { result = null; }
    try {
      if (unclear(result)) {
        try {
          const s = await getJson(`/api/v1/sessions/${id}`);
          if (s.stopping || !s.active || s.ended_at) result = { ok: true, json: s };
        } catch { /* 確認できない */ }
      }
      if (result?.ok) {
        toast("停止を受け付けました。動画を確定しています");
        dialog.close("");
        regions.mark(["sessions", "dashboard"]);
      } else {
        $("#stop-err").textContent = result ? errorText(result, "停止できませんでした") : "停止できたか確認できませんでした";
      }
    } finally { submit.disabled = false; }
  });
}
