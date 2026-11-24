// The bug board: drag a card to another column to change its status; Board or List view.
(function () {
  var board = document.getElementById("board");
  var dragged = null;
  function counts() {
    board.querySelectorAll(".col").forEach(function (col) {
      var n = col.querySelectorAll(".kcard").length;
      col.querySelector(".count").textContent = n;
      var empty = col.querySelector(".col-empty");
      if (empty) empty.classList.toggle("hide", n > 0);
    });
  }
  board.addEventListener("dragstart", function (e) {
    dragged = e.target.closest(".kcard");
    if (!dragged) return;
    dragged.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", dragged.dataset.id);
  });
  board.addEventListener("dragend", function () {
    if (dragged) dragged.classList.remove("dragging");
    board.querySelectorAll(".col.over").forEach(function (c) { c.classList.remove("over"); });
  });
  board.addEventListener("dragover", function (e) {
    var col = e.target.closest(".col");
    if (!col || !dragged) return;
    e.preventDefault();
    board.querySelectorAll(".col.over").forEach(function (c) { if (c !== col) c.classList.remove("over"); });
    col.classList.add("over");
  });
  board.addEventListener("drop", function (e) {
    var col = e.target.closest(".col");
    if (!col || !dragged) return;
    e.preventDefault();
    col.classList.remove("over");
    var from = dragged.closest(".col");
    if (from === col) return;
    var head = col.querySelector("h3");
    head.insertAdjacentElement("afterend", dragged);
    dragged.classList.toggle("closed", col.dataset.status === "Closed");
    counts();
    QA.toast(dragged.dataset.id + " moved to “" + col.dataset.status + "”." + (col.dataset.status === "Retest" ? " The AI retests it in the next run." : ""), "board");
  });
  document.getElementById("view-seg").addEventListener("pick", function (e) {
    board.classList.toggle("hide", e.detail === "list");
    document.getElementById("board-list").classList.toggle("on", e.detail === "list");
  });
  counts();
})();
