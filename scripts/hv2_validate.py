"""Record focused offline validation against the actual calling worktree."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET


def source_hashes(root: Path) -> dict[str, str]:
    paths = subprocess.check_output([
        "git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard",
    ]).split(b"\0")
    hashes = {}
    for raw in paths:
        if not raw:
            continue
        path = raw.decode("utf-8", errors="surrogateescape")
        if path.startswith(("src/", "core/", "backend/", "routes/", "tests/", "scripts/")) or path in {"app.py", "pyproject.toml"}:
            source = root / path
            if source.is_file() and not source.is_symlink():
                hashes[path] = hashlib.sha256(source.read_bytes()).hexdigest()
    return hashes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label", help="Unique evidence directory name")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--worktree", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,90}", args.label):
        parser.error("label must be a safe unique filename")
    selected = args.pytest_args
    if selected[:1] == ["--"]:
        selected = selected[1:]
    if not selected:
        parser.error("supply focused pytest paths after --")
    root = args.worktree.resolve()
    canonical = subprocess.check_output(["git", "-C", str(root), "rev-parse", "--show-toplevel"]).decode().strip()
    if Path(canonical).resolve() != root:
        parser.error("--worktree must identify an exact Git worktree root")
    output = Path(__file__).resolve().parents[1] / "evidence/hv2-integration" / args.label
    output.mkdir(parents=True, exist_ok=False)
    git = lambda *a: subprocess.check_output(["git", "-C", str(root), *a])
    hashes = source_hashes(root)
    junit = output / "junit.xml"
    command = [args.python, "-B", "-m", "pytest", "-p", "tests.helpers.gate08_offline",
               "-p", "no:cacheprovider", f"--junitxml={junit}", *selected]
    record = {"cwd": str(root), "head": git("rev-parse", "HEAD").decode().strip(),
              "branch": git("branch", "--show-current").decode().strip(),
              "command": command, "source_hashes": hashes,
              "started_at": datetime.now(timezone.utc).isoformat()}
    with tempfile.TemporaryDirectory(prefix="hv2-validation-") as private:
        # Do not forward provider tokens, service URLs or user configuration.
        # These are local synthetic checks with no inherited inference setup.
        env = {"PATH": os.defpath, "LANG": "C.UTF-8", "TZ": "UTC"}
        for name in ("SYSTEMROOT", "WINDIR"):
            if name in os.environ:
                env[name] = os.environ[name]
        sandbox = Path(private)
        for directory in ("home", "config", "cache", "data", "runtime", "tmp"):
            (sandbox / directory).mkdir(mode=0o700)
        controls = {"PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1",
                    "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                    "ODYSSEUS_DATA_DIR": str(sandbox / "data"),
                    "HOME": str(sandbox / "home"),
                    "XDG_CONFIG_HOME": str(sandbox / "config"),
                    "XDG_CACHE_HOME": str(sandbox / "cache"),
                    "XDG_DATA_HOME": str(sandbox / "data"),
                    "XDG_RUNTIME_DIR": str(sandbox / "runtime"),
                    "TMPDIR": str(sandbox / "tmp"),
                    "G07_NET_LOG": str(output / "network.log")}
        env.update(controls)
        record.update(env={**env, **controls}, environment_mode="allowlisted_private_offline")
        (output / "command.json").write_text(json.dumps(record, indent=2) + "\n")
        with (output / "pytest.log").open("w") as log:
            result = subprocess.run(command, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
    cases = []
    if junit.exists():
        for case in ET.parse(junit).iter("testcase"):
            disposition = next((key for key in ("failure", "error", "skipped") if case.find(key) is not None), "passed")
            cases.append({"class": case.get("classname"), "name": case.get("name"), "result": disposition})
    after = source_hashes(root)
    changed_during_run = sorted(path for path in hashes.keys() | after.keys()
                                if hashes.get(path) != after.get(path))
    ending_head = git("rev-parse", "HEAD").decode().strip()
    if ending_head != record["head"]:
        changed_during_run.append("Git HEAD")
    summary = {"exit_code": result.returncode, "counts": {
        key: sum(case["result"] == key for case in cases)
        for key in ("passed", "failure", "error", "skipped")},
        "source_changed_during_run": changed_during_run,
        "finished_at": datetime.now(timezone.utc).isoformat(), "cases": cases}
    (output / "result.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps({key: value for key, value in summary.items() if key != "cases"}, indent=2))
    print(f"Evidence: {output}")
    return result.returncode if result.returncode else (1 if changed_during_run else 0)


if __name__ == "__main__":
    raise SystemExit(main())
