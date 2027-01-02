const el = id => document.getElementById(id);
const modes = document.querySelectorAll("nav button");
let workers = [], active, pollTimer, toastTimer, revision = 0;
let browser, shell, starting = false, pendingError = "", clockOffset = 0;

function announce(message) {
  const toast = el("toast");
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.hidden = true, 2300);
}

function showError(message) {
  el("error").textContent = message;
  el("error").hidden = !message;
}

async function api(path, data) {
  const response = await fetch("/_workers/api/" + path, {
    cache: "no-store",
    credentials: "same-origin",
    redirect: "error",
    ...(data ? {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Worker-Action": "1"},
      body: JSON.stringify(data)
    } : {signal: AbortSignal.timeout(12000)})
  });
  const json = response.headers.get("Content-Type")?.includes("application/json");
  const body = json ? await response.json() : {};
  if (!response.ok || body.error || (!json && response.status !== 204)) {
    const message = body.error || "The server could not complete the request (HTTP " + response.status + ").";
    throw Object.assign(Error(message), {status: response.status});
  }
  if (path === "state") {
    // A client clock ahead of the server must not hide a still-active grant.
    const offset = Date.parse(response.headers.get("Date")) - Date.now();
    clockOffset = Math.abs(offset) > 2000 ? offset : 0;
  }
  return body;
}

function socketURL(type) {
  const url = new URL("/_workers/ws/" + encodeURIComponent(active.id) + "/" + type, location.href);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  return url.href;
}

function connection(pane, message, retry = null) {
  const section = el(pane);
  section.classList.toggle("connected", !message);
  section.querySelector(".notice span").textContent = message || "";
  const button = section.querySelector(".notice button");
  button.hidden = !retry;
  button.onclick = retry;
}

async function connectBrowser() {
  if (!active || active.stopped) return;
  browser?.dispose();
  const url = socketURL("browser");
  let client, retry;
  const session = browser = {
    dispose() {
      browser = null;
      clearTimeout(retry);
      client?.disconnect();
      el("screen").replaceChildren();
    }
  };
  connection("browser", "Connecting to the browser…");
  try {
    const {default: RFB} = await import("/_workers/lib/novnc/core/rfb.js?v=1.7.0");
    if (session !== browser) return;
    client = new RFB(el("screen"), url);
    client.scaleViewport = true;
    client.resizeSession = false;
    client.addEventListener("connect", () => {
      if (session === browser) connection("browser");
    });
    client.addEventListener("disconnect", () => {
      if (session !== browser) return;
      connection("browser", "Browser unavailable. Retrying shortly…", connectBrowser);
      retry = setTimeout(connectBrowser, 5000);
    });
  } catch {
    if (session === browser) connection("browser", "The browser viewer could not load.", connectBrowser);
  }
}

function connectTerminal() {
  if (!active || active.stopped) return;
  shell?.dispose();
  connection("terminal", "Opening a shell…");
  let term, socket, fit, resize, ready = false;
  const session = shell = {
    dispose() {
      shell = null;
      resize?.disconnect();
      socket?.close();
      term?.dispose();
      el("shell").replaceChildren();
    }
  };
  function send(type, data) {
    if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({type, data}));
  }
  try {
    term = new window.Terminal({
      cursorBlink: true, fontSize: 13, fontFamily: "Consolas, monospace",
      theme: {background: "#090d13", foreground: "#edf1f7", cursor: "#87e7c5"}
    });
    fit = new window.FitAddon.FitAddon();
    term.loadAddon(fit);
    term.open(el("shell"));
    fit.fit();
    socket = new WebSocket(socketURL("terminal"));
    resize = new ResizeObserver(() => {
      if (el("shell").clientWidth && el("shell").clientHeight) fit.fit();
    });
    resize.observe(el("shell"));
    term.onResize(size => { if (ready) send("resize", size); });
    term.onData(data => { if (ready) send("input", data); });
    socket.onmessage = event => {
      if (session !== shell) return;
      let msg;
      try { msg = JSON.parse(event.data); } catch { return; }
      if (msg.type === "ping") send("pong", {timestamp: msg.timestamp ?? Date.now()});
      if (msg.type === "output" && typeof msg.data === "string") term.write(msg.data);
      if (!ready && (msg.type === "ready" || msg.type === "output")) {
        ready = true;
        send("resize", {cols: term.cols, rows: term.rows});
        connection("terminal");
      }
    };
    socket.onclose = () => {
      // AIO creates a new session on each connection. Never replay shell input.
      if (session === shell) connection("terminal", "Shell disconnected.", connectTerminal);
    };
  } catch {
    session.dispose();
    connection("terminal", "The terminal could not load.", connectTerminal);
  }
}

