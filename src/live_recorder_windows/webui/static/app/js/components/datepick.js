// 日付・日時のカレンダー（西暦だけ）。ブラウザ標準の date／datetime の選択は日本語表示で和暦を出しうるため使わない。
// [data-dtpick="date|datetime"] の文字欄の横のボタンで開き、選んだ値を文字欄へ入れて input・change を送る
// （絞り込みのフォームはその change で反映する）。文字欄への直接入力はそのまま使える。
// キーボード：矢印で日、PageUp/PageDown で月、Shift＋PageUp/PageDown で年、Home/End で週の端、
// Enter/Space で日を選ぶ、Esc で閉じる。閉じたら開いたボタンへフォーカスを戻す。
const WEEK = ["日", "月", "火", "水", "木", "金", "土"];
const pad = (n) => String(n).padStart(2, "0");
let open = null;

/** "YYYY/MM/DD"・"YYYY-MM-DD"（後ろに " HH:MM[:SS]" も可）を読む。読めなければ null。 */
export function parse(raw) {
  const m = /^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T ](\d{1,2}):(\d{2})(?::(\d{2}))?)?$/.exec(String(raw || "").trim());
  if (!m) return null;
  const y = Number(m[1]), mo = Number(m[2]), d = Number(m[3]);
  const date = at(y, mo - 1, d);
  if (date.getFullYear() !== y || date.getMonth() !== mo - 1 || date.getDate() !== d) return null;
  if (m[4] === undefined) return { y, mo, d, time: null };
  const time = [Number(m[4]), Number(m[5]), Number(m[6] || 0)];
  if (time[0] > 23 || time[1] > 59 || time[2] > 59) return null;
  return { y, mo, d, time };
}

const dayText = (v) => `${v.y}/${pad(v.mo)}/${pad(v.d)}`;
const sameDay = (a, b) => a && b && a.y === b.y && a.mo === b.mo && a.d === b.d;
const fromDate = (date) => ({ y: date.getFullYear(), mo: date.getMonth() + 1, d: date.getDate() });
function at(y, mo0, d) {
  const date = new Date(2000, 0, 1);
  date.setFullYear(y, mo0, d);
  return date;
}
/** 月を months だけ動かし（日は月末に丸める）、さらに days 日動かす。 */
function shift(v, days = 0, months = 0) {
  const total = v.y * 12 + (v.mo - 1) + months;
  const y = Math.floor(total / 12), mo0 = total - y * 12;
  const last = at(y, mo0 + 1, 0).getDate();
  return fromDate(at(y, mo0, Math.min(v.d, last) + days));
}

function el(tag, attrs = {}, text = "") {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== null && v !== undefined) node.setAttribute(k, v);
  if (text) node.textContent = text;
  return node;
}

