"""Provenance-verified patched BasicSR / GFPGAN / FaceXLib wheel builder and installer.

Prevents native (non-container) installations of Real-ESRGAN and GFPGAN from
silently pulling vulnerable upstream ``basicsr==1.4.2`` (CVE-2024-27763: Slurm
command injection in ``basicsr/utils/dist_util.py`` and unsafe YAML/eval/exec in
``basicsr/utils/options.py``) from PyPI.

This module mirrors the exact pinned PyPI sdist SHA-256 digests and source
patches in ``docker/build-realesrgan-wheels.sh`` so native installs get the
same verified hardened wheels, with zero silent fallback to unpatched BasicSR.

Usage:
    python -m src.realesrgan_wheel_builder build --out /path/to/wheels
    python -m src.realesrgan_wheel_builder install --target realesrgan
    python -m src.realesrgan_wheel_builder verify
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass, field
from typing import Iterable, Sequence

# Exact pinned sdist specifications matching docker/build-realesrgan-wheels.sh
SDIST_SPECS: tuple[tuple[str, str, str], ...] = (
    (
        "basicsr",
        "1.4.2",
        "b89b595a87ef964cda9913b4d99380ddb6554c965577c0c10cb7b78e31301e87",
    ),
    (
        "gfpgan",
        "1.3.8",
        "21618b06ce8ea6230448cb526b012004f23a9ab956b55c833f69b9fc8a60c4f9",
    ),
    (
        "facexlib",
        "0.3.0",
        "7ae784a520eb52e05583e8bf9f68f77f45083239ac754d646d635017b49e7763",
    ),
)

# Exact SHA-256 digests of patched basicsr security files (matching PR #7231)
EXPECTED_PATCHED_DIST_UTIL_SHA256 = (
    "a0e88e30fd654cf7e8ad776b06d6742cd0cad6a5895325884a584ef8ffb20b39"
)
EXPECTED_PATCHED_OPTIONS_SHA256 = (
    "3a278ea7dd747b96b0176f4ba4f89907dc65a42fa3e3fbf6a87843325928d71e"
)

BASICSR_FAMILY_PACKAGES = frozenset({"realesrgan", "gfpgan", "basicsr", "facexlib"})
ALLOWED_DOWNLOAD_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})

_PEP508_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE)
_PIP_BIN_RE = re.compile(r"^pip(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE)
_UV_BIN_RE = re.compile(r"^uv(?:\.exe)?$", re.IGNORECASE)

_PYTHON_VALUE_SHORT_FLAGS = frozenset({"W", "X", "Q"})
_PYTHON_VALUE_LONG_FLAGS = frozenset({"--check-hash-based-pycs"})

_PIP_GLOBAL_VALUE_FLAGS = frozenset({
    "--cache-dir",
    "--cert",
    "--client-cert",
    "--config-file",
    "--exists-action",
    "--keyring-provider",
    "--log",
    "--log-file",
    "--proxy",
    "--python",
    "--retries",
    "--timeout",
    "--trusted-host",
    "--use-deprecated",
    "--use-feature",
})

_UV_GLOBAL_VALUE_FLAGS = frozenset({
    "--cache-dir",
    "--config-file",
    "--directory",
    "--native-tls",
    "--project",
    "--python",
    "-C",
    "-p",
})

_PIP_INSTALL_VALUE_FLAGS = frozenset({
    "--abi",
    "--cache-dir",
    "--cert",
    "--client-cert",
    "--config-file",
    "--config-settings",
    "--exists-action",
    "--extra-index-url",
    "--find-links",
    "--global-option",
    "--implementation",
    "--index-url",
    "--install-option",
    "--keyring-provider",
    "--log",
    "--log-file",
    "--no-binary",
    "--only-binary",
    "--platform",
    "--prefix",
    "--progress-bar",
    "--proxy",
    "--python",
    "--python-version",
    "--report",
    "--retries",
    "--root",
    "--root-user-action",
    "--src",
    "--target",
    "--timeout",
    "--torch-backend",
    "--trusted-host",
    "--uploaded-prior-to",
    "--use-deprecated",
    "--use-feature",
    "-C",
    "-f",
    "-i",
    "-t",
})

_UNSAFE_BASICSR_INSTALL_FLAGS = frozenset({
    "--extra-index-url",
    "--find-links",
    "--force-reinstall",
    "--ignore-installed",
    "--index-url",
    "--no-deps",
    "--no-index",
    "--pre",
    "--target",
    "-I",
    "-f",
    "-i",
    "-t",
})

_REQUIREMENT_FILE_FLAGS = frozenset({"-r", "--requirement", "--requirements-from-script"})
_CONSTRAINT_FILE_FLAGS = frozenset({"-c", "--constraint"})
_EDITABLE_FLAGS = frozenset({"-e", "--editable"})

# Short install options that take a value. pip (optparse) and uv (clap) both
# accept clusters such as ``-Ur reqs.txt``: the first value-taking letter
# consumes the rest of the cluster, or the next token when nothing is left.
_PIP_INSTALL_SHORT_VALUE_LETTERS = frozenset({"r", "c", "e", "t", "C", "i", "f"})

# Long options pip also accepts as any unambiguous prefix (``--const``,
# ``--requirements-f=s.py``). Resolved by prefix so an abbreviation cannot slip
# past the requirement, constraint and editable checks. A prefix shared with
# another pip option is rejected by pip itself, so failing closed on it is safe.
_PIP_INSTALL_PREFIX_MATCHED_LONG_FLAGS = (
    "--requirement",
    "--requirements-from-script",
    "--constraint",
    "--editable",
)
_PIP_INSTALL_LONG_VALUE_FLAGS = frozenset(
    _PIP_INSTALL_VALUE_FLAGS | _REQUIREMENT_FILE_FLAGS | _CONSTRAINT_FILE_FLAGS | _EDITABLE_FLAGS
)


@dataclass(frozen=True)
class BasicSRInstallInspection:
    """Structured analysis of a pip install invocation for BasicSR security policy."""

    is_pip_install: bool
    targets: tuple[str, ...] = ()
    editable_targets: tuple[str, ...] = ()
    direct_or_vcs_targets: tuple[str, ...] = ()
    other_targets: tuple[str, ...] = ()
    uses_requirement_file: bool = False
    uses_constraint_file: bool = False
    unsafe_flags: tuple[str, ...] = ()
    unsupported_reasons: tuple[str, ...] = ()

_OLD_EXEC = "exec(compile(f.read(), version_file, 'exec'))"
_NEW_EXEC = "_ver_ns = {}\n        exec(compile(f.read(), version_file, 'exec'), _ver_ns)"
_OLD_RET = "return locals()['__version__']"
_NEW_RET = "return _ver_ns['__version__']"

_OLD_SLURM = "    addr = subprocess.getoutput(f'scontrol show hostname {node_list} | head -n1')"
_NEW_SLURM = "\n".join([
    "    if not node_list or len(node_list) > 4096 or node_list.startswith('-') or any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in node_list):",
    "        raise ValueError('Invalid SLURM_NODELIST')",
    "    try:",
    "        result = subprocess.run(['scontrol', 'show', 'hostname', node_list], check=True, capture_output=True, text=True, timeout=10)",
    "    except (OSError, subprocess.SubprocessError) as exc:",
    "        raise RuntimeError('Unable to resolve SLURM_NODELIST using scontrol') from exc",
    "    hosts = result.stdout.splitlines()",
    "    if not hosts:",
    "        raise RuntimeError('scontrol returned no hostnames')",
    "    addr = hosts[0].strip()",
    "    if not addr or len(addr) > 253:",
    "        raise RuntimeError('scontrol returned an invalid hostname')",
    "    hostname = addr[:-1] if addr.endswith('.') else addr",
    "    labels = hostname.split('.')",
    "    if any(not label or len(label) > 63 or not label[0].isascii() or not label[0].isalnum() or not label[-1].isascii() or not label[-1].isalnum() or any(not (c.isascii() and (c.isalnum() or c == '-')) for c in label) for label in labels):",
    "        raise RuntimeError('scontrol returned an invalid hostname')",
])

_OLD_YAML = """    try:
        from yaml import CDumper as Dumper
        from yaml import CLoader as Loader
    except ImportError:
        from yaml import Dumper, Loader

    _mapping_tag = yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG

    def dict_representer(dumper, data):
        return dumper.represent_dict(data.items())

    def dict_constructor(loader, node):
        return OrderedDict(loader.construct_pairs(node))

    Dumper.add_representer(OrderedDict, dict_representer)
    Loader.add_constructor(_mapping_tag, dict_constructor)
    return Loader, Dumper"""

_NEW_YAML = """    try:
        from yaml import CSafeDumper as BaseDumper
        from yaml import CSafeLoader as BaseLoader
    except ImportError:
        from yaml import SafeDumper as BaseDumper
        from yaml import SafeLoader as BaseLoader

    class OrderedSafeLoader(BaseLoader):
        pass

    class OrderedSafeDumper(BaseDumper):
        pass

    _mapping_tag = yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG

    def dict_representer(dumper, data):
        return dumper.represent_dict(data.items())

    def dict_constructor(loader, node):
        return OrderedDict(loader.construct_pairs(node))

    OrderedSafeDumper.add_representer(OrderedDict, dict_representer)
    OrderedSafeLoader.add_constructor(_mapping_tag, dict_constructor)
    return OrderedSafeLoader, OrderedSafeDumper"""

_OLD_EVAL = """    # list
    if value.startswith('['):
        return eval(value)"""

_NEW_EVAL = """    # list
    if value.startswith('['):
        parsed = ast.literal_eval(value)
        if not isinstance(parsed, list):
            raise ValueError('Expected a list literal')
        return parsed"""

_OLD_KEY_EXEC = """            keys, value = entry.split('=')
            keys, value = keys.strip(), value.strip()
            value = _postprocess_yml_value(value)
            eval_str = 'opt'
            for key in keys.split(':'):
                eval_str += f'["{key}"]'
            eval_str += '=value'
            # using exec function
            exec(eval_str)"""

_NEW_KEY_EXEC = """            if '=' not in entry:
                raise ValueError(f'Invalid --force_yml entry (missing "="): {entry}')
            keys, value = entry.split('=', 1)
            keys, value = keys.strip(), value.strip()
            value = _postprocess_yml_value(value)
            key_parts = keys.split(':')
            target = opt
            for key in key_parts[:-1]:
                if not isinstance(target, dict) or key not in target:
                    raise KeyError(key)
                target = target[key]
            if not isinstance(target, dict) or key_parts[-1] not in target:
                raise KeyError(key_parts[-1])
            target[key_parts[-1]] = value"""


class BasicSRSecurityError(RuntimeError):
    """Raised when patched BasicSR wheel verification or installation fails."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _match_basicsr_in_path_or_url(cleaned: str) -> str:
    lower = cleaned.lower()
    for pkg in BASICSR_FAMILY_PACKAGES:
        if re.search(rf"(?:^|[/\\#=@:\s._-]){re.escape(pkg)}(?:$|[^a-z0-9])", lower):
            return pkg
    return ""


