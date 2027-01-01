// Loaded only in the Odysseus app shell. The worker frame survives panel collapse.
(() => {
  function install(signal) {
    if (document.getElementById("aw-panel")) return;
    const style = document.createElement("style");
    style.textContent = `
      #aw-panel {
        flex: none; position: relative; height: 100%; min-height: 0;
        box-sizing: border-box; background: #11161e; border-left: 1px solid #34404f;
      }
      #aw-panel[hidden], #aw-launch[hidden] { display: none !important }
      #aw-panel iframe { display: block; border: none; width: 100%; height: 100% }
      #aw-panel.drawer {
        position: fixed; inset: 0; width: 100% !important; height: var(--app-height, 100dvh);
        padding: var(--safe-top, 0px) var(--safe-right, 0px) var(--safe-bottom, 0px) var(--safe-left, 0px);
        z-index: 2147483600;
      }
      #aw-panel.drawer #aw-grip { display: none }
      #aw-grip {
        position: absolute; inset: 0 auto 0 -5px; width: 10px;
        touch-action: none; cursor: col-resize; user-select: none;
      }
      #aw-grip:after { content: ''; position: absolute; inset: 0 auto 0 4px; width: 2px }
      #aw-grip:hover:after, #aw-grip:focus-visible:after, #aw-grip.dragging:after { background: #87e7c5 }
      #aw-launch { color: inherit; font: inherit; cursor: pointer }
      #aw-launch.list-item {
        text-align: left; width: 100%; background-color: transparent; border: 0; font-size: inherit;
      }
      #aw-launch.list-item:hover, #aw-launch.list-item[aria-expanded=true] {
        background: color-mix(in srgb, currentColor 9%, transparent);
      }
      #aw-launch svg { flex: none; opacity: .75 }
      #aw-launch.floating {
        position: fixed; z-index: 1200; top: 30%; right: 0; color: #beefdf;
        display: flex; align-items: center; gap: 6px; font: 500 12px/1 system-ui;
        background: #162c2b; padding: 10px 8px; border: 1px solid #355a55;
        border-right: none; border-radius: 9px 0 0 9px;
      }
      #aw-launch.floating[aria-expanded=true],
      body:has(#live-browser-modal:not(.hidden)) #aw-launch.floating { display: none }
      @media (max-width: 580px) {
        #aw-launch.floating { writing-mode: vertical-rl; padding: 10px 6px }
      }
    `;
    document.head.append(style);
    const panel = document.createElement("aside");
    panel.id = "aw-panel";
    panel.hidden = true;
    panel.setAttribute("aria-label", "Agent workers");
    const grip = document.createElement("div");
    grip.id = "aw-grip";
    grip.tabIndex = 0;
    grip.setAttribute("role", "separator");
    grip.setAttribute("aria-label", "Resize workers panel");
    grip.setAttribute("aria-orientation", "vertical");
    grip.setAttribute("aria-valuemin", "340");
    const frame = document.createElement("iframe");
    frame.title = "Worker browser and terminal";
    panel.append(grip, frame);
    const launch = document.createElement("button");
    launch.id = "aw-launch";
    launch.type = "button";
    launch.title = "Toggle agent workers";
    launch.setAttribute("aria-controls", panel.id);
    launch.setAttribute("aria-expanded", "false");
    launch.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><path d="m12 2 9 5v10l-9 5-9-5V7zM3 7l9 5 9-5M12 22V12M7.5 4.5l9 5"/></svg><span class="grow">Workers</span>';
    document.body.append(panel);

    // Odysseus is a horizontal flex layout. The final flex child reserves
    // room for the panel, leaving the chat and its composer in normal flow.
    let preferred = 0;
    const sidebar = document.getElementById("sidebar");
    function size() {
      if (panel.hidden) return;
      const rect = sidebar?.getBoundingClientRect();
      const rail = rect ? Math.max(0, Math.min(rect.right, innerWidth) - Math.max(rect.left, 0)) : 0;
      const maximum = Math.floor(innerWidth - Math.max(475, rail + 390));
      const width = Math.max(340, Math.min(maximum, preferred || Math.round(innerWidth * .43)));
      const isFlex = getComputedStyle(document.body).display.includes("flex");
      panel.classList.toggle("drawer", maximum < 340 || !isFlex);
      panel.style.width = width + "px";
      grip.setAttribute("aria-valuemax", Math.max(340, maximum));
      grip.setAttribute("aria-valuenow", width);
    }
    function toggle(open) {
      panel.hidden = !open;
      launch.setAttribute("aria-expanded", open);
      if (open) {
        size();
        if (!frame.hasAttribute("src")) frame.src = "/_workers/";
        frame.focus();
      } else launch.focus({preventScroll: true});
    }
    launch.onclick = () => toggle(panel.hidden);
    window.addEventListener("workers:open", event => {
      const {id, mode} = event.detail || {};
      const send = () => frame.contentWindow.postMessage({type: "workers:select", id, mode}, location.origin);
      if (frame.hasAttribute("src")) send();
      else frame.addEventListener("load", send, {once: true});
      toggle(true);
    }, {signal});
    window.addEventListener("message", event => {
      if (event.origin === location.origin && event.source === frame.contentWindow && event.data === "workers:close") toggle(false);
    }, {signal});
    window.addEventListener("resize", size, {signal});
    const resize = new ResizeObserver(size);
    if (sidebar) resize.observe(sidebar);
    grip.onpointerdown = event => {
      grip.setPointerCapture(event.pointerId);
      grip.classList.add("dragging");
    };
    grip.onpointermove = event => {
      if (!grip.hasPointerCapture(event.pointerId)) return;
      preferred = Math.max(340, panel.getBoundingClientRect().right - event.clientX);
      size();
    };
    grip.onlostpointercapture = () => grip.classList.remove("dragging");
    grip.onkeydown = event => {
      if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      event.preventDefault();
      preferred = panel.offsetWidth + (event.key === "ArrowLeft" ? 32 : -32);
      size();
    };

    const anchor = document.getElementById("tool-live-browser-btn");
    function place(inSidebar) {
      if (launch.isConnected && launch.classList.contains("list-item") === inSidebar) return;
      launch.className = inSidebar ? "list-item" : "floating";
      if (inSidebar) anchor.after(launch);
      else document.body.append(launch);
    }
    const watch = new IntersectionObserver(([entry]) => place(entry.isIntersecting && entry.intersectionRatio > 0),
      {threshold: [0, .01]});
    if (anchor) watch.observe(anchor);
    else place(false);
    signal.addEventListener("abort", () => {
      resize.disconnect();
      watch.disconnect();
      launch.remove();
      panel.remove();
      style.remove();
    });
  }
  import("/_workers/session.js?v=20270101workers1").then(({whenAdmin}) => whenAdmin(install));
})();
