// AI 機能の準備・モデル取得・中止（ホームの「はじめに」と設定のモデル欄が使う）。
import { api, errorText, running, toast } from "../core/actions.js";
import * as regions from "../core/regions.js";

const after = () => regions.mark(["dashboard", "speech", "system"]);
const models = new Set();
regions.onBusy((el) => el.dataset.region === "models" && models.size > 0);

async function call(button, url, payload, okText, failText) {
  return running(button, async () => {
    try {
      const r = await api("POST", url, payload);
      if (r.ok) toast(r.json?.message || okText); else toast(errorText(r), true);
      return r;
    } catch { toast(failText, true); return null; } finally { after(); }
  });
}

export function start(onConfigRevision) {
  document.addEventListener("click", async (event) => {
    const t = event.target;
    const prepare = t.closest("[data-setup-prepare]");
    if (prepare) {
      const packs = prepare.dataset.setupPrepare.split(",").filter(Boolean);
      await call(prepare, "/api/v1/setup/prepare", { packs, record_consent: true }, "AI機能の準備を開始しました", "準備開始の結果を確認できませんでした");
      return;
    }
    const selected = t.closest("[data-setup-prepare-selected]");
    if (selected) {
      const packs = [...document.querySelectorAll("[data-pack]:checked:enabled")].map((el) => el.dataset.pack);
      if (!packs.length) { toast("準備する機能パックを1つ以上選んでください", true); return; }
      const r = await call(selected, "/api/v1/setup/prepare", { packs, record_consent: true }, "準備を開始しました", "準備開始の結果を確認できませんでした");
      if (r?.ok) onConfigRevision?.(r.json?.previous_config_revision, r.json?.config_revision);
      return;
    }
    const component = t.closest("[data-setup-component]");
    if (component) {
      await call(component, "/api/v1/setup/prepare", { components: [component.dataset.setupComponent] }, "ランタイム構築を開始しました", "ランタイム構築の結果を確認できませんでした");
      return;
    }
    const cancel = t.closest("[data-setup-cancel]");
    if (cancel) {
      const name = cancel.dataset.setupCancel;
      await call(cancel, "/api/v1/setup/cancel", name ? { component: name } : {}, "準備を中止しました", "中止結果を確認できませんでした");
      return;
    }
    const download = t.closest("[data-model-download]");
    if (download) {
      const name = download.dataset.modelDownload;
      models.add(name);
      try {
        await call(download, `/api/v1/models/${encodeURIComponent(name)}/download`, undefined, "モデル取得を受け付けました", "モデル取得の結果を確認できませんでした");
      } finally { models.delete(name); regions.refresh("models"); }
    }
  });
}
