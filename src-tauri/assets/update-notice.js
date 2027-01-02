// Injected into the live Odysseus web app via WebviewWindow::eval() to show an
// update prompt. Only src-tauri owns this file; it is never served by the
// Flask backend. It deliberately reuses the app's own `--bg`/`--fg`/`--panel`/
// `--border`/`--red` CSS custom properties (set by static/js/theme.js) so the
// popup automatically matches whatever theme — light, dark, or custom — the
// user currently has selected, without this script knowing about any of them.
(function () {
  if (window.__odysseusUpdate) {
    return;
  }

  var style = document.createElement("style");
  style.id = "odysseus-update-style";
  style.textContent =
    "#odysseus-update-overlay {" +
    "  position: fixed; inset: 0; display: none; place-items: center;" +
    "  background: rgba(0, 0, 0, 0.55); backdrop-filter: blur(2px);" +
    "  z-index: 2147483647;" +
    '  font-family: var(--font-family, "Fira Code", "Segoe UI", sans-serif);' +
    "}" +
    "#odysseus-update-overlay.ody-update-visible { display: grid; }" +
    "#odysseus-update-card {" +
    "  width: min(90vw, 420px); background: var(--panel, #111111);" +
    "  color: var(--fg, #9cdef2); border: 1px solid var(--border, #355a66);" +
    "  border-radius: 14px; box-shadow: 0 18px 44px rgba(0, 0, 0, 0.45);" +
    "  padding: 24px 22px 20px;" +
    "}" +
    "#odysseus-update-card h2 { margin: 0 0 10px; font-size: 1.15rem; color: var(--fg, #9cdef2); }" +
    "#odysseus-update-card p {" +
    "  margin: 0 0 16px; line-height: 1.6; font-size: 0.92rem;" +
    "  color: var(--fg, #9cdef2); opacity: 0.85;" +
    "}" +
    "#odysseus-update-progress-track {" +
    "  display: none; width: 100%; height: 6px; border-radius: 4px;" +
    "  background: var(--border, #355a66); overflow: hidden; margin: 4px 0 16px;" +
    "}" +
    "#odysseus-update-progress-track.ody-update-visible { display: block; }" +
    "#odysseus-update-progress-bar {" +
    "  height: 100%; width: 0%; background: var(--red, #e06c75);" +
    "  border-radius: 4px; transition: width 0.3s ease;" +
    "}" +
    "#odysseus-update-actions { display: flex; justify-content: flex-end; gap: 10px; }" +
    "#odysseus-update-actions button {" +
    "  font-family: inherit; font-size: 0.88rem; padding: 0.6rem 1rem;" +
    "  border-radius: 6px; border: 1px solid var(--border, #355a66);" +
    "  background: transparent; color: var(--fg, #9cdef2); cursor: pointer;" +
    "}" +
    "#odysseus-update-actions button.ody-update-primary {" +
    "  background: var(--red, #e06c75); border-color: var(--red, #e06c75); color: #ffffff;" +
    "}" +
    "#odysseus-update-actions button:hover { opacity: 0.88; }";
  document.head.appendChild(style);

  var overlay = document.createElement("div");
  overlay.id = "odysseus-update-overlay";
  overlay.innerHTML =
    '<div id="odysseus-update-card">' +
    '  <h2 id="odysseus-update-title">Update available</h2>' +
    '  <p id="odysseus-update-message"></p>' +
    '  <div id="odysseus-update-progress-track">' +
    '    <div id="odysseus-update-progress-bar"></div>' +
    "  </div>" +
    '  <div id="odysseus-update-actions">' +
    '    <button id="odysseus-update-secondary" type="button"></button>' +
    '    <button id="odysseus-update-primary" class="ody-update-primary" type="button"></button>' +
    "  </div>" +
    "</div>";
  document.body.appendChild(overlay);

  var els = {
    overlay: overlay,
    title: overlay.querySelector("#odysseus-update-title"),
    message: overlay.querySelector("#odysseus-update-message"),
    track: overlay.querySelector("#odysseus-update-progress-track"),
    bar: overlay.querySelector("#odysseus-update-progress-bar"),
    primary: overlay.querySelector("#odysseus-update-primary"),
    secondary: overlay.querySelector("#odysseus-update-secondary"),
  };

  function show() {
    els.overlay.classList.add("ody-update-visible");
  }

  function hide() {
    els.overlay.classList.remove("ody-update-visible");
  }

  window.__odysseusUpdate = {
    showPrompt: function (commitShort) {
      els.title.textContent = "Update available";
      els.message.textContent =
        "A newer version of Odysseus (" + commitShort + ") is available. Update now?";
      els.track.classList.remove("ody-update-visible");
      els.bar.style.width = "0%";
      els.primary.style.display = "";
      els.primary.textContent = "Update now";
      els.primary.onclick = function () {
        window.__odysseusUpdate.setProgress(0, "Starting the update…");
        location.href = window.__odysseusUpdateStartUrl;
      };
      els.secondary.style.display = "";
      els.secondary.textContent = "Not now";
      els.secondary.onclick = hide;
      show();
    },

    setProgress: function (pct, label) {
      els.title.textContent = "Updating Odysseus…";
      els.message.textContent = label || "";
      els.track.classList.add("ody-update-visible");
      var clamped = Math.max(0, Math.min(100, pct));
      els.bar.style.width = clamped + "%";
      els.primary.style.display = "none";
      els.secondary.style.display = "none";
      show();
    },

    showError: function (message) {
      els.title.textContent = "Update failed";
      els.message.textContent = message;
      els.track.classList.remove("ody-update-visible");
      els.primary.style.display = "none";
      els.secondary.style.display = "";
      els.secondary.textContent = "Close";
      els.secondary.onclick = hide;
      show();
    },

    showRestartPrompt: function () {
      els.title.textContent = "Update installed";
      els.message.textContent =
        "Odysseus was updated successfully. Restart now to apply the changes.";
      els.track.classList.remove("ody-update-visible");
      els.secondary.style.display = "none";
      els.primary.style.display = "";
      els.primary.textContent = "Restart now";
      els.primary.onclick = function () {
        location.href = window.__odysseusUpdateRestartUrl;
      };
      show();
    },
  };
})();
