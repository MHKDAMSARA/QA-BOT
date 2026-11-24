// The live testing room. A scripted replay of what the real AI loop does:
// look at the screen, pick one action, do it, check the result, and write a bug when a check fails.
(function () {
  var still = document.documentElement.classList.contains("still");
  var $ = function (s) { return document.querySelector(s); };
  var device = $("#device"), screen = $("#screen"), pointer = $("#pointer");
  var feed = $("#feed"), feedBox = $("#feed-box"), stepsEl = $("#steps");
  var START = { passed: 11, failed: 2, blocked: 0, running: 1, waiting: 10 };
  var counts = {}, paused = false, stopped = false, vision = false, target = null, elapsed = 6 * 60 + 41;
  var LABELS = { desktop: "desktop 1366 × 900", tablet: "tablet 820 × 1180", phone: "phone 390 × 844" };
  var KIND = { look: ["eye", ""], click: ["cursor", ""], type: ["keyboard", ""], think: ["sparkle", "ai"], check: ["search", ""], pass: ["check", "good"], fail: ["x", "critical"], bug: ["bug", "critical"], blocked: ["blocked", ""] };
  var QUEUE = [["TC-08", "Total = nights × price"], ["TC-09", "Pay with a test card"], ["TC-10", "Name with 1 letter"], ["TC-11", "Name with 80 letters"]];
  var BUGS = [["BUG-6", "Medium", "serious", "Date picker hides the Search button", "TC-03 · phone"], ["BUG-5", "Low", "warning", "Room photo is cut off", "TC-21 · tablet"]];

  function fmt(s) { return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0"); }
  function sleep(ms) {
    return new Promise(function (res) {
      var left = ms;
      (function tick() { if (stopped) return; if (!paused) left -= 100; if (left <= 0) res(); else setTimeout(tick, 100); })();
    });
  }
  function update() {
    ["passed", "failed", "blocked", "running", "waiting"].forEach(function (k) { $("#c-" + k).textContent = counts[k]; });
    var done = counts.passed + counts.failed + counts.blocked;
    $("#done-n").textContent = done + counts.running;
    $("#progress").style.width = ((done + counts.running * 0.5) / 24 * 100) + "%";
  }
  function say(kind, html) {
    var k = KIND[kind];
    var li = document.createElement("li");
    li.innerHTML = '<span class="bubble ' + k[1] + '">' + QA.icon(k[0]) + '</span><span class="txt">' + html + "</span><time>" + fmt(elapsed) + "</time>";
    feed.appendChild(li);
    while (feed.children.length > 7) feed.removeChild(feed.firstChild);
    feedBox.scrollTop = feedBox.scrollHeight;
  }
  function setCase(id, title, kind, steps) {
    $("#case-id").textContent = id;
    $("#case-title").textContent = title;
    $("#case-kind").textContent = kind;
    stepsEl.innerHTML = steps.map(function (s, i) { return '<li><span class="s">' + (i + 1) + "</span><span>" + s + "</span></li>"; }).join("");
  }
  function setStep(i, state) {
    var li = stepsEl.children[i];
    if (!li) return;
    li.className = state;
    var icon = { ok: "check", fail: "x", blocked: "blocked" }[state];
    li.querySelector(".s").innerHTML = icon ? QA.icon(icon) : state === "run" ? "" : i + 1;
  }
  function queue(from) {
    $("#queue").innerHTML = QUEUE.slice(from, from + 3).map(function (q) {
      return '<li><span class="id-tag">' + q[0] + "</span><span>" + q[1] + '</span><span class="chip outline">waiting</span></li>';
    }).join("");
  }
  function bugCard(b, fresh) {
    var div = document.createElement("div");
    div.className = "bug-pop" + (fresh ? " fresh" : " old");
    div.innerHTML = '<div class="row between"><span class="row"><span class="id-tag">' + b[0] + '</span><span class="chip ' + b[2] + '"><i class="dot ' + b[2] + '"></i>' + b[1] + '</span></span><span class="faint small">' + b[4] + "</span></div>" +
      '<a class="bug-t" href="bug.html">' + b[3] + "</a>";
    var box = $("#bugs");
    box.insertBefore(div, box.firstChild);
  }
  function show(name) {
    document.querySelectorAll(".h-screen").forEach(function (s) { s.classList.toggle("on", s.id === "h-" + name); });
    drawVision();
  }
  function place(el) {
    var r = el.getBoundingClientRect(), s = screen.getBoundingClientRect();
    return { x: r.left - s.left + r.width / 2, y: r.top - s.top + r.height / 2, r: r, s: s };
  }
  function moveTo(el) {
    target = el;
    var p = place(el);
    pointer.style.transform = "translate(" + p.x + "px," + p.y + "px)";
    pointer.style.opacity = 1;
  }
  function click(el) {
    pointer.classList.remove("click"); void pointer.offsetWidth; pointer.classList.add("click");
    el.classList.add("pressed");
    setTimeout(function () { el.classList.remove("pressed"); }, 220);
  }
  async function type(el, text) {
    var v = el.querySelector(".v");
    v.textContent = "";
    el.classList.add("focus");
    for (var i = 0; i < text.length; i++) { v.textContent += text[i]; await sleep(75); }
    el.classList.remove("focus");
  }
  function clearForm() { document.querySelectorAll(".h-input .v").forEach(function (v) { v.textContent = ""; }); }
  function drawVision() {
    screen.querySelectorAll(".ai-box").forEach(function (b) { b.remove(); });
    if (!vision) return;
    var on = screen.querySelector(".h-screen.on");
    on.querySelectorAll("[data-ai]").forEach(function (el, i) {
      var p = place(el);
      var box = document.createElement("span");
      box.className = "ai-box";
      box.style.left = (p.r.left - p.s.left - 3) + "px";
      box.style.top = (p.r.top - p.s.top - 3) + "px";
      box.style.width = (p.r.width + 6) + "px";
      box.style.height = (p.r.height + 6) + "px";
      box.innerHTML = "<b>" + (i + 1) + "</b>";
      box.title = el.dataset.ai;
      screen.appendChild(box);
    });
  }
  function seen() {
    var on = screen.querySelector(".h-screen.on");
    var n = { button: 0, field: 0, image: 0 };
    on.querySelectorAll("[data-ai]").forEach(function (el) { n[el.dataset.ai]++; });
    return [n.field && n.field + (n.field > 1 ? " fields" : " field"), n.button && n.button + (n.button > 1 ? " buttons" : " button"), n.image && n.image + " picture"].filter(Boolean).join(", ");
  }

  async function tc07() {
    setCase("TC-07", "Book with an empty email", "Negative", ["Open the room “Sea View”", "Click “Book now”", "Type “Test Guest” in Name", "Leave Email empty, click “Confirm booking”", "Check that “Email is required” is shown"]);
    queue(0); show("room"); clearForm();
    setStep(0, "run"); say("look", "Opening the room page <b>Sea View</b>"); await sleep(1300); setStep(0, "ok");
    setStep(1, "run"); say("look", "Looking at the screen: <b>" + seen() + "</b>"); await sleep(1400);
    var book = $("#h-book"); moveTo(book); say("click", "Clicking <b>Book now</b> (number 2 on the screen)"); await sleep(1000);
    click(book); await sleep(350); show("form"); setStep(1, "ok"); await sleep(500);
    setStep(2, "run"); var name = $("#h-name"); moveTo(name); await sleep(900); click(name);
    say("type", "Typing <b>Test Guest</b> into <b>Name</b>"); await type(name, "Test Guest"); setStep(2, "ok"); await sleep(400);
    setStep(3, "run"); moveTo($("#h-email")); say("think", "Leaving <b>Email</b> empty on purpose. This is a negative test."); await sleep(1500);
    var confirm = $("#h-confirm"); moveTo(confirm); say("click", "Clicking <b>Confirm booking</b>"); await sleep(1000);
    click(confirm); await sleep(400); show("done"); setStep(3, "ok"); await sleep(600);
    setStep(4, "run"); moveTo($("#h-ref")); say("check", "Looking for the message <b>“Email is required”</b>…"); await sleep(1700);
    say("fail", "Not found. The page says <b>Booking HB-1043 confirmed</b>."); setStep(4, "fail"); await sleep(1200);
    say("think", "Running it again, to be sure it is not a flaky result…"); await sleep(1700);
    say("bug", "Same result. I wrote <b>BUG-7</b> with the steps and 5 pictures.");
    bugCard(["BUG-7", "High", "critical", "A booking is made with no email", "TC-07 · phone"], true);
    QA.toast("Bug found: BUG-7, a booking is made with no email.", "bug");
    counts.failed++; counts.running = 0; update(); await sleep(2600);
  }
  async function tc08() {
    setCase("TC-08", "Total = nights × price", "Positive", ["Open the room “Sea View”", "Read the price for one night", "Click “Book now”", "Check the total: 2 × $90 = $180"]);
    queue(1); counts.running = 1; counts.waiting--; update(); show("room"); clearForm();
    setStep(0, "run"); say("look", "Opening the room page <b>Sea View</b>"); await sleep(1100); setStep(0, "ok");
    setStep(1, "run"); moveTo($("#h-price")); say("look", "The price is <b>$90</b> a night, for <b>2 nights</b>"); await sleep(1400); setStep(1, "ok");
    setStep(2, "run"); var book = $("#h-book"); moveTo(book); await sleep(900); click(book); say("click", "Clicking <b>Book now</b>"); await sleep(400); show("form"); setStep(2, "ok");
    setStep(3, "run"); moveTo($("#h-total")); say("check", "Checking the total: 2 × $90 = <b>$180</b>"); await sleep(1500);
    say("pass", "The total is <b>$180</b>. Passed."); setStep(3, "ok");
    counts.passed++; counts.running = 0; update(); await sleep(1500);
  }
  async function tc09() {
    setCase("TC-09", "Pay with a test card", "Positive", ["Fill the booking form", "Pay with the test card", "Check the booking number"]);
    queue(2); counts.running = 1; counts.waiting--; update();
    say("think", "TC-09 needs the booking form, and on a phone that form is broken by <b>BUG-7</b>."); await sleep(1800);
    [0, 1, 2].forEach(function (i) { setStep(i, "blocked"); });
    say("blocked", "Marked as <b>Blocked</b>. I will run it again when BUG-7 is fixed.");
    counts.blocked++; counts.running = 0; update(); await sleep(2600);
  }
  function reset() {
    counts = Object.assign({}, START); update();
    feed.innerHTML = ""; $("#bugs").innerHTML = "";
    BUGS.slice().reverse().forEach(function (b) { bugCard(b, false); });
    pointer.style.opacity = 0;
  }
  async function loop() {
    while (!stopped) {
      reset();
      await tc07(); await tc08(); await tc09();
      say("think", "This demo replays now. In a real run I go on with the other tests."); await sleep(3000);
    }
  }

  function frozen() {
    counts = Object.assign({}, START); update();
    BUGS.slice().reverse().forEach(function (b) { bugCard(b, false); });
    setCase("TC-07", "Book with an empty email", "Negative", ["Open the room “Sea View”", "Click “Book now”", "Type “Test Guest” in Name", "Leave Email empty, click “Confirm booking”", "Check that “Email is required” is shown"]);
    [0, 1, 2].forEach(function (i) { setStep(i, "ok"); }); setStep(3, "run");
    queue(0); show("form"); $("#h-name .v").textContent = "Test Guest";
    vision = true; $("#vision").classList.add("on"); drawVision();
    moveTo($("#h-confirm"));
    say("look", "Opening the room page <b>Sea View</b>");
    say("click", "Clicking <b>Book now</b> (number 2 on the screen)");
    say("type", "Typing <b>Test Guest</b> into <b>Name</b>");
    say("think", "Leaving <b>Email</b> empty on purpose. This is a negative test.");
    say("click", "Clicking <b>Confirm booking</b>");
  }

  $("#dev-seg").addEventListener("pick", function (e) {
    var dev = e.detail;
    device.className = "device " + dev;
    $("#dev-label").textContent = LABELS[dev];
    setTimeout(function () { if (target) moveTo(target); drawVision(); }, 60);
  });
  $("#vision").addEventListener("flip", function () { vision = $("#vision").classList.contains("on"); drawVision(); });
  $("#pause").addEventListener("click", function () {
    paused = !paused;
    this.innerHTML = QA.icon(paused ? "play" : "pause") + "<span>" + (paused ? "Resume" : "Pause") + "</span>";
    $("#live-tag").classList.toggle("paused", paused);
    $("#live-tag span").textContent = paused ? "PAUSED" : "LIVE";
  });
  $("#stop").addEventListener("click", function () {
    stopped = true;
    $("#live-tag").classList.add("paused");
    $("#live-tag span").textContent = "STOPPED";
    $("#pause").disabled = true;
    QA.toast("The run was stopped. 14 results are saved.", "stop");
  });
  window.addEventListener("resize", function () { if (target) moveTo(target); drawVision(); });

  if (still) { frozen(); return; }
  setInterval(function () { if (!paused && !stopped) { elapsed++; $("#elapsed").textContent = fmt(elapsed); } }, 1000);
  loop();
})();
