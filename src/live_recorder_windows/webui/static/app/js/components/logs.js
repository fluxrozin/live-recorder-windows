// ログ（システムのログ・録画のログ）：行を押すと右の詳細へ写す。部分更新のあとも同じ行（data-key）を選び直す。
import { toast } from "../core/actions.js";
import * as regions from "../core/regions.js";

const pane = () => document.getElementById("log-detail");
let selected = "";

function show(key, focus = false) {
  const box = pane();
  const region = regions.regionEl("logs");
  if (!box || !region) return;
  const li = key ? region.querySelector(`li[data-key="${CSS.escape(key)}"]`) : null;
  for (const b of region.querySelectorAll("[data-log-pick]")) b.setAttribute("aria-pressed", String(li !== null && b.dataset.logPick === key));
  // 表示中の原文は、一覧が流れても次の行を選ぶまで残す。
  if (!li) return;
  if (key === selected && !focus && (box.contains(document.activeElement) || getSelection()?.containsNode(box, true))) return;
  selected = key;
  const detail = li.querySelector(".ldet");
  if (box.childNodes.length !== detail.childNodes.length ||
      [...detail.childNodes].some((node, i) => !node.isEqualNode(box.childNodes[i]))) {
    box.replaceChildren(...detail.cloneNode(true).childNodes);
  }
  if (focus && matchMedia("(max-width: 1180px)").matches) box.scrollIntoView({ block: "nearest" });
}

export function start() {
  if (!pane()) return;
  document.addEventListener("click", async (event) => {
    const pick = event.target.closest("[data-log-pick]");
    if (pick) { show(pick.dataset.logPick, true); return; }
    const copy = event.target.closest("#log-detail [data-log-copy]");
    if (copy) {
      const raw = pane().querySelector("[data-log-raw]")?.textContent || "";
      try { await navigator.clipboard.writeText(raw); toast("原文をコピーしました"); } catch { toast("コピーできませんでした。原文を選択してコピーしてください", true); }
    }
  });
  regions.onPatched((name) => { if (name === "logs") show(selected); });
  // 一覧の先頭を最初から選んでおく（右の詳細を空にしない）
  const first = regions.regionEl("logs")?.querySelector("[data-log-pick]");
  if (first) show(first.dataset.logPick);
}
