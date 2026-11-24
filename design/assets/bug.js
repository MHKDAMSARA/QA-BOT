// The bug page: the picture viewer (click a step picture; arrow keys move) and the log tabs.
(function () {
  var thumbs = [].slice.call(document.querySelectorAll("#strip .thumb"));
  var box = document.getElementById("lightbox");
  var at = 0;
  function open(i) {
    at = (i + thumbs.length) % thumbs.length;
    var t = thumbs[at];
    var view = document.getElementById("lb-view");
    view.innerHTML = "";
    var big = t.querySelector(".mini-app").cloneNode(true);
    big.classList.add("big");
    view.appendChild(big);
    view.classList.toggle("bad", t.classList.contains("bad"));
    document.getElementById("lb-cap").textContent = t.dataset.cap;
    document.getElementById("lb-n").textContent = (at + 1) + " of " + thumbs.length;
    box.classList.add("on");
  }
  thumbs.forEach(function (t, i) { t.addEventListener("click", function () { open(i); }); });
  document.getElementById("lb-prev").addEventListener("click", function () { open(at - 1); });
  document.getElementById("lb-next").addEventListener("click", function () { open(at + 1); });
  document.addEventListener("keydown", function (e) {
    if (!box.classList.contains("on")) return;
    if (e.key === "ArrowRight") open(at + 1);
    if (e.key === "ArrowLeft") open(at - 1);
  });
  document.getElementById("log-seg").addEventListener("pick", function (e) {
    document.querySelectorAll("[data-log]").forEach(function (l) { l.classList.toggle("hide", l.dataset.log !== e.detail); });
  });
})();
