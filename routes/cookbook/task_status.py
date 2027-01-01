"""Work out what each Cookbook task is doing.

``probe_sessions`` asks every host once for all of its tasks, hosts in parallel.
``describe_task`` then decides the status from what came back, without any I/O.
"""
from __future__ import annotations

import base64
import logging
import re
import secrets
import shlex
import subprocess
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from fastapi import HTTPException

from core.platform_compat import IS_WINDOWS, pid_alive
from routes._validators import validate_remote_host, validate_ssh_port
from routes.cookbook_helpers import _SESSION_ID_RE, _diagnose_serve_output, _parse_serve_phase
from routes.cookbook_output import (
    HF_CACHE_COMPLETE_PROBE, HF_CACHE_INCOMPLETE_PROBE, classify_dead_download, error_aware_output_tail,
)
from routes.shell_routes import TMUX_LOG_DIR

logger = logging.getLogger(__name__)

# Where the serve runner copies its output on Linux and macOS, here or over SSH.
POSIX_LOG_DIR = "/tmp/odysseus-tmux"
OUTPUT_CHARS = 16_000
HOST_TIMEOUT = 12
# A host that is off or hangs would hold up every answer, so it is left alone for a while.
HOST_REST = 45
_resting_until: dict[tuple[str, str], float] = {}
FINISHED = frozenset({"stopped", "done", "completed", "crashed", "error", "failed", "ended", "killed"})

ALIVE, GONE, UNKNOWN = "alive", "gone", "unknown"
ASKED_TO_STOP = frozenset({0, 130, 143})  # a clean exit, Ctrl-C and SIGTERM

_EXIT_RE = re.compile(r"=== Process exited with code\s+(-?\d+)", re.I)
_SHARD_PROGRESS_RE = re.compile(r"model-\d+-of-\d+\.[A-Za-z0-9_.-]+:\s+(?:[0-9]|[1-8][0-9])%")
_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_PIP_RE = re.compile(r"\bpython3? -m pip\b")
NO_FILES_MESSAGE = (
    "No matching files were downloaded. The model repo or filename/quant pattern may be wrong (for example a "
    "':Q4_K_M' tag that does not exist in the repo). Check the repo and the include/quant pattern."
)


@dataclass(frozen=True)
class Task:
    """The parts of a saved task that matter here, checked for use in a command."""

    session_id: str
    type: str
    model: str
    remote: str
    port: str
    platform: str
    status: str
    saved_output: str
    repo_id: str
    local_dir: str
    cmd: str
    is_install: bool

    @classmethod
    def load(cls, raw: dict) -> "Task | None":
        """Read a saved task, or None when it cannot be used safely."""
        session_id = str(raw.get("sessionId") or "")
        if not session_id:
            return None
        # Cookbook state is written by admins, but these values end up in commands.
        if not _SESSION_ID_RE.match(session_id):
            logger.warning("Skipping task with unsafe session_id: %r", session_id)
            return None
        try:
            remote = validate_remote_host(raw.get("remoteHost") or "") or ""
            port = validate_ssh_port(str(raw.get("sshPort") or "")) or ""
        except HTTPException:
            logger.warning("Skipping task %s with unsafe host or port", session_id)
            return None
        payload = raw.get("payload") or {}
        # The name of this field depends on where the task was created.
        model = (raw.get("modelId") or raw.get("repoId") or raw.get("name")
                 or payload.get("repo_id") or payload.get("modelId") or "")
        cmd = payload.get("_cmd") or ""
        return cls(
            session_id=session_id, type=raw.get("type") or "download", model=model, remote=remote,
            port="" if port == "22" else port, platform=raw.get("platform") or "",
            status=str(raw.get("status") or "").lower(), saved_output=str(raw.get("output") or "")[-12_000:],
            repo_id=payload.get("repo_id") or model, local_dir=payload.get("local_dir") or "", cmd=cmd,
            is_install=bool(payload.get("_dep")) or bool(_PIP_RE.search(cmd)),
        )

    @property
    def is_model_download(self) -> bool:
        return self.type == "download" and not self.is_install and "/" in self.repo_id

    @property
    def is_over(self) -> bool:
        return self.status in FINISHED

    @property
    def needs_a_look(self) -> bool:
        """False when its host has nothing new to say.

        A server that was up when it was marked as finished may still be running.
        """
        return not self.is_over or (
            self.type == "serve" and _parse_serve_phase(self.saved_output).get("status") == "ready")


@dataclass(frozen=True)
class Session:
    """What a host said about one task."""

    state: str = UNKNOWN
    output: str = ""
    cache_complete: bool = False
    cache_incomplete: bool = False


# ── Asking the hosts ──

