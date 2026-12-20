// 設定：変更の追跡（カテゴリの変更数・保存バー）、保存と照合（版の衝突・結果不明は読み直す）、
// 自動削除の範囲が広がるときの確認、未保存のまま離れるときの確認（beforeunload とアプリ内リンク）、
// 保存先の参照、認証情報、AI 機能の準備。
import { api, errorText, getJson, running, toast, unclear } from "../core/actions.js";
import { confirmAction, openDialog } from "../core/interaction.js";
import * as regions from "../core/regions.js";
import * as setup from "../components/setup.js";

const $ = (sel, scope = document) => scope.querySelector(sel);
const $$ = (sel, scope = document) => [...scope.querySelectorAll(sel)];
const root = $("#settings-root");
const fields = () => $$("[data-key]", root);
const save = $("#save");
const discard = $("#discard");
const bar = $("#savebar");
const text = $("#save-text");
let saving = false;
let result = "";

const read = (f) => (f.dataset.kind === "bool" ? f.checked : f.value);
const initial = (f) => (f.dataset.kind === "bool" ? f.dataset.initial === "true" : f.dataset.initial);
const same = (f) => {
  const now = read(f);
  if (f.dataset.kind === "number" || f.dataset.kind === "int") return now !== "" && Number(now) === Number(f.dataset.initial);
  return now === initial(f);
};
const catOf = (f) => Number(f.closest(".sgrp")?.id.replace("cat-", "") ?? -1);

// ---------- 表示フォント：選んだ書体をこの画面にすぐ当てる（保存するまでは試し表示） ----------
// Noto Sans JP は配布しないので、この PC に入っているかをブラウザ内の描画幅だけで判定する（外部へ取得しない）。
let notoFound;
function hasNoto() {
  if (notoFound === undefined) {
    const ctx = document.createElement("canvas").getContext("2d");
    const sample = "録画中のコメント ABC abc 0123";
    notoFound = ["monospace", "serif"].some((base) => {
      ctx.font = `20px ${base}`;
      const w = ctx.measureText(sample).width;
      ctx.font = `20px "Noto Sans JP", ${base}`;
      return ctx.measureText(sample).width !== w;
    });
  }
  return notoFound;
}
function applyFont() {
  const f = $('[data-key="web.display_font"]', root);
  const note = $("#font-avail", root);
  if (!f) return;
  document.documentElement.dataset.font = f.value;
  if (!note) return;
  const noto = f.value === "noto-sans-jp";
  const missing = noto && !hasNoto();
  const msg = !noto ? "" : missing
    ? "この PC に Noto Sans JP が見つかりません。Yu Gothic UI などの代わりの書体で表示されます。使う場合は公式配布元（Google Fonts）から入手し、Windows にインストールしてください"
    : "この PC の Noto Sans JP で表示しています";
  note.hidden = !noto;
  note.classList.toggle("warn-t", missing);
  if (note.textContent !== msg) note.textContent = msg;
}

function changed() {
  const values = {};
  for (const f of fields()) {
    if (same(f)) continue;
    const raw = read(f);
    values[f.dataset.key] = ["number", "int"].includes(f.dataset.kind) ? (raw === "" ? raw : Number(raw)) : raw;
  }
  return values;
}

function paint() {
  const counts = new Map();
  let errors = 0;
  for (const f of fields()) {
    const dirty = !same(f);
    const card = f.closest(".scard");
    card?.classList.toggle("changed", dirty);
    const mark = $("[data-dirty]", card);
    if (mark) mark.hidden = !dirty;
    if (dirty) counts.set(catOf(f), (counts.get(catOf(f)) || 0) + 1);
    if (f.getAttribute("aria-invalid") === "true") errors += 1;
    if (f.dataset.kind === "bool") { const l = $("[data-bool-label]", f.closest("label")); if (l) l.textContent = f.checked ? "オン" : "オフ"; }
  }
  const total = [...counts.values()].reduce((a, b) => a + b, 0);
  for (const el of $$("[data-cat-count]")) {
    const n = counts.get(Number(el.dataset.catCount)) || 0;
    el.hidden = !n;
    el.textContent = String(n);
  }
  text.textContent = saving ? "保存中…" : errors ? `入力エラー ${errors}件（未保存 ${total}件）` : total ? (result ? `${result}（未保存 ${total}件）` : `未保存の変更 ${total}件`) : result || "変更なし";
  save.disabled = saving || !total;
  discard.disabled = saving || !total;
  bar.toggleAttribute("data-idle", !total && !errors && !saving && !result);
  bar.classList.toggle("err", errors > 0);
  $$("[data-browse]").forEach((b) => { b.disabled = saving || b.dataset.busy === "1"; });
  window.onbeforeunload = total ? (e) => { e.preventDefault(); } : null;
  applyFont();
  return total;
}

