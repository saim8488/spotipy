// Small progressive enhancements. The site is fully readable without this file.

(function () {
  "use strict";

  // Keep the copyright year current.
  document.querySelectorAll("[data-year]").forEach(function (node) {
    node.textContent = String(new Date().getFullYear());
  });

  // Copy-to-clipboard for command blocks.
  document.querySelectorAll(".copy-btn").forEach(function (button) {
    button.addEventListener("click", function () {
      var targetId = button.getAttribute("data-copy");
      var target = targetId ? document.getElementById(targetId) : null;
      if (!target) return;
      var text = target.innerText.replace(/\s+$/, "");

      function done() {
        button.textContent = "Copied";
        button.setAttribute("data-copied", "true");
        window.setTimeout(function () {
          button.textContent = "Copy";
          button.removeAttribute("data-copied");
        }, 1600);
      }

      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, function () {});
        return;
      }

      // Fallback for older browsers or non-HTTPS previews.
      var area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.left = "-9999px";
      document.body.appendChild(area);
      area.select();
      try {
        document.execCommand("copy");
        done();
      } catch (error) {
        // Nothing useful to do; leave the text selected for manual copying.
      }
      document.body.removeChild(area);
    });
  });
})();
