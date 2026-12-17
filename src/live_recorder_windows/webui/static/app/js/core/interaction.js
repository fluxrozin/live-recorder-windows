// ダイアログ（初期フォーカス・開いた元へ戻す）・確認ダイアログ・「…」メニュー・即時録画と停止（全画面共通）。
import { api, errorText, getJson, toast, unclear } from "./actions.js";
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
export async function startInstant(url, { err, existing, submit }) {
  err.textContent = "";
  if (existing) existing.hidden = true;
  if (!url) { err.textContent = "配信のURLを入力してください"; return false; }
  const requestId = crypto.randomUUID();
  submit.disabled = true;
  let result;
  try {
    result = await api("POST", "/api/v1/sessions/instant", { url, request_id: requestId });
  } catch { result = null; }
  try {
    if (unclear(result)) {
      try {
        const check = await getJson(`/api/v1/sessions/instant/${requestId}`);
        if (check?.session_id) result = { ok: true, json: check };
      } catch { /* 確認できない */ }
    }
    if (result?.ok) {
      toast("録画を開始しました");
      regions.mark(["sessions", "dashboard"]);
      return true;
    }
    err.textContent = result ? errorText(result, "録画を開始できませんでした") : "録画を開始できたか確認できませんでした。録画中の一覧を確認してください";
    const sid = result?.json?.error?.session_id;
    if (sid && existing) { existing.href = `/recordings/${sid}`; existing.hidden = false; }
    return false;
  } finally { submit.disabled = false; }
}

function instantRecording() {
  const dialog = document.getElementById("url-dialog");
  const form = document.getElementById("url-form");
  const input = document.getElementById("url-input");
  const box = document.getElementById("url-check");
  const submit = document.getElementById("url-submit");
  let timer = 0, seq = 0;
  // 入力の区切りで URL を判定し、サービス・配信者・登録の有無・録画中かを示す（解析だけで通信しない）。
  async function checkUrl() {
    const n = ++seq, url = input.value.trim();
    let html = "";
    if (url) { try { const r = await fetch(`/partials/url-check?url=${encodeURIComponent(url)}`); if (r.ok) html = await r.text(); } catch { /* 判定なしで続ける */ } }
    if (n !== seq || !box) return;
    box.innerHTML = html;
    submit.disabled = !!box.querySelector("[data-block]");
  }
  input?.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(checkUrl, 300); });
  form?.addEventListener("reset", () => { if (box) box.innerHTML = ""; submit.disabled = false; });
  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const ok = await startInstant($("#url-input").value.trim(), { err: $("#url-err"), existing: $("#url-existing"), submit: $("#url-submit") });
    if (ok) { form.reset(); dialog.close(""); }
  });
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
