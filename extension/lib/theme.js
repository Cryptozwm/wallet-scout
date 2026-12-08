(function () {
  "use strict";
  var t = "system";
  try { t = localStorage.getItem("wl-theme") || "system"; } catch (_) {  }
  if (t === "light" || t === "dark") document.documentElement.setAttribute("data-theme", t);
})();
