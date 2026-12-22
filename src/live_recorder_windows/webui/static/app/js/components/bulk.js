// 録画一覧の選択と一括処理。1件用の API を画面から1件ずつ直列に呼ぶ（可否・所有世代・照合値の判定はサーバー）。
// 選択はセッションIDの集合で持ち、一覧の部分更新のたびに戻す。見えなくなった行は集合から外す。
import { api, errorText, unclear } from "../core/actions.js";
import { openDialog } from "../core/interaction.js";
import * as regions from "../core/regions.js";

const $ = (sel) => document.querySelector(sel);
const KIND_LABEL = { recording: "通常の録画", managed: "管理コピー", reference: "原本を参照" };
const KEEP = "keep";
const selected = new Set();
let job = null; // 実行中の一括処理（二重実行を防ぐ）

const boxes = () => [...document.querySelectorAll("[data-pick]")];
const usable = () => boxes().filter((box) => !box.disabled);
const isExternal = (item) => item.kind !== "recording";

function sync() {
  const rows = usable();
  const visible = new Set(rows.map((box) => box.dataset.pick));
  for (const id of selected) if (!visible.has(id)) selected.delete(id);
  for (const box of boxes()) box.checked = selected.has(box.dataset.pick);
  $("#bulk").hidden = !rows.length;
  const all = $("#bulk-all");
  all.checked = rows.length > 0 && selected.size === rows.length;
  all.indeterminate = selected.size > 0 && selected.size < rows.length;
  $("#bulk-actions").hidden = !selected.size;
  $("#bulk-count").textContent = selected.size ? `${selected.size}件を選択中` : "";
  const external = rows.some((box) => selected.has(box.dataset.pick) && box.dataset.kind !== "recording");
  $("#bulk-profile").disabled = !external;
  $("#bulk-note").textContent = external ? "" : "配信者・サービスを指定できるのは外部動画だけです（通常の録画は実際の配信元で決まります）";
}

// 対象と照合値は確認ダイアログを開いた時点で固定する。以後の部分更新では変えない。
const snapshot = () => usable().filter((box) => selected.has(box.dataset.pick)).map(({ dataset: d }) => ({
  id: d.pick, kind: d.kind, title: d.title, who: d.who, profile: d.profileId || null, platform: d.platform || null,
}));

function listItem(text) {
  const li = document.createElement("li");
  li.textContent = text;
  return li;
}

// ---------- 1件ずつの処理 ----------
async function current(id) {
  const result = await api("GET", `/api/v1/sessions/${id}`).catch(() => null);
  if (result?.status === 404) return { missing: true };
  return result?.ok ? result.json : null;
}

const deletion = (keepSubtitles) => ({
  title: "録画を削除しています", done: "削除・登録解除",
  send: (item) => api("DELETE", `/api/v1/sessions/${item.id}${item.kind === "reference" && keepSubtitles ? "?keep_subtitles=1" : ""}`),
  accepted: (result) => result.json?.deleted === true,
  // 通常録画の削除は記録が残る。外部動画は記録を残さないため、見つからなければ削除済みと判断する。
  applied: (item, state) => state.deleted === true || (isExternal(item) && state.missing === true),
});

const assignment = (profile, platform) => ({
  title: "配信者・配信サービスを変更しています", done: "変更",
  send: (item) => api("POST", `/api/v1/external-videos/${item.id}/profile`, {
    expected_profile_id: item.profile, profile_id: profile === KEEP ? item.profile : profile || null,
    ...(platform === KEEP ? {} : { expected_platform: item.platform, platform: platform || null }),
  }),
  accepted: () => true,
  applied: (item, state) => !state.missing
    && (state.speaker_profile_id || null) === (profile === KEEP ? item.profile : profile || null)
    && (platform === KEEP || (state.external_metadata?.platform || null) === (platform || null)),
});

async function run(items, action) {
  if (job || !items.length) return;
  job = { stop: false };
  const dialog = $("#bulk-run-dialog"), bar = $("#br-bar"), now = $("#br-now"), fails = $("#br-fails"), stop = $("#br-stop"), close = $("#br-close");
  const counts = { ok: 0, failed: 0, unknown: 0 };
  let index = 0;
  $("#br-title").textContent = action.title;
  bar.max = items.length;
  bar.value = 0;
  bar.hidden = stop.hidden = false;
  close.hidden = fails.hidden = true;
  fails.replaceChildren();
  stop.disabled = false;
  stop.textContent = "残りを中止";
  openDialog(dialog, $("#bulk-all"));
  stop.focus();
  const fail = (item, reason) => fails.append(listItem(`${item.title}（${item.who}）：${reason}`));
  try {
    while (index < items.length && !job.stop) {
      const item = items[index];
      index += 1;
      now.textContent = `${index} / ${items.length}件　${item.title}`;
      const result = await action.send(item).catch(() => null);
      if (result?.ok && action.accepted(result)) { counts.ok += 1; selected.delete(item.id); }
      else if (!unclear(result) && !result.ok) { counts.failed += 1; fail(item, errorText(result)); }
      else {
        // 結果が分からない：残りを止め、現在の状態で確かめられたときだけ完了に数える。
        job.stop = true;
        now.textContent = `${index} / ${items.length}件　結果を確認しています`;
        const state = await current(item.id);
        if (state && action.applied(item, state)) { counts.ok += 1; selected.delete(item.id); }
        else { counts.unknown += 1; fail(item, "結果を確認できませんでした。一覧の表示を確かめてから、必要ならもう一度実行してください"); }
      }
      bar.value = index;
    }
  } finally {
    job = null;
    const rest = items.length - index;
    $("#br-title").textContent = counts.failed || counts.unknown || rest ? "一部の処理が完了していません" : "処理が完了しました";
    now.textContent = [
      `${action.done} ${counts.ok}件`, `失敗 ${counts.failed}件`, ...(counts.unknown ? [`結果未確認 ${counts.unknown}件`] : []), `未実行 ${rest}件`,
    ].join("・") + (counts.failed || counts.unknown || rest ? "。完了していない録画は選択したままです。" : "");
    fails.hidden = !fails.childElementCount;
    bar.hidden = stop.hidden = true;
    close.hidden = false;
    close.focus();
    sync();
    regions.mark(["history"]);
  }
}

