// 配信者（pWide）：一覧の切替・確認・追加・編集・削除・表示順、統合詳細パネル（開閉・URL・目次・固定位置）、
// 声のプロファイルの操作とサンプルの試聴。パネルは一覧が変わっても開いたまま。
import { api, errorText, getJson, running, toast, unclear } from "../core/actions.js";
import { confirmAction, openDialog } from "../core/interaction.js";
import * as regions from "../core/regions.js";
import * as reorder from "../components/reorder.js";
import { watchSearch } from "../components/filters.js";

const $ = (sel, scope = document) => scope.querySelector(sel);
const $$ = (sel, scope = document) => [...scope.querySelectorAll(sel)];
const TIMEOUT = (Number(document.body.dataset.timeout) || 45) * 1000;
const updating = new Set();
const wv = $("#wv");
const pane = $("#pane");
const panelRegion = $("#panel-region");
const listRegion = () => regions.regionEl("streamers");

regions.onBusy((el) => (el.dataset.region === "streamers" || el.dataset.region === "panel")
  && [...updating].some((id) => el.querySelector(`[data-sid="${CSS.escape(id)}"]`)));

const holders = (id) => $$(`[data-sid="${CSS.escape(String(id))}"]`);
const listQuery = () => (listRegion()?.dataset.src.split("?")[1] || "");
const withQuery = (path) => { const q = listQuery(); return q ? `${path}?${q}` : path; };

// ---------- 一覧の件数（見出しの切替リンク）を一覧の data-* に合わせる ----------
function syncCounts() {
  const box = $(".lst", listRegion());
  if (!box) return;
  try {
    const counts = JSON.parse(box.dataset.viewCounts || "{}");
    for (const el of $$("[data-view-count]")) {
      const count = counts[el.dataset.viewCount];
      if (count != null) el.textContent = count.toLocaleString();
    }
  } catch { /* 件数は次の更新で直る */ }
}

// ---------- 選択の印と「絞り込みで隠れている」案内 ----------
function markSelection() {
  const panel = $(".pn", panelRegion);
  const ids = new Set(panel ? $$(".acc2[data-sid]", panel).map((el) => el.dataset.sid) : []);
  const selected = panel?.dataset.selected;
  for (const row of $$(".lrows .li", listRegion())) {
    const on = row.dataset.profileId ? row.dataset.profileId === panel?.dataset.profile
      : selected ? row.dataset.sid === selected : ids.has(row.dataset.sid);
    row.classList.toggle("cur", on);
    if (on) row.setAttribute("aria-current", "true"); else row.removeAttribute("aria-current");
  }
  const notice = $("#sel-hidden");
  if (!notice) return;
  const visible = panel && $(".lrows .li.cur", listRegion());
  const filtered = Boolean(listQuery());
  notice.hidden = !panel || visible || !filtered;
  if (!notice.hidden) {
    $("#sel-hidden-name").textContent = panel.dataset.name;
    $("#sel-hidden-clear").href = panel.dataset.url + ($('[data-view="profiles"][aria-current]') ? "?view=profiles" : "");
  }
}

// ---------- パネルの固定位置：長いパネルはページと一緒に流し、下端が画面下に来たら止める ----------
function placePane() {
  if (!pane || pane.hidden) return;
  const h = pane.getBoundingClientRect().height;
  const top = Math.min(0, window.innerHeight - h - 16);
  pane.style.setProperty("--pane-top", `${Math.round(top)}px`);
}
new ResizeObserver(placePane).observe(pane || document.body);
window.addEventListener("resize", placePane);

// ---------- 目次：押した節へ移り、今見えている節に印を付ける ----------
// 目次の下端より上に見出しが来た最後の節を「今の節」にする（下端まで読んだら最後の節）。
let tocFrame = 0;
function paintToc() {
  tocFrame = 0;
  const nav = $(".secnav", panelRegion);
  if (!nav) return;
  const line = nav.getBoundingClientRect().bottom + 24;
  const links = $$("a[data-toc]", nav);
  let current = links[0];
  for (const a of links) {
    const sec = document.getElementById(`pn-${a.dataset.toc}`);
    if (sec && sec.getBoundingClientRect().top <= line) current = a;
  }
  if (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2) current = links.at(-1);
  links.forEach((a) => { if (a === current) a.setAttribute("aria-current", "true"); else a.removeAttribute("aria-current"); });
}
function watchToc() { paintToc(); }
window.addEventListener("scroll", () => { if (!tocFrame && !pane.hidden) tocFrame = requestAnimationFrame(paintToc); }, { passive: true });