function clearError(f) {
  f.removeAttribute("aria-invalid");
  const e = $(`[data-error-for="${CSS.escape(f.dataset.key)}"]`, root);
  if (e) e.textContent = "";
}

async function reconcile(values) {
  try {
    const current = await getJson("/api/v1/settings");
    root.dataset.revision = current.revision;
    $("#settings-version").hidden = true;
    for (const f of fields()) {
      const edited = f.dataset.key in values || !same(f);
      f.dataset.initial = String(current.values[f.dataset.key]);
      if (!edited) { if (f.dataset.kind === "bool") f.checked = initial(f); else f.value = f.dataset.initial; }
    }
    result = "最新の保存値と照合しました。残った未保存の変更を確認してください";
  } catch {
    result = "保存結果は未確認です。入力は保持されています";
  }
}

async function performSave(values, confirmExpansion = false) {
  if (saving) return;
  saving = true;
  result = "";
  paint();
  let r;
  try {
    const payload = { revision: root.dataset.revision, values };
    if (confirmExpansion) payload.confirm_retention_expansion = true;
    r = await api("PUT", "/api/v1/settings", payload);
  } catch { r = { ok: false, status: 0, json: null }; }
  const errs = r.json?.error?.fields || {};
  if ((r.ok && !r.json?.revision) || (!r.ok && (r.status === 0 || r.status >= 500 || (r.status === 409 && !errs.confirm_retention_expansion)))) {
    await reconcile(values);
    saving = false;
    paint();
    return;
  }
  saving = false;
  if (r.ok) {
    root.dataset.revision = r.json.revision;
    $("#settings-version").hidden = true;
    for (const f of fields()) { if (f.dataset.key in values) f.dataset.initial = String(values[f.dataset.key]); clearError(f); }
    const pending = (r.json.pending_restart || []).length;
    result = pending ? `保存しました（再起動後に反映される設定 ${pending}件）` : "保存しました";
    paint();
    const migration = r.json.migration_pending;
    const saved = pending ? `設定を保存しました。再起動後に反映される設定が ${pending}件あります` : "設定を保存しました";
    toast(migration ? `${saved}。旧保存先に録画が ${migration}件あります。システムの「保存先の移行」から移せます` : saved);
    regions.mark(["settings"]);
    return;
  }
  if (errs.confirm_retention_expansion) {
    paint();
    if (JSON.stringify(changed()) !== JSON.stringify(values)) { text.textContent = "保存待ちの間に入力が変わりました。現在の条件で保存し直してください"; return; }
    confirmRetention(values);
    return;
  }
  for (const f of fields()) {
    if (errs[f.dataset.key]) {
      f.setAttribute("aria-invalid", "true");
      $(`[data-error-for="${CSS.escape(f.dataset.key)}"]`, root).textContent = errs[f.dataset.key];
    }
  }
  paint();
  text.textContent = `${errorText(r)}（入力は保持しています）`;
  const first = fields().find((f) => f.getAttribute("aria-invalid") === "true");
  if (first) { first.scrollIntoView({ block: "center" }); first.focus({ preventScroll: true }); }
}

const RETENTION = {
  "storage.auto_delete_enabled": "自動削除",
  "storage.archive_retention_days": "保存期間（日）",
  "storage.max_recording_gib": "保存上限（GiB）",
  "storage.min_free_gib": "最低空き容量（GiB）",
};
let pendingValues = null;
function confirmRetention(values) {
  const list = $("#rc-changes");
  list.replaceChildren();
  const fmt = (v) => (typeof v === "boolean" ? (v ? "オン" : "オフ") : String(v));
  for (const [key, name] of Object.entries(RETENTION)) {
    if (!(key in values)) continue;
    const f = $(`[data-key="${CSS.escape(key)}"]`, root);
    const li = document.createElement("li");
    li.textContent = `${name} ${fmt(initial(f))} → ${fmt(values[key])}`;
    list.append(li);
  }
  pendingValues = values;
  openDialog($("#retention-dialog"), save);
}