function layout(mode) {
  if (!["browser", "terminal", "split"].includes(mode)) return;
  el("panes").dataset.mode = mode;
  for (const button of modes) button.setAttribute("aria-pressed", button.dataset.mode === mode);
  if (!active || active.stopped) return;
  // Keep the live sessions when switching views or collapsing the sidebar.
  if (mode !== "terminal" && !browser) connectBrowser();
  if (mode !== "browser" && !shell) connectTerminal();
}

const timeLeft = () => Math.max(0, Math.ceil(active.expires - (Date.now() + clockOffset) / 1000));
const online = () => active.expires === null || timeLeft() > 0;
function network() {
  if (!active) return;
  const legacy = active.expires === -1;
  const seconds = timeLeft();
  const enabled = online();
  el("network").hidden = !!active.stopped && !enabled;
  el("stop-internet").hidden = !enabled;
  el("stop-internet").textContent = seconds
    ? "If you resume before the existing internet grant expires, it stays active for the remaining time."
    : "Internet access will be on when you resume. You can turn it off while the worker is stopped.";
  const pad = n => String(n).padStart(2, "0");
  el("timer").textContent = seconds ? pad(Math.floor(seconds / 60)) + ":" + pad(seconds % 60) + " left" : "";
  el("network").classList.toggle("allowed", enabled);
  el("network-label").textContent = active.stopped ? "Internet on resume" :
    legacy ? "Offline · legacy" : enabled ? "Internet on" : "Internet off";
  el("internet").hidden = legacy;
  el("internet").setAttribute("aria-checked", enabled);
  el("switch-label").textContent = enabled ? "Turn off" : "Turn on";
}

let templateDetails = new Map();
function templateName(template) {
  if (template === "wordpress") return "WordPress";
  return templateDetails.get(template)?.title?.trim() ||
    template.replace(/[-_]+/g, " ").replace(/\b[a-z]/g, letter => letter.toUpperCase());
}

function templateHint() {
  const descriptions = {
    "modern-web": "Build a web app with React, Vite, FastAPI and PostgreSQL. Preview changes live in the worker browser.",
    "internal-tools": "Build a dashboard with React, FastAPI, PostgreSQL and Valkey. Try the background jobs that generate task reports.",
    guestbook: "Try the browser and shell on a small Python app that saves notes.",
    wordpress: "Create a site with the WordPress editor."
  };
  const template = el("template").value;
  el("template-hint").textContent = Object.hasOwn(descriptions, template)
    ? descriptions[template] : templateDetails.get(template)?.description?.trim() || "";
}
el("template").onchange = templateHint;

const workerName = w => w.name?.trim() || "Worker " + w.id.slice(0, 8);
const appName = w => w.app_name?.trim() || templateName(w.template);
const label = w => workerName(w) + " · " + appName(w);

function workerOptions() {
  const names = workers.map(label);
  options(el("worker"), workers.map((worker, index) => {
    const name = names[index];
    const duplicate = names.indexOf(name) !== names.lastIndexOf(name);
    const identity = duplicate ? name + " · " + worker.id.slice(0, 8) : name;
    return [worker.stopped ? identity + " · Stopped" : identity, worker.id];
  }));
}

function updateWorker(row) {
  workers = workers.map(worker => worker.id === row.id ? row : worker);
  workerOptions();
  selectWorker(active?.id);
}

