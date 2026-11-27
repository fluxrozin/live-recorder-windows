// 共通シェルのクライアント処理：SSE通知→領域単位の部分取得（single-flight・操作中延期・旧応答破棄）、
// 表示停止／再開、経過時間描画、ダイアログ操作、設定フォーム。外部通信は同一オリジンのみ。
(() => {
  "use strict";
  const root = document.documentElement;
  const body = document.body;
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const num = (name, fallback) => Number(body.dataset[name]) || fallback;
  const TIMEOUT = num("timeout", 45) * 1000;
  const RECONNECT = num("reconnect", 3000);
  const STATIC_V = body.dataset.v;
  const reduce = matchMedia("(prefers-reduced-motion: reduce)");
  const $ = (selector, scope = document) => scope.querySelector(selector);
  const $$ = (selector, scope = document) => [...scope.querySelectorAll(selector)];
  const state = {
    paused: false, connected: false, dirty: new Set(), syncing: new Set(), failed: new Set(),
    inflight: null, failures: 0, generation: 0, timer: null, beat: Date.now(),
    stale: true, es: null, lastOk: new Date()
  };
  const modelActions = new Set();
  let periodicMs;
  let periodicTimer;
  const reorder = { status: "idle", mode: null, activeId: null, committed: [], draft: [], revision: 0, suppressClick: false };

  // ---------- 共通ユーティリティ ----------
  const clock = (date) => date.toLocaleTimeString("ja-JP", { hour12: false });
  const hms = (seconds) => {
    const total = Math.max(0, Math.floor(seconds));
    return [Math.floor(total / 3600), Math.floor(total % 3600 / 60), total % 60].map((v) => String(v).padStart(2, "0")).join(":");
  };
  function toast(message, error = false) {
    const item = document.createElement("div");
    item.className = "toast" + (error ? " toast-error" : "");
    item.textContent = message;
    $("#toasts").append(item);
    setTimeout(() => item.remove(), error ? 9000 : 4500);
  }
  async function api(method, url, data) {
    const response = await fetch(url, {
      method, cache: "no-store",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: data === undefined ? undefined : JSON.stringify(data),
    });
    let json = null;
    try { json = await response.json(); } catch { /* JSONでない応答 */ }
    return { ok: response.ok, status: response.status, json };
  }
  const errorText = (result) => (result.json && result.json.error && result.json.error.message) || "処理を完了できませんでした";

  // ---------- 鮮度・表示停止 ----------
  const fresh = $("#freshness");
  function showFresh() {
    if (!fresh) return;
    const time = clock(state.lastOk);
    fresh.dataset.stale = String(state.stale || state.paused);
    fresh.textContent = state.paused ? `表示を停止中（表示時点 ${time}）` : state.stale ? `古い情報の可能性（最終取得 ${time}）` : `表示時点 ${time}`;
  }
  function markOk(name) {
    state.failed.delete(name);
    state.syncing.delete(name);
    if (!state.connected || state.failed.size || state.syncing.size) return;
    state.lastOk = new Date();
    state.stale = false;
    showFresh();
    updateBrand(state.recording);
  }
  function markStale() { state.stale = true; showFresh(); updateBrand(state.recording); }

  const pauseButton = $("#pause-toggle");
  function setPaused(paused) {
    state.paused = paused;
    if (paused) state.generation += 1;
    root.dataset.paused = String(paused);
    pauseButton.setAttribute("aria-pressed", String(paused));
    pauseButton.textContent = paused ? "表示を再開" : "表示を一時停止";
    showFresh();
    updateBrand(state.recording);
    if (!paused) markAll();
  }
  if (pauseButton) pauseButton.addEventListener("click", () => setPaused(!state.paused));

  // ---------- 録画状態（ロゴ・favicon 6状態・上部バッジ） ----------
  const brand = $("#brand-logo");
  const favicon = $("#favicon");
  function updateBrand(count, iconOverride) {
    if (count === undefined || !brand) return;
    const staleError = state.stale && !state.paused;
    const still = state.paused || reduce.matches || staleError;
    const logo = (!staleError && count) ? (still ? "brand-recording" : "brand-recording-pulse") : "brand-default";
    let icon = iconOverride;
    if (!icon) {
      if (staleError || count === null) icon = "error";
      else if (state.stopping) icon = "transition";
      else if (count) icon = "recording";
      else if (state.processing) icon = "processing";
      else icon = "monitoring";
    }
    brand.src = `/static/icons/${logo}.svg?v=${STATIC_V}`;
    favicon.href = `/static/icons/favicon-${icon}.svg?v=${STATIC_V}`;
  }
  function badge(kind, label, pulse) {
    const span = document.createElement("span");
    span.className = `badge badge-${kind}${pulse ? " pulse" : ""}`;
    const dot = document.createElement("i");
    dot.setAttribute("aria-hidden", "true");
    if (kind === "error") { dot.className = "mark"; dot.textContent = "✕"; }
    span.append(dot, label);
    return span;
  }
  function showRecording(count) {
    state.recording = count;
    updateBrand(count);
    const top = $("#top-badge");
    const key = `${count}:${Boolean(state.stopping)}:${Boolean(state.processing)}`;
    if (top && top.dataset.renderedState !== key) {
      top.dataset.renderedState = key;
      if (state.stopping) top.replaceChildren(badge("idle", "停止中"));
      else if (count === null) top.replaceChildren(badge("error", "状態不明"));
      else if (count) top.replaceChildren(badge("rec", `録画中 ${count}件`, true));
      else if (state.processing) top.replaceChildren(badge("cmt", "字幕処理中", true));
      else top.replaceChildren(badge("idle", "録画なし"));
    }
  }
  reduce.addEventListener("change", () => updateBrand(state.recording));

  // ---------- 領域の部分更新 ----------
  const regionEl = (name) => document.querySelector(`[data-region="${name}"]`);
  function markAll() {
    state.syncing = new Set($$("[data-region]").map((el) => el.dataset.region));
    state.syncing.forEach((name) => state.dirty.add(name));
    markStale();
    schedule(0);
  }
  function markRegions(names) {
    for (const el of $$("[data-region]")) {
      const on = (el.dataset.on || "").split(" ");
      if (names.includes("*") || names.some((name) => on.includes(name))) state.dirty.add(el.dataset.region);
    }
    schedule(0);
  }
  function busy(el) {
    if (document.querySelector("dialog[open]")) return true;
    if (el.dataset.region === "models" && modelActions.size) return true;
    if (reorder.status !== "idle" && el.dataset.region === "streamers") return true;
    const active = document.activeElement;
    if (active && el.contains(active) && active.matches("input, select, textarea, button, a[href], [tabindex]")) return true;
    const selection = getSelection();
    return Boolean(selection && !selection.isCollapsed
      && (el.contains(selection.anchorNode) || el.contains(selection.focusNode)));
  }
  function schedule(delay) {
    clearTimeout(state.timer);
    if (!state.dirty.size) return;
    state.timer = setTimeout(flush, delay);
  }
  async function flush() {
    if (state.paused || state.inflight || document.hidden) return;
    const name = [...state.dirty].find((candidate) => { const el = regionEl(candidate); return el && !busy(el); });
    if (!name) { state.dirty = new Set([...state.dirty].filter((candidate) => regionEl(candidate))); return; }
    const el = regionEl(name);
    state.dirty.delete(name);
    state.inflight = el;
    const generation = state.generation;
    const url = el.dataset.src;
    const canApply = () => state.generation === generation && !state.paused && !document.hidden
      && regionEl(name) === el && el.dataset.src === url && !busy(el);
    try {
      const response = await fetch(url, { cache: "no-store" });
      const jsonRegion = name === "shell" || name === "models";
      const content = await (jsonRegion ? response.json() : response.text());
      if (!response.ok && !(name === "shell" && content.stopping)) throw new Error(String(response.status));
      if (!canApply()) {
        state.dirty.add(name);
        return;
      }
      if (name === "shell") {
        setPeriodicRefresh(content.refresh_slow_ms);
        state.processing = Boolean(content.processing_active);
        state.stopping = Boolean(content.stopping);
        showRecording(response.ok ? content.recording_count : 0);
      } else if (name === "models") {
        showModels(content.models);
      } else {
        el.innerHTML = content;
        tick();
      }
      state.failures = 0;
      markOk(name);
    } catch {
      state.dirty.add(name);
      if (canApply()) {
        state.failed.add(name);
        state.failures += 1;
        markStale();
      }
    } finally {
      state.inflight = null;
      schedule(state.failures ? Math.min(30000, 1000 * 2 ** state.failures) : 0);
    }
  }
  document.addEventListener("close", () => schedule(0), true);
  for (const type of ["focusin", "pointerdown", "keydown"]) {
    document.addEventListener(type, (event) => {
      if (state.inflight?.contains(event.target)) state.generation += 1;
    }, true);
  }
  document.addEventListener("focusout", () => schedule(0));
  document.addEventListener("selectionchange", () => {
    if (state.inflight && busy(state.inflight)) state.generation += 1;
    if (state.dirty.size) schedule(400);
  });
  document.addEventListener("visibilitychange", () => {
    state.generation += 1;
    if (!document.hidden) markAll();
  });
  new MutationObserver((records) => {
    if (records.some(({ target, oldValue }) => target.matches("dialog") && oldValue === null)) {
      state.generation += 1;
    }
  }).observe(body, { subtree: true, attributes: true, attributeFilter: ["open"], attributeOldValue: true });

  // ---------- SSE ----------
  function connect() {
    if (!$("[data-region]")) return;
    if (state.es) state.es.close();
    state.connected = false;
    const es = new EventSource("/api/v1/events");
    state.es = es;
    const beat = () => { state.beat = Date.now(); };
    es.addEventListener("ready", () => {
      state.generation += 1;
      state.connected = true;
      beat();
      markAll();
    });
    es.addEventListener("heartbeat", beat);
    es.addEventListener("change", (event) => {
      beat();
      const names = JSON.parse(event.data).regions;
      markRegions(names);
    });
    es.onerror = () => {
      state.connected = false;
      state.generation += 1;
      markStale();
    };
  }
  function setPeriodicRefresh(interval) {
    if (!Number.isInteger(interval) || interval < 100 || interval > 3600000 || periodicMs === interval) return;
    const periodic = $$('[data-region][data-periodic="true"]');
    if (!periodic.length) return;
    periodicMs = interval;
    clearInterval(periodicTimer);
    periodicTimer = setInterval(() => {
      if (!state.paused && !document.hidden) {
        periodic.forEach((el) => state.dirty.add(el.dataset.region));
        schedule(0);
      }
    }, interval);
  }
  setPeriodicRefresh(num("slow", 5000));
  setInterval(() => {
    if (!state.paused && Date.now() - state.beat > TIMEOUT) { markStale(); connect(); state.beat = Date.now(); }
  }, Math.max(1000, RECONNECT));

  // ---------- 経過時間（確認済みの開始時刻から1秒周期で描画） ----------
  function tick() {
    if (state.paused) return;
    const now = Date.now();
    for (const el of $$("[data-elapsed-from]")) el.textContent = hms((now - Date.parse(el.dataset.elapsedFrom)) / 1000);
    for (const el of $$("[data-elapsed-total]")) {
      const starts = el.dataset.elapsedTotal.split(",").filter(Boolean);
      el.textContent = hms(starts.reduce((sum, value) => sum + (now - Date.parse(value)) / 1000, 0));
    }
  }
  setInterval(tick, 1000);

  // ---------- ダイアログ ----------
  const requestId = () => crypto.randomUUID().replaceAll("-", "");
  document.addEventListener("click", (event) => {
    const open = event.target.closest("[data-open]");
    if (open && !open.disabled) {
      const dialog = document.getElementById(open.dataset.open);
      dialog.showModal();
      const input = $("input", dialog);
      if (input) { input.focus(); }
      return;
    }
    if (event.target.closest("[data-close]")) { event.target.closest("dialog").close(); return; }
    const stop = event.target.closest("[data-stop]");
    if (stop) {
      const dialog = $("#stop-dialog");
      dialog.dataset.session = stop.dataset.stop;
      $("#stop-name").textContent = stop.dataset.name;
      $("#stop-error").textContent = "";
      dialog.showModal();
      $("[data-default-focus]", dialog).focus();
    }
  });
  const instant = $("#instant-form");
  if (instant) {
    let rid = requestId();
    $("#instant-url").addEventListener("input", () => { rid = requestId(); });
    instant.addEventListener("submit", async (event) => {
      event.preventDefault();
      const field = $("#instant-url");
      const error = $("#instant-error");
      const url = field.value.trim();
      error.textContent = "";
      field.removeAttribute("aria-invalid");
      if (!url) { error.textContent = "配信URLを入力してください"; field.setAttribute("aria-invalid", "true"); field.focus(); return; }
      const submit = $("#instant-submit");
      submit.disabled = true;
      try {
        const result = await api("POST", "/api/v1/sessions/instant", { url, request_id: rid });
        if (result.ok) { $("#instant-dialog").close(); field.value = ""; rid = requestId(); toast("録画の開始を受け付けました"); markRegions(["sessions", "dashboard"]); }
        else { error.textContent = errorText(result); field.setAttribute("aria-invalid", "true"); field.focus(); }
      } catch { error.textContent = "通信に失敗しました。結果を確認するため、稼働中セッションを確認してください"; }
      finally { submit.disabled = false; }
    });
  }
  const stopForm = $("#stop-form");
  if (stopForm) {
    stopForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const dialog = $("#stop-dialog");
      const submit = $("#stop-submit");
      submit.disabled = true;
      try {
        const result = await api("POST", `/api/v1/sessions/${dialog.dataset.session}/stop`);
        if (result.ok) { dialog.close(); toast("停止を受け付けました。媒体を確定しています"); markRegions(["sessions", "dashboard"]); }
        else $("#stop-error").textContent = errorText(result);
      } catch { $("#stop-error").textContent = "通信に失敗しました。稼働中セッションの状態を確認してください"; }
      finally { submit.disabled = false; }
    });
  }

  // ---------- 設定 ----------
  const settings = $("#settings-root");
  if (settings) initSettings(settings);
  function initSettings(scope) {
    const fields = $$("[data-key]", scope);
    const tabs = $$("[data-cat]", scope);
    const panels = $$("[role=tabpanel]", scope);
    const saveButton = $("#save");
    const discardButton = $("#discard");
    let revision = scope.dataset.revision;
    const read = (field) => field.dataset.kind === "bool" ? field.checked : field.value;
    const initial = (field) => field.dataset.kind === "bool" ? field.dataset.initial === "true" : field.dataset.initial;
    const same = (field) => {
      const now = read(field), before = initial(field);
      if (field.dataset.kind === "number" || field.dataset.kind === "int") return now !== "" && Number(now) === Number(before);
      return now === before;
    };
    const category = (field) => panels.findIndex((panel) => panel.contains(field));
    function refresh() {
      const counts = new Map();
      let errors = 0;
      for (const field of fields) {
        const changed = !same(field);
        $("[data-dirty-mark]", field.closest(".setting-row")).hidden = !changed;
        if (changed) counts.set(category(field), (counts.get(category(field)) || 0) + 1);
        if (field.getAttribute("aria-invalid") === "true") { errors += 1; counts.set(`e${category(field)}`, 1); }
        if (field.dataset.kind === "bool") field.closest("label").lastElementChild.textContent = field.checked ? "有効" : "無効";
      }
      const total = [...counts].filter(([key]) => typeof key === "number").reduce((sum, [, value]) => sum + value, 0);
      tabs.forEach((tab, index) => {
        const mark = $("[data-cat-count]", tab);
        const hasError = counts.has(`e${index}`);
        mark.hidden = !counts.get(index) && !hasError;
        mark.classList.toggle("err", hasError);
        mark.textContent = hasError ? "!" : String(counts.get(index) || "");
      });
      $("#dirty-dot").hidden = !total;
      $("#save-text").textContent = errors ? `入力エラー ${errors}件（未保存 ${total}件）` : total ? `未保存 ${total}件` : $("#save-text").dataset.result || "変更なし";
      saveButton.disabled = !total;
      discardButton.disabled = !total;
      window.onbeforeunload = total ? (event) => { event.preventDefault(); } : null;
    }
    function selectTab(index, focus, syncHash = true) {
      if (index < 0 || index >= tabs.length) return;
      tabs.forEach((tab, i) => { tab.setAttribute("aria-selected", String(i === index)); tab.tabIndex = i === index ? 0 : -1; });
      panels.forEach((panel, i) => { panel.hidden = i !== index; });
      if (syncHash && location.hash !== `#cat-${index}`) history.replaceState(null, "", `#cat-${index}`);
      if (focus) tabs[index].focus();
    }
    const hashMatch = /^#cat-(\d+)$/.exec(location.hash);
    if (hashMatch) selectTab(Number(hashMatch[1]), false, false);
    tabs.forEach((tab, index) => {
      tab.addEventListener("click", () => selectTab(index));
      tab.addEventListener("keydown", (event) => {
        const move = { ArrowDown: 1, ArrowUp: -1, ArrowRight: 1, ArrowLeft: -1 }[event.key];
        if (move) { event.preventDefault(); selectTab((index + move + tabs.length) % tabs.length, true); }
      });
    });
    fields.forEach((field) => field.addEventListener("input", () => { clearError(field); delete $("#save-text").dataset.result; refresh(); }));
    function clearError(field) {
      field.removeAttribute("aria-invalid");
      $(`[data-error-for="${field.dataset.key}"]`, scope).textContent = "";
    }
    discardButton.addEventListener("click", () => {
      for (const field of fields) {
        if (field.dataset.kind === "bool") field.checked = initial(field); else field.value = field.dataset.initial;
        clearError(field);
      }
      delete $("#save-text").dataset.result;
      refresh();
    });
    async function performSave(values, confirmExpansion) {
      saveButton.disabled = true;
      $("#save-text").textContent = "保存中…";
      let result;
      try {
        const payload = confirmExpansion ? { revision, values, confirm_retention_expansion: true } : { revision, values };
        result = await api("PUT", "/api/v1/settings", payload);
      } catch {
        $("#save-text").textContent = "通信に失敗しました。保存結果を確認するため、ページを再読み込みしてください（入力は保持しています）";
        saveButton.disabled = false;
        return;
      }
      if (result.ok) {
        revision = result.json.revision;
        for (const field of fields) { if (field.dataset.key in values) field.dataset.initial = field.dataset.kind === "bool" ? String(field.checked) : field.value; fields.forEach(clearError); }
        const pending = result.json.pending_restart.length;
        $("#save-text").dataset.result = pending ? `保存しました（再起動後に反映される設定 ${pending}件）` : "保存しました";
        refresh();
        toast("設定を保存しました");
        return;
      }
      const fieldErrors = (result.json && result.json.error && result.json.error.fields) || {};
      for (const field of fields) {
        if (fieldErrors[field.dataset.key]) {
          field.setAttribute("aria-invalid", "true");
          $(`[data-error-for="${field.dataset.key}"]`, scope).textContent = fieldErrors[field.dataset.key];
        }
      }
      refresh();
      $("#save-text").textContent = `${errorText(result)}（入力は保持しています）`;
      saveButton.disabled = false;
      const first = fields.find((field) => field.getAttribute("aria-invalid") === "true");
      if (first) { selectTab(category(first)); first.focus(); }
    }
    let pendingExpansionValues = null;
    const rcDialog = $("#retention-confirm-dialog");
    const rcForm = $("#retention-confirm-form");
    if (rcForm) {
      rcForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        rcDialog.close();
        if (pendingExpansionValues) {
          const vals = pendingExpansionValues;
          pendingExpansionValues = null;
          await performSave(vals, true);
        }
      });
    }
    saveButton.addEventListener("click", async () => {
      const values = {};
      for (const field of fields) {
        if (same(field)) continue;
        const raw = read(field);
        values[field.dataset.key] = ["number", "int"].includes(field.dataset.kind) ? (raw === "" ? raw : Number(raw)) : raw;
      }
      const autoField = $('[data-key="storage.auto_delete_enabled"]', scope);
      const daysField = $('[data-key="storage.archive_retention_days"]', scope);
      const oldEn = initial(autoField), newEn = read(autoField);
      const oldDays = Number(initial(daysField)), newDays = Number(read(daysField));
      const expanding = Boolean(newEn && newDays > 0 && (!oldEn || oldDays <= 0 || newDays < oldDays));
      if (expanding && rcDialog) {
        pendingExpansionValues = values;
        rcDialog.showModal();
        $("[data-default-focus]", rcDialog).focus();
        return;
      }
      await performSave(values, false);
    });
    for (const form of $$("[data-secret]", scope)) {
      const ref = form.dataset.secret;
      const input = $("input", form);
      const message = $(".field-error", form);
      const status = $("[data-secret-state]", form);
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        message.textContent = "";
        if (!input.value) { message.textContent = "値を入力してください（空欄では変更しません）"; return; }
        const result = await api("PUT", `/api/v1/credentials/${ref}`, { value: input.value });
        if (result.ok) { input.value = ""; status.textContent = "設定済み（再起動後に反映）"; $("[data-secret-delete]", form).disabled = false; toast("認証情報を保存しました。再起動後に反映されます"); }
        else message.textContent = errorText(result);
      });
      $("[data-secret-delete]", form).addEventListener("click", async () => {
        const result = await api("DELETE", `/api/v1/credentials/${ref}`);
        if (result.ok) { status.textContent = "未設定（再起動後に反映）"; $("[data-secret-delete]", form).disabled = true; toast("認証情報を削除しました"); }
        else message.textContent = errorText(result);
      });
    }
    refresh();
  }

  function showModels(models, targetName) {
      for (const m of models || []) {
        if (targetName && m.name !== targetName) continue;
        const row = $(`[data-model-row="${m.name}"]`);
        if (!row) continue;
        const meta = $("[data-model-meta]", row);
        if (meta) meta.textContent = m.revision ? `${m.repo_id} · rev ${m.revision}` : m.repo_id;
        const err = $("[data-model-error]", row);
        if (err) { err.textContent = m.error || ""; err.hidden = !m.error; }
        const badgeBox = $("[data-model-badge]", row);
        if (badgeBox) {
          if (m.state === "ready") badgeBox.replaceChildren(badge("live", "取得済み"));
          else if (m.state === "downloading") badgeBox.replaceChildren(badge("cmt", "取得中", true));
          else if (m.state === "failed") badgeBox.replaceChildren(badge("error", "取得失敗"));
          else badgeBox.replaceChildren(badge("idle", "未取得"));
        }
        const btn = $("[data-model-download]", row);
        if (btn) {
          btn.disabled = m.state === "ready" || m.state === "downloading";
          btn.textContent = m.state === "failed" ? "再試行" : "モデルを取得";
        }
      }
  }

  // ---------- 配信者管理・共通並べ替え状態（設計§15.2：drag/keyboard/pointer共通） ----------
  const announce = (text) => { const el = $("#reorder-live"); if (el) el.textContent = text; };
  function reorderRows() {
    const tbody = $("#streamers-tbody");
    return tbody ? $$("tr[data-streamer-id]", tbody) : [];
  }
  function syncReorderUI() {
    const table = $("#streamers-table");
    if (!table) return;
    const editing = reorder.status === "editing";
    const saving = reorder.status === "saving";
    table.dataset.reordering = String(editing);
    const cancelBtn = $("#reorder-cancel");
    const saveBtn = $("#reorder-save");
    if (cancelBtn) { cancelBtn.hidden = !(editing || saving); cancelBtn.disabled = saving; }
    if (saveBtn) { saveBtn.hidden = !(editing || saving); saveBtn.disabled = saving; }
    for (const row of reorderRows()) {
      const id = Number(row.dataset.streamerId);
      const selected = editing && reorder.activeId === id;
      row.classList.toggle("reorder-selected", selected);
      const handle = $("[data-handle]", row);
      if (handle) handle.setAttribute("aria-pressed", String(selected));
    }
  }
  function startReorder(id, mode) {
    const table = $("#streamers-table");
    if (!table || table.dataset.canReorder !== "true" || reorder.status === "saving") return false;
    if (reorder.status === "idle") {
      reorder.committed = reorderRows().map((r) => Number(r.dataset.streamerId));
      reorder.draft = [...reorder.committed];
      reorder.revision = Number(table.dataset.orderRev || 0);
    }
    reorder.status = "editing";
    reorder.mode = mode;
    reorder.activeId = id;
    syncReorderUI();
    return true;
  }
  function applyDraftDom(orderIds) {
    const tbody = $("#streamers-tbody");
    if (!tbody) return;
    const map = new Map(reorderRows().map((r) => [Number(r.dataset.streamerId), r]));
    for (const id of orderIds) {
      const row = map.get(id);
      if (row) tbody.appendChild(row);
    }
  }
  function moveReorder(targetIndex) {
    if (reorder.status !== "editing" || reorder.activeId === null) return;
    const from = reorder.draft.indexOf(reorder.activeId);
    if (from < 0 || targetIndex < 0 || targetIndex >= reorder.draft.length || from === targetIndex) return;
    reorder.draft.splice(from, 1);
    reorder.draft.splice(targetIndex, 0, reorder.activeId);
    applyDraftDom(reorder.draft);
    syncReorderUI();
    const handle = $(`[data-handle="${reorder.activeId}"]`);
    if (handle && reorder.mode !== "drag") handle.focus();
    announce(`${targetIndex + 1} 番目へ移動しました（未確定）`);
  }
  function cancelReorder() {
    if (reorder.status !== "editing") return;
    const restoreId = reorder.activeId;
    applyDraftDom(reorder.committed);
    reorder.status = "idle"; reorder.mode = null; reorder.activeId = null; reorder.draft = [];
    syncReorderUI();
    const handle = restoreId ? $(`[data-handle="${restoreId}"]`) : null;
    if (handle) handle.focus();
    announce("並び替えを取り消しました");
    if (state.dirty.size) schedule(0);
  }
  async function commitReorder() {
    if (reorder.status !== "editing") return;
    const changed = reorder.draft.some((id, i) => id !== reorder.committed[i]);
    if (!changed) { cancelReorder(); return; }
    const focusId = reorder.activeId;
    reorder.status = "saving";
    syncReorderUI();
    let result;
    try {
      result = await api("PUT", "/api/v1/streamers/order", { ordered_ids: reorder.draft, revision: reorder.revision });
    } catch {
      reorder.status = "reconciling";
      toast("通信に失敗しました。最新の並び順を再確認します", true);
      reorder.status = "idle"; reorder.activeId = null; reorder.mode = null;
      markRegions(["streamers"]);
      return;
    }
    if (result.ok) {
      const table = $("#streamers-table");
      if (table) table.dataset.orderRev = String(result.json.order_revision);
      reorder.committed = [...reorder.draft];
      reorder.revision = result.json.order_revision;
      reorder.status = "idle"; reorder.mode = null; reorder.activeId = null;
      syncReorderUI();
      const handle = focusId ? $(`[data-handle="${focusId}"]`) : null;
      if (handle) handle.focus();
      announce("並び順を保存しました");
      toast("配信者の並び順を保存しました");
      if (state.dirty.size) schedule(0);
      return;
    }
    reorder.status = "reconciling";
    toast(errorText(result), true);
    applyDraftDom(reorder.committed);
    reorder.status = "idle"; reorder.mode = null; reorder.activeId = null;
    syncReorderUI();
    markRegions(["streamers"]);
  }

  // ドラッグ・キーボード・ハンドル選択/移動先クリックの共通イベントアダプター
  document.addEventListener("dragstart", (event) => {
    const handle = event.target.closest("[data-handle]");
    if (!handle) return;
    const id = Number(handle.dataset.handle);
    if (!startReorder(id, "drag")) { event.preventDefault(); return; }
    reorder.suppressClick = true;
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", String(id));
  });
  document.addEventListener("dragover", (event) => {
    if (reorder.status !== "editing" || reorder.mode !== "drag") return;
    const row = event.target.closest("tr[data-streamer-id]");
    if (!row) return;
    event.preventDefault();
    const targetIdx = reorder.draft.indexOf(Number(row.dataset.streamerId));
    if (targetIdx >= 0) moveReorder(targetIdx);
  });
  document.addEventListener("dragend", () => {
    if (reorder.status === "editing" && reorder.mode === "drag") commitReorder();
    setTimeout(() => { reorder.suppressClick = false; }, 120);
  });
  document.addEventListener("keydown", (event) => {
    const handle = event.target.closest("[data-handle]");
    if (!handle) {
      if (event.key === "Escape" && reorder.status === "editing") { event.preventDefault(); cancelReorder(); }
      return;
    }
    const id = Number(handle.dataset.handle);
    if (event.key === " " || event.key === "Enter") {
      event.preventDefault();
      if (reorder.status === "idle") { startReorder(id, "keyboard"); announce("並べ替えを開始しました。上下矢印で移動、Enterで確定、Escapeで取消"); }
      else if (reorder.status === "editing") commitReorder();
    } else if (event.key === "Escape" && reorder.status === "editing") {
      event.preventDefault(); cancelReorder();
    } else if ((event.key === "ArrowUp" || event.key === "ArrowDown") && reorder.status === "editing" && reorder.activeId === id) {
      event.preventDefault();
      const idx = reorder.draft.indexOf(id);
      moveReorder(idx + (event.key === "ArrowUp" ? -1 : 1));
    }
  });
  document.addEventListener("click", async (event) => {
    if (event.target.closest("#reorder-save")) { commitReorder(); return; }
    if (event.target.closest("#reorder-cancel")) { cancelReorder(); return; }
    const handle = event.target.closest("[data-handle]");
    if (handle) {
      if (reorder.suppressClick) return;
      const id = Number(handle.dataset.handle);
      if (reorder.status === "idle") { startReorder(id, "pointer"); announce("移動先の行をクリックするか「順序を保存」を押してください"); }
      else if (reorder.activeId === id) { cancelReorder(); }
      else { moveReorder(reorder.draft.indexOf(id)); }
      return;
    }
    if (reorder.status === "editing" && reorder.mode === "pointer") {
      const row = event.target.closest("tr[data-streamer-id]");
      if (row && !event.target.closest("button, input, label, a")) {
        const idx = reorder.draft.indexOf(Number(row.dataset.streamerId));
        if (idx >= 0) { moveReorder(idx); commitReorder(); }
        return;
      }
    }
    const orderMode = event.target.closest("[data-order-mode]");
    if (orderMode) {
      const result = await api("PUT", "/api/v1/streamers/order-mode", { mode: orderMode.dataset.orderMode });
      if (result.ok) { location.reload(); } else { toast(errorText(result), true); }
      return;
    }
    const editBtn = event.target.closest("[data-edit-streamer]");
    if (editBtn) {
      const row = editBtn.closest("tr[data-streamer-id]");
      const dialog = $("#streamer-edit-dialog");
      dialog.dataset.streamerId = row.dataset.streamerId;
      $("#se-target").textContent = `${row.dataset.platform} · @${row.dataset.nid}（IDは変更できません）`;
      $("#se-name").value = row.dataset.name;
      $("#se-mon").checked = row.dataset.mon === "true";
      $("#se-rec").checked = row.dataset.rec === "true";
      $("#se-rec").disabled = !$("#se-mon").checked;
      $("#se-err").textContent = "";
      dialog.showModal();
      $("#se-name").focus();
      return;
    }
    const delBtn = event.target.closest("[data-del-streamer]");
    if (delBtn) {
      const dialog = $("#streamer-del-dialog");
      dialog.dataset.streamerId = delBtn.dataset.delStreamer;
      $("#sd-name").textContent = delBtn.dataset.delName;
      $("#sd-err").textContent = "";
      dialog.showModal();
      $("[data-default-focus]", dialog).focus();
      return;
    }
    const checkBtn = event.target.closest("[data-check-streamer]");
    if (checkBtn) {
      checkBtn.disabled = true;
      const result = await api("POST", `/api/v1/streamers/${checkBtn.dataset.checkStreamer}/check`);
      checkBtn.disabled = false;
      if (result.ok) { toast(`状態確認：${result.json.state}${result.json.reason ? "（" + result.json.reason + "）" : ""}`); markRegions(["streamers"]); }
      else toast(errorText(result), true);
      return;
    }
    const regenCmt = event.target.closest("[data-regen-comment]");
    if (regenCmt) {
      regenCmt.disabled = true;
      const result = await api("POST", `/api/v1/segments/${regenCmt.dataset.regenComment}/comment-srt`, { sync_offset_ms: Number(regenCmt.dataset.offset || 0) });
      regenCmt.disabled = false;
      if (result.ok) { toast("コメントSRTを再生成しました"); location.reload(); }
      else toast(errorText(result), true);
      return;
    }
    const regenSp = event.target.closest("[data-regen-speech]");
    if (regenSp) {
      regenSp.disabled = true;
      const result = await api("POST", `/api/v1/segments/${regenSp.dataset.regenSpeech}/speech`);
      if (result.ok) { toast("音声SRTの再生成を受け付けました"); markRegions(["speech", "dashboard"]); }
      else { regenSp.disabled = false; toast(errorText(result), true); }
      return;
    }
    const regenAss = event.target.closest("[data-regen-ass]");
    if (regenAss) {
      regenAss.disabled = true;
      const result = await api("POST", `/api/v1/segments/${regenAss.dataset.regenAss}/ass`);
      regenAss.disabled = false;
      if (result.ok) { toast("統合ASSの再生成を受け付けました"); markRegions(["speech"]); }
      else toast(errorText(result), true);
      return;
    }
    if (event.target.closest("#retry-failed-speech")) {
      const btn = $("#retry-failed-speech");
      btn.disabled = true;
      const result = await api("POST", "/api/v1/speech/retry-failed");
      if (result.ok) { toast(`失敗・保留の音声字幕 ${result.json.queued} 件を再試行キューへ追加しました`); markRegions(["speech", "dashboard"]); }
      else { btn.disabled = false; toast(errorText(result), true); }
      return;
    }
    const modelDl = event.target.closest("[data-model-download]");
    if (modelDl) {
      const name = modelDl.dataset.modelDownload;
      modelDl.disabled = true;
      modelActions.add(name);
      if (state.inflight?.dataset.region === "models") state.generation += 1;
      let accepted = false;
      try {
        const result = await api("POST", `/api/v1/models/${name}/download`);
        accepted = result.ok;
        if (accepted) toast(result.json.message || "モデル取得を受け付けました");
        else toast(errorText(result), true);
        const response = await fetch("/api/v1/models", { cache: "no-store" });
        if (response.ok) showModels((await response.json()).models, name);
        else if (!accepted) modelDl.disabled = false;
      } catch {
        if (!accepted) {
          modelDl.disabled = false;
          toast("モデル取得の結果を確認できませんでした", true);
        }
      } finally {
        modelActions.delete(name);
        state.dirty.add("models");
        schedule(0);
      }
      return;
    }
    const copyBtn = event.target.closest("[data-copy-target]");
    if (copyBtn) {
      const target = document.getElementById(copyBtn.dataset.copyTarget);
      if (target && navigator.clipboard) {
        try { await navigator.clipboard.writeText(target.textContent.trim()); toast("パスをコピーしました"); }
        catch { toast("クリップボードへコピーできませんでした", true); }
      }
    }
  });
  document.addEventListener("change", async (event) => {
    const mon = event.target.closest("[data-toggle-mon]");
    if (mon) {
      const id = mon.dataset.toggleMon;
      const result = await api("PATCH", `/api/v1/streamers/${id}`, { monitoring_enabled: mon.checked });
      if (result.ok) {
        const rec = $(`[data-toggle-rec="${id}"]`);
        if (rec) rec.disabled = !mon.checked;
        mon.closest("label").lastElementChild.textContent = mon.checked ? "ON" : "OFF";
        toast(mon.checked ? "監視をONにしました" : "監視をOFFにしました（自動録画設定は保持されます）");
        markRegions(["streamers", "dashboard"]);
      } else {
        mon.checked = !mon.checked;
        toast(errorText(result), true);
      }
      return;
    }
    const rec = event.target.closest("[data-toggle-rec]");
    if (rec) {
      const id = rec.dataset.toggleRec;
      const result = await api("PATCH", `/api/v1/streamers/${id}`, { recording_enabled: rec.checked });
      if (result.ok) {
        rec.closest("label").lastElementChild.textContent = rec.checked ? "ON" : "OFF";
        toast(rec.checked ? "自動録画（コメント収集含む）をONにしました" : "自動録画をOFFにしました");
        markRegions(["streamers", "dashboard"]);
      } else {
        rec.checked = !rec.checked;
        toast(errorText(result), true);
      }
      return;
    }
    if (event.target.id === "sa-mon") { $("#sa-rec").disabled = !event.target.checked; }
    if (event.target.id === "se-mon") { $("#se-rec").disabled = !event.target.checked; }
  });

  const addStreamerForm = $("#streamer-add-form");
  if (addStreamerForm) {
    addStreamerForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const err = $("#sa-err"); err.textContent = "";
      const submit = $("#sa-submit"); submit.disabled = true;
      try {
        const payload = {
          platform: $("#sa-platform").value,
          identifier: $("#sa-id").value,
          display_name: $("#sa-name").value || null,
          monitoring_enabled: $("#sa-mon").checked,
          recording_enabled: $("#sa-rec").checked,
        };
        const result = await api("POST", "/api/v1/streamers", payload);
        if (result.ok) { $("#streamer-add-dialog").close(); addStreamerForm.reset(); $("#sa-rec").disabled = false; toast("配信者を追加しました"); markRegions(["streamers"]); }
        else err.textContent = errorText(result);
      } finally { submit.disabled = false; }
    });
  }
  const editStreamerForm = $("#streamer-edit-form");
  if (editStreamerForm) {
    editStreamerForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const dialog = $("#streamer-edit-dialog");
      const err = $("#se-err"); err.textContent = "";
      const submit = $("#se-submit"); submit.disabled = true;
      try {
        const payload = { display_name: $("#se-name").value, monitoring_enabled: $("#se-mon").checked };
        if (!$("#se-rec").disabled) payload.recording_enabled = $("#se-rec").checked;
        const result = await api("PATCH", `/api/v1/streamers/${dialog.dataset.streamerId}`, payload);
        if (result.ok) { dialog.close(); toast("配信者を更新しました"); markRegions(["streamers"]); }
        else err.textContent = errorText(result);
      } finally { submit.disabled = false; }
    });
  }
  const delStreamerForm = $("#streamer-del-form");
  if (delStreamerForm) {
    delStreamerForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const dialog = $("#streamer-del-dialog");
      const submit = $("#sd-submit"); submit.disabled = true;
      try {
        const result = await api("DELETE", `/api/v1/streamers/${dialog.dataset.streamerId}`);
        if (result.ok) { dialog.close(); toast("配信者を削除しました（履歴は保持されます）"); markRegions(["streamers"]); }
        else $("#sd-err").textContent = errorText(result);
      } finally { submit.disabled = false; }
    });
  }

  // ---------- M6 保守操作（ストレージ照合・DBバックアップ・停止中復元・アーカイブ削除） ----------
  const recStart = $("#reconcile-start");
  if (recStart) {
    recStart.addEventListener("click", async () => {
      recStart.disabled = true;
      const result = await api("POST", "/api/v1/storage/reconcile");
      recStart.disabled = false;
      if (result.ok) { toast("ストレージ照合を開始しました"); setTimeout(() => location.reload(), 600); }
      else toast(errorText(result), true);
    });
  }
  const recCancel = $("#reconcile-cancel");
  if (recCancel) {
    recCancel.addEventListener("click", async () => {
      const result = await api("POST", "/api/v1/storage/reconcile/cancel");
      if (result.ok) toast("ストレージ照合の取消を受け付けました");
      else toast(errorText(result), true);
    });
  }
  const backupForm = $("#backup-form");
  if (backupForm) {
    backupForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const err = $("#backup-err"); err.textContent = "";
      const btn = $("#backup-submit"); btn.disabled = true;
      try {
        const result = await api("POST", "/api/v1/maintenance/backup", { destination: $("#backup-dest").value });
        if (result.ok) toast(`DBバックアップを作成しました（${result.json.size_bytes} bytes）`);
        else err.textContent = errorText(result);
      } finally { btn.disabled = false; }
    });
  }
  const restoreInspect = $("#restore-inspect");
  const restoreForm = $("#restore-form");
  if (restoreInspect && restoreForm) {
    restoreInspect.addEventListener("click", async () => {
      const err = $("#restore-err"); err.textContent = "";
      const info = $("#restore-info"); info.textContent = "";
      $("#restore-stage").disabled = true;
      const result = await api("POST", "/api/v1/maintenance/restore/inspect", { candidate_path: $("#restore-cand").value });
      if (result.ok) {
        info.textContent = `検査OK：セッション ${result.json.sessions}件 · 配信者 ${result.json.streamers}件 · スキーマ版 ${result.json.schema_revision}`;
        $("#restore-stage").disabled = false;
      } else { err.textContent = errorText(result); }
    });
    restoreForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const err = $("#restore-err"); err.textContent = "";
      const btn = $("#restore-stage"); btn.disabled = true;
      try {
        const result = await api("POST", "/api/v1/maintenance/restore/stage", { candidate_path: $("#restore-cand").value });
        if (result.ok) { $("#restore-info").textContent = result.json.next_step; toast("停止中復元を予約しました"); }
        else err.textContent = errorText(result);
      } finally { btn.disabled = false; }
    });
  }
  const protForm = $("#protection-form");
  if (protForm) {
    protForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const err = $("#prot-err"); err.textContent = "";
      const btn = $("#prot-submit"); btn.disabled = true;
      try {
        const roots = $("#prot-roots").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
        const confirmed = $("#prot-confirmed").checked;
        const result = await api("PUT", "/api/v1/settings/protection", {
          existing_recording_roots: roots,
          existing_roots_confirmed: confirmed,
        });
        if (result.ok) { toast("保護対象ルートの確認を保存しました"); setTimeout(() => location.reload(), 400); }
        else err.textContent = errorText(result);
      } finally { btn.disabled = false; }
    });
  }
  const restartStage = $("#restart-stage");
  if (restartStage) {
    restartStage.addEventListener("click", async () => {
      restartStage.disabled = true;
      const result = await api("POST", "/api/v1/maintenance/restart/stage");
      restartStage.disabled = false;
      if (result.ok) {
        const info = $("#restart-info");
        if (info) info.textContent = result.json.next_step;
        toast("バックエンド再起動を予約しました");
      } else {
        toast(errorText(result), true);
      }
    });
  }
  const archDelForm = $("#archive-del-form");
  if (archDelForm) {
    archDelForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const dialog = $("#archive-del-dialog");
      const err = $("#ad-err"); err.textContent = "";
      const btn = $("#ad-submit"); btn.disabled = true;
      try {
        const result = await api("DELETE", `/api/v1/sessions/${dialog.dataset.sessionId}`);
        if (result.ok) { toast("アーカイブを完全に削除しました"); location.href = "/recordings"; }
        else err.textContent = errorText(result);
      } finally { btn.disabled = false; }
    });
  }

  // ---------- 起動 ----------
  state.recording = Number($("[data-rec-count]")?.dataset.recCount ?? NaN);
  if (Number.isNaN(state.recording)) state.recording = undefined;
  showFresh();
  tick();
  connect();
})();
