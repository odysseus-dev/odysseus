"""Portable Compose overrides, using isolated fixtures and no Docker daemon."""

import json
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import portable_mounts

try:
    import yaml
except ImportError:
    yaml = None


ROOT = Path(__file__).resolve().parent
VOLUME = "fixture_worker_state"
WID = "ab" * 12
TOKEN = "${AW_WORKSPACE_ID:?Missing worker ID}"
COMMON = {"egress.py", "Caddyfile", "index.html"}
WEB = {"apps/modern-web/" + path for path in ("Caddyfile", "init-db.sh", "make-release.mjs")}


class PortableMounts(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.state = self.root / ".workers"
        self.record = {"template": "guestbook", "storage": 1, "id": WID, "password": "synthetic-private-value"}
        for relative in COMMON | WEB | {"demo.py", ".env", "apps/modern-web/hidden.txt"}:
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(relative)

    def prepare(self, **changes):
        return portable_mounts.prepare(self.root, self.state, {**self.record, **changes}, VOLUME)

    def mounts(self, path):
        text = path.read_text()
        self.assertNotIn(self.record["password"], text)
        self.assertNotIn(WID, text)
        self.assertIn('worker-state: ' + json.dumps({"external": True, "name": VOLUME}), text)
        sections = re.findall(r"^  ([a-z]+):\n    volumes: !override\n((?:      - .+\n)+)", text, re.M)
        self.assertTrue(sections)
        result = {}
        for service, rows in sections:
            for line in rows.splitlines():
                item = json.loads(line.removeprefix("      - ").replace(TOKEN, WID))
                self.assertEqual(item["type"], "volume")
                self.assertEqual(item["source"], "worker-state")
                self.assertTrue(item["volume"]["nocopy"])
                key = service, item["target"]
                self.assertNotIn(key, result)
                source = item["volume"]["subpath"]
                self.assertTrue(source.startswith(("compose/runtime/", f"data/{WID}/")) or source == WID + ".policy")
                self.assertNotIn("..", source)
                result[key] = source, item["read_only"]
        return result

    def test_only_necessary_runtime_files_are_staged_before_storage_exists(self):
        path = self.prepare()
        self.assertEqual(path.parent, self.state / "compose")
        self.assertEqual(set(self.state.iterdir()), {path.parent})
        self.assertEqual(self.mounts(path), {
            ("worker", "/workspace"): (f"data/{WID}/workspace", False),
            ("app", "/data"): (f"data/{WID}/app", False),
            ("app", "/demo.py"): ("compose/runtime/demo.py", True),
            ("egress", "/egress.py"): ("compose/runtime/egress.py", True),
            ("egress", "/policy"): (WID + ".policy", True),
            ("view", "/etc/caddy/Caddyfile"): ("compose/runtime/Caddyfile", True),
            ("view", "/srv/index.html"): ("compose/runtime/index.html", True),
        })
        runtime = path.parent / "runtime"
        self.assertEqual({p.name for p in runtime.iterdir()}, COMMON | {"demo.py"})
        for file in runtime.iterdir():
            self.assertEqual(file.read_bytes(), (self.root / file.name).read_bytes())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o444)

    def test_overrides_are_reused_across_workers_and_source_changes_are_refreshed(self):
        first = self.prepare(template="internal-tools")
        with patch.object(portable_mounts.os, "replace", side_effect=AssertionError("Unexpected rewrite")):
            other = self.prepare(template="team-tools", base_template="internal-tools", id="cd" * 12)
        self.assertEqual(other, first)
        self.assertEqual(list(first.parent.glob("*.yaml")), [first])
        (self.root / "Caddyfile").write_bytes(b"updated view")
        self.prepare(template="internal-tools")
        self.assertEqual((first.parent / "runtime/Caddyfile").read_bytes(), b"updated view")
        self.assertEqual((first.parent / "runtime/apps/modern-web/Caddyfile").read_text(), "apps/modern-web/Caddyfile")
        self.assertFalse((self.state / "data").exists())

    def test_read_only_release_and_builder_inputs(self):
        for template in ("modern-web", "internal-tools"):
            with self.subTest(template=template):
                mounts = self.mounts(self.prepare(template=template))
                self.assertEqual({key for key, (_, ro) in mounts.items() if not ro}, {
                    ("worker", "/workspace"), ("builder", "/build"), ("db", "/var/lib/postgresql/data"),
                })
                self.assertEqual(mounts["builder", "/workspace"], (f"data/{WID}/workspace", True))
                self.assertEqual(mounts["builder", "/build"], (f"data/{WID}/build", False))
                readers = {s for (s, path) in mounts if path == "/release"}
                self.assertEqual(readers, {"site"} if template == "modern-web" else {"app", "jobs", "backend"})
        for path in WEB:
            self.assertEqual((self.state / "compose/runtime" / path).read_text(), path)

    def test_operator_template_retains_common_mounts(self):
        mounts = self.mounts(self.prepare(template="custom-runtime"))
        self.assertEqual({s for s, _ in mounts}, {"egress", "view", "worker"})
        self.assertEqual(mounts["worker", "/workspace"], (f"data/{WID}/workspace", False))

    def test_wordpress_and_legacy_storage(self):
        mounts = self.mounts(self.prepare(template="wordpress"))
        self.assertEqual(mounts["app", "/var/www/html"], (f"data/{WID}/app", False))
        self.assertEqual(mounts["db", "/var/lib/mysql"], (f"data/{WID}/database", False))
        legacy = self.mounts(self.prepare(template="wordpress", storage=None))
        self.assertEqual({s for s, _ in legacy}, {"egress", "view"})

    def test_untrusted_names_and_links_are_refused(self):
        for key, value in (("id", "../other"), ("id", "0" * 25), ("template", "../other")):
            with self.assertRaises(ValueError):
                self.prepare(**{key: value})
        for name in ("", "${SECRET}", "../host", "/data", "bad\nname", "service:port"):
            with self.assertRaises(ValueError):
                portable_mounts.prepare(self.root, self.state, self.record, name)
        (self.root / "alias").hardlink_to(self.root / "egress.py")
        with self.assertRaises(ValueError):
            self.prepare()

    @unittest.skipUnless(os.name == "posix", "Requires directory symlinks")
    def test_rejects_redirected_state_or_source_directories(self):
        self.state.mkdir()
        data = self.state / "data" / WID
        data.mkdir(parents=True)
        for path in (self.state / "compose", self.state / (WID + ".policy"), data / "workspace"):
            path.symlink_to(self.root, target_is_directory=True)
            with self.assertRaises(ValueError):
                self.prepare()
            path.unlink()
        web = self.root / "apps/modern-web"
        web.rename(self.root / "moved")
        web.symlink_to(self.root / "moved", target_is_directory=True)
        with self.assertRaises(ValueError):
            self.prepare(template="internal-tools")

    @unittest.skipUnless(yaml, "Optional comparison against checked-in Compose YAML requires PyYAML")
    def test_all_bind_sources_targets_and_modes_match_the_compose_files(self):
        for base in ("guestbook", "wordpress", "modern-web", "internal-tools"):
            with self.subTest(template=base):
                sources = ["compose.yaml", f"apps/{base}.yaml", "apps/storage/base.yaml"]
                storage = "postgres" if base in ("modern-web", "internal-tools") else base
                sources.append(f"apps/storage/{storage}.yaml")
                expected = {}
                for source in sources:
                    spec = yaml.safe_load((ROOT / source).read_text(encoding="utf-8"))
                    for service, config in spec["services"].items():
                        for mount in config.get("volumes", []):
                            if isinstance(mount, str):
                                src, target, mode = mount.rsplit(":", 2)
                                ro = mode == "ro"
                            else:
                                self.assertEqual(mount["type"], "bind")
                                src, target, ro = mount["source"], mount["target"], mount.get("read_only", False)
                            if src.startswith("${DATA_DIR"):
                                subpath = f"data/{WID}/" + src.split("}/")[1]
                            elif src.startswith("${POLICY_DIR"):
                                subpath = WID + ".policy"
                            else:
                                subpath = "compose/runtime/" + src.removeprefix("./")
                            expected[service, target] = subpath, ro
                override = self.prepare(template=base)
                doc = yaml.safe_load(override.read_text().replace("!override", ""))
                self.assertEqual(set(doc), {"services", "volumes"})
                for config in doc["services"].values():
                    self.assertEqual(set(config), {"volumes"})
                self.assertEqual(self.mounts(override), expected)


if __name__ == "__main__":
    unittest.main()