def _is_direct_url_or_path_spec(cleaned: str) -> bool:
    if (
        "://" in cleaned
        or cleaned.startswith(("git+", "hg+", "svn+", "bzr+", "file:", "/", "./", "../", "~/", ".\\", "..\\"))
        or " @ " in cleaned
        or "@" in cleaned.split("[", 1)[0]
    ):
        return True
    lower = cleaned.lower()
    if lower.endswith((".whl", ".tar.gz", ".tgz", ".zip", ".tar.bz2", ".tar.xz")):
        return True
    if "/" in cleaned or "\\" in cleaned:
        return True
    return False


def _normalize_pkg_name(token: str) -> str:
    """Normalize a PEP 508 requirement, VCS/URL, or local path token."""
    cleaned = token.strip().strip("'\"")
    if not cleaned or cleaned.startswith("-"):
        return ""
    if _is_direct_url_or_path_spec(cleaned):
        # Handle PEP 508 `pkg @ url` first so explicit package name wins.
        if "@" in cleaned:
            left = cleaned.split("@", 1)[0].strip()
            m_left = _PEP508_NAME_RE.match(left)
            if m_left:
                norm_left = re.sub(r"[-_.]+", "-", m_left.group(1).lower())
                if norm_left in BASICSR_FAMILY_PACKAGES:
                    return norm_left
        return _match_basicsr_in_path_or_url(cleaned)
    m = _PEP508_NAME_RE.match(cleaned)
    if not m:
        return ""
    return re.sub(r"[-_.]+", "-", m.group(1).lower())


