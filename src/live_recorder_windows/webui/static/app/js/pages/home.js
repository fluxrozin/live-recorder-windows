// ホーム：URL 録画の入力欄（可否は見出しの data-instant-available に追従）と「はじめに」の準備操作。
// 停止・経過時間・録画中のサイズは core が扱う。
import { startInstant } from "../core/interaction.js";
import * as regions from "../core/regions.js";
import * as setup from "../components/setup.js";

export function start() {
  const form = document.getElementById("instant-form");
  const input = document.getElementById("instant-url");
  const submit = document.getElementById("instant-submit");
  const sync = () => {
    const head = document.querySelector("[data-instant-available]");
    if (!head || !submit) return;
    const ok = head.dataset.instantAvailable === "1";
    submit.disabled = !ok;
    submit.title = ok ? "" : head.dataset.instantReason || "";
  };
  regions.onPatched((name) => { if (name === "head") sync(); });
  sync();
  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const ok = await startInstant(input.value.trim(), {
      err: document.getElementById("instant-err"), existing: document.getElementById("instant-existing"), submit,
    });
    if (ok) input.value = "";
    sync();
  });
  setup.start();
}
