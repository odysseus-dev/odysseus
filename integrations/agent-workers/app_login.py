"""Sign-in, setup and sign-out pages for the Workers gateway."""

from html import escape


_STYLE = """
* { box-sizing:border-box }
:root { color-scheme:light dark; --bg:#f7f7f2; --paper:#fff; --line:#dce4df; --ink:#173238;
  --muted:#536967; --teal:#086651; --soft:#e8f4ee; --error:#ad3636; --button:#086651 }
body { margin:0; min-height:100vh; min-height:100svh; display:grid; place-items:center;
  grid-template-columns:minmax(0,1fr); padding:clamp(14px,5vw,22px);
  background:radial-gradient(ellipse at 50% 0%,var(--soft),transparent 65%),var(--bg);
  color:var(--ink); font:16px/1.5 system-ui,sans-serif }
main { width:min(100%,420px); padding:clamp(22px,7vw,40px); background:var(--paper);
  border:1px solid var(--line); border-radius:24px; box-shadow:0 16px 50px #18332e0a;
  overflow-wrap:anywhere }
header,button { display:flex; align-items:center; gap:10px }
header { font-size:18px; font-weight:650; letter-spacing:-.04em; margin-bottom:32px }
svg { width:20px; height:20px; stroke:currentColor; fill:none; stroke-width:1.6;
  stroke-linejoin:round; stroke-linecap:round }
header svg { color:var(--teal); width:34px; height:34px }
h1 { margin:0; font:500 clamp(30px,9vw,36px)/1.12 Georgia,serif; letter-spacing:-.04em }
p { color:var(--muted); margin:10px 0 26px; font-size:15px }
label { display:block; font-size:14px; font-weight:600 }
input,button { width:100%; font:inherit; padding:12px 14px; border-radius:11px }
input { margin-top:7px; background:var(--bg); color:var(--ink); border:1px solid var(--line) }
input:focus,button:focus-visible { outline:2px solid var(--teal); outline-offset:3px }
button { cursor:pointer; margin-top:20px; justify-content:center; border:0;
  color:white; background:var(--button); font-weight:600 }
button:hover { filter:brightness(1.1) }
[role=alert] { color:var(--error); font-size:14px; margin:10px 0 0 }
@media (prefers-color-scheme:dark) {
  :root { --bg:#101a1d; --paper:#18262a; --line:#354b4e; --ink:#f1f7f4; --muted:#adc2bd;
    --teal:#7bdbba; --soft:#15352f; --error:#ffafa8; --button:#08705c }
}
"""


def render_setup(link: str | None) -> str:
    location = "the original Odysseus address on the server"
    if link:
        location = f'<a href="{escape(link)}" target="_blank" rel="noopener noreferrer">{escape(link)}</a>'
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Set up Odysseus · Workers</title>
  <style>{_STYLE}a {{ color:var(--teal) }}</style>
</head>
<body>
  <main>
    <header>Odysseus Workers</header>
    <h1>Create your administrator account</h1>
    <p>Open {location} and create your first account. Then return here to sign in with the same username and password.</p>
    <a href="/login">Continue to Workers sign-in</a>
  </main>
</body>
</html>"""


def render(app_name: str, action: str, *, error: str = "") -> str:
    name = escape(app_name)
    alert = f'<p id="error" role="alert">{escape(error)}</p>' if error else ""
    description = ' aria-describedby="error"' if error else ""
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{name} · App sign-in</title>
  <style>{_STYLE}</style>
</head>
<body>
  <main>
    <header>
      <svg aria-hidden="true" viewBox="0 0 32 32">
        <circle cx="16" cy="16" r="14"/>
        <rect x="10" y="14" width="12" height="9" rx="2"/>
        <path d="M12 14v-2a4 4 0 0 1 8 0v2m-4 4v1"/>
      </svg>
      Private app
    </header>
    <h1><bdi>{name}</bdi></h1>
    <p>Enter the password shared with you.</p>
    <form action="{escape(action)}" method="post">
      <label for="password">App password</label>
      <input id="password" name="password" type="password" autocomplete="current-password" required autofocus{description}>
      {alert}
      <button type="submit">Open app
        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M4 12h16m-7-7 7 7-7 7"/></svg>
      </button>
    </form>
  </main>
</body>
</html>"""


def render_logout(app_name: str, home: str) -> str:
    name = escape(app_name)
    home = escape(home)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{name} · End app session</title>
  <style>{_STYLE}a {{ color:var(--teal) }}</style>
</head>
<body>
  <main>
    <h1><bdi>{name}</bdi></h1>
    <p>End this app’s session in this browser? Your other apps will stay signed in.</p>
    <a href="{home}">Return to app</a>
    <form action="{home}_access/logout" method="post">
      <button type="submit">End app session</button>
    </form>
  </main>
</body>
</html>"""