def _consume_pip_global_options(tokens: list[str], start: int) -> int | None:
    """Advance past pip global options until the `install` subcommand."""
    i = start
    while i < len(tokens):
        tok = tokens[i]
        if tok == "install":
            return i + 1
        if not tok.startswith("-"):
            # Another pip subcommand (e.g., uninstall, show, freeze, wheel)
            return None
        opt_name = tok.split("=", 1)[0]
        if "=" not in tok and opt_name in _PIP_GLOBAL_VALUE_FLAGS and i + 1 < len(tokens):
            i += 2
            continue
        i += 1
    return None


def parse_pip_install_invocation(cmd: str) -> list[str] | None:
    """Return the argument list after `install` if `cmd` invokes pip install, else None.

    Recognizes:
    - `pip [global-opts] install ...` / `pip3 ...` / `pip3.X ...`
    - `python [py-opts] -m pip [global-opts] install ...` (including `-um pip`, `-mpip`)
    - `uv [uv-opts] pip [global-opts] install ...`
    with optional leading `VAR=VALUE` environment assignments.
    """
    if not cmd or not cmd.strip():
        return None
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    if not tokens:
        return None

    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return None

    base = os.path.basename(tokens[idx])

    if _PIP_BIN_RE.match(base):
        after_install = _consume_pip_global_options(tokens, idx + 1)
        return tokens[after_install:] if after_install is not None else None

    if _UV_BIN_RE.match(base):
        i = idx + 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "pip":
                after_install = _consume_pip_global_options(tokens, i + 1)
                return tokens[after_install:] if after_install is not None else None
            if not tok.startswith("-"):
                return None
            opt_name = tok.split("=", 1)[0]
            if "=" not in tok and opt_name in _UV_GLOBAL_VALUE_FLAGS and i + 1 < len(tokens):
                i += 2
                continue
            i += 1
        return None

    if _PYTHON_BIN_RE.match(base):
        i = idx + 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--" or not tok.startswith("-") or tok == "-":
                return None
            if tok.startswith("--"):
                opt_name = tok.split("=", 1)[0]
                if "=" not in tok and opt_name in _PYTHON_VALUE_LONG_FLAGS and i + 1 < len(tokens):
                    i += 2
                    continue
                i += 1
                continue
            cluster = tok[1:]
            consumed_next = False
            for pos, ch in enumerate(cluster):
                if ch == "c":
                    return None
                if ch == "m":
                    mod_name = cluster[pos + 1:]
                    next_idx = i + 1
                    if not mod_name:
                        if next_idx >= len(tokens):
                            return None
                        mod_name = tokens[next_idx]
                        next_idx += 1
                    if mod_name == "pip":
                        after_install = _consume_pip_global_options(tokens, next_idx)
                        return tokens[after_install:] if after_install is not None else None
                    return None
                if ch in _PYTHON_VALUE_SHORT_FLAGS:
                    if pos + 1 >= len(cluster) and i + 1 < len(tokens):
                        consumed_next = True
                    break
            i += 2 if consumed_next else 1
    return None