function build(field) {
  const input = field.querySelector("input");
  const button = field.querySelector(".dtf-b");
  const withTime = field.dataset.dtpick === "datetime";
  const label = input.getAttribute("aria-label") || "日付";
  const id = `${input.id || input.name}-cal`;
  const pop = el("div", { class: "dtp", id, role: "dialog", "aria-label": `${label}を選ぶ`, hidden: "" });
  const head = el("div", { class: "dtp-h" });
  const title = el("b", { class: "dtp-t num", id: `${id}-t`, "aria-live": "polite" });
  const steps = [[-12, "前の年", "«"], [-1, "前の月", "‹"], [1, "次の月", "›"], [12, "次の年", "»"]]
    .map(([n, name, mark]) => el("button", { type: "button", class: "btn sm ic", "data-step": n, "aria-label": name }, mark));
  head.append(steps[0], steps[1], title, steps[2], steps[3]);
  const grid = el("table", { class: "dtp-g", role: "grid", "aria-labelledby": title.id });
  const hrow = el("tr");
  for (const w of WEEK) hrow.append(el("th", { scope: "col", abbr: `${w}曜日` }, w));
  grid.append(el("thead"), el("tbody"));
  grid.tHead.append(hrow);
  pop.append(head, grid);
  const parts = [];
  if (withTime) {
    const tm = el("div", { class: "dtp-tm", role: "group", "aria-label": "時刻" });
    ["時", "分", "秒"].forEach((name, i) => {
      const box = el("input", { class: "inp num", type: "text", inputmode: "numeric", maxlength: "2", autocomplete: "off", "aria-label": name });
      parts.push(box);
      if (i) tm.append(el("span", { "aria-hidden": "true" }, ":"));
      tm.append(box);
    });
    pop.append(tm);
  }
  const foot = el("div", { class: "dtp-f" });
  const today = el("button", { type: "button", class: "btn sm sub", "data-today": "" }, "今日");
  const cancel = el("button", { type: "button", class: "btn sm", "data-cancel": "" }, "キャンセル");
  const ok = withTime ? el("button", { type: "button", class: "btn sm pri", "data-ok": "" }, "決定") : null;
  const err = el("p", { class: "ferr", role: "alert" });
  foot.append(today, el("span", { class: "sp" }), cancel);
  if (ok) foot.append(ok);
  pop.append(err, foot);
  field.append(pop);
  button.setAttribute("aria-controls", id);
  button.hidden = false;

  const s = { field, input, button, pop, grid, title, parts, withTime, err, view: null, pick: null, focus: null };

  function paint(moveFocus) {
    const v = s.focus;
    title.textContent = `${v.y}年${v.mo}月`;
    const body = grid.tBodies[0];
    body.replaceChildren();
    const first = at(v.y, v.mo - 1, 1);
    const now = fromDate(new Date());
    let day = shift({ y: v.y, mo: v.mo, d: 1 }, -first.getDay());
    for (let w = 0; w < 6; w += 1) {
      const row = el("tr");
      for (let i = 0; i < 7; i += 1) {
        const cell = el("td", { role: "gridcell", "aria-selected": sameDay(day, s.pick) ? "true" : "false" });
        const outside = day.mo !== v.mo;
        const b = el("button", {
          type: "button", class: `dtp-d${outside ? " out" : ""}${sameDay(day, s.pick) ? " on" : ""}`,
          tabindex: sameDay(day, v) ? "0" : "-1", "data-day": dayText(day),
          "aria-label": `${day.y}年${day.mo}月${day.d}日（${WEEK[i]}）`, "aria-current": sameDay(day, now) ? "date" : null,
        }, String(day.d));
        cell.append(b);
        row.append(cell);
        day = shift(day, 1);
      }
      body.append(row);
    }
    if (moveFocus) grid.querySelector('button[tabindex="0"]')?.focus();
  }

  function place() {
    const r = field.getBoundingClientRect();
    const w = pop.offsetWidth, h = pop.offsetHeight;
    let left = Math.min(r.left, window.innerWidth - w - 8);
    let top = r.bottom + 4;
    if (top + h > window.innerHeight - 8 && r.top - h - 4 >= 8) top = r.top - h - 4;
    pop.style.left = `${Math.max(8, Math.round(left))}px`;
    pop.style.top = `${Math.max(8, Math.round(top))}px`;
  }

  s.show = () => {
    if (open && open !== s) open.hide(false);
    const value = parse(input.value);
    s.pick = value ? { y: value.y, mo: value.mo, d: value.d } : null;
    s.focus = s.pick || fromDate(new Date());
    const end = field.dataset.dtDefault === "end";
    const time = value?.time || (end ? [23, 59, 59] : [0, 0, 0]);
    parts.forEach((box, i) => { box.value = pad(time[i]); });
    err.textContent = "";
    pop.hidden = false;
    button.setAttribute("aria-expanded", "true");
    open = s;
    paint(false);
    place();
    grid.querySelector('button[tabindex="0"]')?.focus();
  };
  s.hide = (restore = true) => {
    if (pop.hidden) return;
    pop.hidden = true;
    button.setAttribute("aria-expanded", "false");
    if (open === s) open = null;
    if (restore) button.focus();
  };
  function commit() {
    if (!s.pick) { err.textContent = "日付を選んでください"; return; }
    let text = dayText(s.pick);
    if (withTime) {
      const t = parts.map((box) => box.value.trim());
      const limits = [23, 59, 59];
      if (t.some((x, i) => !/^\d{1,2}$/.test(x) || Number(x) > limits[i])) { err.textContent = "時刻は 00:00:00〜23:59:59 で入力してください"; return; }
      text += ` ${t.map((x) => pad(Number(x))).join(":")}`;
    }
    input.value = text;
    s.hide(true);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }
  function choose(day) {
    s.pick = day;
    s.focus = day;
    if (withTime) { paint(true); return; }
    commit();
  }

  button.addEventListener("click", () => (pop.hidden ? s.show() : s.hide(true)));
  pop.addEventListener("click", (e) => {
    const step = e.target.closest("[data-step]");
    if (step) { s.focus = shift(s.focus, 0, Number(step.dataset.step)); paint(false); return; }
    const d = e.target.closest("[data-day]");
    if (d) { choose(parse(d.dataset.day)); return; }
    if (e.target.closest("[data-today]")) { s.focus = fromDate(new Date()); if (withTime) { s.pick = s.focus; paint(true); } else choose(s.focus); return; }
    if (e.target.closest("[data-cancel]")) { s.hide(true); return; }
    if (e.target.closest("[data-ok]")) commit();
  });
  pop.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); s.hide(true); return; }
    if (e.key === "Enter" && parts.includes(e.target)) { e.preventDefault(); commit(); return; }
    if (!e.target.closest(".dtp-g")) return;
    const moves = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [-7, 0], ArrowDown: [7, 0], PageUp: [0, e.shiftKey ? -12 : -1], PageDown: [0, e.shiftKey ? 12 : 1] };
    const wd = at(s.focus.y, s.focus.mo - 1, s.focus.d).getDay();
    if (e.key === "Home") moves.Home = [-wd, 0];
    if (e.key === "End") moves.End = [6 - wd, 0];
    if (moves[e.key]) { e.preventDefault(); s.focus = shift(s.focus, ...moves[e.key]); paint(true); return; }
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); choose(s.focus); }
  });
  // 外を押したとき・Tab で外へ出たときは閉じる（フォーカスはそのまま）
  pop.addEventListener("focusout", (e) => { if (!pop.contains(e.relatedTarget) && e.relatedTarget !== button && e.relatedTarget) s.hide(false); });
  return s;
}

export function start(root = document) {
  for (const field of root.querySelectorAll("[data-dtpick]")) {
    if (field.dataset.dtReady) continue;
    field.dataset.dtReady = "1";
    build(field);
  }
}

document.addEventListener("pointerdown", (e) => {
  if (open && !open.pop.contains(e.target) && !open.button.contains(e.target)) open.hide(false);
});
window.addEventListener("resize", () => open?.hide(false));