function selectWorker(id) {
  const previous = active;
  active = workers.find(w => w.id === id) || workers[0];
  const switched = previous?.id !== active?.id;
  const reconnect = switched || !!previous?.stopped !== !!active?.stopped;
  if (reconnect) {
    browser?.dispose();
    shell?.dispose();
    el("grant").close();
    el("stop").close();
  }
  if (switched) {
    el("rename").close();
    el("delete-dialog").close();
    closeAccess();
    el("manage-app").close();
  }
  el("workspace").hidden = !active;
  el("empty").hidden = !!active;
  if (!active) return;
  el("worker").value = active.id;
  el("worker").title = label(active) + " · " + active.id;
  el("worker-name").textContent = el("shell-name").textContent = workerName(active);
  el("app-name").textContent = el("browser-name").textContent = appName(active);
  el("copy-id").title = "Copy worker ID · " + active.id;
  el("app-url").textContent = active.app_url;
  el("copy-url").title = "Copy internal app URL · " + active.app_url;
  const stopped = !!active.stopped;
  el("stopped").hidden = el("stopped-badge").hidden = !stopped;
  for (const id of ["stop-worker", "layout", "panes", "pause"]) el(id).hidden = stopped;
  el("storage-hint").hidden = el("stored").hidden = !active.persistent;
  network();
  appControls();
  if (stopped) return;
  const pause = el("pause");
  pause.querySelector("span").textContent = active.paused ? "Resume agent" : "Pause agent";
  pause.querySelector("use").setAttribute("href", active.paused ? "#play-icon" : "#pause-icon");
  pause.setAttribute("aria-pressed", active.paused);
  pause.title = active.paused ? "Let the agent use this worker again" : "Block new agent actions while you take control";
  if (reconnect) layout(el("panes").dataset.mode);
}

function options(select, entries) {
  // Rebuilding a select while the user is choosing a worker can close its menu.
  if (entries.length === select.length && entries.every(([name, value], i) =>
      select[i].value === value && select[i].text === name)) return;
  const previous = select.value;
  select.replaceChildren(...entries.map(([name, value]) => new Option(name, value)));
  if (entries.some(([, value]) => value === previous)) select.value = previous;
}

async function refresh(preferred) {
  const version = ++revision;
  clearTimeout(pollTimer);
  try {
    const state = await api("state");
    if (version !== revision) return;
    const {templates} = state;
    templateDetails = new Map((state.template_details || []).map(row => [row.id, row]));
    workers = state.workers.sort((a, b) => Number(a.expires < 0) - Number(b.expires < 0));
    workerOptions();
    options(el("template"), templates.map(name => [templateName(name), name]));
    templateHint();
    el("catalog").hidden = false;
    el("agent").hidden = state.agent === "connected";
    el("agent-label").textContent = state.agent === "disconnected" ? "Agent disconnected" : "Agent connection unavailable";
    el("new").disabled = !templates.length || starting;
    el("first").hidden = !templates.length || starting;
    el("empty-title").textContent = "No active workers";
    el("empty-hint").textContent = templates.length
      ? "Start a worker here or ask your agent to launch one in chat."
      : "Install an app template on the server to start a worker.";
    selectWorker(preferred || active?.id);
    showError(pendingError);
  } catch (err) {
    if (version !== revision) return;
    if (err.status === 401 || err.status === 403) {
      workers = [];
      selectWorker();
      el("start").close();
      el("new").disabled = el("first").hidden = el("agent").hidden = el("catalog").hidden = true;
    }
    showError("Cannot update workers. " + err.message);
    el("empty-title").textContent = "Waiting for the server";
    el("empty-hint").textContent = "Trying again shortly.";
  } finally {
    if (version === revision) pollTimer = setTimeout(refresh, 5000);
  }
}

async function change(button, path, data) {
  button.disabled = true;
  pendingError = "";
  try {
    const result = await api(path, data);
    if (result.id) updateWorker(result);
    await refresh();
  } catch (err) {
    pendingError = err.message;
    showError(pendingError);
  } finally {
    button.disabled = false;
  }
}

const management = el("manage-app");
const appRequests = new Map();
const manageStatus = el("manage-status");
const accessDialog = el("access-dialog");
const accessForm = el("access-form");
const accessStatus = el("access-status");

