// 比較ページ用の最小JS：縮小表示の複製・拡縮、パルス一時停止のみ（非製品）。
(function () {
  document.documentElement.classList.add("js");

  document.querySelectorAll("[data-clone]").forEach(function (box) {
    var src = document.querySelector('.frame[data-src="' + box.dataset.clone + '"]');
    if (!src) return;
    var copy = src.cloneNode(true);
    copy.removeAttribute("data-src");
    copy.setAttribute("inert", "");
    copy.setAttribute("aria-hidden", "true");
    box.appendChild(copy);
  });

  function fit() {
    document.querySelectorAll(".fit").forEach(function (box) {
      var frame = box.firstElementChild;
      if (!frame) return;
      var scale = Math.min(1, box.clientWidth / Number(box.dataset.w));
      frame.style.transform = "scale(" + scale + ")";
      box.style.height = Math.ceil(frame.offsetHeight * scale) + 2 + "px";
    });
  }
  window.addEventListener("load", fit);
  window.addEventListener("resize", fit);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(fit);
  fit();

  var pause = document.getElementById("pause");
  if (pause) {
    pause.addEventListener("click", function () {
      var on = document.body.classList.toggle("paused");
      pause.setAttribute("aria-pressed", String(on));
      pause.textContent = on ? "パルスを再開" : "パルスを一時停止";
    });
  }
})();