// ---------- カテゴリの目次：押した節へ移り、見えている節に印 ----------
function watchCats() {
  const links = new Map($$(".cats a[data-cat]").map((a) => [`cat-${a.dataset.cat}`, a]));
  const seen = new Map();
  const obs = new IntersectionObserver((entries) => {
    for (const e of entries) seen.set(e.target.id, e.isIntersecting);
    const first = [...links.keys()].find((id) => seen.get(id));
    links.forEach((a, id) => { if (id === first) a.setAttribute("aria-current", "true"); else a.removeAttribute("aria-current"); });
  }, { rootMargin: "0px 0px -60% 0px" });
  for (const id of links.keys()) { const s = document.getElementById(id); if (s) obs.observe(s); }
}

// ---------- 認証情報 ----------
let secretTarget = null;
function setSecretState(card, stored, confirmed = true) {
  const badge = $(".bdg", card);
  badge.className = stored ? "bdg ok" : "bdg idle";
  badge.lastChild.textContent = (stored ? "設定済み" : "未設定") + (confirmed ? "（再起動後に反映）" : "");
  const set = $("[data-secret-set]", card);
  set.textContent = stored ? "置き換える…" : "登録…";
  set.classList.toggle("pri", !stored);
  $("[data-secret-delete]", card).hidden = !stored;
  $("[data-secret-err]", card).textContent = "";
}

async function reconcileSecret(card) {
  const ref = card.dataset.secret;
  const retry = $("[data-secret-check]", card);
  const err = $("[data-secret-err]", card);
  const controls = $$("[data-secret-set], [data-secret-delete]", card);
  for (const control of controls) control.disabled = true;
  retry.hidden = true;
  const badge = $(".bdg", card);
  badge.className = "bdg warn";
  badge.lastChild.textContent = "未確認";
  err.textContent = "変更結果は未確認です。現在の設定状態を確認しています。";
  const result = await getJson(`/api/v1/credentials/${encodeURIComponent(ref)}/state`).catch(() => null);
  if (result?.ref !== ref || !["stored", "unset", "unreadable", "environment"].includes(result.state)) {
    err.textContent = "変更結果は未確認です。設定状態を再確認してください。";
    retry.hidden = false;
    return;
  }
  if (result.state === "environment") {
    badge.lastChild.textContent = "環境変数で設定済み";
    for (const control of controls) control.hidden = true;
  } else {
    setSecretState(card, result.state !== "unset", false);
    if (result.state === "unreadable") {
      badge.className = "bdg warn";
      badge.lastChild.textContent = "復号できません";
    }
    for (const control of controls) control.disabled = false;
  }
  // 登録済み同士の置換は設定の有無だけでは成功を断定できない。
  err.textContent = "現在の設定状態を表示しています。直前の変更結果は未確認です。";
}

