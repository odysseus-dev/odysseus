"""Browser and terminal guestbook. Set GUESTBOOK_DATA to persist the last 50 notes."""

import json
import os
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from urllib.parse import parse_qs


class NoteStore:
    def __init__(self, filename=None):
        self.lock = Lock()
        self.path = Path(filename) if filename else None
        self.notes = []
        if self.path:
            try:
                stored = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return
            if not isinstance(stored, list) or not all(isinstance(n, str) for n in stored):
                raise ValueError("Expected a JSON array of guestbook notes")
            self.notes = stored[:50]

    def snapshot(self):
        with self.lock:
            return self.notes.copy()

    def add(self, note):
        with self.lock:
            updated = [note, *self.notes[:49]]
            if self.path:
                # A failed write must leave the last committed snapshot intact.
                tmp = NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent,
                                         prefix=".guestbook-", delete=False)
                try:
                    with tmp:
                        json.dump(updated, tmp, ensure_ascii=False)
                        tmp.flush()
                        os.fsync(tmp.fileno())
                    os.replace(tmp.name, self.path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
            self.notes = updated


PAGE = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Guestbook</title>
<style>
* { box-sizing: border-box }
body { margin: 0; background: #f8f6ef; color: #1c3530; font: 16px/1.5 system-ui, sans-serif }
main { width: min(92%, 38rem); margin: clamp(2rem, 10vh, 7rem) auto }
h1 { margin: 0 0 1.5rem; font: normal clamp(3rem, 10vw, 4.6rem)/1.1 Georgia, serif; letter-spacing: -.045em }
h1::after { content: "."; color: #d4502a }
form { display: flex; flex-wrap: wrap; gap: .6rem; padding: 1.25rem; background: #e5eade; border-radius: 1rem }
label { width: 100%; font-weight: 600 }
input, button { font: inherit; border-radius: .5rem; padding: .7rem 1rem }
input { flex: 5 1 14rem; min-width: 0; background: white; color: inherit; border: 1px solid #a5b4a6 }
button { flex: 1 0 auto; border: 0; background: #194c40; color: white; cursor: pointer; font-weight: 600 }
button:hover { background: #0d372e }
:focus-visible { outline: 3px solid #b5411d; outline-offset: 2px }
h2 { margin: 2.3rem 0 .5rem; font: bold .8rem system-ui; text-transform: uppercase; letter-spacing: .12em }
ul { list-style: none; padding: 0; margin: 0 }
li, p { border-top: 1px solid #c9cfc2; margin: 0; padding: 1rem 0; overflow-wrap: anywhere }
li { font: 1.35rem/1.45 Georgia, serif }
p { color: #56645b }
</style>
<main>
  <h1>Guestbook</h1>
  <form method="post" action="/">
    <label for="note">Note</label>
    <input id="note" name="note" placeholder="Leave a message" maxlength="180" required>
    <button>Add note</button>
  </form>
  <h2>Latest notes</h2>
  <!-- notes -->
</main>
</html>"""


class Guestbook(BaseHTTPRequestHandler):
    timeout = 10
    store = NoteStore()

    def reply(self, content_type, body, status=200):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.partition("?")[0]
        snapshot = self.store.snapshot()
        if path == "/notes.json":
            return self.reply("application/json", json.dumps(snapshot, ensure_ascii=False))
        if path != "/":
            return self.send_error(404)
        items = "".join(f"<li>{escape(note)}</li>" for note in snapshot)
        content = f"<ul>{items}</ul>" if items else "<p>No notes yet.</p>"
        self.reply("text/html", PAGE.replace("<!-- notes -->", content))

    def do_POST(self):
        if self.path != "/":
            return self.send_error(404)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                return self.send_error(413)
            body = self.rfile.read(size).decode("utf-8")
            note = parse_qs(body, max_num_fields=4).get("note", [""])[0].strip()
        except ValueError:
            return self.send_error(400)
        if not 1 <= len(note) <= 180:
            return self.reply("text/plain", "Enter a note of 1 to 180 characters.", 400)
        try:
            self.store.add(note)
        except OSError:
            return self.reply("text/plain", "Could not save this note. Please try again.", 503)
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()


def serve(address=("0.0.0.0", 8000)):
    Guestbook.store = NoteStore(os.environ.get("GUESTBOOK_DATA"))
    with ThreadingHTTPServer(address, Guestbook) as server:
        print(f"Guestbook listening on port {server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    serve()
