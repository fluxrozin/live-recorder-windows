// 録画の詳細（概要・ログ）：アーカイブ削除、ファイル名の付け直し、文字起こし・ASS の再実行と中止、保存先のコピー。
import * as back from "../components/back.js";
import * as filters from "../components/filters.js";
import * as logs from "../components/logs.js";
import { api, errorText, getJson, toast } from "../core/actions.js";
import { confirmAction, openDialog } from "../core/interaction.js";
import * as regions from "../core/regions.js";

const $ = (sel) => document.querySelector(sel);
const reread = (names = ["history", "speech"]) => regions.mark(names);

async function post(button, url, done, fail) {
  button.disabled = true;
  button.dataset.actionRunning = "";
  let result;
  try { result = await api("POST", url); } catch { result = null; }
  delete button.dataset.actionRunning;
  button.disabled = false;
  if (result?.ok) toast(typeof done === "function" ? done(result) : done);
  else toast(result && result.status < 500 ? errorText(result) : `${fail}。区間の字幕状態を読み直します`, true);
  reread(["history", "speech", "dashboard"]);
}

export function jobs() {
  document.addEventListener("click", async (event) => {
    const b = event.target.closest("button");
    if (!b || b.disabled) return;
    if (b.dataset.regenSpeech) post(b, `/api/v1/segments/${encodeURIComponent(b.dataset.regenSpeech)}/speech`, "文字起こしの再実行を受け付けました", "文字起こしの受付を確認できませんでした");
    else if (b.dataset.regenAss) post(b, `/api/v1/segments/${encodeURIComponent(b.dataset.regenAss)}/ass`, "ASSの再生成を受け付けました", "ASSの受付を確認できませんでした");
    else if (b.dataset.requestAutoAss) {
      const { requestAutoAss: id, generation, profile, profileVersion, overwriteGeneration, segmentNo } = b.dataset;
      if (overwriteGeneration && !await confirmAction({
        title: `区間${segmentNo}の拡張ASSを上書きしますか？`,
        text: "この区間から本人音声を自動で選び直します。生成に成功すると、手動で作成した版も含め、現在の拡張ASSは置き換わります。元に戻せません。",
        ok: "上書きして再生成", danger: true,
      })) return;
      b.disabled = true;
      let result = null;
      try {
        result = await api("POST", `/api/v1/segments/${encodeURIComponent(id)}/ass`, {
          mode: "extended", speech_generation: generation,
          auto_select: { profile_id: profile, profile_version: Number(profileVersion), overwrite_generation: overwriteGeneration || null },
        });
      } catch { /* 下で扱う */ }
      b.disabled = false;
      if (result?.ok) toast("本人音声の自動選択と拡張ASSの生成を受け付けました");
      else toast(result && result.status < 500 ? errorText(result) : "自動生成の受付を確認できませんでした。区間の字幕状態を読み直します", true);
      reread(["history", "speech", "dashboard"]);
    } else if (b.dataset.cancelSpeech || b.dataset.cancelExtendedAss) {
      const url = b.dataset.cancelSpeech ? `/api/v1/segments/${encodeURIComponent(b.dataset.cancelSpeech)}/speech/cancel` : `/api/v1/segments/${encodeURIComponent(b.dataset.cancelExtendedAss)}/ass/cancel`;
      post(b, url, (r) => (r.json?.cancelling ? "中止を受け付けました" : "中止する処理はありません（すでに終了しています）"), "中止の受付は未確認です");
    } else if (b.dataset.copyTarget) {
      const text = document.getElementById(b.dataset.copyTarget)?.textContent || "";
      try { await navigator.clipboard.writeText(text); toast("保存先のパスをコピーしました"); } catch { toast("コピーできませんでした", true); }
    }
  });
}

function archiveDelete() {
  const dialog = $("#archive-del-dialog");
  const form = $("#archive-del-form");
  if (!dialog || !form) return;
  const err = $("#ad-err"), submit = $("#ad-submit"), check = $("#ad-check");
  const endpoint = `/api/v1/sessions/${dialog.dataset.sessionId}`;
  let unresolved = false;
  const gone = () => { dialog.close(""); location.assign(back.listUrl()); };
  async function confirmState() {
    check.disabled = true;
    try {
      const current = await getJson(endpoint);
      if (current?.deleted) { gone(); return; }
      const archive = current?.archive;
      if (archive && archive.state !== "running" && archive.state !== "unknown") {
        unresolved = false;
        submit.disabled = !archive.allowed;
        check.hidden = true;
        err.textContent = archive.reason || "アーカイブは現在も存在します。必要なら対象を確認して操作してください";
      } else err.textContent = "削除の結果を確認できません。現在の削除状態を再確認してください";
    } catch {
      err.textContent = "削除の結果を確認できません。通信が回復したら現在の削除状態を確認してください";
    } finally { check.disabled = false; reread(); }
  }
  check.addEventListener("click", confirmState);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (unresolved || submit.disabled) return;
    err.textContent = "";
    submit.disabled = true;
    let result = null;
    try { result = await api("DELETE", endpoint); } catch { /* 応答が分からないときは読み直して照合する */ }
    if (result?.ok && result.json?.deleted) { gone(); return; }
    if (result && result.status < 500 && result.status !== 404) {
      err.textContent = errorText(result);
      if (result.status !== 409) { submit.disabled = false; return; }
    }
    unresolved = true;
    check.hidden = false;
    await confirmState();
  });
}

function retitle() {
  const dialog = $("#retitle-dialog");
  const form = $("#retitle-form");
  if (!dialog || !form) return;
  const err = $("#rt-err"), submit = $("#rt-submit");
  document.addEventListener("click", (event) => {
    const opener = event.target.closest("[data-retitle]");
    if (!opener || opener.disabled) return;
    dialog.dataset.sessionId = opener.dataset.retitle;
    $("#rt-files").textContent = opener.dataset.files || "";
    $("#rt-old").textContent = opener.dataset.old || "";
    $("#rt-new").textContent = opener.dataset.new || "";
    err.textContent = "";
    submit.disabled = false;
    openDialog(dialog, opener);
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    err.textContent = "";
    submit.disabled = true;
    let result = null;
    try { result = await api("POST", `/api/v1/sessions/${dialog.dataset.sessionId}/retitle`, {}); } catch { /* 下で扱う */ }
    if (result?.ok) { dialog.close(""); toast(`ファイル名を付け直しました（${result.json?.renamed_files ?? 0} 件）`); }
    else { err.textContent = result ? errorText(result) : "結果を確認できませんでした。画面を更新して名前を確かめてください"; submit.disabled = !result || result.status >= 500; }
    reread(["history"]);
  });
}

export function start() {
  back.start();
  jobs();
  archiveDelete();
  retitle();
  if (document.getElementById("log-detail")) { filters.start(); logs.start(); }
}
