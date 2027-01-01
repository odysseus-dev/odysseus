"""Cross-platform OS compatibility helpers.

Odysseus began as a Linux/macOS/Docker-only app. This module centralizes the
small set of OS differences needed to run it *natively* on Windows so the rest
of the codebase can stay platform-agnostic. Import from here instead of
sprinkling ``os.name == "nt"`` checks (and POSIX-only calls) across modules.

Design rules:
  * Stdlib + ctypes only — no new third-party deps (no psutil/pywinpty).
  * POSIX behaviour is unchanged; Windows gets a faithful equivalent or a
    safe, documented no-op.
"""

from __future__ import annotations

import os
import ntpath
import re
import shutil
import socket
import stat
import subprocess
from pathlib import Path
import sys
from typing import Dict, List, Optional, Sequence
import platform

IS_WINDOWS = os.name == "nt"
IS_POSIX = not IS_WINDOWS
# Allows APFEL support and ARM-native binary recommendations on Apple Silicon Macs.
IS_APPLE_SILICON = (
    IS_POSIX
    and platform.system() == "Darwin"
    and platform.machine().lower()
    in {
        "arm64",
        "aarch64",
    }
)


# ── procfs ──────────────────────────────────────────────────────────────────
# Linux exposes one directory per pid under /proc; macOS and Windows have no
# procfs at all. Any code that walks it must skip the walk rather than raise.
# Kept as a module attribute so both branches stay testable on either kind of
# host.
PROC_ROOT = Path("/proc")


def has_procfs() -> bool:
    """True when the host exposes a procfs pid tree that can be scanned."""
    return PROC_ROOT.is_dir()


# ── Loopback name lookup ────────────────────────────────────────────────────
def prefer_ipv4_localhost() -> None:
    """Try 127.0.0.1 before ::1 for ``localhost`` on Windows.

    Windows lists ::1 first and takes about two seconds to give up on a closed
    port, so every call to a local model server bound to IPv4 stalls that long.
    Both addresses stay in the answer, so IPv6-only servers still work.
    """
    if not IS_WINDOWS or getattr(socket.getaddrinfo, "_prefers_ipv4_localhost", False):
        return
    lookup = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        found = lookup(host, *args, **kwargs)
        name = host.decode("ascii", "ignore") if isinstance(host, bytes) else host
        if isinstance(name, str) and name.lower() == "localhost":
            return sorted(found, key=lambda info: info[0] != socket.AF_INET)
        return found

    getaddrinfo._prefers_ipv4_localhost = True
    socket.getaddrinfo = getaddrinfo


# ── File permissions ────────────────────────────────────────────────────────
def safe_chmod(path, mode: int) -> bool:
    """``os.chmod`` that is a harmless no-op on Windows.

    On POSIX we apply the mode — used to lock secret/key files down to 0o600.
    Windows has no POSIX permission bits; files under the user profile are
    already ACL-restricted to that user, so we skip rather than raise. Returns
    True when the mode was actually applied.
    """
    if IS_WINDOWS:
        return False
    try:
        os.chmod(path, mode)
        return True
    except OSError:
        return False


def lock_private_folder(path) -> None:
    """Keep other accounts on this computer out of a folder that holds keys and mail.

    Only the usual creation defaults are tightened, so a folder an operator
    opened or closed on purpose keeps its mode.
    """
    try:
        info = os.stat(path)
    except OSError:
        return
    if not IS_WINDOWS and stat.S_IMODE(info.st_mode) in (0o755, 0o775):
        safe_chmod(path, 0o700)


# ── Account home ────────────────────────────────────────────────────────────
def service_home() -> Path:
    """Return the account home even when a task overrides ``HOME``.

    POSIX reads the passwd entry for the real uid, so a tool that rewrites
    ``HOME`` for a sandboxed child still resolves the service account's own
    home. Windows has no passwd database and no ``os.getuid``; ``Path.home()``
    resolves through the user profile there and is already correct, so it is
    both the Windows answer and the POSIX fallback.
    """
    if IS_WINDOWS:
        return Path.home()
    import pwd  # POSIX-only; imported lazily so this module loads on Windows

    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError):
        return Path.home()


# ── Process detach / liveness / teardown ────────────────────────────────────
def detached_popen_kwargs() -> dict:
    """Keyword args for :class:`subprocess.Popen` that fully detach a child so
    it outlives the request/stream that launched it.

    POSIX: ``start_new_session=True`` (setsid) — new session + process group.
    Windows: ``CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS`` — the child gets
    its own process group (so it isn't killed when the parent's console closes)
    and is detached from any console.
    """
    if IS_WINDOWS:
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200) | getattr(
            subprocess, "DETACHED_PROCESS", 0x00000008
        )
        return {"creationflags": flags}
    return {"start_new_session": True}