def is_pip_install_command(cmd: str) -> bool:
    """Return True if `cmd` is a pip/uv-pip install invocation."""
    return parse_pip_install_invocation(cmd) is not None


def _canonical_pip_long_option(name: str) -> str:
    """Resolve a pip long-option abbreviation for the options we must not miss."""
    if name in _PIP_INSTALL_LONG_VALUE_FLAGS or len(name) <= 2:
        return name
    for full in _PIP_INSTALL_PREFIX_MATCHED_LONG_FLAGS:
        if full.startswith(name):
            return full
    return name


def _split_pip_install_options(install_args: Sequence[str]) -> list[str]:
    """Rewrite install arguments so every option is its own token.

    ``-Uqr reqs.txt`` becomes ``-U -q -r reqs.txt``, ``-ebasicsr`` becomes
    ``-e basicsr`` and ``--const=c.txt`` becomes ``--constraint=c.txt``.
    Option values and everything after ``--`` are passed through untouched.
    """
    out: list[str] = []
    i = 0
    while i < len(install_args):
        tok = install_args[i]
        if tok == "--":
            out.extend(install_args[i:])
            break
        if tok.startswith("--"):
            name, eq, value = tok.partition("=")
            canon = _canonical_pip_long_option(name)
            out.append(canon + eq + value)
            if not eq and canon in _PIP_INSTALL_LONG_VALUE_FLAGS and i + 1 < len(install_args):
                out.append(install_args[i + 1])
                i += 1
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            cluster = tok[1:]
            for pos, ch in enumerate(cluster):
                out.append("-" + ch)
                if ch in _PIP_INSTALL_SHORT_VALUE_LETTERS:
                    rest = cluster[pos + 1:]
                    if rest:
                        out.append(rest)
                    elif i + 1 < len(install_args):
                        out.append(install_args[i + 1])
                        i += 1
                    break
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


