// システム：使用量の定期更新、ストレージ照合・移行・バックアップ・復元・一括再試行。ログの画面は絞り込みと詳細だけ。
import * as filters from "../components/filters.js";
import * as logs from "../components/logs.js";
import { api, errorText, toast, unclear } from "../core/actions.js";
import { confirmAction, openDialog } from "../core/interaction.js";
import * as regions from "../core/regions.js";

const $ = (sel) => document.querySelector(sel);
const reload = () => regions.mark(["system"]);

async function run(button, method, url, done, fail, data) {
  button.disabled = true;
  button.dataset.actionRunning = "";
  let result;
  try { result = await api(method, url, data); } catch { result = null; }
  finally { delete button.dataset.actionRunning; button.disabled = false; }
  if (result?.ok) toast(typeof done === "function" ? done(result.json) : done);
  else toast(result && !unclear(result) ? errorText(result, fail) : `${fail}。最新の状態を確認してください`, true);
  reload();
  return result;
}

function cancelRun(button, path, label, action) {
  const id = button.dataset.runId;
  run(button, "POST", `/api/v1/storage/${path}/cancel?run_id=${encodeURIComponent(id)}`, (reply) => {
    if (reply?.cancelling === true) return `${label}の${action}を受け付けました`;
    if (reply?.cancelling !== false) return `${label}の${action}結果は未確認です`;
    if (reply.result?.run_id !== id && reply.result?.state === "running") return `別の${label}が実行中です。現在の処理は継続します`;
    return `対象の${label}はすでに終了しています`;
  }, `${label}を${action}できませんでした`);
}

function maintenance() {
  document.addEventListener("click", async (event) => {
    const b = event.target.closest("button");
    if (!b || !b.closest(".sysg")) return;
    if (b.id === "reconcile-start") run(b, "POST", "/api/v1/storage/reconcile", "ストレージ照合を開始しました", "ストレージ照合を開始できませんでした");
    else if (b.id === "reconcile-cancel") cancelRun(b, "reconcile", "ストレージ照合", "取消");
    else if (b.id === "backup-now") run(b, "POST", "/api/v1/backups", "バックアップを作成しました", "バックアップを作成できませんでした");
    else if (b.id === "backup-restore-cancel") run(b, "DELETE", "/api/v1/backups/restore", "復元を取り消しました", "復元を取り消せませんでした");
    else if (b.id === "migration-cancel") cancelRun(b, "migrations", "移行", "中止");
    else if (b.id === "migration-start") {
      const ok = await confirmAction({ title: "現在の保存先へ移行しますか？", text: "以前の保存先にある確定済みの録画を現在の保存先へ移します。録画中・処理中の録画は飛ばします。", ok: "移行を開始" });
      if (ok) run(b, "POST", "/api/v1/storage/migrations", "移行を開始しました", "移行を開始できませんでした");
    } else if (b.dataset.backupRestore) {
      const dialog = $("#backup-restore-dialog");
      dialog.dataset.name = b.dataset.backupRestore;
      dialog.dataset.selection = b.dataset.selection;
      $("#br-name").textContent = `${b.dataset.label} のバックアップ`;
      $("#br-err").textContent = "";
      openDialog(dialog, b);
    }
  });
  $("#backup-restore-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const dialog = $("#backup-restore-dialog");
    const submit = $("#br-submit");
    submit.disabled = true;
    let result;
    try { result = await api("POST", "/api/v1/backups/restore", { name: dialog.dataset.name, selection: dialog.dataset.selection }); } catch { result = null; }
    submit.disabled = false;
    if (result?.ok) { dialog.close(""); toast("復元を受け付けました。トレイが停止して復元します"); }
    else $("#br-err").textContent = result && !unclear(result) ? errorText(result, "復元を受け付けられませんでした") : "受け付けられたか確認できませんでした。この画面の表示を確認してください";
    reload();
  });
  $("#speech-retry-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = $("#sr-submit");
    submit.disabled = true;
    let result;
    try { result = await api("POST", "/api/v1/speech/retry-failed"); } catch { result = null; }
    submit.disabled = false;
    if (result?.ok && Number.isInteger(result.json?.queued)) {
      const { queued, skipped, reason } = result.json;
      $("#speech-retry-dialog").close("");
      const accepted = queued ? `再試行を${queued}件受け付けました` : "再試行を受け付けた区間はありません";
      toast(skipped ? `${accepted}。${skipped}件を見送りました（${reason}）` : accepted, skipped > 0);
    } else {
      $("#sr-err").textContent = result && !result.ok && !unclear(result)
        ? errorText(result, "再試行を受け付けられませんでした") : "受け付けられたか確認できませんでした";
    }
    regions.mark(["system", "speech"]);
  });
}

export function start() {
  filters.start();
  logs.start();
  if (regions.regionEl("system-meters")) maintenance();
}