def probe_sessions(tasks: list[Task]) -> dict[str, Session]:
    by_host: dict[tuple, list[Task]] = defaultdict(list)
    for task in tasks:
        windows = task.platform == "windows" if task.remote else IS_WINDOWS
        by_host[(task.remote, task.port, windows)].append(task)

    def ask(host_and_tasks) -> dict[str, Session]:
        (remote, port, windows), members = host_and_tasks
        if windows and not remote:
            return {task.session_id: _probe_local_windows(task) for task in members}
        if time.monotonic() < _resting_until.get((remote, port), 0):
            return {}
        probe = _probe_remote_windows if windows else _probe_posix
        try:
            answers = probe(_ssh(remote, port), members)
        except (OSError, subprocess.SubprocessError) as error:
            logger.info("Cookbook could not check its tasks on %s: %s", remote or "this machine", type(error).__name__)
            answers = {}
        if remote and not answers:
            _resting_until[(remote, port)] = time.monotonic() + HOST_REST
        else:
            _resting_until.pop((remote, port), None)
        return answers

    if not by_host:
        return {}
    found: dict[str, Session] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(by_host)), thread_name_prefix="cookbook-status") as pool:
        for sessions in pool.map(ask, by_host.items()):
            found.update(sessions)
    return found


def _ssh(remote: str, port: str) -> list[str]:
    if not remote:
        return []
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", *(["-p", port] if port else []), remote]


def _probe_posix(connect: list[str], tasks: list[Task]) -> dict[str, Session]:
    # The script goes in through stdin, so the login shell of the host never
    # parses it. The random mark cannot appear in a task's own output.
    mark = f"ody-{secrets.token_hex(12)}"
    done = subprocess.run([*connect, "sh", "-s"], input=_posix_script(mark, tasks).encode(),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=HOST_TIMEOUT)
    return _read_answers(mark, done.stdout.decode("utf-8", "replace"))


def _posix_script(mark: str, tasks: list[Task]) -> str:
    lines = [
        'PATH="$PATH:$HOME/.local/bin:$HOME/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin"',
        # The log is the process's own output. The screen also holds the shell that
        # opens after it, and wraps long lines (-J joins them again).
        "look() {",
        f'  log="{POSIX_LOG_DIR}/$1.log"',
        '  if tmux has-session -t "$1" 2>/dev/null; then state=alive; else state=gone; fi',
        f'  printf "\\n{mark} %s %s\\n" "$1" "$state"',
        f'  if [ -s "$log" ]; then tail -c {OUTPUT_CHARS} "$log"',
        '  elif [ "$state" = alive ]; then tmux capture-pane -t "$1" -p -J -S -500 2>/dev/null; fi',
        "} </dev/null",
        "cache() {",
        f'  if python3 -c "$3" "$1" "$2" 2>/dev/null; then printf "\\n{mark} cache %s\\n" "$4"; fi',
        "} </dev/null",
        f"complete={shlex.quote(HF_CACHE_COMPLETE_PROBE)}",
        f"incomplete={shlex.quote(HF_CACHE_INCOMPLETE_PROBE)}",
    ]
    for task in tasks:
        lines.append(f"look {shlex.quote(task.session_id)}")
        if task.is_model_download:
            where = f"{shlex.quote(task.repo_id)} {shlex.quote(task.local_dir)}"
            lines.append(f'cache {where} "$incomplete" incomplete')
            lines.append(f'[ "$state" = alive ] || cache {where} "$complete" complete')
    lines.append(f'printf "\\n{mark} end\\n"')
    return "\n".join(lines) + "\n"


def _read_answers(mark: str, text: str) -> dict[str, Session]:
    sessions: dict[str, Session] = {}
    session_id, fields = "", {}
    # Without the final mark the answer was cut off, and its last task with it.
    for part in text.split(f"\n{mark} ")[1:]:
        header, _, output = part.partition("\n")
        words = header.split()
        if words[:1] == ["cache"]:
            fields[f"cache_{words[1]}"] = True
            continue
        if session_id:
            sessions[session_id] = Session(**fields)
        if len(words) != 2:
            break
        session_id, fields = words[0], {"state": words[1], "output": clean_output(output)}
    return sessions


def _probe_remote_windows(connect: list[str], tasks: list[Task]) -> dict[str, Session]:
    mark = f"ody-{secrets.token_hex(12)}"
    script = "\n".join([
        "$ErrorActionPreference = 'SilentlyContinue'",
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8",
        "function Look($id) {",
        '  $file = "$env:TEMP\\odysseus-sessions\\$id"',
        '  $owner = Get-Content "$file.pid"',
        "  $state = if ($owner -and (Get-Process -Id $owner)) { 'alive' } else { 'gone' }",
        f'  "`n{mark} $id $state"',
        '  Get-Content "$file.log" -Tail 200',
        "}",
        *(f"Look '{task.session_id}'" for task in tasks),
        f'"`n{mark} end"',
    ])
    # Encoded, because the login shell of a Windows host can be cmd or PowerShell.
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    done = subprocess.run([*connect, "powershell", "-NoProfile", "-EncodedCommand", encoded],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=HOST_TIMEOUT)
    return _read_answers(mark, done.stdout.decode("utf-8", "replace"))


