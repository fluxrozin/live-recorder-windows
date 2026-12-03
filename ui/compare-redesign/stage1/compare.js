// REDESIGN 第1段階 比較ページの最小JS：タイプ別の2見本並置（縮小複製）とパルスの一時停止。
(function () {
  "use strict";
  function scaleInto(wrap, node) {
    var w = wrap.clientWidth || 680;
    var s = w / 1440;
    node.style.transform = "scale(" + s + ")";
    wrap.style.height = Math.ceil(node.scrollHeight * s) + "px";
  }
  var pairs = document.querySelectorAll(".pair");
  pairs.forEach(function (pair) {
    pair.getAttribute("data-pair").split(" ").forEach(function (sid) {
      var src = document.querySelector('#' + sid + ' .frame .w1440');
      if (!src) return;
      var item = document.createElement("div");
      item.className = "pi";
      var title = document.querySelector('#' + sid + ' .sh-h h2');
      var link = document.createElement("div");
      link.innerHTML = '<a href="#' + sid + '">' + sid + "　" + (title ? title.textContent : "") + "</a>";
      var frame = document.createElement("div");
      frame.className = "frame v-" + sid + " sc-w";
      frame.setAttribute("aria-hidden", "true");
      var clone = src.cloneNode(true);
      clone.querySelectorAll("[id]").forEach(function (el) { el.removeAttribute("id"); });
      frame.appendChild(clone);
      item.appendChild(link);
      item.appendChild(frame);
      pair.appendChild(item);
      requestAnimationFrame(function () { scaleInto(frame, clone); });
      window.addEventListener("resize", function () { scaleInto(frame, clone); });
    });
  });
  var toggle = document.getElementById("pulse-toggle");
  if (toggle) {
    toggle.addEventListener("click", function () {
      var paused = document.body.classList.toggle("pause-pulse");
      toggle.setAttribute("aria-pressed", paused ? "true" : "false");
      toggle.textContent = paused ? "パルスを再開" : "パルスを一時停止";
    });
  }
})();
