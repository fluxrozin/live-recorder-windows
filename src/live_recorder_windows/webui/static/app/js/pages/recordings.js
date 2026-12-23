// 録画一覧・検索：絞り込みの即時反映、選択と一括処理、部分更新で変わった件数（見出し）の反映。
import * as back from "../components/back.js";
import * as bulk from "../components/bulk.js";
import * as filters from "../components/filters.js";
import * as regions from "../core/regions.js";

function syncCounts() {
  const holder = document.querySelector("[data-list-counts]");
  if (!holder) return;
  const head = document.getElementById("rec-head");
  const total = head?.querySelector("[data-head-total]");
  if (total && holder.dataset.head) total.textContent = holder.dataset.head;
  let counts = {};
  try { counts = JSON.parse(holder.dataset.counts || "{}"); } catch { return; }
  for (const link of document.querySelectorAll("[data-count-key]")) {
    const n = counts[link.dataset.countKey];
    const em = link.querySelector("em");
    if (em && typeof n === "number") em.textContent = n.toLocaleString("ja-JP");
  }
}

export function start() {
  back.remember();
  // 絞り込みは URL を置き換えるので、離れるときの URL を戻り先として残す
  window.addEventListener("pagehide", back.remember);
  filters.start();
  bulk.start();
  regions.onPatched((name) => { if (name === "recordings") syncCounts(); });
}
