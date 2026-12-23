// 外部動画の取り込み：フォルダを走査し、動画ごとの確認事項を見せ、確認済みの動画だけを取り込む。
// 画面の値は信用されない（サーバーが動画ごとに確認し直す）。表示は textContent で組み立てる。
import { api, errorText, running, toast } from "../core/actions.js";

const $ = (selector, root = document) => root.querySelector(selector);

const profiles = JSON.parse($("[data-import]")?.dataset.profiles || "[]");
const state = { items: [], mode: "reference", folder: "", timer: 0, turn: 0, running: false };

const GIB = 1024 ** 3;
const size = (bytes) => bytes >= GIB ? `${(bytes / GIB).toFixed(1)} GiB` : `${Math.max(1, Math.round(bytes / 1024 ** 2)).toLocaleString("ja-JP")} MiB`;

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.filter((child) => child != null));
  return node;
}

function profileSelect() {
  const select = el("select", { class: "sel", "aria-label": "配信者" }, el("option", { value: "", text: "配信者を指定しない" }));
  for (const p of profiles) select.append(el("option", { value: p.id, text: p.name }));
  return select;
}

function renderRow(item, index) {
  const blocked = item.blockers.length > 0;
  const check = el("input", { type: "checkbox", checked: !blocked && !item.duplicates.length && !item.collision, disabled: blocked, "aria-label": `${item.name} を取り込む` });
  const candidate = (item.air_date || "").replace("T", " ");
  const date = el("input", { class: "inp date", type: "text", value: item.air_date_has_time ? candidate : candidate.slice(0, 10), placeholder: "日付不明（例 2026-12-20）", "aria-label": "配信日（空欄で日付不明）", disabled: blocked });
  const profile = profileSelect();
  profile.disabled = blocked;
  const platform = $("#import-platform").content.querySelector("select").cloneNode(true);
  platform.value = item.comment_source?.platform || "";
  platform.disabled = blocked;
  const meta = el("div", { class: "imp-meta" },
    el("label", {}, "配信日", date), el("label", {}, "配信者", profile),
    el("label", {}, "配信サービス", platform),
    el("span", { class: "num", text: size(item.size) }));
  const notes = el("ul", { class: "imp-notes" });
  if (item.air_date_estimated) {
    notes.append(el("li", { text: `更新日時から録画時間を引いた推定値は ${candidate} です。` }));
  }
  let basis = null;
  let offset = null;
  let importComments = null;
  if (item.comment_source) {
    const source = item.comment_source;
    importComments = el("input", { type: "checkbox", checked: true, "aria-label": "コメントを取り込む" });
    basis = el("select", { class: "sel", "aria-label": "コメントの時刻基準" },
      el("option", { value: "video", text: "動画の先頭からの時刻" }), el("option", { value: "unsynced", text: "時刻の基準が不明（同期未確定）" }));
    offset = el("input", { class: "inp offset", type: "number", step: "100", value: "0", "aria-label": "コメントの補正（ミリ秒）" });
    meta.append(
      el("label", {}, importComments, `${source.name} のコメント ${source.count.toLocaleString("ja-JP")} 件`),
      el("label", {}, "時刻基準", basis), el("label", {}, "補正(ms)", offset));
    if (source.note) notes.append(el("li", { text: source.note }));
    if (source.skipped) notes.append(el("li", { class: "warn", text: `読めなかったコメントが ${source.skipped} 件あります` }));
  }
  let accept = null;
  if (item.collision) {
    accept = el("input", { type: "checkbox", "aria-label": "出力衝突を承諾" });
    notes.append(el("li", { class: "warn" }, accept, " 動画と同じ名前のASSが既にあります。承諾すると取り込みますが、字幕は公開されません（既存のファイルは変更しません）"));
  }
  for (const text of item.warnings.filter((w) => !w.startsWith("動画と同じ名前のASS"))) notes.append(el("li", { class: "warn", text }));
  if (item.existing_subtitles.length) notes.append(el("li", { text: `同じ場所の既存の字幕（読み取りのみ・変更しません）：${item.existing_subtitles.join("、")}` }));
  if (item.duplicates.length) notes.append(el("li", { class: "warn", text: "同じ名前・大きさの外部動画が既に取り込まれています（重複の可能性）。必要なら選択してください" }));
  for (const text of item.blockers) notes.append(el("li", { class: "err", text }));
  const row = el("li", {}, el("div", { class: "imp-row" }, check, el("div", { class: "imp-name", text: item.name }), meta, notes));
  row.dataset.index = String(index);
  row._read = () => ({
    selected: check.checked && !blocked,
    entry: {
      path: item.path, profile_id: profile.value || null, platform: platform.value || null, air_date: date.value.trim(),
      // ファイル名の日付は既定の候補。空欄にしたら「日付不明」を明示する。
      air_date_unknown: !date.value.trim(),
      air_date_estimated: item.air_date_estimated && date.value.trim() === candidate,
      comment_basis: basis ? basis.value : "video", sync_offset_ms: offset ? Number(offset.value || 0) : 0,
      import_comments: importComments ? importComments.checked : false, accept_collision: accept ? accept.checked : false,
    },
  });
  row._profile = profile;
  row._platform = platform;
  row._check = check;
  return row;
}

