// Shared parts of every screen: the top bar, the phone tab bar, the moving light behind the page,
// numbers that count up, meters that fill, tooltips, windows (modals), drawers and small messages.
(function () {
  var still = document.documentElement.classList.contains("still");
  var LOGO = '<svg class="logo" viewBox="0 0 32 32" aria-hidden="true"><defs><linearGradient id="qa-logo-g" x1="0" y1="0" x2="1" y2="1">' +
    '<stop offset="0" stop-color="#56ccf2"/><stop offset="1" stop-color="#2f80ed"/></linearGradient></defs>' +
    '<rect x="1" y="1" width="30" height="30" rx="10" fill="url(#qa-logo-g)"/>' +
    '<circle cx="16" cy="16" r="8.6" fill="none" stroke="#fff" stroke-opacity=".45" stroke-width="2"/>' +
    '<path d="m11.6 16.3 3.1 3.1 5.8-6.4" fill="none" stroke="#fff" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  var NAV = [
    ["home", "Home", "home", "home.html"],
    ["projects", "Projects", "folder", "projects.html"],
    ["bugs", "Bugs", "bug", "bugs.html"],
    ["reports", "Reports", "report", "reports.html"],
    ["lab", "Lab", "lab", "lab.html"]
  ];

  function icon(name, cls) { return '<svg class="ic' + (cls ? " " + cls : "") + '" aria-hidden="true"><use href="#i-' + name + '"/></svg>'; }
  function esc(text) { return String(text).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }

  function shell() {
    var body = document.body;
    body.insertAdjacentHTML("afterbegin", '<div class="bg" aria-hidden="true"><i></i><i></i><i></i></div>');
    var page = body.dataset.page;
    if (!page) return;
    var section = body.dataset.section || page;
    body.classList.add("has-shell");
    var links = NAV.map(function (n) {
      return '<a href="' + n[3] + '"' + (n[0] === section ? ' class="on" aria-current="page"' : "") + ">" + icon(n[2]) + "<span>" + n[1] + "</span></a>";
    }).join("");
    var top = '<header class="topbar"><div class="wrap">' +
      '<a class="brand" href="home.html" aria-label="QA Bot home">' + LOGO + "<span>QA <b class=\"grad-text\">Bot</b></span></a>" +
      '<nav class="nav" aria-label="Main">' + links + "</nav>" +
      '<div class="top-right"><a class="lab-pill" href="lab.html" data-tip="6 test machines and 2 AI models are ready on your VPS"><i class="dot good pulse"></i><span class="t">Lab online</span></a>' +
      '<a class="btn btn-primary btn-sm" href="new-test.html">' + icon("plus") + "New test</a>" +
      '<span class="avatar" title="Your account">' + icon("user") + "</span></div></div></header>";
    body.insertAdjacentHTML("afterbegin", top);
    var tabs = [NAV[0], NAV[1], ["new", "New", "plus", "new-test.html"], NAV[2], NAV[4]].map(function (n) {
      var cls = n[0] === "new" ? "new" : n[0] === section ? "on" : "";
      return '<a href="' + n[3] + '"' + (cls ? ' class="' + cls + '"' : "") + ">" + icon(n[2]) + "<span>" + n[1] + "</span></a>";
    }).join("");
    body.insertAdjacentHTML("beforeend", '<nav class="tabbar" aria-label="Main">' + tabs + "</nav>");
  }

  function countUp(el) {
    var end = parseFloat(el.dataset.count);
    var dec = (el.dataset.count.split(".")[1] || "").length;
    var pre = el.dataset.prefix || "", suf = el.dataset.suffix || "";
    function show(v) { el.textContent = pre + v.toFixed(dec) + suf; }
    if (still) { show(end); return; }
    var t0 = performance.now(), dur = 1100;
    function step(t) {
      var k = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - k, 3);
      show(end * e);
      if (k < 1) requestAnimationFrame(step);
    }
    requestAnimationFrame(step);
  }

  function reveal() {
    document.querySelectorAll("[data-reveal]").forEach(function (el, i) {
      el.style.setProperty("--d", Math.min(i * 60, 640) + "ms");
    });
    requestAnimationFrame(function () {
      requestAnimationFrame(function () {
        document.querySelectorAll("[data-reveal]").forEach(function (el) { el.classList.add("in"); });
        document.querySelectorAll("[data-meter]").forEach(function (el) { el.style.setProperty("--v", el.dataset.meter); });
        document.querySelectorAll("[data-count]").forEach(countUp);
      });
    });
  }

  var tip;
  function tips() {
    tip = document.createElement("div");
    tip.className = "tip";
    tip.setAttribute("role", "tooltip");
    document.body.appendChild(tip);
    function showTip(el) {
      tip.textContent = el.dataset.tip;
      var r = el.getBoundingClientRect();
      tip.classList.add("on");
      var w = tip.offsetWidth, h = tip.offsetHeight;
      var x = Math.max(8, Math.min(window.innerWidth - w - 8, r.left + r.width / 2 - w / 2));
      var y = r.top - h - 8 < 8 ? r.bottom + 8 : r.top - h - 8;
      tip.style.left = x + "px";
      tip.style.top = y + "px";
    }
    function hide() { tip.classList.remove("on"); }
    document.addEventListener("mouseover", function (e) { var el = e.target.closest("[data-tip]"); if (el) showTip(el); else hide(); });
    document.addEventListener("focusin", function (e) { var el = e.target.closest("[data-tip]"); if (el) showTip(el); });
    document.addEventListener("focusout", hide);
    window.addEventListener("scroll", hide, true);
  }

  function toast(text, name) {
    var box = document.querySelector(".toasts");
    if (!box) { box = document.createElement("div"); box.className = "toasts"; box.setAttribute("aria-live", "polite"); document.body.appendChild(box); }
    var t = document.createElement("div");
    t.className = "toast";
    t.innerHTML = icon(name || "check") + "<span>" + esc(text) + "</span>";
    box.appendChild(t);
    setTimeout(function () { t.remove(); }, 3200);
  }

  function wire() {
    document.addEventListener("click", function (e) {
      var open = e.target.closest("[data-open]");
      if (open) { e.preventDefault(); var m = document.querySelector(open.dataset.open); if (m) m.classList.add("on"); return; }
      var close = e.target.closest("[data-close]");
      if (close) { e.preventDefault(); var c = close.closest(".modal, .drawer"); if (c) c.classList.remove("on"); return; }
      if (e.target.classList.contains("modal")) { e.target.classList.remove("on"); return; }
      var seg = e.target.closest(".seg button");
      if (seg) {
        seg.parentElement.querySelectorAll("button").forEach(function (b) { b.classList.toggle("on", b === seg); });
        seg.parentElement.dispatchEvent(new CustomEvent("pick", { detail: seg.dataset.value || seg.textContent.trim() }));
      }
      var sw = e.target.closest(".switch");
      if (sw) { sw.classList.toggle("on"); sw.setAttribute("aria-checked", sw.classList.contains("on")); sw.dispatchEvent(new CustomEvent("flip", { bubbles: true })); }
      var t = e.target.closest("[data-toast]");
      if (t) { e.preventDefault(); toast(t.dataset.toast, t.dataset.toastIcon); }
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") document.querySelectorAll(".modal.on, .drawer.on").forEach(function (m) { m.classList.remove("on"); });
    });
  }

  // The viewer's choice about motion, kept in this browser. "on" plays animations even when the computer asks for less.
  function setMotion(value) {
    try { localStorage.setItem("qa-motion", value); } catch (e) { /* not kept */ }
    location.reload();
  }
  function motionNote() {
    if (!document.documentElement.classList.contains("motion-asked-off")) return;
    var note = document.createElement("div");
    note.className = "motion-note";
    note.setAttribute("role", "status");
    note.innerHTML = icon("sparkle") + "<span>Animations are off because this computer asks for less motion.</span>" +
      '<button class="btn btn-primary btn-sm" type="button" data-motion="on">Turn them on</button>' +
      '<button class="btn btn-ghost btn-sm" type="button" data-motion="off">Keep them off</button>';
    note.addEventListener("click", function (e) { var b = e.target.closest("[data-motion]"); if (b) setMotion(b.dataset.motion); });
    document.body.appendChild(note);
  }

  window.QA = { icon: icon, esc: esc, toast: toast, still: still, logo: LOGO, setMotion: setMotion };
  function start() { shell(); tips(); wire(); reveal(); motionNote(); }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