def pid_alive(pid: Optional[int]) -> bool:
    """True if a process with ``pid`` is currently running.

    POSIX uses the classic ``os.kill(pid, 0)`` probe. That is **unsafe on
    Windows**: CPython's ``os.kill`` calls ``TerminateProcess(handle, sig)`` for
    any signal other than CTRL_C/CTRL_BREAK, so ``os.kill(pid, 0)`` would *kill*
    the process it is checking. We instead open the process and read its exit
    code via the Win32 API.
    """
    if pid is None:
        return False
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    if IS_WINDOWS:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int
        )
        if not handle:
            return kernel32.GetLastError() != 87  # ERROR_INVALID_PARAMETER: PID absent
        try:
            code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True  # A failed probe does not establish death.
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True  # EPERM and other inspection failures are not ESRCH.


def kill_process_tree(pid: Optional[int], *, start_token=None, pgid=None, require_identity=False):
    """Use the runtime's shared escalating teardown and return verified death.

    Callers retaining durable PIDs must pass their recorded ``start_token``
    with ``require_identity=True``. Native grants retain identity at spawn and
    use containment.release directly; this entry point owns no grant record.
    """
    from src import process_lifecycle
    return process_lifecycle.terminate_tree(
        pid, pgid=pgid, start_token=start_token, require_identity=require_identity,
    )


# ── Shell / executable resolution ───────────────────────────────────────────
_BASH_CACHE: Optional[str] = None
_BASH_PROBED = False

# Common Git-for-Windows install locations to probe when bash isn't on PATH.
_WINDOWS_BASH_ROOT_ENV_VARS = (
    "ProgramFiles",
    "ProgramW6432",
    "ProgramFiles(x86)",
    "LocalAppData",
)
_WINDOWS_BASH_DEFAULT_ROOTS = (
    r"C:\Program Files\Git",
    r"C:\Program Files (x86)\Git",
)
_WINDOWS_BASH_RELATIVE_PATHS = (
    ("bin", "bash.exe"),
    ("usr", "bin", "bash.exe"),
)

# Fallback locations for nvidia-smi on WSL and other Linux distros where it may not be on PATH.
NVIDIA_PATH_CANDIDATES = (
    "/usr/bin/nvidia-smi",
    "/usr/local/bin/nvidia-smi",
    "/usr/local/cuda/bin/nvidia-smi",
    "/usr/lib/wsl/lib/nvidia-smi",
)

# For a remote shell, where the folders that hold nvidia-smi may not be on PATH.
SSH_PATH_OVERRIDE = 'export PATH="$PATH:/usr/bin:/usr/local/bin:/usr/local/cuda/bin:/usr/lib/wsl/lib"; '


def _windows_bash_fallbacks() -> List[str]:
    roots: List[str] = []
    for env_name in _WINDOWS_BASH_ROOT_ENV_VARS:
        base = os.environ.get(env_name)
        if base:
            roots.append(ntpath.join(base, "Git"))
            if env_name == "LocalAppData":
                roots.append(ntpath.join(base, "Programs", "Git"))
    roots.extend(_WINDOWS_BASH_DEFAULT_ROOTS)

    paths: List[str] = []
    seen = set()
    for root in roots:
        for rel in _WINDOWS_BASH_RELATIVE_PATHS:
            path = ntpath.join(root, *rel)
            key = path.lower()
            if key not in seen:
                seen.add(key)
                paths.append(path)
    return paths


def _is_windows_bash_stub(path: str) -> bool:
    lowered = path.lower()
    return (
        "system32\\bash.exe" in lowered
        or "sysnative\\bash.exe" in lowered
        or "windowsapps\\bash.exe" in lowered
    )


def git_bash_path(path: str | Path) -> str:
    """Convert a path to POSIX style suitable for Git Bash on Windows.

    Transforms drive letters (e.g., 'C:\\path') to POSIX '/c/path',
    and uses forward slashes.
    """
    p = Path(path)
    p_str = p.as_posix()
    if IS_WINDOWS and len(p_str) >= 2 and p_str[1] == ":":
        drive = p_str[0].lower()
        return f"/{drive}{p_str[2:]}"
    return p_str