// ---------- パネルの開閉と URL ----------
let ticket = 0;
let opener = null;
function showPanel(html, src) {
  stopSample();
  // 同一オリジンの部分テンプレート（Jinja の自動エスケープ済み・CSP でインラインスクリプト不可）を共通の描画に通す
  Object.assign(panelRegion.dataset, { region: "panel", src, on: "streamers sessions history speech" });
  pane.hidden = false;
  wv.classList.add("open");
  regions.render(panelRegion, html);
}

async function openPanel(path, from, push = true) {
  const src = `/partials/streamers/${path}/panel`;
  const mine = ++ticket;
  const response = await fetch(src, { cache: "no-store", signal: AbortSignal.timeout(TIMEOUT) }).catch(() => null);
  const html = response?.ok ? await response.text().catch(() => null) : null;
  if (mine !== ticket) return;
  if (html === null) { toast("詳細を読み込めませんでした", true); return; }
  opener = from || opener;
  showPanel(html, src);
  const url = withQuery(`/streamers/${path}`);
  if (push && location.pathname + location.search !== url) history.pushState({ panel: path }, "", url);
  const title = $("#panel-title", panelRegion);
  if (title && (matchMedia("(max-width: 1319px)").matches || !from)) title.focus({ preventScroll: true });
  if (matchMedia("(max-width: 1319px)").matches) window.scrollTo({ top: 0 });
}

function closePanel(push = true) {
  ticket += 1;
  if (pane.hidden) return;
  stopSample();
  const panel = $(".pn", panelRegion);
  const sid = panel?.dataset.selected || $(".acc2[data-sid]", panel || document)?.dataset.sid;
  const profileRow = $(".profile-row.cur", listRegion());
  pane.hidden = true;
  wv.classList.remove("open");
  panelRegion.replaceChildren();
  regions.unregister(panelRegion);
  document.title = "配信者 | LiveRecorder";
  if (push) history.pushState({}, "", withQuery("/streamers"));
  markSelection();
  const back = (opener?.isConnected && opener) || profileRow || (sid && $(`.lrows [data-open-panel="${CSS.escape(sid)}"]`, listRegion()));
  back?.focus({ preventScroll: false });
  opener = null;
}

function pathOf(url) {
  const m = new URL(url, location.href).pathname.match(/^\/streamers\/(profiles\/[^/]+|[^/]+)$/);
  return m ? m[1] : null;
}

window.addEventListener("popstate", () => {
  const path = pathOf(location.href);
  if (path) openPanel(path, null, false); else closePanel(false);
});

// ---------- 絞り込み：送り直してもパネル（今の URL のパス）は保つ ----------
function navigateFilter(params) {
  const base = location.pathname.startsWith("/streamers/") ? location.pathname : "/streamers";
  const q = new URLSearchParams();
  for (const [k, v] of params) if (v) q.set(k, v);
  const text = q.toString();
  location.assign(text ? `${base}?${text}` : base);
}

