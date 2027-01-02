"""No Docker or downloads needed. Use smoke.py for the live integration."""

import json
import os
from pathlib import Path
import subprocess
import tarfile
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import sys
import workers


class Lifecycle(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(workers, "STATE", Path(tmp.name)))
        if os.name == "posix":
            # Keep test storage writable by the account running this suite.
            self.enterContext(patch("workers.os.chown"))
        self.enterContext(patch("workers.shutil.which", return_value="docker"))
        self.commands = []
        self.address = "127.0.0.1:32419"
        self.legacy_ids = ["1a" * 32, "2b" * 32, "3c" * 32]

        def simulate(cmd, **kwargs):
            self.commands.append(cmd)
            output = ""
            if "port" in cmd:
                output = self.address + "\n"
            elif "ps" in cmd:
                output = "\n".join(self.legacy_ids) + "\n"
            return subprocess.CompletedProcess(cmd, 0, output, "")

        self.engine = self.enterContext(patch("workers.subprocess.run", side_effect=simulate))

    def test_templates_ids_and_lifecycle(self):
        first = workers.start("guestbook")
        second = workers.start("wordpress")
        one, two = first["workspace"], second["workspace"]
        self.assertNotEqual(one, two)
        self.assertEqual(first["app_in_browser"], "http://app.test:8000/")
        self.assertEqual(second["app_in_browser"], "http://app.test:80/")
        self.assertEqual(first["viewer"], "http://127.0.0.1:32419")
        for field in ("key", "password", "hash", "app_password"):
            self.assertNotEqual(workers.load(one)[field], workers.load(two)[field])
            self.assertNotIn(workers.load(one)[field], str(first))
        workers.delete(one)
        self.assertEqual(self.commands[-1], [
            "docker", "compose", "-p", "aw-" + one, "-f", "compose.yaml",
            "-f", "apps/guestbook.yaml", "-f", "apps/storage/base.yaml",
            "-f", "apps/storage/guestbook.yaml", "down", "--volumes", "--remove-orphans",
        ])
        self.assertTrue(workers.state_file(two).exists())
        self.assertTrue(workers.data_dir(two).is_dir())
        self.assertFalse(workers.data_dir(one).exists())
        with self.assertRaises(ValueError):
            workers.delete(one)

    def test_stop_resume_preserves_worker_application_and_database(self):
        for template in ("guestbook", "wordpress"):
            with self.subTest(template=template):
                wid = workers.start(template)["workspace"]
                path = workers.state_file(wid)
                original = path.read_bytes()
                self.assertEqual(workers.load(wid)["storage"], 1)
                directory = workers.data_dir(wid)
                self.assertEqual(directory, workers.STATE / "data" / wid)
                parts = ["workspace", "app"]
                if template == "wordpress":
                    parts.append("database")
                else:
                    self.assertFalse((directory / "database").exists())
                for part in parts:
                    self.assertTrue((directory / part).is_dir())
                    (directory / part / "saved").write_text(part)
                workers.rename(wid, "Editorial", "Drafts")
                workers.set_internet(wid, "on")
                before = workers.describe(workers.load(wid))
                self.assertTrue(before["persistent"])
                self.assertFalse(before["stopped"])
                self.commands.clear()
                stopped = workers.stop(wid)
                self.assertEqual(stopped, {**before, "stopped": True})
                self.assertEqual(workers.worker_list(), [stopped])
                self.assertTrue(path.with_suffix(".stopped").exists())
                self.assertTrue(any("stop" in cmd for cmd in self.commands))
                self.assertTrue((workers.policy_path(wid) / "enabled").is_file())
                with self.assertRaises(ValueError):
                    workers.check_agent(wid)
                with self.assertRaises(ValueError):
                    workers.set_internet(wid, "on")
                self.assertEqual(workers.resume(wid), before)
                workers.check_agent(wid)
                self.assertFalse(path.with_suffix(".stopped").exists())
                self.assertEqual(path.read_bytes(), original)
                self.assertTrue(any(cmd[-3:] == ["up", "-d", "--no-recreate"] for cmd in self.commands))
                self.assertFalse(any("down" in cmd for cmd in self.commands))
                for part in parts:
                    self.assertEqual((directory / part / "saved").read_text(), part)
                workers.stop(wid)
                workers.delete(wid)
                self.assertFalse(directory.exists())
                self.assertFalse(path.with_suffix(".stopped").exists())
                self.assertEqual(workers.worker_list(), [])

    def test_agent_pause_and_operator_revocation_survive_stop(self):
        wid = workers.start("guestbook")["workspace"]
        workers.set_internet(wid, "on")
        workers.set_paused(wid, True)
        with self.assertRaisesRegex(ValueError, "paused"):
            workers.stop(wid, agent=True)
        self.assertTrue(workers.stop(wid)["paused"])
        with self.assertRaisesRegex(ValueError, "paused"):
            workers.resume(wid, agent=True)
        workers.set_internet(wid, 0)
        self.assertFalse((workers.policy_path(wid) / "enabled").exists())
        resumed = workers.resume(wid)
        self.assertTrue(resumed["paused"])
        self.assertFalse(resumed["internet"])
        with self.assertRaisesRegex(ValueError, "paused"):
            workers.check_agent(wid)

    def test_backup_includes_managed_data_but_no_approvals(self):
        with patch.object(workers, "STATE", workers.STATE / ".workers"):
            wid = workers.start("guestbook")["workspace"]
            workers.rename(wid, "Sample / Backup", "Contacts")
            workers.set_internet(wid, "on")
            workers.set_paused(wid, True)
            root = workers.data_dir(wid)
            (root / "workspace" / "sample").write_bytes(b"first")
            (root / "app" / "notes.json").write_text("[]")
            with self.assertRaises(ValueError):
                workers.backup(wid)
            workers.stop(wid)
            with self.assertRaises(ValueError):
                workers.backup(wid)  # An external process has restarted the containers.
            self.legacy_ids = []
            for invalid in ("database", "../", "bad"):
                with self.assertRaises(ValueError):
                    workers.backup(wid, invalid)
            full = workers.backup(wid)
            files = workers.backup(wid, "workspace")
            self.assertTrue(full.name.startswith("sample-backup-"))
            if os.name == "posix":
                self.assertEqual(full.stat().st_mode & 0o777, 0o600)
            workers.delete(wid)
            prefix = f"data/{wid}/workspace"
            with tarfile.open(files) as ar:
                self.assertEqual(ar.getnames(), [prefix, prefix + "/sample"])
                self.assertEqual(ar.extractfile(prefix + "/sample").read(), b"first")
            with tarfile.open(full) as ar:
                for ext in (".json", ".names", ".paused", ".policy", ".stopped"):
                    self.assertIn(wid + ext, ar.getnames())
                self.assertNotIn(wid + ".policy/enabled", ar.getnames())
                self.assertIn(f"data/{wid}/app/notes.json", ar.getnames())

    def test_resume_refuses_missing_storage(self):
        wid = workers.start("wordpress")["workspace"]
        workers.stop(wid)
        directory = workers.data_dir(wid)
        database = directory / "database"
        database.rmdir()
        self.commands.clear()
        with self.assertRaises((ValueError, RuntimeError)):
            workers.resume(wid)
        self.assertFalse(database.exists())
        self.assertTrue(workers.describe(workers.load(wid))["stopped"])
        self.assertFalse(any("start" in cmd or "up" in cmd for cmd in self.commands))

    @unittest.skipUnless(os.name == "posix", "Uses Linux directory symlinks")
    def test_resume_rejects_redirected_storage_and_deletion_never_follows_links(self):
        one = workers.start("guestbook")["workspace"]
        two = workers.start("wordpress")["workspace"]
        protected = workers.data_dir(two) / "app"
        sentinel = protected / "notes"
        sentinel.write_text("another worker")
        workers.stop(one)
        directory = workers.data_dir(one)
        app = directory / "app"
        app.rmdir()
        app.symlink_to(protected, target_is_directory=True)
        self.commands.clear()
        with self.assertRaises((ValueError, RuntimeError)):
            workers.resume(one)
        self.assertFalse(any("start" in cmd or "up" in cmd for cmd in self.commands))
        self.assertTrue(workers.describe(workers.load(one))["stopped"])
        app.unlink()
        app.mkdir()
        (directory / "workspace" / "link").symlink_to(protected, target_is_directory=True)
        workers.delete(one)
        self.assertEqual(sentinel.read_text(), "another worker")
        self.assertTrue(workers.state_file(two).exists())

    def test_failed_transitions_retain_the_last_successful_state(self):
        wid = workers.start("guestbook")["workspace"]
        saved = workers.data_dir(wid) / "workspace" / "saved.txt"
        saved.write_text("draft")
        with patch.object(workers, "compose", side_effect=RuntimeError("offline")):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                workers.stop(wid)
        self.assertFalse(workers.describe(workers.load(wid))["stopped"])
        workers.stop(wid)
        with patch.object(workers, "compose", side_effect=RuntimeError("offline")):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                workers.resume(wid)
        self.assertTrue(workers.describe(workers.load(wid))["stopped"])
        self.assertEqual(saved.read_text(), "draft")
        self.assertFalse(any("down" in cmd for cmd in self.commands))

    def test_older_proxy_worker_resumes_without_storage_overrides(self):
        record = workers.new_record("guestbook", 8000)
        record.pop("storage", None)
        wid = record["id"]
        workers.state_file(wid).write_text(json.dumps(record))
        self.assertTrue(workers.stop(wid)["stopped"])
        self.assertFalse(workers.resume(wid)["persistent"])
        self.assertTrue(any(cmd[-1] == "start" for cmd in self.commands))
        self.assertFalse(any("apps/storage/base.yaml" in cmd for cmd in self.commands))
        self.assertFalse(workers.data_dir(wid).exists())

    def test_legacy_resume_starts_only_original_containers(self):
        record = workers.new_record("guestbook", 8000)
        record.pop("proxy")
        record.pop("storage", None)
        wid = record["id"]
        path = workers.state_file(wid)
        content = json.dumps(record, indent=2).encode()
        path.write_bytes(content)
        self.assertFalse(workers.describe(record)["persistent"])
        self.assertTrue(workers.stop(wid)["stopped"])
        self.assertFalse(workers.resume(wid)["stopped"])
        self.assertIn(["docker", "start", *self.legacy_ids], self.commands)
        self.assertFalse(any("down" in cmd or "up" in cmd for cmd in self.commands))
        self.assertFalse(any("apps/storage/base.yaml" in cmd for cmd in self.commands))
        self.assertEqual(path.read_bytes(), content)
        self.assertFalse(workers.data_dir(wid).exists())
        workers.stop(wid)
        for invalid in ([], ["-a"], ["not-a-container"]):
            self.legacy_ids = invalid
            self.commands.clear()
            with self.assertRaises(RuntimeError):
                workers.resume(wid)
            self.assertTrue(workers.is_stopped(wid))
            self.assertFalse(any("start" in cmd or "up" in cmd for cmd in self.commands))

    def test_rejects_untrusted_input_before_docker(self):
        for name in ("../compose", "guestbook -f evil", "unknown", "/tmp/x"):
            with self.assertRaises(ValueError):
                workers.start(name)
        for name in ("../secrets", "0" * 24, "x", "a" * 24 + "/"):
            for action in (workers.stop, workers.resume, workers.delete):
                with self.assertRaises(ValueError):
                    action(name)
        for port in (0, 65536):
            with self.assertRaises(ValueError):
                workers.start("guestbook", port)
        self.engine.assert_not_called()

    def test_app_password_validation_and_private_storage(self):
        wid = workers.start("guestbook")["workspace"]
        path = workers.state_file(wid)
        original = path.read_bytes()
        access = path.with_suffix(".access")
        initial = path.with_suffix(".initial")
        initial.write_text("initial-test-secret")
        with patch.object(workers.app_access, "_derive", return_value=b"x" * 32) as derive:
            for invalid in (None, 123, "", "p" * 14, "p" * 129, " " * 15, "p" * 15 + "\n"):
                with self.assertRaises(ValueError):
                    workers.configure_access(wid, "password", password=invalid)
            derive.assert_not_called()
            self.assertTrue(initial.exists())
            self.assertFalse(access.exists())
            for value in (" " + "a" * 13 + " ", "b" * 128):
                row = workers.configure_access(wid, "password", password=value)
                self.assertEqual(derive.call_args.args[0], value.encode())
                self.assertEqual(row, workers.describe(workers.load(wid)))
                self.assertEqual(row["access_mode"], "password")
                self.assertTrue(row["has_app_password"])
                self.assertFalse(initial.exists())
                self.assertEqual(path.read_bytes(), original)
                self.assertNotIn(value, access.read_text())
                fields = json.loads(access.read_text())
                listed = workers.worker_list()
                self.assertEqual(listed, [row])
                for secret in (value, "initial-test-secret", fields["salt"], fields["digest"],
                               fields["revision"], workers.load(wid)["app_password"]):
                    self.assertNotIn(secret, json.dumps([row, listed]))
        workers.delete(wid)
        self.assertFalse(access.exists())

    def test_builtin_access_requires_explicit_worker_confirmation_while_stopped(self):
        wid = workers.start("guestbook")["workspace"]
        workers.stop(wid)
        path = workers.state_file(wid)
        initial = path.with_suffix(".initial")
        initial.write_text("initial-test-secret")
        for invalid in (None, True, wid[:8], "other-worker"):
            with self.assertRaises(ValueError):
                workers.configure_access(wid, "builtin", confirm=invalid)
        with self.assertRaises(ValueError):
            workers.configure_access(wid, "builtin", confirm=wid, password="unexpected")
        self.assertTrue(initial.exists())
        row = workers.configure_access(wid, "builtin", confirm=wid)
        self.assertEqual(row["access_mode"], "builtin")
        self.assertTrue(row["stopped"])
        self.assertFalse(row["has_app_password"])
        self.assertEqual(workers.worker_list(), [row])
        self.assertFalse(initial.exists())
        self.assertTrue(path.with_suffix(".access").exists())
        workers.delete(wid)
        self.assertFalse(path.with_suffix(".access").exists())

    def test_public_access_requires_worker_confirmation_and_does_not_publish(self):
        wid = workers.start("guestbook")["workspace"]
        before = workers.configure_access(wid, "builtin", confirm=wid)
        with patch.object(workers.routes, "set_published") as publish:
            for invalid in (None, True, wid[:8], "other-worker"):
                with self.assertRaises(ValueError):
                    workers.configure_access(wid, "public", confirm=invalid)
            with self.assertRaises(ValueError):
                workers.configure_access(wid, "public", confirm=wid, password="unexpected")
            self.assertEqual(workers.worker_list(), [before])
            row = workers.configure_access(wid, "public", confirm=wid)
            self.assertEqual(row, {**before, "access_mode": "public"})
            self.assertFalse(row["has_app_password"])
            self.assertEqual(workers.worker_list(), [row])
            publish.assert_not_called()

    def test_publish_requires_configured_app_access(self):
        wid = workers.start("guestbook")["workspace"]
        row = workers.describe(workers.load(wid))
        self.assertEqual(row["access_mode"], "unset")
        self.assertFalse(row["has_app_password"])
        with (patch.object(workers, "reserve_slug") as reserve,
              patch.object(workers.routes, "set_published") as publish):
            with self.assertRaisesRegex(ValueError, "access"):
                workers.publish(wid, True)
            reserve.assert_not_called()
            publish.assert_not_called()

    def test_worker_and_app_labels_survive_reload_and_reset(self):
        project = workers.start("wordpress")
        wid = project["workspace"]
        path = workers.state_file(wid)
        original = path.read_bytes()
        self.assertTrue(project["name"].strip())
        self.assertEqual(project["name"], workers.load(wid)["default_name"])
        self.assertEqual(project["app_name"], "WordPress")
        before = workers.worker_list()[0]
        self.assertEqual(before["name"], project["name"])
        self.assertEqual(before["app_name"], project["app_name"])
        self.engine.reset_mock()
        renamed = workers.rename(wid, "  Blog editor  ", "  Newsroom  ")
        self.assertEqual(renamed, {**before, "name": "Blog editor", "app_name": "Newsroom"})
        self.assertEqual(workers.worker_list(), [renamed])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(workers.rename(wid, "", "Drafts"), {**before, "app_name": "Drafts"})
        self.assertEqual(workers.rename(wid, "Editor", ""), {**before, "name": "Editor"})
        self.assertEqual(workers.rename(wid, " ", ""), before)
        self.assertFalse(path.with_suffix(".names").exists())
        self.assertEqual(path.read_bytes(), original)
        self.engine.assert_not_called()

    def test_legacy_labels_preserve_original_credentials(self):
        record = workers.new_record("guestbook", 8000)
        record.pop("proxy")
        record.pop("storage", None)
        wid = record["id"]
        path = workers.state_file(wid)
        original = json.dumps(record, indent=2).encode()
        path.write_bytes(original)
        before = workers.worker_list()[0]
        self.assertTrue(before["name"].strip())
        self.assertEqual(before["app_name"], "Guestbook")
        self.assertEqual(workers.describe(workers.load(wid)), before)
        renamed = workers.rename(wid, "Existing worker", "Guest list")
        self.assertEqual(renamed, {**before, "name": "Existing worker", "app_name": "Guest list"})
        self.assertEqual(workers.worker_list(), [renamed])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(workers.rename(wid, "", ""), before)
        self.assertEqual(path.read_bytes(), original)
        self.engine.assert_not_called()

    def test_unique_worker_names_and_shared_app_names(self):
        # Same ID prefix deliberately selects the same generated name.
        records = [{**workers.new_record("guestbook", 8000), "id": "12345678" + c * 16}
                   for c in ("a", "b")]
        with patch.object(workers, "new_record", side_effect=records):
            first = workers.start("guestbook")
            second = workers.start("guestbook")
        self.assertNotEqual(first["name"], second["name"])
        one, two = first["workspace"], second["workspace"]
        workers.rename(one, "Drafts", "Shared app")
        saved = workers.rename(two, "Review", "Shared app")
        for reserved in (" drafts ", first["name"].upper()):
            with self.assertRaisesRegex(ValueError, "Another worker"):
                workers.rename(two, reserved, "Changed")
            self.assertEqual(workers.describe(workers.load(two)), saved)
        self.assertEqual(workers.rename(one, "", "")["name"], first["name"])
        self.assertEqual(workers.rename(two, "", "")["name"], second["name"])

    def test_deletion_clears_worker_and_app_labels(self):
        wid = workers.start("guestbook")["workspace"]
        workers.rename(wid, "Archive", "Older notes")
        label_file = workers.state_file(wid).with_suffix(".names")
        self.assertTrue(label_file.exists())
        label_file.with_suffix(".names.tmp").write_text("interrupted update")
        workers.delete(wid)
        self.assertFalse(label_file.exists())
        self.assertFalse(label_file.with_suffix(".names.tmp").exists())
        self.assertEqual(workers.worker_list(), [])

    def test_unexpected_binding_rolls_back(self):
        self.address = "0.0.0.0:8080"
        with self.assertRaisesRegex(RuntimeError, "loopback"):
            workers.start("guestbook")
        self.assertEqual(self.commands[-1][-3:], ["down", "--volumes", "--remove-orphans"])
        self.assertFalse(list(workers.STATE.glob("*.json")))

    def test_failed_deletion_retains_recovery_state(self):
        workspace = workers.start("guestbook")["workspace"]
        workers.set_internet(workspace, 15)
        self.engine.side_effect = RuntimeError("daemon offline")
        with self.assertRaisesRegex(RuntimeError, "offline"):
            workers.delete(workspace)
        self.assertEqual(workers.load(workspace)["id"], workspace)
        self.assertTrue(workers.data_dir(workspace).exists())
        self.assertEqual(workers.describe(workers.load(workspace))["expires"], 0)

    def test_persistent_switch_and_compatibility(self):
        import egress
        wid = workers.start("guestbook")["workspace"]
        path = workers.policy_path(wid) / "enabled"
        with patch.object(egress, "POLICY", path):
            self.assertFalse(egress.enabled())
            self.assertFalse(workers.worker_list()[0]["internet"])
            self.assertIsNone(workers.set_internet(wid, "on"))
            with patch("time.time", return_value=time.time() + 365 * 86400):
                self.assertTrue(egress.enabled())
                state = workers.worker_list()[0]
                self.assertTrue(state["internet"])
                self.assertIsNone(state["expires"])
            workers.set_internet(wid, 0)
            self.assertFalse(path.exists())
            self.assertFalse(egress.enabled())
            workers.set_internet(wid, 1)
            self.assertTrue(egress.enabled())
            with patch("time.time", return_value=time.time() + 70):
                self.assertFalse(egress.enabled())
                self.assertFalse(workers.worker_list()[0]["internet"])
            for bad in (None, -1, True, False, "yes", 61):
                with self.assertRaises(ValueError):
                    workers.set_internet(wid, bad)
            workers.set_internet(wid, "on")
            workers.delete(wid)
            self.assertFalse(egress.enabled())
            self.assertFalse(path.parent.exists())

    def test_paused_worker_and_stale_grant_cleanup(self):
        wid = workers.start("guestbook")["workspace"]
        workers.set_internet(wid, 15)
        workers.set_paused(wid, True)
        (workers.policy_path(wid) / "grant-0000001234").write_text("incomplete")
        with self.assertRaises(ValueError):
            workers.check_agent(wid)
        workers.delete(wid)
        self.assertFalse(list(workers.STATE.glob(wid + ".*")))
        self.assertFalse(workers.data_dir(wid).exists())

    @unittest.skipUnless(os.name == "posix", "Uses Linux file locks")
    def test_busy_worker_cannot_be_deleted_or_reauthorized(self):
        wid = workers.start("guestbook")["workspace"]
        self.engine.reset_mock()
        with workers.exclusive_record(wid):
            for fn, args in ((workers.stop, (wid,)), (workers.resume, (wid,)),
                             (workers.delete, (wid,)), (workers.set_internet, (wid,15)),
                             (workers.set_paused, (wid,True))):
                with self.assertRaisesRegex(ValueError, "busy"):
                    fn(*args)
        self.engine.assert_not_called()
        workers.delete(wid)

    @unittest.skipUnless(os.name == "posix", "Uses Linux directory file descriptors")
    def test_only_exact_legacy_record_is_removed(self):
        legacy = workers.STATE / "original"
        legacy.mkdir()
        (workers.STATE / "legacy.conf").write_text(json.dumps({
            "directory": str(legacy), "device": legacy.stat().st_dev, "inode": legacy.stat().st_ino}))
        record = workers.new_record("guestbook", 8000)
        record.pop("proxy")
        record.pop("storage", None)
        wid = record["id"]
        path = workers.state_file(wid)
        path.write_text(json.dumps(record))
        copy = legacy / path.name
        copy.write_text("unrelated")
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            workers.delete(wid)
        self.assertTrue(path.exists())
        self.assertEqual(copy.read_text(), "unrelated")
        copy.write_bytes(path.read_bytes())
        other = legacy / ("a" * 24 + ".json")
        other.write_text("unrelated")
        workers.delete(wid)
        self.assertFalse(copy.exists())
        self.assertFalse(path.exists())
        self.assertEqual(other.read_text(), "unrelated")


class Protocol(unittest.IsolatedAsyncioTestCase):
    async def test_real_stdio_discovery_and_validation(self):
        command = StdioServerParameters(command=sys.executable, args=[str(workers.ROOT / "workers.py"), "mcp"])
        async with stdio_client(command) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                self.assertEqual({t.name for t in (await session.list_tools()).tools},
                                 {"app_templates", "worker_list", "worker_start", "worker_tools",
                                  "worker_call", "worker_browser", "worker_stop", "worker_resume"})
                result = await session.call_tool("app_templates", {})
                self.assertIn("guestbook", str(result.content))
                self.assertIn("wordpress", str(result.content))
                invalid = await session.call_tool("worker_start", {"template": "../untrusted"})
                self.assertTrue(invalid.isError)


if __name__ == "__main__":
    unittest.main()