// ---------- 確認ダイアログ ----------
function profileDialog() {
  const dialog = $("#bulk-profile-dialog"), form = $("#bulk-profile-form");
  const profile = form.elements.namedItem("profile_id"), platform = form.elements.namedItem("platform");
  const submit = form.querySelector("button[type=submit]");
  let items = [];
  const check = () => { submit.disabled = !items.length || (profile.value === KEEP && platform.value === KEEP); };
  $("#bulk-profile").addEventListener("click", (event) => {
    const all = snapshot();
    items = all.filter(isExternal);
    const skipped = all.length - items.length;
    $("#bp-target").textContent = `外部動画 ${items.length}件に適用します。${skipped ? `選択中の通常の録画 ${skipped}件は対象外です（実際の配信元で決まるため変更しません）。` : ""}`;
    profile.value = platform.value = KEEP;
    check();
    openDialog(dialog, event.currentTarget);
  });
  form.addEventListener("change", check);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (submit.disabled || job) return;
    // 対象外の通常録画は、終わったあとに「完了していない録画」と混ざらないよう選択から外す
    const targets = new Set(items.map((item) => item.id));
    for (const id of selected) if (!targets.has(id)) selected.delete(id);
    dialog.close("");
    run(items, assignment(profile.value, platform.value));
  });
}

function deleteDialog() {
  const dialog = $("#bulk-delete-dialog"), form = $("#bulk-delete-form"), keep = $("#bd-keep-subs");
  let items = [];
  const subtitles = () => { $("#bd-subs").textContent = keep.checked ? "本アプリが作った字幕は残します" : "本アプリが作った字幕は削除します"; };
  keep.addEventListener("change", subtitles);
  $("#bulk-delete").addEventListener("click", (event) => {
    items = snapshot();
    const counts = { recording: 0, managed: 0, reference: 0 };
    for (const item of items) counts[item.kind] += 1;
    $("#bd-title").textContent = `選択した ${items.length}件を削除しますか？`;
    $("#bd-names").replaceChildren(...items.map((item) => listItem(`${item.title}（${item.who}・${KIND_LABEL[item.kind]}）`)));
    for (const el of dialog.querySelectorAll("[data-for]")) {
      const kinds = el.dataset.for.split(" ");
      el.hidden = !kinds.some((kind) => counts[kind]);
      const n = el.querySelector("[data-n]");
      if (n) n.textContent = counts[kinds[0]];
    }
    keep.checked = false;
    subtitles();
    openDialog(dialog, event.currentTarget);
    $("#bd-names").scrollTop = 0;
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!items.length || job) return;
    dialog.close("");
    run(items, deletion(keep.checked));
  });
}

export function start() {
  if (!$("#bulk")) return;
  document.addEventListener("change", (event) => {
    const box = event.target;
    if (box.id === "bulk-all") {
      selected.clear();
      if (box.checked) for (const row of usable()) selected.add(row.dataset.pick);
    } else if (box.dataset?.pick) {
      if (box.checked) selected.add(box.dataset.pick); else selected.delete(box.dataset.pick);
    } else return;
    sync();
  });
  $("#bulk-clear").addEventListener("click", () => { selected.clear(); sync(); $("#bulk-all").focus(); });
  profileDialog();
  deleteDialog();
  const dialog = $("#bulk-run-dialog");
  $("#br-stop").addEventListener("click", (event) => {
    if (!job) return;
    job.stop = true;
    event.currentTarget.disabled = true;
    event.currentTarget.textContent = "実行中の1件が終わると止まります";
  });
  $("#br-close").addEventListener("click", () => dialog.close(""));
  // 実行中は Esc や背景のクリックで進捗を閉じない
  dialog.addEventListener("cancel", (event) => { if (job) event.preventDefault(); });
  dialog.addEventListener("close", () => { if (job) openDialog(dialog, $("#bulk-all")); });
  window.addEventListener("beforeunload", (event) => { if (job) event.preventDefault(); });
  regions.onPatched((name) => { if (name === "recordings") sync(); });
  sync();
}