def inspect_pip_install_basicsr_policy(cmd: str) -> BasicSRInstallInspection:
    """Analyze a pip install command for BasicSR-family targets and unsafe modes."""
    install_args = parse_pip_install_invocation(cmd)
    if install_args is None:
        return BasicSRInstallInspection(is_pip_install=False)
    install_args = _split_pip_install_options(install_args)

    targets: list[str] = []
    editable_targets: list[str] = []
    direct_or_vcs_targets: list[str] = []
    other_targets: list[str] = []
    unsafe_flags: list[str] = []
    uses_requirement_file = False
    uses_constraint_file = False

    def _record_spec(spec: str, *, editable: bool) -> None:
        cleaned = spec.strip().strip("'\"")
        if not cleaned:
            return
        is_direct = _is_direct_url_or_path_spec(cleaned)
        norm = _normalize_pkg_name(cleaned)
        if norm in BASICSR_FAMILY_PACKAGES:
            if norm not in targets:
                targets.append(norm)
            if editable and norm not in editable_targets:
                editable_targets.append(norm)
            if is_direct and norm not in direct_or_vcs_targets:
                direct_or_vcs_targets.append(norm)
        else:
            if cleaned not in other_targets:
                other_targets.append(cleaned)

    i = 0
    positional_only = False
    while i < len(install_args):
        tok = install_args[i]
        if positional_only:
            _record_spec(tok, editable=False)
            i += 1
            continue
        if tok == "--":
            positional_only = True
            i += 1
            continue
        opt_name = tok.split("=", 1)[0]
        if tok in _EDITABLE_FLAGS:
            if i + 1 < len(install_args):
                _record_spec(install_args[i + 1], editable=True)
                i += 2
            else:
                i += 1
            continue
        if opt_name in _EDITABLE_FLAGS and "=" in tok:
            _record_spec(tok.split("=", 1)[1], editable=True)
            i += 1
            continue

        if opt_name in _REQUIREMENT_FILE_FLAGS:
            uses_requirement_file = True
            i += 2 if "=" not in tok and i + 1 < len(install_args) else 1
            continue

        if opt_name in _CONSTRAINT_FILE_FLAGS:
            uses_constraint_file = True
            i += 2 if "=" not in tok and i + 1 < len(install_args) else 1
            continue

        if tok.startswith("-"):
            opt_name = tok.split("=", 1)[0]
            if opt_name in _UNSAFE_BASICSR_INSTALL_FLAGS and opt_name not in unsafe_flags:
                unsafe_flags.append(opt_name)
            if "=" not in tok and opt_name in _PIP_INSTALL_VALUE_FLAGS and i + 1 < len(install_args):
                i += 2
                continue
            i += 1
            continue

        _record_spec(tok, editable=False)
        i += 1

    unsupported_reasons: list[str] = []
    if targets:
        if editable_targets:
            unsupported_reasons.append(
                f"editable installation (-e/--editable) of BasicSR-family package(s) "
                f"({', '.join(editable_targets)}) is blocked"
            )
        if direct_or_vcs_targets:
            unsupported_reasons.append(
                f"direct URL, VCS, or local path installation of BasicSR-family package(s) "
                f"({', '.join(direct_or_vcs_targets)}) is blocked"
            )
        if unsafe_flags:
            unsupported_reasons.append(
                f"custom pip resolver/index flag(s) ({', '.join(unsafe_flags)}) cannot be "
                f"combined with BasicSR-family package installs"
            )
        if uses_requirement_file or uses_constraint_file:
            unsupported_reasons.append(
                "requirements/constraints files (-r/-c) cannot be combined with BasicSR-family package installs"
            )
        if other_targets:
            unsupported_reasons.append(
                "BasicSR-family packages must be installed separately from unrelated packages"
            )

    return BasicSRInstallInspection(
        is_pip_install=True,
        targets=tuple(targets),
        editable_targets=tuple(editable_targets),
        direct_or_vcs_targets=tuple(direct_or_vcs_targets),
        other_targets=tuple(other_targets),
        uses_requirement_file=uses_requirement_file,
        uses_constraint_file=uses_constraint_file,
        unsafe_flags=tuple(unsafe_flags),
        unsupported_reasons=tuple(unsupported_reasons),
    )


def detect_basicsr_family_targets(cmd: str) -> list[str]:
    """Return unique BasicSR-family package names referenced in a pip install command."""
    return list(inspect_pip_install_basicsr_policy(cmd).targets)


def build_local_install_command(
    original_cmd: str,
    *,
    targets: Sequence[str],
    python_exe: str | None = None,
) -> str:
    """Rewrite a local pip install command for BasicSR-family packages to use the verified wheel builder."""
    if not targets:
        raise BasicSRSecurityError("No BasicSR-family target specified")
    py = python_exe or sys.executable
    script_path = Path(__file__).resolve()
    try:
        tokens = shlex.split(original_cmd)
    except ValueError:
        tokens = original_cmd.split()
    use_user = "--user" in tokens
    use_break = "--break-system-packages" in tokens
    argv = [py, str(script_path), "install"]
    for t in targets:
        if t not in BASICSR_FAMILY_PACKAGES:
            raise BasicSRSecurityError(f"Unsupported BasicSR-family target: {t}")
        argv.extend(["--target", t])
    if use_user:
        argv.append("--user")
    if use_break:
        argv.append("--break-system-packages")
    return shlex.join(argv)