export function start() {
  setupLogin();
  const refreshTrial = setupTrial();
  if (!root) return;
  setup.start((before, after) => {
    // 同意保存の直前の版を画面が持っているときだけ追従する（別タブの保存を含む版は採用しない）
    if (before && after && root.dataset.revision === before) { root.dataset.revision = after; $("#settings-version").hidden = true; }
  });
  regions.onJson("settings-version", (content, el) => { el.hidden = !content?.revision || content.revision === root.dataset.revision; });
  root.addEventListener("input", (e) => { if (e.target.matches("[data-key]")) { clearError(e.target); result = ""; paint(); } });
  root.addEventListener("change", (e) => { if (e.target.matches("[data-key]")) { result = ""; paint(); } });
  discard.addEventListener("click", () => {
    if (saving) return;
    for (const f of fields()) { if (f.dataset.kind === "bool") f.checked = initial(f); else f.value = f.dataset.initial; clearError(f); }
    result = "";
    paint();
  });
  save.addEventListener("click", () => { if (!saving) performSave(changed()); });
  $("#retention-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("#retention-dialog").close("");
    if (pendingValues) { const v = pendingValues; pendingValues = null; await performSave(v, true); }
  });
  // 保存先の参照（Windows のフォルダー選択）
  root.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-browse]");
    if (!b || saving || b.dataset.busy === "1") return;
    const f = document.getElementById(b.getAttribute("aria-controls"));
    b.dataset.busy = "1";
    clearError(f);
    paint();
    let r;
    try { r = await api("POST", "/api/v1/settings/recording-root/browse", { initial: f.value }, 600000); } catch { r = { ok: false, status: 0 }; }
    b.dataset.busy = "0";
    if (r.ok && r.json?.cancelled) { paint(); return; }
    if (r.ok && typeof r.json?.path === "string" && r.json.path) { f.value = r.json.path; result = ""; paint(); return; }
    f.setAttribute("aria-invalid", "true");
    $(`[data-error-for="${CSS.escape(f.dataset.key)}"]`, root).textContent = r.ok ? "フォルダを選択できませんでした" : errorText(r);
    paint();
    f.focus();
  });
  // 認証情報：入力中の値だけを一時的に表示できる。保存済みの値はサーバーから受け取らないので表示しない。
  // 既定はマスク。閉じる（取消・Esc・保存）とページを離れるときは、マスクに戻して欄を空にする。
  const secretInput = $("#sc-value");
  const clearSecret = setupMaskedInput($("#sc-reveal"), "入力した値");
  $("#secret-dialog")?.addEventListener("close", () => {
    if ($("#secret-dialog").open) return;
    secretTarget = null;
    clearSecret();
    $("#sc-err").textContent = "";
  });
  window.addEventListener("pagehide", clearSecret);
  // 認証情報：登録・置換はダイアログ、削除は確認ダイアログ
  root.addEventListener("click", async (e) => {
    const retry = e.target.closest("[data-secret-check]");
    if (retry) { await reconcileSecret(retry.closest("[data-secret]")); return; }
    const set = e.target.closest("[data-secret-set]");
    if (set) {
      const card = set.closest("[data-secret]");
      if (card.querySelector("[data-action-running]")) return;
      secretTarget = { card, set, ref: set.dataset.secretSet };
      $("#sc-submit").disabled = false;
      secretInput.readOnly = false;
      $("#sc-label").textContent = card.dataset.label;
      $("#sc-title").textContent = `${card.dataset.label}を${set.textContent.includes("置き換") ? "置き換え" : "登録"}`;
      clearSecret();
      $("#sc-err").textContent = "";
      openDialog($("#secret-dialog"), set);
      return;
    }
    const del = e.target.closest("[data-secret-delete]");
    if (del) {
      const card = del.closest("[data-secret]");
      if (card.querySelector("[data-action-running]")) return;
      const ok = await confirmAction({ title: `${card.dataset.label}を削除しますか？`, text: "保存した値を削除します。再起動後に未設定になります。", ok: "削除する", danger: true });
      if (!ok) return;
      const r = await running(del, () => api("DELETE", `/api/v1/credentials/${encodeURIComponent(del.dataset.secretDelete)}`).catch(() => null));
      if (unclear(r) || (r.ok && r.json?.state !== "unset")) await reconcileSecret(card);
      else if (r.ok) {
        setSecretState(card, false);
        if (refreshTrial && card.dataset.secret.startsWith("instagram_")) {
          await refreshTrial();
          toast("試験の認証情報を削除し、許可を取り消しました");
        } else toast("認証情報を削除しました。再起動後に未設定になります");
      } else $("[data-secret-err]", card).textContent = errorText(r);
    }
  });
  $("#secret-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = $("#sc-value");
    const err = $("#sc-err");
    err.textContent = "";
    if (!input.value) { err.textContent = "値を入力してください（空欄では変更しません）"; return; }
    const target = secretTarget;
    const dialog = $("#secret-dialog");
    if (!target || $("#sc-submit").disabled) return;
    $("#sc-submit").disabled = true;
    input.readOnly = true;
    const r = await running(target.set, () => api("PUT", `/api/v1/credentials/${encodeURIComponent(target.ref)}`, { value: input.value }).catch(() => null));
    // 別の入力を開いていても、応答は要求元のカードだけに反映する。
    const current = dialog.open && secretTarget === target;
    if (current) {
      clearSecret();
      input.readOnly = false;
      $("#sc-submit").disabled = false;
    }
    if (unclear(r) || (r.ok && r.json?.state !== "stored")) {
      if (current) dialog.close("");
      await reconcileSecret(target.card);
    } else if (r.ok) {
      setSecretState(target.card, true);
      if (current) dialog.close("");
      if (refreshTrial && target.ref.startsWith("instagram_")) {
        await refreshTrial();
        toast("保存しました。次のローカル試験許可の発行時に反映されます");
      } else toast(`${target.card.dataset.label}を保存しました。再起動後に反映されます`);
    } else {
      (current ? err : $("[data-secret-err]", target.card)).textContent = errorText(r);
    }
  });
  // 未保存のままアプリ内のリンクで離れるときは確認する
  document.addEventListener("click", async (e) => {
    const a = e.target.closest("a[href]");
    if (!a || e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || a.target === "_blank") return;
    const url = new URL(a.href, location.href);
    if (url.origin !== location.origin || (url.pathname === location.pathname && url.hash)) return;
    if (!Object.keys(changed()).length && !saving) return;
    e.preventDefault();
    const ok = await confirmAction({ title: "保存していない変更があります", text: "このまま移動すると、保存していない変更は失われます。", ok: "保存せずに移動", danger: true });
    if (ok) { window.onbeforeunload = null; location.assign(url.href); }
  });
  watchCats();
  if (location.hash) document.getElementById(location.hash.slice(1))?.scrollIntoView();
  paint();
}