def find_bash() -> Optional[str]:
    """Locate a real ``bash`` interpreter, or None.

    On Windows this is typically Git Bash / WSL. Many Odysseus features (the
    agent ``bash`` tool, background jobs, Cookbook scripts) emit bash syntax, so
    when a bash is present we use it and keep full parity with POSIX. Result is
    cached.
    """
    global _BASH_CACHE, _BASH_PROBED
    if _BASH_PROBED:
        return _BASH_CACHE
    _BASH_PROBED = True
    found = which_tool("bash")
    if found and IS_WINDOWS and _is_windows_bash_stub(found):
        found = None
    if not found and IS_WINDOWS:
        for cand in _windows_bash_fallbacks():
            if os.path.exists(cand):
                found = cand
                break
    _BASH_CACHE = found
    return found


def which_tool(name: str) -> Optional[str]:
    """``shutil.which`` that also tries Windows executable suffixes.

    On Windows, Node/npm shims are ``npx.cmd``/``npm.cmd`` and binaries end in
    ``.exe``; a bare ``which("npx")`` can miss them depending on PATHEXT. We try
    the bare name first, then the common suffixes.
    """
    found = shutil.which(name)
    if found:
        return found
    if IS_WINDOWS:
        for ext in (".cmd", ".exe", ".bat"):
            found = shutil.which(name + ext)
            if found:
                return found
    return None


_SSH_TARGET_RE = re.compile(
    r"^(?:[A-Za-z0-9][A-Za-z0-9._-]*@)?(?:[A-Za-z0-9][A-Za-z0-9._-]*|\[[0-9A-Fa-f:.]+\])$"
)
_SCP_REMOTE_PATH_RE = re.compile(r"^[A-Za-z0-9._/\\~-]+$")
_WINDOWS_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:[\\/]")

_SAFE_SUBPROCESS_ENV_KEYS = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LANGUAGE",
    "TERM",
    "COLORTERM",
    "TMPDIR",
    "TMP",
    "TEMP",
    "TZ",
    "PWD",
    "SHLVL",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
    "NODE_EXTRA_CA_CERTS",
    "NODE_OPTIONS",
    "NPM_CONFIG_CACHE",
    "NPM_CONFIG_PREFIX",
    "PLAYWRIGHT_BROWSERS_PATH",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "DBUS_SESSION_BUS_ADDRESS",
    "XAUTHORITY",
    "SYSTEMROOT",
    "COMSPEC",
    "APPDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "PATHEXT",
    "WINDIR",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "BITWARDENCLI_APPDATA_DIR",
})
_SAFE_SUBPROCESS_ENV_PREFIXES = ("LC_", "XDG_")
_PROXY_ENV_KEYS = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"})


def operator_proxy_env() -> Dict[str, str]:
    """Select operator proxy settings for an explicitly trusted network consumer.

    Proxy URLs can contain credentials. Do not add these to the generic child
    allowlist or use them to bypass destination validation for untrusted URLs.
    Preserve case and NO_PROXY so each client retains its normal precedence.
    """
    return {key: value for key, value in os.environ.items()
            if key.upper() in _PROXY_ENV_KEYS}


def sanitized_subprocess_env(
    extra: Optional[Dict[str, str]] = None,
    *,
    extra_allow: Sequence[str] = (),
) -> Dict[str, str]:
    """Return a minimal environment for child processes without app secrets.

    Preserves standard OS, locale, TLS CA bundle, display, and runtime-path
    variables while stripping application credentials (API keys, passwords,
    tokens, database URLs) unless explicitly passed in ``extra``.
    """
    allowed_exact = _SAFE_SUBPROCESS_ENV_KEYS | {k.upper() for k in extra_allow}
    out: Dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if ku in allowed_exact or ku.startswith(_SAFE_SUBPROCESS_ENV_PREFIXES):
            out[k] = v
    if extra:
        for k, v in extra.items():
            if v is not None:
                out[str(k)] = str(v)
    return out


def _validate_ssh_target(remote: str, ssh_port: str | None) -> tuple[str, str | None]:
    """Validate and normalize an SSH destination and optional TCP port."""
    remote_value = str(remote or "").strip()
    if not remote_value or not _SSH_TARGET_RE.fullmatch(remote_value):
        raise ValueError("Invalid SSH remote host")
    port_value: str | None = None
    if ssh_port is not None and str(ssh_port).strip() != "":
        raw_port = str(ssh_port).strip()
        if not raw_port.isdigit() or not (1 <= int(raw_port) <= 65535):
            raise ValueError("Invalid SSH port")
        port_value = raw_port
    return remote_value, port_value


