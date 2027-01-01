"""Private app route tests with a simulated Tailscale Serve configuration."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import routes


HOST = "node.example.ts.net"
WID = "a" * 24
OTHER = "b" * 24
TARGET = "unix:/run/agent-worker-apps/apps.sock"


class AppRoutes(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.file = self.state / "standalone.conf"
        self.portal = self.state / "portal.conf"
        self.portal.write_text(json.dumps({"host": HOST + ":8444"}))
        self.config = {"TCP": {}, "Web": {}}
        self.changes = []
        self.run = self.enterContext(patch("routes.run", side_effect=self.serve))
        self.socket = self.enterContext(patch.object(Path, "is_socket", return_value=True))

    def serve(self, *cmd):
        self.assertEqual(cmd[:2], ("tailscale", "serve"))
        if cmd[2:] == ("status", "--json"):
            return json.dumps(self.config)
        self.changes.append(cmd[2:])
        if cmd[2] == "--bg":
            port = cmd[3].removeprefix("--https=")
            self.assertEqual(cmd[2:], ("--bg", "--https=" + port, TARGET))
            self.config["TCP"][port] = {"HTTPS": True}
            self.config["Web"][HOST + ":" + port] = {"Handlers": {"/": {"Proxy": TARGET}}}
        else:
            port = cmd[2].removeprefix("--https=")
            self.assertEqual(cmd[2:], ("--https=" + port, "off"))
            del self.config["TCP"][port]
            del self.config["Web"][HOST + ":" + port]
        return ""

    def test_idempotent_toggle_offline_lookup_and_retired_port(self):
        url = f"https://{HOST}:8700/"
        self.assertEqual(routes.set_published(self.state, WID, True), url)
        self.assertEqual(routes.set_published(self.state, WID, True), url)
        self.run.reset_mock()
        self.assertEqual(routes.link(self.state, WID), url)
        self.assertIsNone(routes.link(self.state, OTHER))
        self.run.assert_not_called()
        self.socket.return_value = False
        self.assertIsNone(routes.set_published(self.state, WID, False))
        self.assertIsNone(routes.set_published(self.state, WID, False))
        self.assertIsNone(routes.link(self.state, WID))
        self.assertEqual(self.changes, [("--bg", "--https=8700", TARGET), ("--https=8700", "off")])
        self.socket.return_value = True
        self.assertEqual(routes.set_published(self.state, OTHER, True), f"https://{HOST}:8701/")
        self.assertEqual(json.loads(self.file.read_text()), {"8700": None, "8701": OTHER})
        self.assertFalse(list(self.state.glob("*.json")))

    def test_skip_occupied_ports_including_untracked_routes_and_other_hosts(self):
        self.config.update({
            "TCP": {"8700": {"TCPForward": "127.0.0.1:22"}, "8705": {"HTTPS": True}},
            "Web": {"other.ts.net:8701": {}, HOST + ":8705": {"Handlers": {"/": {"Proxy": TARGET}}}},
            "AllowFunnel": {HOST + ":8702": True},
            "Foreground": {"job": {"TCP": {"8703": {"HTTP": True}}}},
            "Services": {"svc:app": {"TCP": {"8704": {"HTTPS": True}}}},
        })
        routes.set_published(self.state, WID, True)
        self.assertEqual(self.changes, [("--bg", "--https=8706", TARGET)])

    def test_conflicts_never_modify_existing_routes(self):
        routes.set_published(self.state, WID, True)
        original = json.dumps(self.config)
        for conflict in [
            {"Web": {HOST + ":8700": {"Handlers": {"/": {"Proxy": TARGET}, "/extra": {}}}}},
            {"Web": {HOST + ":8700": {"Handlers": {"/": {"Proxy": "http://localhost:80"}}}}},
            {"Web": {"other.ts.net:8700": {"Handlers": {"/": {"Proxy": TARGET}}}}},
            {"AllowFunnel": {HOST + ":8700": True}},
            {"TCP": {"8700": {"TCPForward": "127.0.0.1:22"}}},
            {"Foreground": {"temp": {"TCP": {"8700": {"HTTPS": True}}}}},
        ]:
            self.config = {**json.loads(original), **conflict}
            for enabled in (True, False):
                with self.subTest(conflict=conflict, enabled=enabled), self.assertRaises(RuntimeError):
                    routes.set_published(self.state, WID, enabled)
        self.assertEqual(len(self.changes), 1)

    def test_missing_routes_can_be_repaired_or_retired(self):
        for _ in range(2):
            self.assertEqual(routes.set_published(self.state, WID, True), f"https://{HOST}:8700/")
            self.config = {"TCP": {}, "Web": {}}
        routes.set_published(self.state, WID, False)
        self.assertEqual(self.changes, [("--bg", "--https=8700", TARGET)] * 2)
        self.assertEqual(json.loads(self.file.read_text()), {"8700": None})

    def test_unconfigured_host_and_bad_input(self):
        self.portal.unlink()
        self.assertIsNone(routes.link(self.state, WID))
        self.assertIsNone(routes.set_published(self.state, WID, False))
        self.socket.return_value = False
        with self.assertRaises(RuntimeError):
            routes.set_published(self.state, WID, True)
        for wid, enabled in [("../foo", True), (WID, "false")]:
            with self.assertRaises(ValueError):
                routes.set_published(self.state, wid, enabled)
        self.socket.return_value = True
        self.portal.write_text(json.dumps({"host": "elsewhere.example:8444"}))
        with self.assertRaises(ValueError):
            routes.set_published(self.state, WID, True)
        self.run.assert_not_called()

    def test_bad_state_or_exhaustion_cannot_claim_a_new_origin(self):
        for invalid in [{"443": WID}, {"8700": "junk"}, {"8701": WID, "8702": WID}]:
            self.file.write_text(json.dumps(invalid))
            with self.assertRaises(ValueError):
                routes.set_published(self.state, WID, True)
        self.file.write_text(json.dumps(dict.fromkeys(routes.PORTS)))
        with self.assertRaisesRegex(RuntimeError, "No unused"):
            routes.set_published(self.state, WID, True)
        self.assertFalse(self.changes)

    def test_failed_commands_and_writes_never_replace_previous_registry(self):
        routes.set_published(self.state, WID, True)
        before = self.file.read_bytes()
        files = set(self.state.iterdir())
        with patch("routes.os.replace", side_effect=OSError), self.assertRaises(OSError):
            routes.set_published(self.state, OTHER, True)
        self.assertEqual(set(self.state.iterdir()), files)
        self.run.side_effect = [json.dumps(self.config), RuntimeError("failed")]
        with self.assertRaisesRegex(RuntimeError, "failed"):
            routes.set_published(self.state, WID, False)
        self.assertEqual(self.file.read_bytes(), before)

    @unittest.skipUnless(os.name == "posix", "requires POSIX flock")
    def test_concurrent_publishers_keep_distinct_origins(self):
        ids = [f"{n:024x}" for n in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            links = list(pool.map(lambda wid: routes.set_published(self.state, wid, True), ids))
        self.assertEqual(len(set(links)), len(ids))
        self.assertEqual(links, [routes.link(self.state, wid) for wid in ids])
