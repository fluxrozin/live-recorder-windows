// 変更 API の呼び出し（同一オリジン・CSRF・JSON）とトースト・結果の文言。
const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
const TIMEOUT = (Number(document.body.dataset.timeout) || 45) * 1000;

export function request(method, url, data, timeout = TIMEOUT) {
  return fetch(url, {
    method, cache: "no-store", signal: AbortSignal.timeout(timeout),
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: data === undefined ? undefined : JSON.stringify(data),
  });
}

export async function api(method, url, data, timeout = TIMEOUT) {
  const response = await request(method, url, data, timeout);
  let json = null;
  try { json = await response.json(); } catch { /* JSON でない応答 */ }
  return { ok: response.ok, status: response.status, json };
}

export async function getJson(url) {
  const response = await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(TIMEOUT) });
  if (!response.ok) throw new Error(String(response.status));
  return response.json();
}

export const errorText = (result, fallback = "処理を完了できませんでした") => result?.json?.error?.message || fallback;
export const fieldErrors = (result) => result?.json?.error?.fields || {};
// 結果が分からない（タイムアウト・5xx）ときはサーバーの状態を読み直して確かめる。
export const unclear = (result) => !result || result.status >= 500;

// トーストは自動で消える。本体のクリックで消し、マウスを乗せている間は止める。
export function toast(message, error = false) {
  const box = document.getElementById("toasts");
  if (!box) return;
  const item = document.createElement("div");
  item.className = "toast" + (error ? " err" : "");
  item.setAttribute("role", error ? "alert" : "status");
  item.title = "クリックで閉じる";
  item.textContent = message;
  const hold = error ? 9000 : 4500;
  let timer;
  const start = () => { clearTimeout(timer); timer = setTimeout(() => item.remove(), hold); };
  item.addEventListener("click", () => { clearTimeout(timer); item.remove(); });
  item.addEventListener("mouseenter", () => clearTimeout(timer));
  item.addEventListener("mouseleave", start);
  box.append(item);
  start();
}

// 実行中の印：領域の部分更新を止め、二重押しを防ぐ。
export async function running(button, fn) {
  if (!button || button.hasAttribute("data-action-running")) return undefined;
  button.setAttribute("data-action-running", "");
  const was = button.disabled;
  button.disabled = true;
  try { return await fn(); } finally {
    button.removeAttribute("data-action-running");
    if (button.isConnected) button.disabled = was;
  }
}
