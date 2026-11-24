// The test case sheet: Excel-like cells (click, arrow keys, double-click or Enter to edit), filters,
// the details drawer, the Excel export preview and "Ask AI for more". ?case=TC-07 opens one case.
(function () {
  var still = document.documentElement.classList.contains("still");
  // id, feature, test case, type, priority, device, expected, result, bug
  var CASES = [
    ["TC-01", "Search", "Search with valid dates", "Positive", "High", "Desktop", "Free rooms are listed", "Passed", ""],
    ["TC-02", "Search", "Check-out before arrival", "Negative", "High", "Desktop", "A clear error is shown", "Passed", ""],
    ["TC-03", "Search", "Search on a phone screen", "Positive", "Medium", "Phone", "The Search button is visible", "Failed", "BUG-6"],
    ["TC-04", "Search", "Stay of 30 nights (the longest)", "Boundary", "Medium", "Desktop", "Rooms are listed", "Passed", ""],
    ["TC-05", "Search", "Stay of 31 nights is refused", "Boundary", "Medium", "Desktop", "“30 nights at most” is shown", "Passed", ""],
    ["TC-06", "Search", "Dates in the past are refused", "Negative", "High", "Tablet", "Past dates cannot be picked", "Passed", ""],
    ["TC-07", "Booking", "Book with an empty email", "Negative", "High", "Phone", "“Email is required” is shown", "Failed", "BUG-7"],
    ["TC-08", "Booking", "Total = nights × price", "Positive", "High", "Desktop", "Total is 2 × $90 = $180", "Passed", ""],
    ["TC-09", "Booking", "Pay with a test card", "Positive", "High", "Phone", "A booking number is shown", "Blocked", "BUG-7"],
    ["TC-10", "Booking", "Name with 1 letter", "Boundary", "Low", "Tablet", "The name is accepted", "Passed", ""],
    ["TC-11", "Booking", "Name with 80 letters", "Boundary", "Low", "Tablet", "The name is accepted and fits", "Passed", ""],
    ["TC-12", "Booking", "Card number with letters", "Negative", "High", "Desktop", "The card is refused", "Passed", ""],
    ["TC-13", "Booking", "Expired test card", "Negative", "High", "Tablet", "“The card has expired” is shown", "Passed", ""],
    ["TC-14", "Booking", "Booking number is shown", "Positive", "High", "Phone", "A number like HB-1234 is shown", "Passed", ""],
    ["TC-15", "Booking", "Two guests in one room", "Positive", "Medium", "Phone", "The booking shows 2 guests", "Passed", ""],
    ["TC-16", "Cancel", "Cancel with the booking number", "Positive", "High", "Desktop", "The status is “Cancelled”", "Passed", ""],
    ["TC-17", "Cancel", "Cancel with a wrong number", "Negative", "Medium", "Tablet", "“No booking found” is shown", "Passed", ""],
    ["TC-18", "Cancel", "Cancel the same booking twice", "Negative", "Medium", "Tablet", "“Already cancelled” is shown", "Passed", ""],
    ["TC-19", "Cancel", "Cancel on the arrival day", "Boundary", "Low", "Phone", "The late-cancel rule is shown", "Passed", ""],
    ["TC-20", "Look and feel", "Home page on a phone", "Positive", "Medium", "Phone", "Nothing is wider than the screen", "Passed", ""],
    ["TC-21", "Look and feel", "Room photos on a tablet", "Positive", "Low", "Tablet", "Photos fit the screen", "Failed", "BUG-5"],
    ["TC-22", "Look and feel", "Book with the keyboard only", "Positive", "Medium", "Tablet", "Every field can be reached", "Passed", ""],
    ["TC-23", "Look and feel", "Images have text for screen readers", "Positive", "Low", "Phone", "Every image has alt text", "Passed", ""],
    ["TC-24", "Look and feel", "Page loads in under 3 seconds", "Positive", "Low", "Desktop", "It loads in under 3 s", "Passed", ""]
  ];
  var DETAIL = {
    "TC-03": { before: "Phone screen, 390 × 844", steps: ["Open the home page", "Tap the arrival date", "Pick 12 Dec and 14 Dec", "Look for the Search button"], data: "12 Dec to 14 Dec, 2 guests", actual: "The date picker stays open and covers the Search button. It cannot be tapped." },
    "TC-07": { before: "The room “Sea View” is free on 12 to 14 Dec", steps: ["Open the room “Sea View”", "Click “Book now”", "Type “Test Guest” in Name", "Leave Email empty", "Click “Confirm booking”"], data: "Name = Test Guest, Email = (empty)", actual: "“Booking HB-1043 confirmed” was shown. A booking was made without an email." },
    "TC-09": { before: "A booking form with a name and an email", steps: ["Fill the form", "Type the test card 4242 4242 4242 4242", "Click “Pay”"], data: "Test card, 12/29, 123", actual: "Not run. On a phone the form is blocked by BUG-7." },
    "TC-21": { before: "Tablet screen, 820 × 1180", steps: ["Open the room “Sea View”", "Look at the photo gallery"], data: "-", actual: "The right side of the photo is cut off by 64 px." },
    "TC-08": { before: "The room “Sea View” costs $90 a night", steps: ["Open the room “Sea View”", "Pick 12 Dec to 14 Dec", "Click “Book now”", "Read the total"], data: "2 nights × $90", actual: "The total is $180, as expected." }
  };
  var TOTAL = { Passed: "good", Failed: "critical", Blocked: "" };
  var RICON = { Passed: "check", Failed: "x", Blocked: "blocked" };
  var tbody = document.querySelector("#sheet tbody");
  var drawer = document.getElementById("drawer");
  var feature = "", onlyProblems = false, query = "";
  var sel = { r: 0, c: 3 };
  var EDITABLE = [3, 7];

  function chip(result) {
    return '<span class="chip ' + TOTAL[result] + '">' + QA.icon(RICON[result]) + result + "</span>";
  }
  function prio(p) { return '<span class="prio p-' + p.toLowerCase() + '">' + p + "</span>"; }
  function render() {
    tbody.innerHTML = CASES.map(function (c, i) {
      var hidden = (feature && c[1] !== feature) || (onlyProblems && c[7] === "Passed") ||
        (query && (c.join(" ").toLowerCase().indexOf(query) < 0));
      return '<tr data-i="' + i + '"' + (hidden ? ' class="hide"' : "") + ">" +
        '<td class="rn">' + (i + 1) + '</td><td class="id">' + c[0] + "</td><td>" + QA.esc(c[1]) + '</td><td class="wide">' + QA.esc(c[2]) +
        '</td><td><span class="type t-' + c[3].toLowerCase() + '">' + c[3] + "</span></td><td>" + prio(c[4]) + "</td><td>" + QA.icon(c[5] === "Phone" ? "phone" : c[5] === "Tablet" ? "tablet" : "laptop", "dev-ic") + c[5] +
        '</td><td class="wide">' + QA.esc(c[6]) + "</td><td>" + chip(c[7]) + "</td><td>" + (c[8] ? '<a class="id-tag" href="bug.html">' + c[8] + "</a>" : '<span class="faint">-</span>') + "</td></tr>";
    }).join("");
    mark();
  }
  function cell(r, c) { var row = tbody.querySelector('tr[data-i="' + r + '"]'); return row ? row.children[c] : null; }
  function mark() {
    tbody.querySelectorAll("td.sel").forEach(function (td) { td.classList.remove("sel"); });
    tbody.querySelectorAll("tr.picked").forEach(function (tr) { tr.classList.remove("picked"); });
    var td = cell(sel.r, sel.c);
    if (td) { td.classList.add("sel"); td.parentElement.classList.add("picked"); }
  }
  function details(i) {
    var c = CASES[i], d = DETAIL[c[0]] || { before: "The site is open on a " + c[5].toLowerCase() + " screen", steps: ["Open the page", c[2], "Check: " + c[6]], data: "-", actual: c[7] === "Passed" ? "As expected." : "-" };
    drawer.innerHTML =
      '<div class="card-head"><span class="id-tag big">' + c[0] + '</span><button class="btn btn-ghost btn-sm btn-icon" data-close aria-label="Close">' + QA.icon("x") + "</button></div>" +
      "<h2>" + QA.esc(c[2]) + "</h2>" +
      '<div class="row wrapping d-chips"><span class="chip info">' + QA.esc(c[1]) + '</span><span class="chip outline">' + c[3] + '</span><span class="chip outline">' + c[4] + " priority</span>" +
      '<span class="chip outline">' + c[5] + "</span></div>" +
      '<dl class="d-list"><div><dt>Before</dt><dd>' + QA.esc(d.before) + "</dd></div>" +
      "<div><dt>Steps</dt><dd><ol>" + d.steps.map(function (s) { return "<li>" + QA.esc(s) + "</li>"; }).join("") + "</ol></dd></div>" +
      "<div><dt>Test data</dt><dd>" + QA.esc(d.data) + "</dd></div>" +
      "<div><dt>Expected</dt><dd>" + QA.esc(c[6]) + "</dd></div>" +
      '<div><dt>Actual</dt><dd class="' + (c[7] === "Failed" ? "bad" : "") + '">' + QA.esc(d.actual) + "</dd></div>" +
      "<div><dt>Result</dt><dd>" + chip(c[7]) + (c[8] ? ' <a class="id-tag" href="bug.html">' + c[8] + "</a>" : "") + "</dd></div></dl>" +
      '<div class="d-hist"><span class="eyebrow">Last runs</span><div class="row"><span class="chip good">run 10 ✓</span><span class="chip good">run 11 ✓</span>' + (c[7] === "Passed" ? '<span class="chip good">run 12 ✓</span>' : '<span class="chip ' + TOTAL[c[7]] + '">run 12 ' + (c[7] === "Failed" ? "✗" : "⊘") + "</span>") + "</div></div>" +
      '<div class="row wrapping"><a class="btn btn-primary" href="live.html">' + QA.icon("play") + 'Run this case</a><button class="btn btn-ghost" data-toast="The AI will use your change in the next run." data-toast-icon="edit">' + QA.icon("edit") + "Edit</button></div>";
    drawer.classList.add("on");
  }
  function edit(td) {
    if (!td || EDITABLE.indexOf(td.cellIndex) < 0) { QA.toast("This column is set by the run. Double-click a test case or an expected result to edit.", "help"); return; }
    td.contentEditable = "true";
    td.focus();
    var range = document.createRange(); range.selectNodeContents(td); range.collapse(false);
    var s = window.getSelection(); s.removeAllRanges(); s.addRange(range);
    td.addEventListener("blur", function done() {
      td.removeEventListener("blur", done);
      td.contentEditable = "false";
      var i = +td.parentElement.dataset.i;
      CASES[i][td.cellIndex - 1] = td.textContent.trim();
      QA.toast("Saved " + CASES[i][0] + ".", "check");
    });
  }

  tbody.addEventListener("click", function (e) {
    var td = e.target.closest("td");
    if (!td || e.target.closest("a")) return;
    sel = { r: +td.parentElement.dataset.i, c: Math.max(1, td.cellIndex) };
    mark();
    if (td.cellIndex <= 1) details(sel.r);
  });
  tbody.addEventListener("dblclick", function (e) { edit(e.target.closest("td")); });
  document.addEventListener("keydown", function (e) {
    if (document.activeElement && document.activeElement.isContentEditable) {
      if (e.key === "Enter" || e.key === "Escape") { e.preventDefault(); document.activeElement.blur(); }
      return;
    }
    if (e.target.closest("input, textarea") || document.querySelector(".modal.on")) return;
    var moves = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1] };
    if (moves[e.key]) {
      e.preventDefault();
      var visible = [].map.call(tbody.querySelectorAll("tr:not(.hide)"), function (tr) { return +tr.dataset.i; });
      var at = visible.indexOf(sel.r) + moves[e.key][0];
      if (at >= 0 && at < visible.length) sel.r = visible[at];
      sel.c = Math.min(9, Math.max(1, sel.c + moves[e.key][1]));
      mark();
      var td = cell(sel.r, sel.c);
      if (td) td.scrollIntoView({ block: "nearest", inline: "nearest" });
    } else if (e.key === "Enter") { e.preventDefault(); if (sel.c <= 1) details(sel.r); else edit(cell(sel.r, sel.c)); }
  });
  document.getElementById("feature-seg").addEventListener("pick", function (e) { feature = e.detail; render(); });
  document.getElementById("failed-only").addEventListener("flip", function (e) { onlyProblems = e.target.classList.contains("on"); render(); });
  document.getElementById("find").addEventListener("input", function (e) { query = e.target.value.trim().toLowerCase(); render(); });

  // the Excel export preview
  var BOOK = {
    summary: [["", "A", "B"], ["1", "Project", "Demo Hotel"], ["2", "Run", "12 · 24 Nov 2026 · 10:06 to 10:24"], ["3", "Test cases", "24"], ["4", "Passed", "20"], ["5", "Failed", "3"], ["6", "Blocked", "1"], ["7", "Pass rate", "83%"], ["8", "Open bugs", "3 (1 high, 1 medium, 1 low)"], ["9", "Verdict", "Not ready: 1 high bug is open"]],
    cases: [["", "A", "B", "C", "D", "E"], ["1", "ID", "Feature", "Test case", "Type", "Priority"]].concat(CASES.slice(0, 7).map(function (c, i) { return [String(i + 2), c[0], c[1], c[2], c[3], c[4]]; })).concat([["…", "17 more rows", "", "", "", ""]]),
    run: [["", "A", "B", "C", "D", "E"], ["1", "ID", "Device", "Result", "Time", "Bug"], ["2", "TC-01", "Desktop", "Passed", "38 s", "-"], ["3", "TC-02", "Desktop", "Passed", "41 s", "-"], ["4", "TC-03", "Phone", "Failed", "52 s", "BUG-6"], ["5", "TC-07", "Phone", "Failed", "1 min 04 s", "BUG-7"], ["6", "TC-09", "Phone", "Blocked", "-", "BUG-7"], ["7", "TC-21", "Tablet", "Failed", "47 s", "BUG-5"], ["…", "18 more rows", "", "", "", ""]],
    bugs: [["", "A", "B", "C", "D", "E"], ["1", "Bug", "Severity", "Title", "Test case", "Status"], ["2", "BUG-7", "High", "A booking is made with no email", "TC-07", "New"], ["3", "BUG-6", "Medium", "Date picker hides the Search button", "TC-03", "Confirmed"], ["4", "BUG-5", "Low", "Room photo is cut off on a tablet", "TC-21", "Retest"]]
  };
  function book(name) {
    var rows = BOOK[name];
    document.getElementById("xl-grid").innerHTML = "<table>" + rows.map(function (r, i) {
      return "<tr>" + r.map(function (v, j) {
        var tag = i === 0 || j === 0 ? "th" : "td";
        var cls = i === 1 && name !== "summary" ? ' class="hd"' : /^(Passed|Failed|Blocked)$/.test(v) ? ' class="r-' + v.toLowerCase() + '"' : "";
        return "<" + tag + cls + ">" + QA.esc(v) + "</" + tag + ">";
      }).join("") + "</tr>";
    }).join("") + "</table>";
    document.querySelectorAll("#xl-tabs button").forEach(function (b) { b.classList.toggle("on", b.dataset.sheet === name); });
  }
  document.getElementById("xl-tabs").addEventListener("click", function (e) { var b = e.target.closest("button"); if (b) book(b.dataset.sheet); });
  document.getElementById("add-more").addEventListener("click", function () {
    var add = [["TC-25", "Booking", "Two people book the last room at once", "Negative", "High", "Desktop", "Only one booking wins", "Not run", ""],
      ["TC-26", "Booking", "Email with spaces around it", "Boundary", "Low", "Phone", "The spaces are removed", "Not run", ""],
      ["TC-27", "Cancel", "Cancel a booking from a phone", "Positive", "Medium", "Phone", "The status is “Cancelled”", "Not run", ""]];
    TOTAL["Not run"] = "info"; RICON["Not run"] = "clock";
    CASES = CASES.concat(add);
    render();
    [24, 25, 26].forEach(function (i) { var tr = tbody.querySelector('tr[data-i="' + i + '"]'); if (tr) tr.classList.add("flash"); });
    var last = tbody.querySelector('tr[data-i="26"]'); if (last) last.scrollIntoView({ block: "nearest" });
    QA.toast("3 test cases were added: TC-25 to TC-27.", "sparkle");
  });

  render();
  book("summary");
  var want = new URLSearchParams(location.search).get("case");
  if (want) { var at = CASES.findIndex(function (c) { return c[0] === want; }); if (at >= 0) { sel = { r: at, c: 1 }; mark(); details(at); } }
  if (still && !want) { sel = { r: 6, c: 3 }; mark(); }
})();
