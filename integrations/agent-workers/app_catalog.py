"""The server-rendered directory of private app links."""

from html import escape


_ICONS = {
    "guestbook": ("amber", "M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14M5 9l4 .5M5 13l4 .5"),
    "wordpress": ("blue", "M5 15 16 4a2.8 2.8 0 0 1 4 4L9 19l-6 2zM14 6l4 4M4 15l5 5M14 21h7"),
    "modern-web": ("green", "M3 5h18v14H3zM3 9h18M11 12l-2 2 2 2m3-4 2 2-2 2"),
    "internal-tools": ("plum", "M3 4h18v16H3zM12 4v16M6 8h3m-3 4h3m6-4h3"),
}
_DEFAULT_ICON = ("blue", "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z")


def _icon(path):
    return f'<svg aria-hidden="true" viewBox="0 0 24 24"><path d="{path}"/></svg>'


def _item(entry):
    tone, path = _ICONS.get(entry["template"], _DEFAULT_ICON)
    app, worker = escape(entry["app_name"]), escape(entry["name"])
    content = (
        f'<span class="tile {tone}">{_icon(path)}</span>'
        f'<div class="identity"><h2><bdi>{app}</bdi></h2>'
        f'<p>Worker · <bdi>{worker}</bdi></p></div>'
    )
    if entry["stopped"]:
        return (f'<li><div class="row stopped">{content}<span class="status">Stopped</span>'
                '<span class="hint">Resume in Workers to open</span></div></li>')
    url = entry["url"]
    if not url.startswith("https://"):
        raise ValueError("An app link must use HTTPS.")
    arrow = _icon("M4 12h16m-6-6 6 6-6 6")
    return (f'<li><a class="row" href="{escape(url)}" rel="noreferrer">{content}'
            f'<span class="status">Running</span><span class="open">Open {arrow}</span></a></li>')


_EMPTY = f"""
<div class="empty">
  <span class="tile green">{_icon("M9 15l6-6M9 7l2-2a5.65 5.65 0 0 1 8 8l-2 2M7 9l-2 2a5.65 5.65 0 0 0 8 8l2-2")}</span>
  <h2>No apps linked yet</h2>
  <p>In Odysseus, choose <strong>Workers</strong> &rsaquo; <strong>App link</strong> to add your first app.</p>
</div>"""


