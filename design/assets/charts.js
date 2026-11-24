// A small line chart with a hover layer: crosshair, dot and a tooltip (keyboard: focus the chart, then arrow keys).
// <div class="chart" data-line='{"labels":["Run 7",...],"values":[62,...],"of":[24,...],"suffix":"%"}'></div>
(function () {
  var NS = "http://www.w3.org/2000/svg";
  function el(tag, attrs, parent) {
    var e = document.createElementNS(NS, tag);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }
  function line(box) {
    var d = JSON.parse(box.dataset.line);
    var W = 560, H = 220, L = 40, R = 46, T = 14, B = 30;
    var n = d.values.length;
    var x = function (i) { return L + (W - L - R) * (n === 1 ? 0.5 : i / (n - 1)); };
    var y = function (v) { return T + (H - T - B) * (1 - v / 100); };
    var svg = el("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": box.dataset.label || "Line chart" });
    [0, 50, 100].forEach(function (v) {
      el("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), "class": "grid-line" }, svg);
      el("text", { x: L - 8, y: y(v) + 4, "text-anchor": "end", "class": "axis-text" }, svg).textContent = v + (d.suffix || "");
    });
    d.labels.forEach(function (t, i) { el("text", { x: x(i), y: H - 8, "text-anchor": "middle", "class": "axis-text" }, svg).textContent = t; });
    var pts = d.values.map(function (v, i) { return x(i) + "," + y(v); });
    el("path", { d: "M" + x(0) + "," + y(0) + " L" + pts.join(" L") + " L" + x(n - 1) + "," + y(0) + " Z", "class": "area" }, svg);
    var path = el("path", { d: "M" + pts.join(" L"), "class": "line" }, svg);
    var last = d.values[n - 1];
    el("circle", { cx: x(n - 1), cy: y(last), r: 5, "class": "end" }, svg);
    el("text", { x: x(n - 1) + 10, y: y(last) + 4, "class": "axis-text end-label" }, svg).textContent = last + (d.suffix || "");
    var cross = el("line", { y1: T, y2: H - B, "class": "cross", visibility: "hidden" }, svg);
    var dot = el("circle", { r: 5, "class": "hover-dot", visibility: "hidden" }, svg);
    box.appendChild(svg);
    var tip = document.createElement("div");
    tip.className = "chart-tip";
    box.appendChild(tip);
    box.tabIndex = 0;
    var at = -1;
    function show(i) {
      at = i;
      var cx = x(i), cy = y(d.values[i]);
      cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); cross.setAttribute("visibility", "visible");
      dot.setAttribute("cx", cx); dot.setAttribute("cy", cy); dot.setAttribute("visibility", "visible");
      tip.innerHTML = "<b>" + d.labels[i] + "</b> · " + d.values[i] + (d.suffix || "") + (d.of ? '<span> (' + Math.round(d.values[i] * d.of[i] / 100) + " of " + d.of[i] + " passed)</span>" : "");
      var scale = box.clientWidth / W;
      tip.style.left = Math.min(box.clientWidth - 150, Math.max(0, cx * scale - 75)) + "px";
      tip.style.top = Math.max(0, cy * scale - 52) + "px";
      tip.classList.add("on");
    }
    function hide() { at = -1; cross.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); tip.classList.remove("on"); }
    svg.addEventListener("mousemove", function (e) {
      var r = svg.getBoundingClientRect();
      var px = (e.clientX - r.left) / r.width * W;
      var i = Math.round((px - L) / (W - L - R) * (n - 1));
      show(Math.max(0, Math.min(n - 1, i)));
    });
    svg.addEventListener("mouseleave", hide);
    box.addEventListener("keydown", function (e) {
      if (e.key === "ArrowRight") { e.preventDefault(); show(Math.min(n - 1, at + 1)); }
      if (e.key === "ArrowLeft") { e.preventDefault(); show(Math.max(0, at < 0 ? n - 1 : at - 1)); }
    });
    box.addEventListener("blur", hide);
    if (!document.documentElement.classList.contains("still")) {
      var len = path.getTotalLength();
      path.style.strokeDasharray = len;
      path.style.strokeDashoffset = len;
      path.getBoundingClientRect();
      path.style.transition = "stroke-dashoffset 1.4s cubic-bezier(.2,.8,.2,1)";
      requestAnimationFrame(function () { path.style.strokeDashoffset = 0; });
    }
  }
  document.querySelectorAll("[data-line]").forEach(line);
})();