function setupMaskedInput(reveal, label) {
  const secretInput = document.getElementById(reveal.dataset.reveal);
  const mask = () => {
    if (!secretInput || !reveal) return;
    secretInput.type = "password";
    reveal.setAttribute("aria-pressed", "false");
    reveal.setAttribute("aria-label", label + "を表示");
  };
  const clearSecret = () => { if (secretInput) secretInput.value = ""; mask(); };
  reveal?.addEventListener("click", (e) => {
    const show = secretInput.type === "password";
    const caret = [secretInput.selectionStart, secretInput.selectionEnd];
    secretInput.type = show ? "text" : "password";
    reveal.setAttribute("aria-pressed", String(show));
    reveal.setAttribute("aria-label", show ? label + "を隠す" : label + "を表示");
    // ポインターで押したときは入力欄へ戻す（キーボードでは続けて切り替えられるようボタンに残す）
    if (e.detail > 0) {
      secretInput.focus({ preventScroll: true });
      try { secretInput.setSelectionRange(caret[0] ?? secretInput.value.length, caret[1] ?? secretInput.value.length); } catch { /* 位置を戻せない */ }
    }
  });
  return clearSecret;
}

function validInstagramState(data, trial = false) {
  if (typeof data?.revision !== "string" || !/^[0-9a-f]{32}$/.test(data.revision) ||
      typeof data.message !== "string" || !data.message || !Number.isFinite(data.deadline) ||
      (data.state === "two_factor" && data.deadline <= 0)) return false;
  if (trial) return typeof data.can_issue === "boolean" && typeof data.auth_only === "boolean" &&
    typeof data.replay === "boolean" && typeof data.account === "string" &&
    ["unset", "issued", "authenticating", "active", "two_factor", "challenge", "reauth", "revoked", "revoke_failed",
      "expired", "unavailable", "stopped", "reclaiming", "authenticated", "cookies_missing",
      "sample_offline", "sample_failed", "sample_saved"].includes(data.state);
  return typeof data.saved === "boolean" && typeof data.can_logout === "boolean" &&
    ["empty", "saved", "authenticated", "unreadable", "authenticating", "two_factor", "challenge", "cookies_missing",
      "expired", "cancelled", "failed", "unavailable", "storage_error", "revoke_failed"].includes(data.state);
}

