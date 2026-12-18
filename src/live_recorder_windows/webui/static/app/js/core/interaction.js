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
// 開始結果が不明なときは同じ要求を照会する。ホームとダイアログの双方で新規送信を止める。
function instantRecording() {
  const dialog = $("#url-dialog");
  const box = $("#url-check");
  const forms = [$("#url-form"), $("#instant-form")].filter(Boolean);
  let pending = null;
  let busy = false;
  let timer, seq = 0;

  function sync() {
    const head = $("[data-instant-available]");
    for (const form of forms) {
      const button = $("button[type=submit]", form);
      const owner = pending?.form === form;
      const unavailable = form.id === "url-form" ? !!box.querySelector("[data-block]") : head?.dataset.instantAvailable === "0";
      button.disabled = busy || (pending ? !owner : unavailable);
      button.textContent = owner ? (busy ? "確認中…" : "受付を確認する") : "録画を開始";
      button.title = pending && !owner ? "先にもう一方の録画開始欄で受付を確認してください" : unavailable && !owner ? head?.dataset.instantReason || "" : "";
      $("input[type=url]", form).readOnly = owner;
    }
  }
  regions.onPatched((name) => { if (name === "head") sync(); });
  for (const form of forms) {
    const modal = form.id === "url-form";
    const field = $("input[type=url]", form);
    const err = $(".ferr", form);
    const existing = $("a", form);
    field.addEventListener("input", () => {
      err.textContent = "";
      existing.hidden = true;
      if (!modal) return;
      clearTimeout(timer);
      const ticket = ++seq;
      box.replaceChildren();
      sync();
      const url = field.value.trim();
      if (!url) return;
      timer = setTimeout(async () => {
        // 入力全文を URL に含めず、同一オリジンで解析だけを行う。
        try {
          const r = await request("POST", "/partials/url-check", { url });
          if (!r.ok) return;
          const html = await r.text();
          if (ticket !== seq) return;
          box.innerHTML = html;
          sync();
        } catch { /* 開始要求でもサーバーが検証する */ }
      }, 300);
    });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (busy || $("button[type=submit]", form).disabled) return;
      const url = field.value.trim();
      if (!url) { err.textContent = "配信のURLを入力してください"; return; }
      existing.hidden = true;
      err.textContent = "";
      const checking = !!pending;
      pending ??= { form, id: crypto.randomUUID() };
      busy = true;
      sync();
      try {
        let result;
        if (!checking) {
          result = await api("POST", "/api/v1/sessions/instant", { url, request_id: pending.id }).catch(() => null);
          if (result && !result.ok && !unclear(result)) {
            pending = null;
            err.textContent = errorText(result, "録画を開始できませんでした");
            const sid = result.json?.error?.session_id;
            if (sid && /^[0-9a-f]{32}$/.test(sid)) { existing.href = `/recordings/${sid}`; existing.hidden = false; }
            return;
          }
        }
        const receipt = result?.ok && result.json?.session_id ? result.json :
          await getJson(`/api/v1/sessions/instant/${pending.id}`).catch(() => null);
        if (!receipt?.session_id) {
          err.textContent = "開始結果は未確認です。もう一度押すと同じ要求の受付を確認します";
          return;
        }
        pending = null;
        field.value = "";
        if (modal) {
          clearTimeout(timer);
          seq += 1;
          box.replaceChildren();
          dialog.close("");
        }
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
