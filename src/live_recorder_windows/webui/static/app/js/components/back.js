// 録画一覧へ戻る先：このタブで最後に開いた録画一覧（絞り込み・ページ付き）。開いていなければ /recordings。
// 見出しのパンくず（[data-recordings-back]）とアーカイブ削除後の移動に使う。
import * as regions from "../core/regions.js";

const KEY = "lr:recordings-list";

export function remember() {
  if (location.pathname !== "/recordings") return;
  try { sessionStorage.setItem(KEY, location.pathname + location.search); } catch { /* 保存できなくても続ける */ }
}

export function listUrl(sid = "") {
  let url = null;
  try { url = sessionStorage.getItem(KEY); } catch { url = null; }
  return (url || "/recordings") + (url && sid ? `#recording-${sid}` : "");
}

function wire() {
  for (const a of document.querySelectorAll("a[data-recordings-back]")) {
    const href = listUrl(a.dataset.recordingsBack);
    if (a.getAttribute("href") !== href) a.setAttribute("href", href);
  }
}

export function start() {
  wire();
  regions.onPatched(wire);
}