function setupLogin() {
  const card = $("[data-login]");
  if (!card) return;
  const url = "/api/v1/instagram/login";
  const dialog = $("#ig-login"), code = $("#ig-code"), error = $("#ig-error");
  const clearUser = setupMaskedInput($('[data-reveal="ig-user"]'), "ユーザー名");
  const clearPassword = setupMaskedInput($('[data-reveal="ig-password"]'), "パスワード");
  let revision, timer, expiry, sequence = 0, operation = 0, busy = false, operationError = "";
  function clearLogin() { clearUser(); clearPassword(); }
  function render(data) {
    clearTimeout(timer);
    clearTimeout(expiry);
    const pending = data.state === "authenticating";
    const retry = data.state === "revoke_failed";
    const verify = data.state === "two_factor" && Date.now() < data.deadline * 1000;
    if (revision !== data.revision) operationError = "";
    error.textContent = operationError;
    if (!verify || revision !== data.revision) code.value = "";
    if (dialog.open && revision !== data.revision) dialog.close();
    revision = data.revision;
    $("#ig-status").textContent = data.message;
    $("#ig-previous").hidden = !data.saved || ["saved", "authenticated"].includes(data.state);
    $("#ig-open").hidden = pending || verify || retry || data.state === "storage_error";
    $("#ig-open").textContent = data.saved ? "再ログイン" : "ログイン";
    $("#ig-logout").hidden = pending || verify || retry || !data.can_logout;
    $("#ig-verify").hidden = !verify;
    $("#ig-cancel").hidden = !pending && !verify && !retry;
    $("#ig-cancel").textContent = retry ? "取消を再試行" : "キャンセル";
    if (verify) expiry = setTimeout(() => {
      code.value = "";
      $("#ig-verify").hidden = true;
      refresh();
    }, data.deadline * 1000 - Date.now());
    if (data.state === "two_factor" || pending) timer = setTimeout(refresh, 5000);
  }
  async function refresh() {
    const request = ++sequence;
    const state = await getJson(url).catch(() => null);
    if (request !== sequence) return;
    if (validInstagramState(state)) {
      if (busy && state.revision === revision && state.state !== "authenticating") return;
      render(state);
    } else {
      code.value = "";
      $("#ig-verify").hidden = true;
      error.textContent = [operationError, "ログイン状態を確認できません。状態を再確認してください。"].filter(Boolean).join(" ");
      clearTimeout(timer);
      timer = setTimeout(refresh, 5000);
    }
  }
  async function act(action, fields = {}) {
    const request = ++operation, current = revision;
    ++sequence;
    busy = true;
    clearTimeout(timer);
    clearTimeout(expiry);
    error.textContent = operationError = "";
    code.value = "";
    $("#ig-verify").hidden = $("#ig-open").hidden = $("#ig-logout").hidden = true;
    $("#ig-cancel").hidden = !["start", "verify"].includes(action);
    $("#ig-status").textContent = $("#ig-cancel").hidden ? "処理しています…" : "ログインしています…";
    const response = await api("POST", url, { action, revision, ...fields }).catch(() => null);
    if (request !== operation) return;
    busy = false;
    ++sequence;
    if (revision !== current) return refresh();
    if (!response?.ok || !validInstagramState(response.json) || response.json.revision === current) {
      operationError = errorText(response, "結果を確認できません。状態を確認してください。");
      error.textContent = operationError;
      return refresh();
    }
    render(response.json);
    if ($("#ig-verify").hidden) $("#ig-status").focus();
    else code.focus();
  }
  dialog.addEventListener("close", clearLogin);
  $("form", dialog).addEventListener("submit", event => {
    event.preventDefault();
    if (!dialog.open || $("#ig-open").hidden) return;
    const fields = { username: $("#ig-user").value, password: $("#ig-password").value };
    clearLogin();
    dialog.close();
    act("start", fields);
  });
  $("#ig-verify").addEventListener("submit", event => {
    event.preventDefault();
    if (!event.target.hidden) act("verify", { code: code.value });
  });
  $("#ig-cancel").addEventListener("click", () => act("cancel"));
  $("#ig-refresh").addEventListener("click", refresh);
  $("#ig-logout").addEventListener("click", async () => {
    const current = revision;
    if (await confirmAction({ title: "Instagram からログアウトしますか？",
      text: "このPCのセッションと端末情報を削除します。Instagram 側のセッションは無効化されません。",
      ok: "ログアウト", danger: true }) && current === revision) act("logout");
  });
  window.addEventListener("pagehide", () => {
    ++sequence;
    ++operation;
    busy = false;
    clearTimeout(timer);
    clearTimeout(expiry);
    clearLogin();
    code.value = "";
  });
  window.addEventListener("pageshow", event => { if (event.persisted) refresh(); });
  render(JSON.parse(card.dataset.login));
}

