"""Offline checks. No Docker, system services, or network access required."""

import json
import os
from pathlib import Path, PurePosixPath
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

import connect
import app_services
import portal
import public_gateway
import serve


ROOT = PurePosixPath("/opt/agent-workers")
DATA = PurePosixPath("/srv/odysseus/data/.agent-workers")


class Configuration(unittest.TestCase):
    def test_portal_and_gateways_use_install_directory(self):
        root = PurePosixPath("/srv/worker-services")
        private = serve.portal_unit(root)
        self.assertIn(f"ReadWritePaths={root}/.workers", private)
        self.assertIn(f"ExecStart={root}/worker portal", private)
        for public in (False, True):
            module = "public_gateway" if public else "app_gateway"
            unit = app_services.gateway_unit(root, public)
            self.assertIn(f"WorkingDirectory={root}", unit)
            self.assertIn(f"ExecStart={root}/.venv/bin/python -B {root}/{module}.py", unit)
            self.assertIn("ProtectSystem=strict", unit)
        for location in ("/home/example/workers", "/tmp/worker", "/srv/bad %i", "/srv/%n", "/srv/../invalid"):
            with self.assertRaises(ValueError):
                serve.portal_unit(PurePosixPath(location))
            with self.assertRaises(ValueError):
                app_services.gateway_unit(PurePosixPath(location), True)

    def test_native_and_container_settings_on_both_portals(self):
        for cfg, expected in (({}, 7011), ({"native": True}, 7000),
                              ({"native": True, "upstream_port": 8123}, 8123),
                              ({"upstream_port": 9001}, 9001)):
            options = portal.local_options(cfg)
            private = portal.Portal("node.example.test", "owner", **options)
            public = public_gateway.PublicPortal("node.example.test", enable_workers=True, **options)
            for gateway in (private, public):
                self.assertEqual(gateway.upstream, f"http://127.0.0.1:{expected}")
                root = connect.NATIVE if cfg.get("native") else connect.CONTAINER
                self.assertEqual(gateway.relay, ["-I", "-u", (root / "relay.py").as_posix()])
        for value in (0, 65536, False, -1, "host.example.test:8000", 80.5):
            with self.assertRaises(ValueError):
                portal.local_options({"upstream_port": value})
        with self.assertRaises(ValueError):
            portal.local_options({"native": "yes"})

    def test_detection_and_ambiguous_matches(self):
        rows = ("odysseus-search\tsearxng/searxng\tsearxng\n"
                "myserver\tghcr.io/odysseus-dev/odysseus:latest\todysseus")
        with patch("connect.run", return_value=rows) as run:
            self.assertEqual(connect.detect_container(), "myserver")
            for output in ("", rows + "\nlocal\tprivate/image\todysseus"):
                run.return_value = output
                with self.assertRaisesRegex(ValueError, "--container"):
                    connect.detect_container()

    def test_bad_mount_and_input(self):
        with patch("connect.run") as run:
            for invalid in ("--help", "../outside", "one;two", "one\ntwo"):
                with self.assertRaises(ValueError):
                    connect.docker_target(invalid)
            run.assert_not_called()
            for mounts in ([], [{"Type": "bind", "Destination": "/app/data",
                                  "RW": False, "Source": "/data"}]):
                run.return_value = "123\t" + json.dumps(mounts)
                with self.assertRaisesRegex(ValueError, "/app/data"):
                    connect.docker_target("odysseus-1")

    def test_unit_paths_are_literal_and_private(self):
        units = connect.unit_contents(DATA, 1001, ROOT)
        self.assertIn("Accept=yes", units[connect.SOCKET])
        self.assertIn("SocketMode=0600", units[connect.SOCKET])
        self.assertIn("SocketUser=1001", units[connect.SOCKET])
        self.assertIn("ExecStart=/opt/agent-workers/worker mcp", units[connect.SERVICE])
        self.assertIn("StandardInput=socket", units[connect.SERVICE])
        self.assertIn("StandardOutput=socket", units[connect.SERVICE])
        self.assertNotIn("ListenStream=0.0.0.0", units[connect.SOCKET])
        for name in ("../var/lib", "x\n[Service]", "%n", "$HOME", "a" * 110):
            with self.assertRaises(ValueError):
                connect.unit_contents(DATA / name, 1001, ROOT)

    @unittest.skipUnless(sys.platform == "linux", "uses Linux filesystem paths")
    def test_container_user_comes_from_service_not_docker_exec(self):
        mount = {"Type": "bind", "Destination": "/app/data",
                 "Source": str(DATA.parent), "RW": True}
        with patch("connect.run", return_value="234\t" + json.dumps([mount])), \
                patch.object(Path, "samefile", return_value=True), \
                patch.object(Path, "read_text", return_value="Uid:\t1001 1001 1001 1001\n"):
            self.assertEqual(connect.docker_target("odysseus"), (DATA, 1001))
        with patch("connect.run", side_effect=["234\t" + json.dumps([mount]),
                                               "UID COMMAND\n0 tini\n1000 uvicorn"]), \
                patch.object(Path, "samefile", return_value=True), \
                patch.object(Path, "read_text", return_value="Uid:\t0 0 0 0\n"):
            self.assertEqual(connect.docker_target("odysseus-odysseus-1"), (DATA, 1000))