// ---------- 監視・自動録画の切替 ----------
async function toggle(input) {
  const id = input.dataset.id;
  const kind = input.dataset.toggle;
  const key = kind === "mon" ? "monitoring_enabled" : "recording_enabled";
  const holder = input.closest("[data-sid]");
  const wasOn = (kind === "mon" ? holder.dataset.mon : holder.dataset.rec) === "true";
  const wanted = input.checked;
  input.checked = wasOn;
  if (updating.has(id)) return;
  if (wasOn && !wanted && holder.dataset.auto === "true") {
    const ok = await confirmAction({
      title: "自動録画を終了しますか？",
      text: `${holder.dataset.name || "この配信者"}の進行中の自動録画を確定終了します。いま動いている手動録画は止めません。`,
      ok: "終了して変更する", danger: true,
    });
    if (!ok) return;
  }
  updating.add(id);
  regions.bump();
  const controls = holders(id).flatMap((h) => $$("input[data-toggle], [data-check]", h));
  const was = new Map(controls.map((c) => [c, c.disabled]));
  controls.forEach((c) => { c.disabled = true; });
  holders(id).forEach((h) => h.setAttribute("aria-busy", "true"));
  let current = null;
  try {
    const result = await api("PATCH", `/api/v1/streamers/${id}`, { [key]: wanted }).catch(() => null);
    if (result?.ok && result.json) {
      current = result.json;
      toast(`${holder.dataset.name}：${kind === "mon" ? "監視" : "自動録画"}を${current[key] ? "ON" : "OFF"}にしました`);
    } else if (unclear(result)) {
      const snap = await getJson("/api/v1/streamers").catch(() => null);
      current = snap?.items?.find((item) => String(item.id) === id) || null;
      toast(current ? "最新の配信者設定を照合しました" : "設定結果は未確認です。ページを開き直して確認してください", !current);
    } else toast(errorText(result), true);
  } finally {
    controls.forEach((c) => { c.disabled = was.get(c); });
    if (current) {
      for (const h of holders(id)) {
        h.dataset.mon = String(current.monitoring_enabled);
        h.dataset.rec = String(current.recording_enabled);
        const mon = $(`[data-toggle="mon"][data-id="${CSS.escape(id)}"]`, h);
        const rec = $(`[data-toggle="rec"][data-id="${CSS.escape(id)}"]`, h);
        if (mon) mon.checked = current.monitoring_enabled;
        if (rec) { rec.checked = current.recording_enabled; rec.disabled = !current.monitoring_enabled; }
        const check = $("[data-check]", h);
        if (check) check.disabled = !current.monitoring_enabled;
      }
    }
    holders(id).forEach((h) => h.removeAttribute("aria-busy"));
    updating.delete(id);
    regions.mark(["streamers", "dashboard"]);
  }
}

// ---------- 今すぐ確認 ----------
async function check(button) {
  const id = button.dataset.check;
  const rows = holders(id);
  rows.forEach((h) => h.setAttribute("data-checking", ""));
  await running(button, async () => {
    try {
      const result = await api("POST", `/api/v1/streamers/${id}/check`);
      if (result.ok) toast(`状態確認：${result.json.state}${result.json.reason ? `（${result.json.reason}）` : ""}`);
      else toast(errorText(result), true);
    } catch { toast("手動確認の結果を取得できませんでした", true); }
  });
  rows.forEach((h) => h.removeAttribute("data-checking"));
  regions.mark(["streamers"]);
}

// ---------- 追加・編集・削除 ----------
const SERVICE_BY_HOST = [[/^https:\/\/(?:www\.)?instagram\.com\//i, "instagram", "Instagram Live"], [/^https?:\/\/(?:www\.|m\.)?tiktok\.com(?:[/?#]|$)/i, "tiktok", "TikTok"], [/^https?:\/\/twitcasting\.tv(?:[/?#]|$)/i, "twitcasting", "ツイキャス"]];
function setupAdd() {
  const form = $("#add-form");
  if (!form) return;
  const mon = $("#sa-mon"), rec = $("#sa-rec");
  let previous = [mon.defaultChecked, rec.defaultChecked];
  function syncService() {
    const instagram = $("#sa-platform").value === "instagram";
    if (instagram === !$("#sa-instagram").hidden) return;
    $("#sa-instagram").hidden = !instagram;
    $("#sa-hint").hidden = instagram;
    mon.disabled = instagram && form.dataset.instagram !== "1";
    if (instagram) {
      previous = [mon.checked, rec.checked];
      mon.checked = rec.checked = false;
    } else {
      [mon.checked, rec.checked] = previous;
    }
    rec.disabled = !mon.checked;
  }
  $("#sa-id").addEventListener("input", (event) => {
    const note = $("#sa-detected");
    const hit = SERVICE_BY_HOST.find(([p]) => p.test(event.target.value.trim()));
    if (!hit) { note.textContent = ""; return; }
    if ($("#sa-platform").value !== hit[1]) { $("#sa-platform").value = hit[1]; syncService(); note.textContent = `URLからサービスを「${hit[2]}」に合わせました`; }
    $("#sa-err").textContent = "";
  });
  $("#sa-platform").addEventListener("change", () => { syncService(); $("#sa-detected").textContent = ""; });
  $("#sa-mon").addEventListener("change", (e) => { $("#sa-rec").disabled = !e.target.checked; });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const err = $("#sa-err");
    err.textContent = "";
    await running($("#sa-submit"), async () => {
      try {
        const result = await api("POST", "/api/v1/streamers", {
          platform: $("#sa-platform").value, identifier: $("#sa-id").value,
          display_name: $("#sa-name").value || null,
          monitoring_enabled: $("#sa-mon").checked, recording_enabled: $("#sa-mon").checked && $("#sa-rec").checked,
        });
        if (result.ok) {
          $("#add-dialog").close("");
          form.reset();
          previous = [mon.defaultChecked, rec.defaultChecked];
          syncService();
          $("#sa-rec").disabled = !$("#sa-mon").checked;
          $("#sa-detected").textContent = "";
          toast(result.json?.reactivated ? "配信者を再有効化しました。以前の録画履歴は保持されています" : "配信者を追加しました");
          regions.mark(["streamers"]);
        } else err.textContent = errorText(result);
      } catch { err.textContent = "追加できたか確認できませんでした。一覧を確認してください"; }
    });
  });
}