function summarize() {
  const rows = [...document.querySelectorAll("#imp-rows > li")];
  const picked = rows.filter((row) => row._read().selected);
  const bytes = picked.reduce((sum, row) => sum + (state.items[Number(row.dataset.index)]?.size || 0), 0);
  let text = `${picked.length.toLocaleString("ja-JP")} 件を選択`;
  if (state.mode === "managed") {
    text += `・複製に ${size(bytes)} が必要`;
    const free = Number($("[data-import]").dataset.free || NaN);
    const reserve = Number($("[data-import]").dataset.reserve || 0);
    if (Number.isFinite(free)) text += `（録画先の空き ${size(free)}${free < bytes + reserve ? "・不足しています" : ""}）`;
  }
  $("#imp-summary").textContent = text;
  $("#imp-start").disabled = state.running || picked.length === 0;
}

async function scan(button) {
  const folder = $("#imp-folder").value.trim();
  if (!folder) { $("#imp-scan-note").textContent = "フォルダを指定してください"; return; }
  const mode = document.querySelector('input[name="imp-mode"]:checked').value;
  const estimate = $("#imp-estimate").checked;
  clearFinished();
  $("#imp-list-step").hidden = true;
  $("#imp-scan-note").textContent = estimate ? "動画を探して録画時間を確認しています…" : "動画を探しています…";
  const result = await running(button, () => api("POST", "/api/v1/external-videos/scan", {
    folder, recursive: $("#imp-recursive").checked, storage_mode: mode, estimate_air_date: estimate,
  }, 300000));
  if (!result?.ok) { $("#imp-scan-note").textContent = errorText(result, "動画を探せませんでした"); return; }
  state.mode = mode;
  state.items = result.json.items;
  const rows = $("#imp-rows");
  rows.replaceChildren(...state.items.map((item, index) => renderRow(item, index)));
  $("#imp-truncated").hidden = !result.json.truncated;
  $("#imp-list-step").hidden = false;
  $("#imp-scan-note").textContent = state.items.length ? `${state.items.length.toLocaleString("ja-JP")} 本の動画が見つかりました` : "取り込める動画が見つかりませんでした";
  summarize();
}

// 終了した取り込みの結果は一度だけ見せる。見せた取り込みのIDを残し、次に開いたときは出さない。
const SEEN = "lr:import-seen";
function seen(id) { try { return localStorage.getItem(SEEN) === id; } catch { return false; } }
function markSeen(id) {
  if (document.hidden) { document.addEventListener("visibilitychange", () => markSeen(id), { once: true }); return; }
  try { localStorage.setItem(SEEN, id); } catch { /* 保存できなくても続ける */ }
}

