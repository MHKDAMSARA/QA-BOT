// The splash plays once (about 2.7 s) and then opens the home page. Skip, Enter, Space or Esc go at once.
// ?still or ?stay keeps the splash on screen (for the design pictures).
(function () {
  var el = document.getElementById("splash");
  var stay = /[?&](still|stay)\b/.test(location.search);
  var calm = document.documentElement.classList.contains("still");
  function go() {
    if (el.classList.contains("out")) return;
    el.classList.add("out");
    setTimeout(function () { location.href = "home.html?from=splash"; }, calm ? 0 : 520);
  }
  if (!stay) setTimeout(go, calm ? 900 : 2700);
  document.querySelector(".skip").addEventListener("click", function (e) { e.preventDefault(); go(); });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Enter" || e.key === " " || e.key === "Escape") go();
  });
})();
