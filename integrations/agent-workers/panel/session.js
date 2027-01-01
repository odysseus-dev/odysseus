// Match Odysseus's sign-out across tabs, including open worker frames.
const session = new AbortController();
const ended = "odysseus:session-ended";
window.addEventListener(ended, () => session.abort(), {signal: session.signal});
window.addEventListener("storage", event => {
  if (event.key === ended && event.newValue !== null) session.abort();
}, {signal: session.signal});

async function status() {
  // Share the app's status request. Older releases lack this module.
  const auth = await import("/static/js/authStatus.js").catch(() => null);
  if (auth?.loadAuthStatus) return auth.loadAuthStatus();
  const response = await fetch("/api/auth/status", {
    credentials: "same-origin", cache: "no-store", redirect: "error", signal: session.signal
  });
  if (response.ok) return response.json();
}

const identity = status().catch(() => null);

export async function whenAdmin(install) {
  const user = await identity;
  if (!session.signal.aborted && user?.username && user.auth_enabled !== false &&
      user.authenticated !== false && user.is_admin === true) install(session.signal);
}
