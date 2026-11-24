// The five steps of "New test". ?type=mobile (or desktop, tablet) picks the kind of app; ?step=3 opens a step.
(function () {
  var still = document.documentElement.classList.contains("still");
  var params = new URLSearchParams(location.search);
  var step = Math.min(5, Math.max(1, parseInt(params.get("step") || "1", 10) || 1));
  var seen = {};
  var TYPES = {
    web: { label: "Web app", icon: "globe", file: null },
    mobile: { label: "Mobile app", icon: "phone", file: ".apk or .aab · up to 200 MB" },
    desktop: { label: "Desktop app", icon: "window", file: ".exe, .msi, .deb or .AppImage · up to 500 MB" },
    tablet: { label: "Tablet app", icon: "tablet", file: ".apk or .aab · up to 200 MB" }
  };
  var HELP = {
    1: "Give me the address of a test copy of your site if you have one. Then I can also try bookings and forms.",
    2: "Tell me what a user must be able to do. I turn each journey into test cases: the normal way, wrong inputs, and the limits.",
    3: "Most bugs hide on small screens. I test the same journeys on every screen you pick.",
    4: "Every case is written like a manual QA sheet: steps, test data and the expected result. You can change any cell.",
    5: "The first run takes longer because I explore. I save every step I find, so the next runs take minutes."
  };
  var $ = function (s) { return document.querySelector(s); };

  function setType(type) {
    if (!TYPES[type]) type = "web";
    var t = TYPES[type];
    document.querySelectorAll("#type-pick .opt").forEach(function (b) { b.classList.toggle("on", b.dataset.type === type); });
    $("#type-chip").innerHTML = QA.icon(t.icon) + "<span>" + t.label + "</span>";
    $(".by-url").classList.toggle("hide", type !== "web");
    $(".by-file").classList.toggle("hide", type === "web");
    if (t.file) $("#file-kinds").textContent = t.file;
    document.querySelectorAll(".devices").forEach(function (d) { d.classList.toggle("hide", d.dataset.for !== type); });
  }

  function journeys() {
    var chips = document.querySelectorAll("#journeys .jchip");
    var state = $("#j-state");
    if (still) { chips.forEach(function (c) { c.classList.add("in"); }); state.innerHTML = QA.icon("check") + "<span>3 journeys found</span>"; return; }
    chips.forEach(function (c) { c.classList.remove("in"); });
    state.innerHTML = '<span class="ai-orb sm"></span><span class="thinking">Reading your words…</span>';
    chips.forEach(function (c, i) { setTimeout(function () { c.classList.add("in"); }, 900 + i * 280); });
    setTimeout(function () { state.innerHTML = QA.icon("check") + "<span>3 journeys found</span>"; }, 900 + chips.length * 280);
  }

  function plan() {
    var items = document.querySelectorAll("#plan-list li");
    var sum = $("#plan-sum"), status = $("#plan-status");
    function done() { status.innerHTML = QA.icon("check", "ok-ic") + " Done. 24 test cases in 4 groups."; sum.classList.add("in"); }
    if (still) { items.forEach(function (li) { li.classList.add("in"); }); done(); return; }
    items.forEach(function (li) { li.classList.remove("in"); });
    sum.classList.remove("in");
    status.innerHTML = '<span class="thinking">I am writing your test cases…</span>';
    items.forEach(function (li, i) {
      setTimeout(function () {
        li.classList.add("in");
        var cnt = li.querySelector(".cnt"), n = +cnt.dataset.n, k = 0;
        var timer = setInterval(function () { cnt.textContent = ++k; if (k >= n) clearInterval(timer); }, 70);
      }, 500 + i * 700);
    });
    setTimeout(done, 500 + items.length * 700 + 500);
  }

  function show(n) {
    step = n;
    document.querySelectorAll(".step-panel").forEach(function (p) { p.classList.toggle("on", +p.dataset.step === n); });
    document.querySelectorAll("#stepper .st").forEach(function (s) {
      var k = +s.dataset.go;
      s.classList.toggle("done", k < n);
      s.classList.toggle("on", k === n);
      s.querySelector(".n").innerHTML = k < n ? QA.icon("check") : k;
    });
    $("#back").disabled = n === 1;
    $("#next").classList.toggle("hide", n === 5);
    $("#step-of").textContent = "Step " + n + " of 5";
    $("#helper").textContent = HELP[n];
    if (n === 2 && !seen[2]) journeys();
    if (n === 4 && !seen[4]) plan();
    seen[n] = true;
  }

  document.getElementById("type-pick").addEventListener("click", function (e) {
    var b = e.target.closest(".opt");
    if (b) setType(b.dataset.type);
  });
  document.getElementById("journeys").addEventListener("click", function (e) {
    var c = e.target.closest(".jchip");
    if (!c) return;
    if (c.classList.contains("add")) { QA.toast("In the real app you type a new journey here.", "edit"); return; }
    c.classList.toggle("off");
  });
  document.getElementById("stepper").addEventListener("click", function (e) {
    var s = e.target.closest(".st");
    if (s) show(+s.dataset.go);
  });
  $("#next").addEventListener("click", function () { show(Math.min(5, step + 1)); });
  $("#back").addEventListener("click", function () { show(Math.max(1, step - 1)); });
  setType(params.get("type") || "web");
  show(step);
})();
