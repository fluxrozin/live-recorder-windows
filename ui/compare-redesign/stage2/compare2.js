// REDESIGN 第2段階 比較ページの最小JS：案・画面・幅・字幕表示の切替、5案並列（縮小複製）、パルス一時停止。
(function () {
  "use strict";
  document.body.classList.add("js");
  var state = { cid: "A-1", screen: "dash", w: "1440", vs: "list" };
  try { var saved = JSON.parse(sessionStorage.getItem("stage2") || "null"); if (saved) state = Object.assign(state, saved); } catch (e) { /* 保存なしで続ける */ }
  function $all(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }
  function press(groupId, attr, value) {
    $all("#" + groupId + " button").forEach(function (b) { b.setAttribute("aria-pressed", b.getAttribute(attr) === value ? "true" : "false"); });
  }
  function scaleInto(wrap, node, width) {
    var s = (wrap.clientWidth || 440) / width;
    node.style.transform = "scale(" + s + ")";
    wrap.style.height = Math.ceil(node.scrollHeight * s) + "px";
  }
  function apply() {
    try { sessionStorage.setItem("stage2", JSON.stringify(state)); } catch (e) { /* 無視 */ }
    press("t-cid", "data-cid", state.cid);
    press("t-scr", "data-screen", state.screen);
    press("t-w", "data-w", state.w);
    press("t-vs", "data-vs", state.vs);
    document.getElementById("g-vs").hidden = state.screen !== "sub";
    $all(".w1440").forEach(function (w) { w.classList.toggle("w1024", state.w === "1024"); });
    $all(".vsw").forEach(function (v) { v.hidden = v.getAttribute("data-mode") !== state.vs; });
    $all(".frame .vs button").forEach(function (b) { b.classList.toggle("on", b.getAttribute("data-vs") === state.vs); });
    $all(".cand").forEach(function (c) { c.classList.toggle("on", c.getAttribute("data-cid") === state.cid); });
    $all(".cand .frame").forEach(function (f) { f.classList.toggle("on", f.getAttribute("data-screen") === state.screen); });
    $all("[data-parts]").forEach(function (p) { p.classList.toggle("on", p.getAttribute("data-parts") === state.cid || state.cid === "all"); });
    var base = state.cid === "BASELINE";
    $all(".bl").forEach(function (b) {
      b.classList.toggle("on", base && b.getAttribute("data-screen") === state.screen);
      var img = b.querySelector("img");
      img.src = img.getAttribute("data-w" + state.w);
    });
    document.getElementById("baseline").hidden = !base;
    var par = document.getElementById("parallel");
    par.hidden = state.cid !== "all";
    if (state.cid === "all") buildParallel();
  }
  function buildParallel() {
    var grid = document.querySelector("#parallel .grid5");
    grid.innerHTML = "";
    var width = state.w === "1024" ? 1024 : 1440;
    $all(".cand").forEach(function (c) {
      var src = c.querySelector('.frame[data-screen="' + state.screen + '"]');
      var item = document.createElement("div");
      item.className = "pi";
      var head = document.createElement("div");
      head.innerHTML = '<a href="#' + c.id + '">' + c.id + "　" + c.querySelector(".sh-h h2").textContent + "</a>";
      head.querySelector("a").addEventListener("click", function (e) { e.preventDefault(); state.cid = c.id; apply(); window.scrollTo(0, 0); });
      var wrap = document.createElement("div");
      wrap.className = src.className.replace(" on", "") + " sc-w";
      wrap.setAttribute("aria-hidden", "true");
      var clone = src.querySelector(".w1440").cloneNode(true);
      $all("[id]", clone).forEach(function (el) { el.removeAttribute("id"); });
      wrap.appendChild(clone);
      item.appendChild(head);
      item.appendChild(wrap);
      grid.appendChild(item);
      requestAnimationFrame(function () { scaleInto(wrap, clone, width); });
    });
  }
  document.addEventListener("click", function (e) {
    var b = e.target.closest("button");
    if (!b) return;
    if (b.closest("#t-cid")) state.cid = b.getAttribute("data-cid");
    else if (b.closest("#t-scr")) state.screen = b.getAttribute("data-screen");
    else if (b.closest("#t-w")) state.w = b.getAttribute("data-w");
    else if (b.hasAttribute("data-vs")) state.vs = b.getAttribute("data-vs");
    else return;
    apply();
  });
  $all(".cand .sh-h a[href='#top'], #overview a[href^='#A-']").forEach(function (a) {
    a.addEventListener("click", function (e) {
      var id = a.getAttribute("href").slice(1);
      if (id === "top") return;
      e.preventDefault(); state.cid = id; apply();
      document.getElementById(id).scrollIntoView();
    });
  });
  var toggle = document.getElementById("pulse-toggle");
  toggle.addEventListener("click", function () {
    var paused = document.body.classList.toggle("pause-pulse");
    toggle.setAttribute("aria-pressed", paused ? "true" : "false");
    toggle.textContent = paused ? "パルスを再開" : "パルスを一時停止";
  });
  window.addEventListener("resize", function () { if (state.cid === "all") buildParallel(); });
  apply();
})();