@unittest.skipUnless(sys.platform == "linux", "requires Linux Unix sockets and directory fds")
class LocalRelay(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / ".agent-workers"
        self.commands = self.enterContext(patch("connect.run"))
        self.enterContext(patch("connect.require_trusted"))  # unprivileged test fixture

    def test_relay_transports_bytes_and_half_close(self):
        script = self.root / "relay.py"
        shutil.copyfile(connect.ROOT / "relay.py", script)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(self.root / "mcp.sock"))
            listener.listen()
            listener.settimeout(5)
            received = []

            def serve():
                with listener.accept()[0] as stream:
                    stream.settimeout(5)
                    while block := stream.recv(65536):
                        received.append(block)
                    stream.sendall(b"reply\n" * 90000)

            server = Thread(target=serve, daemon=True)
            server.start()
            data = b'{"jsonrpc":"2.0","id":1}\n' * 40000
            result = subprocess.run([sys.executable, "-I", "-u", str(script)],
                                    input=data, capture_output=True, timeout=10, check=True)
            server.join(5)
            self.assertEqual(b"".join(received), data)
            self.assertEqual(result.stdout, b"reply\n" * 90000)
            self.assertFalse(result.stderr)

    def test_does_not_follow_links_or_overwrite_unrelated_files(self):
        target = self.root / "other"
        target.write_text("do not touch", encoding="utf-8")
        self.directory.symlink_to(self.root)
        with self.assertRaises(OSError):
            connect.open_directory(self.directory, create=True)
        self.directory.unlink()
        fd = connect.open_directory(self.root)
        self.addCleanup(os.close, fd)
        (self.root / "other-link").symlink_to(target)
        for name in ("other", "other-link"):
            with self.assertRaises(ValueError):
                connect.existing(fd, name, connect.MARKER)
        self.assertEqual(target.read_text(), "do not touch")
        self.commands.assert_not_called()

    def test_install_offline(self):
        fd = connect.open_directory(self.root)
        self.addCleanup(os.close, fd)
        old = {connect.SOCKET: None, connect.SERVICE: None}
        units = connect.unit_contents(self.directory, 1001, ROOT)
        with patch("connect.unit_contents", return_value=units):
            connect.install(fd, old, self.directory, 1001)
        for name, content in units.items():
            self.assertEqual((self.root / name).read_text(), content)
        self.assertEqual((self.directory / "relay.py").read_text(),
                         (connect.ROOT / "relay.py").read_text())
        self.commands.assert_any_call("systemctl", "enable", "--now", connect.SOCKET)


if __name__ == "__main__":
    unittest.main()
