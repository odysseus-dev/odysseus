"""cookbook_helpers.py — validators + small helpers shared by the cookbook routes.
Extracted from cookbook_routes.py; the routes module imports the symbols it needs."""

import base64
import json
import logging
import ntpath
import os
import posixpath
import re
import secrets
import shlex
import shutil
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel, Field

from routes._validators import validate_remote_host, validate_ssh_port
from routes.cookbook_output import HF_PARTIAL_BLOB_HELPER
from core.platform_compat import _scp_exec_argv, _ssh_exec_argv

logger = logging.getLogger(__name__)


# HuggingFace repo IDs are <org>/<name>, both alphanumerics plus ._-
# Rejecting anything else up front closes off shell-interpolation vectors.
_REPO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
# Cached models scanned from a custom/local model dir are keyed by their leaf
# folder name (no slash), e.g. `DeepSeek-R1-UD-IQ4_XS`. The serve command uses
# the real on-disk path separately; this identifier is only for UI/task
# bookkeeping, so serving should accept the same safe glyph set as repo IDs.
_LOCAL_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# Ollama model names include tags, e.g. `qwen2.5:0.5b` or `llama3.2:latest`.
# Some registries also use a namespace path. Keep this shell-safe: no spaces,
# quotes, `$`, `;`, `&`, pipes, or redirects.
_OLLAMA_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,200}$")
# Include pattern is a glob: allow typical safe glyphs only.
_INCLUDE_RE = re.compile(r"^[A-Za-z0-9._\-*?/\[\]]+$")
# HF tokens and API tokens are url-safe base64-like.
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]+$")
# Session IDs we mint look like "cookbook-deadbeef" or "serve-deadbeef".
# Anything beyond plain alphanumerics + dash + underscore could break out
# of the shell/PowerShell contexts the value lands in.
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_GPU_LIST_RE = re.compile(r"^\d+(?:,\d+)*$")
# A download target directory. Absolute or ~-relative path; safe path glyphs
# only (no quotes or shell metacharacters). Spaces are allowed because command
# builders pass the value through quoted shell/Python contexts. The character
# class uses ``\w`` — Unicode word characters under Python 3's default str
# matching — so non-ASCII folder names pass validation too: Cyrillic, accented
# Latin, CJK, e.g. ``/Volumes/Модели`` or ``D:\AI Models\Модели``. This stays
# shell-safe: none of ``; & | ` $ '' "" () {}`` newlines etc. are in ``[\w. -]``,
# so injection vectors remain rejected. A leading ~ is expanded to $HOME at
# command-build time. (Drive letters stay ASCII: ``[A-Za-z]:``.)
_LOCAL_DIR_RE = re.compile(r"^~?(?:/[\w. -]*)+$|^~$")
_WINDOWS_LOCAL_DIR_RE = re.compile(r"^[A-Za-z]:[\\/](?:[\w. -]+(?:[\\/][\w. -]+)*[\\/]?)?$")
_WINDOWS_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _git_bash_path(path: str) -> str:
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", path)
    if not m:
        return path
    drive, rest = m.groups()
    return f"/{drive.lower()}/{rest.replace(chr(92), '/')}"


def _validate_repo_id(v: str | None) -> str:
    if not v or not _REPO_ID_RE.match(v):
        raise HTTPException(400, "Invalid repo_id — must be <org>/<name> using [A-Za-z0-9._-]")
    return v


def _validate_serve_model_id(v: str | None) -> str:
    if not v:
        raise HTTPException(400, "repo_id is required")
    if _REPO_ID_RE.match(v) or _LOCAL_MODEL_ID_RE.match(v) or _OLLAMA_MODEL_ID_RE.match(v):
        return v
    raise HTTPException(400, "Invalid repo_id — must be <org>/<name>, an Ollama name:tag, or a cached local model id")


def _validate_include(v: str | None) -> str | None:
    if v is None or v == "":
        return None
    if not _INCLUDE_RE.match(v):
        raise HTTPException(400, "Invalid include pattern")
    return v


def _validate_token(v: str | None) -> str | None:
    if v is None or v == "":
        return None
    if not _TOKEN_RE.match(v):
        raise HTTPException(400, "Invalid token characters")
    return v


def load_stored_hf_token(*, state_path: Path | str | None = None) -> str:
    """Return the decrypted HF token from cookbook_state.json, else env fallback."""
    path = Path(state_path) if state_path else Path(os.environ.get("DATA_DIR", "data")) / "cookbook_state.json"
    token = ""
    if path.exists():
        try:
            from core.optional_json import read_optional_json
            state = read_optional_json(path, store="cookbook")
            env = state.get("env") if isinstance(state, dict) else {}
            if isinstance(env, dict) and env.get("hfToken"):
                from src.secret_storage import decrypt
                token = decrypt(env.get("hfToken") or "")
        except Exception:
            token = ""
    if not token:
        token = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    return token


def save_stored_hf_token(token: str, *, state_path: Path | str | None = None) -> str:
    """Store the Cookbook Hugging Face token in cookbook_state.json, encrypted.

    This is the only path that can persist the token typed in
    Cookbook -> Settings: the debounced state sync strips ``env.hfToken``
    from every request it sends, so the generic state save never receives it
    (#6361). Everything else that reads the token goes through
    :func:`load_stored_hf_token`.

    Raises HTTPException(400) for an empty or badly-charactered token: a clear
    is deliberately not offered here, so no stray empty save can drop a working
    token, and an unreadable state file is left untouched rather than rewritten
    as a single-key file (which would drop the user's tasks and servers).
    """
    path = Path(state_path) if state_path else Path(os.environ.get("DATA_DIR", "data")) / "cookbook_state.json"
    value = (token or "").strip()
    if not value:
        raise HTTPException(400, "A token is required — this endpoint stores or replaces, it does not clear")
    _validate_token(value)

    state: dict = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            raise HTTPException(500, f"Cannot read cookbook state — token not saved ({e})") from e
        if not isinstance(loaded, dict):
            raise HTTPException(500, "Cannot read cookbook state — token not saved (state is not an object)")
        state = loaded

    env = state.get("env")
    if not isinstance(env, dict):
        env = {}
        state["env"] = env
    from src.secret_storage import encrypt
    env["hfToken"] = encrypt(value)

    from core.atomic_io import atomic_write_json
    atomic_write_json(str(path), state, indent=2)
    return value


def _validate_local_dir(v: str | None) -> str | None:
    if v is None or v == "":
        return None
    if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
        v = v[1:-1]
    if _WINDOWS_DRIVE_PATH_RE.match(v):
        # A trailing backslash would escape the closing quote in the bash runner.
        v = v.rstrip("\\/")
        if len(v) == 2:
            v += "/"
    else:
        v = v.rstrip("/") or "/"
    if not (_LOCAL_DIR_RE.match(v) or _WINDOWS_LOCAL_DIR_RE.match(v)):
        raise HTTPException(400, "Invalid local_dir — must be an absolute or ~ path with no shell metacharacters")
    # Reject path segments that start with '-' (option injection). '-' is in the
    # allowlist, so a dir like ``/models/-rf`` or ``D:\models\-rf`` could be read
    # as a CLI flag by hf/etc. — and quoting does NOT stop a value from being
    # parsed as an option. This is the one residual that command-build-time
    # quoting can't cover, so the guard lives here, keeping the safety wholly
    # inside the validator rather than relying on consumers.
    if any(seg.startswith("-") for seg in re.split(r"[\\/]", v) if seg):
        raise HTTPException(400, "Invalid local_dir — path segments cannot start with '-'")
    return v


def _validate_gpus(v: str | None) -> str | None:
    if v is None or v == "":
        return None
    if not _GPU_LIST_RE.fullmatch(str(v)):
        raise HTTPException(400, "Invalid gpus — expected comma-separated GPU indexes")
    return str(v)


def _shell_path(p: str) -> str:
    """Render a validated path for a double-quoted shell context, expanding a
    leading ~ to $HOME (single quotes wouldn't expand it). Safe because
    _validate_local_dir already rejects quotes and shell metacharacters."""
    if p == "~":
        return '"$HOME"'
    if p.startswith("~/"):
        return '"$HOME/' + p[2:] + '"'
    return '"' + p + '"'


def _hub_cache_dir(local_dir: str) -> str:
    """The Hugging Face cache inside a validated download folder."""
    return local_dir.rstrip("/") + "/hub"