function accessMode(worker) {
  if (["builtin", "public"].includes(worker.access_mode)) return worker.access_mode;
  if (worker.access_mode === "password" && worker.has_app_password) return "password";
  return "unset";
}

function appLink(value) {
  if (!value) return "";
  try {
    const url = new URL(value);
    if (url.username || url.password) return "";
    if (url.protocol === "https:" ||
        (url.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname))) return url.href;
  } catch {}
  return "";
}

function displayLink(name, url) {
  const link = el("launch-" + name);
  el(name === "link" ? "standalone-url" : "tailnet-url").textContent = url;
  link.hidden = !url || !!active.stopped;
  if (link.hidden) link.removeAttribute("href");
  else link.href = url;
}

function appControls() {
  const linked = !!active.standalone_url;
  const busy = appRequests.get(active.id);
  const mode = accessMode(active);
  const accessButton = el("app-access");
  accessButton.hidden = !active.publishable && !linked;
  accessButton.disabled = el("edit-access").disabled = !!busy;
  if (accessDialog.open) {
    if (accessButton.hidden || accessDialog.dataset.worker !== active.id) closeAccess();
    else {
      el("access-worker").textContent = label(active);
      el("access-current").textContent = {
        password: "This app uses a separate password.",
        builtin: "The app handles sign-in directly.",
        public: "This app allows public access when linked.",
        unset: "Set up access before enabling the app link."
      }[mode];
    }
  }
  const linkButton = el("app-link"), deployButton = el("deploy");
  linkButton.hidden = !linked && (!active.publishable || active.stopped);
  linkButton.classList.toggle("linked", linked);
  linkButton.querySelector("span").textContent = linked ? "App link on" : "App link";
  deployButton.hidden = !active.can_deploy || !!active.stopped;
  deployButton.disabled = !!busy;
  deployButton.querySelector("span").textContent = busy === "deploy" ? "Deploying…" : "Deploy";
  el("app-actions").hidden = accessButton.hidden && linkButton.hidden && deployButton.hidden;
  if (!management.open) return;
  const deploy = management.dataset.action === "deploy";
  if (management.dataset.worker !== active.id || (deploy ? deployButton.hidden : linkButton.hidden)) {
    management.close();
    return;
  }
  el("manage-title").textContent = deploy ? "Deploy changes?" : "Standalone app link";
  el("manage-worker").textContent = label(active);
  el("manage-info").textContent = !deploy
    ? "The link shares the app through your configured gateway. The worker browser and shell stay private."
    : (active.base_template || active.template) === "internal-tools"
      ? "Build React from /workspace and restart the API and background jobs with your updated code. The app may be unavailable briefly."
      : "Build React from /workspace to refresh the standalone frontend. The API and worker preview already update live.";
  el("link-access").hidden = deploy;
  el("link-policy").textContent = {
    password: "Visitors use the app password without signing in to Odysseus.",
    builtin: "Direct links skip gateway sign-in. The app controls access to its pages and API.",
    public: "Public access. Anyone who can reach this link can use the app and its API without a gateway password.",
    unset: "Choose how visitors can access this app before enabling the link."
  }[mode];
  el("edit-access").textContent = mode === "unset" ? "Set up app access" : "Change app access";
  const url = !deploy && mode !== "unset" ? appLink(active.standalone_url) : "";
  const tailnet = appLink(active.tailnet_url);
  el("private-link").hidden = !url;
  el("link-title").textContent = url === tailnet ? "Private Tailscale link" : "App link";
  el("tailnet-link").hidden = !url || !tailnet || url === tailnet;
  displayLink("link", url);
  displayLink("tailnet", el("tailnet-link").hidden ? "" : tailnet);
  el("link-stopped").hidden = !active.stopped;
  const submit = el("manage-submit");
  submit.disabled = !!busy || (!deploy && !linked && mode === "unset");
  submit.classList.toggle("primary", deploy || !linked);
  submit.textContent = deploy ? "Deploy" : linked ? "Disable link" : "Enable link";
}