function paintStatus(job) {
  if (!job || job.state === "idle") {
    // 表示中の取り込みがサーバーから消えた（アプリの再起動など）。「取り込み中」のまま残さない。
    if (state.running) $("#imp-progress").textContent = "取り込みの状態を確認できなくなりました。取り込めた動画は録画の一覧で確認してください";
    state.running = false;
    $("#imp-cancel").hidden = true;
    return;
  }
  const done = job.done || 0;
  const label = { running: "取り込み中", completed: "完了", cancelled: "中止しました", failed: "失敗" }[job.state] || job.state;
  $("#imp-progress").textContent = `${label}：${done.toLocaleString("ja-JP")} / ${(job.total || 0).toLocaleString("ja-JP")} 件`;
  $("#imp-results").replaceChildren(...(job.results || []).map((r) => el("li", {},
    el("span", { class: r.state === "done" ? "imp-result-ok" : "imp-result-ng", text: r.state === "done" ? "取り込みました" : r.state === "skipped" ? "見送りました" : "取り込めませんでした" }),
    ` ${(r.path || "").split(/[\\/]/).pop()}`, r.reason ? el("div", { class: "note", text: r.reason }) : null)));
  state.running = job.state === "running";
  $("#imp-cancel").hidden = !state.running;
  $("#imp-progress-step").hidden = false;
  if (!state.running) markSeen(job.id);
}

function clearFinished() {
  if (state.running) return;
  $("#imp-progress-step").hidden = true;
  $("#imp-progress").textContent = "";
  $("#imp-results").replaceChildren();
}

function schedulePoll(delay) {
  clearTimeout(state.timer);
  state.timer = setTimeout(poll, delay);
}

async function poll(initial = false) {
  clearTimeout(state.timer);
  const turn = ++state.turn;
  const result = await api("GET", "/api/v1/external-videos/import").catch(() => null);
  if (turn !== state.turn) return;  // 待つ間に取り込みの開始や次の確認が始まった
  if (!result?.ok) { state.timer = setTimeout(() => poll(initial), 3000); return; }
  const job = result.json;
  if (initial && job?.state !== "running" && seen(job?.id)) return;
  paintStatus(job);
  summarize();
  if (state.running) schedulePoll(1000);
}

async function startImport(button) {
  const picked = [...document.querySelectorAll("#imp-rows > li")].map((row) => row._read()).filter((r) => r.selected);
  if (!picked.length) return;
  const result = await running(button, () => api("POST", "/api/v1/external-videos/import", { storage_mode: state.mode, items: picked.map((r) => r.entry) }));
  if (!result?.ok) { toast(errorText(result, "取り込みを開始できませんでした"), true); return; }
  state.turn += 1;
  paintStatus(result.json);
  summarize();
  schedulePoll(800);
}

export function start() {
  if (!$("[data-import]")) return;
  $("#imp-browse").addEventListener("click", async (event) => {
    const r = await running(event.currentTarget, () => api("POST", "/api/v1/external-videos/browse", { initial: $("#imp-folder").value }, 600000));
    if (r?.ok && r.json?.path) $("#imp-folder").value = r.json.path;
    else if (r && !r.ok) toast(errorText(r, "フォルダを選択できませんでした"), true);
  });
  $("#imp-scan").addEventListener("click", (event) => scan(event.currentTarget));
  $("#imp-start").addEventListener("click", (event) => startImport(event.currentTarget));
  $("#imp-cancel").addEventListener("click", async () => { await api("POST", "/api/v1/external-videos/import/cancel"); poll(); });
  $("#imp-all").addEventListener("change", (event) => {
    for (const row of document.querySelectorAll("#imp-rows > li")) if (!row._check.disabled) row._check.checked = event.target.checked;
    summarize();
  });
  // 「変更しない」の項目は、行ごとの指定やTXTから分かったサービスを残す。
  const bulk = [[$("#imp-bulk-profile"), "_profile"], [$("#imp-bulk-platform"), "_platform"]];
  const syncBulk = () => { $("#imp-bulk-apply").disabled = bulk.every(([select]) => select.value === "keep"); };
  for (const [select] of bulk) select.addEventListener("change", syncBulk);
  syncBulk();
  $("#imp-bulk-apply").addEventListener("click", () => {
    const rows = [...document.querySelectorAll("#imp-rows > li")].filter((row) => row._check.checked);
    for (const [select, field] of bulk) if (select.value !== "keep") for (const row of rows) row[field].value = select.value;
  });
  $("#imp-rows").addEventListener("change", summarize);
  poll(true);
}