def _local_tooling_path_export(executable: str) -> str:
    """Bash line prepending the running interpreter's bin dir to PATH.

    When Odysseus runs from a virtualenv, that bin dir holds the tools the
    cookbook runners shell out to (`hf`, `python`). tmux runners start from a
    fresh login shell with the venv NOT activated, so without this they can't
    find `hf` and downloads fail with "hf: command not found" — notably on
    macOS, where the `pip --user` self-heal also misses (`pip` isn't a command,
    only `pip3`/`python3 -m pip`). Local runs only; meaningless over SSH.
    """
    # This builds a bash snippet, so an explicit POSIX absolute path should keep
    # POSIX semantics even when the app/tests run on Windows. Otherwise
    # os.path.abspath("/opt/...") would incorrectly turn it into "D:\\opt\\...".
    if executable.startswith("/"):
        bin_dir = posixpath.dirname(executable)
    elif _WINDOWS_DRIVE_PATH_RE.match(executable):
        bin_dir = ntpath.dirname(executable)
    else:
        bin_dir = os.path.dirname(os.path.abspath(executable))
    bin_dir = _git_bash_path(bin_dir)
    # Escape for a double-quoted context: $PATH must still expand, but spaces
    # and shell metacharacters in the path must be preserved literally.
    esc = (
        bin_dir.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'export PATH="{esc}:$PATH"'


def _pip_install_no_cache(cmd: str) -> str:
    """Add ``--no-cache-dir`` to a pip install command.

    Cookbook dependency installs (vLLM, llama-cpp-python, …) build large wheels;
    pip's default cache lives under ``$HOME/.cache/pip`` and these builds can fill
    a small home filesystem with ``[Errno 28] No space left on device`` mid-build
    (issue #1219), leaving the dependency "installed" but unusable (#1459).
    Disabling the cache for these one-off installs keeps them off the home disk
    (the maintainer's suggested ``PIP_CACHE_DIR=`` workaround, made the default).
    Idempotent; leaves non-pip-install commands untouched."""
    if not cmd or "pip install" not in cmd or "--no-cache-dir" in cmd:
        return cmd
    return cmd.replace("pip install", "pip install --no-cache-dir", 1)


def _pip_install_attempt(pip_cmd: str) -> str:
    """Wrap a single pip install command so its exit status survives the
    fallback chain and its stderr is visible in the tmux log on failure.

    Without this wrapper, `pip … 2>&1 | tail -5` returns ``tail``'s exit
    code (0), masking pip's real failure and preventing the next fallback
    from running.  The generated snippet captures all output to a temp
    file, prints the last 5 lines on failure (so the Cookbook log panel
    shows useful diagnostics), cleans up, and exits with pip's original
    status.
    """
    return (
        "bash -c '"
        f'_out=$(mktemp) && {pip_cmd} >"$_out" 2>&1; _rc=$?; '
        'tail -5 "$_out"; rm -f "$_out"; exit $_rc'
        "'"
    )


def _pip_command(python_cmd: str) -> str:
    """Return a pip command for either a pip executable or a Python executable."""
    cmd = python_cmd.strip()
    if " -m pip" in cmd or cmd in {"pip", "pip3"}:
        return python_cmd
    if cmd in {"python", "python3", "python.exe"} or cmd.endswith(("/python", "/python3", "\\python.exe")):
        return f"{python_cmd} -m pip"
    return python_cmd


def _pip_break_system_packages_check(pip_cmd: str) -> str:
    return f"{pip_cmd} install --help 2>/dev/null | grep -q -- --break-system-packages"


def _pip_install_fallback_chain(package: str, *, python_cmd: str = "python3 -m pip", upgrade: bool = False) -> str:
    """Build a bash pip install fallback chain that surfaces errors.

    Try the active interpreter/environment first. ``--user`` is invalid
    inside many venvs, so only attempt the ``--user`` fallback when NOT
    inside a venv.

    Each attempt is wrapped via :func:`_pip_install_attempt` so pip's real
    exit code is preserved (no ``| tail`` masking) and the last 5 lines of
    pip output appear in the Cookbook log on failure.
    """
    from core.platform_compat import IS_WINDOWS
    upgrade_flag = " -U" if upgrade else ""
    # Shell-quote the package spec: an extras spec like ``llama-cpp-python[server]``
    # contains brackets that bash would treat as a glob, so it must be quoted
    # before being embedded in the install command. Plain names (e.g.
    # ``huggingface_hub``) are returned unchanged by ``shlex.quote``.
    pkg = shlex.quote(package)
    # llama-cpp-python source builds are brittle on older distro pip/packaging
    # stacks (common on WSL images). Prefer the prebuilt wheel index whenever
    # this package is requested so dependency-install tasks are reliable.
    if "llama-cpp-python" in package:
        pkg += " --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu"

    pip_cmd = _pip_command(python_cmd)
    base = _pip_install_attempt(f"{pip_cmd} install -q{upgrade_flag} {pkg}")
    user = _pip_install_attempt(f"{pip_cmd} install --user -q{upgrade_flag} {pkg}")
    user_break_system = _pip_install_attempt(f"{pip_cmd} install --user --break-system-packages -q{upgrade_flag} {pkg}")
    user_fallback = f"( {user} || {{ {_pip_break_system_packages_check(pip_cmd)} && {user_break_system}; }} )"
    # Derive the python executable for the venv detection check.
    # Must use the same interpreter that pip belongs to; hardcoding
    # python3 breaks when pip lives in a venv that only has "python".
    if " -m pip" in pip_cmd:
        python_exe = pip_cmd.replace(" -m pip", "")
    elif pip_cmd.strip() == "pip":
        python_exe = "python"
    elif pip_cmd.strip() == "pip3":
        python_exe = "python3"
    else:
        python_exe = "python3"
    venv_check = f'{python_exe} -c "import sys; sys.exit(0 if sys.prefix != sys.base_prefix else 1)"'
    # Negated: `! venv_check` succeeds (exit 0) when NOT in a venv -> `&&` tries
    # --user. When IN a venv `! venv_check` fails -> `&&` skips --user and the
    # group exits non-zero, propagating the base-install failure instead of
    # masking it as success (the `|| { venv_check || … }` shape from #903
    # swallowed the exit code because venv_check's exit-0 became the group's
    # result). `--break-system-packages` is only attempted when the active pip
    # supports it; older pip versions abort with "no such option" otherwise.
    return f"{base} || {{ ! {venv_check} && {user_fallback}; }}"


def _venv_safe_local_pip_install_cmd(cmd: str, *, local: bool, in_venv: bool) -> str:
    """Drop pip user-install flags that are invalid for local venv installs.

    Cookbook dependency installs run through the model-serve task path so users
    can watch progress in the same log UI. For local POSIX runs, that task
    prepends Odysseus' own interpreter directory to PATH. If Odysseus itself is
    running from a venv, `python3` resolves to the venv Python and pip rejects
    `--user` with "User site-packages are not visible in this virtualenv".

    Keep remote and non-venv installs unchanged: remotes may intentionally use
    system Python, and Docker/non-venv installs still need user-site fallback.
    """
    if not local or not in_venv:
        return cmd
    from src.realesrgan_wheel_builder import is_pip_install_command
    if not cmd or not is_pip_install_command(cmd):
        return cmd
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return cmd
    stripped = [
        part
        for part in parts
        if part not in {"--user", "--break-system-packages"}
    ]
    return shlex.join(stripped)


def _pip_install_command_without_break_system_packages(cmd: str) -> str:
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return cmd
    stripped = [part for part in parts if part != "--break-system-packages"]
    return shlex.join(stripped)


def _pip_install_help_check_from_cmd(cmd: str) -> str | None:
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return None
    try:
        install_index = parts.index("install")
    except ValueError:
        return None
    if install_index <= 0:
        return None
    pip_prefix = parts[:install_index]
    return f"{shlex.join(pip_prefix + ['install', '--help'])} 2>/dev/null | grep -q -- --break-system-packages"


def _append_pip_install_runner_lines(runner_lines: list[str], cmd: str) -> None:
    """Append a pip install command, guarding --break-system-packages support.

    The Dependencies UI may submit ``python3 -m pip install --user
    --break-system-packages ...`` for non-venv installs. That flag is useful on
    PEP-668-locked distros, but older pip (including Ubuntu 22.04's apt pip in
    the NVIDIA CUDA base image) aborts with "no such option". Branch at runner
    time so stale browser JS and remote targets are handled by the server too.
    """
    if "--break-system-packages" not in (cmd or ""):
        runner_lines.append(cmd)
        return
    help_check = _pip_install_help_check_from_cmd(cmd)
    without_break = _pip_install_command_without_break_system_packages(cmd)
    if not help_check or without_break == cmd:
        runner_lines.append(cmd)
        return
    runner_lines.append(f"if {help_check}; then")
    runner_lines.append(f"  {cmd}")
    runner_lines.append("else")
    runner_lines.append('  echo "[odysseus] pip does not support --break-system-packages; installing without it."')
    runner_lines.append(f"  {without_break}")
    runner_lines.append("fi")


def _user_shell_path_bootstrap() -> list[str]:
    return [
        'ODYSSEUS_USER_SHELL="${SHELL:-}"',
        'if [ -n "$ODYSSEUS_USER_SHELL" ] && [ -x "$ODYSSEUS_USER_SHELL" ]; then',
        '  ODYSSEUS_USER_PATH="$("$ODYSSEUS_USER_SHELL" -ic \'printf "__ODYSSEUS_PATH__%s\\n" "$PATH"\' 2>/dev/null | sed -n \'s/^__ODYSSEUS_PATH__//p\' | tail -n 1 || true)"',
        '  if [ -n "$ODYSSEUS_USER_PATH" ]; then export PATH="$ODYSSEUS_USER_PATH:$PATH"; fi',
        'fi',
        # Windows can expose python3 as a Microsoft Store App Execution Alias
        # under WindowsApps. Git Bash sees that stub as present, but it exits
        # before running Python. A Windows venv usually has python.exe, not
        # python3.exe, so treat a missing or WindowsApps python3 as absent.
        '_odys_py3="$(command -v python3 2>/dev/null || true)"',
        'case "$_odys_py3" in ""|*[Ww]indows[Aa]pps*) python3() { python "$@"; } ;; esac',
        'command -v python >/dev/null 2>&1 || python() { python3 "$@"; }',
    ]


def _cached_model_scan_script(model_dirs: list[str] | None = None, add_hf_cache: str | None = None) -> str:
    """Build the standalone Python scanner used by /api/model/cached.
    Allows for an additional HuggingFace cache path to be scanned (i.e. Windows HF cache for local WSL envs.)
    """
    kv_cache_source = (Path(__file__).resolve().parents[1] / "services/hwfit/kv_cache.py").read_text(encoding="utf-8")
    lines = [
        "import json, os, re, shutil, subprocess, urllib.request",
        "kv_cache = {}",
        f"exec(compile({kv_cache_source!r}, 'kv_cache', 'exec'), kv_cache)",
        "def layout_of(folder):",
        "    try: return kv_cache['layout_from_folder'](folder)",
        "    except Exception: return {}",
        *HF_PARTIAL_BLOB_HELPER.splitlines(),
        "models = []",
        "seen = set()",
        "BLOCKED_ROOTS = ('/sys', '/proc', '/dev', '/run', '/var/run')",
        "def safe_path(p):",
        "    try:",
        "        rp = os.path.realpath(os.path.expanduser(p))",
        "        return not any(rp == b or rp.startswith(b + os.sep) for b in BLOCKED_ROOTS)",
        "    except Exception:",
        "        return False",
        "def safe_walk(top):",
        "    if not safe_path(top): return",
        "    for root, dirs, fns in os.walk(top, followlinks=False):",
        "        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d)) and safe_path(os.path.join(root, d))]",
        "        yield root, dirs, fns",
        "def gguf_role(name):",
        "    n = name.lower()",
        "    if n.startswith('mmproj') or 'mmproj' in n: return 'projector'",
        "    if re.search(r'(?:^|[-_.])(?:lora|adapter)(?:[-_.]|$)', n): return 'adapter'",
        "    return 'model'",
        "def gguf_quant(name):",
        "    m = re.search(r'(?i)(UD-)?(IQ[0-9]_[A-Z0-9_]+|Q[0-9](?:_[A-Z0-9]+)+|BF16|F16|FP16|F32|Q8_0)', name)",
        "    return m.group(0).upper() if m else ''",
        "def collect_ggufs(base):",
        "    files = []",
        "    split_groups = {}",
        "    if not os.path.isdir(base) or not safe_path(base): return files",
        "    for root, dirs, fns in safe_walk(base):",
        "        for fn in sorted(fns):",
        "            if not fn.lower().endswith('.gguf'): continue",
        "            if fn.startswith('._'): continue  # macOS AppleDouble sidecar, not a real GGUF",
        "            fp = os.path.join(root, fn)",
        "            try: size = os.path.getsize(fp)",
        "            except Exception: size = 0",
        "            try: rel = os.path.relpath(fp, base).replace(os.sep, '/')",
        "            except Exception: rel = fn",
        "            sm = re.match(r'(?i)^(.+)-(\\d+)-of-(\\d+)\\.gguf$', fn)",
        "            if sm:",
        "                prefix, part_s, total_s = sm.group(1), sm.group(2), sm.group(3)",
        "                key = (root, prefix, total_s)",
        "                g = split_groups.setdefault(key, {'name':fn,'rel_path':rel,'size_bytes':0,'role':gguf_role(fn),'quant':gguf_quant(fn),'parts':int(total_s),'split':True,'_part_nums':set()})",
        "                g['size_bytes'] += size",
        "                g['_part_nums'].add(int(part_s))",
        "                if int(part_s) == 1:",
        "                    g.update({'name':fn,'rel_path':rel,'role':gguf_role(fn),'quant':gguf_quant(fn)})",
        "                continue",
        "            files.append({'name':fn,'rel_path':rel,'size_bytes':size,'role':gguf_role(fn),'quant':gguf_quant(fn)})",
        "    for g in split_groups.values():",
        "        part_nums = g.pop('_part_nums', set())",
        "        g['parts_present'] = len(part_nums)",
        "        g['parts_complete'] = (g['parts'] > 0 and len(part_nums) == g['parts'] and min(part_nums, default=0) == 1 and max(part_nums, default=0) == g['parts'])",
        "        files.append(g)",
        "    files.sort(key=lambda f: (f.get('role') != 'model', f.get('rel_path', '')))",
        "    return files",
        "def bundled_adapters(base):",
        "    # A base model folder may carry its LoRA adapter in a direct subfolder.",
        "    if not os.path.isfile(os.path.join(base, 'config.json')): return []",
        "    out = []",
        "    for name in sorted(os.listdir(base)):",
        "        sub = os.path.join(base, name)",
        "        if not os.path.isdir(sub) or not safe_path(sub): continue",
        "        if not os.path.isfile(os.path.join(sub, 'adapter_config.json')): continue",
        "        if any(os.path.isfile(os.path.join(sub, w)) for w in ('adapter_model.safetensors', 'adapters.safetensors')): out.append(os.path.abspath(sub))",
        "    return out",
        "def router_dir(base):",
        "    # Ajax ships its tool router next to the model, in router/. The router's own repo has it at the top.",
        "    for sub in (os.path.join(base, 'router'), base):",
        "        if safe_path(sub) and os.path.isfile(os.path.join(sub, 'ajax-router', 'adapter_model.safetensors')): return os.path.abspath(sub)",
        "    return ''",
        "def scan_hf(cache, hub_dir=''):",
        "    if not os.path.isdir(cache): return",
        "    for d in sorted(os.listdir(cache)):",
        "        if not d.startswith('models--'): continue",
        "        rid = d.replace('models--','').replace('--','/')",
        "        if rid in seen:",
        "            # An empty leftover in one cache must not hide the real download in another.",
        "            empty = [m for m in models if m['repo_id'] == rid and m['size_bytes'] < 2 ** 20 and not m['has_incomplete']]",
        "            if not hub_dir or not empty: continue",
        "            models.remove(empty[0])",
        "        seen.add(rid)",
        "        blobs = os.path.join(cache, d, 'blobs')",
        "        sz, nf, ic = 0, 0, False",
        "        if os.path.isdir(blobs):",
        "            for f in os.scandir(blobs):",
        "                if f.name.endswith('.incomplete'):",
        "                    if not is_partial_blob(f.path): continue",
        "                    ic = True",
        "                if f.is_file(): nf += 1; sz += f.stat().st_size",
        "        snap = os.path.join(cache, d, 'snapshots')",
        "        def snapshot_size():",
        "            total, count, incomplete = 0, 0, False",
        "            seen_real = set()",
        "            for sd in os.listdir(snap):",
        "                sf = os.path.join(snap, sd)",
        "                if not os.path.isdir(sf): continue",
        "                for root, dirs, fns in safe_walk(sf):",
        "                    for fn in fns:",
        "                        fp = os.path.join(root, fn)",
        "                        if fn.endswith('.incomplete'): incomplete = True",
        "                        try:",
        "                            real = os.path.realpath(fp)",
        "                            if real in seen_real: continue",
        "                            seen_real.add(real)",
        "                            total += os.path.getsize(real)",
        "                            count += 1",
        "                        except Exception:",
        "                            pass",
        "            return total, count, incomplete",
        "        # Some HF caches (macOS/MLX/Xet-style) keep blobs elsewhere or expose",
        "        # snapshot symlinks only. Size snapshots too when blob accounting is empty.",
        "        if sz == 0 and os.path.isdir(snap):",
        "            sz2, nf2, ic2 = snapshot_size()",
        "            sz, nf, ic = sz2, nf2, ic or ic2",
        "        is_video = bool(re.search(r'(?i)(^|/)Lightricks/LTX-|(^|/)LTX[-_/]|video|text-to-video|image-to-video', rid))",
        "        is_diffusion = is_video; is_adapter = bool(re.search(r'(?i)(lora|adapter|peft|qlora|control[-_]?lora|diffusion[-_]?lora)', rid)); gguf_files = []; layout = {}; bundled = []; router = ''",
        "        if os.path.isdir(snap):",
        "            for sd in os.listdir(snap):",
        "                sf = os.path.join(snap, sd)",
        "                if not os.path.isdir(sf): continue",
        "                if os.path.exists(os.path.join(sf, 'model_index.json')): is_diffusion = True",
        "                if os.path.exists(os.path.join(sf, 'adapter_config.json')) or os.path.exists(os.path.join(sf, 'adapter_model.safetensors')): is_adapter = True",
        "                for _root, _dirs, _fns in safe_walk(sf):",
        "                    for _fn in _fns:",
        "                        _lfn = _fn.lower()",
        "                        if _lfn.endswith('.safetensors') and re.search(r'(?i)(ltx|video|upscaler)', _lfn): is_video = True; is_diffusion = True",
        "                        if _lfn in ('adapter_config.json','adapter_model.safetensors','pytorch_lora_weights.safetensors') or 'lora' in _lfn:",
        "                            is_adapter = True",
        "                bundled += bundled_adapters(sf); router = router or router_dir(sf)",
        "                for f in collect_ggufs(sf): f['rel_path'] = sd + '/' + f['rel_path']; gguf_files.append(f)",
        "                layout = layout or layout_of(sf)",
        "        if bundled or any(f['role'] == 'model' for f in gguf_files): is_adapter = False",
        "        models.append({'repo_id':rid,'size_bytes':sz,'nb_files':nf,'has_incomplete':ic,'path':cache,'layout':layout,'is_diffusion':is_diffusion,'is_video':is_video,'is_adapter':is_adapter,'is_gguf':bool(gguf_files),'gguf_files':gguf_files,'bundled_adapters':bundled,'router_dir':router,'hub_dir':hub_dir})",
        "def hf_cache_paths():",
        "    candidates = []",
        "    def add(p):",
        "        if not p: return",
        "        p = os.path.expanduser(p)",
        "        if p not in candidates: candidates.append(p)",
        "    add(os.environ.get('HUGGINGFACE_HUB_CACHE'))",
        "    hf_home = os.environ.get('HF_HOME')",
        "    if hf_home: add(os.path.join(hf_home, 'hub'))",
        "    add('~/.cache/huggingface/hub')",
        "    # Docker Compose mounts the model cache at /app/.cache/huggingface.",
        "    # When HOME is /root, expanduser() misses that persisted cache.",
        "    add('/app/.cache/huggingface/hub')",
        f"    add({add_hf_cache!r})" if add_hf_cache else "",
        "    return candidates",
        "def normalize_model_dir(p):",
        "    p = os.path.expanduser((p or '').strip())",
        "    if not p: return p",
        "    if os.path.isdir(p) or os.path.isabs(p): return p",
        "    # Users often paste Linux absolute paths without the leading slash.",
        "    # Treat home/<user>/... as /home/<user>/... so remote scans work.",
        "    if p.startswith(('home/', 'mnt/', 'media/', 'data/', 'opt/', 'srv/', 'var/')):",
        "        prefixed = '/' + p",
        "        if os.path.isdir(prefixed): return prefixed",
        "    return p",
        "def scan_dir(p):",
        "    p = normalize_model_dir(p)",
        "    if not os.path.isdir(p) or not safe_path(p): return",
        "    # Downloads sent to this folder land in <folder>/hub, in the Hugging Face cache layout.",
        "    hub = os.path.join(p, 'hub')",
        "    has_hub = safe_path(hub) and os.path.isdir(hub) and any(d.startswith('models--') for d in os.listdir(hub))",
        "    if has_hub: scan_hf(hub, os.path.abspath(hub))",
        "    for d in sorted(os.listdir(p)):",
        "        if d.startswith('.') or (has_hub and d == 'hub'): continue",
        "        if d.startswith('models--'): continue",
        "        fp = os.path.join(p, d)",
        "        if not os.path.isdir(fp) or os.path.islink(fp) or not safe_path(fp): continue",
        "        if d in seen: continue",
        "        is_model = False; is_adapter = bool(re.search(r'(?i)(lora|adapter|peft|qlora|control[-_]?lora|diffusion[-_]?lora)', d)); gguf_files = []",
        "        for root, dirs, fns in safe_walk(fp):",
        "            for fn in fns:",
        "                if fn.lower().endswith('.gguf'): is_model = True",
        "                elif fn == 'config.json' or fn.endswith('.safetensors') or fn.endswith('.bin'): is_model = True",
        "                if fn in ('adapter_config.json','adapter_model.safetensors','pytorch_lora_weights.safetensors') or 'lora' in fn.lower(): is_adapter = True",
        "            if is_model: break",
        "        if not is_model: continue",
        "        gguf_files = collect_ggufs(fp); bundled = bundled_adapters(fp); router = router_dir(fp)",
        "        if bundled or any(f['role'] == 'model' for f in gguf_files): is_adapter = False",
        "        seen.add(d)",
        "        sz, nf = 0, 0",
        "        for dp, _, fns in safe_walk(fp):",
        "            for fn in fns:",
        "                try: nf += 1; sz += os.path.getsize(os.path.join(dp, fn))",
        "                except Exception: pass",
        "        is_diff = os.path.exists(os.path.join(fp, 'model_index.json'))",
        "        models.append({'repo_id':d,'size_bytes':sz,'nb_files':nf,'has_incomplete':False,'path':p,'layout':layout_of(fp),'is_local_dir':True,'is_diffusion':is_diff,'is_adapter':is_adapter,'is_gguf':bool(gguf_files),'gguf_files':gguf_files,'bundled_adapters':bundled,'router_dir':router})",
        "def parse_size(num, unit):",
        "    try: n = float(num)",
        "    except Exception: return 0",
        "    u = (unit or '').upper()",
        "    if u.startswith('TB'): return int(n * 1024 ** 4)",
        "    if u.startswith('GB'): return int(n * 1024 ** 3)",
        "    if u.startswith('MB'): return int(n * 1024 ** 2)",
        "    if u.startswith('KB'): return int(n * 1024)",
        "    return int(n)",
        "def scan_ollama():",
        "    if any(m.get('is_ollama') for m in models): return",
        "    if os.name == 'nt' and not os.environ.get('ODYSSEUS_ALLOW_OLLAMA_CLI_SCAN'): return",
        "    if not shutil.which('ollama'): return",
        "    try:",
        "        p = subprocess.run(['ollama', 'list'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=6)",
        "    except Exception:",
        "        return",
        "    if p.returncode != 0: return",
        "    for line in (p.stdout or '').splitlines()[1:]:",
        "        parts = line.split()",
        "        if len(parts) < 4: continue",
        "        name = parts[0]",
        "        if not name or name in seen: continue",
        "        size_bytes = parse_size(parts[2], parts[3])",
        "        seen.add(name)",
        "        models.append({'repo_id':name,'size_bytes':size_bytes,'nb_files':1,'has_incomplete':False,'path':'ollama','backend':'ollama','is_ollama':True})",
        "def scan_ollama_api():",
        "    urls = ['http://127.0.0.1:11434/api/tags', 'http://localhost:11434/api/tags', 'http://host.docker.internal:11434/api/tags']",
        "    for url in urls:",
        "        try:",
        "            with urllib.request.urlopen(url, timeout=2) as r:",
        "                data = json.loads(r.read().decode('utf-8', 'replace'))",
        "        except Exception:",
        "            continue",
        "        for item in data.get('models', []):",
        "            name = item.get('name') or item.get('model')",
        "            if not name or name in seen: continue",
        "            size_bytes = int(item.get('size') or item.get('size_bytes') or 0)",
        "            seen.add(name)",
        "            models.append({'repo_id':name,'size_bytes':size_bytes,'nb_files':1,'has_incomplete':False,'path':'ollama','backend':'ollama','is_ollama':True})",
        "        return",
        "for _hf_cache in hf_cache_paths(): scan_hf(_hf_cache)",
        "scan_ollama_api()",
        "scan_ollama()",
    ]
    for model_dir in model_dirs or []:
        lines.append(f"scan_dir({model_dir!r})")
    lines.append("print(json.dumps(models))")
    return "\n".join(lines) + "\n"


# PowerShell closes a single-quoted string on any of these, not only on '.
_PS_SINGLE_QUOTE_CHARS = "'\u2018\u2019\u201a\u201b"


def _ps_squote(v: str) -> str:
    """Escape a value for PowerShell single-quoted string interpolation.
    Belt-and-suspenders on top of _validate_token's regex — if the regex
    is ever loosened, this still keeps the heredoc shell-safe."""
    return "".join(ch * 2 if ch in _PS_SINGLE_QUOTE_CHARS else ch for ch in v)


def _bash_squote(v: str) -> str:
    """Escape a value for bash/sh single-quoted string interpolation."""
    return v.replace("'", "'\\''")


# Shown by generated runner scripts when the ollama binary is missing on the
# target host. Must stay free of backticks/$( ) and be emitted single-quoted:
# an earlier version wrapped the install one-liner in backticks inside a
# double-quoted echo, which bash executed as command substitution and ran the
# system-wide installer (including on remote SSH hosts) instead of printing
# the hint.
OLLAMA_MISSING_HINT = (
    "ERROR: Ollama not found on this server. Install it from "
    "https://ollama.com/download or run: curl -fsSL https://ollama.com/install.sh | sh"
)


# Allow-list of binaries permitted as the leading token of `req.cmd` for /api/model/serve.
# Anything else is rejected before the cmd is interpolated into a tmux/PowerShell wrapper.
_SERVE_CMD_ALLOWLIST = {
    "vllm", "llama-server", "llama-server.exe", "llama_server", "llama.cpp", "ollama",
    "python", "python3",
    "sglang", "lmdeploy",
    "node", "npx",
}


# The llama.cpp GGUF launcher (static/js/cookbook.js) emits a fixed-shape
# prelude that resolves the cached .gguf on the target host before serving:
#   MODEL_FILE=$( { find …; find …; } | head -1 ) && { [ -n "$MODEL_FILE" ] && \
#   [ -f "$MODEL_FILE" ]; } || { echo "ERROR…"; exit 1; } && <serve> || <serve>
# That legitimately needs $(...)/&&/||, so we recognise this exact shape and
# validate the serve binaries it guards rather than rejecting it wholesale.
_SAFE_SUBSHELL_SQ_TEXT = r"[^'\n\r;&|`$()<>]+"
_SAFE_SUBSHELL_SQ_PATH = r"[^'\n\r;&|`$()<>-][^'\n\r;&|`$()<>]*"
_SAFE_SUBSHELL_DQ_HOME_PATH = r'"\$HOME/[^"\n\r;&|`$()<>\\]*"'
_SAFE_SUBSHELL_UNQUOTED_PATH = r"[A-Za-z0-9._/~][A-Za-z0-9._/~:-]*"
_SAFE_SUBSHELL_PATH_ARG = (
    rf"(?:'{_SAFE_SUBSHELL_SQ_PATH}'|{_SAFE_SUBSHELL_DQ_HOME_PATH}|{_SAFE_SUBSHELL_UNQUOTED_PATH})"
)
_SAFE_PRINTF_SUBSHELL_RE = re.compile(
    rf"^\$\(printf[ \t]+%s[ \t]+(?:'{_SAFE_SUBSHELL_SQ_TEXT}'|\$\{{HOME\}}'/{_SAFE_SUBSHELL_SQ_TEXT}')\)$"
)
_SAFE_FIND_MMPROJ_SUBSHELL_RE = re.compile(
    rf"^\$\(find[ \t]+{_SAFE_SUBSHELL_PATH_ARG}"
    r"[ \t]+-iname[ \t]+'mmproj\*\.gguf'"
    r"(?:[ \t]+2>/dev/null)?[ \t]*\|[ \t]*sort[ \t]*\|[ \t]*head[ \t]+-1\)$"
)
_SAFE_GGUF_FIND_BRANCH = (
    rf"find[ \t]+{_SAFE_SUBSHELL_PATH_ARG}"
    r"[ \t]+-name[ \t]+'(?:\*-00001-of-\*\.gguf|\*\.gguf)'"
    r"(?:[ \t]+2>/dev/null)?[ \t]*\|[ \t]*sort"
)
_SAFE_GGUF_FIND_SUBSHELL_RE = re.compile(
    rf"^\$\(\{{[ \t]*{_SAFE_GGUF_FIND_BRANCH}(?:[ \t]*;[ \t]*{_SAFE_GGUF_FIND_BRANCH})*[ \t]*;[ \t]*\}}[ \t]*\|[ \t]*head[ \t]+-1\)$"
)
_GGUF_PRELUDE_RE = re.compile(
    r'^MODEL_FILE=(?P<assign>\$\([^()\n\r]*\))[ \t]*&&[ \t]*'
    r'\{[ \t]*\[[ \t]+-n[ \t]+"\$MODEL_FILE"[ \t]+\][ \t]*&&[ \t]*\[[ \t]+-f[ \t]+"\$MODEL_FILE"[ \t]+\][ \t]*;[ \t]*\}[ \t]*'
    r'\|\|[ \t]*\{[ \t]*echo[ \t]+"[^"\n\r$`\\;|&<>]+"[ \t]*;[ \t]*exit[ \t]+1[ \t]*;[ \t]*\}[ \t]*&&[ \t]*'
)
_OLLAMA_HOST_ASSIGNMENT_RE = re.compile(r"(?:^|\s)OLLAMA_HOST=([^\s]+)")
_OLLAMA_BIND_RE = re.compile(r"^\[([^\]]+)\]:(\d+)$|^([^:]+):(\d+)$")
_OLLAMA_BIND_HOST_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_LLAMA_CPP_PYTHON_GGML_TYPES = {
    "f32": "0",
    "f16": "1",
    "q4_0": "2",
    "q4_1": "3",
    "q5_0": "6",
    "q5_1": "7",
    "q8_0": "8",
    "q8_1": "9",
    "q2_k": "10",
    "q3_k": "11",
    "q4_k": "12",
    "q5_k": "13",
    "q6_k": "14",
    "q8_k": "15",
    "iq2_xxs": "16",
    "iq2_xs": "17",
    "iq3_xxs": "18",
    "iq1_s": "19",
    "iq4_nl": "20",
    "iq3_s": "21",
    "iq2_s": "22",
    "iq4_xs": "23",
    "mxfp4": "39",
    "nvfp4": "40",
    "q1_0": "41",
}
_LLAMA_CPP_PYTHON_TYPE_FLAG_RE = re.compile(
    r"(?P<flag>--type_[kv])(?P<sep>\s+|=)(?P<quote>['\"]?)(?P<value>[A-Za-z0-9_]+)(?P=quote)"
)


def _ollama_bind_from_cmd(cmd: str | None, *, default_host: str = "127.0.0.1") -> tuple[str, str]:
    """Return the Ollama bind host/port requested by a serve command.

    Plain local `ollama serve` defaults to loopback. Remote callers can pass a
    wider default host so the resulting API is reachable by Odysseus.
    """
    if not cmd:
        return default_host, "11434"
    match = _OLLAMA_HOST_ASSIGNMENT_RE.search(cmd)
    if not match:
        return default_host, "11434"
    value = match.group(1).strip("'\"")
    bind_match = _OLLAMA_BIND_RE.match(value)
    if not bind_match:
        return "127.0.0.1", "11434"
    bracketed_host = bind_match.group(1)
    host = bracketed_host or bind_match.group(3) or "127.0.0.1"
    port = bind_match.group(2) or bind_match.group(4) or "11434"
    if not _OLLAMA_BIND_HOST_RE.match(host):
        return "127.0.0.1", "11434"
    try:
        port_num = int(port, 10)
    except ValueError:
        return "127.0.0.1", "11434"
    if port_num < 1 or port_num > 65535:
        return "127.0.0.1", "11434"
    return f"[{host}]" if bracketed_host else host, port


def _forwarded_ollama_port(value: str) -> int:
    """Match Ollama's envconfig.Host when the runner passes OLLAMA_HOST through."""
    value = value.strip().strip("'\"").strip()
    scheme, sep, address = value.partition("://")
    if sep:
        default = {"http": 80, "https": 443}.get(scheme, 11434)
    else:
        address = value
        default = 443 if value == "ollama.com" else 11434

    # Only a colon outside the brackets can introduce a port. Keep the
    # default here so an IPv6 digit never reaches the generic port heuristic.
    host, separator, port = address.partition("/")[0].rpartition(":")
    if not separator:
        return default
    if len(host) > 2 and host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    elif ":" in host:
        return default
    if "[" in host or "]" in host:
        return default

    # Accept a leading plus and zero padding, but bound the integer conversion.
    digits = port.removeprefix("+")
    if not digits.isascii() or not digits.isdecimal():
        return default
    digits = digits.lstrip("0") or "0"
    if len(digits) > 5:
        return default
    number = int(digits)
    return number if number <= 65535 else default


def _ollama_serve_port(
    cmd: str, *, validated: bool = False, powershell: bool = False, local_windows: bool = False,
) -> int | None:
    """Match the native Ollama runner's requested port, ignoring flags in other values."""
    if "OLLAMA_HOST=" not in (cmd.upper() if powershell else cmd):
        return None
    try:
        if not validated:
            # The agent still has the original quoting and line continuations.
            cmd = _validate_serve_cmd(cmd, windows_paths=powershell or local_windows) or ""
        args = []
        host = ""
        for name, word in _split_serve_assignments(_lex_serve_words(cmd)):
            value = "".join(source for _, _, source in word)
            if name is None:
                args.append(value)
                if len(args) == 2:
                    break
            elif (name.upper() if powershell else name) == "OLLAMA_HOST":
                host = value
        if len(args) != 2 or os.path.basename(args[0]) != "ollama" or args[1] != "serve":
            return None
        # Mirror the branch order in the Bash runner. A quoted executable
        # path can bypass the dedicated Ollama block and run verbatim.
        llama_setup = not local_windows and ("llama_cpp" in cmd or "llama-server" in cmd)
        if not powershell and not llama_setup and re.search(r"\bollama\s+serve\b", cmd):
            return int(_ollama_bind_from_cmd(cmd)[1])
        # PowerShell and direct Bash calls forward the final assignment.
        return _forwarded_ollama_port(host)
    except (ValueError, HTTPException):
        return None


def _normalize_llama_cpp_python_cache_types(cmd: str | None) -> str | None:
    """Map llama.cpp KV cache type names to llama-cpp-python's integer enum."""
    if not cmd or "llama_cpp.server" not in cmd:
        return cmd

    def repl(match: re.Match[str]) -> str:
        value = match.group("value")
        mapped = _LLAMA_CPP_PYTHON_GGML_TYPES.get(value.lower())
        if not mapped:
            return match.group(0)
        quote = match.group("quote")
        return f"{match.group('flag')}{match.group('sep')}{quote}{mapped}{quote}"

    return _LLAMA_CPP_PYTHON_TYPE_FLAG_RE.sub(repl, cmd)


_DISALLOWED_SERVE_ENV_VARS = frozenset({
    "BASH_ENV",
    "DYLD_INSERT_LIBRARIES",
    "LD_AUDIT",
    "LD_PRELOAD",
    "NODE_OPTIONS",
    "PYTHONHOME",
    "PYTHONINSPECT",
    "PYTHONSTARTUP",
})

# Characters that make bash do more than run one plain argv: operators,
# redirections, subshells, line breaks and brace expansion.
_UNQUOTED_SHELL_SYNTAX_CHARS = frozenset(";|&<>()`\n\r{}")

_PYTHON_VALUE_SHORT_FLAGS = frozenset({"W", "X", "Q"})
_PYTHON_VALUE_LONG_FLAGS = frozenset({"--check-hash-based-pycs"})

_NODE_DISALLOWED_SHORT_FLAGS = frozenset({"e", "p", "i", "r"})
_NODE_VALUE_SHORT_FLAGS = frozenset({"C"})
_NODE_DISALLOWED_LONG_FLAGS = frozenset({
    "eval",
    "print",
    "interactive",
    "require",
    "import",
    "loader",
    "experimental-loader",
    "run",
    # The inspector accepts arbitrary code from whoever reaches its port.
    "inspect",
    "inspect-brk",
    "inspect-wait",
})
_NODE_VALUE_LONG_FLAGS = frozenset({
    "allow-fs-read",
    "allow-fs-write",
    "build-snapshot-config",
    "conditions",
    "cpu-prof-dir",
    "cpu-prof-interval",
    "cpu-prof-name",
    "diagnostic-dir",
    "disable-proto",
    "disable-warning",
    "dns-result-order",
    "env-file",
    "env-file-if-exists",
    "experimental-config-file",
    "experimental-package-map",
    "experimental-sea-config",
    "heap-prof-dir",
    "heap-prof-interval",
    "heap-prof-name",
    "heapsnapshot-signal",
    "icu-data-dir",
    "input-type",
    "inspect-port",
    "max-http-header-size",
    "max-old-space-size",
    "openssl-config",
    "policy-integrity",
    "redirect-warnings",
    "report-dir",
    "report-directory",
    "report-filename",
    "report-signal",
    "title",
    "tls-cipher-list",
    "use-largepages",
    "v8-pool-size",
    "watch-path",
})

_NPX_VALUE_SHORT_FLAGS = frozenset({"p", "w"})
_NPX_VALUE_LONG_FLAGS = frozenset({"package", "workspace"})


def _check_serve_binary(seg: str) -> None:
    """Validate that a single command segment starts with an allowlisted binary
    (after skipping leading env-var assignments like `CUDA_VISIBLE_DEVICES=0`)."""
    try:
        tokens = shlex.split(seg) if seg.strip() else []
    except ValueError:
        raise HTTPException(400, "Invalid cmd — could not parse")
    if not tokens:
        return
    env_re = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")
    idx = 0
    while idx < len(tokens):
        env_match = env_re.match(tokens[idx])
        if not env_match:
            break
        if env_match.group(1).upper() in _DISALLOWED_SERVE_ENV_VARS:
            raise HTTPException(400, f"Environment variable '{env_match.group(1)}' is not allowed in cmd")
        idx += 1
    first = tokens[idx] if idx < len(tokens) else ""
    base = os.path.basename(first)
    # The vLLM/SGLang Dependencies recipes install with `uv pip install …
    # --torch-backend auto`. Allow uv for that subcommand only, not `uv run`.
    if base == "uv" and tokens[idx + 1:idx + 3] == ["pip", "install"]:
        return
    if base not in _SERVE_CMD_ALLOWLIST:
        raise HTTPException(
            400,
            f"cmd binary '{base or '(empty)'}' is not allowed. Must start with one of: "
            f"{', '.join(sorted(_SERVE_CMD_ALLOWLIST))}",
        )
    if base in {"python", "python3"}:
        _reject_inline_python_exec(tokens[idx + 1:])
    elif base == "node":
        _reject_inline_node_exec(tokens[idx + 1:])
    elif base == "npx":
        _reject_inline_npx_exec(tokens[idx + 1:])


def _reject_interpreter_arg_expansion(tok: str, interpreter: str) -> None:
    """Reject `$` in an argv token the interpreter parses as an option or script.

    shlex keeps `$X-c`, `"${X}-c"` and `$'-c'` as literal text that does not
    start with `-`, so the option parsers below would take them for a script
    path. bash expands them to `-c` before the interpreter runs.
    """
    if "$" in tok:
        raise HTTPException(400, f"Shell expansion in {interpreter} options is not allowed in cmd")


def _reject_inline_python_exec(args: list[str]) -> None:
    """Reject python -c / stdin inline code execution using CPython's option grammar.

    Preserves legitimate module launches (`-m`, `-um`, `-u -m`), script paths,
    and warning/implementation flags (`-W`, `-X`, `-Q`) without false-positiving
    on module/script arguments such as `python3 -m llama_cpp.server -c 8192`.
    """
    i = 0
    while i < len(args):
        tok = args[i]
        _reject_interpreter_arg_expansion(tok, "python")
        if tok == "--":
            if i + 1 >= len(args):
                raise HTTPException(400, "Inline python execution is not allowed in cmd")
            _reject_interpreter_arg_expansion(args[i + 1], "python")
            break
        if tok == "-":
            raise HTTPException(400, "Inline python execution is not allowed in cmd")
        if not tok.startswith("-"):
            break
        if tok.startswith("--"):
            opt_name = tok.split("=", 1)[0]
            if opt_name == "--command":
                raise HTTPException(400, "Inline python execution is not allowed in cmd")
            if opt_name in _PYTHON_VALUE_LONG_FLAGS and "=" not in tok and i + 1 < len(args):
                i += 2
                continue
            i += 1
            continue

        # Parse CPython short-option cluster character-by-character:
        # `-m` terminates interpreter option parsing (remainder or next arg is module);
        # `-c` terminates option parsing and executes inline code (must be rejected);
        # `-W`/`-X`/`-Q` consume the remainder of the cluster or the next argv token.
        cluster = tok[1:]
        consumed_next = False
        terminates_options = False
        for pos, ch in enumerate(cluster):
            if ch == "c":
                raise HTTPException(400, "Inline python execution is not allowed in cmd")
            if ch == "m":
                terminates_options = True
                break
            if ch in _PYTHON_VALUE_SHORT_FLAGS:
                if pos + 1 >= len(cluster) and i + 1 < len(args):
                    consumed_next = True
                break
        if terminates_options:
            break
        i += 2 if consumed_next else 1


def _reject_inline_node_exec(args: list[str]) -> None:
    """Reject node inline code execution and preload flags using Node's option grammar.

    Blocks `-e`/`--eval`, `-p`/`--print`, `-i`/`--interactive`, `-r`/`--require`,
    `--import`, `--loader`, `--experimental-loader`, `--run`, stdin `-`, and
    bundled short-flag combinations such as `-pe`, `-ep`, `-ce`, `-ip`, while
    preserving legitimate `node [options] script.js [script-args]` launches.
    """
    i = 0
    while i < len(args):
        tok = args[i]
        _reject_interpreter_arg_expansion(tok, "node")
        if tok == "--":
            if i + 1 >= len(args):
                raise HTTPException(400, "Inline node execution is not allowed in cmd")
            _reject_interpreter_arg_expansion(args[i + 1], "node")
            break
        if tok == "-":
            raise HTTPException(400, "Inline node execution is not allowed in cmd")
        if not tok.startswith("-"):
            break
        if tok.startswith("--"):
            raw_name = tok[2:].split("=", 1)[0]
            norm_name = raw_name.replace("_", "-")
            if norm_name in _NODE_DISALLOWED_LONG_FLAGS:
                raise HTTPException(400, "Inline node execution is not allowed in cmd")
            if norm_name in _NODE_VALUE_LONG_FLAGS and "=" not in tok and i + 1 < len(args):
                i += 2
                continue
            i += 1
            continue

        cluster = tok[1:]
        consumed_next = False
        for pos, ch in enumerate(cluster):
            if ch in _NODE_DISALLOWED_SHORT_FLAGS:
                raise HTTPException(400, "Inline node execution is not allowed in cmd")
            if ch in _NODE_VALUE_SHORT_FLAGS:
                if pos + 1 >= len(cluster) and i + 1 < len(args):
                    consumed_next = True
                break
        i += 2 if consumed_next else 1


def _reject_inline_npx_exec(args: list[str]) -> None:
    """Reject npx inline shell evaluation (`-c` / `--call`, including bundled short flags)."""
    i = 0
    while i < len(args):
        tok = args[i]
        _reject_interpreter_arg_expansion(tok, "npx")
        if tok == "--":
            rest = args[i + 1:]
            if rest:
                _reject_interpreter_arg_expansion(rest[0], "npx")
                sub_base = os.path.basename(rest[0])
                if sub_base in {"python", "python3"}:
                    _reject_inline_python_exec(rest[1:])
                elif sub_base == "node":
                    _reject_inline_node_exec(rest[1:])
            break
        if not tok.startswith("-") or tok == "-":
            sub_base = os.path.basename(tok)
            if sub_base in {"python", "python3"}:
                _reject_inline_python_exec(args[i + 1:])
            elif sub_base == "node":
                _reject_inline_node_exec(args[i + 1:])
            break
        if tok.startswith("--"):
            norm_name = tok[2:].split("=", 1)[0].replace("_", "-")
            if norm_name == "call":
                raise HTTPException(400, "Inline npx execution is not allowed in cmd")
            if norm_name in _NPX_VALUE_LONG_FLAGS and "=" not in tok and i + 1 < len(args):
                i += 2
                continue
            i += 1
            continue

        cluster = tok[1:]
        consumed_next = False
        for pos, ch in enumerate(cluster):
            if ch == "c":
                raise HTTPException(400, "Inline npx execution is not allowed in cmd")
            if ch in _NPX_VALUE_SHORT_FLAGS:
                if pos + 1 >= len(cluster) and i + 1 < len(args):
                    consumed_next = True
                break
        i += 2 if consumed_next else 1


def _has_unquoted_shell_operator(text: str) -> bool:
    """Return True if text contains unquoted shell operators/redirections or subshells.

    Unquoted `{`/`}` count too: bash brace expansion rewrites the argv after
    shlex has parsed it, so `python3 {-c,code}` reaches python as `-c code`.
    """
    in_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
                i += 1
                continue
            if ch == "`" or (ch == "$" and i + 1 < n and text[i + 1] == "("):
                return True
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "$" and text.startswith("${", i):
            ref = _serve_var_ref(text, i)
            if ref and ref[0] in _SERVE_PATH_VARIABLES:
                i = ref[2]
                continue
        if ch in _UNQUOTED_SHELL_SYNTAX_CHARS:
            return True
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            return True
        i += 1
    return False


def _is_safe_serve_subshell(subshell: str) -> bool:
    return bool(
        _SAFE_PRINTF_SUBSHELL_RE.fullmatch(subshell)
        or _SAFE_FIND_MMPROJ_SUBSHELL_RE.fullmatch(subshell)
        or _SAFE_GGUF_FIND_SUBSHELL_RE.fullmatch(subshell)
    )


def _is_safe_gguf_prelude_assign(subshell: str) -> bool:
    return bool(
        _SAFE_PRINTF_SUBSHELL_RE.fullmatch(subshell)
        or _SAFE_GGUF_FIND_SUBSHELL_RE.fullmatch(subshell)
    )


def _validate_single_serve_invocation(cmd: str) -> None:
    def _replace_safe_subshell(match: re.Match[str]) -> str:
        subshell = match.group(0)
        return "/placeholder/safe/path" if _is_safe_serve_subshell(subshell) else subshell

    cleaned_v = re.sub(r"\$\([^()]*\)", _replace_safe_subshell, cmd)
    if "$(" in cleaned_v or _has_unquoted_shell_operator(cleaned_v):
        raise HTTPException(400, "Invalid characters in cmd")
    _check_serve_binary(cmd)


# Only target-side path references used by the existing Cookbook launchers.
# Never substitute arbitrary environment variables (which may contain secrets).
_SERVE_PATH_VARIABLES = frozenset({"HOME", "MODEL_FILE"})
_SERVE_VAR_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SERVE_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _serve_var_ref(text: str, i: int) -> tuple[str, str, int] | None:
    """Match `$NAME` or `${NAME}` at `text[i]`: (name, source text, end index)."""
    if text.startswith("${", i):
        m = _SERVE_VAR_NAME_RE.match(text, i + 2)
        if m and text.startswith("}", m.end()):
            return m.group(0), text[i:m.end() + 1], m.end() + 1
        return None
    m = _SERVE_VAR_NAME_RE.match(text, i + 1)
    if m:
        return m.group(0), text[i:m.end()], m.end()
    return None


# Windows targets still use the POSIX Cookbook input grammar. Never
# silently consume a path separator as a shell escape.
_WINDOWS_SERVE_PATH_ERROR = (
    "Invalid Windows path in cmd; single-quote the path or use forward slashes"
)


def _lex_serve_words(text: str, *, windows_paths: bool = False) -> list[list[tuple[str, str, str]]]:
    """Split one validated invocation into POSIX words of (kind, value, source) parts.

    Quoting follows shlex in POSIX mode, so the words' source text equals the
    argv the validator checked. Kinds: "lit" literal text, "var" a `$NAME` or
    `${NAME}` written unquoted or in double quotes, and "home" an unquoted `~`
    that starts a word and precedes `/` or the word's end.
    """
    words: list[list[tuple[str, str, str]]] = []
    parts: list[tuple[str, str, str]] = []
    lit: list[str] = []
    in_word = False
    word_start = 0
    state = ""
    i, n = 0, len(text)

    def flush() -> None:
        if lit:
            value = "".join(lit)
            parts.append(("lit", value, value))
            lit.clear()

    while i < n:
        ch = text[i]
        if state == "'":
            if ch == "'":
                state = ""
            else:
                lit.append(ch)
            i += 1
            continue
        if state == '"':
            if ch == "\\":
                if i + 1 >= n:
                    raise ValueError("No closing quotation")
                nxt = text[i + 1]
                if windows_paths and nxt == "\\":
                    raise HTTPException(400, _WINDOWS_SERVE_PATH_ERROR)
                if nxt not in '"\\':
                    lit.append(ch)
                lit.append(nxt)
                i += 2
                continue
            if ch == '"':
                state = ""
                i += 1
                continue
            ref = _serve_var_ref(text, i) if ch == "$" else None
            if ref:
                flush()
                if ref[0] not in _SERVE_PATH_VARIABLES:
                    raise HTTPException(400, "Unsupported environment reference in cmd; only HOME and MODEL_FILE are supported")
                parts.append(("var", ref[0], ref[1]))
                i = ref[2]
                continue
            lit.append(ch)
            i += 1
            continue
        if ch in " \t\r\n":
            if in_word:
                flush()
                words.append(parts)
                parts = []
                in_word = False
            i += 1
            continue
        if not in_word:
            in_word = True
            word_start = i
        if ch == "\\":
            if i + 1 >= n:
                raise ValueError("No escaped character")
            # Explicit POSIX quote escapes are unambiguous. Other unquoted
            # backslashes are rejected for Windows targets.
            if windows_paths and text[i + 1] not in "'\"":
                raise HTTPException(400, _WINDOWS_SERVE_PATH_ERROR)
            lit.append(text[i + 1])
            i += 2
            continue
        if ch in "'\"":
            state = ch
            i += 1
            continue
        if (
            ch == "~"
            and (i == word_start or (not parts and _SERVE_ENV_ASSIGN_RE.fullmatch(text[word_start:i])))
            and (i + 1 >= n or text[i + 1] in "/ \t\r\n")
        ):
            flush()
            parts.append(("home", "~", "~"))
            i += 1
            continue
        ref = _serve_var_ref(text, i) if ch == "$" else None
        if ref:
            flush()
            if ref[0] not in _SERVE_PATH_VARIABLES:
                raise HTTPException(400, "Unsupported environment reference in cmd; only HOME and MODEL_FILE are supported")
            parts.append(("var", ref[0], ref[1]))
            i = ref[2]
            continue
        lit.append(ch)
        i += 1
    if state:
        raise ValueError("No closing quotation")
    if in_word:
        flush()
        words.append(parts)
    return words


def _checked_serve_words(cmd: str, *, windows_paths: bool = False):
    """Lex one invocation and prove its words match the argv shlex produces.

    Allowlisted path subshells are held out as opaque literal sentinels first.
    Returns the words, the held subshells and the sentinel pattern. Any mismatch
    between this lexer and shlex is refused rather than rendered.
    """
    subshells: list[str] = []
    sentinel = f"odysseus{secrets.token_hex(8)}subshell"
    sentinel_re = re.compile(rf"{sentinel}(\d+)x")

    def _hold_subshell(match: re.Match[str]) -> str:
        subshell = match.group(0)
        if not _is_safe_serve_subshell(subshell):
            raise HTTPException(400, "Invalid characters in cmd")
        subshells.append(subshell)
        return f"{sentinel}{len(subshells) - 1}x"

    held = re.sub(r"\$\([^()]*\)", _hold_subshell, cmd)
    try:
        words = _lex_serve_words(held, windows_paths=windows_paths)
        checked = shlex.split(held)
    except ValueError:
        raise HTTPException(400, "Invalid cmd — could not parse")
    if ["".join(source for _, _, source in word) for word in words] != checked:
        raise HTTPException(400, "Invalid cmd — could not parse")
    return words, subshells, sentinel_re


def _split_serve_assignments(words):
    """Yield (name, value parts) for leading `NAME=` words, then (None, parts)."""
    assignments = True
    for word in words:
        first_kind, first_value, _ = word[0] if word else ("lit", "", "")
        m = _SERVE_ENV_ASSIGN_RE.match(first_value) if first_kind == "lit" else None
        if assignments and m:
            name = m.group(0)[:-1]
            rest = first_value[len(name) + 1:]
            value_parts = ([("lit", rest, rest)] if rest else []) + list(word[1:])
            yield name, value_parts
            continue
        assignments = False
        yield None, list(word)


def _powershell_serve_statement(cmd: str) -> str:
    """Render a validated POSIX serve command as one literal PowerShell call.

    The remote Windows runner is a .ps1 script, and PowerShell reads POSIX
    quoting differently (a backslash does not escape `"`), so the validated
    text is never embedded as is. Leading `NAME=value` words become
    `$env:NAME` assignments and the invocation becomes `& 'binary' 'arg' ...`
    with single-quoted literals. `$HOME`/`~` map to PowerShell's `$HOME`, other
    references to `$env:NAME`. Cookbook writes a downloaded file's path as
    `"$(printf %s path)"`, which is that path; other subshells are refused.
    """
    def _printed_path(match: re.Match[str]) -> str:
        return match.group(2) if _is_safe_serve_subshell(match.group(1)) else match.group(0)

    cmd = re.sub(r'(?<!\S)"(\$\(printf %s ([^()]*)\))"(?!\S)', _printed_path, cmd)
    words, subshells, _ = _checked_serve_words(cmd)
    if subshells:
        raise HTTPException(400, "Shell substitutions in cmd are not supported on Windows hosts")

    def _literal(value: str) -> str:
        return "'" + _ps_squote(value) + "'"

    def _expr(parts) -> str:
        pieces = []
        for kind, value, _ in parts:
            if kind == "home" or (kind == "var" and value == "HOME"):
                pieces.append("$HOME")
            elif kind == "var":
                pieces.append(f"$env:{value}")
            else:
                pieces.append(_literal(value))
        if not pieces:
            return "''"
        if len(pieces) == 1:
            return pieces[0]
        return "('' + " + " + ".join(pieces) + ")"

    statements: list[str] = []
    call: list[str] = []
    for name, parts in _split_serve_assignments(words):
        if name is not None:
            statements.append(f"$env:{name} = {_expr(parts)}")
        else:
            call.append(_expr(parts))
    if not call:
        raise HTTPException(400, "Invalid cmd — no command to run")
    statements.append("& " + " ".join(call))
    return "; ".join(statements)


def _canonical_serve_invocation(
    cmd: str, *, windows_paths: bool = False, allow_target_expansion: bool = True,
) -> str:
    """Re-render a validated invocation so bash runs exactly the checked argv.

    The runner hands the command to bash (`eval` or a script line), whose
    grammar differs from the POSIX rules the validator applies: `$'...'`
    quoting, `${ cmd; }` substitution (bash 5.3), unquoted globs and
    comments all re-split or rewrite text that validated as data. Every word
    is therefore re-quoted. The only expansions kept are those the launcher
    contract uses: `$NAME`/`${NAME}` references written unquoted or in double
    quotes, a leading unquoted `~`, and the allowlisted `$(printf ...)` /
    `$(find ...)` path subshells, each emitted inside double quotes so its
    result stays one argument.
    """
    words, subshells, sentinel_re = _checked_serve_words(cmd, windows_paths=windows_paths)
    assignments_and_args = list(_split_serve_assignments(words))
    if not allow_target_expansion and (
        subshells or any(kind != "lit" for _, parts in assignments_and_args for kind, _, _ in parts)
    ):
        raise HTTPException(400, _LATE_BOUND_SERVE_PATH_ERROR)

    def _render_literal(value: str) -> str:
        out = []
        pos = 0
        for m in sentinel_re.finditer(value):
            if m.start() > pos:
                out.append(shlex.quote(value[pos:m.start()]))
            out.append(f'"{subshells[int(m.group(1))]}"')
            pos = m.end()
        if pos < len(value):
            out.append(shlex.quote(value[pos:]))
        return "".join(out)

    def _render_parts(parts: list[tuple[str, str, str]]) -> str:
        out = []
        for kind, value, _ in parts:
            if kind == "home":
                out.append('"${HOME}"')
            elif kind == "var":
                out.append(f'"${{{value}}}"')
            else:
                out.append(_render_literal(value))
        return "".join(out) or "''"

    rendered: list[str] = []
    for name, parts in assignments_and_args:
        if name is not None:
            rendered.append(f"{name}=" + (_render_parts(parts) if parts else "''"))
        else:
            rendered.append(_render_parts(parts))
    return " ".join(rendered)


_LATE_BOUND_SERVE_PATH_ERROR = (
    "Delegated serve cmd requires explicit literal paths; target-side environment "
    "references, tilde expansion and model discovery cannot be bound to exact approval. "
    "Resolve the path first and submit a new explicit command."
)


def _validate_serve_cmd(
    v: str | None, *, windows_paths: bool = False, allow_target_expansion: bool = True,
) -> str | None:
    """Reject serve commands that aren't in the allowlist or contain shell metachars.

    `req.cmd` is dropped verbatim into a bash/PowerShell wrapper script and
    executed in a tmux session. Without this gate, an admin (or anyone in the
    pre-fix world) could pass arbitrary shell payloads.

    Leading env-var assignments (e.g. `CUDA_VISIBLE_DEVICES=0 python3 ...`)
    are stripped before checking the binary — several of our cmd builders
    prepend them, and they shouldn't trip the allowlist.
    """
    if v is None or v == "":
        return None
    # Collapse backslash-newline line continuations into single spaces. Serve
    # commands (vLLM especially) are routinely pasted multi-line with trailing
    # `\` — that's a safe shell/shlex continuation, so the command stays ONE
    # logical invocation and the leading-token allowlist below still governs.
    v = re.sub(r"\\[ \t]*\r?\n[ \t]*", " ", v).strip()
    # A break that lost its line would join the next option into one word.
    v = re.sub(r"(^|\s)\\(?=\s)", r"\1", v)
    # Backticks and raw newlines are never legitimate here.
    if any(c in v for c in ("`", "\n", "\r")):
        raise HTTPException(400, "Invalid characters in cmd")

    # Known GGUF launcher prelude: strictly validate both the MODEL_FILE
    # subshell expression and every guarded serve invocation.
    m = _GGUF_PRELUDE_RE.match(v)
    if m:
        if not allow_target_expansion:
            raise HTTPException(400, _LATE_BOUND_SERVE_PATH_ERROR)
        if not _is_safe_gguf_prelude_assign(m.group("assign")):
            raise HTTPException(400, "Invalid MODEL_FILE expression in cmd")
        rest = v[m.end():]
        # rest is `[ENV=...] python3 -m llama_cpp.server ... || [ENV=...] llama-server ...`
        parts = [part.strip() for part in rest.split("||")]
        if not parts or any(not part for part in parts):
            raise HTTPException(400, "Invalid serve command after GGUF prelude")
        for part in parts:
            _validate_single_serve_invocation(part)
        return v[:m.end()] + " || ".join(_canonical_serve_invocation(part, windows_paths=windows_paths) for part in parts)

    # Otherwise: a single invocation — no shell metacharacters allowed. The
    # returned text is the canonical rendering the runner executes.
    _validate_single_serve_invocation(v)
    return _canonical_serve_invocation(
        v, windows_paths=windows_paths, allow_target_expansion=allow_target_expansion,
    )


def _append_serve_preflight_exit_lines(runner_lines: list[str], *, keep_shell_open: bool) -> None:
    """Append serve-runner lines that surface preflight failures before exit."""
    runner_lines.append('if [ -n "$ODYSSEUS_PREFLIGHT_EXIT" ]; then')
    runner_lines.append('  echo ""; echo "=== Process exited with code $ODYSSEUS_PREFLIGHT_EXIT ==="')
    if keep_shell_open:
        # Decouple the post-crash interactive shell from the persistent log
        # file. fds 3/4 were saved BEFORE the tee redirect at the top of
        # the runner; restoring them here means the neofetch banner the
        # user's .zshrc prints lands on the tmux pane only, not in the
        # log file the agent's tail_serve_output reads.
        runner_lines.append('  exec 1>&3 2>&4 3>&- 4>&- 2>/dev/null || true')
        runner_lines.append('  sleep 0.2  # let tee child flush + exit')
        runner_lines.append('  exec "${SHELL:-/bin/bash}"')
    else:
        runner_lines.append('  exit "$ODYSSEUS_PREFLIGHT_EXIT"')
    runner_lines.append('fi')


WINGET_LLAMA_CPP = (
    "winget {action} --id ggml.llamacpp -e --silent --disable-interactivity "
    "--accept-source-agreements --accept-package-agreements"
)
WINGET_MISSING_HINT = (
    "ERROR: llama.cpp is not installed, and winget, which installs it, is missing. Get App Installer from the "
    "Microsoft Store, then launch again. Or put llama-server.exe on PATH yourself: https://github.com/ggml-org/llama.cpp/releases"
)


LLAMA_CPP_PYTHON_MISSING = (
    "ERROR: this saved launch uses the llama-cpp-python package, which is not installed here. "
    "Open the model in Launch and start it again to use llama-server instead."
)


def runs_llama_cpp_python(cmd: str) -> bool:
    """A launch saved before Windows moved to llama-server: it needs the Python package and nothing else."""
    return "llama_cpp.server" in (cmd or "") and "llama-server" not in cmd


def _append_llama_cpp_python_check_lines(runner_lines: list[str]) -> None:
    runner_lines.extend([
        'if ! python -c "import llama_cpp.server" >/dev/null 2>&1; then',
        f'  echo "{LLAMA_CPP_PYTHON_MISSING}"',
        '  ODYSSEUS_PREFLIGHT_EXIT=127',
        'fi',
    ])


def _llama_cpp_python_check_ps_lines() -> list[str]:
    return [
        'try { python -c "import llama_cpp.server" 2>$null } catch { $global:LASTEXITCODE = 1 }',
        'if ($LASTEXITCODE -ne 0) {',
        f'  Write-Host "{LLAMA_CPP_PYTHON_MISSING}"',
        '  Write-Host "=== Process exited with code 127 ==="',
        '  exit 127',
        '}',
    ]


def windows_llama_server() -> str:
    """llama-server on this Windows PC, also when winget installed it after Odysseus started."""
    found = shutil.which("llama-server")
    if found or not os.environ.get("LOCALAPPDATA"):
        return found or ""
    winget = Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "WinGet"
    places = [winget / "Links" / "llama-server.exe", *sorted(winget.glob("Packages/ggml.llamacpp*/llama-server.exe"))]
    return next((str(path) for path in places if path.is_file()), "")


def _append_windows_llama_setup_lines(runner_lines: list[str], *, install_only: bool = False) -> None:
    """Git Bash lines that put llama-server on PATH, installing the official Windows build when it is missing."""
    install = WINGET_LLAMA_CPP.format(action="install")
    runner_lines.extend([
        '_ody_winget="$(cygpath -u "${LOCALAPPDATA:-}" 2>/dev/null)/Microsoft/WinGet"',
        '_ody_find_llama() { command -v llama-server >/dev/null 2>&1 && return 0; for _ody_dir in "$_ody_winget"/Packages/ggml.llamacpp* "$_ody_winget/Links"; do',
        '  if [ -f "$_ody_dir/llama-server.exe" ]; then export PATH="$_ody_dir:$PATH"; fi; done; command -v llama-server >/dev/null 2>&1; }',
        'if ! _ody_find_llama; then',
        '  if command -v winget >/dev/null 2>&1; then',
        '    echo "[odysseus] Installing llama.cpp for Windows. This happens once."',
        f'    {install} < /dev/null',
        '  fi',
        '  if ! _ody_find_llama; then',
        '    if command -v winget >/dev/null 2>&1; then echo "ERROR: llama.cpp could not be installed, see the lines above."',
        f"    else echo '{WINGET_MISSING_HINT}'; fi",
        '    ODYSSEUS_PREFLIGHT_EXIT=127',
        '  fi',
    ])
    if install_only:
        runner_lines.extend(['else', f'  {WINGET_LLAMA_CPP.format(action="upgrade")} < /dev/null || true'])
    runner_lines.append('fi')


def _windows_llama_setup_ps_lines(*, install_only: bool = False) -> list[str]:
    """The same for the PowerShell runner of a Windows server."""
    lines = [
        '$winget = "$env:LOCALAPPDATA\\Microsoft\\WinGet"',
        'function Find-Llama { if (Get-Command llama-server -ErrorAction SilentlyContinue) { return $true }; Get-Item "$winget\\Links", "$winget\\Packages\\ggml.llamacpp*" -ErrorAction SilentlyContinue | '
        'Where-Object { Test-Path "$($_.FullName)\\llama-server.exe" } | ForEach-Object { $env:PATH = "$($_.FullName);$env:PATH" }; '
        '[bool](Get-Command llama-server -ErrorAction SilentlyContinue) }',
        'if (-not (Find-Llama)) {',
        '  if (Get-Command winget -ErrorAction SilentlyContinue) {',
        '    Write-Host "[odysseus] Installing llama.cpp for Windows. This happens once."',
        f'    {WINGET_LLAMA_CPP.format(action="install")}',
        '  }',
        '  if (-not (Find-Llama)) {',
        '    if (Get-Command winget -ErrorAction SilentlyContinue) { Write-Host "ERROR: llama.cpp could not be installed, see the lines above." }',
        f"    else {{ Write-Host '{WINGET_MISSING_HINT}' }}",
        '    Write-Host "=== Process exited with code 127 ==="',
        '    exit 127',
        '  }',
    ]
    if install_only:
        lines += ['} else {', f'  {WINGET_LLAMA_CPP.format(action="upgrade")}', '  $global:LASTEXITCODE = 0']
    return lines + ['}']


# Before a configured environment is activated: forget the one Odysseus was started from.
FORGET_ACTIVE_ENVIRONMENT = "unset VIRTUAL_ENV CONDA_PREFIX CONDA_SHLVL CONDA_DEFAULT_ENV"
# After it: conda turns `base` on first, which stays active when the configured name does not exist.
FORGET_ON_FAILED_ACTIVATION = " || unset VIRTUAL_ENV CONDA_PREFIX"
ENVIRONMENT_NOT_FOUND = (
    "ERROR: the Python environment set for this server could not be activated. "
    "Correct or clear its path in Cookbook, then launch again."
)


def _append_engine_setup_lines(runner_lines: list[str], *, label: str, folder: str, module: str, spec: str, nvidia: bool, configured_env: bool = False) -> None:
    """Install a missing Python engine before a launch, into its own folder so it cannot break anything else.

    A server with a configured environment gets it there instead, and nothing is installed when
    that one is missing. Any other active environment is not ours to change: it can be the one
    Odysseus itself runs in. Python 3.12 has wheels for every engine.
    """
    unsupported = (
        f"ERROR: {label} needs an NVIDIA graphics card, and none was found here. "
        "Choose llama.cpp as the engine and a GGUF version of the model instead."
    )
    runner_lines.extend([
        f'_ody_engine="$HOME/.local/share/odysseus/engines/{folder}"',
        '_ody_env="${VIRTUAL_ENV:-${CONDA_PREFIX:-}}"' if configured_env else '_ody_env=""',
        'if [ -z "$_ody_env" ] && [ -x "$_ody_engine/bin/python3" ] && [ -f "$_ody_engine/.ready" ]; then export PATH="$_ody_engine/bin:$PATH"; fi',
        f'if ! command -v {folder} >/dev/null 2>&1 && ! python3 -c "import {module}" >/dev/null 2>&1; then',
    ])
    if nvidia:
        runner_lines.extend([
            '  if ! nvidia-smi -L 2>/dev/null | grep -q "GPU "; then',
            f'    echo "{unsupported}"',
            '    ODYSSEUS_PREFLIGHT_EXIT=127',
            '  elif [ -n "$_ody_env" ]; then',
        ])
    else:
        runner_lines.append('  if [ -n "$_ody_env" ]; then')
    runner_lines.extend([
        f'    echo "[odysseus] Installing {label} in $_ody_env. This happens once and can take several minutes."',
        f'    python3 -m pip install "{spec}"',
        '  else',
        *([f'    echo "{ENVIRONMENT_NOT_FOUND}"', '    ODYSSEUS_PREFLIGHT_EXIT=127', '  fi', 'fi'] if configured_env else []),
    ])
    if configured_env:
        return
    runner_lines.extend([
        f'    echo "[odysseus] Installing {label} in $_ody_engine. This happens once and can take several minutes."',
        # The tool router installs at the same time and shares large downloads; uv gives up on the other after 5 minutes.
        '    export UV_LOCK_TIMEOUT="${UV_LOCK_TIMEOUT:-7200}"',
        '    _ody_uv="$HOME/.local/share/odysseus/engines/uv"',
        '    { [ -x "$_ody_uv/bin/uv" ] || { python3 -m venv "$_ody_uv" && "$_ody_uv/bin/python" -m pip install -q uv; }; } \\',
        '      && "$_ody_uv/bin/uv" venv --quiet --clear --seed --python 3.12 "$_ody_engine" \\',
        f'      && "$_ody_uv/bin/uv" pip install --prerelease=allow --python "$_ody_engine/bin/python3" "{spec}" \\',
        '      && touch "$_ody_engine/.ready" && export PATH="$_ody_engine/bin:$PATH" && hash -r \\',
        f'      && if [ -x "$_ody_engine/bin/{folder}" ] && [ ! -e "$HOME/.local/bin/{folder}" ]; then mkdir -p "$HOME/.local/bin"; ln -sf "$_ody_engine/bin/{folder}" "$HOME/.local/bin/{folder}"; fi',
        '  fi',
        'fi',
    ])


def _append_vllm_linux_preflight_lines(runner_lines: list[str]) -> None:
    """Append Linux vLLM readiness lines that identify the runtime being used."""
    # Keep the user install bin visible for Odysseus-managed `pip install --user`
    # installs, but then report the actual CLI path so external runtimes are clear.
    runner_lines.append('export PATH="$HOME/.local/bin:$PATH"')
    runner_lines.append('ODYSSEUS_VLLM_BIN="$(command -v vllm 2>/dev/null || true)"')
    runner_lines.append('if [ -z "$ODYSSEUS_VLLM_BIN" ]; then')
    runner_lines.append('  echo "ERROR: vLLM is not installed."')
    runner_lines.append('  ODYSSEUS_PREFLIGHT_EXIT=127')
    runner_lines.append('else')
    runner_lines.append('  echo "[odysseus] vLLM CLI: $ODYSSEUS_VLLM_BIN"')
    runner_lines.append('  ODYSSEUS_VLLM_VERSION="$("$ODYSSEUS_VLLM_BIN" --version 2>&1 | head -n 1 || true)"')
    runner_lines.append('  if [ -n "$ODYSSEUS_VLLM_VERSION" ]; then echo "[odysseus] vLLM version: $ODYSSEUS_VLLM_VERSION"; fi')
    runner_lines.append('fi')

def _append_serve_exit_code_lines(
    runner_lines: list[str],
    *,
    keep_shell_open: bool,
    is_pip_install: bool = False,
) -> None:
    """Append serve-runner lines that preserve and report the command exit code."""
    runner_lines.append('ODYSSEUS_CMD_EXIT=$?')
    if is_pip_install:
        runner_lines.append('if [ $ODYSSEUS_CMD_EXIT -eq 0 ]; then echo ""; echo "DOWNLOAD_OK"; fi')
    if keep_shell_open:
        runner_lines.append('echo ""; echo "=== Process exited with code $ODYSSEUS_CMD_EXIT ==="')
        # See preflight branch above for the rationale on restoring fds 3/4.
        runner_lines.append('exec 1>&3 2>&4 3>&- 4>&- 2>/dev/null || true')
        runner_lines.append('sleep 0.2  # let tee child flush + exit')
        runner_lines.append('exec "${SHELL:-/bin/bash}"')
    else:
        runner_lines.append('echo ""; echo "=== Process exited with code $ODYSSEUS_CMD_EXIT ==="')
        runner_lines.append('exit "$ODYSSEUS_CMD_EXIT"')


def append_llama_cpp_clone_line(runner_lines: list[str]) -> None:
    """Fetch the llama.cpp source unless it is already there.

    The Docker image creates an empty ~/llama.cpp because its home folder is not
    writable, and git clones into an empty folder.
    """
    runner_lines.append('    (cd ~ && { [ -f llama.cpp/CMakeLists.txt ] || git clone --depth 1 https://github.com/ggml-org/llama.cpp llama.cpp; })')


def _append_llama_cpp_linux_accel_build_lines(runner_lines: list[str]) -> None:
    """Append Linux llama.cpp build lines that prefer ROCm/HIP when available.

    Cookbook already detects AMD GPUs elsewhere, but the llama.cpp bootstrap used
    to hard-wire CUDA on Linux. That made ROCm hosts attempt a CUDA configure and
    fail with "CUDA Toolkit not found" instead of building with HIP.
    """
    # An official build takes seconds and needs no compiler, git or CUDA toolkit.
    # Compiling below remains for machines it does not cover.
    runner_lines.append('    _odysseus_have_prebuilt=""')
    runner_lines.append('    if command -v python3 >/dev/null 2>&1; then')
    runner_lines.append("      python3 - <<'_ODY_PREBUILT_EOF' && _odysseus_have_prebuilt=1")
    runner_lines.extend(
        (Path(__file__).resolve().parents[1] / "services/cookbook/llama_prebuilt.py").read_text(encoding="utf-8").splitlines())
    runner_lines.append('_ODY_PREBUILT_EOF')
    runner_lines.append('    fi')
    runner_lines.append('  if [ -z "$_odysseus_have_prebuilt" ]; then')
    runner_lines.append('    echo "[odysseus] Compiling llama-server from source (one-time, may take a few minutes)..."')
    # Detect pip-installed nvcc (from vLLM/nvidia CUDA wheels) and put it on PATH
    # so cmake's CUDA configure can find it — BUT only when actual NVIDIA
    # hardware is present. On AMD/Intel hosts the pip nvcc is a misleading
    # leftover (no libcudart, no GPU it could target) and would otherwise
    # send the build down the CUDA branch and fail with "CUDA Toolkit not
    # found" instead of trying Vulkan.
    runner_lines.append('    _odysseus_has_nvidia_hw() {')
    runner_lines.append('      command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L 2>/dev/null | grep -q "GPU " && return 0')
    runner_lines.append('      ls /dev/nvidia* >/dev/null 2>&1 && return 0')
    runner_lines.append('      lspci 2>/dev/null | grep -iE \'VGA|3D|Display\' | grep -iq nvidia && return 0')
    runner_lines.append('      return 1')
    runner_lines.append('    }')
    runner_lines.append('    if _odysseus_has_nvidia_hw; then')
    runner_lines.append('      for _cudir in ~/.local/lib/python*/site-packages/nvidia/cu13 ~/.local/lib/python*/site-packages/nvidia/cu12 ~/.local/lib/python*/site-packages/nvidia/cuda_nvcc; do')
    runner_lines.append('        [ -x "$_cudir/bin/nvcc" ] && export CUDA_HOME="$_cudir" && export PATH="$_cudir/bin:$PATH" && break')
    runner_lines.append('      done')
    runner_lines.append('    fi')
    # rm -rf build so a prior poisoned CMakeCache.txt (e.g. from a failed CUDA
    # or HIP attempt) doesn't cause the next configure to reuse stale settings.
    runner_lines.append('    mkdir -p ~/bin')
    # Try to install cmake / build-essential / git automatically before the
    # build, but ONLY via passwordless sudo (`sudo -n`) — interactive sudo
    # would hang a tmux-backgrounded serve task waiting for a password. If
    # sudo asks for a password the install is skipped silently and the
    # diagnosis pattern (cookbook_routes.py / cookbook_helpers.py) surfaces
    # an explicit "install cmake" suggestion in the Cookbook diagnosis
    # toolbar after the inevitable build failure.
    runner_lines.append('    _odysseus_apt_bootstrap() {')
    runner_lines.append('      local _missing=""')
    runner_lines.append('      command -v cmake >/dev/null 2>&1 || _missing="$_missing cmake"')
    runner_lines.append('      command -v g++ >/dev/null 2>&1 || command -v gcc >/dev/null 2>&1 || _missing="$_missing build-essential"')
    runner_lines.append('      command -v git >/dev/null 2>&1 || _missing="$_missing git"')
    runner_lines.append('      [ -z "$_missing" ] && return 0')
    runner_lines.append('      if command -v apt-get >/dev/null 2>&1 && sudo -n true 2>/dev/null; then')
    runner_lines.append('        echo "[odysseus] Auto-installing missing build deps via apt:$_missing"')
    runner_lines.append('        sudo -n env DEBIAN_FRONTEND=noninteractive apt-get update -qq 2>&1 | tail -3')
    runner_lines.append('        sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends $_missing 2>&1 | tail -5 || true')
    runner_lines.append('      elif command -v pacman >/dev/null 2>&1 && sudo -n true 2>/dev/null; then')
    runner_lines.append('        echo "[odysseus] Auto-installing missing build deps via pacman:$_missing"')
    runner_lines.append('        local _pacpkgs="$(echo "$_missing" | sed -e \'s/build-essential/base-devel/g\')"')
    runner_lines.append('        sudo -n pacman -Sy --needed --noconfirm $_pacpkgs 2>&1 | tail -5 || true')
    runner_lines.append('      elif command -v dnf >/dev/null 2>&1 && sudo -n true 2>/dev/null; then')
    runner_lines.append('        echo "[odysseus] Auto-installing missing build deps via dnf:$_missing"')
    runner_lines.append('        local _dnfpkgs="$(echo "$_missing" | sed -e \'s/build-essential/gcc gcc-c++ make/g\')"')
    runner_lines.append('        sudo -n dnf install -y $_dnfpkgs 2>&1 | tail -5 || true')
    runner_lines.append('      else')
    runner_lines.append('        echo "[odysseus] WARNING: missing build deps ($_missing) — passwordless sudo is unavailable, cannot auto-install. Cookbook Diagnosis will explain the fix after the build fails."')
    runner_lines.append('      fi')
    runner_lines.append('    }')
    runner_lines.append('    _odysseus_apt_bootstrap')
    runner_lines.append('    _odysseus_missing_build_deps=""')
    runner_lines.append('    command -v cmake >/dev/null 2>&1 || _odysseus_missing_build_deps="$_odysseus_missing_build_deps cmake"')
    runner_lines.append('    command -v git >/dev/null 2>&1 || _odysseus_missing_build_deps="$_odysseus_missing_build_deps git"')
    runner_lines.append('    command -v g++ >/dev/null 2>&1 || command -v gcc >/dev/null 2>&1 || _odysseus_missing_build_deps="$_odysseus_missing_build_deps build-essential"')
    runner_lines.append('    if [ -n "$_odysseus_missing_build_deps" ]; then')
    runner_lines.append('      echo "ERROR: llama.cpp source build needs missing packages:$_odysseus_missing_build_deps"')
    runner_lines.append('      if command -v apt-get >/dev/null 2>&1; then')
    runner_lines.append('        echo "Install on this host: sudo apt-get update && sudo apt-get install -y cmake build-essential git"')
    runner_lines.append('      elif command -v pacman >/dev/null 2>&1; then')
    runner_lines.append('        echo "Install on this host: sudo pacman -Sy --needed cmake base-devel git"')
    runner_lines.append('      elif command -v dnf >/dev/null 2>&1; then')
    runner_lines.append('        echo "Install on this host: sudo dnf install -y cmake gcc gcc-c++ make git"')
    runner_lines.append('      fi')
    runner_lines.append('      echo "Alternative: install a native llama-server on PATH, then relaunch."')
    runner_lines.append('      ODYSSEUS_PREFLIGHT_EXIT=127')
    runner_lines.append('    fi')
    append_llama_cpp_clone_line(runner_lines)
    runner_lines.append('    _odysseus_has_vulkan() {')
    runner_lines.append('      ldconfig -p 2>/dev/null | grep -q \'libvulkan\\.so\' && return 0')
    runner_lines.append('      [ -e /usr/lib/libvulkan.so.1 ] && return 0')
    runner_lines.append('      [ -e /usr/lib/x86_64-linux-gnu/libvulkan.so.1 ] && return 0')
    runner_lines.append('      command -v vulkaninfo >/dev/null 2>&1 && return 0')
    runner_lines.append('      return 1')
    runner_lines.append('    }')
    runner_lines.append('    _odysseus_has_vulkan_device() {')
    runner_lines.append('      ls /dev/dri/renderD* >/dev/null 2>&1 && return 0')
    runner_lines.append('      lspci 2>/dev/null | grep -Ei \'VGA|3D|Display\' | grep -Eiq \'AMD|ATI|Radeon\' && return 0')
    runner_lines.append('      return 1')
    runner_lines.append('    }')
    # Backend preference: native ROCm/HIP > native CUDA > Vulkan > CPU.
    # Vulkan is a portable fallback that works on AMD when ROCm isn't
    # installed (e.g. Strix Halo) and on any vendor's discrete GPU, but
    # it's ~30-40% slower than native HIP/CUDA for LLM inference — only
    # pick it when no native toolchain is present.
    # Without the checkout, "rm -rf build" below would run in the home folder.
    runner_lines.append('    if ! cd ~/llama.cpp 2>/dev/null; then')
    runner_lines.append('      echo "ERROR: the llama.cpp source could not be downloaded, so llama-server cannot be compiled."')
    runner_lines.append('      ODYSSEUS_PREFLIGHT_EXIT=127')
    runner_lines.append('    elif command -v hipconfig &>/dev/null || [ -x /opt/rocm/bin/hipconfig ] || [ -x "$ROCM_PATH/bin/hipconfig" ] || [ -x "$HIP_PATH/bin/hipconfig" ]; then')
    runner_lines.append('      rm -rf build')
    runner_lines.append('      if command -v hipconfig &>/dev/null; then')
    runner_lines.append('        export HIPCXX="${HIPCXX:-$(hipconfig -l)/clang}"')
    runner_lines.append('        export HIP_PATH="${HIP_PATH:-$(hipconfig -R)}"')
    runner_lines.append('      fi')
    runner_lines.append('      echo "[odysseus] ROCm/HIP detected — building llama-server with HIP support..."')
    runner_lines.append('      cmake -B build -DCMAKE_BUILD_TYPE=Release -DGGML_HIP=ON && cmake --build build -j"$NPROC" --target llama-server && ln -sf ~/llama.cpp/build/bin/llama-server ~/bin/llama-server')
    runner_lines.append('    elif command -v nvcc &>/dev/null && _odysseus_has_nvidia_hw; then')
    runner_lines.append('      rm -rf build')
    # nvcc alone is not sufficient — pip-installed CUDA wheels or incomplete
    # tooling can expose nvcc without shipping libcudart, causing cmake to fail
    # mid-build with "CUDA runtime library not found". Check cudart explicitly
    # via a small helper so the guard stays readable.
    runner_lines.append('      _odysseus_has_cudart() {')
    runner_lines.append('        ldconfig -p 2>/dev/null | grep -q \'libcudart\\.so\' && return 0')
    runner_lines.append('        local _cuh="${CUDA_HOME:-/usr/local/cuda}"')
    runner_lines.append('        ls "$_cuh/lib64/libcudart.so"* &>/dev/null && return 0')
    runner_lines.append('        ls "$_cuh/lib/libcudart.so"* &>/dev/null && return 0')
    runner_lines.append('        ls /usr/local/cuda/lib64/libcudart.so* &>/dev/null && return 0')
    runner_lines.append('        ls /usr/local/cuda/lib/libcudart.so* &>/dev/null && return 0')
    runner_lines.append('        ls "${_cuh%/cuda_nvcc}/cuda_runtime/lib/libcudart.so"* &>/dev/null && return 0')
    runner_lines.append('        return 1')
    runner_lines.append('      }')
    runner_lines.append('      if _odysseus_has_cudart; then')
    runner_lines.append('        echo "[odysseus] CUDA nvcc + cudart found — building llama-server with CUDA (GPU) support..."')
    runner_lines.append('        cmake -B build -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=ON && cmake --build build -j"$NPROC" --target llama-server && ln -sf ~/llama.cpp/build/bin/llama-server ~/bin/llama-server')
    runner_lines.append('      else')
    runner_lines.append('        echo "[odysseus] WARNING: nvcc found but CUDA runtime (libcudart.so) is not visible — building llama-server for CPU only."')
    runner_lines.append('        echo "[odysseus]   GPU inference will not be available for this llama.cpp build."')
    runner_lines.append('        echo "[odysseus]   Ensure libcudart is installed (e.g. cuda-runtime package) and visible via ldconfig or CUDA_HOME."')
    runner_lines.append('        cmake -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build -j"$NPROC" --target llama-server && ln -sf ~/llama.cpp/build/bin/llama-server ~/bin/llama-server')
    runner_lines.append('      fi')
    runner_lines.append('    elif _odysseus_has_vulkan_device && _odysseus_has_vulkan; then')
    runner_lines.append('      echo "[odysseus] Vulkan-capable GPU detected (no ROCm/CUDA toolchain installed) — building llama-server with Vulkan support..."')
    runner_lines.append('      rm -rf build-vulkan')
    runner_lines.append('      cmake -B build-vulkan -DCMAKE_BUILD_TYPE=Release -DGGML_VULKAN=ON && cmake --build build-vulkan -j"$NPROC" --target llama-server && ln -sf ~/llama.cpp/build-vulkan/bin/llama-server ~/bin/llama-server')
    runner_lines.append('    else')
    runner_lines.append('      echo "[odysseus] WARNING: no HIP/CUDA/Vulkan toolchain found — building llama-server for CPU only."')
    runner_lines.append('      echo "[odysseus]   GPU inference will not be available for this llama.cpp build."')
    runner_lines.append('      echo "[odysseus]   Install Vulkan (libvulkan-dev) / ROCm for AMD GPUs or CUDA tooling for NVIDIA, then re-launch this serve task."')
    runner_lines.append('      rm -rf build')
    runner_lines.append('      cmake -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build -j"$NPROC" --target llama-server && ln -sf ~/llama.cpp/build/bin/llama-server ~/bin/llama-server')
    runner_lines.append('    fi')
    runner_lines.append('  fi  # end _odysseus_have_prebuilt guard')


ODYSSEUS_LLAMA_SHIM_MARKER = "# Auto-generated by Odysseus Cookbook: a `llama-server` lookalike"


def _append_llama_server_resolution_definition_lines(runner_lines: list[str]) -> None:
    """Define the helper shell function that discovers, reconciles and prioritizes llama-server."""
    marker = f"'{_bash_squote(ODYSSEUS_LLAMA_SHIM_MARKER)}'"
    runner_lines.append('_odysseus_resolve_llama_server() {')
    runner_lines.append('  _odysseus_llama_bin=""')
    runner_lines.append(f'  local _marker={marker}')
    runner_lines.append('  local _saved_ifs="$IFS"')
    runner_lines.append("  IFS=':'")
    runner_lines.append('  local -a _parts')
    runner_lines.append('  read -r -a _parts <<< "$PATH"')
    runner_lines.append('  IFS="$_saved_ifs"')
    runner_lines.append('  local _dir _cand')
    runner_lines.append('  for _dir in "${_parts[@]}"; do')
    runner_lines.append('    [ -n "$_dir" ] || continue')
    runner_lines.append('    _cand="$_dir/llama-server"')
    runner_lines.append('    [ -x "$_cand" ] || continue')
    runner_lines.append('    if [ -f "$_cand" ] && [ ! -L "$_cand" ] && grep -Fxq "$_marker" "$_cand" 2>/dev/null; then')
    runner_lines.append('      continue')
    runner_lines.append('    fi')
    runner_lines.append('    if "$_cand" --version >/dev/null 2>&1; then')
    runner_lines.append('      _odysseus_llama_bin="$_cand"')
    runner_lines.append('      break')
    runner_lines.append('    fi')
    runner_lines.append('  done')
    runner_lines.append('  if [ -f "$HOME/bin/llama-server" ] && [ ! -L "$HOME/bin/llama-server" ] && grep -Fxq "$_marker" "$HOME/bin/llama-server" 2>/dev/null; then')
    runner_lines.append('    if [ -n "$_odysseus_llama_bin" ]; then')
    runner_lines.append('      echo "[odysseus] Native llama-server detected — retiring Odysseus compatibility shim in ~/bin"')
    runner_lines.append('      rm -f "$HOME/bin/llama-server"')
    runner_lines.append('      hash -r')
    runner_lines.append('    elif python3 -c "import llama_cpp.server" 2>/dev/null; then')
    runner_lines.append('      _odysseus_llama_bin="$HOME/bin/llama-server"')
    runner_lines.append('    else')
    runner_lines.append('      echo "[odysseus] Removing stale Odysseus llama-server shim (python3 -m llama_cpp.server unavailable)"')
    runner_lines.append('      rm -f "$HOME/bin/llama-server"')
    runner_lines.append('      hash -r')
    runner_lines.append('    fi')
    runner_lines.append('  fi')
    runner_lines.append('  if [ -n "$_odysseus_llama_bin" ]; then')
    runner_lines.append('    local _cand_dir')
    runner_lines.append('    _cand_dir="$(dirname "$_odysseus_llama_bin")"')
    runner_lines.append('    if [ "${PATH%%:*}" != "$_cand_dir" ]; then')
    runner_lines.append('      export PATH="$_cand_dir:$PATH"')
    runner_lines.append('    fi')
    runner_lines.append('    hash -r')
    runner_lines.append('    return 0')
    runner_lines.append('  fi')
    runner_lines.append('  return 1')
    runner_lines.append('}')


def _append_llama_server_shim_definition_lines(runner_lines: list[str]) -> None:
    """Define the helper shell function that generates the Odysseus compatibility shim."""
    _append_llama_server_resolution_definition_lines(runner_lines)
    marker = f"'{_bash_squote(ODYSSEUS_LLAMA_SHIM_MARKER)}'"
    runner_lines.append('_odysseus_create_llama_shim() {')
    runner_lines.append('  local _target="$HOME/bin/llama-server"')
    runner_lines.append(f'  local _marker={marker}')
    runner_lines.append('  if [ -e "$_target" ] || [ -L "$_target" ]; then')
    runner_lines.append('    if [ -f "$_target" ] && [ ! -L "$_target" ] && grep -Fxq "$_marker" "$_target" 2>/dev/null; then')
    runner_lines.append('      : # existing Odysseus shim — safe to replace')
    runner_lines.append('    else')
    runner_lines.append('      echo "[odysseus] WARNING: $_target already exists and is not an Odysseus-managed shim; leaving untouched." >&2')
    runner_lines.append('      return 1')
    runner_lines.append('    fi')
    runner_lines.append('  fi')
    runner_lines.append('  mkdir -p "$HOME/bin" || return 1')
    runner_lines.append('  local _tmp')
    runner_lines.append('  _tmp="$(mktemp "$HOME/bin/.llama-server.odysseus.tmp.XXXXXX")" || {')
    runner_lines.append('    echo "[odysseus] ERROR: unable to create secure temporary llama-server shim in $HOME/bin" >&2')
    runner_lines.append('    return 1')
    runner_lines.append('  }')
    runner_lines.append("  if ! cat > \"$_tmp\" <<'_ODY_LLAMA_SHIM_EOF'")
    runner_lines.append('#!/usr/bin/env bash')
    runner_lines.append(ODYSSEUS_LLAMA_SHIM_MARKER)
    runner_lines.append('# that translates the native CLI to `python -m llama_cpp.server`.')
    runner_lines.append('# Lets cookbook-generated launch commands run unchanged on hosts')
    runner_lines.append('# where only the pip llama-cpp-python package is installed.')
    runner_lines.append('ARGS=()')
    runner_lines.append('while [ $# -gt 0 ]; do')
    runner_lines.append('  case "$1" in')
    runner_lines.append('    -ngl|--gpu-layers|--n-gpu-layers) ARGS+=(--n_gpu_layers "$2"); shift 2 ;;')
    runner_lines.append('    -c|--ctx-size) ARGS+=(--n_ctx "$2"); shift 2 ;;')
    runner_lines.append('    -b|--batch-size) ARGS+=(--n_batch "$2"); shift 2 ;;')
    runner_lines.append('    -ub|--ubatch-size) shift 2 ;;  # llama-cpp-python has no separate ubatch')
    runner_lines.append('    --flash-attn) ARGS+=(--flash_attn true); shift 2 ;;')
    runner_lines.append('    --cache-type-k) ARGS+=(--type_k "$2"); shift 2 ;;')
    runner_lines.append('    --cache-type-v) ARGS+=(--type_v "$2"); shift 2 ;;')
    runner_lines.append('    --n-cpu-moe) ARGS+=(--n_cpu_moe "$2"); shift 2 ;;')
    runner_lines.append('    --mmproj) ARGS+=(--clip_model_path "$2"); shift 2 ;;')
    runner_lines.append('    --image-max-tokens) shift 2 ;;  # native-only')
    runner_lines.append('    --alias) ARGS+=(--model_alias "$2"); shift 2 ;;')
    runner_lines.append('    --no-mmap) ARGS+=(--no_mmap true); shift ;;')
    runner_lines.append('    --no-warmup) shift ;;  # native-only')
    runner_lines.append('    --chat-template) ARGS+=(--chat_format "$2"); shift 2 ;;')
    runner_lines.append('    --fit|--split-mode|--tensor-split|--main-gpu|--parallel|--slot-save-path) shift 2 ;;  # native-only')
    runner_lines.append('    --mlock) ARGS+=(--use_mlock true); shift ;;')
    runner_lines.append('    *) ARGS+=("$1"); shift ;;')
    runner_lines.append('  esac')
    runner_lines.append('done')
    runner_lines.append('exec python3 -m llama_cpp.server "${ARGS[@]}"')
    runner_lines.append('_ODY_LLAMA_SHIM_EOF')
    runner_lines.append('  then')
    runner_lines.append('    rm -f -- "$_tmp"')
    runner_lines.append('    return 1')
    runner_lines.append('  fi')
    runner_lines.append('  chmod +x "$_tmp" || { rm -f -- "$_tmp"; return 1; }')
    runner_lines.append('  mv -f -- "$_tmp" "$_target" || { rm -f -- "$_tmp"; return 1; }')
    runner_lines.append('  hash -r')
    runner_lines.append('  echo "[odysseus] Created llama-server shim → python -m llama_cpp.server (no native binary needed)"')
    runner_lines.append('}')


def append_llama_gpu_layer_lines(runner_lines: list[str], cmd: str) -> None:
    """Let llama.cpp choose how many layers go on the GPU, unless the command says so.

    Builds from before ``--fit``, and the Python fallback server, do not choose.
    Some of them stay on the CPU when they are not told, so they get all layers.
    """
    if "llama-server" not in cmd or re.search(r"\s(?:-ngl|--gpu-layers|--n-gpu-layers)[\s=]", cmd):
        return
    runner_lines += [
        # llama.cpp keeps 1 GiB free by default. Cookbook's own estimate already
        # leaves room, so a model that just fits stays on the GPU.
        'export LLAMA_ARG_FIT_TARGET="${LLAMA_ARG_FIT_TARGET:-512}"',
        "if ! llama-server --help 2>&1 | grep -q -e '--fit'; then",
        '  llama-server() { command llama-server "$@" -ngl 99; }',
        "fi",
    ]


def _append_llama_server_shim_reconciliation_lines(runner_lines: list[str]) -> None:
    """Reconcile an existing ~/bin/llama-server if it is owned by Odysseus Cookbook.

    Invariants:
    - Never touch an arbitrary user-owned executable or symlink.
    - If ~/bin/llama-server is an Odysseus generated shim:
        - If a native llama-server is present and healthy elsewhere on PATH, remove the shim
          so the native binary is used.
        - If python3 -m llama_cpp.server is unavailable, remove the stale shim
          and hash -r so the fallback/build path is triggered.
        - If no healthy native server exists and llama_cpp.server is working, preserve it.
    - If a healthy native candidate exists on PATH (even later in PATH), prioritize it and
      ensure the launched executable is the validated candidate.
    """
    runner_lines.append('[ -r ~/.config/odysseus-llama-cpp-env ] && . ~/.config/odysseus-llama-cpp-env')
    runner_lines.append('if ! declare -F _odysseus_resolve_llama_server >/dev/null 2>&1; then')
    _append_llama_server_resolution_definition_lines(runner_lines)
    runner_lines.append('fi')
    runner_lines.append('_odysseus_resolve_llama_server || true')


def _append_llama_server_mtp_check_lines(runner_lines: list[str]) -> None:
    """Stop with a clear message: a llama-server without MTP cannot load a model file that has it."""
    runner_lines.extend([
        'if ! llama-server --help 2>&1 | grep -q draft-mtp; then',
        '  echo "ERROR: this llama-server is too old for this model. Update llama.cpp on this machine, then launch again."',
        '  echo "Found: $(command -v llama-server)"',
        '  echo',
        '  echo "=== Process exited with code 1 ==="',
        '  exec bash -i',
        'fi',
    ])


def _append_llama_server_finalization_lines(runner_lines: list[str], platform_hint: str = "") -> None:
    """Reconcile post-install launcher availability and enforce fail-closed invariant.

    Guarantees that if python3 -m llama_cpp.server is usable but the `llama-server`
    command is unresolvable, the compatibility launcher is created. If no usable
    launcher exists after all build/install attempts, sets ODYSSEUS_PREFLIGHT_EXIT=127.
    """
    err_msg = (
        f"ERROR: llama.cpp serving is not available on {platform_hint} after install attempts."
        if platform_hint
        else "ERROR: llama.cpp serving is not available after install/build attempts."
    )
    runner_lines.append('if ! declare -F _odysseus_resolve_llama_server >/dev/null 2>&1; then')
    _append_llama_server_resolution_definition_lines(runner_lines)
    runner_lines.append('fi')
    runner_lines.append('if [ -z "$_odysseus_llama_bin" ] && python3 -c "import llama_cpp.server" 2>/dev/null; then')
    runner_lines.append('  _odysseus_create_llama_shim')
    runner_lines.append('  _odysseus_resolve_llama_server || true')
    runner_lines.append('fi')
    runner_lines.append('if [ -z "$_odysseus_llama_bin" ]; then')
    runner_lines.append(f'  echo "{err_msg}"')
    runner_lines.append('  ODYSSEUS_PREFLIGHT_EXIT=127')
    runner_lines.append('fi')


def _llama_cpp_rebuild_cmd(update_source: bool = False) -> str:
    """Shell command that clears the Cookbook-managed llama.cpp build.

    Removes the cached ``llama-server`` symlink, the downloaded official build and
    the ``~/llama.cpp/build*`` directory. The next llama.cpp serve then installs the
    newest official build, or recompiles from source, picking up a CUDA or HIP
    toolchain if one is now available. The serve bootstrap only
    builds when ``llama-server`` is missing from PATH, so without this an
    existing CPU-only build is reused forever. When ``update_source`` is true,
    the command also fast-forwards the Cookbook-managed ``~/llama.cpp`` checkout
    if it exists. The rebuild itself happens on the next serve.
    """
    update_cmd = ''
    if update_source:
        update_cmd = (
            'if [ -d "$HOME/llama.cpp/.git" ]; then '
            'git -C "$HOME/llama.cpp" pull --ff-only --depth 1 || '
            'echo "[odysseus] WARNING: llama.cpp source update failed; clearing cached build anyway."; '
            'elif command -v git >/dev/null 2>&1; then '
            'git clone --depth 1 https://github.com/ggml-org/llama.cpp "$HOME/llama.cpp" || '
            'echo "[odysseus] WARNING: llama.cpp clone failed; clearing cached build anyway."; '
            'fi && '
        )
    return (
        'mkdir -p "$HOME/bin" && '
        f'{update_cmd}'
        'rm -f "$HOME/bin/llama-server" && '
        'rm -rf "$HOME/llama.cpp/build" "$HOME/llama.cpp/build-vulkan" "$HOME/.local/share/odysseus/llama-cpp" && '
        'echo "[odysseus] Cleared the cached llama.cpp build. '
        'Re-launch the serve task to install the newest official build, or to compile it '
        'if none suits this machine (Vulkan, HIP, or CUDA will be used if a matching toolchain is now available)."'
    )


class ModelDownloadRequest(BaseModel):
    repo_id: str
    backend: str | None = None  # "hf" (default) or "ollama"
    include: str | None = None  # glob pattern e.g. "*Q4_K_M*"
    exclude: str | None = None  # glob pattern of files to leave out, e.g. "*Q8_0.gguf"
    hf_token: str | None = None
    env_prefix: str | None = None  # e.g. "source ~/venv/bin/activate"
    remote_host: str | None = None  # e.g. "gpu-box" — run download on this host via SSH
    ssh_port: str | None = None    # e.g. "8022" for Termux
    platform: str | None = None    # "linux", "termux", or "windows"
    local_dir: str | None = None   # base dir to download into (a per-model subfolder is created under it); None = default HF cache
    disable_hf_transfer: bool = False  # careful mode, used by retries and large files: fewer files at a time
    disable_xet: bool = False  # plain HTTP instead of Xet, for connections where Xet stalls


class ServeRequest(BaseModel):
    repo_id: str
    cmd: str
    remote_host: str | None = None
    ssh_port: str | None = None
    env_prefix: str | None = None
    hf_token: str | None = None
    gpus: str | None = None
    platform: str | None = None    # "linux", "termux", or "windows"
    local_dir: str | None = None   # the server's download folder; used when the model is in it
    # Optional explicit image runtime adapter. "auto" preserves compatibility
    # with older callers; catalog-backed launches can set this without relying
    # on model-name heuristics in the generated runner.
    runtime_adapter: str | None = None
    # Name the user gave this launch; shown in Cookbook and in the chat's model list.
    launch_name: str | None = Field(default=None, max_length=80)


def _parse_serve_phase(snapshot: str, task_type: str = "serve") -> dict:
    """Parse the output of a serve task into structured phase info.

    Mirrors ``_parseServePhase`` in static/js/cookbook/domain/running/servePhase.js.
    Both run the cases in tests/fixtures/serve_phase_cases.json. Returns:
        { "phase": str, "status": "ready"|"running"|"", "tps": float|None,
          "reqs": int|None, "pct": int|None }
    """
    import re
    if task_type != "serve" or not snapshot:
        return {}
    # Strip newlines so tmux line-wrapping doesn't break regex matching
    snapshot = re.split(_LLAMA_CPP_IN_PLACE_RE, snapshot)[-1]
    flat = re.sub(r'\s+', ' ', snapshot)
    # Cookbook only checked this model: the Ollama container keeps serving it.
    if re.search(r'Ollama sidecar model is available', flat, re.I):
        return {"phase": "ready", "status": "ready"}
    # Whatever it said before, a server that exited is not up.
    if re.search(r'=== Process exited with code', flat, re.I):
        return {}

    load_matches = re.findall(r'Loading safetensors.*?(\d+)%', flat)
    # Prefer "Downloading (incomplete total...)" (real aggregate bytes) over
    # "Fetching N files" (whole-file count, lags while several chunks load).
    downloading_matches = re.findall(r'Downloading.*?(\d+)%', flat)
    fetching_matches = re.findall(r'Fetching.*?(\d+)%', flat)
    dl_matches = downloading_matches if downloading_matches else fetching_matches
    # Match "Avg generation throughput: X tokens/s, Running: N reqs" (with line-wrap tolerance)
    tps_matches = re.findall(
        r'(?:Avg )?generation throughput:\s*([\d.]+)\s*tokens/s.*?Running:\s*(\d+)\s*reqs',
        flat,
    )

    # Check throughput FIRST — the throughput log line contains "GPU KV cache usage"
    # which would otherwise false-match the warmup check
    if tps_matches:
        tps_str, reqs_str = tps_matches[-1]
        tps = float(tps_str)
        reqs = int(reqs_str)
        return {
            "phase": f"{tps_str} tok/s" if reqs > 0 else "idle",
            "status": "ready",
            "tps": tps,
            "reqs": reqs,
        }
    if "Application startup complete" in flat:
        return {"phase": "ready", "status": "ready"}
    if re.search(r'Ollama API ready on port\s+\d+', flat, re.I):
        return {"phase": "ready", "status": "ready"}
    # HTTP access logs (e.g. GET /v1/models 200 OK) mean the server is up and serving
    if re.search(r'(?:GET|POST)\s+/[^\s]*\s+HTTP/[\d.]+"\s*\d{3}', flat):
        return {"phase": "idle", "status": "ready"}
    # llama.cpp logs "slot" lines for each request, and its speed while it writes.
    if " slot " in flat or "all slots are idle" in flat:
        speeds = list(re.finditer(r'\btg = ([\d.]+) t/s', flat))
        if speeds and speeds[-1].start() > flat.rfind(" slot release:"):
            speed = speeds[-1].group(1)
            return {"phase": f"{speed} tok/s", "status": "ready", "tps": float(speed)}
        return {"phase": "idle", "status": "ready"}
    if re.search(r'\blistening on https?://', flat, re.I):
        return {"phase": "ready", "status": "ready"}
    if re.search(r'load_model: loading model', flat, re.I):
        return {"phase": "loading model", "status": "running"}
    built = re.findall(r'\[\s*(\d{1,3})%\]\s*(?:Building|Linking)', flat, re.I)
    if built:
        pct = min(100, int(built[-1]))
        return {"phase": f"building llama.cpp {pct}%", "status": "running", "pct": pct}
    if (re.search(r'Native llama-server not found|building from source', flat, re.I)
            and not re.search(r'Installed the official llama\.cpp build|Using the llama\.cpp build', flat, re.I)):
        if re.search(r"Cloning into ['\"]?llama\.cpp", flat, re.I) and not re.search(r'Receiving objects:\s*100%', flat, re.I):
            return {"phase": "cloning llama.cpp", "status": "running"}
        if re.search(r'Configuring incomplete|CMake Error', flat, re.I):
            return {}
        if re.search(r'CMAKE_BUILD_TYPE|Detecting CXX|Found Threads|Including CPU backend'
                     r'|CUDA nvcc found|building llama-server', flat, re.I):
            return {"phase": "configuring llama.cpp", "status": "running"}
        if re.search(r'from source', flat, re.I):
            return {"phase": "building llama.cpp", "status": "running"}
        fetched = re.findall(r'\[odysseus\] +(\d{1,3})%', flat)
        if not fetched:
            return {"phase": "installing llama.cpp", "status": "running"}
        pct = int(fetched[-1])
        return {"phase": f"installing llama.cpp {pct}%", "status": "running", "pct": pct}
    if "Loading weights took" in flat:
        return {"phase": "initializing", "status": "running"}
    # "GPU KV cache" alone (during allocation) — not "GPU KV cache usage" (runtime log)
    if "GPU KV cache" in flat and "GPU KV cache usage" not in flat:
        return {"phase": "warming up", "status": "running"}
    if load_matches:
        pct = int(load_matches[-1])
        return {"phase": f"loading {pct}%", "status": "running", "pct": pct}
    if dl_matches:
        pct = int(dl_matches[-1])
        return {"phase": f"downloading {pct}%", "status": "running", "pct": pct}
    setup = [m for m in re.finditer(r"\[odysseus\] (?:Installing (\S+)|Found prebuilt llama-server|Downloading (?:cudart-)?llama-)", snapshot)]
    if setup and not re.search(_MODEL_LOADING_RE, snapshot[setup[-1].end():]):
        return {"phase": f"installing {setup[-1].group(1) or 'llama.cpp'}", "status": "running"}
    if re.search(_MODEL_LOADING_RE, snapshot):
        return {"phase": "loading model", "status": "running"}
    return {}


# First lines llama-server writes while it reads the model.
_MODEL_LOADING_RE = r"load_model:|llama_model_loader|llama_adapter_lora|build_info:"
# Once llama.cpp is in place, the lines about getting it no longer describe the server.
_LLAMA_CPP_IN_PLACE_RE = r"Installed\s+the\s+official\s+llama\.cpp\s+build|Using\s+the\s+llama\.cpp\s+build"


def powershell_command(script: str) -> str:
    """A command line that runs `script` unchanged, whichever shell SSH hands it to."""
    return "powershell -NoProfile -EncodedCommand " + base64.b64encode(script.encode("utf-16-le")).decode("ascii")


# Sets $python to the first Python that runs. The Microsoft Store placeholders
# are also called python and python3, but only print "Python was not found".
WINDOWS_FIND_PYTHON = (
    "$python = Get-Command python, python3, py -All -CommandType Application -ErrorAction SilentlyContinue | "
    "Where-Object { & $_.Source -c 'import sys' *> $null; $LASTEXITCODE -eq 0 } | "
    "Select-Object -First 1 -ExpandProperty Source"
)


def windows_launch_command(session_id: str, runner: str) -> str:
    """Start a runner script on a Windows server so that it outlives the SSH connection.

    Windows ends what an SSH connection started once it closes; WMI starts the
    script outside of it. WMI uses its own environment, so the one of the SSH
    session goes along: PATH decides which Python and tools the script finds.
    """
    return powershell_command(
        "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; "
        "$sd = Join-Path $env:TEMP 'odysseus-sessions'; New-Item -ItemType Directory -Force -Path $sd | Out-Null; "
        f"$log = Join-Path $sd '{session_id}'; $runner = Join-Path $HOME '{runner}'; "
        "$line = 'cmd /d /s /c \"powershell -NoProfile -ExecutionPolicy Bypass -File \"' + $runner + '\" > \"' + $log + '.log\" 2>&1\"'; "
        "$environment = [string[]]@(Get-ChildItem Env: | ForEach-Object { $_.Name + '=' + $_.Value }); "
        "$startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ EnvironmentVariables = $environment }; "
        "$started = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        "-Arguments @{ CommandLine = $line; CurrentDirectory = $HOME; ProcessStartupInformation = $startup }; "
        "if ($started.ReturnValue -ne 0) { [Console]::Error.WriteLine('Windows could not start it, error ' + $started.ReturnValue); exit 1 }; "
        "$started.ProcessId | Out-File -Encoding ascii ($log + '.pid')"
    )


def _ssh(host, cmd, port=None):
    """Build SSH command string with optional port."""
    pf = f"-p {port} " if port and port != "22" else ""
    return f"ssh {pf}{host} '{cmd}'"


def _decode_powershell_quoted_path(path: str) -> str | None:
    if len(path) < 2 or not (path.startswith("'") and path.endswith("'")):
        return None
    quoted = path[1:-1]
    if "'" in quoted.replace("''", ""):
        return None
    return quoted.replace("''", "'")


def _safe_env_prefix(ep: str | None, *, allow_target_expansion: bool = True) -> str | None:
    """Rewrite a `source <path>` env_prefix so it no-ops if the path is missing.
    Prevents `line N: <path>: No such file or directory` errors when a serve
    task is launched against a host that doesn't have the expected venv.

    Also rewrites leading `~/` → `$HOME/` so the path expands inside double
    quotes (bash only tilde-expands unquoted tokens at word start)."""
    if not ep:
        return ep
    import shlex
    # PowerShell path prefixes on the wire use doubled ASCII apostrophes.
    # Decode those before the common path checks. shlex would drop them.
    prefix = ep.strip()
    ps_path = _decode_powershell_quoted_path(prefix[1:].lstrip()) if prefix.startswith("&") else None
    if ps_path is not None:
        parts = ["&", ps_path]
    else:
        try:
            parts = shlex.split(ep, posix=True)
        except ValueError:
            raise HTTPException(400, "Invalid env_prefix")
    if len(parts) != 2 or parts[0] not in {"source", "."}:
        # Bash conda activation emitted by the frontend:
        #   eval "$(conda shell.bash hook)" && conda activate ENV
        m = re.fullmatch(r'eval "\$\(conda shell\.bash hook\)" && conda activate (.+)', ep)
        if m:
            env = m.group(1).strip()
            try:
                env_parts = shlex.split(env, posix=True)
            except ValueError:
                raise HTTPException(400, "Invalid env_prefix")
            if len(env_parts) != 1:
                raise HTTPException(400, "Invalid env_prefix")
            return 'eval "$(conda shell.bash hook)" && conda activate ' + shlex.quote(env_parts[0])

        # Plain conda activation, used by Windows/PowerShell and some manual callers.
        if len(parts) == 3 and parts[0] == "conda" and parts[1] == "activate":
            return "conda activate " + shlex.quote(parts[2])

        # PowerShell venv activation emitted by the frontend:
        #   & 'C:\path\Scripts\Activate.ps1'
        if len(parts) == 2 and parts[0] == "&":
            path = parts[1]
            if any(c in path for c in "\r\n;&|`$<>"):
                raise HTTPException(400, "Invalid env_prefix")
            # Same delegated rule as `source`: the local Git Bash runner turns
            # a leading `~` into the target's $HOME, which approval did not seal.
            if not allow_target_expansion and (path == "~" or path.startswith(("~/", "~\\"))):
                raise HTTPException(400, _LATE_BOUND_SERVE_PATH_ERROR)
            return "& '" + _ps_squote(path) + "'"

        raise HTTPException(400, "Invalid env_prefix")
    path = parts[1]
    if any(c in path for c in "\r\n;&|`$<>"):
        raise HTTPException(400, "Invalid env_prefix")
    # The target's HOME is not sealed by an exact delegated approval.
    if not allow_target_expansion and (path == "~" or path.startswith("~/")):
        raise HTTPException(400, _LATE_BOUND_SERVE_PATH_ERROR)
    # Replace a leading "~/" with "$HOME/" so it survives quoting
    if path.startswith("~/"):
        path = "$HOME/" + path[2:]
    elif path == "~":
        path = "$HOME"
    path = path.replace('"', '\\"')
    return f'[ -f "{path}" ] && source "{path}" || true'


def _local_windows_bash_env_prefix(ep: str | None) -> str | None:
    """Convert a frontend PowerShell venv prefix for the local Git Bash runner."""
    if not ep:
        return ep

    prefix = ep.strip()
    if not prefix.startswith("&"):
        return ep

    raw_path = prefix[1:].lstrip()
    if not raw_path:
        return ep
    if raw_path.startswith("'"):
        path = _decode_powershell_quoted_path(raw_path)
        if path is None:
            return ep
    else:
        path = raw_path.rstrip()
        if "'" in path or '"' in path:
            return ep
    if any(c in path for c in "\r\n;&|`$<>"):
        return ep
    if not path.replace("\\", "/").casefold().endswith("/scripts/activate.ps1"):
        return ep

    bash_path = _git_bash_path(path)
    if "\\" in bash_path:
        return ep
    bash_path = bash_path[: -len("Activate.ps1")] + "activate"
    return "source " + shlex.quote(bash_path)


def _diagnose_serve_output(text: str) -> dict | None:
    """Server-side mirror of the Cookbook UI's common serve diagnoses.

    The browser uses cookbook-diagnosis.js for clickable fixes. This gives
    the agent/tool path the same structured signal so it can retry with an
    adjusted command instead of guessing from raw tmux output.
    """
    if not text:
        return None
    tail = text[-6000:]
    patterns = [
        (
            r"\bKilled\b[^\n]*(?:llama-server|vllm|mlx|python)|exited with code 137\b",
            "This computer ran out of memory and stopped the model. Close other programs or lower the context, then launch again.",
            [],
        ),
        (
            r"No available memory for the cache blocks|Available KV cache memory:.*-",
            "No GPU memory left for KV cache after loading model.",
            [
                {"label": "retry with GPU memory utilization 0.95", "op": "replace", "flag": "--gpu-memory-utilization", "value": "0.95"},
                {"label": "retry with context 2048", "op": "replace", "flag": "--max-model-len", "value": "2048"},
            ],
        ),
        (
            r"(?:failed|unable) to allocate (?:compute|(?:CUDA|Vulkan|ROCm|SYCL|MTL|Metal)\w*) |ggml_vulkan: Device memory allocation",
            "The model and its context do not fit in GPU memory.",
            [
                {"label": "retry with the GPU layers that fit", "op": "remove", "flag": "-ngl"},
                {"label": "retry with context 4096", "op": "replace", "flag": "-c", "value": "4096"},
            ],
        ),
        (
            r"CUDA out of memory|torch\.cuda\.OutOfMemoryError|CUDA error: out of memory|warming up sampler|max_num_seqs.*gpu_memory_utilization",
            "GPU ran out of memory during startup or warmup.",
            [
                {"label": "retry with context 4096", "op": "replace", "flag": "--max-model-len", "value": "4096"},
                {"label": "retry with GPU memory utilization 0.80", "op": "replace", "flag": "--gpu-memory-utilization", "value": "0.80"},
                {"label": "retry with --enforce-eager", "op": "append", "arg": "--enforce-eager"},
            ],
        ),
        (
            r"not divisib|must be divisible|attention heads.*divisible",
            "Tensor parallel size is incompatible with the model.",
            [
                {"label": "retry with tensor parallel size 1", "op": "replace", "flag": "--tensor-parallel-size", "value": "1"},
                {"label": "retry with tensor parallel size 2", "op": "replace", "flag": "--tensor-parallel-size", "value": "2"},
            ],
        ),
        (
            r"KV cache.*too (small|large)|max_model_len.*exceeds|maximum.*context",
            "Context length is too large for available GPU memory.",
            [
                {"label": "retry with context 8192", "op": "replace", "flag": "--max-model-len", "value": "8192"},
                {"label": "retry with context 4096", "op": "replace", "flag": "--max-model-len", "value": "4096"},
            ],
        ),
        (
            r"enable-auto-tool-choice requires --tool-call-parser",
            "Auto tool choice requires an explicit tool call parser.",
            [{"label": "retry with Hermes tool parser", "op": "append", "arg": "--tool-call-parser hermes"}],
        ),
        (
            r"Please pass.*trust.remote.code=True|contains custom code which must be executed to correctly load|does not recognize this architecture|model type.*but Transformers does not",
            "Model requires custom code or newer model support.",
            [{"label": "retry with --trust-remote-code", "op": "append", "arg": "--trust-remote-code"}],
        ),
        (
            r"There is no module or parameter named ['\"]lm_head\.input_scale['\"]|lm_head\.input_scale|weight_scale_2",
            "vLLM cannot load this ModelOpt LM-head quantized checkpoint with the current runtime.",
            [
                {
                    "label": "upgrade vLLM through the environment that provides this CLI, or use a compatible checkpoint",
                    "op": "manual",
                }
            ],
        ),
        (
            r"Either a revision or a version must be specified|transformers\.integrations\.hub_kernels|kernels/layer",
            "vLLM/Transformers kernel package mismatch.",
            [{"label": "update vLLM, Transformers, and kernels on this server", "op": "dependency", "package": "vllm transformers kernels"}],
        ),
        (
            r"Address already in use|bind.*address.*in use",
            "Port is already in use.",
            [{"label": "retry on port 8001", "op": "replace", "flag": "--port", "value": "8001"}],
        ),
        (
            # PyPI torch/vLLM wheels now target CUDA 13, which needs driver 580+.
            # torch: "The NVIDIA driver on your system is too old (found version 12080)";
            # vLLM kernels: "CUDA driver version is insufficient for CUDA runtime version".
            r"NVIDIA driver on your system is too old|CUDA driver version is insufficient",
            "The installed PyTorch/vLLM build needs a newer NVIDIA driver than this server has.",
            [
                {
                    "label": "install builds for the driver's CUDA version, e.g. vLLM's +cu129 wheel from its GitHub release with uv pip install … --torch-backend cu129",
                    "op": "manual",
                },
                {"label": "or update the NVIDIA driver (CUDA 13 builds need driver 580 or newer)", "op": "manual"},
            ],
        ),
        (
            r"No CUDA GPUs are available|no GPU.*found|CUDA_VISIBLE_DEVICES.*invalid",
            "No GPUs are visible to the serve process.",
            [{"label": "clear Cookbook GPU selection or choose available GPUs", "op": "settings", "field": "gpus", "value": ""}],
        ),
        (
            r"Failed to infer device type|NVML Shared Library Not Found|No module named 'amdsmi'|platform is not available",
            "vLLM could not find a supported GPU (CUDA or ROCm). "
            "This machine may have integrated or unsupported graphics only.",
            [
                {"label": "switch to llama.cpp (CPU/Metal, works without a discrete GPU)", "op": "manual"},
                {"label": "switch to Ollama (CPU/Metal, works without a discrete GPU)", "op": "manual"},
            ],
        ),
        (
            r"vllm.*command not found|No module named vllm|ERROR: vLLM is not installed",
            "vLLM is not installed or not in PATH on this server.",
            [{"label": "install vLLM in Cookbook Dependencies", "op": "dependency", "package": "vllm"}],
        ),
        (
            r"sgl_kernel[\s\S]*(Python\.h|libnuma\.so\.1|common_ops|libnvrtc\.so)|"
            r"(Python\.h|libnuma\.so\.1|common_ops|libnvrtc\.so)[\s\S]*sgl_kernel|"
            r"Could not load any common_ops library|"
            r"Please ensure sgl_kernel is properly installed",
            "SGLang native kernel/runtime is missing or mismatched on this server.",
            [
                {"label": "repair sglang-kernel in this Python environment", "op": "dependency", "package": "sglang-kernel"},
                {"label": "install OS packages: libnuma-dev python3.12-dev build-essential", "op": "manual"},
                {"label": "if libnvrtc is still missing, install the matching CUDA/NVRTC runtime on this host", "op": "manual"},
            ],
        ),
        (
            r"sglang.*command not found|No module named sglang|SGLang is not installed",
            "SGLang is not installed or not in PATH on this server.",
            [{"label": "install SGLang in Cookbook Dependencies", "op": "dependency", "package": "sglang[all]"}],
        ),
        (
            r"No module named ['\"]?mlx_lm|mlx_lm.*command not found|MLX is not installed|MLX LM is not installed",
            "MLX LM is not installed on this server.",
            [{"label": "install mlx-lm in Cookbook Dependencies", "op": "dependency", "package": "mlx-lm"}],
        ),
        (
            r"OmniGen2Pipeline|module diffusers has no attribute .*Pipeline|custom_pipeline=.*failed",
            "This image model uses a custom Diffusers pipeline that the launch environment does not know yet.",
            [{"label": "update Diffusers image dependencies", "op": "dependency", "package": "diffusers transformers accelerate"}],
        ),
        (
            r"mflux-generate-qwen.*not found|mflux-generate.*not found|MLX image serving requires mflux|No module named ['\"]?mflux",
            "MLX image serving requires mflux on this Apple Silicon server.",
            [{"label": "install mflux in Cookbook Dependencies", "op": "dependency", "package": "mflux"}],
        ),
        (
            r"mlx-lama-swift|odysseus-mlx-inpaint|mlx-lama-serve|LaMa / MI-GAN MLX inpainting models require",
            "LaMa / MI-GAN MLX inpainting requires an Odysseus-compatible mlx-lama-swift bridge on this Apple Silicon server.",
            [{"label": "build mlx-lama-swift bridge and put odysseus-mlx-inpaint or mlx-lama-serve on PATH", "op": "dependency", "package": "mlx_lama_swift"}],
        ),
        (
            r"mlx-ddcolor-swift|odysseus-mlx-colorize|mlx-ddcolor-serve|DDColor MLX models require",
            "DDColor MLX colorization requires an Odysseus-compatible mlx-ddcolor-swift bridge on this Apple Silicon server.",
            [{"label": "build mlx-ddcolor-swift bridge and put odysseus-mlx-colorize or mlx-ddcolor-serve on PATH", "op": "dependency", "package": "mlx_ddcolor_swift"}],
        ),
        (
            r"Unable to quantize model of type <class ['\"]mlx_lm\.models\.switch_layers\.QuantizedSwitchLinear['\"]>|QuantizedSwitchLinear",
            "MLX-LM tried to quantize an already-quantized DeepSeek switch layer.",
            [
                {"label": "relaunch from the cached local Hugging Face snapshot path on this Mac", "op": "manual"},
                {"label": "Odysseus now rewrites MLX repo-id launches to a cached snapshot when one exists", "op": "manual"},
            ],
        ),
        # System build deps come BEFORE the generic llama.cpp catch-all so
        # cmake / build-essential / git missing → a specific OS-package
        # remediation instead of "install llama-cpp-python[server]" (which
        # itself fails to compile when cmake is absent).
        (
            r"cmake: command not found|cmake.*not found.*[Cc]ould not",
            "cmake is required to build llama.cpp from source but isn't installed on this server.",
            [{"label": "install build deps for llama.cpp (apt: cmake build-essential git / pacman: cmake base-devel git / dnf: cmake gcc-c++ make git / brew: cmake git)", "op": "dependency", "package": "llama-cpp-python[server]"}],
        ),
        (
            r"^(make|g\+\+|gcc): command not found|Could not find C\+\+ compiler",
            "A C/C++ compiler (build-essential) is required to build llama.cpp from source.",
            [{"label": "install build deps for llama.cpp on this server", "op": "dependency", "package": "llama-cpp-python[server]"}],
        ),
        (
            r"^git: command not found",
            "git is required to clone the llama.cpp source tree.",
            [{"label": "install build deps for llama.cpp on this server", "op": "dependency", "package": "llama-cpp-python[server]"}],
        ),
        (
            r"llama-server.*command not found|llama\.cpp.*not found|No module named.*llama_cpp|No module named 'starlette_context'",
            "llama.cpp / llama-cpp-python dependencies are missing.",
            [{"label": "install llama.cpp dependencies or llama-cpp-python[server]", "op": "dependency", "package": "llama-cpp-python[server]"}],
        ),
        (
            r"No GGUF found on this host|no \.gguf file|No GGUF file found",
            "No GGUF file found for this model on this host. The llama.cpp backend needs a .gguf file.",
            [{"label": "download a GGUF build of this model (repo name usually ends in -GGUF, file like Q4_K_M.gguf)", "op": "manual"}],
        ),
        (
            r"No module named 'torch'|No module named torch|No module named 'torchvision'|No module named torchvision|No module named 'diffusers'|No module named diffusers|No module named 'scipy'|No module named scipy|install scipy if you want to use beta sigmas|requires the Torchvision library",
            "Diffusion serving requires PyTorch, Torchvision, Diffusers, Accelerate, and SciPy.",
            [{"label": "install Diffusers image deps in Cookbook Dependencies", "op": "dependency", "package": "diffusers[torch] torchvision accelerate scipy python-multipart"}],
        ),
        (
            r"403 Forbidden|401 Unauthorized|Access to model.*is restricted|gated repo|not in the authorized list|awaiting a review",
            "Model access is gated or unauthorized.",
            [{"label": "set HF token and request model access on HuggingFace", "op": "manual"}],
        ),
    ]
    for pattern, message, suggestions in patterns:
        if re.search(pattern, tail, re.I):
            return {"message": message, "suggestions": suggestions}
    if re.search(r"Traceback \(most recent call last\)", tail, re.I) and not re.search(
        r"Application startup complete|GET /v1/|Uvicorn running on|listening on https?://", tail, re.I
    ):
        return {
            "message": "Python traceback detected during serve startup.",
            "suggestions": [{"label": "inspect traceback and retry with adjusted backend/settings", "op": "manual"}],
        }
    return None


async def run_ssh_command_async(
    remote: str,
    ssh_port: str | None,
    remote_cmd: str,
    *,
    timeout: float,
    connect_timeout: int | None = None,
    strict_host_key_checking: bool | None = None,
    stdin_data: bytes | None = None,
) -> tuple[int, bytes, bytes]:
    """Run an ssh command with centralized timeout and stderr/stdout capture.
    Async version of core.platform_compat.run_ssh_command_sync.
    """
    import asyncio
    proc = await asyncio.create_subprocess_exec(
        *_ssh_exec_argv(
            remote,
            ssh_port,
            remote_cmd=remote_cmd,
            connect_timeout=connect_timeout,
            strict_host_key_checking=strict_host_key_checking,
        ),
        stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        comm = proc.communicate(input=stdin_data) if stdin_data is not None else proc.communicate()
        stdout, stderr = await asyncio.wait_for(comm, timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise
    return proc.returncode or 0, stdout, stderr


async def run_scp_async(
    local_path: str | Path,
    remote: str,
    remote_path: str,
    ssh_port: str | None = None,
    *,
    timeout: float = 60.0,
    connect_timeout: int | None = None,
    strict_host_key_checking: bool | None = None,
) -> tuple[int, bytes, bytes]:
    """Copy a local file to a remote host via scp using an argv list (no shell)."""
    import asyncio
    proc = await asyncio.create_subprocess_exec(
        *_scp_exec_argv(
            local_path,
            remote,
            remote_path,
            ssh_port,
            connect_timeout=connect_timeout,
            strict_host_key_checking=strict_host_key_checking,
        ),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise
    return proc.returncode or 0, stdout, stderr


async def run_local_tmux_launch_async(
    session_id: str,
    script_path: str | Path,
    *,
    timeout: float = 30.0,
) -> tuple[int, bytes, bytes]:
    """Create a detached local tmux session running *script_path* without a shell."""
    import asyncio
    if not _SESSION_ID_RE.fullmatch(str(session_id or "")):
        raise ValueError("Invalid tmux session id")
    script_str = os.fspath(script_path)
    if not script_str or "\x00" in script_str or "\n" in script_str or "\r" in script_str:
        raise ValueError("Invalid tmux script path")
    # Best-effort history-limit bump, matching the previous shell snippet.
    try:
        opt_proc = await asyncio.create_subprocess_exec(
            "tmux",
            "set-option",
            "-g",
            "history-limit",
            "100000",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(opt_proc.wait(), timeout=5.0)
    except Exception:
        pass
    # Pass multiple argv tokens ("bash", script_str) after "--" so tmux executes
    # bash directly via execvp instead of passing a single command string to $SHELL -c.
    proc = await asyncio.create_subprocess_exec(
        "tmux",
        "new-session",
        "-d",
        "-s",
        session_id,
        "--",
        "bash",
        script_str,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise
    return proc.returncode or 0, stdout, stderr