def _validate_https_download_url(url: str) -> None:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise BasicSRSecurityError(f"Refusing non-HTTPS sdist URL: {url}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_DOWNLOAD_HOSTS:
        raise BasicSRSecurityError(f"Refusing sdist download from untrusted host: {host}")


def _fetch_https_bytes(url: str, timeout: int = 30) -> bytes:
    _validate_https_download_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "odysseus-realesrgan-wheel-builder/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        _validate_https_download_url(final_url)
        return resp.read()


def _safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk() or member.isdev():
                raise BasicSRSecurityError(f"Refusing unsafe tar member {member.name!r} in {archive_path.name}")
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                raise BasicSRSecurityError(f"Refusing path traversal tar member {member.name!r}")
            target = (dest_resolved / member.name).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError as exc:
                raise BasicSRSecurityError(f"Tar member escapes extraction directory: {member.name!r}") from exc
        tf.extractall(dest_resolved)


def patch_extracted_sources(work_dir: Path) -> None:
    """Apply PEP 667 and CVE-2024-27763 security patches to extracted sdist trees.

    Matches docker/build-realesrgan-wheels.sh exactly and verifies the resulting
    Python ASTs and patched file content.
    """
    patched_setups = 0
    for setup_py in sorted(work_dir.glob("*/setup.py")):
        src = setup_py.read_text(encoding="utf-8")
        if _OLD_EXEC in src and _OLD_RET in src:
            updated = src.replace(_OLD_EXEC, _NEW_EXEC).replace(_OLD_RET, _NEW_RET)
            ast.parse(updated)
            setup_py.write_text(updated, encoding="utf-8")
            patched_setups += 1
    if patched_setups != 3:
        raise BasicSRSecurityError(f"Expected to patch 3 setup.py files, patched {patched_setups}")

    dist_util = work_dir / "basicsr-1.4.2" / "basicsr" / "utils" / "dist_util.py"
    if not dist_util.is_file():
        raise BasicSRSecurityError(f"Missing expected file: {dist_util}")
    dist_src = dist_util.read_text(encoding="utf-8")
    if dist_src.count(_OLD_SLURM) != 1:
        raise BasicSRSecurityError("Expected exactly 1 vulnerable scontrol call in basicsr/utils/dist_util.py")
    patched_dist = dist_src.replace(_OLD_SLURM, _NEW_SLURM)
    ast.parse(patched_dist)
    dist_util.write_text(patched_dist, encoding="utf-8")

    options_py = work_dir / "basicsr-1.4.2" / "basicsr" / "utils" / "options.py"
    if not options_py.is_file():
        raise BasicSRSecurityError(f"Missing expected file: {options_py}")
    opt_src = options_py.read_text(encoding="utf-8")
    if opt_src.count("import argparse\n") != 1:
        raise BasicSRSecurityError("Unexpected basicsr/utils/options.py header structure")
    if opt_src.count(_OLD_YAML) != 1 or opt_src.count(_OLD_EVAL) != 1 or opt_src.count(_OLD_KEY_EXEC) != 1:
        raise BasicSRSecurityError("Expected vulnerable patterns not found in basicsr/utils/options.py")
    patched_opt = (
        opt_src.replace("import argparse\n", "import argparse\nimport ast\n", 1)
        .replace(_OLD_YAML, _NEW_YAML, 1)
        .replace(_OLD_EVAL, _NEW_EVAL, 1)
        .replace(_OLD_KEY_EXEC, _NEW_KEY_EXEC, 1)
    )
    ast.parse(patched_opt)
    options_py.write_text(patched_opt, encoding="utf-8")


def _verify_basicsr_files_hardened(dist_util_path: Path, options_path: Path, *, require_exact_sha: bool = True) -> bool:
    if not dist_util_path.is_file() or not options_path.is_file():
        return False
    if dist_util_path.is_symlink() or options_path.is_symlink():
        return False
    dist_bytes = dist_util_path.read_bytes()
    opt_bytes = options_path.read_bytes()
    if require_exact_sha:
        if _sha256_bytes(dist_bytes) != EXPECTED_PATCHED_DIST_UTIL_SHA256:
            return False
        if _sha256_bytes(opt_bytes) != EXPECTED_PATCHED_OPTIONS_SHA256:
            return False
    dist_text = dist_bytes.decode("utf-8", errors="replace")
    opt_text = opt_bytes.decode("utf-8", errors="replace")
    if "subprocess.getoutput(" in dist_text:
        return False
    if "subprocess.run(['scontrol', 'show', 'hostname', node_list]" not in dist_text:
        return False
    if "OrderedSafeLoader" not in opt_text or "ast.literal_eval(" not in opt_text:
        return False
    if "exec(eval_str)" in opt_text or "from yaml import CLoader as Loader" in opt_text:
        return False
    return True


def verify_installed_basicsr_hardened(python_exe: str | None = None) -> tuple[bool, str]:
    """Verify that basicsr installed in ``python_exe`` matches the hardened patched files."""
    py = python_exe or sys.executable
    probe = (
        "import importlib.util, json, pathlib; "
        "spec = importlib.util.find_spec('basicsr'); "
        "print(json.dumps({'origin': spec.origin if spec else None, "
        "'locs': list(spec.submodule_search_locations) if (spec and spec.submodule_search_locations) else []}))"
    )
    try:
        proc = subprocess.run(
            [py, "-c", probe],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Failed to probe basicsr installation: {type(exc).__name__}"
    if proc.returncode != 0:
        return False, "Unable to locate basicsr in target Python environment"
    try:
        info = json.loads(proc.stdout.strip() or "{}")
    except json.JSONDecodeError:
        return False, "Invalid probe output when checking basicsr installation"
    roots: list[Path] = []
    if info.get("locs"):
        roots.extend(Path(p) for p in info["locs"])
    elif info.get("origin"):
        roots.append(Path(info["origin"]).parent)
    if not roots:
        return False, "basicsr is not installed"
    for root in roots:
        dist_util = root / "utils" / "dist_util.py"
        options_py = root / "utils" / "options.py"
        if _verify_basicsr_files_hardened(dist_util, options_py, require_exact_sha=True):
            return True, f"Verified hardened basicsr at {root}"
    return False, (
        "Installed basicsr does not match verified patched SHA-256 digests "
        "(CVE-2024-27763 protection missing)"
    )


def build_patched_wheels(
    output_dir: Path,
    *,
    python_exe: str | None = None,
    sdist_cache_dir: Path | None = None,
    fetcher=_fetch_https_bytes,
) -> list[Path]:
    """Download/verify pinned sdists, apply security patches, and build patched wheels."""
    py = python_exe or sys.executable
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="odysseus-basicsr-wheels-") as tmp:
        work = Path(tmp)
        for name, ver, expected_sha in SDIST_SPECS:
            expected_sha = expected_sha.lower()
            tar_name = f"{name}-{ver}.tar.gz"
            archive_path = work / tar_name
            if sdist_cache_dir is not None:
                cached = sdist_cache_dir / tar_name
                if not cached.is_file():
                    raise BasicSRSecurityError(f"Missing sdist in offline cache: {cached}")
                raw = cached.read_bytes()
            else:
                meta_url = f"https://pypi.org/pypi/{name}/{ver}/json"
                meta_bytes = fetcher(meta_url)
                meta = json.loads(meta_bytes.decode("utf-8"))
                sdist_url = None
                for item in meta.get("urls", []):
                    if item.get("packagetype") == "sdist":
                        actual_meta_sha = str(item.get("digests", {}).get("sha256", "")).lower()
                        if actual_meta_sha != expected_sha:
                            raise BasicSRSecurityError(
                                f"PyPI metadata SHA-256 mismatch for {name}=={ver}: "
                                f"{actual_meta_sha} != {expected_sha}"
                            )
                        sdist_url = item.get("url")
                        break
                if not sdist_url:
                    raise BasicSRSecurityError(f"No sdist found on PyPI for {name}=={ver}")
                raw = fetcher(sdist_url)

            actual_sha = _sha256_bytes(raw)
            if actual_sha != expected_sha:
                raise BasicSRSecurityError(
                    f"Downloaded sdist SHA-256 mismatch for {name}=={ver}: "
                    f"{actual_sha} != {expected_sha}"
                )
            archive_path.write_bytes(raw)
            _safe_extract_tar_gz(archive_path, work)
            archive_path.unlink()

        patch_extracted_sources(work)

        dist_util = work / "basicsr-1.4.2" / "basicsr" / "utils" / "dist_util.py"
        options_py = work / "basicsr-1.4.2" / "basicsr" / "utils" / "options.py"
        if not _verify_basicsr_files_hardened(dist_util, options_py, require_exact_sha=True):
            raise BasicSRSecurityError(
                "Patched basicsr files failed post-patch SHA-256 verification; aborting wheel build"
            )

        src_dirs = [
            str(work / "basicsr-1.4.2"),
            str(work / "gfpgan-1.3.8"),
            str(work / "facexlib-0.3.0"),
        ]
        cmd = [py, "-m", "pip", "wheel", "--no-deps", "-w", str(output_dir), *src_dirs]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise BasicSRSecurityError(f"Failed to build patched BasicSR wheels: {detail}")

    wheels = sorted(output_dir.glob("*.whl"))
    if len(wheels) < 3:
        raise BasicSRSecurityError(f"Expected 3 patched wheels in {output_dir}, found {len(wheels)}")
    return wheels


def _pip_supports_break_system_packages(python_exe: str) -> bool:
    try:
        proc = subprocess.run(
            [python_exe, "-m", "pip", "install", "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return "--break-system-packages" in (proc.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return False


def install_realesrgan_family(
    targets: Iterable[str],
    *,
    python_exe: str | None = None,
    use_user: bool = False,
    break_system_packages: bool = False,
    sdist_cache_dir: Path | None = None,
    fetcher=_fetch_https_bytes,
    runner=subprocess.run,
) -> tuple[bool, str]:
    """Install BasicSR-family targets using provenance-verified patched wheels only.

    Never falls back to unpatched upstream BasicSR from PyPI. If post-install
    verification detects unpatched basicsr, uninstalls basicsr and returns failure.
    """
    py = python_exe or sys.executable
    target_list = []
    for raw_t in targets:
        t = _normalize_pkg_name(raw_t)
        if t not in BASICSR_FAMILY_PACKAGES:
            return False, f"Unsupported BasicSR-family target: {raw_t!r}"
        if t not in target_list:
            target_list.append(t)
    if not target_list:
        return False, "No BasicSR-family target specified"

    extra_flags: list[str] = []
    if use_user:
        extra_flags.append("--user")
    if break_system_packages and _pip_supports_break_system_packages(py):
        extra_flags.append("--break-system-packages")

    already_hardened, _reason = verify_installed_basicsr_hardened(py)

    with tempfile.TemporaryDirectory(prefix="odysseus-basicsr-install-") as tmp:
        tmp_path = Path(tmp)
        wheel_dir = tmp_path / "wheels"
        if not already_hardened:
            try:
                wheels = build_patched_wheels(
                    wheel_dir,
                    python_exe=py,
                    sdist_cache_dir=sdist_cache_dir,
                    fetcher=fetcher,
                )
            except Exception as exc:
                return False, (
                    f"Refused unsafe upstream BasicSR fallback because patched wheel build failed: {exc}"
                )

            install_patched_cmd = [
                py,
                "-m",
                "pip",
                "install",
                "--no-cache-dir",
                "--no-deps",
                "--force-reinstall",
                "--no-index",
                "--find-links",
                str(wheel_dir),
                *extra_flags,
                *(str(w) for w in wheels),
            ]
            proc = runner(install_patched_cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()[-400:]
                return False, f"Failed to install patched BasicSR wheels (no upstream fallback): {detail}"

        # Install remaining runtime dependencies (e.g. realesrgan, torch, opencv)
        # while pinning basicsr/gfpgan/facexlib so pip never replaces patched wheels.
        constraint_file = tmp_path / "basicsr-constraints.txt"
        constraint_file.write_text(
            "basicsr==1.4.2\ngfpgan==1.3.8\nfacexlib==0.3.0\n",
            encoding="utf-8",
        )
        dep_targets = [t for t in target_list if t in {"realesrgan", "gfpgan"}]
        if dep_targets:
            install_deps_cmd = [
                py,
                "-m",
                "pip",
                "install",
                "--no-cache-dir",
                "--upgrade-strategy",
                "only-if-needed",
                "-c",
                str(constraint_file),
                *extra_flags,
                *dep_targets,
            ]
            proc = runner(install_deps_cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()[-400:]
                return False, f"Failed to install Real-ESRGAN runtime dependencies: {detail}"

    verified, msg = verify_installed_basicsr_hardened(py)
    if not verified:
        # Fail closed: remove any unpatched basicsr so vulnerable code never remains installed.
        runner([py, "-m", "pip", "uninstall", "-y", "basicsr"], capture_output=True, text=True, check=False)
        return False, (
            f"Post-install verification failed ({msg}); removed basicsr to prevent "
            "vulnerable upstream BasicSR (CVE-2024-27763) from remaining installed."
        )
    return True, f"Installed {', '.join(target_list)} with verified patched BasicSR ({msg})."


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and install verified patched BasicSR/Real-ESRGAN wheels.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="Build patched basicsr/gfpgan/facexlib wheels")
    p_build.add_argument("--out", required=True, help="Output wheel directory")
    p_build.add_argument("--sdist-cache", default=None, help="Optional offline sdist directory")

    p_install = sub.add_parser("install", help="Install targets with verified patched BasicSR wheels")
    p_install.add_argument("--target", action="append", required=True, help="Package target (realesrgan/gfpgan/basicsr/facexlib)")
    p_install.add_argument("--user", action="store_true", help="Pass --user to pip install")
    p_install.add_argument("--break-system-packages", action="store_true", help="Pass --break-system-packages when supported")
    p_install.add_argument("--sdist-cache", default=None, help="Optional offline sdist directory")

    sub.add_parser("verify", help="Verify installed basicsr matches hardened patched digests")

    args = parser.parse_args(argv)
    if args.command == "build":
        try:
            wheels = build_patched_wheels(
                Path(args.out),
                sdist_cache_dir=Path(args.sdist_cache) if args.sdist_cache else None,
            )
            for w in wheels:
                print(w)
            return 0
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    if args.command == "install":
        ok, msg = install_realesrgan_family(
            args.target,
            use_user=args.user,
            break_system_packages=args.break_system_packages,
            sdist_cache_dir=Path(args.sdist_cache) if args.sdist_cache else None,
        )
        stream = sys.stdout if ok else sys.stderr
        print(msg, file=stream)
        return 0 if ok else 1
    if args.command == "verify":
        ok, msg = verify_installed_basicsr_hardened()
        stream = sys.stdout if ok else sys.stderr
        print(msg, file=stream)
        return 0 if ok else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