function openEdit(button) {
  const id = button.dataset.edit;
  const h = holders(id)[0];
  if (!h) return;
  const dialog = $("#edit-dialog");
  dialog.dataset.sid = id;
  $("#se-target").textContent = `${h.dataset.name}（IDは変更できません）`;
  $("#se-name").value = h.dataset.name;
  $("#se-mon").disabled = h.dataset.platform === "instagram" && $("#add-form").dataset.instagram !== "1";
  $("#se-mon").checked = h.dataset.mon === "true";
  $("#se-rec").checked = h.dataset.rec === "true";
  $("#se-rec").disabled = !$("#se-mon").checked;
  $("#se-err").textContent = "";
  openDialog(dialog, button);
}
function setupEdit() {
  const form = $("#edit-form");
  if (!form) return;
  $("#se-mon").addEventListener("change", (e) => { $("#se-rec").disabled = !e.target.checked; });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const dialog = $("#edit-dialog");
    const id = dialog.dataset.sid;
    const h = holders(id)[0];
    const monOff = h?.dataset.mon === "true" && !$("#se-mon").checked;
    const recOff = h?.dataset.rec === "true" && !$("#se-rec").disabled && !$("#se-rec").checked;
    if (h?.dataset.auto === "true" && (monOff || recOff)) {
      const ok = await confirmAction({ title: "自動録画を終了しますか？", text: `${$("#se-name").value.trim()}の進行中の自動録画を確定終了します。いま動いている手動録画は止めません。`, ok: "終了して変更する", danger: true });
      if (!ok) return;
    }
    await running($("#se-submit"), async () => {
      const payload = { display_name: $("#se-name").value, monitoring_enabled: $("#se-mon").checked };
      if (!$("#se-rec").disabled) payload.recording_enabled = $("#se-rec").checked;
      try {
        const result = await api("PATCH", `/api/v1/streamers/${id}`, payload);
        if (result.ok) { dialog.close(""); toast("アカウントを更新しました"); regions.mark(["streamers"]); }
        else $("#se-err").textContent = errorText(result);
      } catch { $("#se-err").textContent = "保存できたか確認できませんでした"; }
    });
  });
}

async function remove(button) {
  const id = button.dataset.delete;
  const name = holders(id)[0]?.dataset.name || "";
  const ok = await confirmAction({
    title: "アカウントを一覧から削除しますか？",
    text: `${name}を監視対象から除外します。進行中の自動録画がある場合は、その録画を確定終了します。いま動いている手動録画は止めません。過去の録画履歴とコメントは保持されます。`,
    ok: "削除する", danger: true,
  });
  if (!ok) return;
  try {
    const result = await api("DELETE", `/api/v1/streamers/${id}`);
    if (!result.ok) { toast(errorText(result), true); return; }
    const panel = $(".pn", panelRegion);
    if (panel?.dataset.kind === "account" && panel.dataset.selected === id) closePanel();
    toast("アカウントを削除しました（履歴は保持されます）");
    regions.mark(["streamers"]);
  } catch { toast("削除できたか確認できませんでした", true); }
}

async function orderMode(button) {
  if (reorder.r.status !== "idle") { toast("先に並べ替えを保存または取り消してください"); return; }
  if (button.getAttribute("aria-pressed") === "true") return;
  const box = $(".lst", listRegion());
  await running(button, async () => {
    try {
      const result = await api("PUT", "/api/v1/streamers/order-mode", {
        mode: button.dataset.orderMode, revision: Number(box?.dataset.orderRev || 0),
        config_revision: button.closest("[data-config-rev]")?.dataset.configRev,
      });
      if (result.ok) location.reload(); else toast(errorText(result), true);
    } catch { toast("表示順の結果が未確認です。ページを開き直して確認してください", true); }
  });
}