def posix_shell_command(script: str, *, shell: str = "sh") -> str:
    """One command line that runs ``script`` in a POSIX shell on any server.

    SSH hands the command to the login shell of the account, and fish does not
    understand ``NAME=value`` or ``if ...; then``. Fish also reads backslashes
    inside single quotes, so they are written outside the quotes here.
    """
    quoted = script.replace("\\", "\0").replace("'", "'\\''").replace("\0", "'\\\\'")
    return f"{shell} -c '{quoted}'"


def _ssh_exec_argv(
    remote: str,
    ssh_port: str | None,
    *,
    remote_cmd: str | None = None,
    connect_timeout: int | None = None,
    strict_host_key_checking: bool | None = None,
    reuse_connection: bool = False,
) -> list[str]:
    """Build a consistent ssh argv for remote command execution."""
    remote_value, port_value = _validate_ssh_target(remote, ssh_port)
    argv = ["ssh"]
    if reuse_connection:
        argv.extend(_ssh_reuse_options())
    if connect_timeout is not None:
        argv.extend(["-o", f"ConnectTimeout={int(connect_timeout)}"])
    if strict_host_key_checking is not None:
        argv.extend(
            [
                "-o",
                "StrictHostKeyChecking=yes"
                if strict_host_key_checking
                else "StrictHostKeyChecking=no",
            ]
        )
    if port_value and port_value != "22":
        argv.extend(["-p", port_value])
    argv.append(remote_value)
    if remote_cmd is not None:
        argv.append(remote_cmd)
    return argv


def _scp_exec_argv(
    local_path: str | os.PathLike,
    remote: str,
    remote_path: str,
    ssh_port: str | None = None,
    *,
    connect_timeout: int | None = None,
    strict_host_key_checking: bool | None = None,
) -> list[str]:
    """Build a consistent scp argv for uploading a local file to a remote host."""
    remote_value, port_value = _validate_ssh_target(remote, ssh_port)
    src = os.fspath(local_path)
    dst = str(remote_path or "").strip()
    if (
        not src
        or "\x00" in src
        or "\n" in src
        or "\r" in src
        or src.startswith("-")
    ):
        raise ValueError("Invalid SCP local path")
    # Prevent scp from misinterpreting a relative local path containing ':' as a remote spec.
    if (
        ":" in src
        and not src.startswith("/")
        and not src.startswith("./")
        and not _WINDOWS_DRIVE_PREFIX_RE.match(src)
    ):
        src = "./" + src
    # Legacy scp -O invokes remote `scp -t <dst>` through the remote login shell;
    # enforce a strict shell-safe path allowlist and reject leading '-'.
    if (
        not dst
        or dst.startswith("-")
        or not _SCP_REMOTE_PATH_RE.fullmatch(dst)
    ):
        raise ValueError("Invalid SCP remote path")
    argv = ["scp", "-O"]
    if connect_timeout is not None:
        argv.extend(["-o", f"ConnectTimeout={int(connect_timeout)}"])
    if strict_host_key_checking is not None:
        argv.extend(
            [
                "-o",
                "StrictHostKeyChecking=yes"
                if strict_host_key_checking
                else "StrictHostKeyChecking=no",
            ]
        )
    if port_value and port_value != "22":
        argv.extend(["-P", port_value])
    argv.extend(["-q", "--", src, f"{remote_value}:{dst}"])
    return argv


def _ssh_reuse_options() -> List[str]:
    """Options that let several short commands share one ssh login."""
    if IS_WINDOWS:
        return []
    # Unix socket paths are limited to about 100 characters, so keep this short.
    folder = Path("/tmp") / f"odysseus-ssh-{os.getuid()}"
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
    except OSError:
        return []
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return []
    return ["-o", "ControlMaster=auto", "-o", f"ControlPath={folder}/%C", "-o", "ControlPersist=60"]


def run_ssh_command(
    remote: str,
    ssh_port: str | None,
    remote_cmd: str,
    *,
    timeout: float,
    connect_timeout: int | None = None,
    strict_host_key_checking: bool | None = None,
    text: bool = True,
    reuse_connection: bool = False,
) -> subprocess.CompletedProcess:
    """Run an ssh command with centralized timeout and stderr/stdout capture."""
    return subprocess.run(
        _ssh_exec_argv(
            remote,
            ssh_port,
            remote_cmd=remote_cmd,
            connect_timeout=connect_timeout,
            strict_host_key_checking=strict_host_key_checking,
            reuse_connection=reuse_connection,
        ),
        timeout=timeout,
        capture_output=True,
        text=text,
        # Windows writes in the code page of its language: one "ü" in a message must not lose the whole answer.
        errors="replace" if text else None,
    )
