// 入口：共通の仕組みを起動し、body[data-page] の画面モジュールを読み込む（ビルドなし ES modules）。
import * as datepick from "./components/datepick.js";
import * as interaction from "./core/interaction.js";
import * as regions from "./core/regions.js";
import * as sse from "./core/sse.js";
import { toast } from "./core/actions.js";

// 録画中のサイズ・コメント数と、録画詳細のコメントの内訳（受信・重複除外・保存・最終受信）（/partials/live-metrics の JSON）。
// その録画を示す要素の文字だけを書き換え、区画は作り直さない。選択中の文字は書き換えない。
const LIVE_KEYS = [["size", "size"], ["comments", "comments"], ["received", "received"], ["duplicates", "duplicates"], ["saved", "saved"], ["last-received", "last_received"]];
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
    for (const [attr, key] of LIVE_KEYS) {
      if (row[key] === "") continue;
      document.querySelectorAll(`[data-live-${attr}="${id}"]`).forEach((el) => setText(el, row[key]));
    }
  }
});

interaction.start();
sse.start();
datepick.start();

const page = document.body.dataset.page;
const PAGES = { home: "./pages/home.js", streamers: "./pages/streamers.js", settings: "./pages/settings.js", recordings: "./pages/recordings.js", search: "./pages/recordings.js", system: "./pages/system.js", logs: "./pages/system.js", recording: "./pages/recording.js", "recording-import": "./pages/import.js", timeline: "./pages/timeline.js" };
if (PAGES[page]) {
  import(PAGES[page]).then((mod) => { mod.start?.(); document.body.dataset.ready = "1"; })
    .catch(() => toast("画面の処理を読み込めませんでした。再読み込みしてください", true));
} else {
  document.body.dataset.ready = "1";
}