// ---------- 声のプロファイル ----------
let nameTarget = null;
function openName({ title, name, note, streamerId, profileId }, from) {
  nameTarget = { streamerId, profileId };
  $("#pn-title").textContent = title;
  $("#pn-target").textContent = note || "";
  $("#pn-name").value = name || "";
  $("#pn-err").textContent = "";
  openDialog($("#profile-dialog"), from);
}
async function voice(method, url, payload, timeout) {
  try {
    const result = await api(method, url, payload, timeout);
    if (result.ok) return result.json || {};
    toast(errorText(result), true);
  } catch { toast("結果を確認できませんでした。画面を更新して状態を確認してください", true); }
  return null;
}
const profileName = () => $(".pn", panelRegion)?.dataset.name || "";
// 配信者単位の字幕の一括再生成（利用者の明示操作）。対象と除外の理由を示してから開始する。通常録画と外部動画の両方が対象。
async function regenerate(button, profileId) {
  const body = { profile_id: profileId, condition: $("#pn-regen-cond", panelRegion).value, include_manual: $("#pn-regen-manual", panelRegion).checked };
  const plan = await running(button, () => voice("POST", "/api/v1/external-videos/regeneration/plan", body));
  if (!plan) return;
  if (!plan.targets.length) {
    const first = plan.excluded[0]?.reason;
    toast("作り直せる区間がありません" + (first ? `（除外の例：${first}）` : ""));
    return;
  }
  const reasons = new Map();
  for (const item of plan.excluded) reasons.set(item.reason, (reasons.get(item.reason) || 0) + 1);
  const facts = [["作り直す区間", `${plan.targets.length.toLocaleString()}区間（外部動画 ${plan.targets.filter((x) => x.origin === "external").length.toLocaleString()}）`]];
  if (plan.excluded.length) facts.push(["対象外", [...reasons].map(([reason, n]) => `${reason} ${n}区間`).join("、")]);
  const manual = body.include_manual;
  const ok = await confirmAction({
    title: `配信者「${plan.profile_name}」の字幕を作り直しますか？`,
    text: manual
      ? "手動で選んだ版も、自動の選択で置き換えます。置き換えた手動版は元に戻せません。"
      : "手動で選んだ版には触れません。作り直した字幕は、新しい世代として公開し直します。",
    facts, ok: "作り直す", danger: manual,
  });
  if (!ok) return;
  const started = await voice("POST", "/api/v1/external-videos/regeneration", { ...body, confirm_overwrite_manual: manual, expected_segments: plan.targets.map((x) => x.segment_id) });
  if (started) { toast(`${started.accepted.length.toLocaleString()}区間の作り直しを受け付けました${started.skipped.length ? `（${started.skipped.length}区間は受け付けられませんでした）` : ""}`); regions.mark(["streamers", "history"]); }
}
// 一括再生成の未開始分（待機中）だけを取り消す。処理中の区間と公開済みの字幕には触れない。
async function cancelRegeneration(button, profileId) {
  const ok = await confirmAction({
    title: `配信者「${profileName()}」の字幕作り直しを取り消しますか？`,
    text: "まだ始まっていない（待機中の）区間だけを取り消します。処理中の区間は続き、公開済みの字幕は変わりません。",
    ok: "取り消す", danger: true,
  });
  if (!ok) return;
  const result = await running(button, () => voice("POST", "/api/v1/external-videos/regeneration/cancel", { profile_id: profileId }));
  if (result) { toast(`${result.cancelled.toLocaleString()}区間を取り消しました${result.running ? `（処理中の${result.running.toLocaleString()}区間は続きます）` : ""}`); regions.mark(["streamers", "history"]); }
}async function profileAction(t) {
  const d = t.dataset;
  if (d.profileCreate) {
    openName({ title: "配信者を作成", name: d.accountName, note: `アカウント「${d.accountName}」を結び付けて作成します。`, streamerId: Number(d.profileCreate) }, t);
  } else if (d.profileRename) {
    openName({ title: "配信者名を変更", name: profileName(), profileId: d.profileRename }, t);
  } else if (d.profileDelete) {
    const ok = await confirmAction({
      title: `配信者「${profileName()}」を削除しますか？`,
      facts: [["消えるもの", `声のサンプル ${Number(d.samples || 0).toLocaleString()}件`], ["残るもの", `アカウント ${Number(d.accounts || 0).toLocaleString()}件と録画 ${Number(d.recordings || 0).toLocaleString()}件`]],
      text: "元に戻せません。アカウントの結び付けは解除します。バックアップには世代の入れ替わりまで残りますが、復元しても削除済みの内容は戻しません。",
      ok: "削除する", danger: true,
    });
    if (ok && await voice("DELETE", `/api/v1/voice-profiles/${d.profileDelete}`)) { toast("配信者を削除しました"); closePanel(); regions.mark(["streamers"]); }
  } else if (d.profileUnlink) {
    const ok = await confirmAction({ title: "結び付けを解除しますか？", text: `アカウント「${d.accountName}」を配信者から外します。保存したサンプルは配信者に残ります。`, ok: "解除する" });
    if (ok && await voice("DELETE", `/api/v1/streamers/${d.profileUnlink}/profile`)) { toast("結び付けを解除しました"); regions.mark(["streamers"]); }
  } else if (d.profileLink || d.profileAdd || d.profileLinkSelected) {
    const streamerId = d.profileAdd ? $("#pn-add-account", panelRegion)?.value : (d.profileLinkSelected || d.streamer);
    const profileId = d.profileLinkSelected ? $("#pn-link-profile", panelRegion)?.value : (d.profileLink || d.profileAdd);
    if (!streamerId || !profileId) { toast("結び付ける相手を選んでください", true); return; }
    if (await voice("PUT", `/api/v1/streamers/${streamerId}/profile`, { profile_id: profileId })) {
      toast("アカウントを結び付けました");
      // 未所属アカウントのパネルから結び付けたときは、配信者のパネルへ切り替える（URL は同じアカウントのまま）
      regions.mark(["streamers"]);
    }
  } else if (d.sampleDelete) {
    const ok = await confirmAction({ title: "サンプルを削除しますか？", text: "この声の特徴量を削除します。出典の録画は変わりません。", ok: "削除する", danger: true });
    if (!ok) return;
    stopSample();
    if (await voice("DELETE", `/api/v1/voice-profiles/${d.profile}/samples/${d.sampleDelete}`)) { toast("サンプルを削除しました"); regions.mark(["streamers"]); }
  } else if (d.profileRegenCancel) {
    await cancelRegeneration(t, d.profileRegenCancel);
  } else if (d.profileRegen) {
    await regenerate(t, d.profileRegen);
  } else if (d.profileReextract) {
    await running(t, async () => {
      const result = await voice("POST", `/api/v1/voice-profiles/${d.profileReextract}/reextract`, undefined, 600_000);
      if (result) { toast(`${result.updated} 件を取り直しました${result.unavailable ? `（${result.unavailable} 件は出典を使えません）` : ""}`); regions.mark(["streamers"]); }
    });
  }
}
function setupName() {
  $("#profile-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const { streamerId, profileId } = nameTarget || {};
    const name = $("#pn-name").value;
    await running($("#pn-submit"), async () => {
      try {
        const result = profileId
          ? await api("PATCH", `/api/v1/voice-profiles/${profileId}`, { name })
          : await api("POST", "/api/v1/voice-profiles", { name, streamer_id: streamerId });
        if (!result.ok) { $("#pn-err").textContent = errorText(result); return; }
        $("#profile-dialog").close("");
        toast(profileId ? "配信者名を変更しました" : "配信者を作成しました");
        regions.mark(["streamers"]);
      } catch { $("#pn-err").textContent = "結果を確認できませんでした。画面を更新して状態を確認してください"; }
    });
  });
}

