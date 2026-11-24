// The lab meters move a little, like a real server. The colour of a meter shows how full it is.
(function () {
  if (document.documentElement.classList.contains("still")) return;
  var cpu = 48, ram = 9.1;
  function level(meter, pct) {
    meter.classList.toggle("warn", pct >= 70 && pct < 90);
    meter.classList.toggle("bad", pct >= 90);
    meter.style.setProperty("--v", pct);
  }
  setInterval(function () {
    cpu = Math.max(32, Math.min(76, cpu + (Math.random() - 0.5) * 14));
    ram = Math.max(8.6, Math.min(9.8, ram + (Math.random() - 0.5) * 0.3));
    document.getElementById("g-cpu").textContent = Math.round(cpu) + "%";
    document.getElementById("g-ram").textContent = ram.toFixed(1) + " of 16 GB";
    level(document.getElementById("m-cpu"), cpu);
    level(document.getElementById("m-ram"), ram / 16 * 100);
  }, 1600);
})();