def _probe_local_windows(task: Task) -> Session:
    """Local tasks on Windows are plain processes with a PID file and a log file."""
    try:
        alive = pid_alive(int((TMUX_LOG_DIR / f"{task.session_id}.pid").read_text(encoding="utf-8").strip()))
    except (OSError, ValueError):
        alive = False
    try:
        output = (TMUX_LOG_DIR / f"{task.session_id}.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        output = ""

    def cache_is(probe: str) -> bool:
        try:
            done = subprocess.run(["python3", "-c", probe, task.repo_id, task.local_dir],
                                  capture_output=True, timeout=HOST_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            return False
        return done.returncode == 0

    return Session(
        ALIVE if alive else GONE, clean_output(output[-OUTPUT_CHARS:]),
        cache_complete=not alive and task.is_model_download and cache_is(HF_CACHE_COMPLETE_PROBE),
        cache_incomplete=task.is_model_download and cache_is(HF_CACHE_INCOMPLETE_PROBE),
    )


def clean_output(text: str) -> str:
    """Drop colours, and keep what a terminal would show of a redrawn line."""
    lines = _ESCAPE_RE.sub("", text).replace("\r\n", "\n").split("\n")
    return "\n".join(next((part for part in reversed(line.split("\r")) if part.strip()), "") for line in lines).strip()


# ── Deciding the status ──

def describe_task(task: Task, session: Session) -> dict:
    """The status entry of one task, as the browser and the agent's tools read it."""
    output = session.output or (task.saved_output if task.type == "serve" or task.is_over else "")
    exited = _EXIT_RE.search(output)
    exit_code = int(exited.group(1)) if exited else None
    is_server = task.type == "serve" and not task.is_install
    phase = _parse_serve_phase(output) if is_server else {}
    is_ready = phase.get("status") == "ready"
    diagnosis = _diagnose_serve_output(output) if is_server and output and not is_ready else None
    progress, no_files = pick_download_progress(output), False

    if task.is_over and not (is_ready and session.state == ALIVE):
        status, no_files = _finished_status(task, output, diagnosis)
    elif session.state == UNKNOWN:
        status = UNKNOWN  # one lost connection does not mean that the task stopped
    elif task.is_install:
        status = _install_status(session, exit_code)
    elif task.type == "download":
        status, no_files = _download_status(session, output, exit_code)
    else:
        status = _serve_status(task, session, output, exit_code, phase, diagnosis)

    if task.type == "download" and not task.remote and status != "completed":
        if "%" not in progress and not progress.startswith("Downloading"):
            cached = _local_hf_cache_size(task.model, task.cmd, task.session_id)
            if cached:
                progress = cached
    if status == "completed" and task.type == "download" and session.state != ALIVE:
        progress = progress or "Download complete"
        output = output or "DOWNLOAD_OK"
    if status not in ("ready", "running"):
        phase = {}
    if no_files:
        diagnosis = {"message": NO_FILES_MESSAGE}
    return {
        "session_id": task.session_id,
        "type": task.type,
        "model": task.model.split("/")[-1],
        "status": status,
        "progress": phase.get("phase", "") if task.type == "serve" else progress[:120],
        "phase": phase.get("phase", ""),
        "diagnosis": diagnosis,
        "output_tail": error_aware_output_tail(output, status),
        "exit_code": exit_code,
        "cmd": task.cmd,
        "tps": phase.get("tps"),
        "reqs": phase.get("reqs"),
        "pct": phase.get("pct"),
        "remote": task.remote or "local",
    }


def _finished_status(task: Task, output: str, diagnosis: dict | None) -> tuple[str, bool]:
    marker = classify_dead_download(output) if task.type == "download" else None
    if marker:
        return marker
    if task.status in {"done", "completed"}:
        return "completed", False
    return ("error" if diagnosis or task.status in {"error", "failed"} else "stopped"), False


def _install_status(session: Session, exit_code: int | None) -> str:
    # pip prints "error" for many things it recovers from. Its exit code decides.
    if exit_code is not None:
        return "completed" if exit_code == 0 else "error"
    return "running" if session.state == ALIVE else "stopped"


def _download_status(session: Session, output: str, exit_code: int | None) -> tuple[str, bool]:
    ended = classify_dead_download(output)
    if ended:
        return ended
    alive = session.state == ALIVE
    if session.cache_incomplete or ".incomplete" in output or _SHARD_PROGRESS_RE.search(output):
        return ("running" if alive else "stopped"), False
    if exit_code is not None:
        return ("completed" if exit_code == 0 else "error"), False
    if alive:
        return ("error" if _mentions_failure(output) else "running"), False
    return ("completed" if session.cache_complete else "stopped"), False


def _serve_status(task: Task, session: Session, output: str, exit_code: int | None, phase: dict,
                  diagnosis: dict | None) -> str:
    alive = session.state == ALIVE
    if exit_code is not None and phase.get("status") != "ready":
        # A server is meant to keep running, unless someone closed its session.
        return "stopped" if not alive and exit_code in ASKED_TO_STOP else "error"
    if not alive:
        return "error" if diagnosis else "stopped"
    if phase.get("status") == "ready":
        return "ready"
    if diagnosis:
        return "error"
    if phase:
        return "running"
    if task.status == "ready":
        return "ready"  # the lines that showed it have scrolled out of the log
    return "error" if _mentions_failure(output) else "running"


def _mentions_failure(output: str) -> bool:
    lower = output.lower()
    return "error" in lower or "failed" in lower or "traceback" in lower


_HF_TOTAL_BYTES: dict[str, int] = {}


def _hf_repo_total_bytes(repo: str, session_id: str) -> int:
    """Fetch and cache total repo size in bytes from Hugging Face API."""
    if session_id in _HF_TOTAL_BYTES:
        return _HF_TOTAL_BYTES[session_id]
    if "/" not in repo:
        return 0
    import json
    import urllib.request
    total = 0
    try:
        req = urllib.request.Request(f"https://huggingface.co/api/models/{repo}?blobs=true")
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        total = sum(int(s.get("size") or 0) for s in data.get("siblings") or [])
    except Exception:
        total = 0
    _HF_TOTAL_BYTES[session_id] = total
    return total


def _local_hf_cache_size(model: str, cmd: str = "", session_id: str = "") -> str:
    """Return human-readable size and total of the local HF cache directory."""
    from pathlib import Path
    hub = Path.home() / ".cache" / "huggingface" / "hub"
    repo = model if "/" in model else ""
    if not repo and cmd:
        m = re.search(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", cmd)
        if m:
            repo = m.group(1)
    if repo:
        cache_dir = hub / ("models--" + repo.replace("/", "--"))
    elif model:
        matches = list(hub.glob(f"models--*--{model.split('/')[-1]}"))
        cache_dir = matches[0] if matches else None
        if cache_dir:
            repo = cache_dir.name.removeprefix("models--").replace("--", "/", 1)
    else:
        return ""
    if not cache_dir or not cache_dir.is_dir():
        return ""
    try:
        total = sum(p.stat().st_size for p in cache_dir.rglob("*") if p.is_file())
    except OSError:
        return ""
    if total <= 0:
        return ""

    expected = _hf_repo_total_bytes(repo, session_id) if repo else 0
    gb = total / (1024 ** 3)
    if expected > 0:
        exp_gb = expected / (1024 ** 3)
        return f"{gb:.1f} / {exp_gb:.1f} GB"
    size_str = f"{gb:.1f} GB" if gb >= 0.1 else f"{total / (1024 ** 2):.0f} MB"
    return f"{size_str} downloaded"


def pick_download_progress(output: str) -> str:
    """The most useful progress line: bytes first, then per-file bars, then the last line."""
    lines = [line.strip() for line in output.split("\n") if line.strip()]
    downloading = [line for line in lines if line.startswith("Downloading")]
    if downloading:
        return downloading[-1]
    bars = [line for line in lines if re.search(r"\b(?:100|[1-9]?\d)%", line)
            and ("<" in line or "it/s" in line or "B/s" in line or "safetensors" in line or ".gguf" in line.lower())]
    return (bars or lines or [""])[-1]


def task_statuses(saved: list) -> list[dict]:
    """Status entries for the saved tasks, in their order."""
    tasks = [task for raw in saved if isinstance(raw, dict) and (task := Task.load(raw)) is not None]
    sessions = probe_sessions([task for task in tasks if task.needs_a_look])
    return [describe_task(task, sessions.get(task.session_id, Session())) for task in tasks]


def task_log(saved: list, session_id: str) -> dict | None:
    """The last output of one saved task and whether it still runs, or None when there is no such task."""
    raw = next((raw for raw in saved if isinstance(raw, dict) and raw.get("sessionId") == session_id), None)
    task = Task.load(raw) if raw else None
    if task is None:
        return None
    session = probe_sessions([task]).get(session_id, Session())
    return {"state": session.state, "host": task.remote or "local", "output": session.output}