_STYLE = """
* { box-sizing: border-box }
:root {
  color-scheme: light dark;
  --paper: #f7f7f2; --card: #fff; --ink: #182f36; --muted: #5a6a70;
  --line: #dfe5df; --accent: #096954; --hover: #f3faf6; --dot: #19a17a;
  font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Arial, sans-serif;
  background: var(--paper); color: var(--ink);
}
body { max-width: 892px; margin: auto; padding: 0 32px 64px }
svg { display: block; width: 1.2em; height: 1.2em; fill: none; stroke: currentColor;
      stroke-width: 1.7; stroke-linejoin: round; stroke-linecap: round }
header, header span, .open, .status { display: flex; align-items: center; gap: 8px }
header { justify-content: space-between; padding: 26px 0; border-bottom: 1px solid var(--line);
         color: var(--muted); font-weight: 500; font-size: 14px }
.brand { font-size: 19px; font-weight: 700; color: var(--ink); letter-spacing: -.04em }
.brand svg { width: 30px; height: 30px; color: var(--accent) }
h1, h2, p, ul { margin: 0 }
h1 { font: 500 clamp(44px, 7vw, 66px)/1.1 Georgia, serif; letter-spacing: -.045em }
h2 { font-size: 18px; font-weight: 650; letter-spacing: -.025em; line-height: 1.35 }
p { color: var(--muted); font-size: 14px; margin-top: 4px }
.intro { display: flex; justify-content: space-between; align-items: end;
         margin: 52px 0 26px; gap: 20px }
.intro svg { color: var(--accent); width: min(31%, 185px); height: auto; stroke-width: 1.6 }
ul, .empty { padding: 0; list-style: none; background: var(--card); border-radius: 20px;
             border: 1px solid var(--line); box-shadow: 0 10px 26px -15px #1532251c }
li + li { border-top: 1px solid var(--line) }
.row { display: grid; grid-template-columns: auto 1fr auto 92px; gap: 8px 18px;
       padding: 24px 26px; align-items: center; color: inherit; text-decoration: none }
li:first-child .row { border-radius: 19px 19px 0 0 }
li:last-child .row { border-bottom-right-radius: 19px; border-bottom-left-radius: 19px }
a:hover, a:focus-visible { background: var(--hover) }
a:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px }
.tile { display: grid; place-items: center; width: 52px; height: 52px; border-radius: 15px }
.tile svg { width: 25px; height: 25px }
.green { background: #dcf4e9; color: #0e6751 }
.blue { background: #dfefff; color: #285ea1 }
.amber { background: #ffecd3; color: #935415 }
.plum { background: #eee6ff; color: #654496 }
.identity { min-width: 0; overflow-wrap: anywhere }
.status, .hint { font-size: 13px; color: var(--muted) }
.status::before { content: ""; width: 7px; height: 7px; background: var(--dot); border-radius: 50% }
.open { color: var(--accent); font-size: 15px; justify-self: end; font-weight: 600 }
.stopped .status::before { background: var(--muted) }
.stopped .tile { filter: grayscale(.7) }
.hint { grid-column: 2 / -1 }
.empty { display: grid; justify-items: center; text-align: center; padding: 56px 20px }
.empty h2 { font-size: 21px; margin-top: 18px }
.empty p { font-size: 16px; max-width: 330px }
.empty strong { white-space: nowrap }
.account { display:flex; flex-wrap:wrap; gap:12px; align-items:center; justify-content:space-between;
           margin: 20px 4px; color:var(--accent); font-size:14px; font-weight:600 }
.account a { color:inherit; text-decoration:none }
.account a:hover { text-decoration:underline }
.account button { cursor:pointer; background:var(--card); color:var(--muted); border:1px solid var(--line);
                  font:inherit; border-radius:10px; padding:8px 14px }
.account button:hover { background:var(--hover); color:var(--accent) }
@media (max-width: 600px) {
  body { padding-inline: 16px }
  header { padding: 18px 0 }
  .intro { margin: 34px 0 18px }
  .row { padding: 18px 14px; grid-template-columns: auto 1fr auto; column-gap: 12px }
  .tile { width: 42px; height: 42px; border-radius: 12px }
  .tile svg { width: 21px; height: 21px }
  .status { grid-column: 2 }
  .open { grid-area: 1 / 3; font-size: 14px; gap: 4px }
  .stopped .status { grid-column: 3 }
  h2 { font-size: 17px }
}
@media (prefers-color-scheme: dark) {
  :root {
    --paper: #101a1d; --card: #18262a; --ink: #eef4ef; --muted: #a8bec0;
    --line: #304245; --accent: #7ae0c2; --hover: #203337; --dot: #58d2ac;
  }
}
"""


def render(entries) -> str:
    """Render the worker names and direct app links provided by the directory handler."""
    content = ('<ul role="list">' + "".join(map(_item, entries)) + '</ul>') if entries else _EMPTY
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="referrer" content="same-origin">
  <title>My apps · Odysseus</title>
  <style>{_STYLE}</style>
</head>
<body>
  <header>
    <span class="brand">{_icon("M12 2 3 15h9zM15 6l6 9h-6zM2 18q10 7 20 0z")}Odysseus</span>
    <span>{_icon("M5 11h14v10H5zM8 11V7a4 4 0 0 1 8 0v4m-4 4v2")}Private</span>
  </header>
  <main>
    <div class="intro">
      <h1>My apps</h1>
      <svg aria-hidden="true" viewBox="0 0 188 67">
        <circle cx="127" cy="30" r="25" fill="currentColor" opacity=".1" stroke="none"/>
        <path d="M102 35a25 25 0 0 1 49-9M16 21q6-2 10 3 2-6 9-7M54 12q4 0 7 3 1-5 6-6"/>
        <path d="M3 48q25-15 64-4t73-3q23-8 45-5M25 54q12-6 42 0t66-1q25-10 44-7M81 63q23 3 61-4"/>
      </svg>
    </div>
    {content}
  </main>
</body>
</html>"""
