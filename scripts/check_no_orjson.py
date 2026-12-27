#!/usr/bin/env python3
"""Fail closed if orjson (or chromadb/chromadb-client) enters installed or resolved graphs.

Exit codes:
    0 - Clean: no forbidden packages, modules, or site-packages artifacts found.
    3 - Contaminated: confirmed forbidden package, module, or artifact detected.
    2 - Execution error: invalid usage, missing tooling/files, or runtime failure.

Usage:
    python scripts/check_no_orjson.py --installed
    python scripts/check_no_orjson.py --resolve
    python scripts/check_no_orjson.py --installed --resolve --python-versions 3.11.5 3.12 3.14
"""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
from pathlib import Path
import re
import shutil
import site
import subprocess
import sys
import tempfile
from typing import Iterable, List, Optional, Sequence, Tuple

EXIT_OK = 0
EXIT_ERROR = 2
EXIT_CONTAMINATED = 3

FORBIDDEN_DISTRIBUTIONS = frozenset({"orjson", "chromadb", "chromadb-client"})
FORBIDDEN_MODULES = ("orjson", "chromadb")
DEFAULT_PYTHON_VERSIONS = ("3.11.5", "3.12", "3.14")
ROOT = Path(__file__).resolve().parent.parent


def normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _iter_site_dirs() -> List[Path]:
    """Return active site-packages directories for the current interpreter.

    Respects ``site.ENABLE_USER_SITE`` so an isolated virtualenv with user-site
    disabled does not falsely scan an unrelated user-level ``~/.local`` tree.
    """
    candidates: List[Path] = []
    try:
        candidates.extend(Path(p) for p in site.getsitepackages())
    except AttributeError:
        pass

    if getattr(site, "ENABLE_USER_SITE", False):
        try:
            user_site = site.getusersitepackages()
            if user_site:
                candidates.append(Path(user_site))
        except AttributeError:
            pass

    for entry in sys.path:
        if entry and ("site-packages" in entry or "dist-packages" in entry):
            candidates.append(Path(entry))

    unique: List[Path] = []
    seen = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved not in seen and resolved.is_dir():
            seen.add(resolved)
            unique.append(resolved)
    return unique


def check_installed(
    *,
    distributions: Optional[Iterable[importlib.metadata.Distribution]] = None,
    site_dirs: Optional[Sequence[Path]] = None,
    check_imports: bool = True,
) -> List[str]:
    """Return confirmed forbidden-package violations for the active Python environment."""
    violations: List[str] = []
    dists = list(importlib.metadata.distributions()) if distributions is None else list(distributions)

    for dist in dists:
        raw_name = dist.metadata.get("Name") or ""
        norm = normalize_dist_name(raw_name)
        if norm in FORBIDDEN_DISTRIBUTIONS:
            violations.append(f"Forbidden installed distribution: {raw_name}=={dist.version}")
        for req in dist.requires or ():
            req_name = re.split(r"[\s\[;(<>=!~]", req.strip(), maxsplit=1)[0]
            if req_name and normalize_dist_name(req_name) in FORBIDDEN_DISTRIBUTIONS:
                violations.append(
                    f"Installed distribution {raw_name}=={dist.version} declares forbidden dependency: {req.strip()}"
                )

    if check_imports:
        for mod in FORBIDDEN_MODULES:
            spec = importlib.util.find_spec(mod)
            if spec is not None:
                violations.append(f"Forbidden importable module found: {mod} ({spec.origin or 'namespace'})")

    dirs = _iter_site_dirs() if site_dirs is None else list(site_dirs)
    for directory in dirs:
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            lowered = entry.name.lower()
            if "orjson" in lowered or lowered.startswith(("chromadb-", "chromadb_")) or lowered == "chromadb":
                violations.append(f"Forbidden artifact in site-packages: {entry}")

    return sorted(set(violations))


def find_forbidden_in_compiled_output(compiled_text: str) -> List[str]:
    """Scan ``uv pip compile --annotation-style line`` output for forbidden packages."""
    findings: List[str] = []
    for raw_line in compiled_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "==" not in line:
            continue
        pkg = normalize_dist_name(line.split("==", 1)[0])
        if pkg in FORBIDDEN_DISTRIBUTIONS:
            findings.append(line)
    return findings


