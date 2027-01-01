"""Local-only template validation, installation and worker integration tests."""

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import template_store as store
import workers


class TemplateStore(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(TemporaryDirectory()))
        self.root = temp / "host"
        self.root.mkdir()
        self.source = temp / "source"
        self.source.mkdir()
        self.workspace = temp / "workspace"
        self.workspace.mkdir()
        self.manifest = self.source / "template.json"
        self.write_manifest()
        self.run = self.enterContext(patch("subprocess.run", side_effect=AssertionError("Unexpected command")))
        if os.name == "posix":
            self.chown = self.enterContext(patch("os.chown"))

    def write_manifest(self, **changes):
        data = {"id": "my-team", "title": "My Team", "extends": "modern-web", **changes}
        self.manifest.write_text(json.dumps(data), encoding="utf-8")

    def test_install_snapshots_sources_and_seeds_only_the_overlay(self):
        (self.source / "frontend").mkdir()
        (self.source / "backend/models").mkdir(parents=True)
        source = self.source / "frontend/src.jsx"
        source.write_bytes(b"original")
        code = b'raise RuntimeError("this must not execute")'
        (self.source / "backend/models/user.py").write_bytes(code)
        (self.workspace / "frontend").mkdir()
        (self.workspace / "frontend/src.jsx").write_bytes(b"replace me")
        (self.workspace / "frontend/style.css").write_bytes(b"keep me")
        self.assertEqual(store.validate(self.source).id, "my-team")
        self.assertFalse((self.root / "apps").exists())
        extension = store.install(self.root, self.source)
        self.assertEqual(extension.directory, self.root / "apps/custom/my-team")
        self.assertEqual(extension.services, ())
        self.assertEqual(store.extensions(self.root), {"my-team": extension})
        source.write_bytes(b"changed after installation")
        with self.assertRaises(ValueError):
            store.install(self.root, self.source)
        store.seed(extension, self.workspace)
        self.assertEqual((self.workspace / "frontend/src.jsx").read_bytes(), b"original")
        self.assertEqual((self.workspace / "frontend/style.css").read_bytes(), b"keep me")
        self.assertEqual((self.workspace / "backend/models/user.py").read_bytes(), code)
        self.assertEqual({p.name for p in self.workspace.iterdir()}, {"frontend", "backend"})
        self.run.assert_not_called()
        if os.name == "posix":
            self.assertEqual(extension.directory.stat().st_mode & 0o077, 0)
            self.assertEqual(extension.compose_file.stat().st_mode & 0o377, 0)
            if os.geteuid() == 0:
                self.chown.assert_any_call(self.workspace / "backend/models", 1000, 1000)
            else:
                self.assertEqual((self.workspace / "backend/models").stat().st_mode & 0o777, 0o777)

    def test_generated_services_are_constrained_and_tampering_fails_closed(self):
        image = "ghcr.io/example/helper@sha256:" + "a" * 64
        self.write_manifest(services={"helper": {"image": image}})
        extension = store.install(self.root, self.source)
        self.assertEqual(extension.services, ("helper",))
        spec = json.loads(extension.compose_file.read_bytes())
        service = spec["services"]["helper"]
        self.assertEqual(service["image"], image)
        self.assertEqual(service["networks"], ["lab"])
        self.assertTrue(service["read_only"])
        self.assertEqual(service["user"], "1000:1000")
        self.assertEqual(service["cap_drop"], ["ALL"])
        self.assertFalse({"volumes", "ports", "privileged", "build", "environment"} & service.keys())
        extension.compose_file.chmod(0o600)
        service["network_mode"] = "host"
        extension.compose_file.write_text(json.dumps(spec))
        self.assertEqual(store.extensions(self.root), {})
        with self.assertRaises(ValueError):
            store.seed(extension, self.workspace)

    def test_invalid_metadata_and_duplicate_or_builtin_names(self):
        for changes in ({"id": "../escape"}, {"id": "guestbook"}, {"id": "modern-web"}, {"id": "Bad ID"},
                        {"id": "con"}, {"id": "x" * 41}, {"extends": "wordpress"}, {"port": 80},
                        {"title": ""}, {"title": "x" * 61}, {"description": "x" * 241},
                        {"description": "control\ncharacter"}, {"services": []}, {"services": None}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.write_manifest(**changes)
                store.install(self.root, self.source)
        self.manifest.write_text('{"title":"A","id":"one","id":"two","extends":"modern-web"}')
        with self.assertRaises(ValueError):
            store.validate(self.source)
        self.write_manifest()
        (self.root / "apps").mkdir(mode=0o755, exist_ok=True)
        (self.root / "apps/my-team.yaml").touch()
        with self.assertRaises(ValueError):
            store.install(self.root, self.source)
        self.assertEqual(store.extensions(self.root), {})

    def test_rejects_compose_escape_hatches_and_reserved_roles(self):
        valid = {"image": "example/helper:1"}
        invalid = [{name: valid} for name in ("app", "worker", "egress", "builder", "db", "cache",
                                              "site", "view", "backend", "jobs", "--help")]
        invalid.extend({"helper": {**valid, key: value}} for key, value in (
            ("ports", ["8080:80"]), ("network_mode", "host"), ("volumes", ["/:/host"]),
            ("privileged", True), ("environment", ["TOKEN"]), ("networks", ["outside"]),
            ("command", ["sh"]), ("build", ".")))
        invalid.extend({"helper": {"image": value}} for value in (
            "agent-workers/modern-web-backend:1", "${APP_PASSWORD}", "https://host", "../docker", "x\n", 42))
        invalid.append({f"extra-{i}": valid for i in range(9)})
        for services in invalid:
            with self.subTest(services=services), self.assertRaises(ValueError):
                self.write_manifest(services=services)
                store.validate(self.source)
        self.write_manifest()
        for name in ("compose.yaml", "compose.json", "Dockerfile", ".env"):
            path = self.source / name
            path.touch()
            with self.subTest(name=name), self.assertRaises(ValueError):
                store.validate(self.source)
            path.unlink()
        self.run.assert_not_called()

    def test_hardlinks_and_large_files_are_rejected(self):
        (self.source / "backend").mkdir()
        path = self.source / "backend/main.py"
        path.hardlink_to(self.manifest)
        with self.assertRaises(ValueError):
            store.validate(self.source)
        path.unlink()
        with path.open("wb") as f:
            f.truncate(16 * 1024 * 1024 + 1)
        with self.assertRaises(ValueError):
            store.validate(self.source)

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks, permissions and FIFOs")
    def test_rejects_links_and_special_files_on_both_sides(self):
        frontend = self.source / "frontend"
        frontend.symlink_to(self.workspace, target_is_directory=True)
        with self.assertRaises(ValueError):
            store.install(self.root, self.source)
        frontend.unlink()
        frontend.mkdir()
        path = frontend / "src.jsx"
        os.mkfifo(path)
        with self.assertRaises(ValueError):
            store.validate(self.source)
        path.unlink()
        path.write_bytes(b"test")
        extension = store.install(self.root, self.source)
        (self.workspace / "frontend").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            store.seed(extension, self.workspace)
        self.assertFalse((self.root / "src.jsx").exists())
        extension.directory.chmod(0o777)
        self.assertEqual(store.extensions(self.root), {})

    def test_worker_inherits_base_runtime_port_services_and_editable_sources(self):
        for base in ("modern-web", "internal-tools"):
            shutil.copytree(workers.ROOT / "apps" / base, self.root / "apps" / base,
                            ignore=shutil.ignore_patterns("node_modules", "__pycache__"))
        (self.root / "apps").chmod(0o755)
        self.enterContext(patch.object(workers, "ROOT", self.root))
        self.enterContext(patch.object(workers, "STATE", self.root / ".workers"))
        self.enterContext(patch.object(workers, "build_release"))
        self.enterContext(patch("workers.shutil.which", return_value="docker"))
        self.run.side_effect = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "127.0.0.1:32123", "")
        (self.source / "frontend").mkdir()
        (self.source / "frontend/src.jsx").write_bytes(b"team dashboard")
        for base, port in (("modern-web", 5173), ("internal-tools", 8080)):
            with self.subTest(base=base):
                self.write_manifest(id="team-" + base, extends=base, services={"helper": {"image": "example/demo:1"}})
                extension = store.install(self.root, self.source)
                with self.assertRaises(ValueError):
                    workers.start(extension.id, 1234)
                self.run.reset_mock()
                workers.pull(extension.id)
                pull = self.run.call_args_list[0].args[0]
                self.assertIn("helper", pull[pull.index("pull") + 1:])
                for command in self.run.call_args_list[1:]:
                    args = command.args[0]
                    self.assertEqual(args[:2], ["docker", "build"])
                    self.assertIn(Path(args[-1]).parent.name, ("modern-web", "internal-tools"))
                project = workers.start(extension.id)
                self.assertEqual(project["app_in_browser"], f"http://app.test:{port}/")
                record = workers.load(project["workspace"])
                self.assertEqual(workers.base_template(record), base)
                self.assertEqual("cache_password" in record, base == "internal-tools")
                commands = self.run.call_args.args[0]
                self.assertIn(f"apps/{base}.yaml", commands)
                self.assertIn("apps/storage/postgres.yaml", commands)
                self.assertIn(str(extension.compose_file), commands)
                workspace = workers.data_dir(record["id"]) / "workspace"
                self.assertEqual((workspace / "frontend/src.jsx").read_bytes(), b"team dashboard")
                self.assertTrue((workspace / "backend/main.py").is_file())
                self.assertEqual((workspace / "backend/jobs.py").exists(), base == "internal-tools")


if __name__ == "__main__":
    unittest.main()