function setupTrial() {
  const card = $("[data-trial]");
  if (!card) return;
  const url = "/api/v1/instagram/trial";
  const code = $("#ig-code"), error = $("#ig-error");
  const login = $("#ig-login"), opener = $("#ig-open");
  let revision, timer, expiry, deadline;
  let sequence = 0, operation = 0, operationError = "";
  function hideCode() {
    code.value = "";
    $("#ig-otp").hidden = true;
    $('[data-ig="verify"]', card).hidden = true;
  }
  function expireCode() {
    hideCode();
    $("#ig-status").textContent = "期限切れ";
  }
  function checkDeadline() {
    if (deadline && Date.now() >= deadline) expireCode();
  }
  function render(data) {
    clearTimeout(expiry);
    deadline = data.state === "two_factor" ? data.deadline * 1000 : 0;
    if (deadline && Date.now() >= deadline) data = { ...data, state: "expired", message: "期限切れ" };
    if (revision !== data.revision) operationError = "";
    error.textContent = operationError;
    if (revision !== data.revision || data.state !== "two_factor") code.value = "";
    revision = data.revision;
    const state = data.state;
    const until = data.deadline ? new Date(data.deadline * 1000).toLocaleTimeString("ja-JP") : "";
    const wait = data.manual && !["issued", "authenticating", "revoke_failed"].includes(state) ? data.retry_after : 0;
    const next = wait > 0 ? new Date(Date.now() + wait * 1000).toLocaleTimeString("ja-JP") : "";
    $("#ig-status").textContent = [data.account, data.message, until && "期限 " + until,
      next && "次回開始 " + next].filter(Boolean).join(" · ");
    if (opener) {
      opener.hidden = !data.can_issue || !$("#ig-account").value;
      if (opener.hidden && login.open) login.close();
    } else $("#ig-fields").hidden = !data.can_issue;
    $("#ig-otp").hidden = state !== "two_factor";
    const visible = {
      issue: data.can_issue, start: !data.fresh && (data.replay || data.auth_only) && state === "issued", verify: state === "two_factor",
      reauth: !data.auth_only && ["challenge", "reauth"].includes(state), refresh: true,
      revoke: ["issued", "authenticating", "active", "two_factor", "unavailable", "revoke_failed"].includes(state)
        || (!data.auth_only && ["challenge", "reauth"].includes(state)),
    };
    for (const button of $$("[data-ig]", card)) button.hidden = !visible[button.dataset.ig];
    clearTimeout(timer);
    if (state === "two_factor") expiry = setTimeout(expireCode, Math.ceil(deadline - Date.now()));
    if (visible.revoke || state === "reclaiming") timer = setTimeout(refresh, 5000);
    else if (wait > 0) timer = setTimeout(refresh, Math.min(wait, 600) * 1000 + 250);
  }
  async function refresh() {
    const request = ++sequence;
    const state = await getJson(url).catch(() => null);
    if (request !== sequence) return;
    if (!validInstagramState(state, true)) {
      hideCode();
      error.textContent = "試験状態を確認できません。再確認してください。";
      clearTimeout(timer);
      timer = setTimeout(refresh, 5000);
    } else {
      render(state);
    }
  }
  document.addEventListener("visibilitychange", checkDeadline);
  window.addEventListener("pagehide", () => { ++sequence; ++operation; hideCode(); clearTimeout(timer); clearTimeout(expiry); });
  window.addEventListener("pageshow", (event) => { if (event.persisted) refresh(); });
  if (login) {
    const form = $("form", login);
    const saved = $("#ig-saved");
    const reuse = $("#ig-confirm").hasAttribute("data-reuse");
    const clearUser = reuse ? null : setupMaskedInput($('[data-reveal="ig-user"]'), "ユーザー名");
    const clearPassword = reuse ? null : setupMaskedInput($('[data-reveal="ig-password"]'), "パスワード");
    function switchLogin() {
      clearUser?.();
      clearPassword?.();
      for (const field of $$(".fld", login)) {
        field.hidden = !!saved?.checked;
        $("input", field).disabled = !!saved?.checked;
      }
      $("#ig-confirm").checked = false;
    }
    function clearLogin() {
      if (saved) saved.checked = false;
      switchLogin();
    }
    saved?.addEventListener("change", switchLogin);
    if (saved) opener.addEventListener("click", () => {
      $("#ig-saved-option").hidden = $$('[data-secret^="instagram_"] .bdg.ok').length !== 2;
    });
    login.addEventListener("close", clearLogin);
    window.addEventListener("pagehide", clearLogin);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!login.open || opener.disabled || opener.hidden) return;
      const fields = { account: $("#ig-account").value, confirmed: $("#ig-confirm").checked };
      if ($("#ig-confirm").hasAttribute("data-record-once")) fields.record_once = true;
      if ($("#ig-confirm").hasAttribute("data-diagnose")) fields.diagnose = true;
      const fresh = $("#ig-confirm").hasAttribute("data-fresh");
      if (reuse) fields.reuse = true;
      if ($("#ig-confirm").hasAttribute("data-manual")) fields.manual = true;
      const input = reuse || saved?.checked ? null : { username: $("#ig-user").value, password: $("#ig-password").value };
      if (fresh) fields.fresh = true;
      else if (input) Object.assign(fields, input);
      clearLogin();
      login.close();
      $("#ig-status").textContent = "認証情報を確認しています…";
      try {
        await act(opener, "issue", fields, fresh ? input : null);
      } finally {
        if (input) input.username = input.password = "";
      }
    });
  }
  card.addEventListener("click", (event) => {
    const button = event.target.closest("[data-ig]");
    if (!button) return;
    act(button, button.dataset.ig);
  });
  async function act(button, action, fields, input) {
    if (action === "refresh") return refresh();
    const request = ++operation;
    ++sequence;
    error.textContent = operationError = "";
    const data = { action, revision };
    if (action === "issue") Object.assign(data, fields ?? {
      account: $("#ig-account").value, host_id: $("#ig-host")?.value,
      viewer_id: $("#ig-viewer")?.value, confirmed: $("#ig-confirm").checked,
    });
    if (action === "start" && input) Object.assign(data, input);
    if (action === "verify") {
      checkDeadline();
      if ($("#ig-otp").hidden) return;
      data.code = code.value;
      hideCode();
    }
    code.value = "";
    $("#ig-confirm").checked = false;
    let response = await running(button, () => {
      const pending = api("POST", url, data).catch(() => null);
      if (action === "start" && input) input.username = input.password = data.username = data.password = "";
      return pending;
    });
    if (response?.ok && (!validInstagramState(response.json, true) || response.json.revision === data.revision ||
        (fields && (!response.json.auth_only || !!response.json.fresh !== !!fields.fresh ||
          !!response.json.reuse !== !!fields.reuse || !!response.json.manual !== !!fields.manual ||
          response.json.account !== fields.account ||
          response.json.state !== "issued" || response.json.can_issue || response.json.deadline <= 0)))) response = null;
    if (fields?.username !== undefined) {
      fields.username = fields.password = data.username = data.password = "";
      if (request !== operation) return;
      for (const item of $$('[data-secret^="instagram_"]')) {
        if (!$("[data-secret-set]", item)) continue;
        if (response?.ok && revision === data.revision) setSecretState(item, true, false);
        else if (unclear(response) || response?.ok) await reconcileSecret(item);
      }
    }
    if (request !== operation) return;
    if (revision !== data.revision) return refresh();
    if (response?.ok) {
      ++sequence;
      render(response.json);
      if (fields && response.json.state === "issued") {
        $("#ig-status").textContent = fields.reuse ? "保存済みセッションで配信照会・録画を処理中です…" :
          fields.record_once ? "認証・配信照会・録画を処理中です…" : "Instagram にログインしています…";
        return act($('[data-ig="start"]', card), "start", null, input);
      }
      if (response.json.state === "two_factor") code.focus();
      else $("#ig-status").focus();
    } else {
      operationError = errorText(response, "結果を確認できません。状態を確認してください。");
      error.textContent = operationError;
      await refresh();
    }
  }
  render(JSON.parse(card.dataset.trial));
  return refresh;
}
