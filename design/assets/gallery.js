// The design review page: one card per screen (pictures in shots/), and "Phone view" in a phone frame.
(function () {
  var SCREENS = [
    ["splash", "Splash", "The animated first screen. After about 3 seconds it opens the home page."],
    ["home", "Home", "“What do you want to test today?” Web, mobile, desktop or tablet."],
    ["new-test", "New test", "Five steps: the app, what it does, the devices, the test plan, start."],
    ["test-cases", "Test cases", "A sheet like Excel. Edit cells, import your own Excel, export the run."],
    ["live", "Live test", "Watch the AI test the app on a phone, tablet or desktop, step by step."],
    ["results", "Results", "Pass rate, results by feature and device, the verdict and an AI summary."],
    ["bug", "Bug report", "Steps, expected and actual, a picture of every step, logs and the likely fix."],
    ["bugs", "Bug board", "New, confirmed, fixed, retest and closed. Drag a card to change its status."],
    ["reports", "Reports", "A PDF test summary report, and an Excel file with four sheets."],
    ["lab", "Test lab", "The test machines on the VPS, all in Docker, with their state."],
    ["projects", "Projects", "Every app that is tested, with its last run and its schedule."],
    ["style", "Colours, type and parts", "The design system: colours, status colours, type, buttons, icons, motion."]
  ];
  document.getElementById("shots").innerHTML = SCREENS.map(function (s, i) {
    return '<article class="card lift shot" data-reveal>' +
      '<a class="shot-view" href="' + s[0] + '.html"><img class="d" src="shots/' + s[0] + '-desktop.jpg" alt="' + s[1] + ', desktop" loading="lazy">' +
      '<img class="p" src="shots/' + s[0] + '-phone.jpg" alt="' + s[1] + ', phone" loading="lazy"></a>' +
      '<div class="row between"><h3><span class="n">' + (i + 1) + "</span>" + s[1] + "</h3>" +
      '<button class="btn btn-ghost btn-sm" type="button" data-phone="' + s[0] + '.html">' + QA.icon("phone") + "Phone view</button></div>" +
      '<p class="faint small">' + s[2] + "</p></article>";
  }).join("");
  var modal = document.getElementById("pv"), frame = document.getElementById("pv-frame");
  document.addEventListener("click", function (e) {
    var b = e.target.closest("[data-phone]");
    if (!b) return;
    frame.src = b.dataset.phone + (b.dataset.phone === "splash.html" ? "?stay" : "");
    document.getElementById("pv-open").href = b.dataset.phone;
    modal.classList.add("on");
  });
  document.getElementById("review-brand").insertAdjacentHTML("afterbegin", QA.logo);
  var sw = document.getElementById("motion-switch");
  var moving = !document.documentElement.classList.contains("still");
  sw.classList.toggle("on", moving);
  sw.setAttribute("aria-checked", String(moving));
  sw.addEventListener("flip", function () { QA.setMotion(sw.classList.contains("on") ? "on" : "off"); });
})();
