"""Guestbook storage tests using temporary files and loopback HTTP."""

import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode

import demo


@contextmanager
def running_guestbook(path=None):
    env = os.environ.copy()
    env.pop("GUESTBOOK_DATA", None)
    if path is not None:
        env["GUESTBOOK_DATA"] = str(path)
    command = [sys.executable, "-B", "-c", "import demo; demo.serve(('127.0.0.1', 0))"]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parent, env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True) as process:
        try:
            port = int(process.stdout.readline().split()[-1])
            yield port
        finally:
            process.terminate()
            process.wait(timeout=5)


class GuestbookTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "notes.json"

    def request(self, port, note=None, path=None, status=None):
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
            if note is None:
                conn.request("GET", path or "/notes.json")
            else:
                conn.request("POST", path or "/", urlencode({"note": note}),
                             {"Content-Type": "application/x-www-form-urlencoded"})
            response = conn.getresponse()
            self.assertEqual(response.status, status or (200 if note is None else 303))
            return response.read().decode("utf-8")

    def test_persistent_notes_survive_process_restart_newest_first(self):
        notes = [f"Note {i}" for i in range(51)] + ["<b>café</b>"]
        expected = notes[::-1][:50]
        with running_guestbook(self.path) as port:
            self.assertEqual(json.loads(self.request(port)), [])
            for note in notes:
                self.request(port, note)
            self.assertEqual(json.loads(self.request(port)), expected)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), expected)
        with running_guestbook(self.path) as port:
            self.assertEqual(json.loads(self.request(port)), expected)
            self.assertIn("&lt;b&gt;café&lt;/b&gt;", self.request(port, path="/"))
            self.request(port, "After restart")
            self.assertEqual(json.loads(self.request(port)), ["After restart", *expected[:49]])

    def test_legacy_memory_mode_and_query_do_not_touch_files(self):
        self.path.write_text('["private"]', encoding="utf-8")
        query = "?" + urlencode({"file": str(self.path), "path": str(self.path)})
        with running_guestbook() as port:
            self.request(port, "Memory only")
            self.assertEqual(json.loads(self.request(port, path="/notes.json" + query)), ["Memory only"])
            self.request(port, "Ignored", "/" + query, 404)
        with running_guestbook() as port:
            self.assertEqual(json.loads(self.request(port)), [])
        self.assertEqual(self.path.read_text(encoding="utf-8"), '["private"]')

    def test_concurrent_requests_survive_restart(self):
        notes = [f"From thread {i}" for i in range(20)]
        with running_guestbook(self.path) as port:
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda note: self.request(port, note), notes))
            stored = json.loads(self.request(port))
            self.assertCountEqual(stored, notes)
        with running_guestbook(self.path) as port:
            self.assertEqual(json.loads(self.request(port)), stored)

    def test_failed_replace_preserves_snapshot_and_removes_temp_file(self):
        store = demo.NoteStore(self.path)
        store.add("Committed")
        with patch.object(demo.os, "replace", side_effect=OSError("Save failed")):
            with self.assertRaises(OSError):
                store.add("Uncommitted")
        self.assertEqual(store.snapshot(), ["Committed"])
        self.assertEqual(demo.NoteStore(self.path).snapshot(), ["Committed"])
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_missing_storage_returns_error_without_accepting_note(self):
        with running_guestbook(self.path / "missing" / "notes.json") as port:
            self.request(port, "Cannot persist", status=503)
            self.assertEqual(json.loads(self.request(port)), [])

    def test_invalid_existing_file_is_not_overwritten(self):
        for original in ("not json", "{}", "[42]"):
            self.path.write_text(original, encoding="utf-8")
            with self.assertRaises(ValueError):
                demo.NoteStore(self.path)
            self.assertEqual(self.path.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()