// ---------- サンプルの試聴（プレイヤーは部分更新の外に1つ） ----------
const player = $("#sample-player");
let playing = null;
function paintSample() {
  $$("[data-sample-play]").forEach((b) => {
    const on = b.dataset.samplePlay === playing;
    b.setAttribute("aria-pressed", String(on));
    b.setAttribute("aria-label", on ? "試聴を止める" : "サンプルを試聴");
  });
}
function stopSample() { if (!player) return; player.pause(); player.removeAttribute("src"); playing = null; paintSample(); }
async function playSample(button) {
  const id = button.dataset.samplePlay;
  if (playing === id) { stopSample(); return; }
  stopSample();
  playing = id;
  player.src = `/api/v1/voice-samples/${encodeURIComponent(id)}/preview`;
  paintSample();
  try { await player.play(); } catch { stopSample(); toast("試聴できませんでした", true); }
}
player?.addEventListener("ended", stopSample);
player?.addEventListener("error", () => { if (playing) { stopSample(); toast("試聴できませんでした", true); } });

export function start() {
  reorder.start();
  setupAdd();
  setupEdit();
  setupName();
  regions.onPatched((name) => {
    if (name === "streamers") { syncCounts(); markSelection(); }
    if (name === "panel") {
      const panel = $(".pn", panelRegion);
      if (panel) document.title = `${panel.dataset.name} | 配信者 | LiveRecorder`;
      markSelection(); paintSample(); watchToc(); placePane();
    }
  });
  // サーバーが描いた初期パネル
  if (!pane.hidden) { markSelection(); watchToc(); placePane(); }
  else markSelection();

  document.addEventListener("change", (event) => {
    const t = event.target;
    if (t.matches("[data-toggle]")) { toggle(t); return; }
    if (t.id === "sf-platform") navigateFilter(new FormData($("#streamer-filter")));
  });
  watchSearch($("#streamer-filter"), () => {
    try { sessionStorage.setItem("lr:streamer-q-focus", "1"); } catch { /* 保存できなくても続ける */ }
    navigateFilter(new FormData($("#streamer-filter")));
  });
  $("#streamer-filter")?.addEventListener("submit", (event) => { event.preventDefault(); navigateFilter(new FormData(event.target)); });
  try {
    if (sessionStorage.getItem("lr:streamer-q-focus")) {
      sessionStorage.removeItem("lr:streamer-q-focus");
      const q = $("#sf-q");
      q?.focus();
      q?.setSelectionRange(q.value.length, q.value.length);
    }
  } catch { /* 復元できなくても表示は続ける */ }

  document.addEventListener("click", (event) => {
    const t = event.target;
    if (event.defaultPrevented) return;
    const view = t.closest(".views a[data-view]");
    if (view && pathOf(location.href) && view.dataset.view !== "profiles" && !$('[data-view="profiles"][aria-current]')) {
      event.preventDefault();
      navigateFilter(new URL(view.href).searchParams);
      return;
    }
    const close = t.closest("[data-panel-close]");
    if (close) { event.preventDefault(); closePanel(); return; }
    const toc = t.closest("a[data-toc]");
    if (toc) {
      event.preventDefault();
      const sec = document.getElementById(`pn-${toc.dataset.toc}`);
      sec?.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
      sec?.querySelector("h3")?.setAttribute("tabindex", "-1");
      sec?.querySelector("h3")?.focus({ preventScroll: true });
      return;
    }
    const button = t.closest("button");
    if (button?.dataset.check) { check(button); return; }
    if (button?.dataset.edit) { openEdit(button); return; }
    if (button?.dataset.delete) { remove(button); return; }
    if (button?.dataset.orderMode) { orderMode(button); return; }
    if (button?.dataset.samplePlay) { playSample(button); return; }
    if (button && Object.keys(button.dataset).some((k) => k.startsWith("profile") || k === "sampleDelete")) { profileAction(button); return; }
    // 一覧の名前・配信者チップ・行の余白でパネルを開く（並べ替え中・修飾キー付きは除く）
    if (reorder.r.status !== "idle" || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const link = t.closest("a[data-open-panel]");
    const row = t.closest(".lrows > .li[data-sid]");
    if (!link && (!row || t.closest("button, input, label, summary, details, a, select"))) return;
    if (!link && getSelection()?.toString()) return;
    event.preventDefault();
    const path = link ? pathOf(link.href) : row.dataset.sid;
    if (path) openPanel(path, link || $("a[data-open-panel]", row));
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented || $("dialog[open]") || $("details.menu[open]")) return;
    if (reorder.r.status !== "idle") return;
    // 読込中の Esc は開く操作の取消：応答が届いても開かない（closePanel と同じく ticket を進める）
    if (pane.hidden) { ticket += 1; return; }
    closePanel();
  });
  window.addEventListener("pagehide", stopSample);
}
