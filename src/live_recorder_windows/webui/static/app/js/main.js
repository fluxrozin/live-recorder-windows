// 入口：共通の仕組みを起動し、body[data-page] の画面モジュールを読み込む（ビルドなし ES modules）。
import * as interaction from "./core/interaction.js";
import * as regions from "./core/regions.js";
import * as sse from "./core/sse.js";
import { toast } from "./core/actions.js";

// 録画中のサイズ・コメント数（/partials/live-metrics の JSON）
const setText = (el, value) => {
  if (value == null) return;
  const text = String(value);
  const sel = getSelection();
  if (el.textContent === text || (sel && !sel.isCollapsed && el.contains(sel.anchorNode))) return;
  el.textContent = text;
};
regions.onJson("live-metrics", (content) => {
  for (const row of content.sessions || []) {
    if (!row || typeof row.id !== "string") continue;
    const id = CSS.escape(row.id);
    document.querySelectorAll(`[data-live-size="${id}"]`).forEach((el) => setText(el, row.size));
    document.querySelectorAll(`[data-live-comments="${id}"]`).forEach((el) => setText(el, row.comments));
  }
});

interaction.start();
sse.start();

const page = document.body.dataset.page;
const PAGES = { home: "./pages/home.js", streamers: "./pages/streamers.js", settings: "./pages/settings.js", recordings: "./pages/recordings.js", search: "./pages/recordings.js", system: "./pages/system.js", logs: "./pages/system.js", recording: "./pages/recording.js", timeline: "./pages/timeline.js" };
if (PAGES[page]) {
  import(PAGES[page]).then((mod) => mod.start?.()).catch(() => toast("画面の処理を読み込めませんでした。再読み込みしてください", true));
}