function clearCredentials() {
  el("app-password").value = el("confirm-password").value = "";
  el("confirm-builtin").checked = el("confirm-public").checked = false;
}
function closeAccess() {
  clearCredentials();
  accessDialog.close();
}
function accessFields() {
  const mode = el("access-mode").value;
  const password = mode === "password";
  el("password-fields").hidden = !password;
  for (const choice of ["builtin", "public"]) {
    el(choice + "-warning").hidden = el("confirm-" + choice).disabled = mode !== choice;
  }
  el("app-password").disabled = el("confirm-password").disabled = !password;
  el("access-save").disabled = !password && !el("confirm-" + mode).checked;
  el("access-save").textContent = {
    password: active.has_app_password ? "Change password" : "Set password",
    builtin: "Use app login",
    public: "Allow public access"
  }[mode];
}
el("app-access").onclick = el("edit-access").onclick = () => {
  if (!active || appRequests.has(active.id)) return;
  accessDialog.dataset.worker = active.id;
  accessForm.inert = false;
  clearCredentials();
  accessStatus.textContent = "";
  const mode = accessMode(active);
  el("access-mode").value = mode === "unset" ? "password" : mode;
  accessFields();
  accessDialog.showModal();
  appControls();
};
el("access-mode").onchange = () => {
  clearCredentials();
  accessStatus.textContent = "";
  accessFields();
};
el("confirm-builtin").onchange = el("confirm-public").onchange = accessFields;
el("access-cancel").onclick = closeAccess;
accessDialog.oncancel = clearCredentials;
accessDialog.onclose = () => { if (!accessDialog.open) clearCredentials(); };
accessForm.onsubmit = async event => {
  event.preventDefault();
  const id = accessDialog.dataset.worker;
  if (!accessDialog.open || active?.id !== id || appRequests.has(id)) return;
  const mode = el("access-mode").value;
  const needsConfirmation = mode === "builtin" || mode === "public";
  const length = Array.from(el("app-password").value).length;
  const match = el("app-password").value === el("confirm-password").value;
  if (needsConfirmation && !el("confirm-" + mode).checked) return;
  if (!needsConfirmation && (length < 15 || length > 128 || !match)) {
    clearCredentials();
    accessStatus.textContent = !match ? "Passwords don’t match. Enter both again." :
      "Enter a password of 15–128 characters.";
    el("app-password").focus();
    return;
  }
  const current = () => accessDialog.open && accessDialog.dataset.worker === id && active?.id === id;
  appRequests.set(id, "access");
  accessForm.inert = true;
  accessStatus.textContent = "Saving app access…";
  appControls();
  try {
    const response = api(id + "/access", needsConfirmation
      ? {mode, confirm: id}
      : {mode, password: el("app-password").value});
    clearCredentials();
    const result = await response;
    if (result.id !== id || accessMode(result) !== mode) throw Error();
    if (current()) closeAccess();
    updateWorker(result);
    if (active?.id === id) {
      if (management.open) {
        manageStatus.classList.remove("error");
        manageStatus.textContent = "App access saved.";
      } else announce("App access saved");
    }
    await refresh();
  } catch {
    // The gateway may return validation details. Never echo credential fields.
    if (current()) {
      clearCredentials();
      accessStatus.textContent = "Could not save app access. Check your settings and try again.";
      accessFields();
    }
  } finally {
    appRequests.delete(id);
    if (accessDialog.dataset.worker === id) accessForm.inert = false;
    if (active?.id === id) appControls();
  }
};

