// SSE（/api/v1/events：ready→heartbeat→change）と鮮度・ロゴ・favicon・経過時間。
// 再取得の開始では鮮度を落とさない。切断・取得失敗・無応答のときだけ「未確認」にする。
import * as regions from "./regions.js";

const root = document.documentElement;
const body = document.body;
const STATIC = body.dataset.static || "/static";
const TIMEOUT = (Number(body.dataset.timeout) || 45) * 1000;
const RECONNECT = Number(body.dataset.reconnect) || 3000;
const SLOW = Number(body.dataset.slow) || 5000;
const reduce = matchMedia("(prefers-reduced-motion: reduce)");
const fresh = document.getElementById("freshness");
const brand = document.getElementById("brand-logo");
const favicon = document.getElementById("favicon");
const METRICS = 250;
const s = { es: null, beat: Date.now(), stale: false, backgrounded: false, slow: SLOW, slowTimer: null };

const clock = (date) => date.toLocaleTimeString("ja-JP", {
  timeZone: body.dataset.tz || "UTC", hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit",
});
export const hms = (seconds) => {
  const t = Math.max(0, Math.floor(seconds));
  return [Math.floor(t / 3600), Math.floor((t % 3600) / 60), t % 60].map((v) => String(v).padStart(2, "0")).join(":");
};

function showFresh(time) {
  const stale = String(s.stale);
  if (root.dataset.stale !== stale) root.dataset.stale = stale;
  if (fresh && time) { const text = `表示時点 ${time}`; if (fresh.textContent !== text) fresh.textContent = text; }
}

// ステータスドックの data-* からロゴと favicon を決める。
export function paintBrand() {
  const dock = document.querySelector(".dock-in");
  const count = dock ? Number(dock.dataset.rec) : null;
  const stopping = dock?.dataset.stopping === "1";
  const processing = dock?.dataset.proc === "1";
  const logo = (!s.stale && count) ? (reduce.matches ? "brand-recording" : "brand-recording-pulse") : "brand-default";
  let icon = "monitoring";
  if (s.stale || count === null || Number.isNaN(count)) icon = "error";
  else if (stopping) icon = "transition";
  else if (count) icon = "recording";
  else if (processing) icon = "processing";
  const same = (cur, path) => cur === new URL(path, location.href).href;
  const logoSrc = `${STATIC}/icons/${logo}.svg`;
  const iconSrc = `${STATIC}/icons/favicon-${icon}.svg`;
  if (brand && !same(brand.src, logoSrc)) brand.src = logoSrc;
  if (favicon && !same(favicon.href, iconSrc)) favicon.href = iconSrc;
}
reduce.addEventListener("change", paintBrand);

function markStale() {
  if (document.hidden) return;
  s.stale = true;
  showFresh();
  paintBrand();
}

export function tick() {
  if (s.stale || document.hidden) return;
  const now = Date.now();
  for (const el of document.querySelectorAll("[data-elapsed-from]")) {
    if (regions.state.pending.has(el.closest("[data-region]")?.dataset.region)) continue;
    const text = hms((now - Date.parse(el.dataset.elapsedFrom)) / 1000);
    if (el.textContent !== text) el.textContent = text;
  }
}

// ログとシステム状態は通知外の変化も定期追従する（data-periodic="slow"：実効 refresh_slow_ms）。
// システムのリソースは固定250ms（data-periodic="metrics"）。非表示中は取得しない。取得の重なりは regions が1件ずつに絞る。
function poll(kind) {
  if (document.hidden) return;
  const names = [...document.querySelectorAll(`[data-region][data-periodic="${kind}"]`)].map((el) => el.dataset.region);
  if (names.length) regions.refresh(...names);
}
function slowTimer(ms) {
  if (!(ms >= 100)) return;
  if (s.slowTimer && ms === s.slow) return;
  s.slow = ms;
  clearInterval(s.slowTimer);
  s.slowTimer = setInterval(() => poll("slow"), s.slow);
}
// 再接続後の最新状態同期で、起動中の実効間隔を受け取り直す（変わっていればタイマーを掛け直す）。
async function syncInterval() {
  if (!document.querySelector('[data-region][data-periodic="slow"]')) return;
  try {
    const r = await fetch("/api/v1/health", { cache: "no-store", signal: AbortSignal.timeout(TIMEOUT) });
    if (r.ok) slowTimer(Number((await r.json()).refresh_slow_ms));
  } catch { /* 取得できないときは今の間隔を保つ */ }
}

function connect() {
  if (!document.querySelector("[data-region]")) return;
  s.es?.close();
  regions.state.connected = false;
  const es = new EventSource("/api/v1/events");
  s.es = es;
  const beat = () => { s.beat = Date.now(); };
  es.addEventListener("ready", () => { regions.bump(); regions.state.connected = true; beat(); regions.markAll(); syncInterval(); });
  es.addEventListener("heartbeat", beat);
  es.addEventListener("change", (event) => {
    beat();
    let names = [];
    try { names = JSON.parse(event.data).regions || []; } catch { names = ["*"]; }
    regions.mark(names);
  });
  es.onerror = () => { regions.state.connected = false; regions.bump(); markStale(); };
}

// 録画中のサイズ・コメント件数（/partials/live-metrics の JSON）を、その録画を示す要素の文字だけ書き換える。
const LIVE_KEYS = [["size", "size"], ["comments", "comments"], ["received", "received"], ["duplicates", "duplicates"], ["saved", "saved"], ["last-received", "last_received"]];
function applyLiveMetrics(content) {
  for (const row of content?.sessions || []) {
    for (const [attr, key] of LIVE_KEYS) {
      const value = row[key];
      if (value === undefined || value === null || value === "") continue;
      for (const el of document.querySelectorAll(`[data-live-${attr}="${CSS.escape(row.id)}"]`)) if (el.textContent !== value) el.textContent = value;
    }
  }
}

export function start() {
  regions.onJson("live-metrics", applyLiveMetrics);
  regions.onSettled(() => {
    s.stale = false;
    showFresh(clock(new Date()));
    paintBrand();
    tick();
  }, markStale);
  regions.onPatched((name) => { if (name === "shell-dock") paintBrand(); tick(); });
  document.addEventListener("visibilitychange", () => {
    regions.bump();
    s.beat = Date.now();
    s.backgrounded = document.hidden;
    if (document.hidden) return;
    if (!s.es || s.es.readyState === EventSource.CLOSED) connect();
    else if (s.es.readyState === EventSource.OPEN) regions.state.connected = true;
    regions.markAll();
  });
  // 無応答の検出。非表示中に間引かれた時間は数えない。
  setInterval(() => {
    if (document.hidden || s.backgrounded) { s.beat = Date.now(); s.backgrounded = document.hidden; return; }
    if (Date.now() - s.beat > TIMEOUT) { markStale(); connect(); s.beat = Date.now(); }
  }, Math.max(1000, RECONNECT));
  // 録画中のサイズ・コメント数は軽い JSON を周期取得する（録画中の行があるときだけ）。
  setInterval(() => {
    if (!document.hidden && document.querySelector("[data-live-size]") && regions.regionEl("live-metrics")) regions.refresh("live-metrics");
  }, Math.max(1000, Math.min(SLOW, 5000)));
  if (document.querySelector('[data-region][data-periodic="slow"]')) slowTimer(SLOW);
  if (document.querySelector('[data-region][data-periodic="metrics"]')) setInterval(() => poll("metrics"), METRICS);
  setInterval(tick, 1000);
  paintBrand();
  tick();
  connect();
}