def check_resolved_profiles_detailed(
    repo_root: Path = ROOT,
    python_versions: Sequence[str] = DEFAULT_PYTHON_VERSIONS,
) -> Tuple[List[str], List[str]]:
    """Resolve requirement profiles via ``uv pip compile``.

    Returns ``(violations, execution_errors)`` so callers can distinguish
    confirmed forbidden packages from missing tooling or resolver failures.
    """
    uv_bin = shutil.which("uv")
    if not uv_bin:
        return [], ["`uv` is required for --resolve dependency-graph verification"]

    profiles = [
        ("requirements.txt", [repo_root / "requirements.txt"]),
        ("requirements-dev.txt", [repo_root / "requirements-dev.txt"]),
        ("requirements-optional.txt", [repo_root / "requirements-optional.txt"]),
        (
            "requirements-dev.txt+requirements-optional.txt",
            [repo_root / "requirements-dev.txt", repo_root / "requirements-optional.txt"],
        ),
    ]

    violations: List[str] = []
    execution_errors: List[str] = []
    with tempfile.TemporaryDirectory(prefix="odysseus-no-orjson-") as tmpdir:
        tmp = Path(tmpdir)
        for label, req_files in profiles:
            missing = [str(p) for p in req_files if not p.is_file()]
            if missing:
                execution_errors.append(f"Missing requirement file(s) for {label}: {', '.join(missing)}")
                continue
            if len(req_files) == 1:
                input_file = req_files[0]
            else:
                input_file = tmp / f"{label.replace('+', '_')}.in"
                input_file.write_text(
                    "".join(f"-r {p.resolve()}\n" for p in req_files),
                    encoding="utf-8",
                )

            for py_ver in python_versions:
                cmd = [
                    uv_bin,
                    "pip",
                    "compile",
                    str(input_file),
                    "--python-version",
                    py_ver,
                    "--annotation-style",
                    "line",
                    "--no-header",
                ]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
                if proc.returncode != 0:
                    execution_errors.append(
                        f"Failed to resolve {label} for Python {py_ver}: {proc.stderr.strip()}"
                    )
                    continue
                for hit in find_forbidden_in_compiled_output(proc.stdout):
                    violations.append(f"[{label} @ Python {py_ver}] Forbidden package in resolved graph: {hit}")

    return violations, execution_errors


def check_resolved_profiles(
    repo_root: Path = ROOT,
    python_versions: Sequence[str] = DEFAULT_PYTHON_VERSIONS,
) -> List[str]:
    """Compatibility helper returning combined violation and error messages."""
    violations, execution_errors = check_resolved_profiles_detailed(repo_root, python_versions)
    return violations + execution_errors


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--installed",
        action="store_true",
        help="Verify the active Python environment contains no orjson/chromadb distributions or artifacts",
    )
    parser.add_argument(
        "--resolve",
        action="store_true",
        help="Resolve requirements*.txt graphs across supported Python versions and reject orjson/chromadb",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=ROOT,
        help="Repository root containing requirements*.txt (default: script parent)",
    )
    parser.add_argument(
        "--python-versions",
        nargs="+",
        default=list(DEFAULT_PYTHON_VERSIONS),
        help="Python target versions for --resolve checks (default: 3.11.5 3.12 3.14)",
    )
    args = parser.parse_args(argv)
    if not (args.installed or args.resolve):
        parser.error("Select --installed, --resolve, or both")

    violations: List[str] = []
    execution_errors: List[str] = []
    try:
        if args.installed:
            violations.extend(check_installed())
        if args.resolve:
            res_violations, res_errors = check_resolved_profiles_detailed(args.repo_root, args.python_versions)
            violations.extend(res_violations)
            execution_errors.extend(res_errors)
    except Exception as exc:
        print(f"ERROR (guard execution failed): {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if execution_errors:
        for err in execution_errors:
            print(f"ERROR (guard execution failed): {err}", file=sys.stderr)
        for violation in violations:
            print(f"CONTAMINATED: {violation}", file=sys.stderr)
        return EXIT_ERROR

    if violations:
        for violation in violations:
            print(f"CONTAMINATED: {violation}", file=sys.stderr)
        return EXIT_CONTAMINATED

    checks = []
    if args.installed:
        checks.append("installed environment")
    if args.resolve:
        checks.append(f"resolved graphs (Python {', '.join(args.python_versions)})")
    print(f"OK: no orjson or chromadb packages detected in {' and '.join(checks)}.")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
