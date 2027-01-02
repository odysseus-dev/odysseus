// Add a worker session to Odysseus's lazy Browser window. The Web browser
// never fetches a private address. Only the authenticated local viewer is framed.
(() => {
  function target(text) {
    const id = /^worker:\/\/([a-f0-9]{24})\/?$/i.exec(text);
    if (id) return {id: id[1].toLowerCase()};
    const app = /^(?:http:\/\/)?app\.test(?::([1-9][0-9]{0,4}))?\/?$/i.exec(text);
    if (app && Number(app[1] || 80) <= 65535) return {port: Number(app[1] || 80)};
    return null;
  }

  function mount(signal) {
    const modal = document.getElementById("live-browser-modal");
    const shell = modal?.querySelector(".lb-shell");
    const actions = shell?.querySelector(".lb-head-actions");
    const input = shell?.querySelector(".lb-url");
    if (!actions || !input || shell.querySelector(".aw-modes")) return;
    const modes = document.createElement("div");
    modes.className = "aw-modes";
    modes.setAttribute("role", "group");
    modes.setAttribute("aria-label", "Browser mode");
    const web = document.createElement("button");
    const workers = document.createElement("button");
    web.type = workers.type = "button";
    web.textContent = "Web";
    workers.textContent = "Worker apps";
    workers.title = "View and use the browser inside a running worker";
    modes.append(web, workers);
    actions.before(modes);

    const surface = document.createElement("div");
    surface.className = "aw-surface";
    shell.append(surface);
    const status = document.createElement("div");
    status.setAttribute("role", "status");
    let frame, revision = 0;

    function mode(enabled) {
      revision++;
      shell.classList.toggle("aw-in-worker", enabled);
      web.setAttribute("aria-pressed", !enabled);
      workers.setAttribute("aria-pressed", enabled);
      surface.replaceChildren();
      frame = null;
    }
    mode(false);

    async function open(request) {
      mode(true);
      const current = revision;
      let id;
      if (request) {
        status.textContent = "Finding the worker…";
        surface.append(status);
        try {
          const response = await fetch("/_workers/api/state", {
            credentials: "same-origin", redirect: "error", cache: "no-store",
            signal: AbortSignal.timeout(12000)
          });
          if (!response.ok) throw Error();
          const state = await response.json();
          if (current !== revision) return;
          const matches = state.workers.filter(w => /^[a-f0-9]{24}$/.test(w.id) &&
            (request.id ? w.id === request.id : !w.stopped && target(w.app_url)?.port === request.port));
          if (matches.length === 1) {
            id = matches[0].id;
            status.remove();
          } else {
            status.textContent = matches.length
              ? "Several workers share that address. Select the one you need below."
              : "No active worker matches that address. Choose another worker or start one below.";
          }
        } catch {
          if (current !== revision) return;
          status.textContent = "Worker lookup failed. Select a workspace below.";
        }
      }
      const params = new URLSearchParams({mode: "browser"});
      if (id) params.set("id", id);
      frame = document.createElement("iframe");
      frame.title = "Worker apps";
      frame.src = "/_workers/?" + params;
      surface.append(frame);
      // Only a user-entered application address requests navigation. A normal
      // mode switch or worker:// link simply reveals the current session.
      if (id && request.port) {
        status.textContent = "Opening the app in its worker…";
        surface.prepend(status);
        try {
          const result = await fetch("/_workers/api/" + id + "/open", {
            method: "POST", credentials: "same-origin", redirect: "error",
            headers: {"Content-Type": "application/json", "X-Worker-Action": "1"},
            body: "{}", signal: AbortSignal.timeout(90000)
          });
          if (!result.ok) throw Error();
          if (current === revision) status.remove();
        } catch {
          if (current === revision) status.textContent = "Could not open the app. Retry using Open app below.";
        }
      }
    }

    web.onclick = () => mode(false);
    workers.onclick = () => { if (!shell.classList.contains("aw-in-worker")) open(); };
    shell.addEventListener("aw:open", event => open(event.detail), {signal});
    // The native viewer captures Tab and Space on document for its remote keyboard.
    window.addEventListener("keydown", event => {
      if (modes.contains(event.target) && (event.key === "Tab" || event.key === " ")) event.stopPropagation();
    }, {capture: true, signal});
    // Run before the built-in address handler. Ordinary Web URLs are untouched.
    input.addEventListener("keydown", event => {
      if (event.key !== "Enter" || event.isComposing) return;
      const request = target(input.value.trim());
      if (!request) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      input.value = "";
      workers.focus();
      open(request);
    }, {capture: true, signal});
    window.addEventListener("message", event => {
      if (frame && event.origin === location.origin && event.source === frame.contentWindow &&
          event.data === "workers:close") {
        mode(false);
        web.focus();
      }
    }, {signal});
    // Disconnect the viewer on close. The actual worker keeps its browser state.
    const watch = new MutationObserver(() => {
      if (modal.classList.contains("hidden")) mode(false);
    });
    watch.observe(modal, {attributes: true, attributeFilter: ["class"]});
    signal.addEventListener("abort", () => {
      watch.disconnect();
      mode(false);
      modes.remove();
      surface.remove();
    });
  }

  function install(signal) {
    if (document.getElementById("aw-browser-mode-css")) return;
    const style = document.createElement("style");
    style.id = "aw-browser-mode-css";
    style.textContent = `
      #live-browser-modal .aw-modes {
        display:flex; flex:none; gap:2px; padding:2px; margin:0 6px 5px auto;
        background:var(--panel,#191f27); border:1px solid var(--border,#353c47); border-radius:8px;
      }
      #live-browser-modal .aw-modes + .lb-head-actions { margin-left:0 }
      #live-browser-modal .aw-modes button {
        font:500 12px/1.3 system-ui,sans-serif; background:none; border:0; border-radius:5px;
        padding:5px 9px; color:var(--muted,#a6afbc); cursor:pointer; white-space:nowrap;
      }
      #live-browser-modal .aw-modes button:hover { color:var(--text,#f0f2f4) }
      #live-browser-modal .aw-modes button[aria-pressed=true] { background:#214640; color:#b3fae2 }
      #live-browser-modal .aw-surface { display:none }
      #live-browser-modal .lb-shell.aw-in-worker { height:min(88dvh,1024px) }
      #live-browser-modal .aw-in-worker > :is(.lb-stage,.lb-bar,.lb-agent,.lb-bookmarks),
      #live-browser-modal .aw-in-worker .lb-head > :is(.lb-priv,.lb-tabs,.lb-tab-new) { display:none !important }
      #live-browser-modal .aw-in-worker .aw-modes { margin:0 auto 5px 0 }
      #live-browser-modal .aw-in-worker .aw-surface { display:flex; min-height:0; flex:1; flex-direction:column }
      #live-browser-modal .aw-surface iframe { display:block; min-height:0; flex:1; width:100%; border:0 }
      #live-browser-modal .aw-surface [role=status] { padding:8px 14px; font-size:13px }
      /* The sidebar overlays tools through 768px, but auto-closes only below 700px. */
      @media(min-width:700px) and (max-width:768px) {
        body:has(#live-browser-modal:not(.hidden)) :is(#sidebar,#sidebar-backdrop) { visibility:hidden }
      }
      @media(max-width:480px) {
        #live-browser-modal .aw-modes button { padding:5px 6px; font-size:11px }
        #live-browser-modal .lb-priv { display:none }
      }
    `;
    document.head.append(style);
    // The modal is appended to body only on first use.
    const observer = new MutationObserver(() => {
      mount(signal);
      if (document.querySelector("#live-browser-modal .aw-modes")) observer.disconnect();
    });
    observer.observe(document.body, {childList: true});
    mount(signal);
    signal.addEventListener("abort", () => {
      observer.disconnect();
      style.remove();
    });
    // Handle links in agent replies without sending app.test to a public resolver.
    document.addEventListener("click", event => {
      if (event.button || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
      const request = target(event.target.closest?.("a[href]")?.getAttribute("href") || "");
      const button = document.getElementById("tool-live-browser-btn");
      if (!request || !button || window._canManageSettings === false) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      button.click();
      mount(signal);
      document.querySelector("#live-browser-modal .lb-shell")?.dispatchEvent(
        new CustomEvent("aw:open", {detail: request}));
    }, {capture: true, signal});
  }
  import("/_workers/session.js?v=20270101workers1").then(({whenAdmin}) => whenAdmin(install));
})();
