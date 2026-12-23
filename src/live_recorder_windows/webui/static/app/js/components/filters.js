// 一覧の絞り込み（録画一覧・検索・ログ）：変えた時点で GET で開き直す。検索語は入力の区切り（500ms）で送り、
// 開き直したあとも検索欄にフォーカスを戻す。表示件数の変更は共通の値として保存してから1ページ目を開く。
import { api, errorText, toast } from "../core/actions.js";

const FOCUS = "lr:filter-focus";
const KEEP = "lr:filter-keep";

// 続けて選べるよう、details[data-keep-open] の中を変えたときは、開き直したあとも開いて同じ欄へ戻す。
function keepOpen() {
  let kept = null;
  try { kept = JSON.parse(sessionStorage.getItem(KEEP) || "null"); sessionStorage.removeItem(KEEP); } catch { /* 読めなくても続ける */ }
  for (const pop of document.querySelectorAll("form[data-live-filter] details[data-keep-open]")) {
    if (kept?.id === pop.dataset.viewId) {
      pop.open = true;
      pop.querySelector(`[name="${CSS.escape(kept.name)}"]`)?.focus();
    }
    document.addEventListener("pointerdown", (event) => { if (!pop.contains(event.target)) pop.open = false; });
    pop.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || event.defaultPrevented || !pop.open) return;
      event.preventDefault();
      pop.open = false;
      pop.querySelector("summary").focus();
    });
  }
}

function go(form, changed) {
  const q = new URLSearchParams();
  for (const [k, v] of new FormData(form)) if (typeof v === "string" && v.trim()) q.set(k, v.trim());
  const url = `${form.getAttribute("action") || location.pathname}${q.size ? `?${q}` : ""}`;
  if (url === location.pathname + location.search) return;
  const pop = changed?.closest("details[data-keep-open]");
  if (pop) try { sessionStorage.setItem(KEEP, JSON.stringify({ id: pop.dataset.viewId, name: changed.name })); } catch { /* 保存できなくても続ける */ }
  location.assign(url);
}

export function watchSearch(scope, submit) {
  let timer;
  function schedule(event) {
    if (!event.target.matches('input[type="search"]')) return;
    clearTimeout(timer);
    if (event.type === "compositionstart" || event.isComposing) return;
    timer = setTimeout(() => submit(event.target), 500);
  }
  for (const type of ["compositionstart", "compositionend", "input"]) scope.addEventListener(type, schedule);
}

export function start() {
  for (const form of document.querySelectorAll("form[data-live-filter]")) {
    form.addEventListener("submit", (event) => { event.preventDefault(); go(form); });
    form.addEventListener("change", (event) => {
      if (event.target.matches('input[type="search"]')) return;
      go(form, event.target);
    });
    watchSearch(form, (el) => {
      try { sessionStorage.setItem(FOCUS, el.name); } catch { /* 保存できなくても続ける */ }
      go(form);
    });
  }
  keepOpen();
  let name = "";
  try { name = sessionStorage.getItem(FOCUS) || ""; sessionStorage.removeItem(FOCUS); } catch { /* 読めなくても続ける */ }
  if (name) {
    const el = document.querySelector(`form[data-live-filter] [name="${CSS.escape(name)}"]`);
    el?.focus();
    el?.setSelectionRange?.(el.value.length, el.value.length);
  }
  document.addEventListener("change", async (event) => {
    const select = event.target.closest("[data-page-size]");
    if (!select) return;
    const size = Number(select.value);
    const result = await api("PUT", "/api/v1/ui/page-size", { page_size: size });
    if (!result.ok) { toast(errorText(result, "表示件数を保存できませんでした"), true); return; }
    const params = new URLSearchParams(location.search);
    for (const key of [...params.keys()]) if (key === "page" || key.endsWith("_page") || key === "page_size") params.delete(key);
    location.assign(`${location.pathname}${params.size ? `?${params}` : ""}${location.hash}`);
  });
}
