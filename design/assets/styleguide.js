// The design system page: lists every icon, and plays the meters and numbers again.
(function () {
  var grid = document.getElementById("icon-grid");
  grid.innerHTML = [].map.call(document.querySelectorAll("symbol[id^='i-']"), function (s) {
    var name = s.id.slice(2);
    return '<div class="ig">' + QA.icon(name) + "<span>" + name + "</span></div>";
  }).join("");
  document.getElementById("replay").addEventListener("click", function () {
    var meters = document.querySelectorAll("[data-meter]");
    meters.forEach(function (m) { m.style.setProperty("--v", 0); });
    setTimeout(function () { meters.forEach(function (m) { m.style.setProperty("--v", m.dataset.meter); }); }, 350);
    document.querySelectorAll("[data-count]").forEach(function (el) {
      var end = +el.dataset.count, t0 = performance.now(), suf = el.dataset.suffix || "";
      (function step(t) { var k = Math.min(1, (t - t0) / 1000); el.textContent = Math.round(end * (1 - Math.pow(1 - k, 3))) + suf; if (k < 1) requestAnimationFrame(step); })(t0);
    });
  });
})();
