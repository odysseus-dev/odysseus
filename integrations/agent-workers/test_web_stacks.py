"""Exercise the web templates without Docker, Tailscale or a live database."""

import json
import os
from pathlib import Path
import shutil
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import workers


STACKS = {"modern-web": 5173, "internal-tools": 8080}
RELEASE_LINKS = unittest.skipUnless(os.name == "posix", "Release switching uses POSIX symlinks")


class WebStacks(unittest.TestCase):
    def setUp(self):
        state = Path(self.enterContext(TemporaryDirectory())) / ".workers"
        state.mkdir()
        self.enterContext(patch.object(workers, "STATE", state))
        if os.name == "posix":
            self.enterContext(patch("workers.os.chown"))
        self.enterContext(patch("workers.routes.run", side_effect=AssertionError("Unexpected Serve call")))
        self.engine = self.enterContext(patch("workers.compose", side_effect=self.compose))
        self.events = []
        self.build_error = None
        self.unhealthy = False

    def compose(self, record, *args):
        root = workers.data_dir(record["id"])
        active = root / "release/current"
        if args == ("port", "view", "8080"):
            return "127.0.0.1:32123"
        if args[0] == "run":
            self.assertIn("--rm", args)
            self.assertEqual(args[-1], "builder")
            build = root / "build"
            # Use the editable HTML as a minimal stand-in for the compiled site.
            (build / "site").mkdir()
            index = build / "site/index.html"
            shutil.copyfile(root / "workspace/frontend/index.html", index)
            (build / "backend").mkdir()
            for filename in ("main.py", "jobs.py"):
                source = root / "workspace/backend" / filename
                if source.exists():
                    shutil.copyfile(source, build / "backend" / filename)
            self.events.append(("build", os.readlink(active) if active.is_symlink() else None))
            if self.build_error == "builder":
                raise RuntimeError("Builder failed")
            if self.build_error == "index":
                index.unlink()
            if self.build_error == "jobs":
                (build / "backend/jobs.py").unlink()
            if self.build_error == "link":
                (build / "site/link").symlink_to(index)
        elif args[0] in ("up", "restart", "exec"):
            self.events.append((args[0], os.readlink(active) if active.is_symlink() else None))
            if args[0] == "restart":
                self.assertEqual(set(args[1:]), {"backend", "jobs"})
            if args[0] == "exec":
                self.assertIn("http://app.test:8080/api/health", args)
                if self.unhealthy:
                    raise RuntimeError("Health probe failed")
        return ""

    def test_ports_are_fixed_before_contacting_compose(self):
        for template, port in STACKS.items():
            with self.subTest(template=template):
                self.assertEqual(workers.new_record(template, None)["app_port"], port)
                self.assertEqual(workers.new_record(template, port)["app_port"], port)
                with self.assertRaisesRegex(ValueError, str(port)):
                    workers.start(template, 8000)
        self.engine.assert_not_called()

    def test_sources_and_credentials_are_private_per_worker(self):
        secrets = set()
        for template in STACKS:
            sources = []
            for _ in range(2):
                record = workers.new_record(template, None)
                source = workers.storage_paths(record, create=True) / "workspace"
                sources.append(source)
                sample = workers.ROOT / "apps" / template
                for path in ("frontend/src.jsx", "backend/main.py"):
                    self.assertEqual((source / path).read_bytes(), (sample / path).read_bytes())
                frontend = {"index.html", "src.jsx", "style.css", "package.json", "package-lock.json", "vite.config.mjs"}
                backend = {"main.py", "requirements.txt"}
                fields = ["key", "password", "hash", "app_password", "db_admin_password"]
                if template == "internal-tools":
                    backend.update(("database.py", "jobs.py"))
                    fields.append("cache_password")
                    self.assertIn("redis", (source / "backend/requirements.txt").read_text())
                self.assertEqual({p.name for p in (source / "frontend").iterdir()}, frontend)
                self.assertEqual({p.name for p in (source / "backend").iterdir()}, backend)
                visible = json.dumps(workers.describe(record)).encode()
                visible += b"".join(p.read_bytes() for p in source.rglob("*") if p.is_file())
                for field in fields:
                    self.assertTrue(record[field])
                    self.assertNotIn(record[field], secrets)
                    self.assertNotIn(record[field].encode(), visible)
                    secrets.add(record[field])
            (sources[0] / "frontend/src.jsx").write_text("draft")
            self.assertNotEqual((sources[1] / "frontend/src.jsx").read_bytes(), b"draft")

    def test_initial_builder_failure_never_starts_the_app(self):
        self.build_error = "builder"
        with self.assertRaisesRegex(RuntimeError, "Builder failed"):
            workers.start("modern-web", 5173)
        self.assertEqual(self.events, [("build", None)])
        self.assertEqual(workers.worker_list(), [])
        self.assertEqual(list((workers.STATE / "data").iterdir()), [])

    @RELEASE_LINKS
    def test_edits_reach_the_release_only_after_build(self):
        for template, port in STACKS.items():
            with self.subTest(template=template):
                self.events.clear()
                project = workers.start(template, port)
                wid = project["workspace"]
                self.assertEqual(project["app_in_browser"], f"http://app.test:{port}/")
                self.assertEqual(project["viewer"], "http://127.0.0.1:32123")
                root = workers.data_dir(wid)
                active = root / "release/current"
                first = os.readlink(active)
                self.assertEqual(self.events, [("build", None), ("up", first)])
                (root / "workspace/frontend/index.html").write_text("new version")
                self.assertNotEqual((active / "site/index.html").read_bytes(), b"new version")
                self.events.clear()
                self.assertTrue(workers.deploy(wid)["can_deploy"])
                second = os.readlink(active)
                self.assertNotEqual(first, second)
                self.assertEqual((active / "site/index.html").read_text(), "new version")
                events = [("build", first)]
                if template == "internal-tools":
                    events.extend([("restart", second), ("exec", second)])
                self.assertEqual(self.events, events)
                self.assertFalse((root / "build").exists())

    @RELEASE_LINKS
    def test_failed_or_incomplete_build_preserves_previous_release(self):
        for template in STACKS:
            self.build_error = None
            wid = workers.start(template)["workspace"]
            root = workers.data_dir(wid)
            active = root / "release/current"
            first = os.readlink(active)
            original = (active / "site/index.html").read_bytes()
            (root / "workspace/frontend/index.html").write_text("do not publish")
            failures = ["builder", "index", "link"]
            if template == "internal-tools":
                failures.append("jobs")
            for failure in failures:
                with self.subTest(template=template, failure=failure):
                    self.events.clear()
                    self.build_error = failure
                    with self.assertRaises(RuntimeError if failure == "builder" else ValueError):
                        workers.deploy(wid)
                    self.assertEqual(self.events, [("build", first)])
                    self.assertEqual(os.readlink(active), first)
                    self.assertEqual((active / "site/index.html").read_bytes(), original)
                    self.assertFalse((root / "build").exists())

    @RELEASE_LINKS
    def test_failed_api_probe_atomically_restores_site_backend_and_jobs(self):
        wid = workers.start("internal-tools")["workspace"]
        root = workers.data_dir(wid)
        active = root / "release/current"
        first = os.readlink(active)
        for file in ("frontend/index.html", "backend/main.py", "backend/jobs.py"):
            (root / "workspace" / file).write_text("bad release")
        self.events.clear()
        self.unhealthy = True
        with patch("workers.os.replace", wraps=os.replace) as replace:
            with self.assertRaisesRegex(RuntimeError, "Restored"):
                workers.deploy(wid)
        self.assertEqual([call.args[1] for call in replace.call_args_list], [active, active])
        candidate = self.events[1][1]
        self.assertNotEqual(candidate, first)
        self.assertEqual(self.events, [("build", first), ("restart", candidate),
                                       ("exec", candidate), ("restart", first)])
        self.assertEqual(os.readlink(active), first)
        self.assertEqual({p.name for p in active.parent.iterdir()}, {"current", first})
        for file in ("site/index.html", "backend/main.py", "backend/jobs.py"):
            self.assertNotEqual((active / file).read_bytes(), b"bad release")

    def start_for_lifecycle(self, template):
        if os.name == "posix":
            return workers.start(template)["workspace"]
        # These tests concern persistence and routing, independent of release symlinks.
        with patch("workers.build_release"):
            return workers.start(template)["workspace"]

    def test_stop_backup_resume_preserves_task_data_and_source(self):
        for template in STACKS:
            with self.subTest(template=template):
                wid = self.start_for_lifecycle(template)
                root = workers.data_dir(wid)
                files = {"database/tasks": b"1,Prepare report,true", "workspace/frontend/src.jsx": b"draft"}
                for path, data in files.items():
                    (root / path).write_bytes(data)
                with self.assertRaises(ValueError):
                    workers.backup(wid)
                self.assertTrue(workers.stop(wid)["stopped"])
                with self.assertRaisesRegex(ValueError, "stopped"):
                    workers.deploy(wid)
                with tarfile.open(workers.backup(wid)) as archive:
                    for path, data in files.items():
                        self.assertEqual(archive.extractfile(f"data/{wid}/{path}").read(), data)
                self.assertFalse(workers.resume(wid)["stopped"])
                self.engine.assert_any_call(workers.load(wid), "up", "-d", "--no-recreate")
                for path, data in files.items():
                    self.assertEqual((root / path).read_bytes(), data)

    def test_delete_retires_a_published_link_before_removing_data(self):
        for template in STACKS:
            with self.subTest(template=template):
                wid = self.start_for_lifecycle(template)
                (workers.STATE / "portal.conf").write_text('{"host":"test.example.ts.net:8444"}')
                (workers.STATE / "standalone.conf").write_text(json.dumps({"8700": wid}))
                self.assertTrue(workers.describe(workers.load(wid))["standalone_url"])
                with patch("workers.routes.set_published", side_effect=RuntimeError("Serve failed")) as publish:
                    with self.assertRaisesRegex(RuntimeError, "Serve failed"):
                        workers.delete(wid)
                    publish.assert_called_once_with(workers.STATE, wid, False)
                    self.assertTrue(workers.state_file(wid).exists())
                    self.assertTrue(workers.data_dir(wid).exists())
                    publish.side_effect = None
                    publish.reset_mock()
                    workers.delete(wid)
                    publish.assert_called_once_with(workers.STATE, wid, False)
                self.assertFalse(workers.state_file(wid).exists())
                self.assertFalse(workers.data_dir(wid).exists())


if __name__ == "__main__":
    unittest.main()