function manageApp(action) {
  management.dataset.worker = active.id;
  management.dataset.action = action;
  manageStatus.textContent = "";
  manageStatus.classList.remove("error");
  management.showModal();
  appControls();
}
el("app-link").onclick = () => manageApp("publish");
el("deploy").onclick = () => manageApp("deploy");
el("manage-close").onclick = () => management.close();
async function copyLink(field) {
  const url = el(field).textContent;
  if (!url) return;
  const current = () => management.open && el(field).textContent === url && !el("private-link").hidden;
  try {
    await navigator.clipboard.writeText(url);
    if (current()) {
      manageStatus.classList.remove("error");
      manageStatus.textContent = "Link copied.";
    }
  } catch {
    if (current()) window.prompt("Copy app link", url);
  }
}
el("copy-link").onclick = () => copyLink("standalone-url");
el("copy-tailnet").onclick = () => copyLink("tailnet-url");
el("manage-submit").onclick = async () => {
  const {worker: id, action} = management.dataset;
  if (!management.open || active?.id !== id || appRequests.has(id)) return;
  const deploying = action === "deploy";
  const enabled = !active.standalone_url;
  if (!deploying && enabled && (active.stopped || !active.publishable || accessMode(active) === "unset")) return;
  const current = () => management.open && management.dataset.worker === id && management.dataset.action === action;
  appRequests.set(id, action);
  pendingError = "";
  appControls();
  manageStatus.classList.remove("error");
  manageStatus.textContent = deploying ? "Building and deploying…" : enabled ? "Enabling link…" : "Disabling link…";
  try {
    const result = await api(id + "/" + action, deploying ? {} : {enabled});
    if (result.id !== id) throw Error("The response did not match this worker. Refresh and try again.");
    updateWorker(result);
    const message = deploying ? "Deployed changes." : enabled ? "Link enabled." : "Link disabled.";
    if (current() && deploying) management.close();
    if (current()) manageStatus.textContent = message;
    else if (active?.id === id) announce(message);
    await refresh();
  } catch (err) {
    if (current()) {
      manageStatus.classList.add("error");
      manageStatus.textContent = err.message;
    } else if (active?.id === id) {
      pendingError = err.message;
      showError(pendingError);
    }
  } finally {
    appRequests.delete(id);
    if (active?.id === id) appControls();
  }
};

function formDialog(id, request) {
  const dialog = el(id);
  const form = dialog.querySelector("form");
  const message = form.querySelector("[role=status]");
  form.querySelector('[type="button"]').onclick = () => dialog.close();
  dialog.oncancel = event => { if (form.inert) event.preventDefault(); };
  dialog.onclose = () => { el("password").value = ""; message.textContent = ""; };
  form.onsubmit = async event => {
    event.preventDefault();
    if (form.inert) return;
    form.inert = true;
    if (id === "rename") el("rename-worker").disabled = true;
    if (id === "grant") el("internet").disabled = true;
    if (id === "stop") el("stop-worker").disabled = el("stop-confirm").disabled = true;
    if (id === "start") {
      // Keep access to the revoke button while a large image downloads.
      starting = true;
      el("new").disabled = el("first").hidden = true;
      el("starting").hidden = false;
      el("starting").textContent = "Starting " + templateName(el("template").value) + "… The first download may take several minutes.";
      dialog.close();
    } else message.textContent = {rename: "Saving names…", grant: "Requesting access…", stop: "Stopping worker…"}[id];
    try {
      const response = request();
      el("password").value = "";
      const result = await response;
      if (dialog.open) dialog.close();
      if (result.id) updateWorker(result);
      if (id === "rename" && active?.id === result.id) announce("Names saved");
      if (id === "start") starting = false;
      await refresh(result.workspace);
    } catch (err) {
      if (dialog.open) message.textContent = err.message;
      else {
        pendingError = err.message;
        showError(pendingError);
      }
    } finally {
      form.inert = false;
      if (id === "rename") el("rename-worker").disabled = false;
      if (id === "grant") el("internet").disabled = false;
      if (id === "stop") el("stop-worker").disabled = el("stop-confirm").disabled = false;
      if (id === "start") {
        starting = false;
        el("starting").hidden = true;
        el("new").disabled = el("first").hidden = !el("template").length;
      }
      if (id === "grant" && dialog.open) el("password").focus();
    }
  };
}

