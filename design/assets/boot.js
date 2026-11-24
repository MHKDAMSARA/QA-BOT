// Runs first, before the page is drawn. It decides if the page moves:
// - ?still turns every animation off (used for the design pictures);
// - when the computer asks for less motion, motion is off, unless the viewer turned it on;
// - the viewer's choice ("Animations" switch, or ?motion) is kept in this browser.
(function () {
  var root = document.documentElement;
  root.classList.add("js");
  var choice = null;
  try { choice = localStorage.getItem("qa-motion"); } catch (e) { choice = null; }
  var still = /[?&]still\b/.test(location.search);
  if (!still && /[?&]motion\b/.test(location.search)) {
    choice = "on";
    try { localStorage.setItem("qa-motion", "on"); } catch (e) { /* the choice is only for this page */ }
  }
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (choice === "on" && !still) root.classList.add("motion");
  if (still || choice === "off" || (reduce && choice !== "on")) root.classList.add("still");
  if (reduce && !choice && !still) root.classList.add("motion-asked-off");
})();
