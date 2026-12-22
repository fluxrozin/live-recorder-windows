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
  $("#ad-keep-subs")?.addEventListener("change", (event) => {
    for (const li of dialog.querySelectorAll("li[data-generated]")) li.textContent = li.textContent.replace(/^(削除|残る)：/, event.target.checked ? "残る：" : "削除：");
  });
  check.addEventListener("click", confirmState);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (unresolved || submit.disabled) return;
    err.textContent = "";
    submit.disabled = true;
    let result = null;
    try { result = await api("DELETE", $("#ad-keep-subs")?.checked ? `${endpoint}?keep_subtitles=1` : endpoint); } catch { /* 応答が分からないときは読み直して照合する */ }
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

// 外部動画の配信者。別の画面で変更された指定を上書きしない。
function externalProfile() {
  const form = $("#external-profile-form");
  if (!form) return;
  const select = form.elements.namedItem("profile_id");
  const platform = form.elements.namedItem("platform");
  const submit = form.querySelector("button[type=submit]");
  const error = form.querySelector("[role=alert]");
  const current = form.dataset.profileId;
  form.addEventListener("change", () => {
    error.textContent = "";
    submit.disabled = (select?.value || "") === current && platform.value === form.dataset.platform;
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    submit.disabled = platform.disabled = true;
    if (select) select.disabled = true;
    try {
      const result = await api("POST", `/api/v1/external-videos/${form.dataset.sessionId}/profile`, {
        expected_profile_id: current || null, profile_id: select?.value || null,
        expected_platform: form.dataset.platform || null, platform: platform.value || null,
      });
      if (result.ok) { location.reload(); return; }
      error.textContent = errorText(result);
      submit.disabled = platform.disabled = false;
      if (select) select.disabled = false;
    } catch {
      error.textContent = "結果を確認できませんでした。画面を更新して配信者・配信サービスを確認してください。";
    }
  });
}

// 外部動画の同期未確定コメント：基準と補正を選び、結果を確かめてから確定する（保存はプレビューでは行わない）。
function externalSync() {
  const dialog = $("#ext-sync-dialog");
  const form = $("#ext-sync-form");
  if (!dialog || !form) return;
  const err = $("#es-err"), preview = $("#es-preview"), submit = $("#es-submit");
  const basis = () => form.querySelector('input[name="es-basis"]:checked').value;
  const body = () => ({ basis: basis(), origin: basis() === "video" ? null : $("#es-origin").value.trim(), offset_ms: Number($("#es-offset").value || 0) });
  const base = `/api/v1/external-videos/${form.dataset.sessionId}/comment-sync`;
  const clock = (ms) => { const s = Math.floor(Math.abs(ms) / 1000); return `${ms < 0 ? "-" : ""}${Math.floor(s / 3600)}:${String(Math.floor(s / 60) % 60).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`; };
  const stale = () => { submit.disabled = true; preview.textContent = "条件を変えました。「結果を確認」を押してください。"; };
  const origin = $("#es-origin-row");
  const syncOrigin = () => {
    origin.hidden = basis() === "video";
    $("#es-origin-label").textContent = basis() === "broadcast" ? "動画が始まるまでの、配信開始からの経過（時:分:秒）" : "動画の先頭に当たる実際の時刻（時:分:秒）";
    stale();
  };
  form.addEventListener("change", (event) => { if (event.target.name === "es-basis") syncOrigin(); else stale(); });
  form.addEventListener("input", stale);
  $("#es-check").addEventListener("click", async () => {
    err.textContent = "";
    let result = null;
    try { result = await api("POST", `${base}/preview`, body()); } catch { /* 下で扱う */ }
    if (!result?.ok) { err.textContent = result ? errorText(result) : "結果を確認できませんでした"; submit.disabled = true; return; }
    const p = result.json;
    const first = p.first ? `最初：動画の ${clock(p.first.at_ms)}「${p.first.text}」` : "動画の範囲に入るコメントはありません";
    preview.textContent = `コメント ${p.total.toLocaleString("ja-JP")} 件のうち ${p.inside.toLocaleString("ja-JP")} 件が動画（長さ ${p.duration_known === false ? "不明" : clock(p.duration_ms)}）に入り、${p.outside.toLocaleString("ja-JP")} 件は範囲外です。${first}${p.last ? `／最後：動画の ${clock(p.last.at_ms)}` : ""}${p.note ? `（${p.note}）` : ""}`;
    submit.disabled = p.inside === 0;
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    let result = null;
    try { result = await api("POST", base, body()); } catch { /* 下で扱う */ }
    if (result?.ok) {
      dialog.close("");
      toast(result.json?.ass_requested ? "コメントの時刻を確定し、標準ASSの作り直しを受け付けました" : `コメントの時刻を確定しました${result.json?.note ? `（${result.json.note}）` : ""}`);
      reread(["history", "speech", "comments"]);
      setTimeout(() => location.reload(), 600);
    } else { err.textContent = result ? errorText(result) : "結果を確認できませんでした。画面を更新して状態を確かめてください"; submit.disabled = !result || result.status >= 500; }
  });
}
export function start() {
  back.start();
  jobs();
  archiveDelete();
  retitle();
  externalProfile();
  externalSync();
  if (document.getElementById("log-detail")) { filters.start(); logs.start(); }
}