formDialog("start", () => api("start", {template: el("template").value}));
formDialog("grant", () => api(active.id + "/internet", {enabled: true, password: el("password").value}));
formDialog("stop", () => {
  const id = el("stop").dataset.worker;
  if (active?.id !== id || active.stopped) throw Error("This worker is no longer active.");
  return api(id + "/stop", {});
});
el("stop-worker").onclick = () => {
  el("stop").dataset.worker = active.id;
  el("stop-target").textContent = label(active);
  el("stop-notes").hidden = active.persistent || active.template !== "guestbook";
  el("stop").showModal();
};
el("resume-worker").onclick = () => change(el("resume-worker"), active.id + "/resume", {});
formDialog("rename", () => {
  const id = el("rename").dataset.worker;
  if (active?.id !== id) throw Error("This worker is no longer selected.");
  return api(id + "/rename", {
    name: el("edit-worker-name").value.trim(),
    app_name: el("edit-app-name").value.trim()
  });
});
el("rename-worker").onclick = () => {
  const dialog = el("rename");
  dialog.dataset.worker = active.id;
  // Polling may refresh the selector, but never overwrite a name being edited.
  el("edit-worker-name").value = active.name || "";
  el("edit-worker-name").placeholder = workerName(active);
  el("edit-app-name").value = active.app_name || "";
  el("edit-app-name").placeholder = templateName(active.template);
  dialog.showModal();
};
const deletion = el("delete-dialog");
const confirmDelete = el("delete-confirm");
const cancelDelete = el("delete-cancel");
cancelDelete.onclick = () => deletion.close();
deletion.oncancel = event => { if (confirmDelete.disabled) event.preventDefault(); };
el("delete-worker").onclick = () => {
  // A poll or parent message can change the selection while the dialog is open.
  const {id, template} = active;
  const status = el("delete-status");
  el("delete-names").textContent = label(active);
  el("delete-details").textContent = "Template · " + template + "\nID · " + id;
  status.textContent = "";
  deletion.showModal();
  confirmDelete.onclick = async () => {
    if (!deletion.open || active?.id !== id || confirmDelete.disabled) return;
    el("delete-worker").disabled = confirmDelete.disabled = cancelDelete.disabled = true;
    status.textContent = "Deleting worker…";
    pendingError = "";
    try {
      await api(id + "/delete", {confirm: id});
      deletion.close();
      workers = workers.filter(w => w.id !== id);
      workerOptions();
      selectWorker(active?.id);
      announce("Worker deleted");
      await refresh();
    } catch (err) {
      await refresh();
      if (deletion.open) status.textContent = err.message;
    } finally {
      el("delete-worker").disabled = confirmDelete.disabled = cancelDelete.disabled = false;
      if (deletion.open) cancelDelete.focus();
    }
  };
};
el("new").onclick = el("first").onclick = () => {
  pendingError = "";
  el("start").showModal();
};
el("open").onclick = () => change(el("open"), active.id + "/open", {});
el("connect").onclick = () => change(el("connect"), "connect", {});
el("internet").onclick = () => {
  if (online()) {
    change(el("internet"), active.id + "/internet", {enabled: false});
    return;
  }
  if (active.stopped || active.expires === -1) return;
  el("target").textContent = label(active);
  el("grant").showModal();
};
el("pause").onclick = () => change(el("pause"), active.id + "/pause", {paused: !active.paused});
el("worker").onchange = event => selectWorker(event.target.value);
el("refresh").onclick = () => { pendingError = ""; refresh(); };
for (const button of modes) button.onclick = () => layout(button.dataset.mode);
async function copy(text, description) {
  try {
    await navigator.clipboard.writeText(text);
    announce(description + " copied");
  } catch {
    window.prompt("Copy " + description.toLowerCase(), text);
  }
}
el("copy-id").onclick = () => copy(active.id, "Worker ID");
el("copy-url").onclick = () => copy(active.app_url, "App URL");
if (window.parent !== window) {
  el("close").hidden = false;
  el("close").onclick = () => parent.postMessage("workers:close", location.origin);
  window.addEventListener("message", event => {
    if (event.origin !== location.origin || event.source !== parent || event.data?.type !== "workers:select") return;
    layout(event.data.mode);
    refresh(event.data.id);
  });
}
setInterval(network, 1000);
const params = new URLSearchParams(location.search);
layout(params.get("mode"));
refresh(params.get("id"));
