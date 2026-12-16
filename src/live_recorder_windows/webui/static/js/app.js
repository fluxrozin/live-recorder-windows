// 共通シェルのクライアント処理：SSE通知→領域単位の部分取得（single-flight・操作中延期・旧応答破棄）、
// 経過時間描画、ダイアログ操作、設定フォーム。外部通信は同一オリジンのみ。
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
    connected: false, dirty: new Set(), syncing: new Set(), failed: new Set(),
    inflight: null, failures: 0, generation: 0, timer: null, beat: Date.now(),
    stale: false, es: null, lastOk: new Date(), timeLabel: ""
  };
  const modelActions = new Set();
  const updatingStreamers = new Set();
  const pointerRegions = new Map();
  const dialogOpeners = new WeakMap();
  const pendingState = new Set();
  const syncDrafts = new Map();
  const actionNotices = new Map();
  let periodicMs;
  let periodicTimer;
  const reorder = { status: "idle", mode: null, activeId: null, committed: [], draft: [], revision: 0, suppressClick: false };

  // ---------- 共通ユーティリティ ----------
  const clock = (date) => date.toLocaleTimeString("ja-JP", {
    timeZone: body.dataset.tz || "UTC", hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const hms = (seconds) => {
    const total = Math.max(0, Math.floor(seconds));
    return [Math.floor(total / 3600), Math.floor(total % 3600 / 60), total % 60].map((v) => String(v).padStart(2, "0")).join(":");
  };
  // トーストは自動で消える。「閉じる」ボタンは置かず、本体のクリックで消す（2026-12-06 利用者判断）。
  // マウスを乗せている間は読めるよう消すのを止める。
  function toast(message, error = false) {
    const item = document.createElement("div");
    item.className = "toast" + (error ? " toast-error" : "");
    item.setAttribute("role", error ? "alert" : "status");
    item.title = "クリックで閉じる";
    item.textContent = message;
    const hold = error ? 9000 : 4500;
    let timer;
    const start = () => { clearTimeout(timer); timer = setTimeout(() => item.remove(), hold); };
    item.addEventListener("click", () => { clearTimeout(timer); item.remove(); });
    item.addEventListener("mouseenter", () => clearTimeout(timer));
    item.addEventListener("mouseleave", start);
    $("#toasts").append(item);
    start();
  }
  async function api(method, url, data, timeout = TIMEOUT) {
    const response = await fetch(url, {
      method, cache: "no-store", signal: AbortSignal.timeout(timeout),
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: data === undefined ? undefined : JSON.stringify(data),
    });
    let json = null;
    try { json = await response.json(); } catch { /* JSONでない応答 */ }
    return { ok: response.ok, status: response.status, json };
  }
  const errorText = (result) => (result.json && result.json.error && result.json.error.message) || "処理を完了できませんでした";

  // ---------- 鮮度 ----------
  const fresh = $("#freshness");
  state.stale = fresh?.dataset.stale === "true";
  state.processingLabel = $("#top-badge")?.dataset.processingLabel || "";
  state.processing = Boolean(state.processingLabel);
  state.timeLabel = (fresh?.textContent.match(/(\d{2}:\d{2}:\d{2})/) || [])[1] || clock(new Date());
  function showFresh() {
    if (!fresh) return;
    // 値が変わったときだけ書く（部分更新のたびに同じ文字を書き直すと、その都度描き直しになる）
    const stale = String(state.stale);
    if (root.dataset.stale !== stale) root.dataset.stale = stale;
    if (fresh.dataset.stale !== stale) fresh.dataset.stale = stale;
    const time = state.timeLabel || clock(state.lastOk);
    const text = `表示時点 ${time}`;
    if (fresh.textContent !== text) fresh.textContent = text;
  }
  function markOk(name) {
    state.failed.delete(name);
    state.syncing.delete(name);
    if (!state.dirty.has(name)) pendingState.delete(name);
    updatePending(name);
    if (!state.connected || state.failed.size || state.syncing.size || pendingState.size) return;
    state.lastOk = new Date();
    state.timeLabel = clock(state.lastOk);
    state.stale = false;
    showFresh();
    showRecording(state.recording);
    tick();
  }
  function markStale() {
    // 非表示タブは取得も描画も延期する。ブラウザが止めた接続を不明にすると、
    // タブの favicon だけが✖になり、トレイの確認済み状態と食い違う。
    if (document.hidden) return;
    state.stale = true;
    showFresh();
    showRecording(state.recording);
  }

  // ---------- 録画状態（ロゴ・favicon 6状態・上部バッジ） ----------
  const brand = $("#brand-logo");
  const favicon = $("#favicon");
  // 再取得を始めただけでは未確認にしない。確認済みの件数・ロゴ・faviconを保ち、
  // 切断・取得失敗・無応答で古くなったときだけ未確認にする。
  const shellUnconfirmed = () => state.stale;
  function updateBrand(count, iconOverride) {
    if (count === undefined || !brand) return;
    const staleError = shellUnconfirmed();
    const still = reduce.matches || staleError;
    const logo = (!staleError && count) ? (still ? "brand-recording" : "brand-recording-pulse") : "brand-default";
    let icon = iconOverride;
    if (!icon) {
      if (staleError || count === null) icon = "error";
      else if (state.stopping) icon = "transition";
      else if (count) icon = "recording";
      else if (state.processing) icon = "processing";
      else icon = "monitoring";
    }
    const sameAsset = (current, path) => current === new URL(path, location.href).href;
    const logoSrc = `/static/icons/${logo}.svg?v=${STATIC_V}`;
    const iconSrc = `/static/icons/favicon-${icon}.svg?v=${STATIC_V}`;
    if (!sameAsset(brand.src, logoSrc)) brand.src = logoSrc;
    if (!sameAsset(favicon.href, iconSrc)) favicon.href = iconSrc;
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
    const unconfirmed = shellUnconfirmed();
    if (count === undefined && !unconfirmed) return;
    if (count !== undefined) state.recording = count;
    const shown = count === undefined ? null : count;
    updateBrand(shown);
    const navRec = $("#nav-rec-count");
    if (navRec) {
      const hide = Boolean(unconfirmed || !shown);
      if (navRec.hidden !== hide) navRec.hidden = hide;
      const n = navRec.querySelector("[data-n]");
      if (n && shown) replaceText(n, String(shown));
    }
    const top = $("#top-badge");
    const label = state.processingLabel || "字幕処理中";
    const key = `${shown}:${Boolean(state.stopping)}:${Boolean(state.processing)}:${label}:${state.activityLabel}:${unconfirmed}`;
    if (top && top.dataset.renderedState !== key) {
      top.dataset.renderedState = key;
      if (unconfirmed) top.replaceChildren(badge("warn", "現在の録画状態は未確認"));
      else if (state.stopping) top.replaceChildren(badge("idle", "停止中"));
      else if (shown === null) top.replaceChildren(badge("error", "状態不明"));
      else if (shown) top.replaceChildren(badge("rec", `録画中 ${shown}件`, true));
      else if (state.activityLabel) top.replaceChildren(badge("waiting", state.activityLabel));
      else if (state.processing) top.replaceChildren(badge("cmt", label, true));
      else top.replaceChildren(badge("idle", "録画していません"));
    }
  }
  reduce.addEventListener("change", () => updateBrand(state.recording));

  // ---------- 領域の部分更新 ----------
  const regionEl = (name) => document.querySelector(`[data-region="${name}"]`);
  // 再取得の開始では鮮度を落とさない。サーバが描いた確認済みのバッジと表示時点を保ち、
  // 切断・取得失敗・無応答のときだけ古い情報にする。失った鮮度は再同期の成功まで戻さない。
  function markAll() {
    state.syncing = new Set($$("[data-region]").map((el) => el.dataset.region));
    state.syncing.forEach((name) => state.dirty.add(name));
    schedule(0);
  }
  function markRegions(names) {
    for (const el of $$("[data-region]")) {
      const on = (el.dataset.on || "").split(" ");
      if (names.includes("*") || names.some((name) => on.includes(name))) {
        const name = el.dataset.region;
        state.dirty.add(name);
        if (!el.hidden && names.some((event) => event !== "metrics" && (event === "*" || on.includes(event)))) {
          pendingState.add(name);
          updatePending(name);
        }
      }
    }
    schedule(0);
  }
  function updatePending(name) {
    if (name !== "shell") return;
    const el = regionEl(name);
    if (!el || el.hidden) return;
    showRecording(state.recording);
  }
  // 延期するのは入力・テキスト選択・開いているダイアログ・並べ替えと処理中の明示操作だけ。
  // 停止ボタンやリンク、表のスクロール枠にフォーカスが残っていても表示は追従する。
  const FOCUS_ATTRS = [
    "data-request-auto-ass", "data-edit-ass",
    "data-stop", "data-edit-streamer", "data-del-streamer", "data-check-streamer", "data-handle",
    "data-regen-comment", "data-export-srt", "data-delete-srt", "data-regen-speech", "data-regen-ass", "data-cancel-speech", "data-cancel-extended-ass", "data-open", "data-order-mode",
    "data-model-download", "data-focus-key", "data-copy-target", "data-preserve-scroll", "data-retitle",
    "data-profile-create", "data-profile-rename", "data-profile-delete", "data-profile-unlink", "data-sample-delete",
  ];
  function focusKey(node) {
    if (!(node instanceof Element) || node === document.body) return null;
    if (node.id) return { kind: "id", value: node.id };
    if (node.matches("summary")) {
      for (const name of ["data-log-entry", "data-view-id"]) {
        if (node.parentElement.hasAttribute(name)) return { kind: "summary", name, value: node.parentElement.getAttribute(name) };
      }
    }
    for (const name of ["data-toggle-mon", "data-toggle-rec"]) {
      const streamer = node.closest("[data-streamer-id]");
      if (streamer && node.hasAttribute(name)) return { kind: "toggle", name, value: streamer.dataset.streamerId };
    }
    for (const name of FOCUS_ATTRS) {
      if (node.hasAttribute(name)) return { kind: "attr", name, value: node.getAttribute(name) ?? "" };
    }
    if (node.matches("a[href]")) return { kind: "href", value: node.getAttribute("href") };
    if (node.matches("[tabindex='0']")) return { kind: "scroll" };
    return { kind: "lost" };
  }
  function focusMatches(el, key) {
    if (!key || key.kind === "lost") return [];
    if (key.kind === "id") {
      const found = el.querySelector(`#${CSS.escape(key.value)}`);
      return found ? [found] : [];
    }
    if (key.kind === "summary") return $$(`details[${key.name}="${CSS.escape(key.value)}"] > summary`, el);
    if (key.kind === "toggle") return $$(`[data-streamer-id="${CSS.escape(key.value)}"] [${key.name}]`, el);
    if (key.kind === "attr") {
      const sel = key.value === "" ? `[${key.name}]` : `[${key.name}="${CSS.escape(key.value)}"]`;
      return $$(sel, el);
    }
    if (key.kind === "href") return $$("a[href]", el).filter((node) => node.getAttribute("href") === key.value);
    const boxes = $$("[tabindex='0']", el);
    return boxes.length === 1 ? boxes : [];
  }
  function restoreFocus(el, key) {
    if (!key || key.kind === "lost") return;
    const active = document.activeElement;
    if (active && active !== document.body && active !== document.documentElement && !el.contains(active)) return;
    const matches = focusMatches(el, key);
    let target = matches.length === 1 ? matches[0] : null;
    if (!target && matches.length === 0 && !["href", "scroll"].includes(key.kind)) target = $("h1[id], h2[id], h3[id]", el);
    if (!target) return;
    if (!matches.includes(target) && !target.hasAttribute("tabindex")) target.tabIndex = -1;
    target.focus({ preventScroll: true });
  }
  function nodeElement(node) {
    if (!node) return null;
    return node.nodeType === 1 ? node : node.parentElement;
  }
  // 閲覧中の本文選択だけ領域を止める。停止ボタンはアイコンと「停止」を含むため、
  // 押しただけでボタン内に範囲が残り、その領域だけが次のクリックまで更新されない。
  function readingSelection(el) {
    const selection = getSelection();
    if (!selection || selection.isCollapsed || !selection.toString()) return false;
    if (!(el.contains(selection.anchorNode) || el.contains(selection.focusNode))) return false;
    const anchor = nodeElement(selection.anchorNode);
    const focus = nodeElement(selection.focusNode);
    const button = anchor?.closest("button");
    return !(button && el.contains(button) && button.contains(anchor) && focus && button.contains(focus));
  }
  function busy(el) {
    if ([...pointerRegions.values()].includes(el) || $("[data-action-running]", el)) return true;
    if ($$("dialog[open]").some((dialog) => el.contains(dialogOpeners.get(dialog) || dialog))) return true;
    if (el.dataset.region === "models" && modelActions.size) return true;
    if (el.dataset.region === "streamers" && updatingStreamers.size) return true;
    if (reorder.status !== "idle" && el.dataset.region === "streamers") return true;
    const active = document.activeElement;
    if (el.dataset.region === "logs" && el.contains(active) && active?.closest("details[data-log-entry][open]")) return true;
    if (active && el.contains(active) && active.matches("input:not([type=checkbox]):not([type=radio]), select, textarea")) return true;
    return readingSelection(el);
  }
  // 新しい部分HTMLが今の表示と同じ形（要素名・子の数）なら、差のある文字と属性だけを直す。
  // 開閉状態（details の open）は保ち、入力欄を含む領域や形が違うときは false を返して全置換に任せる。
  let onCuesPatched = () => {};
  // 時系列の行が差し替わったとき、右列の「選んだ行」を写し直す（字幕ビューワーで設定）。
  let onRowsPatched = () => {};
  function patchRegion(el, html) {
    if (el.querySelector("input:not([data-sample-toggle]), select, textarea")) return false;
    const next = document.createElement("template");
    next.innerHTML = html;
    const same = (a, b) => {
      if (a.nodeType !== b.nodeType || a.nodeName !== b.nodeName || a.childNodes.length !== b.childNodes.length) return false;
      for (let i = 0; i < a.childNodes.length; i += 1) if (!same(a.childNodes[i], b.childNodes[i])) return false;
      return true;
    };
    const holder = { nodeType: 1, nodeName: "#region", childNodes: el.childNodes };
    if (!same(holder, { nodeType: 1, nodeName: "#region", childNodes: next.content.childNodes })) return false;
    const apply = (a, b) => {
      if (a.nodeType !== Node.ELEMENT_NODE) {
        if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue;
        return;
      }
      for (const { name } of [...a.attributes]) {
        if (!b.hasAttribute(name) && !(name === "open" && a.nodeName === "DETAILS")) a.removeAttribute(name);
      }
      for (const { name, value } of b.attributes) if (a.getAttribute(name) !== value) a.setAttribute(name, value);
      for (let i = 0; i < a.childNodes.length; i += 1) apply(a.childNodes[i], b.childNodes[i]);
    };
    for (let i = 0; i < el.childNodes.length; i += 1) apply(el.childNodes[i], next.content.childNodes[i]);
    return true;
  }
  function schedule(delay) {
    clearTimeout(state.timer);
    if (!state.dirty.size) return;
    state.timer = setTimeout(flush, delay);
  }
  async function flush() {
    if (state.inflight || document.hidden) return;
    const name = [...state.dirty].find((candidate) => { const el = regionEl(candidate); return el && !busy(el); });
    if (!name) { state.dirty = new Set([...state.dirty].filter((candidate) => regionEl(candidate))); return; }
    const el = regionEl(name);
    state.dirty.delete(name);
    state.inflight = el;
    const generation = state.generation;
    const url = el.dataset.src;
    const canApply = () => state.generation === generation && !document.hidden
      && regionEl(name) === el && el.dataset.src === url && !busy(el);
    try {
      const response = await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(TIMEOUT) });
      const jsonRegion = name === "shell" || name === "models" || name === "settings-version" || name === "live-metrics";
      const content = await (jsonRegion ? response.json() : response.text());
      if (!response.ok && !(name === "shell" && content.stopping)) throw new Error(String(response.status));
      if (!canApply()) {
        state.dirty.add(name);
        return;
      }
      if (name === "shell") {
        setPeriodicRefresh(content.refresh_slow_ms);
        state.processing = Boolean(content.processing_active);
        state.processingLabel = content.processing_label || "";
        state.activityLabel = content.recording_activity_label || "";
        state.stopping = Boolean(content.stopping);
        showRecording(response.ok ? (content.receiving_count ?? content.recording_count) : 0);
      } else if (name === "models") {
        showModels(content);
      } else if (name === "settings-version") {
        el.textContent = content.revision === settings.dataset.revision ? "" : "別の操作で保存値が更新されました。入力は保持されています";
      } else if (name === "live-metrics") {
        applyLiveMetrics(content);
      } else {
        const scroll = new Map($$("[data-preserve-scroll]", el).map((node) => [node.dataset.preserveScroll, node.scrollLeft]));
        const details = "details[data-log-entry], details[data-view-id]";
        const detailKey = (node) => node.dataset.logEntry ?? node.dataset.viewId;
        const expanded = new Set($$(details, el).filter((node) => node.open).map(detailKey));
        const active = document.activeElement;
        const heldFocus = active && el.contains(active) ? focusKey(active) : null;
        // 構造が同じなら変わった文字と属性だけを書き換える（毎秒の全置換で画面全体を描き直さない）。
        // 属性・文字だけの書き換えは childList の MutationObserver を動かさないため、状態を戻す処理を明示的に呼ぶ。
        if (patchRegion(el, content)) {
          const cues = $("[data-region='subtitle-cues']");
          if (cues && (el === cues || el.contains(cues) || cues.contains(el))) onCuesPatched();
          if (name === "streamers") markStreamerSelection();
        } else el.innerHTML = content;
        syncExtendedNav();
        if (name === "recording_detail") restoreSyncDrafts(el);
        restoreNotices(el);
        for (const node of $$("[data-preserve-scroll]", el)) node.scrollLeft = scroll.get(node.dataset.preserveScroll) ?? 0;
        for (const node of $$(details, el)) node.open = expanded.has(detailKey(node));
        if (heldFocus) restoreFocus(el, heldFocus);
        if (name === "head") syncInstant();
        if (name === "shell-side") syncNavCounts(el);
        if (name === "streamers" || name === "recordings") syncListCounts(el);
        if (name === "subtitle-status") {
          applyViewerSavedOffset(el);
          syncExtendedAssSamples();
        }
        // 配信者プロファイルの状況・候補と、候補一覧の表示を戻す。
        if (name === "subtitle-ext-status" || name === "subtitle-voice" || name === "subtitle-candidates") syncExtendedAssSamples();
        if (name === "streamer-panel") paintSpeech();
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
  document.addEventListener("close", (event) => {
    const opener = dialogOpeners.get(event.target);
    // 閉じたメニューの中の項目から開いたときは、メニューのボタンへ戻す。
    const menu = opener?.closest?.("details.menu:not([open])");
    const target = menu ? $("summary", menu) : opener;
    if (target?.isConnected && !target.disabled) target.focus({ preventScroll: true });
    schedule(0);
  }, true);
  document.addEventListener("pointerdown", (event) => {
    const region = event.target.closest("[data-region]");
    if (region) pointerRegions.set(event.pointerId, region);
  }, true);
  function releasePointer(event) {
    const region = pointerRegions.get(event.pointerId);
    // A browser may dispatch click after pointerup's task. Leave one fallback for releases
    // that produce no click, such as a drag off the control.
    setTimeout(() => {
      if (pointerRegions.get(event.pointerId) === region) pointerRegions.delete(event.pointerId);
      schedule(0);
    }, 80);
  }
  window.addEventListener("pointerup", releasePointer, true);
  window.addEventListener("pointercancel", (event) => { pointerRegions.delete(event.pointerId); schedule(0); }, true);
  document.addEventListener("click", (event) => {
    if (pointerRegions.delete(event.pointerId)) schedule(0);
  });
  window.addEventListener("blur", () => { pointerRegions.clear(); schedule(0); });
  document.addEventListener("focusout", () => schedule(0));
  document.addEventListener("selectionchange", () => {
    if (state.inflight && busy(state.inflight)) state.generation += 1;
    if (state.dirty.size) schedule(400);
  });
  // 非表示中に間引かれた時間は無応答に数えない。復帰直後のタイマーが先に動いても同じ。
  let backgrounded = false;
  document.addEventListener("visibilitychange", () => {
    state.generation += 1;
    root.dataset.hidden = String(document.hidden);
    state.beat = Date.now();
    backgrounded = document.hidden;
    if (document.hidden) return;
    if (!state.es || state.es.readyState === EventSource.CLOSED) connect();
    else if (!state.connected && state.es.readyState === EventSource.OPEN) state.connected = true;
    markAll();
  });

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
  function keepSelection(node) {
    const selection = getSelection();
    return Boolean(selection && !selection.isCollapsed
      && (node.contains(selection.anchorNode) || node.contains(selection.focusNode)));
  }
  function replaceText(node, value) {
    if (!node || value == null) return;
    const next = String(value);
    if (node.textContent === next || keepSelection(node)) return;
    node.textContent = next;
  }
  function applyLiveMetrics(content) {
    for (const row of content.sessions || []) {
      if (!row || typeof row.id !== "string") continue;
      const id = CSS.escape(row.id);
      for (const el of $$(`[data-live-size="${id}"]`)) replaceText(el, row.size);
      for (const el of $$(`[data-live-comments="${id}"]`)) replaceText(el, row.comments);
      for (const [key, attr] of [["received", "received"], ["duplicates", "duplicates"], ["saved", "saved"], ["last_received", "last-received"]]) {
        for (const el of $$(`[data-live-${attr}="${id}"]`)) replaceText(el, row[key]);
      }
    }
  }
  function setPeriodicRefresh(interval) {
    if (!Number.isInteger(interval) || interval < 100 || interval > 3600000 || periodicMs === interval) return;
    const periodic = $$('[data-region][data-periodic="true"]');
    if (!periodic.length) return;
    periodicMs = interval;
    clearInterval(periodicTimer);
    periodicTimer = setInterval(() => {
      if (!document.hidden) {
        periodic.forEach((el) => state.dirty.add(el.dataset.region));
        schedule(0);
      }
    }, interval);
  }
  setPeriodicRefresh(num("slow", 5000));
  const metricsRegions = $$('[data-region][data-periodic="metrics"]');
  const metricsMs = num("metrics", 250);
  if (metricsRegions.length && Number.isInteger(metricsMs) && metricsMs >= 100 && metricsMs <= 3600000) {
    setInterval(() => {
      if (!document.hidden) {
        metricsRegions.forEach((el) => state.dirty.add(el.dataset.region));
        schedule(0);
      }
    }, metricsMs);
  }
  setInterval(() => {
    if (document.hidden || backgrounded) {
      state.beat = Date.now();
      backgrounded = document.hidden;
      return;
    }
    if (Date.now() - state.beat > TIMEOUT) { markStale(); connect(); state.beat = Date.now(); }
  }, Math.max(1000, RECONNECT));

  // ---------- 経過時間（確認済みの開始時刻から1秒周期で描画） ----------
  function tick() {
    if (state.stale || document.hidden) return;
    const now = Date.now();
    const pending = (el) => pendingState.has(el.closest("[data-region]")?.dataset.region);
    for (const el of $$("[data-elapsed-from]")) {
      if (!pending(el)) el.textContent = hms((now - Date.parse(el.dataset.elapsedFrom)) / 1000);
    }
  }
  setInterval(tick, 1000);

  // ---------- 字幕ビューワー：発話の試聴 ----------
  // プレイヤーは部分更新の外に1つだけ置く。行の差し替え・続き読込の後も、再生中のcueを
  // 区間＋cue＋字幕世代で探して表示を戻し、字幕世代が変わったら止める。
  const speechPlayer = $("[data-speech-player]");
  const speechLive = $("[data-speech-live]");
  let speechPlaying = null;
  const speechKey = (button) => button.dataset.voiceSample
    ? `voice|${button.dataset.voiceSample}`
    : `${button.dataset.speechPreview}|${button.dataset.extEvent ? `e:${button.dataset.extEvent}` : button.dataset.cue}|${button.dataset.gen}`;
  // 配信者プロファイルへ登録できるのは、このタブで実際に再生した発話だけ（区間と字幕世代ごとに覚える）。
  const heardKey = (segment, generation) => `lr:voice-heard:${segment}:${generation}`;
  function heardCues(segment, generation) {
    try {
      const parsed = JSON.parse(sessionStorage.getItem(heardKey(segment, generation)) || "[]");
      return new Set(Array.isArray(parsed) ? parsed : []);
    } catch {
      return new Set();
    }
  }
  function markHeard(entry) {
    if (!entry.segment || !entry.cue) return;
    const heard = heardCues(entry.segment, entry.gen);
    if (heard.has(entry.cue)) return;
    heard.add(entry.cue);
    try { sessionStorage.setItem(heardKey(entry.segment, entry.gen), JSON.stringify([...heard])); } catch { /* 保存できなければ登録対象にしない */ }
    syncExtendedAssSamples();
  }
  function announceSpeech(message) {
    if (!speechLive) return;
    speechLive.textContent = "";
    requestAnimationFrame(() => { speechLive.textContent = message; });
  }
  function paintSpeech() {
    let found = false;
    for (const button of $$("[data-speech-preview]")) {
      const on = speechPlaying !== null && speechKey(button) === speechPlaying.key;
      found ||= on;
      button.setAttribute("aria-pressed", on ? "true" : "false");
      if (on && speechPlaying.loading) button.setAttribute("aria-busy", "true");
      else button.removeAttribute("aria-busy");
      button.title = on ? "停止" : "試聴";
      $("use", button)?.setAttribute("href", on ? "#i-stop" : "#i-play");
      button.closest("tr")?.classList.toggle("is-playing", on);
    }
    return found;
  }
  function stopSpeech(notify = false) {
    const wasPlaying = speechPlaying !== null;
    speechPlaying = null;
    if (speechPlayer) {
      speechPlayer.pause();
      speechPlayer.removeAttribute("src");
      speechPlayer.load();
    }
    paintSpeech();
    if (notify && wasPlaying) announceSpeech("発話の試聴を停止しました");
  }
  async function reportSpeechError(entry) {
    if (!entry || entry.reported) return;
    entry.reported = true;
    if (speechPlaying === entry) {
      speechPlaying = null;
      paintSpeech();
    }
    // 音声要素は失敗理由を返さないため、FFmpeg切り出しを伴わない検証応答で理由を取り直す。
    let message = "試聴用の音声を再生できませんでした";
    try {
      const response = await fetch(entry.url, { cache: "no-store", headers: { Accept: "application/json" } });
      if (!response.ok) {
        const json = await response.json().catch(() => null);
        if (json?.error?.message) message = json.error.message;
      }
    } catch { /* 既定の文言を使う */ }
    toast(message, true);
  }
  async function playSpeech(button) {
    const params = new URLSearchParams({ generation: button.dataset.gen });
    const segment = encodeURIComponent(button.dataset.speechPreview);
    // 拡張ASSの行は、公開済みファイルに実在するイベントの範囲（分割の片側・新規補完を含む）を試聴する
    const path = button.dataset.extEvent
      ? `ass/events/${encodeURIComponent(button.dataset.extEvent)}`
      : `speech-cues/${encodeURIComponent(button.dataset.cue)}`;
    const sample = button.dataset.voiceSample;
    const entry = {
      key: speechKey(button), gen: button.dataset.gen, segment: button.dataset.speechPreview, loading: true, reported: false,
      cue: sample || button.dataset.extEvent ? 0 : Number(button.dataset.cue),
      url: sample ? `/api/v1/voice-samples/${encodeURIComponent(sample)}/preview`
        : `/api/v1/segments/${segment}/${path}/preview?${params}`,
    };
    speechPlaying = entry;
    speechPlayer.src = entry.url;
    paintSpeech();
    try {
      await speechPlayer.play();
    } catch (error) {
      if (speechPlaying !== entry || error?.name === "AbortError") return;
      if (error?.name === "NotAllowedError") {
        speechPlaying = null;
        paintSpeech();
        toast("ブラウザが音声の再生を許可しませんでした", true);
      } else reportSpeechError(entry);
    }
  }
  if (speechPlayer) {
    speechPlayer.addEventListener("playing", () => {
      if (speechPlaying) {
        speechPlaying.loading = false;
        markHeard(speechPlaying);
        paintSpeech();
        announceSpeech("発話の試聴を再生しています");
      }
    });
    speechPlayer.addEventListener("ended", () => {
      speechPlaying = null;
      paintSpeech();
      announceSpeech("発話の試聴が終了しました");
    });
    speechPlayer.addEventListener("error", () => {
      if (speechPlaying && speechPlayer.getAttribute("src") === speechPlaying.url) reportSpeechError(speechPlaying);
    });
    document.addEventListener("click", (event) => {
      const button = event.target.closest("[data-speech-preview]");
      if (!button) return;
      if (speechPlaying?.key === speechKey(button)) stopSpeech(true);
      else playSpeech(button);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || event.defaultPrevented || !speechPlaying) return;
      if (document.querySelector("dialog[open]")) return;
      event.preventDefault();
      stopSpeech(true);
    });
    const cues = $("[data-region='subtitle-cues']");
    if (cues) {
      onCuesPatched = () => {
        onRowsPatched();
        syncExtendedAssSamples();
        if (!speechPlaying || paintSpeech()) return;
        const playing = speechPlaying;
        const regenerated = $$("[data-speech-preview]", cues)
          .some((button) => button.dataset.speechPreview === playing.segment && button.dataset.gen !== playing.gen);
        if (regenerated) stopSpeech();
      };
      new MutationObserver(() => onCuesPatched()).observe(cues, { childList: true, subtree: true });
    }
  }

  // ---------- 字幕ビューワー：作業モードの選択（拡張ASS用サンプル／プロファイル登録） ----------
  // 2つのタブの選択は互いに独立。拡張ASS用は録画全体で1つの一覧、プロファイル登録は区間ごと（登録APIが区間単位）。
  // 標準タイムラインの発話行チェックは、現在開いているタブの選択のうち開いている区間の分と1対1で同期する。
  const SAMPLE_MAX_COUNT = 20;
  const SAMPLE_REC_MIN = 3;
  const SAMPLE_REC_MAX = 5;
  const SAMPLE_REC_MIN_MS = 10_000;
  const SAMPLE_REC_MAX_MS = 60_000;
  const USE_LABEL = { ass: "拡張ASSのサンプルに使う", voice: "配信者プロファイルの登録に使う" };
  const WORK_TAB_KEY = "lr:viewer-work-tab";
  const samplePanel = $("[data-sample-panel]");
  const viewerRoot = $("[data-viewer]");
  let workTab = "ass";
  try { if (sessionStorage.getItem(WORK_TAB_KEY) === "voice") workTab = "voice"; } catch { /* 無視 */ }
  let sampleResetNotice = "";
  let sampleSubmitting = false;
  let syncingSamples = false;
  let lastSampleListSig = "";
  let lastSampleWarnSig = "";
  const sessionSampleKey = () => `lr:extended-ass-samples:session:${viewerRoot?.dataset.session || ""}`;
  // 利用者が拡張ASS用の選択を空にした印。空にしたあとの再読込では最新試行から復元しない。
  const sessionClearedKey = () => `lr:extended-ass-samples-cleared:session:${viewerRoot?.dataset.session || ""}`;
  const voiceSelectionKey = (segmentId) => `lr:voice-selection:${segmentId}`;
  const sampleKey = (segmentId, cueId) => `${segmentId}:${cueId}`;
  const bySample = (a, b) => (a.segment_no - b.segment_no) || (a.cue_id - b.cue_id);
  const segmentNames = (items) => [...new Set(items.map((item) => item.segment_no))].sort((a, b) => a - b)
    .map((no) => `区間${no}`).join("・");
  function viewerMeta() {
    const marker = $("[data-region='subtitle-status'] [data-saved-offset]") || $("[data-saved-offset]");
    if (!marker) return null;
    const profile = $("[data-voice-profile]", samplePanel);
    return {
      segmentId: marker.dataset.segmentId || "",
      generation: marker.dataset.speechGeneration || "",
      profileId: profile?.dataset.voiceProfile || "",
      profileName: profile?.dataset.voiceName || profile?.querySelector("a")?.textContent || "",
      cueTotal: Number(marker.dataset.speechCueTotal || "0"),
      extState: marker.dataset.extendedAssState || "none",
      canGenerate: marker.dataset.extendedAssCanGenerate === "1",
      sessionActive: marker.dataset.extendedAssSessionActive === "1",
      cannotReason: marker.dataset.extendedAssCannotReason || "",
      protectedComplete: marker.dataset.extendedAssProtectedComplete === "1",
      segments: new Map(parseList(marker.dataset.sampleSegments)
        .map((item) => [item.id, { no: item.segment_no, generation: item.generation }])),
      restoreItems: parseList(marker.dataset.restoreSamples),
      restoreAuto: marker.dataset.restoreAuto === "1",
      restoreStale: (marker.dataset.restoreStale || "").split(",").filter(Boolean).map((no) => ({ segment_no: Number(no) })),
    };
  }
  function parseList(raw) {
    try {
      const parsed = JSON.parse(raw || "[]");
      return Array.isArray(parsed) ? parsed : [];
    } catch {
      return [];
    }
  }
  function readSelection(key) {
    try {
      const parsed = JSON.parse(sessionStorage.getItem(key) || "null");
      return parsed && Array.isArray(parsed.items) ? parsed : null;
    } catch {
      return null;
    }
  }
  function writeSelection(key, value) {
    try {
      if (value) sessionStorage.setItem(key, JSON.stringify(value));
      else sessionStorage.removeItem(key);
    } catch { /* sessionStorage が使えない環境は無視 */ }
  }
  function capSamples(items) {
    return items.filter((item) => item && Number.isInteger(item.cue_id) && item.cue_id >= 1)
      .sort(bySample).slice(0, SAMPLE_MAX_COUNT);
  }
  // 利用者の操作で選択を保存する（use は ass か voice）。
  function saveSamples(meta, use, items) {
    if (use === "voice") {
      writeSelection(voiceSelectionKey(meta.segmentId), items.length
        ? { generation: meta.generation, profileId: meta.profileId, items } : null);
      return;
    }
    writeSelection(sessionSampleKey(), items.length ? { items } : null);
    try {
      if (items.length) sessionStorage.removeItem(sessionClearedKey());
      else sessionStorage.setItem(sessionClearedKey(), "1");
    } catch { /* 無視 */ }
  }
  function isSampleCleared() {
    try {
      return sessionStorage.getItem(sessionClearedKey()) === "1";
    } catch {
      return false;
    }
  }
  // 拡張ASS用の選択（録画全体）。所属区間の世代が変わった項目だけを外す。
  function assSamples(meta) {
    if (!meta.segments.size) return [];
    const isCurrent = (item) => Boolean(item?.generation) && meta.segments.get(item.segment_id)?.generation === item.generation;
    const stored = readSelection(sessionSampleKey());
    if (!stored) {
      // 未編集の間は公開版の更新・区間移動に追従させ、手動の下書きとして保存しない。
      if (isSampleCleared()) return [];
      if (meta.restoreStale.length) {
        sampleResetNotice = `音声字幕の世代が更新されたため、${segmentNames(meta.restoreStale)}のサンプルは引き継いでいません。再選択してください。`;
      }
      return capSamples(meta.restoreItems.filter(isCurrent));
    }
    const kept = stored.items.filter(isCurrent);
    if (kept.length !== stored.items.length) {
      writeSelection(sessionSampleKey(), { items: kept });
      sampleResetNotice = `音声字幕の世代が更新されたため、${segmentNames(stored.items.filter((item) => !isCurrent(item)))}の選択していたサンプルを外しました。再選択してください。`;
    }
    return capSamples(kept);
  }
  // プロファイル登録の選択（開いている区間）。
  function voiceSamples(meta) {
    const stored = readSelection(voiceSelectionKey(meta.segmentId));
    if (!stored) return [];
    if (!meta.generation || stored.generation !== meta.generation) {
      writeSelection(voiceSelectionKey(meta.segmentId), null);
      sampleResetNotice = "音声字幕の世代が更新されたため、登録に使う選択をリセットしました。再選択してください。";
      return [];
    }
    if (stored.profileId !== meta.profileId) {
      writeSelection(voiceSelectionKey(meta.segmentId), null);
      sampleResetNotice = "登録先の配信者が変わったため、登録用の選択を解除しました。再選択してください。";
      return [];
    }
    return capSamples(stored.items);
  }
  function currentSamples(meta) {
    if (!meta || !meta.segmentId) return { ass: [], voice: [] };
    const voice = voiceSamples(meta);
    return { ass: assSamples(meta), voice };
  }
  function formatSec(ms) {
    const sec = Math.max(0, Number(ms || 0)) / 1000;
    return sec >= 10 ? sec.toFixed(1) : sec.toFixed(2);
  }
  // 選択の注意は世代・登録先の変更による解除の通知だけを文で出す。件数と合計秒数は目盛り、極短・重複は各項目の印で示す。
  function buildSampleWarnings() {
    return sampleResetNotice ? [sampleResetNotice] : [];
  }
  // 件数と合計秒数の目盛り。推奨範囲（3〜5件・10〜30秒）を外れたら注意の色にする。
  function paintSampleMeter(count, totalMs) {
    const meter = samplePanel && $("[data-sample-meter]", samplePanel);
    if (!meter) return;
    const seconds = Math.max(0, totalMs) / 1000;
    const countEl = $("[data-meter-count]", meter);
    const secEl = $("[data-meter-seconds]", meter);
    setText(countEl, String(count));
    setText(secEl, count ? formatSec(totalMs) : "0");
    const countOff = count > 0 && (count < SAMPLE_REC_MIN || count > SAMPLE_REC_MAX);
    const secOff = count > 0 && (totalMs < SAMPLE_REC_MIN_MS || totalMs > SAMPLE_REC_MAX_MS);
    countEl?.classList.toggle("is-off", countOff);
    secEl?.classList.toggle("is-off", secOff);
    meter.classList.toggle("is-off", secOff);
    const fill = $("[data-meter-fill]", meter);
    const width = String(Math.min(40, seconds).toFixed(2));
    if (fill && fill.getAttribute("width") !== width) fill.setAttribute("width", width);
  }
  // 登録時の実測は重なり率%、事前検査は測定経路を含む注意文。状況欄の世代が一致するときだけ使う。
  function voiceMarks(meta, name) {
    const box = $("[data-voice-segment]", samplePanel);
    if (!box || !meta.generation || box.dataset.voiceGen !== meta.generation) return new Map();
    if (name === "voiceSuspect") {
      return new Map(Object.entries(JSON.parse(box.dataset.voiceSuspect || "{}")).map(([id, label]) => [Number(id), label]));
    }
    return new Map((box.dataset[name] || "").split(",").filter(Boolean).map((pair) => pair.split(":").map(Number)));
  }
  const voiceBlocked = (meta) => voiceMarks(meta, "voiceBlocked");
  const voiceSuspect = (meta) => voiceMarks(meta, "voiceSuspect");
  function voiceRegistered() {
    const box = $("[data-voice-segment]", samplePanel);
    return new Set((box?.dataset.voiceRegistered || "").split(",").map(Number));
  }
  // 登録の対象＝登録に使う候補のうち、このタブで試聴し、まだ登録しておらず、登録時の実測で外れていない発話。
  function voiceRegisterTargets(meta, items) {
    const box = $("[data-voice-segment]", samplePanel);
    if (!box || !meta.generation || box.dataset.voiceGen !== meta.generation) return [];
    const heard = heardCues(meta.segmentId, meta.generation);
    const registered = voiceRegistered();
    const blocked = voiceBlocked(meta);
    return items.map((item) => item.cue_id)
      .filter((id) => heard.has(id) && !registered.has(id) && !blocked.has(id));
  }
  let voiceSubmitting = false;
  function syncVoiceRegister(meta, items) {
    const button = $("[data-voice-register]", samplePanel);
    if (!button) return;
    button.hidden = !meta.generation || !$("[data-voice-profile]", samplePanel);
    const count = voiceRegisterTargets(meta, items).length;
    button.disabled = voiceSubmitting || count === 0;
    // 登録の条件（試聴済みだけ）はボタンの件数で示す。アクセス可能名は節の名前のまま。
    const name = meta.profileName || "配信者";
    const label = count ? `${count}件を${name}に登録` : `${name}に登録`;
    if (button.textContent !== label) button.textContent = label;
  }
  function setText(node, value) {
    if (node && node.textContent !== value) node.textContent = value;
  }
  function sampleChip(kind, text) {
    const tag = document.createElement("span");
    tag.className = `chip chip-${kind}`;
    tag.textContent = text;
    return tag;
  }
  function flagMark(text) {
    const tag = document.createElement("span");
    tag.className = "flag";
    tag.textContent = text;
    return tag;
  }
  function sampleItem(use, item, meta, marks) {
    const li = document.createElement("li");
    li.className = "sample-item";
    li.dataset.sampleCue = String(item.cue_id);
    li.dataset.sampleSegment = item.segment_id;
    const id = `${item.segment_id}-${item.cue_id}`;
    // 拡張ASS用は録画全体の一覧なので、どの区間の発話かを添える。
    const name = use === "ass" ? `区間${item.segment_no} cue#${item.cue_id}` : `cue#${item.cue_id}`;

    const head = document.createElement("div");
    head.className = "sample-item-head";
    const pick = document.createElement("label");
    pick.className = "pick";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = true;
    box.dataset.useToggle = use;
    box.dataset.cue = String(item.cue_id);
    box.dataset.seg = item.segment_id;
    box.dataset.focusKey = `use-${use}-${id}`;
    box.setAttribute("aria-label", `${name} を${USE_LABEL[use]}`);
    const idSpan = document.createElement("strong");
    idSpan.className = "num";
    idSpan.textContent = name;
    pick.append(box, idSpan);
    const rangeSpan = document.createElement("span");
    rangeSpan.className = "sub num sample-len";
    rangeSpan.title = `${item.start_label}〜${item.end_label}`;
    rangeSpan.textContent = `${formatSec(item.duration_ms)}秒`;
    head.append(pick);
    if (use === "ass") {
      head.append(flagMark(item.segment_id === meta.segmentId && marks.auto.has(item.cue_id) ? "自動" : "手動"));
    }
    head.append(rangeSpan);
    if (item.overlaps) head.append(sampleChip("warn", "他発話と重複"));
    if (item.short) head.append(sampleChip("idle", "極短"));
    if (use === "voice") {
      if (marks.blocked.has(item.cue_id)) head.append(sampleChip("warn", `登録時の実測：声の混線（${marks.blocked.get(item.cue_id)}%）`));
      if (marks.suspect.has(item.cue_id)) head.append(sampleChip("warn", marks.suspect.get(item.cue_id)));
      if (marks.registered.has(item.cue_id)) head.append(flagMark("登録済み"));
      // 試聴の有無は登録の条件なので、プロファイル登録タブのカードにだけ示す。
      head.append(flagMark(marks.heard.has(item.cue_id) ? "試聴済み" : "未試聴"));
    }

    // 公開版で除外・品質異常になった理由は、選び直す対象のカードに出す。
    let issue = null;
    if (use === "ass" && marks.issues.has(sampleKey(item.segment_id, item.cue_id))) {
      issue = document.createElement("div");
      issue.className = "flag flag-warn sample-issue";
      issue.id = `sample-issue-${id}`;
      issue.textContent = marks.issues.get(sampleKey(item.segment_id, item.cue_id));
      box.setAttribute("aria-describedby", issue.id);
    }

    const body = document.createElement("div");
    body.className = "sample-item-excerpt sub break-anywhere";
    body.textContent = item.excerpt || "";

    const controls = document.createElement("div");
    controls.className = "sample-item-actions";
    const playBtn = document.createElement("button");
    playBtn.type = "button";
    playBtn.className = "kind kind-speech kind-play";
    playBtn.dataset.speechPreview = item.segment_id;
    playBtn.dataset.cue = String(item.cue_id);
    playBtn.dataset.gen = item.generation;
    playBtn.dataset.focusKey = `play-${use}-${id}`;
    playBtn.setAttribute("aria-pressed", "false");
    playBtn.setAttribute("aria-label", `候補 ${name} を再試聴`);
    playBtn.title = "試聴";
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", "ni");
    svg.setAttribute("aria-hidden", "true");
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "use");
    icon.setAttribute("href", "#i-play");
    svg.append(icon);
    playBtn.append(svg);

    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "btn btn-xs btn-icon";
    removeBtn.dataset.sampleRemove = String(item.cue_id);
    removeBtn.dataset.sampleUse = use;
    removeBtn.dataset.seg = item.segment_id;
    removeBtn.dataset.focusKey = `remove-${use}-${id}`;
    removeBtn.title = "取り消し";
    removeBtn.setAttribute("aria-label", `候補 ${name} を取り消し`);
    const xSvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    xSvg.setAttribute("class", "ni");
    xSvg.setAttribute("aria-hidden", "true");
    const xUse = document.createElementNS("http://www.w3.org/2000/svg", "use");
    xUse.setAttribute("href", "#i-x");
    xSvg.append(xUse);
    removeBtn.append(xSvg);
    controls.append(playBtn, removeBtn);

    const main = document.createElement("div");
    main.className = "sample-item-main";
    main.append(head, ...(issue ? [issue] : []), body);
    li.append(main, controls);
    return li;
  }
  // 押したボタンが使えなくなる操作では、先にタブのボタンへフォーカスを移す（本文の先頭へ失わない）。
  function parkPanelFocus(button) {
    const active = document.activeElement;
    if (samplePanel && (active === button || active === document.body)) {
      $(`[data-work-tab="${workTab}"]`, samplePanel)?.focus({ preventScroll: true });
    }
  }
  function showWorkTab() {
    if (!samplePanel) return;
    for (const button of $$("[data-work-tab]", samplePanel)) {
      button.setAttribute("aria-pressed", button.dataset.workTab === workTab ? "true" : "false");
    }
    for (const pane of $$("[data-work-pane]", samplePanel)) pane.hidden = pane.dataset.workPane !== workTab;
  }
  function syncExtendedAssSamples() {
    if (!samplePanel || syncingSamples) return;
    syncingSamples = true;
    try {
      const meta = viewerMeta();
      if (!meta || meta.segmentId !== samplePanel.dataset.samplePanel) return;
      const { ass: assItems, voice: voiceItems } = currentSamples(meta);
      const activeItems = workTab === "ass" ? assItems : voiceItems;
      // 発話行は開いている区間の項目だけを示す。
      const cuesHere = (items) => new Set(items.filter((item) => item.segment_id === meta.segmentId).map((item) => item.cue_id));
      const activeCues = cuesHere(activeItems);
      const assCues = cuesHere(assItems);
      const totalMs = assItems.reduce((sum, item) => sum + (Number(item.duration_ms) || 0), 0);
      const marks = {
        auto: cuesHere(meta.restoreAuto ? meta.restoreItems.filter((item) => item.generation === meta.generation) : []),
        blocked: voiceBlocked(meta), suspect: voiceSuspect(meta), registered: voiceRegistered(),
        heard: heardCues(meta.segmentId, meta.generation),
        issues: new Map($$("[data-sample-issue]", samplePanel).map((node) => [node.dataset.sampleIssue, node.dataset.issueLabel])),
      };

      const draft = $("[data-auto-draft]", samplePanel);
      if (draft) draft.hidden = !marks.auto.size || (marks.auto.size === assItems.length && [...marks.auto].every((id) => assCues.has(id)));
      setText($('[data-tab-count="ass"]', samplePanel), String(assItems.length));
      setText($('[data-tab-count="voice"]', samplePanel), String(voiceItems.length));
      // 上限は「3 / 20」の件数で、推奨範囲は目盛りの帯で示す（説明の文は置かない）。
      setText($("[data-sample-count]", samplePanel), `${assItems.length} / ${SAMPLE_MAX_COUNT}`);
      paintSampleMeter(assItems.length, totalMs);
      for (const pane of $$("[data-work-pane]", samplePanel)) {
        const use = pane.dataset.workPane;
        const paneItems = use === "ass" ? assItems : voiceItems;
        const empty = $("[data-sample-empty]", pane);
        if (empty) empty.hidden = paneItems.length > 0;
      }

      const listSig = [
        meta.generation,
        meta.segmentId,
        assItems.map((item) => `${item.segment_no}:${item.segment_id}:${item.cue_id}:${item.generation}`).join(","),
        voiceItems.map((item) => item.cue_id).join(","),
        [...marks.blocked].join(","), [...marks.suspect].join(","), [...marks.registered].join(","), [...marks.heard].join(","),
        [...marks.issues].join(","), [...marks.auto].join(","),
      ].join("|");
      if (listSig !== lastSampleListSig) {
        lastSampleListSig = listSig;
        const held = samplePanel.contains(document.activeElement) ? document.activeElement.dataset.focusKey : "";
        for (const list of $$("[data-sample-list]", samplePanel)) {
          const use = list.dataset.sampleList;
          const paneItems = use === "ass" ? assItems : voiceItems;
          list.hidden = paneItems.length === 0;
          list.replaceChildren(...paneItems.map((item) => sampleItem(use, item, meta, marks)));
        }
        if (held && !samplePanel.contains(document.activeElement)) {
          const next = $(`[data-focus-key="${CSS.escape(held)}"]`, samplePanel) || $(`[data-work-tab="${workTab}"]`, samplePanel);
          next?.focus({ preventScroll: true });
        }
      }

      // 推奨件数などの注意は拡張ASS用サンプルのもの。選び直しの通知はどちらのタブにも出す。
      const warnings = buildSampleWarnings();
      const warnEl = $("[data-sample-warnings]", samplePanel);
      if (warnEl) {
        warnEl.hidden = warnings.length === 0;
        const warnSig = warnings.join("\n");
        if (warnSig !== lastSampleWarnSig) {
          lastSampleWarnSig = warnSig;
          warnEl.textContent = "";
          for (const msg of warnings) {
            const p = document.createElement("p");
            p.textContent = msg;
            warnEl.append(p);
          }
        }
      }

      const overwriteWrap = $("[data-sample-overwrite-wrap]", samplePanel);
      const overwriteBox = $("[data-allow-partial-overwrite]", samplePanel);
      if (overwriteWrap) overwriteWrap.hidden = !meta.protectedComplete;
      if (overwriteBox && !meta.protectedComplete) overwriteBox.checked = false;

      const reasonEl = $("[data-sample-blocked-reason]", samplePanel);
      for (const genBtn of samplePanel.querySelectorAll("[data-generate-extended-ass]")) {
        genBtn.disabled = sampleSubmitting || !meta.canGenerate || !meta.generation || assItems.length === 0;
        genBtn.hidden = meta.sessionActive;
      }
      const cancelBtn = $("[data-cancel-extended-ass]", samplePanel);
      if (cancelBtn) cancelBtn.hidden = !meta.sessionActive;
      // 「すべて外す」は各タブの下端にあり、開いているタブの選択にだけ効く。
      for (const clearBtn of $$("[data-sample-clear]", samplePanel)) {
        clearBtn.disabled = sampleSubmitting || activeItems.length === 0;
      }
      if (reasonEl) {
        reasonEl.textContent = meta.canGenerate ? "" : meta.cannotReason;
        reasonEl.hidden = meta.canGenerate || !meta.cannotReason;
      }

      // 自動生成の誤判定を手動の参照で訂正できるようにする。登録用には広げない。
      for (const label of $$("[data-override-other]")) label.hidden = workTab !== "ass";
      for (const control of $$("[data-sample-toggle]")) {
        if (control.dataset.tooLong === "1") continue;
        const current = control.dataset.gen === meta.generation;
        if (control.matches("input")) {
          const on = current && activeCues.has(Number(control.dataset.cue));
          control.checked = on;
          control.closest("tr")?.classList.toggle("is-sample", on);
        } else {
          const on = current && assCues.has(Number(control.dataset.cue));
          const pressed = on ? "true" : "false";
          if (control.getAttribute("aria-pressed") !== pressed) control.setAttribute("aria-pressed", pressed);
          setText(control, on ? "追加済み" : "追加");
        }
      }
      syncVoiceRegister(meta, voiceItems);
      paintSpeech();
    } finally {
      syncingSamples = false;
    }
  }
  // 発話行のチェック（開いているタブと1対1同期）と候補の「サンプルに追加」（拡張ASS用）。戻り値は保存する一覧（変えないときは null）。
  function toggledSamples(control, meta, selection) {
    const cid = Number(control.dataset.cue);
    const row = control.matches("input");
    const use = row ? workTab : "ass";
    const items = selection[use];
    const current = items.find((item) => item.segment_id === meta.segmentId && item.cue_id === cid);
    const adding = row ? control.checked : !current;
    if (!adding) return current ? { use, items: items.filter((item) => item !== current) } : null;
    if (current) return null;
    if (items.length >= SAMPLE_MAX_COUNT) {
      toast(`サンプルは最大 ${SAMPLE_MAX_COUNT} 件まで選択できます`, true);
      return null;
    }
    const added = {
      segment_id: meta.segmentId,
      segment_no: meta.segments.get(meta.segmentId)?.no ?? 1,
      generation: meta.generation,
      cue_id: cid,
      start_ms: Number(control.dataset.startMs || "0"),
      end_ms: Number(control.dataset.endMs || "0"),
      duration_ms: Number(control.dataset.durationMs || "0"),
      start_label: control.dataset.startLabel || "",
      end_label: control.dataset.endLabel || "",
      overlaps: control.dataset.overlaps === "1",
      short: control.dataset.short === "1",
      excerpt: control.dataset.excerpt || "",
    };
    return { use, items: [...items, added].sort(bySample) };
  }
  // 一覧のカードから1件を外す。
  function dropSample(meta, use, segmentId, cueId) {
    const key = sampleKey(segmentId, cueId);
    saveSamples(meta, use, currentSamples(meta)[use].filter((item) => sampleKey(item.segment_id, item.cue_id) !== key));
  }
  if (samplePanel) {
    document.addEventListener("click", async (event) => {
      const toggle = event.target.closest("[data-sample-toggle]");
      if (toggle) {
        if (toggle.disabled || toggle.dataset.tooLong === "1") return;
        const meta = viewerMeta();
        if (!meta || !meta.generation || toggle.dataset.gen !== meta.generation) {
          toast("音声字幕の世代が更新されました。画面を更新してから再選択してください", true);
          syncExtendedAssSamples();
          return;
        }
        sampleResetNotice = "";
        const next = toggledSamples(toggle, meta, currentSamples(meta));
        if (next) saveSamples(meta, next.use, next.items);
        syncExtendedAssSamples();
        return;
      }
      const useToggle = event.target.closest("[data-use-toggle]");
      if (useToggle) {
        const meta = viewerMeta();
        if (!meta) return;
        // カードは選択中の項目だけなので、チェックを外すと一覧から外れる。
        dropSample(meta, useToggle.dataset.useToggle, useToggle.dataset.seg, Number(useToggle.dataset.cue));
        syncExtendedAssSamples();
        return;
      }
      const tab = event.target.closest("[data-work-tab]");
      if (tab) {
        workTab = tab.dataset.workTab;
        try { sessionStorage.setItem(WORK_TAB_KEY, workTab); } catch { /* 無視 */ }
        showWorkTab();
        syncExtendedAssSamples();
        return;
      }
      const remove = event.target.closest("[data-sample-remove]");
      if (remove) {
        const meta = viewerMeta();
        if (!meta) return;
        sampleResetNotice = "";
        dropSample(meta, remove.dataset.sampleUse || workTab, remove.dataset.seg, Number(remove.dataset.sampleRemove));
        syncExtendedAssSamples();
        return;
      }
      const reset = event.target.closest("[data-reset-auto]");
      if (reset) {
        const meta = viewerMeta();
        if (!meta?.restoreAuto || !meta.restoreItems.length) return;
        if (assSamples(meta).length && !await confirmAction({
          title: "公開版の自動選択に戻しますか？",
          text: "この録画で編集中の選択をすべて外し、開いている区間の自動選択に戻します。公開中の拡張ASSは変わりません。",
          ok: "自動選択に戻す",
        })) return;
        parkPanelFocus(reset);
        sampleResetNotice = "";
        writeSelection(sessionSampleKey(), null);
        try { sessionStorage.removeItem(sessionClearedKey()); } catch { /* 無視 */ }
        syncExtendedAssSamples();
        return;
      }
      const clear = event.target.closest("[data-sample-clear]");
      if (clear) {
        const meta = viewerMeta();
        if (!meta) return;
        sampleResetNotice = "";
        parkPanelFocus(clear);
        saveSamples(meta, workTab, []);
        syncExtendedAssSamples();
        return;
      }
      const generate = event.target.closest("[data-generate-extended-ass]");
      if (generate) {
        const meta = viewerMeta();
        if (!meta || !meta.segmentId) return;
        const items = currentSamples(meta).ass;
        if (!items.length || !meta.generation) {
          toast("対象話者のサンプルを1件以上選択してください", true);
          return;
        }
        const overwriteBox = $("[data-allow-partial-overwrite]", samplePanel);
        const allSegments = generate.dataset.allSegments === "1";
        const payload = {
          speech_generation: meta.generation,
          samples: items.map((item) => ({ segment_id: item.segment_id, cue_id: item.cue_id, speech_generation: item.generation })),
          allow_partial_overwrite: Boolean(meta.protectedComplete && overwriteBox?.checked),
        };
        if (allSegments) payload.all_segments = true;
        parkPanelFocus(generate);
        sampleSubmitting = true;
        syncExtendedAssSamples();
        actionNotice(`extended-ass:${meta.segmentId}`, "");
        try {
          const result = await api("POST", `/api/v1/segments/${encodeURIComponent(meta.segmentId)}/ass`, payload);
          if (result.ok) {
            const skipped = (allSegments && result.json?.skipped) || [];
            const queued = (allSegments && result.json?.queued) || [];
            toast(allSegments ? `拡張ASSの生成を ${queued.length} 区間で受け付けました` : "拡張ASSの生成を受け付けました");
            actionNotice(`extended-ass:${meta.segmentId}`, skipped.map((item) => `区間${item.segment_no}は作成しません（${item.reason}）`).join(" / "));
            markRegions(["speech", "history"]);
          } else {
            const msg = errorText(result);
            actionNotice(`extended-ass:${meta.segmentId}`, msg);
            toast(msg, true);
          }
        } catch {
          actionNotice(`extended-ass:${meta.segmentId}`, "拡張ASSの生成要求を送信できませんでした。");
          toast("拡張ASSの生成要求を送信できませんでした", true);
        } finally {
          sampleSubmitting = false;
          syncExtendedAssSamples();
          schedule(0);
        }
      }
    });
    showWorkTab();
    syncExtendedAssSamples();
  }

  // ---------- 録画のログタブ：選んだ行の詳細を右列に写す（1280px未満は引き出し、✕・Escapeで閉じて行へ戻る） ----------
  const logView = $("[data-log-view]");
  if (logView) {
    const region = $("[data-region='logs']", logView);
    const box = $("[data-row-detail]", logView);
    const narrowLog = window.matchMedia("(max-width: 1279.98px)");
    let logKey = "";
    const setLogDrawer = (open) => logView.classList.toggle("is-insp-open", open);
    narrowLog.addEventListener("change", () => { if (!narrowLog.matches) setLogDrawer(false); });
    const showLog = () => {
      for (const row of $$("tr.is-selected", region)) if (row.dataset.key !== logKey) row.classList.remove("is-selected");
      const row = logKey ? $(`tr[data-key="${CSS.escape(logKey)}"]`, region) : null;
      const source = row && $(".row-detail", row);
      if (!source) {
        if (!$("[data-row-empty]", box)) {
          const empty = document.createElement("p");
          empty.className = "insp-empty sub muted";
          empty.dataset.rowEmpty = "";
          empty.textContent = "行を選ぶと詳細を表示します";
          box.replaceChildren(empty);
          delete box.dataset.sig;
        }
        return;
      }
      row.classList.add("is-selected");
      const sig = `${logKey}|${source.innerHTML}`;
      if (box.dataset.sig === sig) return;
      box.dataset.sig = sig;
      box.replaceChildren(...[...source.cloneNode(true).childNodes]);
    };
    new MutationObserver(showLog).observe(region, { childList: true, subtree: true });
    const closeLogDrawer = () => {
      setLogDrawer(false);
      const back = logKey && $(`[data-focus-key="log-${CSS.escape(logKey)}"]`, region);
      back?.focus({ preventScroll: true });
    };
    logView.addEventListener("click", (event) => {
      if (event.target.closest("[data-insp-close]")) {
        closeLogDrawer();
        return;
      }
      const row = event.target.closest("[data-region='logs'] tr[data-key]");
      if (!row) return;
      if (!event.target.closest("[data-row-pick]") && event.target.closest("a, button, input, label, select, summary, details")) return;
      if (getSelection()?.toString()) return;
      logKey = row.dataset.key;
      showLog();
      if (narrowLog.matches) {
        setLogDrawer(true);
        $("[data-insp-close]", logView)?.focus({ preventScroll: true });
      }
    });
    logView.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && logView.classList.contains("is-insp-open") && !event.target.closest("details[open], dialog")) {
        event.preventDefault();
        closeLogDrawer();
      }
    });
  }

  // ---------- 字幕ビューワー：閲覧／作業の切替と作業パネルの開閉 ----------
  // 閲覧は読むだけ。選んだモードはブラウザのタブ内で保持し、保存前の補正を表示する間は作業にする。
  if (viewerRoot) {
    const store = (key, value) => { try { sessionStorage.setItem(key, value); } catch { /* 無視 */ } };
    const setMode = (mode) => {
      viewerRoot.classList.toggle("is-work", mode === "work");
      for (const button of $$("[data-viewer-mode]", viewerRoot)) {
        button.setAttribute("aria-pressed", button.dataset.viewerMode === mode ? "true" : "false");
      }
    };
    const setPanel = (open) => viewerRoot.classList.toggle("is-panel-closed", !open);
    let storedMode = "";
    let storedPanel = "";
    try {
      storedMode = sessionStorage.getItem("lr:viewer-mode") || "";
      storedPanel = sessionStorage.getItem("lr:viewer-panel") || "";
    } catch { /* 無視 */ }
    if (storedMode === "work") setMode("work");
    setPanel(storedPanel !== "closed");
    // 1280px未満の右列は引き出し。ツールバーのボタンで開閉し、Escape・✕で閉じる。
    const narrow = window.matchMedia("(max-width: 1279.98px)");
    const insToggle = $("[data-insp-toggle]", viewerRoot);
    const setDrawer = (open) => {
      viewerRoot.classList.toggle("is-insp-open", open);
      insToggle?.setAttribute("aria-expanded", open ? "true" : "false");
    };
    narrow.addEventListener("change", () => { if (!narrow.matches) setDrawer(false); });
    const redoSamples = () => {
      setMode("work");
      setPanel(true);
      if (narrow.matches) setDrawer(true);
      store("lr:viewer-mode", "work");
      store("lr:viewer-panel", "open");
      const tab = $('[data-work-tab="ass"]', samplePanel);
      tab.click();
      samplePanel.scrollTop = 0;
      tab.focus();
      samplePanel.scrollIntoView({ block: "nearest" });
    };
    if (location.hash === "#manual-samples" && samplePanel) {
      redoSamples();
      window.history.replaceState(window.history.state, "", location.pathname + location.search);
    }
    // キーボード向け：表を通らずに作業パネルへ移り、最後にチェックや試聴をした発話行へ戻れるようにする。
    let listFocusKey = "";
    // 閲覧の右列：選んだ行の詳細。行の中の隠れた .row-detail を写し、試聴ボタンは行のものを複製する。
    let selectedKey = "";
    const detailBox = $("[data-row-detail]", viewerRoot);
    const showRowDetail = () => {
      if (!detailBox) return;
      const cues = $("[data-region='subtitle-cues']", viewerRoot);
      for (const row of $$("tr.is-selected", cues)) if (row.dataset.key !== selectedKey) row.classList.remove("is-selected");
      const row = selectedKey ? $(`tr[data-key="${CSS.escape(selectedKey)}"]`, cues) : null;
      const source = row && $(".row-detail", row);
      if (!source) {
        if (!$("[data-row-empty]", detailBox)) {
          const empty = document.createElement("p");
          empty.className = "insp-empty sub muted";
          empty.dataset.rowEmpty = "";
          empty.textContent = "行を選ぶと詳細を表示します";
          detailBox.replaceChildren(empty);
        }
        return;
      }
      row.classList.add("is-selected");
      const sig = source.innerHTML;
      if (detailBox.dataset.sig === `${selectedKey}|${sig}`) return;
      const more = $("[data-insp-more]", detailBox)?.getAttribute("aria-expanded") === "true";
      detailBox.dataset.sig = `${selectedKey}|${sig}`;
      detailBox.replaceChildren(...[...source.cloneNode(true).childNodes]);
      const slot = $("[data-detail-play]", detailBox);
      const play = $("[data-speech-preview]", row);
      if (slot && play) {
        const copy = play.cloneNode(true);
        copy.dataset.focusKey = `detail-${play.dataset.focusKey || ""}`;
        copy.removeAttribute("aria-describedby");
        slot.replaceWith(copy);
      } else slot?.remove();
      const toggle = $("[data-insp-more]", detailBox);
      if (toggle && more) {
        toggle.setAttribute("aria-expanded", "true");
        const body = $("[data-insp-more-body]", detailBox);
        if (body) body.hidden = false;
      }
      paintSpeech();
    };
    const selectRow = (row) => {
      if (!row?.dataset.key || !$(".row-detail", row)) return;
      selectedKey = row.dataset.key;
      showRowDetail();
    };
    onRowsPatched = showRowDetail;
    selectRow($("[data-region='subtitle-cues'] tr#at", viewerRoot));
    viewerRoot.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && viewerRoot.classList.contains("is-insp-open") && !event.target.closest("details[open], dialog")) {
        setDrawer(false);
        insToggle?.focus({ preventScroll: true });
      }
    });
    viewerRoot.addEventListener("click", (event) => {
      if (event.target.closest("[data-edit-ass]") && samplePanel) {
        redoSamples();
        return;
      }
      const pickedRow = event.target.closest("[data-region='subtitle-cues'] tr[data-key]");
      if (pickedRow && (event.target.closest("[data-row-pick], [data-speech-preview]") || !event.target.closest("a, button, input, label, select, summary, details"))) {
        if (!getSelection()?.toString()) selectRow(pickedRow);
      }
      const moreToggle = event.target.closest("[data-insp-more]");
      if (moreToggle) {
        const open = moreToggle.getAttribute("aria-expanded") !== "true";
        moreToggle.setAttribute("aria-expanded", open ? "true" : "false");
        const body = $("[data-insp-more-body]", moreToggle.parentElement);
        if (body) body.hidden = !open;
        return;
      }
      if (event.target.closest("[data-insp-toggle]")) {
        setDrawer(!viewerRoot.classList.contains("is-insp-open"));
        return;
      }
      if (event.target.closest("[data-insp-close]")) {
        setDrawer(false);
        insToggle?.focus({ preventScroll: true });
        return;
      }
      const acted = event.target.closest(".viewer-main [data-focus-key]");
      if (acted) listFocusKey = acted.dataset.focusKey;
      if (event.target.closest("[data-work-skip]")) {
        setPanel(true);
        store("lr:viewer-panel", "open");
        if (narrow.matches) setDrawer(true);
        $(`[data-work-tab="${workTab}"]`, viewerRoot)?.focus({ preventScroll: true });
        $(".work-panel", viewerRoot)?.scrollIntoView({ block: "nearest" });
        return;
      }
      if (event.target.closest("[data-work-return]")) {
        const main = $(".viewer-main", viewerRoot);
        const back = (listFocusKey && $(`[data-focus-key="${CSS.escape(listFocusKey)}"]`, main))
          || $("input:not([disabled]), button:not([data-work-skip]), a[href]", main);
        back?.focus();
        return;
      }
      const mode = event.target.closest("[data-viewer-mode]");
      if (mode) {
        setMode(mode.dataset.viewerMode);
        store("lr:viewer-mode", mode.dataset.viewerMode);
        return;
      }
      const toggle = event.target.closest("[data-work-close], [data-work-open]");
      if (toggle) {
        const open = toggle.hasAttribute("data-work-open");
        // 引き出しの✕は引き出しを閉じる（パネルの開閉は変えない）。
        if (!open && narrow.matches) {
          setDrawer(false);
          insToggle?.focus({ preventScroll: true });
          return;
        }
        setPanel(open);
        store("lr:viewer-panel", open ? "open" : "closed");
        $(open ? "[data-work-close]" : "[data-work-open]", viewerRoot)?.focus({ preventScroll: true });
      }
    });
  }

  // 配信者プロファイルとSRTの操作で使う確認ダイアログ。
  function confirmAction({ title, text, ok, danger = false, facts = [] }) {
    const dialog = $("#voice-confirm-dialog");
    if (!dialog) return Promise.resolve(false);
    $("#vc-title").textContent = title;
    $("#vc-body").textContent = text;
    // 消えるもの・残るもののような対の項目は、本文の上に見出しと値の組で示す
    const list = $("#vc-facts");
    if (list) {
      list.replaceChildren(...facts.flatMap(([term, value]) => {
        const dt = document.createElement("dt");
        const dd = document.createElement("dd");
        dt.textContent = term;
        dd.textContent = value;
        return [dt, dd];
      }));
      list.hidden = !facts.length;
    }
    const button = $("#vc-ok");
    button.textContent = ok;
    button.className = `btn ${danger ? "btn-danger-solid" : "btn-primary"}`;
    dialog.returnValue = "";
    dialogOpeners.set(dialog, document.activeElement);
    return new Promise((resolve) => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
      dialog.showModal();
      $("[data-default-focus]", dialog).focus();
    });
  }
  // ---------- 配信者プロファイル：候補の提示・登録・結び付け ----------
  // 配信者の操作を1つ送り、失敗理由は指定の欄とトーストに出す。
  async function voiceRequest(method, url, payload, noticeKey, timeout) {
    if (noticeKey) actionNotice(noticeKey, "");
    try {
      const result = await api(method, url, payload, timeout);
      if (result.ok) return result.json || {};
      const message = errorText(result);
      if (noticeKey) actionNotice(noticeKey, message);
      toast(message, true);
    } catch {
      toast("結果を確認できませんでした。画面を更新して状態を確認してください", true);
    }
    return null;
  }
  const profileName = () => $("#streamer-panel .profile-detail")?.dataset.name || "";
  document.addEventListener("click", async (event) => {
    const target = event.target.closest("[data-voice-candidates], [data-voice-overlap], [data-voice-register], [data-profile-create], [data-profile-rename], [data-profile-delete], [data-profile-unlink], [data-profile-link-selected], [data-profile-link-to], [data-profile-add-account], [data-sample-delete], [data-profile-reextract]");
    if (!target || target.disabled) return;
    const data = target.dataset;
    if (data.voiceOverlap) {
      const meta = viewerMeta();
      if (!meta?.generation) return;
      parkPanelFocus(target);
      target.disabled = true;
      const result = await voiceRequest("POST", `/api/v1/segments/${encodeURIComponent(data.voiceOverlap)}/voice-overlap`,
        { speech_generation: meta.generation }, `voice:${data.voiceOverlap}`);
      if (result) { toast("重なりの検査を始めました"); markRegions(["speech"]); } else target.disabled = false;
    } else if (data.voiceCandidates) {
      const meta = viewerMeta();
      if (!meta?.generation) return;
      parkPanelFocus(target);
      target.disabled = true;
      const result = await voiceRequest("POST", `/api/v1/segments/${encodeURIComponent(data.voiceCandidates)}/voice-candidates`,
        { speech_generation: meta.generation }, `candidates:${data.voiceCandidates}`);
      if (result) { toast("候補の抽出を始めました"); markRegions(["speech"]); } else target.disabled = false;
    } else if (data.voiceRegister) {
      const meta = viewerMeta();
      if (!meta?.generation || !meta.profileId) return;
      const ids = voiceRegisterTargets(meta, currentSamples(meta).voice);
      if (!ids.length) return;
      const ok = await confirmAction({
        title: "配信者プロファイルに登録しますか？",
        text: `「${meta.profileName}」に試聴した発話 ${ids.length} 件の声の特徴量を保存します。本人の声だけが単独で聞こえることを確認してください。音声は保存しません。登録は配信者パネルから削除できます。`,
        ok: "確認して登録する",
      });
      if (!ok) return;
      parkPanelFocus(target);
      voiceSubmitting = true;
      syncExtendedAssSamples();
      const result = await voiceRequest("POST", `/api/v1/segments/${encodeURIComponent(data.voiceRegister)}/voice-samples`,
        { profile_id: meta.profileId, speech_generation: meta.generation, cue_ids: ids.slice(0, SAMPLE_MAX_COUNT) },
        `voice:${data.voiceRegister}`, 600_000);
      voiceSubmitting = false;
      if (result) {
        const rejected = result.rejected || [];
        toast(`${result.accepted.length} 件を登録しました${rejected.length ? `（${rejected.length} 件は登録できません）` : ""}`, !result.accepted.length);
        actionNotice(`voice:${data.voiceRegister}`, rejected.map((item) => `cue#${item.cue_id}は登録していません（${item.reason}）`).join(" / "));
        markRegions(["speech", "streamers"]);
      }
      syncExtendedAssSamples();
    } else if (data.profileCreate) {
      openProfileName({ title: "配信者を作成", name: data.accountName, note: `アカウント「${data.accountName}」を結び付けて作成します。`, streamerId: Number(data.profileCreate) }, target);
    } else if (data.profileRename) {
      openProfileName({ title: "配信者名を変更", name: profileName(), note: "", profileId: data.profileRename }, target);
    } else if (data.profileDelete) {
      const ok = await confirmAction({
        title: `配信者「${profileName()}」を削除しますか？`,
        facts: [
          ["消えるもの", `声のサンプル ${Number(data.samples || 0).toLocaleString()}件`],
          ["残るもの", `アカウント ${Number(data.accounts || 0).toLocaleString()}件と録画 ${Number(data.recordings || 0).toLocaleString()}件`],
        ],
        text: "元に戻せません。アカウントの結び付けは解除します。バックアップには世代の入れ替わりまで残りますが、復元しても削除済みの内容は戻しません。",
        ok: "削除する", danger: true,
      });
      if (!ok) return;
      if (await voiceRequest("DELETE", `/api/v1/voice-profiles/${data.profileDelete}`, undefined, `profile:${data.profileDelete}`)) {
        toast("配信者を削除しました");
        closeStreamerPanel();
        markRegions(["streamers"]);
      }
    } else if (data.profileUnlink) {
      const ok = await confirmAction({
        title: "結び付けを解除しますか？",
        text: `アカウント「${data.accountName}」を配信者から外します。保存したサンプルは配信者に残ります。`,
        ok: "解除する",
      });
      if (ok && await voiceRequest("DELETE", `/api/v1/streamers/${data.profileUnlink}/profile`, undefined, `link:${data.profileUnlink}`)) {
        toast("結び付けを解除しました");
        markRegions(["streamers"]);
      }
    } else if (data.profileLinkSelected || data.profileLinkTo || data.profileAddAccount) {
      const streamerId = data.profileAddAccount ? $("#pf-add-account")?.value : (data.profileLinkSelected || data.streamer);
      const profileId = data.profileLinkSelected ? $("#sd-profile")?.value : (data.profileLinkTo || data.profileAddAccount);
      if (!streamerId || !profileId) { toast("結び付ける相手を選んでください", true); return; }
      if (await voiceRequest("PUT", `/api/v1/streamers/${streamerId}/profile`, { profile_id: profileId }, `link:${streamerId}`)) {
        toast("アカウントを結び付けました");
        target.blur();
        markRegions(["streamers"]);
      }
    } else if (data.sampleDelete) {
      const ok = await confirmAction({
        title: "サンプルを削除しますか？",
        text: "この声の特徴量を削除します。出典の録画は変わりません。", ok: "削除する", danger: true,
      });
      if (!ok) return;
      stopSpeech();
      if (await voiceRequest("DELETE", `/api/v1/voice-profiles/${data.profile}/samples/${data.sampleDelete}`, undefined, `profile:${data.profile}`)) {
        toast("サンプルを削除しました");
        markRegions(["streamers"]);
      }
    } else if (data.profileReextract) {
      target.disabled = true;
      const result = await voiceRequest("POST", `/api/v1/voice-profiles/${data.profileReextract}/reextract`, undefined, `profile:${data.profileReextract}`, 600_000);
      if (result) {
        toast(`${result.updated} 件を取り直しました${result.unavailable ? `（${result.unavailable} 件は出典を使えません）` : ""}`);
        markRegions(["streamers"]);
      }
      target.disabled = false;
    }
  });
  let profileNameTarget = null;
  function openProfileName({ title, name, note, streamerId, profileId }, opener) {
    const dialog = $("#profile-name-dialog");
    if (!dialog) return;
    profileNameTarget = { streamerId, profileId };
    $("#pn-title").textContent = title;
    $("#pn-target").textContent = note;
    $("#pn-name").value = name || "";
    $("#pn-err").textContent = "";
    dialogOpeners.set(dialog, opener);
    dialog.showModal();
    $("#pn-name").focus();
  }
  $("#profile-name-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = $("#pn-submit");
    submit.disabled = true;
    const { streamerId, profileId } = profileNameTarget;
    const name = $("#pn-name").value;
    try {
      const result = profileId
        ? await api("PATCH", `/api/v1/voice-profiles/${profileId}`, { name })
        : await api("POST", "/api/v1/voice-profiles", { name, streamer_id: streamerId });
      if (!result.ok) { $("#pn-err").textContent = errorText(result); return; }
      $("#profile-name-dialog").close();
      toast(profileId ? "配信者名を変更しました" : "配信者を作成しました");
      markRegions(["streamers"]);
    } catch {
      $("#pn-err").textContent = "結果を確認できませんでした。画面を更新して状態を確認してください";
    } finally {
      submit.disabled = false;
    }
  });

  // ---------- 拡張ASSの削除（標準ASSを動画同名へ戻す） ----------
  const extDeleteDialog = $("#ext-ass-delete-dialog");
  if (extDeleteDialog) {
    const extDeleteMessage = $("[data-ext-ass-delete-message]", extDeleteDialog);
    document.addEventListener("click", (event) => {
      const button = event.target.closest("[data-delete-extended-ass]");
      if (!button || button.disabled) return;
      extDeleteDialog.dataset.segment = button.dataset.deleteExtendedAss;
      extDeleteDialog.dataset.generation = button.dataset.generation;
      if (extDeleteMessage) extDeleteMessage.textContent = "";
      dialogOpeners.set(extDeleteDialog, button);
      extDeleteDialog.showModal();
      $("[data-default-focus]", extDeleteDialog).focus();
    });
    let extDeleting = false;
    $("#ext-ass-delete-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      if (extDeleting) return;
      extDeleting = true;
      const segmentId = extDeleteDialog.dataset.segment;
      const submit = $("button[type=submit]", extDeleteDialog);
      if (submit) submit.disabled = true;
      try {
        const result = await api("DELETE", `/api/v1/segments/${encodeURIComponent(segmentId)}/ass`, {
          generation: extDeleteDialog.dataset.generation,
        });
        if (result.ok) {
          extDeleteDialog.close();
          const body = result.json || {};
          toast(body.standard_restored
            ? "拡張ASSを削除し、標準ASSを再生成しました"
            : "拡張ASSを削除しました");
          if (new URLSearchParams(location.search).get("view") === "extended") {
            const sessionId = $("[data-viewer]")?.dataset.session || "";
            location.assign(`/recordings/${encodeURIComponent(sessionId)}/timeline?seg=${encodeURIComponent(segmentId)}`);
            return;
          }
          markRegions(["speech", "history"]);
          schedule(0);
        } else if (extDeleteMessage) {
          extDeleteMessage.textContent = errorText(result);
        }
      } catch {
        if (extDeleteMessage) extDeleteMessage.textContent = "拡張ASSの削除要求を送信できませんでした。";
      } finally {
        extDeleting = false;
        if (submit) submit.disabled = false;
      }
    });
  }

  // ホームのURL録画：開始できるかは見出し直下の領域（保存先・保守モード）から反映する。
  function instantAvailable() {
    return $("[data-instant-available]")?.dataset.instantAvailable !== "0";
  }
  // サイドバーの件数：保存先メーターの領域に載る data-nav-* をナビの件数へ写す（読めないときは隠す）。
  function syncNavCounts(scope) {
    const source = $("[data-nav-users]", scope);
    if (!source) return;
    for (const key of ["users", "film"]) {
      const target = $(`[data-nav-count="${key}"]`);
      const raw = source.dataset[key === "users" ? "navUsers" : "navFilm"];
      if (!target) continue;
      if (target.hidden !== (raw === "")) target.hidden = raw === "";
      if (raw !== "") replaceText(target, Number(raw).toLocaleString("en-US"));
    }
  }
  // 一覧の見出し件数・表示の切替の件数・録画中の案内は部分更新の領域の外にあるため、部分応答の data-* から写す。
  function syncListCounts(scope) {
    const source = $("[data-list-counts]", scope);
    if (!source) return;
    const head = $("[data-list-head]");
    if (head && source.dataset.head) replaceText(head, source.dataset.head);
    let counts = {};
    try { counts = JSON.parse(source.dataset.counts || "{}"); } catch { /* 読めなければ件数は据え置く */ }
    for (const link of $$("a[data-count-key] .n")) {
      const key = link.parentElement.dataset.countKey;
      if (key in counts) replaceText(link, Number(counts[key]).toLocaleString("en-US"));
    }
    if (source.dataset.running !== undefined) {
      const banner = $("[data-running-banner]");
      const running = Number(source.dataset.running);
      if (banner) {
        banner.hidden = running === 0;
        const n = $("[data-running-n]", banner);
        if (n) replaceText(n, String(running));
      }
    }
  }
  function syncInstant() {
    const submit = $("#instant-submit");
    if (submit && !$("#instant-url")?.readOnly) submit.disabled = !instantAvailable();
  }
  // タイムラインの「拡張ASS」切替は部分更新の外にあるため、拡張ASSの状態欄の公開有無に合わせて有効・無効を切り替える。
  function syncExtendedNav() {
    const box = $("[data-ext-published]");
    if (!box) return;
    const published = box.dataset.extPublished === "true";
    for (const item of $$("[data-ext-nav]")) item.hidden = (item.dataset.extNav === "on") !== published;
    // 生成ボタンも部分更新の外にある。ほかの区間に拡張ASSが無い間は「全区間を作成」を主操作にする。
    const recommendAll = box.dataset.recommendAll === "true";
    for (const hint of $$("[data-recommend-all-hint]")) hint.hidden = !recommendAll;
    for (const button of $$("[data-generate-extended-ass]")) {
      if (!button.dataset.allSegments) {
        // 表示は短い名前（複数区間なら「区間Nだけ」）、アクセス可能名は節の名前。
        const name = published ? "選択したサンプルで再生成" : "選択したサンプルで生成";
        if (button.getAttribute("aria-label") !== name) button.setAttribute("aria-label", name);
        if (!button.hasAttribute("data-only-segment")) setText(button, published ? "再生成" : "生成");
      }
      button.classList.toggle("btn-primary", (button.dataset.allSegments === "1") === recommendAll);
    }
  }
  function restoreNotices(scope) {
    for (const item of $$("[data-action-notice]", scope)) {
      const text = actionNotices.get(item.dataset.actionNotice) || "";
      if (item.textContent !== text) item.textContent = text;
      if (item.hidden !== !text) item.hidden = !text;
    }
  }
  function actionNotice(key, message) {
    if (message) actionNotices.set(key, message);
    else actionNotices.delete(key);
    restoreNotices(document);
  }
  function offsetBase(field) {
    if (field?.hasAttribute("data-base")) return Number(field.dataset.base);
    return Number(field?.defaultValue || 0);
  }
  function shiftToggle(id) {
    return document.querySelector(`[data-use-timeline-shifts="${CSS.escape(id)}"]`);
  }
  function shiftBase(toggle) {
    return toggle?.dataset.baseShifts === "1";
  }
  function updateSyncDraft(id) {
    const field = document.querySelector(`[data-sync-offset="${CSS.escape(id)}"]`);
    if (!field) return;
    const toggle = shiftToggle(id);
    const base = offsetBase(field);
    const baseShifts = toggle ? shiftBase(toggle) : null;
    const prev = syncDrafts.get(id);
    const offsetChanged = field.value !== String(base);
    const shiftChanged = toggle ? toggle.checked !== baseShifts : false;
    if (!offsetChanged && !shiftChanged) syncDrafts.delete(id);
    else syncDrafts.set(id, {
      value: field.value,
      base: prev?.base ?? base,
      useShifts: toggle ? toggle.checked : null,
      baseShifts: prev?.baseShifts ?? baseShifts,
    });
    paintSyncDirty(id);
  }
  // 時刻補正のバーの「未保存」の印：保存値と違う入力か、保存前の補正を表示している間に出す。
  function paintSyncDirty(id) {
    const mark = document.querySelector(`#sync-form-${CSS.escape(id)} [data-sync-dirty]`);
    if (!mark) return;
    const previewing = Boolean(document.querySelector("form.viewer-filter input[name='sync_offset_ms'], form.viewer-filter input[name='use_timeline_shifts']"));
    mark.hidden = !syncDrafts.has(id) && !previewing;
  }
  function restoreSyncDrafts(scope) {
    const fields = $$("[data-sync-offset]", scope);
    const ids = new Set(fields.map((field) => field.dataset.syncOffset));
    for (const id of syncDrafts.keys()) if (!ids.has(id)) syncDrafts.delete(id);
    for (const field of fields) {
      const id = field.dataset.syncOffset;
      const draft = syncDrafts.get(id);
      if (!draft) continue;
      field.value = draft.value;
      const toggle = shiftToggle(id);
      if (toggle && typeof draft.useShifts === "boolean") toggle.checked = draft.useShifts;
      const base = offsetBase(field);
      const baseShifts = toggle ? shiftBase(toggle) : null;
      if (base !== draft.base || (toggle && baseShifts !== draft.baseShifts)) {
        const shiftNote = toggle ? `（時間の飛びの補正：${baseShifts ? "有効" : "無効"}）` : "";
        actionNotices.set(`sync:${id}`, `保存値が ${base} ms${shiftNote} に更新されました。`);
      }
    }
  }
  document.addEventListener("input", (event) => {
    const field = event.target.closest("[data-sync-offset]");
    if (!field) return;
    updateSyncDraft(field.dataset.syncOffset);
  });
  document.addEventListener("change", (event) => {
    const toggle = event.target.closest("[data-use-timeline-shifts]");
    if (!toggle) return;
    updateSyncDraft(toggle.dataset.useTimelineShifts);
  });
  function readOffset(field) {
    const raw = field ? field.value.trim() : "0";
    const offset = /^-?\d+$/.test(raw) ? Number(raw) : NaN;
    if (!Number.isSafeInteger(offset) || offset < -600000 || offset > 600000) return null;
    return offset;
  }
  function setOffset(field, next) {
    field.value = String(Math.max(-600000, Math.min(600000, next)));
    field.dispatchEvent(new Event("input", { bubbles: true }));
  }
  function applyViewerSavedOffset(scope) {
    const marker = $("[data-saved-offset]", scope);
    if (!marker) return;
    const id = marker.dataset.segmentId;
    const saved = Number(marker.dataset.savedOffset);
    if (!id || !Number.isSafeInteger(saved)) return;
    const savedShifts = marker.dataset.savedUseShifts === "1";
    const field = document.querySelector(`[data-sync-offset="${CSS.escape(id)}"]`);
    const toggle = shiftToggle(id);
    const save = document.querySelector(`[data-regen-comment="${CSS.escape(id)}"]`);
    if (save && !save.hasAttribute("data-action-running")) save.disabled = marker.dataset.canSave !== "1";
    if (!field) return;
    const previous = offsetBase(field);
    const previousShifts = toggle ? shiftBase(toggle) : null;
    const draft = syncDrafts.get(id);
    field.dataset.base = String(saved);
    if (toggle) toggle.dataset.baseShifts = savedShifts ? "1" : "0";
    const unchanged = field.value === String(previous) && (!toggle || toggle.checked === previousShifts);
    if (!draft && unchanged) {
      field.value = String(saved);
      field.defaultValue = String(saved);
      if (toggle) {
        toggle.checked = savedShifts;
        toggle.defaultChecked = savedShifts;
      }
    } else if (draft && (draft.base !== saved || (toggle && draft.baseShifts !== savedShifts))) {
      const shiftNote = toggle ? `（時間の飛びの補正：${savedShifts ? "有効" : "無効"}）` : "";
      actionNotice(`sync:${id}`, `保存値が ${saved} ms${shiftNote} に更新されました。`);
    }
  }
  function setPreviewOffsetField(id, offset, saved, useShifts = null, savedShifts = null) {
    const form = document.querySelector("form.viewer-filter");
    if (!form) return;
    let hidden = form.querySelector("input[name='sync_offset_ms']");
    if (String(offset) === String(saved)) {
      hidden?.remove();
    } else {
      if (!hidden) {
        hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = "sync_offset_ms";
        form.appendChild(hidden);
      }
      hidden.value = String(offset);
    }
    let shiftHidden = form.querySelector("input[name='use_timeline_shifts']");
    if (typeof useShifts !== "boolean" || useShifts === savedShifts) {
      shiftHidden?.remove();
    } else {
      if (!shiftHidden) {
        shiftHidden = document.createElement("input");
        shiftHidden.type = "hidden";
        shiftHidden.name = "use_timeline_shifts";
        form.appendChild(shiftHidden);
      }
      shiftHidden.value = useShifts ? "1" : "0";
    }
    paintSyncDirty(id);
    // プレビューは時系列だけを差し替える。状態欄の次の自動更新にも同じ値を渡す。
    const status = regionEl("subtitle-status");
    if (!status) return;
    const params = new FormData(form);
    function withPreview(path) {
      const url = new URL(path, location.origin);
      for (const name of ["sync_offset_ms", "use_timeline_shifts"]) {
        if (params.has(name)) url.searchParams.set(name, params.get(name));
        else url.searchParams.delete(name);
      }
      return url.pathname + url.search + url.hash;
    }
    status.dataset.src = withPreview(status.dataset.src);
  }

  // ---------- ダイアログ ----------
  const requestId = () => crypto.randomUUID().replaceAll("-", "");
  const stopsPending = new Set();
  const stopsInFlight = new Set();
  document.addEventListener("click", (event) => {
    const open = event.target.closest("[data-open]");
    if (open && !open.disabled) {
      const dialog = document.getElementById(open.dataset.open);
      dialogOpeners.set(dialog, open);
      dialog.showModal();
      const input = $("[data-default-focus], input:not([type=hidden])", dialog);
      if (input) { input.focus(); }
      return;
    }
    if (event.target.closest("[data-close]")) { event.target.closest("dialog").close(); return; }
    const stop = event.target.closest("[data-stop]");
    if (stop) {
      const dialog = $("#stop-dialog");
      dialog.dataset.session = stop.dataset.stop;
      dialog.dataset.openToken = requestId();
      $("#stop-submit").disabled = stopsInFlight.has(stop.dataset.stop);
      $("#stop-submit").textContent = stopsPending.has(stop.dataset.stop) ? "停止状態を確認する" : "停止する";
      $("#stop-name").textContent = stop.dataset.name;
      $("#stop-error").textContent = "";
      dialogOpeners.set(dialog, stop);
      dialog.showModal();
      $("[data-default-focus]", dialog).focus();
    }
  });
  const instant = $("#instant-form");
  if (instant) {
    let rid = requestId();
    let unknown = false;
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
      const existing = $("#instant-existing");
      existing.hidden = true;
      submit.disabled = true;
      field.readOnly = true;
      const accepted = () => {
        field.value = "";
        rid = requestId();
        unknown = false;
        toast("録画の開始を受け付けました");
        markRegions(["sessions", "dashboard", "history"]);
      };
      const reconcileStart = async () => {
        const current = await api("GET", `/api/v1/sessions/instant/${rid}`).catch(() => null);
        if (current?.ok) accepted();
        else error.textContent = "開始結果は未確認です。同じ要求の受付をもう一度確認できます";
      };
      try {
        if (unknown) { await reconcileStart(); return; }
        const result = await api("POST", "/api/v1/sessions/instant", { url, request_id: rid });
        if (result.ok && result.json?.session_id) accepted();
        else if (result.status >= 500 || result.ok) throw new Error("unconfirmed start");
        else {
          error.textContent = errorText(result);
          const sessionId = result.json?.error?.session_id;
          if (sessionId && /^[0-9a-f]{32}$/.test(sessionId)) {
            existing.href = `/recordings/${sessionId}`;
            existing.hidden = false;
          } else if (result.status === 422) {
            field.setAttribute("aria-invalid", "true");
            field.focus();
          }
        }
      } catch {
        unknown = true;
        await reconcileStart();
      } finally {
        submit.disabled = !instantAvailable();
        submit.lastChild.textContent = unknown ? "受付を確認する" : "録画を開始";
        field.readOnly = unknown;
      }
    });
  }
  const stopForm = $("#stop-form");
  if (stopForm) {
    stopForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const dialog = $("#stop-dialog");
      const submit = $("#stop-submit");
      const target = dialog.dataset.session;
      const label = $("#stop-name").textContent;
      const token = dialog.dataset.openToken;
      const seesResult = () => dialog.open && token === dialog.dataset.openToken;
      const endpoint = `/api/v1/sessions/${target}`;
      if (stopsInFlight.has(target)) return;
      stopsInFlight.add(target);
      submit.disabled = true;
      let resultState;
      try {
        if (!stopsPending.has(target)) {
          const result = await api("POST", `${endpoint}/stop`).catch(() => null);
          if (result?.ok) resultState = result.json?.state;
          else if (result && result.status < 500) {
            if (seesResult()) $("#stop-error").textContent = errorText(result);
            actionNotice(`stop:${target}`, errorText(result));
            return;
          }
          if (!resultState) stopsPending.add(target);
        }
        if (stopsPending.has(target)) {
          const probe = await api("GET", endpoint).catch(() => null);
          if (probe?.ok && probe.json?.stopping) resultState = "stopping";
          else if (probe?.ok && !probe.json?.active && probe.json?.ended_at) resultState = "finished";
          else if (probe?.ok && probe.json?.active) {
            stopsPending.delete(target);
            if (seesResult()) $("#stop-error").textContent = "このセッションの稼働を確認しました。必要なら停止を指定してください";
            return;
          }
        }
        if (resultState) {
          stopsPending.delete(target);
          actionNotice(`stop:${target}`, "");
          if (seesResult()) dialog.close();
          toast(`${label}：${resultState === "finished" ? "停止済みです" : "停止処理中です"}`);
        } else if (seesResult()) $("#stop-error").textContent = "停止結果は未確認です。同じセッションの状態をもう一度確認できます";
        if (!resultState) actionNotice(`stop:${target}`, "停止結果は未確認です。");
        markRegions(["sessions", "dashboard", "history"]);
      } finally {
        stopsInFlight.delete(target);
        if (dialog.dataset.session === target) {
          submit.disabled = false;
          submit.textContent = stopsPending.has(target) ? "停止状態を確認する" : "停止する";
        }
      }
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
    const saveBar = $("#savebar");
    const browseButtons = $$("[data-browse-folder]", scope);
    let saving = false;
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
      $("#save-text").textContent = saving ? "保存中…" : errors ? `入力エラー ${errors}件（未保存 ${total}件）` : total ? `未保存 ${total}件` : $("#save-text").dataset.result || "変更なし";
      saveButton.disabled = saving || !total;
      discardButton.disabled = saving || !total;
      // 保存バーは未保存の変更・入力エラー・保存中のときだけ出す（別操作での更新の知らせは CSS 側で出す）。
      saveBar.toggleAttribute("data-idle", !total && !errors && !saving);
      for (const browseButton of browseButtons) browseButton.disabled = saving || browseButton.dataset.busy === "1";
      window.onbeforeunload = (total || reorder.status === "editing" || reorder.status === "saving")
        ? (event) => { event.preventDefault(); }
        : null;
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
    if (location.hash === "#credentials" || location.hash === "#models") {
      const anchor = document.getElementById(location.hash.slice(1));
      const index = panels.indexOf(anchor?.closest("[role=tabpanel]"));
      if (index >= 0) selectTab(index, false, false);
      anchor?.scrollIntoView();
    }
    tabs.forEach((tab, index) => {
      tab.addEventListener("click", () => selectTab(index));
      tab.addEventListener("keydown", (event) => {
        const move = { ArrowDown: 1, ArrowUp: -1, ArrowRight: 1, ArrowLeft: -1 }[event.key];
        let next;
        if (event.key === "Home") next = 0;
        else if (event.key === "End") next = tabs.length - 1;
        else if (move) next = (index + move + tabs.length) % tabs.length;
        else return;
        event.preventDefault();
        selectTab(next, true);
      });
    });
    fields.forEach((field) => field.addEventListener("input", () => { clearError(field); delete $("#save-text").dataset.result; refresh(); }));
    for (const browseButton of browseButtons) {
      browseButton.addEventListener("click", async () => {
        const field = document.getElementById(browseButton.getAttribute("aria-controls"));
        if (!field || saving || browseButton.dataset.busy === "1") return;
        browseButton.dataset.busy = "1";
        clearError(field);
        delete $("#save-text").dataset.result;
        refresh();
        let result;
        try {
          result = await api("POST", "/api/v1/settings/recording-root/browse", { initial: field.value }, 600000);
        } catch {
          result = { ok: false, status: 0 };
        }
        browseButton.dataset.busy = "0";
        if (result.ok && result.json?.cancelled) {
          refresh();
          return;
        }
        if (result.ok && typeof result.json?.path === "string" && result.json.path) {
          field.value = result.json.path;
          field.dispatchEvent(new Event("input", { bubbles: true }));
          return;
        }
        field.setAttribute("aria-invalid", "true");
        $(`[data-error-for="${field.dataset.key}"]`, scope).textContent = result.ok ? "フォルダを選択できませんでした" : errorText(result);
        refresh();
        field.focus();
      });
    }
    function clearError(field) {
      field.removeAttribute("aria-invalid");
      $(`[data-error-for="${field.dataset.key}"]`, scope).textContent = "";
    }
    discardButton.addEventListener("click", () => {
      if (saving) return;
      for (const field of fields) {
        if (field.dataset.kind === "bool") field.checked = initial(field); else field.value = field.dataset.initial;
        clearError(field);
      }
      delete $("#save-text").dataset.result;
      refresh();
    });
    async function performSave(values, confirmExpansion) {
      if (saving) return;
      saving = true;
      refresh();
      let result;
      try {
        const currentRevision = scope.dataset.revision;
        const payload = confirmExpansion ? { revision: currentRevision, values, confirm_retention_expansion: true } : { revision: currentRevision, values };
        result = await api("PUT", "/api/v1/settings", payload);
      } catch {
        result = { ok: false, status: 0 };
      }
      const fieldErrors = result.json?.error?.fields || {};
      if ((result.ok && !result.json?.revision) || (!result.ok && (result.status === 0 || result.status >= 500 || (result.status === 409 && !fieldErrors.confirm_retention_expansion)))) {
        try {
          const current = await api("GET", "/api/v1/settings");
          if (!current.ok) throw new Error("settings unavailable");
          scope.dataset.revision = current.json.revision;
          $("#settings-version").textContent = "";
          for (const field of fields) {
            const wasEdited = field.dataset.key in values || !same(field);
            field.dataset.initial = String(current.json.values[field.dataset.key]);
            if (!wasEdited) {
              if (field.dataset.kind === "bool") field.checked = initial(field);
              else field.value = field.dataset.initial;
            }
          }
          saving = false;
          refresh();
          $("#save-text").textContent = "最新の保存値と照合しました。残った未保存の変更を確認してください";
          saveBar.removeAttribute("data-idle");
        } catch {
          saving = false;
          refresh();
          $("#save-text").textContent = "保存結果は未確認です。入力は保持されています";
          saveBar.removeAttribute("data-idle");
        }
        return;
      }
      saving = false;
      if (result.ok) {
        scope.dataset.revision = result.json.revision;
        $("#settings-version").textContent = "";
        for (const field of fields) {
          if (field.dataset.key in values) field.dataset.initial = String(values[field.dataset.key]);
          clearError(field);
        }
        const pending = result.json.pending_restart.length;
        $("#save-text").dataset.result = pending ? `保存しました（再起動後に反映される設定 ${pending}件）` : "保存しました";
        if (values["web.display_font"]) document.documentElement.dataset.font = values["web.display_font"];
        refresh();
        const migration = result.json.migration_pending;
        const saved = pending ? `設定を保存しました。再起動後に反映される設定が ${pending}件あります` : "設定を保存しました";
        toast(migration ? `${saved}。旧保存先に録画が ${migration}件あります。システムの「保存先の移行」から移せます` : saved);
        return;
      }
      if (fieldErrors.confirm_retention_expansion && rcDialog) {
        refresh();
        if (JSON.stringify(changedSettings()) !== JSON.stringify(values)) {
          $("#save-text").textContent = "保存待ちの間に入力が変わりました。現在の条件で保存し直してください";
          return;
        }
        confirmRetention(values);
        return;
      }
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
    function confirmRetention(values) {
      const changeNames = {
        "storage.auto_delete_enabled": "自動削除",
        "storage.archive_retention_days": "保存期間（日）",
        "storage.max_recording_gib": "保存上限（GiB）",
        "storage.min_free_gib": "最低空き容量（GiB）",
      };
      const list = $("#retention-changes");
      list.replaceChildren();
      const format = (value) => typeof value === "boolean" ? (value ? "有効" : "無効") : String(value);
      for (const [key, name] of Object.entries(changeNames)) {
        if (!(key in values)) continue;
        const field = $(`[data-key="${key}"]`, scope);
        const item = document.createElement("li");
        item.textContent = `${name} ${format(initial(field))} → ${format(values[key])}`;
        list.append(item);
      }
      pendingExpansionValues = values;
      dialogOpeners.set(rcDialog, saveButton);
      rcDialog.showModal();
      $("[data-default-focus]", rcDialog).focus();
    }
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
    function changedSettings() {
      const values = {};
      for (const field of fields) {
        if (same(field)) continue;
        const raw = read(field);
        values[field.dataset.key] = ["number", "int"].includes(field.dataset.kind) ? (raw === "" ? raw : Number(raw)) : raw;
      }
      return values;
    }
    saveButton.addEventListener("click", async () => {
      if (!saving) await performSave(changedSettings(), false);
    });
    for (const form of $$("[data-secret]", scope)) {
      const ref = form.dataset.secret;
      const input = $("input", form);
      const message = $(".field-error", form);
      const status = $("[data-secret-state]", form);
      const submit = $("button[type=submit]", form);
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        message.textContent = "";
        if (!input.value) { message.textContent = "値を入力してください（空欄では変更しません）"; return; }
        submit.disabled = true;
        try {
          const result = await api("PUT", `/api/v1/credentials/${ref}`, { value: input.value });
          if (result.ok) { input.value = ""; status.textContent = "設定済み（再起動後に反映）"; $("[data-secret-delete]", form).disabled = false; toast("認証情報を保存しました。再起動後に反映されます"); }
          else message.textContent = errorText(result);
        } finally {
          submit.disabled = input.disabled;
        }
      });
      $("[data-secret-delete]", form).addEventListener("click", (event) => {
        const button = event.currentTarget;
        const dialog = $("#secret-delete-dialog");
        dialog.dataset.ref = ref;
        $("#secret-del-name").textContent = $("label", form).textContent;
        dialog.dataset.deleteButton = "";
        dialog._deleteButton = button;
        dialog._message = message;
        dialog._status = status;
        dialogOpeners.set(dialog, button);
        dialog.showModal();
        $("[data-default-focus]", dialog).focus();
      });
    }
    const secretDeleteForm = $("#secret-delete-form");
    if (secretDeleteForm) {
      secretDeleteForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const dialog = $("#secret-delete-dialog");
        const button = dialog._deleteButton;
        const message = dialog._message;
        const status = dialog._status;
        if (button) button.disabled = true;
        try {
          const result = await api("DELETE", `/api/v1/credentials/${dialog.dataset.ref}`);
          if (result.ok) {
            if (status) status.textContent = "未設定（再起動後に反映）";
            dialog.close();
            toast("認証情報を削除しました。再起動後に未設定になります");
          } else if (message) message.textContent = errorText(result);
        } catch {
          if (message) message.textContent = "通信に失敗しました";
        } finally {
          if (button && !dialog.open) button.disabled = true;
          else if (button) button.disabled = false;
        }
      });
    }
    refresh();
  }

  function formatBytes(value) {
    if (value == null || !Number.isFinite(value)) return "—";
    if (value < 1024 * 1024) return `${Math.round(value / 1024)} KiB`;
    if (value < 1024 ** 3) return `${(value / (1024 * 1024)).toFixed(1)} MiB`;
    return `${(value / (1024 ** 3)).toFixed(2)} GiB`;
  }

  function showModels(payload, targetName) {
      const models = Array.isArray(payload) ? payload : (payload?.models || []);
      const active = Array.isArray(payload) ? null : payload?.active;
      const packs = Array.isArray(payload) ? null : payload?.packs;
      const runtime = Array.isArray(payload) ? null : payload?.runtime;
      const env = Array.isArray(payload) ? null : payload?.environment;

      const activeBox = $("[data-setup-active]");
      if (activeBox && !Array.isArray(payload)) {
        activeBox.hidden = !active;
        if (active) {
          const labelEl = $("[data-setup-active-label]", activeBox);
          if (labelEl) labelEl.textContent = [active.label || "AI機能を準備中", active.step].filter(Boolean).join(" · ");
          const pctEl = $("[data-setup-active-pct]", activeBox);
          if (pctEl) pctEl.textContent = `${active.progress || 0}%`;
          const bar = $("[data-setup-progress]", activeBox);
          if (bar) bar.value = active.progress || 0;
          const detail = $("[data-setup-active-detail]", activeBox);
          if (detail) {
            detail.textContent = active.paused_reason
              || (active.total_bytes ? `${formatBytes(active.downloaded_bytes)} / ${formatBytes(active.total_bytes)}` : "");
          }
        }
      }

      if (packs) {
        for (const p of packs) {
          const row = $(`[data-setup-pack="${p.id}"]`);
          if (!row) continue;
          row.classList.toggle("is-disabled", !p.eligible);
          const checkbox = $("[data-pack-check]", row);
          if (checkbox) checkbox.disabled = !p.eligible;
          const reason = $("[data-pack-reason]", row);
          if (reason) {
            reason.textContent = p.reason || "";
            reason.hidden = !p.reason;
          }
          const sizeEl = $("[data-pack-size]", row);
          if (sizeEl) sizeEl.textContent = p.state === "ready" ? "（準備済み）" : `（目安 ${formatBytes(p.remaining_bytes)}）`;
          const badgeBox = $("[data-pack-badge]", row);
          if (badgeBox) {
            if (p.state === "ready") badgeBox.replaceChildren(badge("live", "準備済み"));
            else if (p.state === "downloading") badgeBox.replaceChildren(badge("cmt", "準備中", true));
            else if (p.state === "waiting") badgeBox.replaceChildren(badge("cmt", "待機中"));
            else if (p.state === "failed") badgeBox.replaceChildren(badge("error", "失敗"));
            else if (p.state === "update_available") badgeBox.replaceChildren(badge("warn", "更新あり"));
            else badgeBox.replaceChildren(badge("idle", "未準備"));
          }
        }
      }

      if (runtime) {
        const rtRow = $(`[data-runtime-row="${runtime.name}"]`);
        if (rtRow) {
          const metaEl = $("[data-runtime-meta]", rtRow);
          if (metaEl) {
            const baseText = runtime.source === "managed"
              ? "アプリ管理環境に構築済み"
              : (runtime.source === "legacy" ? "開発環境の既存ランタイムを利用中" : "GPU対応機で「まとめて準備」または右のボタンから自動構築します");
            metaEl.textContent = (runtime.state === "downloading" || runtime.state === "waiting") && runtime.step
              ? `${baseText} · ${runtime.progress || 0}% · ${runtime.step}`
              : baseText;
          }
          const errEl = $("[data-runtime-error]", rtRow);
          if (errEl) { errEl.textContent = runtime.error || ""; errEl.hidden = !runtime.error; }
          const badgeBox = $("[data-runtime-badge]", rtRow);
          if (badgeBox) {
            if (runtime.state === "ready") badgeBox.replaceChildren(badge("live", "準備済み"));
            else if (runtime.state === "downloading") badgeBox.replaceChildren(badge("cmt", "構築中", true));
            else if (runtime.state === "waiting") badgeBox.replaceChildren(badge("cmt", "待機中"));
            else if (runtime.state === "update_available") badgeBox.replaceChildren(badge("warn", "更新あり"));
            else if (runtime.state === "failed") badgeBox.replaceChildren(badge("error", "構築失敗"));
            else if (runtime.state === "cancelled") badgeBox.replaceChildren(badge("idle", "中止済み"));
            else badgeBox.replaceChildren(badge("idle", "未構築"));
          }
          const btn = $("[data-runtime-build]", rtRow);
          if (btn) {
            const eligible = env ? env.alignment_eligible : true;
            btn.disabled = runtime.state === "ready" || runtime.state === "downloading" || runtime.state === "waiting" || !eligible;
            btn.textContent = runtime.state === "update_available"
              ? "更新する"
              : ((runtime.state === "failed" || runtime.state === "cancelled") ? "再試行" : "ランタイムを構築");
          }
          const rtCancelBtn = $("[data-setup-cancel-item]", rtRow);
          if (rtCancelBtn) rtCancelBtn.hidden = !(runtime.state === "downloading" || runtime.state === "waiting");
        }
      }

      for (const m of models) {
        if (targetName && m.name !== targetName) continue;
        const row = $(`[data-model-row="${m.name}"]`);
        if (!row) continue;
        const meta = $("[data-model-meta]", row);
        const note = meta?.dataset.modelNote || "";
        if (meta) meta.textContent = note;
        const prog = $("[data-model-progress]", row);
        if (prog) {
          const busy = m.state === "downloading" || m.state === "waiting";
          prog.hidden = !busy;
          prog.textContent = busy ? [`${m.progress || 0}%`, m.step].filter(Boolean).join(" · ") : "";
        }
        const envNote = $("[data-model-env]", row);
        if (envNote && typeof m.environment_ready === "boolean") {
          envNote.textContent = m.environment_ready
            ? "別実行環境（align-env）：準備済み"
            : "別実行環境（align-env）：未構築（上の「まとめて準備」または「ランタイムを構築」で自動構築します）";
        }
        const err = $("[data-model-error]", row);
        if (err) { err.textContent = m.error || ""; err.hidden = !m.error; }
        const badgeBox = $("[data-model-badge]", row);
        if (badgeBox) {
          if (m.state === "ready") badgeBox.replaceChildren(badge("live", "取得済み"));
          else if (m.state === "downloading") badgeBox.replaceChildren(badge("cmt", "取得中", true));
          else if (m.state === "waiting") badgeBox.replaceChildren(badge("cmt", "待機中"));
          else if (m.state === "failed") badgeBox.replaceChildren(badge("error", "取得失敗"));
          else if (m.state === "cancelled") badgeBox.replaceChildren(badge("idle", "中止済み"));
          else badgeBox.replaceChildren(badge("idle", "未取得"));
        }
        const btn = $("[data-model-download]", row);
        if (btn) {
          const alignBlocked = m.purpose === "alignment" && env && !env.alignment_eligible;
          btn.disabled = m.state === "ready" || m.state === "downloading" || m.state === "waiting" || Boolean(alignBlocked);
          btn.textContent = m.state === "cancelled" ? "再開" : (m.state === "failed" ? "再試行" : "モデルを取得");
        }
        const cancelBtn = $("[data-setup-cancel-item]", row);
        if (cancelBtn) cancelBtn.hidden = !(m.state === "downloading" || m.state === "waiting");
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
    if (editing || saving) window.onbeforeunload = (event) => { event.preventDefault(); };
    else if (!$("#save")) window.onbeforeunload = null;
    table.dataset.reordering = String(editing);
    if (!(editing && reorder.mode === "drag")) delete table.dataset.dragging;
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
    if (!table || table.dataset.canReorder !== "true" || reorder.status !== "idle") return false;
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
  // 行の表示上のずれ（入れ替えアニメーション中の translateY）。位置の判定はずれを除いた配置で行う。
  const rowShift = (row) => {
    const t = getComputedStyle(row).transform;
    return t && t !== "none" ? new DOMMatrixReadOnly(t).m42 : 0;
  };
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  function applyDraftDom(orderIds) {
    const tbody = $("#streamers-tbody");
    if (!tbody) return;
    const rows = reorderRows();
    // FLIP：並べ替え前の見た目の位置を覚え、移動後に差分から元の位置へ戻して短く滑らせる。
    const before = new Map(rows.map((r) => [r, r.getBoundingClientRect().top]));
    const map = new Map(rows.map((r) => [Number(r.dataset.streamerId), r]));
    for (const id of orderIds) {
      const row = map.get(id);
      if (row) tbody.appendChild(row);
    }
    if (reduceMotion.matches) return;
    for (const row of rows) {
      const delta = before.get(row) - (row.getBoundingClientRect().top - rowShift(row));
      if (Math.abs(delta) < 1) continue;
      row.style.transition = "none";
      row.style.transform = `translateY(${delta}px)`;
      row.getBoundingClientRect();
      row.style.transition = "transform 160ms ease-out";
      row.style.transform = "";
      row.addEventListener("transitionend", () => { row.style.transition = ""; }, { once: true });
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
      result = null;
    }
    if (result?.ok) {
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
    syncReorderUI();
    const current = await api("GET", "/api/v1/streamers").catch(() => null);
    if (!current?.ok) {
      applyDraftDom(reorder.committed);
      reorder.status = "idle";
      reorder.activeId = null;
      reorder.mode = null;
      syncReorderUI();
      const region = document.querySelector("[data-region='streamers']");
      if (region) {
        let note = region.querySelector("[data-reorder-unconfirmed]");
        if (!note) {
          note = document.createElement("p");
          note.className = "notice";
          note.dataset.reorderUnconfirmed = "true";
          note.setAttribute("role", "status");
          region.prepend(note);
        }
        note.textContent = "並び順の結果は未確認です。ページを開き直して確認してください";
      }
      toast("並び順の結果は未確認です。ページを開き直して確認してください", true);
      return;
    }
    const latest = current.json.items.map((row) => row.id);
    const table = $("#streamers-table");
    if (latest.length === reorder.committed.length && latest.every((id) => reorder.committed.includes(id))) {
      applyDraftDom(latest);
      table.dataset.orderRev = String(current.json.order_revision);
    } else {
      applyDraftDom(reorder.committed);
      table.dataset.canReorder = "false";
    }
    toast(result && result.status < 500 ? errorText(result) : "最新の並び順を照合しました", Boolean(result && result.status < 500));
    reorder.status = "idle"; reorder.activeId = null; reorder.mode = null;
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
    // ポインターに追従する像は取っ手ではなく行全体にする（つかんだ位置を保つ）。
    const row = handle.closest("tr[data-streamer-id]");
    if (row) {
      const rect = row.getBoundingClientRect();
      event.dataTransfer.setDragImage(row, event.clientX - rect.left, event.clientY - rect.top);
      // 像を写し取った後で、一覧に残る元の行を移動先の枠（プレースホルダー）の見た目にする。
      const table = $("#streamers-table");
      setTimeout(() => { if (table && reorder.status === "editing" && reorder.mode === "drag") table.dataset.dragging = "true"; }, 0);
    }
  });
  document.addEventListener("dragover", (event) => {
    if (reorder.status !== "editing" || reorder.mode !== "drag") return;
    const row = event.target.closest("tr[data-streamer-id]");
    if (!row) return;
    event.preventDefault();
    const from = reorder.draft.indexOf(reorder.activeId);
    const over = reorder.draft.indexOf(Number(row.dataset.streamerId));
    if (from < 0 || over < 0) return;
    const rect = row.getBoundingClientRect();
    const top = rect.top - rowShift(row);
    const after = event.clientY > top + rect.height / 2;
    let insertAt = over + (after ? 1 : 0);
    if (from < insertAt) insertAt -= 1;
    if (insertAt !== from) moveReorder(insertAt);
  });
  document.addEventListener("drop", (event) => {
    if (reorder.status !== "editing" || reorder.mode !== "drag" || !event.target.closest("tr[data-streamer-id]")) return;
    event.preventDefault();
    commitReorder();
  });
  document.addEventListener("dragend", () => {
    if (reorder.status === "editing" && reorder.mode === "drag") cancelReorder();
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
      if (reorder.status === "idle") {
        if (startReorder(id, "keyboard")) announce("並べ替えを開始しました。上下矢印で移動、Enterで確定、Escapeで取消");
      }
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
    // 並べ替え中の名前は詳細へのリンクではなく、行の一部として扱う。
    if (reorder.status !== "idle" && event.target.closest("[data-panel-open]")) event.preventDefault();
    if (reorder.status === "editing" && reorder.mode === "pointer") {
      const row = event.target.closest("tr[data-streamer-id]");
      if (row && !event.target.closest("button, input, label, summary, a:not([data-panel-open])")) {
        const idx = reorder.draft.indexOf(Number(row.dataset.streamerId));
        if (idx >= 0) { moveReorder(idx); commitReorder(); }
        return;
      }
    }
    const orderMode = event.target.closest("[data-order-mode]");
    if (orderMode) {
      if (reorder.status !== "idle") { toast("先に並べ替えを保存または取り消してください"); return; }
      const table = $("#streamers-table");
      const revision = table ? Number(table.dataset.orderRev || 0) : reorder.revision;
      orderMode.disabled = true;
      try {
        const configRevision = document.querySelector("[data-config-rev]")?.dataset.configRev;
        const result = await api("PUT", "/api/v1/streamers/order-mode", { mode: orderMode.dataset.orderMode, revision, config_revision: configRevision });
        if (result.ok) { location.reload(); } else { toast(errorText(result), true); }
      } catch {
        toast("表示順の結果が未確認です。ページを開き直して確認してください", true);
      } finally { orderMode.disabled = false; }
      return;
    }
    const editBtn = event.target.closest("[data-edit-streamer]");
    if (editBtn) {
      const row = editBtn.closest("[data-streamer-id]");
      const dialog = $("#streamer-edit-dialog");
      dialog.dataset.streamerId = row.dataset.streamerId;
      $("#se-target").textContent = `${row.dataset.platform} · @${row.dataset.nid}（IDは変更できません）`;
      $("#se-name").value = row.dataset.name;
      $("#se-mon").checked = row.dataset.mon === "true";
      $("#se-rec").checked = row.dataset.rec === "true";
      $("#se-rec").disabled = !$("#se-mon").checked;
      $("#se-err").textContent = "";
      dialogOpeners.set(dialog, editBtn);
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
      dialogOpeners.set(dialog, delBtn);
      dialog.showModal();
      $("[data-default-focus]", dialog).focus();
      return;
    }
    const checkBtn = event.target.closest("[data-check-streamer]");
    if (checkBtn) {
      const id = checkBtn.dataset.checkStreamer;
      // 押した配信者の一覧の行だけ「確認中」にしてボタンを押せなくし、終わったら時刻を「0秒前」にする（続く部分更新で正確な値に置き換わる）
      const rows = $$(`#streamers-tbody tr[data-streamer-id="${CSS.escape(id)}"]`);
      const buttons = [checkBtn, ...rows.map((row) => $("[data-check-streamer]", row))].filter(Boolean);
      for (const button of buttons) { button.disabled = true; button.dataset.actionRunning = ""; }
      rows.forEach((row) => row.classList.add("is-checking"));
      try {
        const result = await api("POST", `/api/v1/streamers/${id}/check`);
        if (result.ok) {
          actionNotice(`check:${id}`, "");
          toast(`状態確認：${result.json.state}${result.json.reason ? "（" + result.json.reason + "）" : ""}`);
          for (const row of rows) {
            const time = $("[data-last-checked]", row);
            if (time) { time.textContent = "0秒前"; time.classList.remove("faint", "is-stale"); }
          }
          markRegions(["streamers"]);
        } else actionNotice(`check:${id}`, errorText(result));
      } catch {
        actionNotice(`check:${id}`, "手動確認の結果を取得できませんでした。");
      } finally {
        rows.forEach((row) => row.classList.remove("is-checking"));
        for (const button of buttons) { delete button.dataset.actionRunning; button.disabled = false; }
        schedule(0);
      }
      return;
    }
    const step = event.target.closest("[data-offset-step]");
    if (step) {
      const field = step.closest("form")?.querySelector("[data-sync-offset]");
      const current = readOffset(field);
      if (!field || current === null) {
        toast("時刻補正は -600000〜600000 の整数ミリ秒で指定してください", true);
        return;
      }
      setOffset(field, current + Number(step.dataset.offsetStep));
      return;
    }
    const reset = event.target.closest("[data-offset-reset]");
    if (reset) {
      const field = reset.closest("form")?.querySelector("[data-sync-offset]");
      if (field) setOffset(field, 0);
      return;
    }
    const preview = event.target.closest("[data-preview-offset]");
    if (preview) {
      const id = preview.dataset.previewOffset;
      const field = document.querySelector(`[data-sync-offset="${id}"]`);
      const toggle = shiftToggle(id);
      const offset = readOffset(field);
      if (offset === null) {
        toast("時刻補正は -600000〜600000 の整数ミリ秒で指定してください", true);
        return;
      }
      const region = document.querySelector("[data-region='subtitle-cues']");
      if (!region) return;
      const saved = offsetBase(field);
      const savedShifts = toggle ? shiftBase(toggle) : null;
      const useShifts = toggle ? toggle.checked : null;
      const url = new URL(region.dataset.src, location.origin);
      if (offset === saved) url.searchParams.delete("sync_offset_ms");
      else url.searchParams.set("sync_offset_ms", String(offset));
      if (toggle && useShifts !== savedShifts) url.searchParams.set("use_timeline_shifts", useShifts ? "1" : "0");
      else url.searchParams.delete("use_timeline_shifts");
      url.searchParams.set("page", "1");
      const next = `${url.pathname}${url.search}`;
      preview.disabled = true;
      try {
        const response = await fetch(next, { cache: "no-store" });
        if (!response.ok) {
          toast("補正のプレビューを表示できませんでした", true);
        } else {
          region.innerHTML = await response.text();
          region.dataset.src = next;
          setPreviewOffsetField(id, offset, saved, useShifts, savedShifts);
        }
      } catch {
        toast("補正のプレビューを表示できませんでした", true);
      } finally {
        preview.disabled = false;
      }
      return;
    }
    const srtAction = event.target.closest("[data-export-srt], [data-delete-srt]");
    if (srtAction) {
      const group = srtAction.closest("[data-srt-actions]");
      if (srtAction.disabled || group.hasAttribute("data-action-running")) return;
      const { segmentId: id, deleteSrt, exportSrt, generation, file, segmentNo } = srtAction.dataset;
      const kind = deleteSrt || exportSrt;
      const label = kind === "comment" ? "コメントSRT" : "音声SRT";
      const url = `/api/v1/segments/${encodeURIComponent(id)}/${kind}-srt`;
      const output = $("[data-export-srt]", group);
      const note = kind === "speech" && output.disabled
        ? "保存済みの文字起こしがないため、再出力には再文字起こしが必要です。"
        : "次に手動で出力するまで自動更新しません。";
      if (deleteSrt && !await confirmAction({
        title: `区間${segmentNo}の${label}を削除`,
        text: `「${file}」だけを削除します。元に戻せません。動画、コメント、保存済みの発話、他の字幕は残ります。ファイルが既にない場合は出力記録だけを解除します。${note}`,
        ok: "削除する", danger: true,
      })) return;
      const buttons = $$("button:not(:disabled)", group);
      buttons.forEach(button => { button.disabled = true; });
      group.dataset.actionRunning = "";
      try {
        const result = deleteSrt ? await api("DELETE", url, { generation }) : await api("POST", url, {});
        const state = result.json?.export_state ?? result.json?.srt_state;
        if (!result.ok) toast(errorText(result), true);
        else if (deleteSrt && state === "unexported") {
          toast(result.json.removed ? `${label}を削除しました` : `${label}の出力記録を解除しました`);
          if (buttons.includes(output)) {
            output.disabled = false;
            output.focus({ preventScroll: true });
          }
        } else if (deleteSrt) toast("SRTの削除結果を確認できませんでした", true);
        else if (state === "valid") toast("SRTを録画フォルダに出力しました");
        else if (state === "none") toast("出力対象の字幕がありません。以前に出力したSRTは保持されます");
        else toast(result.json?.error || "SRTを出力できませんでした", true);
      } catch {
        toast(deleteSrt ? "SRTの削除結果を確認できませんでした" : "SRTの出力結果を確認できませんでした", true);
      } finally {
        buttons.forEach(button => { button.disabled = false; });
        delete group.dataset.actionRunning;
        markRegions(["history", "speech"]);
        schedule(0);
      }
      return;
    }
    const regenCmt = event.target.closest("[data-regen-comment]");
    if (regenCmt) {
      const id = regenCmt.dataset.regenComment;
      const field = document.querySelector(`[data-sync-offset="${id}"]`);
      const toggle = shiftToggle(id);
      const offset = readOffset(field);
      if (offset === null) {
        toast("時刻補正は -600000〜600000 の整数ミリ秒で指定してください", true);
        return;
      }
      const saved = offsetBase(field);
      const savedShifts = toggle ? shiftBase(toggle) : null;
      const useShifts = toggle ? toggle.checked : null;
      const draft = syncDrafts.get(id);
      const offsetConflict = Boolean(draft && draft.base !== saved);
      const shiftConflict = Boolean(draft && toggle && draft.baseShifts !== savedShifts);
      if (offsetConflict || shiftConflict) {
        draft.base = saved;
        if (toggle) draft.baseShifts = savedShifts;
        const shiftNote = toggle ? `（時間の飛びの補正：${savedShifts ? "有効" : "無効"}）` : "";
        actionNotice(`sync:${id}`, `現在の保存値は ${saved} ms${shiftNote} です。現在の入力で保存する場合はもう一度押してください。`);
        return;
      }
      regenCmt.disabled = true;
      regenCmt.dataset.actionRunning = "";
      try {
        const payload = {
          sync_offset_ms: offset, expected_sync_offset_ms: draft?.base ?? saved,
        };
        if (toggle) {
          payload.use_timeline_shifts = useShifts;
          payload.expected_use_timeline_shifts = draft?.baseShifts ?? savedShifts;
        }
        const result = await api("POST", `/api/v1/segments/${id}/comment-sync`, payload);
        if (result.ok && result.json?.saved === true) {
          if (field) {
            field.dataset.base = String(offset);
            field.defaultValue = String(offset);
          }
          if (toggle) {
            toggle.dataset.baseShifts = useShifts ? "1" : "0";
            toggle.defaultChecked = Boolean(useShifts);
          }
          syncDrafts.delete(id);
          actionNotice(`sync:${id}`, "");
          const region = document.querySelector("[data-region='subtitle-cues']");
          if (region) {
            const url = new URL(region.dataset.src, location.origin);
            url.searchParams.delete("sync_offset_ms");
            url.searchParams.delete("use_timeline_shifts");
            region.dataset.src = `${url.pathname}${url.search}`;
          }
          setPreviewOffsetField(id, offset, offset, useShifts, useShifts);
          if (field) field.title = `保存済み ${offset.toLocaleString("ja-JP")} ms。＋で遅らせ、−で早めます`;
        } else actionNotice(`sync:${id}`, result.ok ? "時刻補正を保存できませんでした。" : errorText(result));
        const excluded = result.json?.excluded;
        const received = result.json?.received_fallback;
        const extra = typeof excluded === "number" && typeof received === "number" && (excluded || received)
          ? `（範囲外 ${excluded} 件、受信時刻 ${received} 件）` : "";
        if (!result.ok) toast(errorText(result), true);
        else if (result.json?.saved && (["failed", "held"].includes(result.json.srt_state) || result.json.sibling_failures?.length)) {
          const where = result.json.sibling_failures?.length ? "録画の概要で該当区間を確認してください。" : (result.json.error || "");
          toast(`時刻補正を保存しました${extra}。コメントSRTの再出力が必要です。${where}`, true);
        } else if (result.json?.saved) toast(`時刻補正を保存しました${extra}`);
        else toast("時刻補正を保存できませんでした", true);
        markRegions(["history", "speech"]);
      } catch {
        actionNotice(`sync:${id}`, "時刻補正の保存結果は未確認です。");
        markRegions(["history", "speech"]);
      } finally {
        regenCmt.disabled = false;
        delete regenCmt.dataset.actionRunning;
        schedule(0);
      }
      return;
    }
    const regenSp = event.target.closest("[data-regen-speech]");
    if (regenSp) {
      regenSp.disabled = true;
      try {
        const result = await api("POST", `/api/v1/segments/${regenSp.dataset.regenSpeech}/speech`);
        if (result.ok) { toast("文字起こしの再実行を受け付けました"); markRegions(["history", "speech", "dashboard"]); }
        else toast(errorText(result), true);
      } catch {
        toast("文字起こしの受付を確認できませんでした。区間の字幕状態を読み直します", true);
        markRegions(["history", "speech"]);
      } finally { regenSp.disabled = false; }
      return;
    }
    const autoAss = event.target.closest("[data-request-auto-ass]");
    if (autoAss) {
      if (autoAss.disabled) return;
      const { requestAutoAss: id, generation, profile, profileVersion, overwriteGeneration, segmentNo } = autoAss.dataset;
      if (overwriteGeneration && !await confirmAction({
        title: `区間${segmentNo}の拡張ASSを上書きしますか？`,
        text: "この区間から本人音声を自動で選び直します。生成に成功すると、手動で作成した版も含め、現在の拡張ASSは置き換わります。元に戻せません。",
        ok: "上書きして再生成", danger: true,
      })) return;
      autoAss.disabled = true;
      try {
        const result = await api("POST", `/api/v1/segments/${encodeURIComponent(id)}/ass`, {
          mode: "extended", speech_generation: generation,
          auto_select: {
            profile_id: profile, profile_version: Number(profileVersion),
            overwrite_generation: overwriteGeneration || null,
          },
        });
        if (result.ok) toast("本人音声の自動選択と拡張ASSの生成を受け付けました");
        else toast(errorText(result), true);
      } catch {
        toast("自動生成の受付を確認できませんでした。区間の字幕状態を読み直します", true);
      } finally {
        autoAss.disabled = false;
        markRegions(["history", "speech", "dashboard"]);
        schedule(0);
      }
      return;
    }
    const regenAss = event.target.closest("[data-regen-ass]");
    if (regenAss) {
      regenAss.disabled = true;
      try {
        const result = await api("POST", `/api/v1/segments/${regenAss.dataset.regenAss}/ass`);
        if (result.ok) { toast("ASSの再生成を受け付けました"); markRegions(["history", "speech"]); }
        else toast(errorText(result), true);
      } catch {
        toast("ASSの受付を確認できませんでした。区間の字幕状態を読み直します", true);
        markRegions(["history", "speech"]);
      } finally { regenAss.disabled = false; }
      return;
    }
    const cancelJob = event.target.closest("[data-cancel-speech], [data-cancel-extended-ass]");
    if (cancelJob) {
      const speechId = cancelJob.dataset.cancelSpeech;
      const path = speechId
        ? `/api/v1/segments/${speechId}/speech/cancel`
        : `/api/v1/segments/${cancelJob.dataset.cancelExtendedAss}/ass/cancel`;
      cancelJob.disabled = true;
      try {
        const result = await api("POST", path);
        if (result.ok) toast(result.json.cancelling ? "中止を受け付けました" : "中止する処理はありません（すでに終了しています）");
        else toast(errorText(result), true);
      } catch {
        toast("中止の受付は未確認です。区間の字幕状態を読み直します", true);
      } finally {
        cancelJob.disabled = false;
        markRegions(["history", "speech", "dashboard"]);
      }
      return;
    }
    const recStart = event.target.closest("#reconcile-start");
    if (recStart) {
      recStart.disabled = true;
      try {
        const result = await api("POST", "/api/v1/storage/reconcile");
        if (result.ok) { toast("ストレージ照合を受け付けました"); markRegions(["system"]); }
        else toast(errorText(result), true);
      } catch {
        toast("照合の受付は未確認です。最新の実行状態を確認します", true);
        markRegions(["system"]);
      } finally { recStart.disabled = false; }
      return;
    }
    const recCancel = event.target.closest("#reconcile-cancel");
    if (recCancel) {
      recCancel.disabled = true;
      try {
        const result = await api("POST", `/api/v1/storage/reconcile/cancel?run_id=${recCancel.dataset.runId}`);
        if (result.ok) toast(result.json.cancelling ? "ストレージ照合の取消を受け付けました" : "対象の照合は実行されていません");
        else toast(errorText(result), true);
      } catch {
        toast("照合の取消結果は未確認です", true);
      } finally { recCancel.disabled = false; markRegions(["system"]); }
      return;
    }
    const backupNow = event.target.closest("#backup-now");
    if (backupNow) {
      backupNow.disabled = true;
      try {
        const result = await api("POST", "/api/v1/backups");
        if (result.ok) toast("DBのバックアップを作成しました");
        else toast(errorText(result), true);
      } catch {
        toast("バックアップの結果を確認できませんでした。一覧を読み直します", true);
      } finally { backupNow.disabled = false; markRegions(["system"]); }
      return;
    }
    const backupRestore = event.target.closest("[data-backup-restore]");
    if (backupRestore && !backupRestore.disabled) {
      const dialog = $("#backup-restore-dialog");
      dialog.dataset.name = backupRestore.dataset.backupRestore;
      dialog.dataset.selection = backupRestore.dataset.selection;
      $("#backup-restore-name").textContent = `${backupRestore.dataset.label} のバックアップ`;
      $("#backup-restore-error").textContent = "";
      $("#backup-restore-submit").disabled = false;
      dialogOpeners.set(dialog, backupRestore);
      dialog.showModal();
      $("[data-default-focus]", dialog).focus();
      return;
    }
    const backupCancel = event.target.closest("#backup-restore-cancel");
    if (backupCancel) {
      backupCancel.disabled = true;
      try {
        const result = await api("DELETE", "/api/v1/backups/restore");
        if (result.ok) toast(result.json.cancelled ? "復元を取り消しました" : "待っている復元はありません");
        else toast(errorText(result), true);
      } catch {
        toast("取り消しの結果を確認できませんでした", true);
      } finally { backupCancel.disabled = false; markRegions(["system"]); }
      return;
    }
    const migStart = event.target.closest("#migration-start");
    if (migStart) {
      migStart.disabled = true;
      try {
        const result = await api("POST", "/api/v1/storage/migrations");
        if (result.ok) { toast("保存先の移行を開始しました"); markRegions(["system"]); }
        else toast(errorText(result), true);
      } catch {
        toast("移行の受付は未確認です。最新の実行状態を確認します", true);
        markRegions(["system"]);
      } finally { migStart.disabled = false; }
      return;
    }
    const migCancel = event.target.closest("#migration-cancel");
    if (migCancel) {
      migCancel.disabled = true;
      try {
        const result = await api("POST", `/api/v1/storage/migrations/cancel?run_id=${migCancel.dataset.runId}`);
        if (result.ok) toast(result.json.cancelling ? "処理中の録画を終えたら移行を中止します" : "移行は実行されていません");
        else toast(errorText(result), true);
      } catch {
        toast("移行の中止結果は未確認です", true);
      } finally { migCancel.disabled = false; markRegions(["system"]); }
      return;
    }
    const setupPrepare = event.target.closest("[data-setup-prepare]");
    if (setupPrepare) {
      const packs = (setupPrepare.dataset.setupPrepare || "").split(",").filter(Boolean);
      const recordConsent = setupPrepare.dataset.recordConsent === "true";
      setupPrepare.disabled = true;
      try {
        const result = await api("POST", "/api/v1/setup/prepare", { packs, record_consent: recordConsent });
        if (result.ok) toast(result.json.message || "AI機能の準備を開始しました");
        else toast(errorText(result), true);
      } catch {
        toast("準備開始の結果を確認できませんでした", true);
      } finally {
        setupPrepare.disabled = false;
        markRegions(["dashboard", "models", "system"]);
      }
      return;
    }
    const setupPrepareSelected = event.target.closest("[data-setup-prepare-selected]");
    if (setupPrepareSelected) {
      const packs = $$("[data-pack-check]:checked:enabled").map((el) => el.dataset.packCheck).filter(Boolean);
      if (!packs.length) { toast("準備する機能パックを1つ以上選んでください", true); return; }
      setupPrepareSelected.disabled = true;
      try {
        const result = await api("POST", "/api/v1/setup/prepare", { packs, record_consent: true });
        if (result.ok) {
          const { previous_config_revision: before, config_revision: after } = result.json || {};
          // 同意保存の直前の版を画面が持っているときだけ追従する。別タブの保存を含む版は採用しない。
          if (settings && before && after && settings.dataset.revision === before) {
            settings.dataset.revision = after;
            const versionNotice = $("#settings-version");
            if (versionNotice) versionNotice.textContent = "";
          }
          toast(result.json.message || "準備を開始しました");
        } else toast(errorText(result), true);
        const response = await fetch("/api/v1/models", { cache: "no-store" });
        if (response.ok) showModels(await response.json());
      } catch {
        toast("準備開始の結果を確認できませんでした", true);
      } finally {
        setupPrepareSelected.disabled = false;
        state.dirty.add("models");
        schedule(0);
      }
      return;
    }
    const runtimeBuild = event.target.closest("[data-runtime-build]");
    if (runtimeBuild) {
      const comp = runtimeBuild.dataset.runtimeBuild;
      runtimeBuild.disabled = true;
      try {
        const result = await api("POST", "/api/v1/setup/prepare", { components: [comp] });
        if (result.ok) toast(result.json.message || "ランタイム構築を開始しました");
        else toast(errorText(result), true);
        const response = await fetch("/api/v1/models", { cache: "no-store" });
        if (response.ok) showModels(await response.json());
      } catch {
        runtimeBuild.disabled = false;
        toast("ランタイム構築の結果を確認できませんでした", true);
      } finally {
        state.dirty.add("models");
        schedule(0);
      }
      return;
    }
    const setupCancel = event.target.closest("[data-setup-cancel], [data-setup-cancel-item]");
    if (setupCancel) {
      const comp = setupCancel.dataset.setupCancelItem || null;
      setupCancel.disabled = true;
      try {
        const result = await api("POST", "/api/v1/setup/cancel", comp ? { component: comp } : {});
        if (result.ok) toast(result.json.message || "準備を中止しました");
        else toast(errorText(result), true);
        const response = await fetch("/api/v1/models", { cache: "no-store" });
        if (response.ok) showModels(await response.json());
      } catch {
        toast("中止結果を確認できませんでした", true);
      } finally {
        setupCancel.disabled = false;
        state.dirty.add("models");
        schedule(0);
      }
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
        if (response.ok) showModels(await response.json(), name);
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
    // 概要の「次の操作」から、タイムラインを作業モード（拡張ASSのタブ）で開く。遷移はリンクのまま。
    if (event.target.closest("a[data-open-work]")) {
      try {
        sessionStorage.setItem("lr:viewer-mode", "work");
        sessionStorage.setItem("lr:viewer-panel", "open");
        sessionStorage.setItem(WORK_TAB_KEY, "ass");
      } catch { /* 保存できなくても閲覧で開く */ }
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
  // 設定の表示フォント：Noto Sans JP がこのPCに無いと黙って代替書体になるため、実フォントの有無を示す。
  // フォントは配布しない方針（verification-catalog §実フォント）。ローカルの判定だけで外部へ取りに行かない。
  for (const note of $$("[data-font-check]")) {
    const family = note.dataset.fontCheck;
    const apply = () => {
      let installed = false;
      try { installed = document.fonts.check(`16px "${family}"`, "あ") && localFontRenders(family); } catch { installed = false; }
      note.textContent = installed
        ? `${family} はこのPCにインストールされています。`
        : `${family} はこのPCに見つかりません。選ぶと Yu Gothic UI などで代わりに表示されます。使うときは公式配布元から入手してインストールしてください（通常運用マニュアル §2）。`;
      note.classList.toggle("sub-warn", !installed);
      note.hidden = false;
    };
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(apply);
    else apply();
  }
  // document.fonts.check は未知のローカル書体でも true を返す実装があるため、描画幅でも確かめる。
  function localFontRenders(family) {
    const canvas = document.createElement("canvas");
    const ctx = canvas.getContext("2d");
    if (!ctx) return true;
    const sample = "あいうえおアイウエオ漢字ABCabc0123";
    const widths = ["monospace", "serif"].map((base) => {
      ctx.font = `32px ${base}`;
      const plain = ctx.measureText(sample).width;
      ctx.font = `32px "${family}", ${base}`;
      return Math.abs(ctx.measureText(sample).width - plain) > 0.5;
    });
    return widths.some(Boolean);
  }

  function confirmAutoStop(name) {
    const dialog = $("#auto-stop-dialog");
    if (!dialog) return Promise.resolve(true);
    const label = $("#as-name");
    if (label) label.textContent = name || "この配信者";
    dialog.returnValue = "";
    return new Promise((resolve) => {
      const done = () => {
        dialog.removeEventListener("close", done);
        resolve(dialog.returnValue === "stop");
      };
      dialog.addEventListener("close", done);
      dialog.showModal();
      $("[data-default-focus]", dialog)?.focus();
    });
  }
  document.addEventListener("change", async (event) => {
    const toggle = event.target.closest("[data-toggle-mon], [data-toggle-rec]");
    if (toggle) {
      const row = toggle.closest("[data-streamer-id]");
      const id = row.dataset.streamerId;
      const monitoring = toggle.hasAttribute("data-toggle-mon");
      const key = monitoring ? "monitoring_enabled" : "recording_enabled";
      const wanted = toggle.checked;
      const wasOn = (monitoring ? row.dataset.mon : row.dataset.rec) === "true";
      if (updatingStreamers.has(id)) {
        toggle.checked = wasOn;
        return;
      }
      if (wasOn && !wanted && row.dataset.autoLive === "true") {
        const ok = await confirmAutoStop(row.dataset.name || "");
        if (!ok) {
          toggle.checked = wasOn;
          return;
        }
      }
      const mon = $("[data-toggle-mon]", row);
      const rec = $("[data-toggle-rec]", row);
      const actions = $$("button, input", row);
      const initiallyDisabled = new Set(actions.filter((control) => control.disabled));
      if (state.inflight?.dataset.region === "streamers") state.generation += 1;
      toggle.checked = (monitoring ? row.dataset.mon : row.dataset.rec) === "true";
      updatingStreamers.add(id);
      row.setAttribute("aria-busy", "true");
      actions.forEach((control) => { control.disabled = true; });
      let current;
      try {
        const result = await api("PATCH", `/api/v1/streamers/${id}`, { [key]: wanted }).catch(() => null);
        if (result?.ok && result.json) {
          current = result.json;
          actionNotice(`check:${id}`, "");
          toast(`${row.dataset.name}：${monitoring ? "監視" : "自動録画"}を${current[key] ? "ON" : "OFF"}にしました`);
        } else if (!result || result.status >= 500 || result.ok) {
          const snapshot = await api("GET", "/api/v1/streamers").catch(() => null);
          current = snapshot?.json?.items?.find((item) => String(item.id) === id);
          toast(current ? "最新の配信者設定を照合しました" : "設定結果は未確認です。ページを開き直して確認してください", !current);
          if (!current) {
            actionNotice(`check:${id}`, "設定結果は未確認です。現在の設定を確認してください。");
            return;
          }
        } else {
          toast(errorText(result), true);
        }
        actions.forEach((control) => { control.disabled = initiallyDisabled.has(control); });
        if (current) {
          mon.checked = current.monitoring_enabled;
          rec.checked = current.recording_enabled;
          row.dataset.mon = String(mon.checked);
          row.dataset.rec = String(rec.checked);
          mon.closest("label").lastElementChild.textContent = mon.checked ? "ON" : "OFF";
          rec.closest("label").lastElementChild.textContent = rec.checked ? "ON" : "OFF";
          rec.disabled = !mon.checked;
          $("[data-check-streamer]", row).disabled = !mon.checked;
        }
        if (document.activeElement === body && !toggle.disabled) toggle.focus();
      } finally {
        if (!current) actions.forEach((control) => { control.disabled = initiallyDisabled.has(control); });
        row.removeAttribute("aria-busy");
        updatingStreamers.delete(id);
        markRegions(["streamers", "dashboard"]);
      }
      return;
    }
    if (event.target.id === "se-mon") { $("#se-rec").disabled = !event.target.checked; }
  });

  // 行末のメニュー（details.menu）：外側のクリック・項目の選択・Escapeで閉じる。
  document.addEventListener("click", (event) => {
    for (const menu of $$("details.menu[open]")) {
      if (!menu.contains(event.target) || event.target.closest(".menu-body button")) menu.open = false;
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const menu = event.target.closest?.("details.menu[open]");
    if (menu) { event.preventDefault(); menu.open = false; $("summary", menu).focus(); } // 他の Esc 処理（詳細パネル・試聴）へ渡さない
  });

  // 行全体のリンク：操作要素以外のクリックで行の名前リンクへ移る（配信者の行は詳細パネル側で扱う）。
  document.addEventListener("click", (event) => {
    if (event.defaultPrevented || event.button !== 0) return;
    const row = event.target.closest("tr.row-link");
    if (!row || row.dataset.streamerId || event.target.closest("a, button, input, select, label, summary, details")) return;
    if (getSelection()?.toString()) return;
    const link = $("a.name", row);
    if (!link) return;
    if (event.ctrlKey || event.metaKey) window.open(link.href, "_blank", "noopener");
    else link.click();
  });

  // フィルターの選択肢は変えた時点で反映する。data-live-filter の検索欄は入力の区切り（0.5秒）で送り、
  // 読み込み後に同じ欄へカーソルを戻す。ポップオーバー内の日付等は「適用」かEnterで確定。
  const LIVE_FOCUS = "lr-live-filter-focus";
  const liveSubmit = (form, field) => {
    if (field?.id) { try { sessionStorage.setItem(LIVE_FOCUS, field.id); } catch { /* 保存できなくても送信する */ } }
    form.requestSubmit();
  };
  document.addEventListener("change", (event) => {
    const select = event.target.closest("form.filters select");
    if (select && !select.closest(".filter-more, .pop-body")) liveSubmit(select.form, select);
  });
  let liveTimer = 0;
  document.addEventListener("input", (event) => {
    const field = event.target.closest("form[data-live-filter] input[type=search]");
    if (!field || event.isComposing) return;
    clearTimeout(liveTimer);
    liveTimer = setTimeout(() => liveSubmit(field.form, field), 500);
  });
  document.addEventListener("compositionend", (event) => {
    const field = event.target.closest?.("form[data-live-filter] input[type=search]");
    if (field) field.dispatchEvent(new Event("input", { bubbles: true }));
  });
  document.addEventListener("submit", (event) => {
    clearTimeout(liveTimer);
    // 絞り込みのGET送信では空の項目をURLに載せない（送信直後に元へ戻す）。
    const form = event.target;
    if (!form.matches?.("form.filters") || (form.method || "get").toLowerCase() !== "get") return;
    const blanks = $$("input[name], select[name]", form).filter((field) => !field.disabled && field.value === "");
    blanks.forEach((field) => { field.disabled = true; });
    setTimeout(() => blanks.forEach((field) => { field.disabled = false; }), 0);
  }, true);
  try {
    const focusId = sessionStorage.getItem(LIVE_FOCUS);
    sessionStorage.removeItem(LIVE_FOCUS);
    const field = focusId && document.getElementById(focusId);
    if (field?.closest("form[data-live-filter]")) {
      field.focus();
      if (field.type === "search") field.setSelectionRange(field.value.length, field.value.length);
    }
  } catch { /* 復元できなくても表示は続ける */ }

  const addStreamerForm = $("#streamer-add-form");
  if (addStreamerForm) {
    // URLのホストからサービスを合わせる。IDだけの入力では選択を変えない。
    const SERVICE_BY_HOST = [[/^https?:\/\/(?:www\.|m\.)?tiktok\.com(?:[/?#]|$)/i, "tiktok", "TikTok"], [/^https?:\/\/twitcasting\.tv(?:[/?#]|$)/i, "twitcasting", "ツイキャス"]];
    $("#sa-id").addEventListener("input", (event) => {
      const note = $("#sa-detected");
      const hit = SERVICE_BY_HOST.find(([pattern]) => pattern.test(event.target.value.trim()));
      if (!hit) { note.textContent = ""; return; }
      const select = $("#sa-platform");
      if (select.value !== hit[1]) { select.value = hit[1]; note.textContent = `URLからサービスを「${hit[2]}」に合わせました`; }
      $("#sa-err").textContent = "";
    });
    $("#sa-platform").addEventListener("change", () => { $("#sa-detected").textContent = ""; });
    addStreamerForm.addEventListener("reset", () => { $("#sa-detected").textContent = ""; $("#sa-err").textContent = ""; });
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
        if (result.ok) { $("#streamer-add-dialog").close(); addStreamerForm.reset(); toast("配信者を追加しました"); markRegions(["streamers"]); }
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
        const row = document.querySelector(`[data-streamer-id="${dialog.dataset.streamerId}"]`);
        const autoLive = row?.dataset.autoLive === "true";
        const monOff = row?.dataset.mon === "true" && !$("#se-mon").checked;
        const recOff = row?.dataset.rec === "true" && !$("#se-rec").disabled && !$("#se-rec").checked;
        if (autoLive && (monOff || recOff)) {
          const ok = await confirmAutoStop($("#se-name").value.trim());
          if (!ok) return;
        }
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
        // 詳細画面で削除したときは、対象がなくなるので一覧へ戻る。
        if (result.ok && $(`#streamer-panel .streamer-detail[data-streamer-id="${dialog.dataset.streamerId}"]`)) closeStreamerPanel();
        if (result.ok) { dialog.close(); toast("配信者を削除しました（履歴は保持されます）"); markRegions(["streamers"]); }
        else $("#sd-err").textContent = errorText(result);
      } finally { submit.disabled = false; }
    });
  }

  // ---------- 右パネル：アカウントパネル／配信者パネル（全幅一覧の右。1280px未満はドロワー）。選択はURLと同期する ----------
  const streamerSplit = $("#streamer-split");
  function streamerListUrl() {
    const src = regionEl("streamers")?.dataset.src || "/partials/streamers";
    const query = src.split("?")[1] || "";
    return `/streamers${query ? `?${query}` : ""}`;
  }
  function markStreamerSelection() {
    const panel = $("#streamer-panel");
    const id = panel && !panel.hidden ? $(".streamer-detail", panel)?.dataset.streamerId : null;
    for (const row of $$("#streamers-tbody tr[data-streamer-id]")) {
      const selected = row.dataset.streamerId === id;
      row.classList.toggle("sel", selected);
      if (selected) row.setAttribute("aria-current", "true"); else row.removeAttribute("aria-current");
    }
  }
  // 1280px未満はパネルがドロワー（一覧の上に重なる）。出している間は背面（一覧・絞り込み・左のサイドバー）を inert にして、Tab が背面へ出ないようにする。
  const drawerQuery = matchMedia("(width < 1280px)");
  function syncDrawerInert() {
    const panel = $("#streamer-panel");
    const on = Boolean(panel && !panel.hidden && drawerQuery.matches);
    // 一覧の領域と、同じ main 内の見出し・絞り込みなど（パネルの外）、スクリムの下になるサイドバーとスキップリンク。
    const outside = [
      regionEl("streamers"), $(".sidebar"), $(".skip"),
      ...[...(streamerSplit?.parentElement?.children || [])].filter((el) => el !== streamerSplit),
    ];
    for (const el of outside) if (el) el.inert = on;
  }
  drawerQuery.addEventListener("change", syncDrawerInert);
  let panelRequest = 0;
  function closeStreamerPanel() {
    // 読込中の選択も取り消す（閉じたあとに読込が終わってパネルが開き直らないようにする）。
    panelRequest += 1;
    const panel = $("#streamer-panel");
    if (!panel || panel.hidden) return;
    stopSpeech();
    const profileId = $(".profile-detail", panel)?.dataset.profileId;
    const opener = $(profileId ? `#streamers-tbody [data-profile-open="${CSS.escape(profileId)}"]`
      : `#streamers-tbody [data-panel-open="${CSS.escape($(".streamer-detail", panel)?.dataset.streamerId || "")}"]`);
    panel.hidden = true;
    panel.replaceChildren();
    for (const name of ["data-region", "data-on", "data-src", "aria-label"]) panel.removeAttribute(name);
    streamerSplit.classList.remove("has-panel");
    syncDrawerInert();
    history.replaceState(null, "", streamerListUrl());
    document.title = "配信者 | LiveRecorder";
    markStreamerSelection();
    opener?.focus();
  }
  async function openStreamerPanel(id, profile = false) {
    const panel = $("#streamer-panel");
    const path = profile ? `profiles/${encodeURIComponent(id)}` : encodeURIComponent(id);
    const src = `/partials/streamers/${path}/panel`;
    // 連続で選んだときは最後の選択だけを反映し、失敗応答はパネルへ差し込まない。
    const ticket = ++panelRequest;
    const response = await fetch(src, { cache: "no-store", signal: AbortSignal.timeout(TIMEOUT) }).catch(() => null);
    const html = response?.ok ? await response.text().catch(() => null) : null;
    if (ticket !== panelRequest) return;
    if (html === null) { toast("詳細を読み込めませんでした", true); return; }
    stopSpeech();
    panel.innerHTML = html;
    Object.assign(panel.dataset, { region: "streamer-panel", on: "streamers sessions history speech", src });
    const name = $(".streamer-detail, .profile-detail", panel)?.dataset.name;
    if (name) panel.setAttribute("aria-label", `${name} の詳細`);
    panel.hidden = false;
    streamerSplit.classList.add("has-panel");
    const query = streamerListUrl().split("?")[1];
    history.replaceState(null, "", `/streamers/${path}${query ? `?${query}` : ""}`);
    panel.scrollTop = 0;
    if (name) document.title = `${name} | 配信者 | LiveRecorder`;
    markStreamerSelection();
    $("#panel-title", panel)?.setAttribute("tabindex", "-1");
    syncDrawerInert();
    if (drawerQuery.matches) $("#panel-title", panel)?.focus();
  }
  if (streamerSplit) {
    streamerSplit.addEventListener("click", (event) => {
      if (event.target.closest("[data-panel-close]")) { event.preventDefault(); closeStreamerPanel(); return; }
      if (reorder.status !== "idle") return;
      if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      const profileLink = event.target.closest("[data-profile-open]");
      if (profileLink) { event.preventDefault(); openStreamerPanel(profileLink.dataset.profileOpen, true); return; }
      const link = event.target.closest("[data-panel-open]");
      const row = event.target.closest("#streamers-tbody tr[data-streamer-id]");
      if (!link && (!row || event.target.closest("button, input, label, summary, details, a"))) return;
      event.preventDefault();
      openStreamerPanel(link ? link.dataset.panelOpen : row.dataset.streamerId);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !event.defaultPrevented && !$("dialog[open]") && !event.target.closest?.("details.menu[open], details.pop[open]")) closeStreamerPanel();
    });
    new MutationObserver(markStreamerSelection).observe(regionEl("streamers"), { childList: true });
    // URL を直接開いてパネルが出ている場合も、ドロワーなら背面を止めて最初のフォーカスをパネルへ移す。
    const initialTitle = $("#streamer-panel:not([hidden]) #panel-title");
    if (initialTitle) {
      syncDrawerInert();
      if (drawerQuery.matches) { initialTitle.setAttribute("tabindex", "-1"); initialTitle.focus(); }
    }
  }

  // ---------- 録画詳細の「一覧へ戻る」：最後に開いた録画一覧（絞り込み・ページ）をセッションに覚えて戻す ----------
  const RECORDINGS_LIST_KEY = "lr:recordings-list";
  if (location.pathname === "/recordings") {
    try { sessionStorage.setItem(RECORDINGS_LIST_KEY, location.search); } catch { /* 保存できなくても一覧は使える */ }
  }
  const recordingsBack = $("[data-recordings-back]");
  if (recordingsBack?.hidden) {
    let stored = null;
    try { stored = sessionStorage.getItem(RECORDINGS_LIST_KEY); } catch { /* 読めなければ出さない */ }
    // 一覧のクエリ文字列だけを受け取り、別のパスや別のホストへは向けない。
    if (stored !== null && (stored === "" || stored.startsWith("?"))) {
      recordingsBack.setAttribute("href", `/recordings${stored}#recording-${encodeURIComponent(recordingsBack.dataset.recordingsBack)}`);
      recordingsBack.hidden = false;
    }
  }

  // ---------- M6 保守操作（アーカイブ削除。照合ボタンは領域更新後も効くよう文書へ委譲） ----------
  const archDelForm = $("#archive-del-form");
  if (archDelForm) {
    const dialog = $("#archive-del-dialog");
    const error = $("#ad-err");
    const submit = $("#ad-submit");
    const check = $("#ad-check");
    const endpoint = "/api/v1/sessions/" + dialog.dataset.sessionId;
    let unresolved = false;

    function deletedArchive() {
      dialog.close();
      // 一覧から開いたときは見出しの「一覧へ戻る」（絞り込み付き）へ、無ければ録画一覧へ戻る。
      const back = $("a[data-recordings-back]");
      window.location.assign(back && !back.hidden ? back.href : "/recordings");
    }

    async function checkDeletionStatus() {
      check.disabled = true;
      try {
        const current = await api("GET", endpoint);
        if (current.ok && current.json?.deleted) {
          deletedArchive();
          return;
        }
        const archive = current.ok && current.json?.archive;
        if (archive && archive.state !== "running" && archive.state !== "unknown") {
          unresolved = false;
          submit.disabled = !archive.allowed;
          check.hidden = true;
          error.textContent = archive.reason || "アーカイブは現在も存在します。必要なら対象を確認して操作してください";
        } else {
          error.textContent = "削除の結果を確認できません。現在の削除状態を再確認してください";
        }
      } catch {
        error.textContent = "削除の結果を確認できません。通信が回復したら現在の削除状態を確認してください";
      } finally {
        check.disabled = false;
        markRegions(["history", "speech"]);
      }
    }

    check.addEventListener("click", checkDeletionStatus);
    archDelForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (unresolved || submit.disabled) return;
      error.textContent = "";
      submit.disabled = true;
      try {
        const result = await api("DELETE", endpoint);
        if (result.ok && result.json?.deleted) {
          deletedArchive();
          return;
        }
        if (result.status < 500 && result.status !== 404) {
          error.textContent = errorText(result);
          if (result.status !== 409) {
            submit.disabled = false;
            return;
          }
        }
      } catch { /* 応答未確認時は読取で照合する。 */ }
      unresolved = true;
      check.hidden = false;
      await checkDeletionStatus();
    });
  }

  // 「無題」で決まったファイル名を配信タイトルへ付け直す（録画詳細）。名前はボタンの値で開くたびに入れ直す。
  const retitleForm = $("#retitle-form");
  if (retitleForm) {
    const dialog = $("#retitle-dialog");
    const error = $("#rt-err");
    const submit = $("#rt-submit");
    document.addEventListener("click", (event) => {
      const opener = event.target.closest("[data-retitle]");
      if (!opener || opener.disabled) return;
      dialog.dataset.sessionId = opener.dataset.retitle;
      $("#rt-files").textContent = opener.dataset.files || "";
      $("#rt-old").textContent = opener.dataset.old || "";
      $("#rt-new").textContent = opener.dataset.new || "";
      error.textContent = "";
      submit.disabled = false;
      dialogOpeners.set(dialog, opener);
      dialog.showModal();
      $("[data-default-focus]", dialog)?.focus();
    });
    retitleForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (submit.disabled || !dialog.dataset.sessionId) return;
      error.textContent = "";
      submit.disabled = true;
      try {
        const result = await api("POST", `/api/v1/sessions/${dialog.dataset.sessionId}/retitle`, {});
        if (result.ok) {
          dialog.close();
          toast(`ファイル名を付け直しました（${result.json?.renamed_files ?? 0} 件）`);
        } else {
          error.textContent = errorText(result);
          submit.disabled = result.status >= 500;
        }
      } catch {
        error.textContent = "結果を確認できませんでした。画面を更新して名前を確かめてください";
      } finally {
        markRegions(["history"]);
      }
    });
  }

  const backupRestoreForm = $("#backup-restore-form");
  if (backupRestoreForm) {
    backupRestoreForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const dialog = $("#backup-restore-dialog");
      const button = $("#backup-restore-submit");
      const error = $("#backup-restore-error");
      if (button.disabled) return;
      button.disabled = true;
      error.textContent = "";
      try {
        const result = await api("POST", "/api/v1/backups/restore", {
          name: dialog.dataset.name, selection: dialog.dataset.selection,
        });
        if (result.ok) {
          dialog.close();
          toast("復元を受け付けました。トレイがバックエンドを停止して復元し、再起動します");
        } else {
          error.textContent = errorText(result);
          button.disabled = result.status === 409 || result.status >= 500;
        }
      } catch {
        error.textContent = "受付を確認できませんでした。システム画面で復元の待ち状態を確かめてください";
      } finally {
        markRegions(["system"]);
      }
    });
  }

  const speechRetryForm = $("#speech-retry-form");
  if (speechRetryForm) {
    speechRetryForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = $("#speech-retry-submit");
      if (button.disabled) return;
      button.disabled = true;
      const error = $("#speech-retry-error");
      error.textContent = "";
      try {
        const result = await api("POST", "/api/v1/speech/retry-failed");
        if (result.ok) {
          $("#speech-retry-dialog").close();
          toast("失敗した音声字幕 " + result.json.queued + " 件の再試行を受け付けました");
        } else error.textContent = errorText(result);
      } catch {
        error.textContent = "再試行の受付を確認できませんでした。システムの音声字幕のキューで現在の状態を確認してください";
      } finally {
        button.disabled = false;
        markRegions(["history", "speech", "dashboard"]);
      }
    });
  }

  // ---------- ログの日時（西暦。ブラウザの日時選択は日本語表示で和暦を出す） ----------
  function mountLogDateTimes() {
    const fields = $$("[data-dt-field]");
    if (!fields.length) return;
    const week = ["日", "月", "火", "水", "木", "金", "土"];
    const pad = (value) => String(value).padStart(2, "0");
    const parse = (raw) => {
      const match = /^(\d{4})[-/](\d{2})[-/](\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?$/.exec(raw.trim());
      if (!match) return null;
      const year = Number(match[1]);
      const month = Number(match[2]);
      const day = Number(match[3]);
      const date = new Date(year, month - 1, day);
      if (date.getFullYear() !== year || date.getMonth() !== month - 1 || date.getDate() !== day) return null;
      const hour = match[4] === undefined ? 0 : Number(match[4]);
      const minute = match[5] === undefined ? 0 : Number(match[5]);
      const second = match[6] === undefined ? 0 : Number(match[6]);
      if (hour > 23 || minute > 59 || second > 59) return null;
      return { year, month, day, hour, minute, second };
    };
    let active = null;

    function place(pop, anchor) {
      const rect = anchor.getBoundingClientRect();
      const width = pop.offsetWidth;
      const height = pop.offsetHeight;
      let left = rect.left;
      let top = rect.bottom + 4;
      if (left + width > window.innerWidth - 8) left = Math.max(8, window.innerWidth - width - 8);
      if (top + height > window.innerHeight - 8) top = Math.max(8, rect.top - height - 4);
      pop.style.left = `${Math.round(left)}px`;
      pop.style.top = `${Math.round(top)}px`;
    }
    function close() {
      if (!active) return;
      active.pop.hidden = true;
      active.button.setAttribute("aria-expanded", "false");
      active = null;
    }

    for (const field of fields) {
      const input = $("input", field);
      const button = $(".dt-open", field);
      const pop = $(".dt-pop", field);
      const dateOnly = field.dataset.dtField === "date";
      const stamp = (value) => {
        const day = `${value.year}/${pad(value.month)}/${pad(value.day)}`;
        if (dateOnly) return day;
        return `${day} ${pad(value.hour)}:${pad(value.minute)}:${pad(value.second)}`;
      };
      let parts = parse(input.value);
      const today = new Date();
      let view = parts
        ? { year: parts.year, month: parts.month }
        : { year: today.getFullYear(), month: today.getMonth() + 1 };
      let mode = "days";
      let yearStart = 1;
      button.setAttribute("aria-expanded", "false");

      function write(next) {
        parts = next;
        input.value = stamp(next);
      }
      function shift(delta) {
        const index = view.year * 12 + (view.month - 1) + delta;
        const year = Math.floor(index / 12);
        if (year < 1 || year > 9999) return false;
        view = { year, month: (index % 12) + 1 };
        return true;
      }
      function withinYear(year) {
        return year >= 1 && year <= 9999;
      }
      function canPage(delta) {
        if (mode === "years") {
          const next = yearStart + delta * 12;
          return next >= 1 && next <= 9988;
        }
        if (mode === "months") return withinYear(view.year + delta);
        const index = view.year * 12 + (view.month - 1) + delta;
        return withinYear(Math.floor(index / 12));
      }
      function render(focus) {
        const year = view.year;
        const month = view.month;
        const blanks = new Date(year, month - 1, 1).getDay();
        const days = new Date(year, month, 0).getDate();
        const selected = parts && parts.year === year && parts.month === month ? parts.day : null;
        pop.replaceChildren();
        const head = document.createElement("div");
        head.className = "dt-head";
        const prev = document.createElement("button");
        prev.type = "button";
        prev.className = "btn btn-sm dt-nav-prev";
        prev.textContent = "前";
        const title = document.createElement("button");
        title.type = "button";
        title.className = "dt-title";
        const next = document.createElement("button");
        next.type = "button";
        next.className = "btn btn-sm dt-nav-next";
        next.textContent = "次";
        if (mode === "months") {
          prev.setAttribute("aria-label", "前の年");
          next.setAttribute("aria-label", "次の年");
          title.textContent = `${year}年`;
          title.setAttribute("aria-label", `${year}年を選ぶ`);
        } else if (mode === "years") {
          prev.setAttribute("aria-label", "前の12年");
          next.setAttribute("aria-label", "次の12年");
          title.textContent = `${yearStart}–${yearStart + 11}`;
          title.setAttribute("aria-label", "月の選択に戻る");
        } else {
          prev.setAttribute("aria-label", "前の月");
          next.setAttribute("aria-label", "次の月");
          title.textContent = `${year}年${month}月`;
          title.setAttribute("aria-label", `${year}年${month}月を選ぶ`);
        }
        prev.disabled = !canPage(-1);
        next.disabled = !canPage(1);
        head.append(prev, title, next);
        const grid = document.createElement("div");
        let weekRow = null;
        let focusEl = null;
        const choice = (label, pressed, onClick) => {
          const item = document.createElement("button");
          item.type = "button";
          item.className = "dt-choice";
          item.textContent = label;
          if (pressed) {
            item.classList.add("is-selected");
            item.setAttribute("aria-pressed", "true");
            focusEl = item;
          }
          item.tabIndex = pressed ? 0 : -1;
          item.addEventListener("click", onClick);
          grid.append(item);
          return item;
        };
        if (mode === "months") {
          grid.className = "dt-choices";
          for (let itemMonth = 1; itemMonth <= 12; itemMonth += 1) {
            choice(`${itemMonth}月`, itemMonth === month, () => {
              view = { year, month: itemMonth };
              mode = "days";
              render(parts && parts.year === year && parts.month === itemMonth ? parts.day : 1);
            });
          }
        } else if (mode === "years") {
          grid.className = "dt-choices";
          for (let itemYear = yearStart; itemYear < yearStart + 12; itemYear += 1) {
            choice(String(itemYear), itemYear === year, () => {
              view = { year: itemYear, month };
              mode = "months";
              render(true);
            });
          }
        } else {
          weekRow = document.createElement("div");
          weekRow.className = "dt-week";
          for (const name of week) {
            const cell = document.createElement("span");
            cell.textContent = name;
            weekRow.append(cell);
          }
          grid.className = "dt-days";
          for (let index = 0; index < blanks; index += 1) grid.append(document.createElement("span"));
          const dayFocus = typeof focus === "number" ? focus : (selected || 1);
          for (let day = 1; day <= days; day += 1) {
            const dayButton = document.createElement("button");
            dayButton.type = "button";
            dayButton.className = "dt-day";
            dayButton.textContent = String(day);
            dayButton.setAttribute("aria-label", `${year}年${month}月${day}日`);
            if (day === selected) {
              dayButton.classList.add("is-selected");
              dayButton.setAttribute("aria-pressed", "true");
            }
            dayButton.tabIndex = day === dayFocus ? 0 : -1;
            if (dayButton.tabIndex === 0) focusEl = dayButton;
            dayButton.addEventListener("click", () => {
              const blankEnd = !parts && field.dataset.dtDefault === "end";
              write({
                year, month, day,
                hour: parts ? parts.hour : (blankEnd ? 23 : 0),
                minute: parts ? parts.minute : (blankEnd ? 59 : 0),
                second: parts ? parts.second : (blankEnd ? 59 : 0),
              });
              if (dateOnly) {
                close();
                button.focus();
                return;
              }
              render(day);
            });
            grid.append(dayButton);
          }
        }
        let time = null;
        if (!dateOnly) {
        time = document.createElement("div");
        time.className = "dt-time";
        for (const [label, key, max] of [["時", "hour", 23], ["分", "minute", 59], ["秒", "second", 59]]) {
          const wrap = document.createElement("label");
          wrap.className = "dt-unit";
          const caption = document.createElement("span");
          caption.textContent = label;
          const number = document.createElement("input");
          number.className = "input";
          number.type = "number";
          number.min = "0";
          number.max = String(max);
          number.step = "1";
          number.dataset.unit = key;
          number.value = pad(parts ? parts[key] : 0);
          number.setAttribute("aria-label", label);
          number.addEventListener("change", () => {
            const parsedNumber = Math.trunc(Number(number.value));
            const value = Math.min(max, Math.max(0, Number.isFinite(parsedNumber) ? parsedNumber : 0));
            const had = parts;
            const base = had || { year: view.year, month: view.month, day: 1, hour: 0, minute: 0, second: 0 };
            write({ ...base, [key]: value });
            if (!had) {
              render(base.day);
              $(`[data-unit="${key}"]`, pop).focus();
            } else number.value = pad(value);
          });
          wrap.append(caption, number);
          time.append(wrap);
        }
        }
        const foot = document.createElement("div");
        foot.className = "dt-foot";
        const clear = document.createElement("button");
        clear.type = "button";
        clear.className = "btn btn-sm dt-clear";
        clear.textContent = "クリア";
        foot.append(clear);
        const body = [head];
        if (weekRow) body.push(weekRow);
        body.push(grid);
        if (time) body.push(time);
        body.push(foot);
        pop.append(...body);
        if (focus === true && !focusEl) {
          focusEl = grid.querySelector("button");
          if (focusEl) focusEl.tabIndex = 0;
        }
        title.addEventListener("click", () => {
          if (mode === "days") mode = "months";
          else if (mode === "months") {
            yearStart = Math.min(9988, Math.max(1, year - 5));
            mode = "years";
          } else mode = "months";
          render(true);
        });
        prev.addEventListener("click", () => {
          if (mode === "years") {
            if (!canPage(-1)) return;
            yearStart -= 12;
          } else if (mode === "months") {
            if (!withinYear(year - 1)) return;
            view = { year: year - 1, month };
          } else if (!shift(-1)) return;
          render();
          $(".dt-nav-prev", pop).focus();
        });
        next.addEventListener("click", () => {
          if (mode === "years") {
            if (!canPage(1)) return;
            yearStart += 12;
          } else if (mode === "months") {
            if (!withinYear(year + 1)) return;
            view = { year: year + 1, month };
          } else if (!shift(1)) return;
          render();
          $(".dt-nav-next", pop).focus();
        });
        clear.addEventListener("click", () => {
          parts = null;
          input.value = "";
          render();
          $(".dt-clear", pop).focus();
        });
        grid.addEventListener("keydown", (event) => {
          const current = document.activeElement;
          if (!current || !grid.contains(current)) return;
          const buttons = [...grid.querySelectorAll("button")];
          const index = buttons.indexOf(current);
          const columns = grid.classList.contains("dt-days") ? 7 : 3;
          const move = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -columns, ArrowDown: columns }[event.key];
          const next = index + move;
          if (index < 0 || move === undefined || next < 0 || next >= buttons.length) return;
          const target = buttons[next];
          event.preventDefault();
          for (const item of buttons) item.tabIndex = -1;
          target.tabIndex = 0;
          target.focus();
        });
        if (focusEl && (typeof focus === "number" || focus === true)) focusEl.focus();
      }
      pop.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || mode === "days") return;
        event.stopPropagation();
        event.preventDefault();
        mode = mode === "years" ? "months" : "days";
        render(mode === "days" ? undefined : true);
        if (mode === "days") $(".dt-title", pop).focus();
      });
      button.addEventListener("click", () => {
        if (active && active.field === field) {
          close();
          return;
        }
        const raw = input.value.trim();
        if (!raw) parts = null;
        else {
          const parsed = parse(raw);
          if (parsed) {
            parts = parsed;
            view = { year: parsed.year, month: parsed.month };
          }
        }
        if (active) close();
        mode = "days";
        document.body.append(pop);
        pop.hidden = false;
        button.setAttribute("aria-expanded", "true");
        active = { field, button, pop };
        render(parts ? parts.day : 1);
        place(pop, field);
      });
    }

    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !active) return;
      const button = active.button;
      close();
      button.focus();
    });
    document.addEventListener("pointerdown", (event) => {
      if (!active) return;
      if (active.field.contains(event.target) || active.pop.contains(event.target)) return;
      close();
    });
    const follow = () => { if (active) place(active.pop, active.field); };
    window.addEventListener("resize", follow);
    window.addEventListener("scroll", follow, true);
  }

  // ---------- 表示件数の保存（全一覧共通） ----------
  document.addEventListener("submit", async (event) => {
    const form = event.target.closest?.("form.pager-form");
    const select = form && $("select[name='page_size']", form);
    if (!select) return;
    event.preventDefault();
    const size = Number(select.value);
    if (Number.isInteger(size) && size >= 1) {
      try { await api("PUT", "/api/v1/ui/page-size", { page_size: size }); } catch { /* 遷移は継続 */ }
    }
    const action = form.getAttribute("action") || location.pathname;
    const params = new URLSearchParams(new FormData(form));
    location.assign(`${action}?${params.toString()}`);
  });

  // ---------- 起動 ----------
  state.recording = Number($("[data-rec-count]")?.dataset.recCount ?? NaN);
  state.activityLabel = $("#top-badge")?.dataset.activityLabel || "";
  if (Number.isNaN(state.recording)) state.recording = undefined;
  showFresh();
  tick();
  mountLogDateTimes();
  connect();
})();
