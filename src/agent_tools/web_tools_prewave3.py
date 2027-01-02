import asyncio
import base64
import contextlib
import contextvars
import json
import logging
import os
import re
import signal
import shutil
import tempfile
import time
import hashlib
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from core import platform_compat
from src import browser_lifecycle, process_lifecycle
from src.constants import MAX_OUTPUT_CHARS

_ACTIVE_BROWSER_SESSIONS: set[str] = set()


# Windows has no SIGKILL; there every kill is a TerminateProcess.
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)


def _user_runtime_dir() -> Path:
    configured = os.getenv("XDG_RUNTIME_DIR")
    if configured:
        return Path(configured)
    return Path(f"/run/user/{os.getuid()}") if hasattr(os, "getuid") else Path(tempfile.gettempdir())


def _service_home() -> Path:
    """Return the account home even when a task overrides ``HOME``."""

    return platform_compat.service_home()


def _host_npm_roots() -> list[Path]:
    """Return user npm roots visible to a runtime using an isolated HOME."""

    roots = [_service_home() / ".npm"]
    roots.extend(Path("/home").glob("*/.npm"))
    roots.append(Path("/root/.npm"))
    return list(dict.fromkeys(roots))


def _accessible_glob(roots: list[Path], pattern: str):
    """Yield matches while ignoring roots unreadable by the service account."""

    for root in dict.fromkeys(roots):
        try:
            yield from root.glob(pattern)
        except (OSError, PermissionError):
            continue


def _browser_executable_candidates() -> list[Path]:
    """Return executable Chromium builds from standard host cache layouts."""

    homes = [_service_home()]
    homes.extend(path for path in _accessible_glob([Path("/home")], "*") if path.is_dir())
    homes.append(Path("/root"))
    patterns = (
        ".cache/ms-playwright/chromium-*/chrome-linux64/chrome",
        ".cache/ms-playwright/chromium_headless_shell-*/"
        "chrome-headless-shell-linux64/chrome-headless-shell",
        ".chromium-browser-snapshots/chromium/linux-*/chrome-linux/chrome",
    )
    candidates = [
        path
        for pattern in patterns
        for path in _accessible_glob(list(dict.fromkeys(homes)), pattern)
        if path.is_file() and os.access(path, os.X_OK)
    ]
    return sorted(dict.fromkeys(candidates), reverse=True)


def _bounded_browser_identity(value: str, *, max_length: int = 20) -> str:
    """Return an agent-browser identity safe for Unix socket paths."""

    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "")).strip("-._")
    if safe == value and 0 < len(safe) <= max_length:
        return safe
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:max_length]


def _scoped_browser_session(namespace: str, session_id: str) -> str:
    """Build one upstream-compatible session key for runtime isolation."""

    scope = f"{str(namespace or 'odysseus-ui')}\0{str(session_id or '')}"
    return f"ody-{_bounded_browser_identity(scope)}"


def _browser_namespace(env: dict[str, str] | None) -> str:
    return str(
        (env or {}).get("ODYSSEUS_BROWSER_NAMESPACE")
        or os.getenv("ODYSSEUS_BROWSER_NAMESPACE", "odysseus-ui")
    ).strip() or "odysseus-ui"


# Browser CLI processes started by the current private_browser call, so a
# cancellation can stop every client it spawned, not only the main command.
_BROWSER_CALL_PROCS: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "_BROWSER_CALL_PROCS", default=None
)


# agent-browser closes alert() by itself, but confirm() and prompt() stay open and block every later action.
_BLOCKING_POPUP_RE = re.compile(
    r"[✗⚠]\s*A JavaScript (?P<kind>\w+) dialog is blocking the page: (?P<text>\".*?\")(?P<advice>[^\n]*)", re.S)


async def _spawn_browser_cli(*command, **kwargs):
    proc = await asyncio.create_subprocess_exec(*command, **kwargs)
    # Identity taken while we hold the unreaped child: teardown later signals
    # its group only while this identity still verifies, never on the pid
    # alone (the event loop may reap it before returncode is observed).
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        with contextlib.suppress(Exception):
            proc._ody_identity = process_lifecycle.ProcessIdentity.capture(pid, pgid=pid)
    tracked = _BROWSER_CALL_PROCS.get()
    if tracked is not None:
        tracked.append(proc)
    return proc


def _browser_pid_file_candidates(
    runtime_dir: Path, namespace: str, session_id: str | None
) -> list[Path]:
    """Return only the daemon pid files owned by one browser runtime.

    Current agent-browser stores ``--session`` state directly below its
    runtime directory.  Older builds used a namespace/run subdirectory, so
    retain that layout as a compatibility fallback.  When no session is
    supplied, only the legacy namespace directory is eligible; never sweep
    all upstream sessions from the shared root.
    """

    browser_root = runtime_dir / "agent-browser"
    legacy_run = (
        browser_root / "namespaces" / _bounded_browser_identity(namespace) / "run"
    )
    if not session_id:
        return list(legacy_run.glob("ody-*.pid")) if legacy_run.is_dir() else []

    scoped = _scoped_browser_session(namespace, session_id)
    candidates = [browser_root / f"{scoped}.pid"]
    if legacy_run.is_dir():
        candidates.extend(
            [
                legacy_run / f"ody-{_bounded_browser_identity(session_id)}.pid",
                legacy_run / f"{scoped}.pid",
            ]
        )
    return list(dict.fromkeys(candidates))


# Linux exposes one command line per pid under /proc; macOS and Windows do not.
# Kept as a module attribute so the procfs-dependent paths stay testable on a
# host that has no procfs, and on one that does.


def _process_command_line(pid: int) -> str | None:
    """Command line of a running process, or ``None`` when it cannot be read.

    ``None`` means "this host cannot tell", not "the process is gone". Off
    Linux there is no procfs to read a command line from, so callers must not
    treat it as proof that the process exited.
    """

    try:
        return (platform_compat.PROC_ROOT / str(pid) / "cmdline").read_bytes().replace(
            b"\0", b" "
        ).decode("utf-8", errors="replace")
    except (OSError, UnicodeError):
        return None


def _process_is_alive(pid: int) -> bool:
    """Whether a pid currently exists.

    Delegates to ``core.platform_compat.pid_alive`` rather than probing with
    ``os.kill(pid, 0)`` directly. That probe is POSIX-only: CPython's Windows
    ``os.kill`` calls ``TerminateProcess(handle, sig)`` for any signal other
    than CTRL_C / CTRL_BREAK, so it would *kill* the daemon it is asked about.
    Windows is also where there is no procfs, which is precisely when this
    function gets called at all.

    ``pid_alive`` reads False for a pid that ``os.kill`` reports with
    ``PermissionError`` — a live process owned by another user. Neither caller
    here wants a different answer: the sweep only unlinks a pid file it wrote
    itself, and treating somebody else's pid as "not our daemon" is the safe
    reading in both.
    """

    return platform_compat.pid_alive(pid)


_SEARCH_ENGINE_QUERY_PARAMS = {
    "google": "q",
    "bing": "q",
    "duckduckgo": "q",
    "search.brave": "q",
    "startpage": "query",
    "ecosia": "q",
    "mojeek": "q",
    "yahoo": "p",
}


def searxng_search_url(query: str) -> str:
    from src.live_browser import _search_url
    return _search_url(str(query or ""))


def searxng_search_url_for_engine(url: str) -> str:
    """Map a public search-engine results URL onto the configured SearXNG.

    Google and friends serve captchas to the automated browser profile. A
    model that asks to browse a Google/Bing/DuckDuckGo search keeps the same
    query but lands on our own SearXNG instead, which stays unblocked.
    """

    raw = str(url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    host = (parsed.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    query = ""
    if re.fullmatch(r"google\.[a-z.]+", host) and parsed.path.startswith("/search"):
        query = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
    else:
        for engine, param in _SEARCH_ENGINE_QUERY_PARAMS.items():
            if host == engine or host.endswith("." + engine) or host.startswith(engine + "."):
                if parsed.path.startswith(("/search", "/sp/search", "/")) and (
                    param in urllib.parse.parse_qs(parsed.query)
                    or "search" in parsed.path
                ):
                    query = urllib.parse.parse_qs(parsed.query).get(param, [""])[0]
                break
    query = str(query or "").strip()
    if not query:
        return raw
    base = str(os.getenv("SEARXNG_INSTANCE") or "http://127.0.0.1:8080").strip().rstrip("/")
    if not base.lower().startswith(("http://", "https://")):
        base = "http://127.0.0.1:8080"
    return base + "/search?" + urllib.parse.urlencode({"q": query})


class PrivateBrowserTool:
    """Small deterministic wrapper around Vercel's agent-browser CLI.

    This is intentionally narrower than handing the model the raw browser MCP
    schema. Use web_search/web_fetch first; this exists for JS-rendered pages,
    forms, clicks, screenshots, and logged-in browser state.
    """

    _ACTIONS = {
        "open",
        "read",
        "snapshot",
        "find",
        "evaluate",
        "click",
        "fill",
        "press",
        "scroll",
        "wait",
        "screenshot",
        "close",
        "batch",
    }
    _AUTO_SCREENSHOT_ACTIONS = {
        "open",
        "snapshot",
        "batch",
        "click",
        "fill",
        "press",
        "scroll",
    }

    @staticmethod
    def _shopping_landing_hint(output: str) -> str:
        """Expose the actionable store link on global retail landing pages."""
        text = str(output or "")
        if not re.search(r"\b(?:global|choose another store|store selector)\b", text, re.IGNORECASE):
            return ""
        match = re.search(
            r'link\s+"(?P<label>Go shopping[^"\n]{0,220})"\s+\[ref=(?P<ref>e\d+)\]',
            text,
            re.IGNORECASE,
        )
        if not match:
            return ""
        label = re.sub(r"\s+", " ", match.group("label")).strip()
        return (
            "Detected page type: global store-selector landing page. "
            f"Local shopping link: @{match.group('ref')} ({label})."
        )

    @staticmethod
    def _retryable_local_open_failure(output: str) -> bool:
        """Return whether a local-page open failed during browser bootstrap.

        ``agent-browser`` keeps a daemon behind the short-lived CLI.  During
        parallel runtime startup the daemon can disappear between the client
        connection and Chromium setup, producing a transient ENOENT/connection
        error.  Retry only this narrow class of failure; page JavaScript errors
        and arbitrary browser failures must still be surfaced to the model.
        """

        text = str(output or "").lower()
        return (
            "could not configure browser" in text
            and "failed to connect" in text
            and ("no such file" in text or "enoent" in text)
        )

    @staticmethod
    def _terminate_subprocess(proc) -> None:
        """Terminate a browser CLI and descendants spawned for its session.

        Every browser CLI is spawned with ``start_new_session``, so it leads a
        group of its own. That group is signalled only while the identity
        captured at spawn still verifies and still leads it; otherwise only
        the held handle is killed. A pid alone — or a group derived from a pid
        that may since have been reaped and reissued — is never signalled,
        and neither is the server's own group.
        """

        identity = getattr(proc, "_ody_identity", None)
        if identity is not None and getattr(proc, "returncode", None) is None:
            verdict = process_lifecycle.group_ownership_verdict(
                identity.pid, identity.pid, identity.start_token)
            if verdict == process_lifecycle.OWNED:
                process_lifecycle.signal_group(identity.pid, identity.pid, _SIGKILL)
        with contextlib.suppress(Exception):
            proc.kill()

    @staticmethod
    def _terminate_owned_chrome(env: dict[str, str]) -> None:
        """Kill Chrome trees created in this runtime's temporary directory.

        agent-browser deliberately keeps its daemon alive after the CLI
        client exits.  If the client is killed while waiting for a response,
        the daemon and its Chrome children are reparented to init and are no
        longer in the client's process group.  Leaving those trees behind
        makes later benchmark tasks contend for resources and can make a
        healthy page look like a browser timeout.  Restrict matching to the
        runtime-owned ``TMPDIR`` and the browser profile prefix; never scan
        or kill a user's normal Chrome profile.
        """

        raw_tmpdir = str(env.get("TMPDIR") or "").strip()
        if not raw_tmpdir:
            return
        try:
            tmpdir = Path(raw_tmpdir).resolve()
        except OSError:
            return
        profile_prefix = str(tmpdir / "agent-browser-chrome-")
        if not platform_compat.has_procfs():
            # Without procfs there is no way to match a reparented Chrome by
            # its command line, and the sweep is an optimisation rather than a
            # correctness requirement.  Leave those trees to the daemon's own
            # lifecycle instead of failing the whole shutdown path.
            return
        owned: list[process_lifecycle.ProcessIdentity] = []
        for entry in platform_compat.PROC_ROOT.iterdir():
            if not entry.name.isdigit():
                continue
            # The command line that matches the profile and the identity that
            # will be signalled are read from the same process.
            seen = process_lifecycle.observe(int(entry.name), _process_command_line)
            if seen is not None and "--user-data-dir=" + profile_prefix in seen.facts:
                owned.append(seen.identity)
        if owned:
            process_lifecycle.terminate_identities(
                sorted(owned, key=lambda identity: identity.pid, reverse=True),
                steps=((_SIGKILL, 1.0),), poll_s=0.02,
            )

    @staticmethod
    def _terminate_owned_daemon(
        env: dict[str, str], session_id: str | None = None
    ) -> dict[str, Any] | None:
        """Terminate the detached agent-browser tree owned by one session.

        Killing only the daemon reparents its Chrome children, so the whole
        POSIX session the daemon leads is cleaned together with the session's
        runtime files and browser profile. Returns the cleanup receipt.
        """

        namespace = _browser_namespace(env)
        receipt = None
        pid_files = []
        if session_id:
            key = _scoped_browser_session(namespace, session_id)
            root = browser_lifecycle.runtime_root(env)
            receipt = browser_lifecycle.force_cleanup(
                root, key, pid_alive=lambda pid: _process_is_alive(pid)
            ).as_dict()
            pid_files.append(root / f"{key}.pid")
        runtime_dir = _user_runtime_dir()
        pid_files = [
            path
            for path in _browser_pid_file_candidates(runtime_dir, namespace, session_id)
            if path not in pid_files
        ]
        for pid_file in pid_files:
            try:
                pid = int(pid_file.read_text().strip())
            except (OSError, ValueError):
                continue
            # A pid file names a slot, not a process: the command-line match
            # and the identity that authorises the signal come from one read.
            seen = process_lifecycle.observe(pid, _process_command_line) if pid > 0 else None
            command_line = seen.facts if seen is not None else None
            if command_line is None:
                # Either the daemon exited between writing its pid file and
                # this pass, or this host has no procfs to ask. Only the first
                # justifies forgetting the pid file. Without procfs we cannot
                # confirm the process is ours, so we neither kill it nor drop
                # the record that would let a later pass find it.
                if not _process_is_alive(pid):
                    with contextlib.suppress(FileNotFoundError, PermissionError, OSError):
                        pid_file.unlink()
                continue
            if "agent-browser" in command_line:
                sweep = process_lifecycle.terminate_identities(
                    [seen.identity], steps=((_SIGKILL, 1.0),), poll_s=0.02,
                )
                if not sweep.survivors and not sweep.unverified:
                    with contextlib.suppress(FileNotFoundError, PermissionError, OSError):
                        pid_file.unlink()
        return receipt

    @staticmethod
    def _owned_daemon_exists(env: dict[str, str], session_id: str | None) -> bool:
        """Return whether this runtime has a live agent-browser daemon.

        A ``close`` command against a session that has never been started can
        bootstrap a fresh daemon and wait for its browser indefinitely.  Only
        reset sessions that have an exact, verified pid-file match.
        """

        if not session_id:
            return False
        namespace = _browser_namespace(env)
        key = _scoped_browser_session(namespace, session_id)
        root = browser_lifecycle.runtime_root(env)
        if browser_lifecycle.has_live_daemon(
            root, key, pid_alive=lambda pid: _process_is_alive(pid)
        ):
            return True
        runtime_dir = _user_runtime_dir()
        for pid_file in _browser_pid_file_candidates(runtime_dir, namespace, session_id):
            if pid_file == root / f"{key}.pid":
                continue
            try:
                pid = int(pid_file.read_text().strip())
            except (OSError, ValueError):
                continue
            command_line = _process_command_line(pid)
            if command_line is None:
                # Without procfs we can only tell that something with this pid
                # is alive, not that it is agent-browser. The pid file is our
                # own namespaced one, so treat a live pid as a match: answering
                # "no daemon" here is what lets `close` bootstrap a fresh one
                # and wait on its browser forever.
                if _process_is_alive(pid):
                    return True
                continue
            if "agent-browser" in command_line:
                return True
        return False

    @staticmethod
    def _local_agent_browser_binary() -> str | None:
        """Find the native installed binary before falling back to npx.

        The package's ``.bin/agent-browser`` entrypoint is a Node wrapper. It
        launches the persistent native daemon with inherited stdio, which can
        leave the harness's subprocess pipes open after the CLI request has
        completed. Calling the native binary directly avoids that pipe leak.
        """

        candidates = sorted(
            (
                path
                for path in _accessible_glob(
                    [npm_root / "_npx" for npm_root in _host_npm_roots()],
                    "*/node_modules/agent-browser/bin/agent-browser-linux-x64",
                )
                if path.is_file() and os.access(path, os.X_OK)
            ),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        return str(candidates[0]) if candidates else None

    @staticmethod
    def _resolve_workspace_path(raw_path: str) -> Path:
        """Resolve a logical agent path inside the active task workspace."""

        # Reuse the central path policy so browser screenshots obey the same
        # /workspace alias, traversal checks, and sensitive-file restrictions
        # as the native filesystem/media tools.
        from src.tool_execution import _resolve_tool_path

        return Path(_resolve_tool_path(raw_path))

    @classmethod
    def _resolve_local_file_url(cls, url: str) -> str:
        """Map a local logical workspace reference into its real file URL."""

        raw_url = str(url or "").strip()
        if raw_url == "/workspace" or raw_url.startswith("/workspace/"):
            resolved = cls._resolve_workspace_path(
                urllib.parse.unquote(raw_url)
            )
            return resolved.as_uri()
        parsed = urllib.parse.urlsplit(raw_url)
        if parsed.scheme.lower() != "file":
            return raw_url
        if parsed.netloc not in {"", "localhost"}:
            raise ValueError("private_browser file URL must use the local workspace")
        raw_path = urllib.parse.unquote(parsed.path)
        resolved = cls._resolve_workspace_path(raw_path)
        return resolved.as_uri()

    # Time allowed beyond the action timeout for one bounded recovery attempt.
    _RECOVERY_BUDGET_S = 75
    _CLOSE_TIMEOUT_S = 10

    async def execute(self, content: str, ctx: dict) -> dict:
        """Run one browser action inside its session's lifecycle.

        Actions on one session are serialized. A call without an owning
        Odysseus session gets a browser of its own that is closed before the
        call returns; it never falls back to agent-browser's shared default
        session. Cancellation stops every CLI client the call started and
        cleans the session's browser tree, because its state is unknown.
        """

        ctx = dict(ctx) if isinstance(ctx, dict) else {}
        session_id = str(ctx.get("session_id") or "").strip()
        ephemeral = not session_id
        if ephemeral:
            session_id = f"ephemeral-{uuid.uuid4().hex}"
            ctx["session_id"] = session_id
        runtime_env = ctx.get("subproc_env") if isinstance(ctx.get("subproc_env"), dict) else {}
        key = _scoped_browser_session(_browser_namespace(runtime_env), session_id)
        browser = browser_lifecycle.session_for(key, ephemeral)
        clock = browser_lifecycle.StageClock()
        procs: list = []
        token = _BROWSER_CALL_PROCS.set(procs)
        lock = browser.lock()
        acquired = False
        try:
            await lock.acquire()
            acquired = True
            result = await self._execute_unlocked(content, ctx, browser=browser, clock=clock)
            if ephemeral:
                await self._release_session(browser, session_id, clock)
            if isinstance(result, dict) and browser.env is not None:
                result["browser_lifecycle"] = browser.receipt(clock)
            return result
        except asyncio.CancelledError:
            if acquired:
                for proc in procs:
                    if getattr(proc, "returncode", None) is None:
                        self._terminate_subprocess(proc)
                if browser.env is not None and not (ctx or {}).get("browser_shared_live"):
                    self._terminate_owned_daemon(browser.env, session_id)
                    browser.discarded("cancelled")
            raise
        except Exception:
            if acquired and ephemeral and browser.env is not None:
                self._terminate_owned_daemon(browser.env, session_id)
            raise
        finally:
            if acquired:
                lock.release()
            _BROWSER_CALL_PROCS.reset(token)
            if ephemeral:
                browser_lifecycle.forget(key)
                _ACTIVE_BROWSER_SESSIONS.discard(key)

    async def _release_session(
        self,
        browser: browser_lifecycle.BrowserSession,
        session_id: str,
        clock: browser_lifecycle.StageClock,
    ) -> None:
        """Close a session gracefully, then verify nothing it owned survives."""

        if browser.env is None:
            return
        started = time.monotonic()
        graceful = False
        if self._owned_daemon_exists(browser.env, session_id):
            proc = None
            try:
                proc = await _spawn_browser_cli(
                    *browser.command_prefix,
                    "close",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=browser.env,
                    start_new_session=True,
                )
                await asyncio.wait_for(proc.wait(), timeout=self._CLOSE_TIMEOUT_S)
                graceful = (proc.returncode or 0) == 0
            except Exception:
                if proc is not None:
                    self._terminate_subprocess(proc)
        receipt = self._terminate_owned_daemon(browser.env, session_id)
        verified = bool(receipt.get("verified")) if isinstance(receipt, dict) else False
        clock.record("close", started, verified or graceful)
        clock.extra["cleanup"] = {"graceful_close": graceful, **(receipt or {})}
        if browser.page_url:
            clock.extra["closed_page_url"] = browser.page_url
        browser.discarded("closed")

    def _discard_session(
        self,
        browser: browser_lifecycle.BrowserSession,
        env: dict[str, str],
        session_id: str,
        clock: browser_lifecycle.StageClock,
        state: str,
    ) -> None:
        """Force-clean a session whose browser state can no longer be trusted."""

        started = time.monotonic()
        receipt = self._terminate_owned_daemon(env, session_id or None)
        verified = bool(receipt.get("verified")) if isinstance(receipt, dict) else False
        clock.record("forced_cleanup", started, verified, reason=state)
        clock.extra["cleanup"] = receipt
        browser.discarded(state)

    @staticmethod
    def _navigation_target(action: str, args: dict) -> str:
        """URL this action navigates the session to, or ``""``."""

        if action == "read" and any(
            str(args.get(key) or "").strip() for key in ("selector", "target", "ref")
        ):
            return ""
        if action in {"open", "read"}:
            return str(args.get("url") or "").strip()
        if action == "batch" and isinstance(args.get("commands"), list):
            target = ""
            for command in args["commands"]:
                if (
                    isinstance(command, list)
                    and len(command) > 1
                    and str(command[0]).lower() in {"open", "goto", "navigate"}
                ):
                    target = str(command[1]).strip()
            return target
        return ""

    @staticmethod
    def _read_page_from_rows(output: str) -> dict[str, Any]:
        """Page text from an open + ``get text`` batch, only if both succeeded."""

        try:
            rows = json.loads(output)
        except (ValueError, TypeError):
            rows = None
        if not isinstance(rows, list) or len(rows) != 2 or not all(isinstance(r, dict) for r in rows):
            return {"ok": False, "error": "private_browser read returned no structured page result"}
        opened, extracted = rows
        for row in rows:
            if row.get("success") is not True:
                return {"ok": False, "error": f"private_browser read failed: {row.get('error') or 'unknown error'}"}
        opened_result = opened.get("result") if isinstance(opened.get("result"), dict) else {}
        extracted_result = extracted.get("result") if isinstance(extracted.get("result"), dict) else {}
        text = extracted_result.get("text")
        if not isinstance(text, str):
            return {"ok": False, "error": "private_browser read observed no page text"}
        url = str(opened_result.get("url") or extracted_result.get("origin") or "")
        title = str(opened_result.get("title") or "")
        header = "\n".join(part for part in (title, url) if part)
        return {"ok": True, "url": url, "text": f"{header}\n\n{text}".strip()}

    @staticmethod
    def _batch_navigation_outcome(output: str, command_ok: bool) -> tuple[str, str]:
        """Outcome of a batch's last navigation: ``ok``, ``failed`` or ``unknown``.

        A later command failing does not undo a navigation that succeeded,
        so the per-command rows decide, not the batch exit status.
        """

        try:
            rows = json.loads(output)
        except (ValueError, TypeError):
            rows = None
        if isinstance(rows, list):
            for row in reversed(rows):
                command = row.get("command") if isinstance(row, dict) else None
                if not (
                    isinstance(command, list)
                    and command
                    and str(command[0]).lower() in {"open", "goto", "navigate"}
                ):
                    continue
                if row.get("success") is True:
                    result = row.get("result") if isinstance(row.get("result"), dict) else {}
                    return "ok", str(result.get("url") or "")
                return "failed", ""
        return ("ok", "") if command_ok else ("unknown", "")

    @staticmethod
    def _navigated_url(output: str) -> str:
        """Final URL reported by ``open`` (after redirects), when present."""

        match = re.search(r"^\s+([a-z][a-z0-9+.-]*:\S+)\s*$", str(output or ""), re.MULTILINE)
        return match.group(1) if match else ""

    async def _execute_unlocked(
        self,
        content: str,
        ctx: dict,
        *,
        browser: browser_lifecycle.BrowserSession,
        clock: browser_lifecycle.StageClock,
        retry: bool = False,
        deadline: float | None = None,
    ) -> dict:
        args, err = self._parse_args(content)
        if err:
            return {"error": err, "exit_code": 1}
        args.pop("_odysseus_browser_retry", None)

        requested_action = str(args.get("action") or "").strip().lower()
        _is_search_action = requested_action == "search"
        action = requested_action
        if action in {"goto", "navigate", "search"}:
            action = "open"
            args["action"] = "open"
        if action not in self._ACTIONS:
            return {
                "error": "private_browser: action must be one of "
                + ", ".join(sorted(self._ACTIONS)),
                "exit_code": 1,
            }

        # ``snapshot`` captures the already-open browser page.  It has no
        # target-path argument, but a model can plausibly confuse it with the
        # image-inspection tool.  Previously that typo was silently ignored,
        # allowing a stale page from the browser session to be presented as
        # evidence about an unrelated local image.  Reject it before starting
        # a browser process and point the agent to the native visual tool.
        if action == "snapshot" and str(args.get("path") or "").strip():
            return {
                "error": (
                    "private_browser snapshot does not accept path. "
                    "Use inspect_media with {\"path\": \"/workspace/...\"} "
                    "to inspect a local image, PDF, SVG, or video; use "
                    "private_browser open with a file:///workspace/*.html URL "
                    "to inspect a local HTML page."
                ),
                "exit_code": 1,
            }

        # The Browser panel finds it the same way. Two versions restart each other's browser and lose the page.
        from src import browser_tool
        binary = browser_tool.find() or self._local_agent_browser_binary()
        cmd_prefix = [binary] if binary else ["npx", "-y", "agent-browser"]
        if not binary and not shutil.which("npx"):
            return {
                "error": (
                    "private_browser requires agent-browser or npx. "
                    "Install with `npm install -g agent-browser && agent-browser install`."
                ),
                "exit_code": 1,
            }

        cmd_prefix = self._with_session_args(cmd_prefix, ctx)
        timeout_s = self._timeout_seconds(args, action=action)
        screenshot_path: Path | None = None
        batch_screenshot_paths: list[Path] = []
        command_args = dict(args)
        try:
            if _is_search_action:
                query = str(
                    command_args.get("query")
                    or command_args.get("q")
                    or command_args.get("url")
                    or ""
                ).strip()
                if not query:
                    raise ValueError("private_browser search requires query")
                command_args["url"] = searxng_search_url(query)
                logging.getLogger(__name__).info(
                    "private_browser search action routed to SearXNG")
            candidate_url = str(command_args.get("url") or "").strip()
            if action in {"open", "read"} and (
                candidate_url.lower().startswith("file://")
                or candidate_url == "/workspace"
                or candidate_url.startswith("/workspace/")
            ):
                command_args["url"] = self._resolve_local_file_url(
                    candidate_url
                )
                # agent-browser's `read URL` path accepts only HTTP(S), while
                # `open` supports local file URLs and returns page state. Treat
                # a model's local read request as the supported visual open.
                if action == "read":
                    action = "open"
            if action in {"open", "read"}:
                candidate_url = str(command_args.get("url") or "").strip()
                redirected = searxng_search_url_for_engine(candidate_url)
                if redirected != candidate_url:
                    command_args["url"] = redirected
                    logging.getLogger(__name__).info(
                        "private_browser redirected search-engine URL to SearXNG")
            elif action == "batch" and isinstance(command_args.get("commands"), list):
                for command in command_args["commands"]:
                    if (
                        isinstance(command, list)
                        and len(command) > 1
                        and str(command[0]).lower() in {"open", "goto", "navigate"}
                    ):
                        original = str(command[1])
                        redirected = searxng_search_url_for_engine(original)
                        if redirected != original:
                            command[1] = redirected
                            logging.getLogger(__name__).info(
                                "private_browser redirected batch search-engine URL to SearXNG")
            elif action == "screenshot" and str(command_args.get("path") or "").strip():
                resolved_screenshot = self._resolve_workspace_path(
                    str(command_args["path"])
                )
                if resolved_screenshot.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
                    raise ValueError(
                        "screenshot path is an image OUTPUT destination, not a page to inspect; "
                        "use a .png, .jpg or .jpeg destination, or omit path. "
                        "Use open with url to view an HTML page first."
                    )
                command_args["path"] = str(resolved_screenshot)
                screenshot_path = resolved_screenshot
        except (OSError, ValueError) as exc:
            return {"error": f"private_browser path rejected: {exc}", "exit_code": 1}
        if action == "screenshot" and not str(command_args.get("path") or "").strip():
            screenshot_path = self._new_screenshot_path()
            command_args["path"] = str(screenshot_path)
        elif action == "batch":
            command_args["commands"], batch_screenshot_paths = self._normalize_batch_screenshots(
                command_args.get("commands")
            )

        command, stdin_data, err = self._command_for_action(cmd_prefix, action, command_args)
        if err:
            return {"error": err, "exit_code": 1}

        progress_cb = ctx.get("progress_cb") if isinstance(ctx, dict) else None
        if progress_cb:
            await progress_cb({"elapsed_s": 0, "tail": f"private_browser: {action}"})

        # Capture the service account's npm cache before the tool sandbox
        # replaces HOME with the task data directory. Without this, every
        # isolated task asks npx to download agent-browser into a fresh cache
        # and commonly hits the 45 second browser timeout.
        host_npm_cache = (
            os.environ.get("npm_config_cache")
            or os.environ.get("NPM_CONFIG_CACHE")
            or str(_service_home() / ".npm")
        )
        env = dict(os.environ)
        if isinstance(ctx, dict) and isinstance(ctx.get("subproc_env"), dict):
            env.update(ctx["subproc_env"])
        # The task runner gives ordinary subprocesses an isolated HOME. The
        # browser daemon is different: Chromium's crashpad/profile bootstrap
        # requires a real account home, while workspace access remains
        # confined by the resolved file URL and the per-session namespace.
        env["HOME"] = str(_service_home())
        env.setdefault("npm_config_loglevel", "error")
        env.setdefault("NPM_CONFIG_LOGLEVEL", "error")
        # agent-browser daemons otherwise default to a one-hour idle lifetime.
        # A task can retain state across model rounds, but completed/aborted
        # benchmark tasks must not leave Chrome sessions resident for hours.
        env.setdefault("AGENT_BROWSER_IDLE_TIMEOUT_MS", "300000")
        if not binary and not (
            env.get("npm_config_cache") or env.get("NPM_CONFIG_CACHE")
        ):
            env["npm_config_cache"] = host_npm_cache
            env["NPM_CONFIG_CACHE"] = host_npm_cache
        # agent-browser does not search the normal Playwright cache when it is
        # launched through npx. Reuse the browser already installed for this
        # Odysseus host instead of making every browser action depend on a
        # second, separately managed Chrome download.
        if not env.get("AGENT_BROWSER_EXECUTABLE_PATH"):
            chromium = browser_tool.chromium(binary)
            candidates = [chromium] if chromium else _browser_executable_candidates()
            if candidates:
                env["AGENT_BROWSER_EXECUTABLE_PATH"] = str(candidates[0])

        opened_url = str(command_args.get("url") or "").strip().lower()
        verifies_local_html = (
            action == "open"
            and opened_url.startswith("file:")
            and urllib.parse.urlsplit(opened_url).path.endswith((".html", ".htm"))
        )
        # Browser sessions persist across actions, including their JavaScript
        # error buffers. The current agent-browser release reports success for
        # `errors --clear` without reliably clearing that buffer. Reset the
        # session before opening a local artifact so verification considers
        # only errors emitted by this page. Opening a URL replaces prior page
        # state anyway; cookies are irrelevant for confined file:// artifacts.
        override_env = (ctx or {}).get("browser_env_override")
        if isinstance(override_env, dict):
            env.update({str(k): str(v) for k, v in override_env.items()})
        session_id = str((ctx or {}).get("session_id") or "").strip()
        exact_session = bool(str((ctx or {}).get("browser_session_exact") or "").strip())
        # A shared live session must keep the exact daemon environment. Legacy
        # defaults (idle timeout, executable path, isolated caches) change the
        # daemon launch configuration and can restart Chrome onto about:blank.
        if exact_session and isinstance(override_env, dict):
            env = {str(k): str(v) for k, v in override_env.items()}
        browser.bind(env, cmd_prefix)
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + timeout_s + self._RECOVERY_BUDGET_S
        warm = False if exact_session else self._owned_daemon_exists(env, session_id)
        if verifies_local_html and warm:
            reset_started = time.monotonic()
            await self._reset_browser_session(cmd_prefix, env, timeout_s)
            clock.record("reset", reset_started, True)
            browser.discarded("reset")
        navigation_url = self._navigation_target(action, command_args)
        stale_note = (
            browser.stale_observation_note()
            if action in browser_lifecycle.OBSERVATION_ACTIONS and not navigation_url
            else ""
        )
        command_started = time.monotonic()

        # agent-browser starts a persistent daemon which can inherit the
        # client's stdout/stderr descriptors.  Pipes therefore never reach
        # EOF when the short-lived CLI client exits, and communicate() waits
        # until the browser idle timeout even though the command succeeded.
        # Temporary files preserve the CLI output while making completion
        # depend on the client process, not its detached daemon.
        stdout_file = tempfile.TemporaryFile()
        stderr_file = tempfile.TemporaryFile()
        attempt_timeout = max(1.0, min(float(timeout_s), deadline - loop.time()))
        proc = None
        try:
            proc = await _spawn_browser_cli(
                *command,
                stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
                stdout=stdout_file,
                stderr=stderr_file,
                env=env,
                start_new_session=True,
            )
            await asyncio.wait_for(
                proc.communicate(stdin_data.encode("utf-8") if stdin_data is not None else None),
                timeout=attempt_timeout,
            )
            stdout_file.seek(0)
            stderr_file.seek(0)
            stdout = stdout_file.read()
            stderr = stderr_file.read()
        except asyncio.TimeoutError:
            if proc is not None:
                with contextlib.suppress(Exception):
                    self._terminate_subprocess(proc)
            clock.record(action, command_started, False, cold_start=not warm, failure="timeout")
            self._discard_session(browser, env, session_id, clock, "timed_out")
            # A failed local-page verification can leave agent-browser's
            # persistent session between a page-error response and the next
            # repair attempt. The session was cleaned above, so reopen exactly
            # once within the call's deadline; never retry mutating browser
            # actions or arbitrary URLs.
            remaining = deadline - loop.time()
            if verifies_local_html and action == "open" and not retry and remaining >= 10:
                retry_args = dict(args)
                retry_args["timeout_ms"] = int(
                    min(max(60.0, float(timeout_s)), remaining - 5) * 1000
                )
                clock.extra["recovery_attempts"] = 1
                return await self._execute_unlocked(
                    json.dumps(retry_args), ctx,
                    browser=browser, clock=clock, retry=True, deadline=deadline,
                )
            return {
                "error": f"private_browser timed out after {int(attempt_timeout)}s",
                "exit_code": 1,
            }
        except Exception as e:
            if proc is not None:
                with contextlib.suppress(Exception):
                    self._terminate_subprocess(proc)
            clock.record(action, command_started, False, cold_start=not warm, failure=type(e).__name__)
            if proc is not None:
                # The client reached the daemon, so the session's state is
                # unknown. A client that never started left it untouched.
                self._discard_session(browser, env, session_id, clock, "failed")
            return {"error": f"private_browser failed: {type(e).__name__}: {e}", "exit_code": 1}
        finally:
            stdout_file.close()
            stderr_file.close()

        out = stdout.decode("utf-8", errors="replace").strip()
        err_text = stderr.decode("utf-8", errors="replace").strip()
        combined = out
        if err_text:
            combined = f"{combined}\n\n[stderr]\n{err_text}".strip()
        popup = _BLOCKING_POPUP_RE.search(err_text)
        if popup and await self._close_popup(cmd_prefix, env):
            clock.extra["popup_closed"] = True
            if "then retry" in popup["advice"] and not retry and deadline - loop.time() >= 5:
                # The popup was there already, so this action never reached the page.
                # Start from the call itself: a search in args is already an open without its URL.
                return await self._execute_unlocked(
                    content, ctx,
                    browser=browser, clock=clock, retry=True, deadline=deadline,
                )
            note = (
                f"The page opened a {popup['kind']} popup saying {popup['text']}. It was closed with Cancel: "
                "popups freeze the page and nobody can answer them. To type into a page, use snapshot, then fill."
            )
            combined = _BLOCKING_POPUP_RE.sub(lambda _: note, combined)
        command_ok = (proc.returncode or 0) == 0
        read_page = None
        if action == "read" and navigation_url:
            read_page = self._read_page_from_rows(out)
            command_ok = command_ok and read_page.get("ok", False)
        clock.record(action, command_started, command_ok, cold_start=not warm)
        if not command_ok and browser_lifecycle.LAUNCH_FAILURE_RE.search(combined):
            # The browser never became ready. The daemon outlives this failure
            # and a later close cannot reach a browser, so clean it here.
            self._discard_session(browser, env, session_id, clock, "launch_failed")
            return {
                "output": combined[:4000],
                "error": (
                    "private_browser could not launch the browser; no page was "
                    "opened or observed. The browser session was cleaned up."
                ),
                "exit_code": 1,
                "untrusted_content": True,
            }
        if navigation_url:
            outcome, final_url = "ok" if command_ok else "failed", ""
            if action == "batch":
                outcome, final_url = self._batch_navigation_outcome(out, command_ok)
            if outcome == "ok":
                browser.navigated(
                    final_url
                    or (read_page or {}).get("url")
                    or self._navigated_url(out)
                    or navigation_url
                )
            elif outcome == "failed":
                browser.navigation_failed(navigation_url)
            else:
                browser.navigation_unknown(navigation_url)
        if read_page is not None:
            if not command_ok:
                return {
                    "output": combined[:4000],
                    "error": read_page.get("error") or "private_browser read failed; no page text was observed",
                    "exit_code": 1,
                    "untrusted_content": True,
                }
            out = read_page["text"]
            combined = out if not err_text else f"{out}\n\n[stderr]\n{err_text}"
        elif command_ok and browser.state in {"idle", "closed", "reset"}:
            browser.state = "ready"
        if stale_note and command_ok:
            combined = f"[{stale_note}]\n\n{combined}".strip()
            clock.extra["stale_observation"] = True
        from src.turn_contract import active_turn_contract
        contract = active_turn_contract()
        model_choice = getattr(contract, 'routing_experiment', '') == 'recent_model_choice'
        if action == 'snapshot' and model_choice and (proc.returncode or 0) == 0:
            combined = self._dialog_first_snapshot(out)
            if err_text:
                combined = f"[stderr]\n{err_text}\n\n{combined}".strip()
        fill_error = ""
        empty_observation = (proc.returncode or 0) == 0 and self._empty_dom_observation(out)
        # The page comes back with the action: asking for it separately costs the model a whole round.
        observe_state_change = action in {"open", "fill", "press"}
        failed_interaction = action in {"click", "fill"} and (proc.returncode or 0) != 0
        if empty_observation or failed_interaction or ((action == "click" or observe_state_change) and (proc.returncode or 0) == 0):
            # A click can navigate, replace the DOM, or open a modal. Return
            # the settled post-click DOM in the same tool result so callers do
            # not race navigation with a separate immediate read and so the
            # next conversational turn receives current element refs. A failed
            # interaction also needs refs for a covering dialog
            # or changed DOM. A successful fill may run input handlers that
            # open a modal or replace the field: CLI success is not proof that
            # the intended value survived. Observe only; never retry an action.
            post_click_state, fill_error = await self._capture_post_click_state(
                cmd_prefix, env, timeout_s,
                verify_fill=(command[-2], command[-1])
                if action == "fill" and not failed_interaction else None,
            )
            if post_click_state:
                label = f'page state after failed {action}' if failed_interaction else f'post-{action} page state'
                combined = f"{combined}\n\n[{label}]\n{post_click_state}".strip()
            if fill_error:
                # The CLI's optimistic "Done" contradicts verified failure.
                # Report the outcome, retaining current DOM but not that claim.
                combined = fill_error
                if post_click_state:
                    combined += f"\n\n[post-fill page state]\n{post_click_state}"
        # Parallel benchmark runtimes can race a detached agent-browser
        # daemon during Chromium bootstrap.  Recover once for a confined
        # local HTML verification, after cleaning only this runtime's browser
        # state.  Do not retry arbitrary URLs or mutating browser actions.
        if (
            verifies_local_html
            and action == "open"
            and (proc.returncode or 0) != 0
            and self._retryable_local_open_failure(combined)
            and not retry
            and deadline - loop.time() >= 10
        ):
            self._discard_session(browser, env, session_id, clock, "bootstrap_failed")
            clock.extra["recovery_attempts"] = 1
            return await self._execute_unlocked(
                json.dumps(args), ctx,
                browser=browser, clock=clock, retry=True, deadline=deadline,
            )
        page_errors = ""
        if (
            verifies_local_html
            and (proc.returncode or 0) == 0
        ):
            page_errors = await self._capture_page_errors(
                cmd_prefix,
                env,
                timeout_s,
            )
            if page_errors:
                combined = f"{combined}\n\n[page errors]\n{page_errors}".strip()
        if len(combined) > MAX_OUTPUT_CHARS:
            from src.browser_observation import compact_browser_observation
            combined = compact_browser_observation(combined, budget=MAX_OUTPUT_CHARS)
        shopping_hint = self._shopping_landing_hint(combined)
        if shopping_hint:
            combined = f"{combined}\n\n[{shopping_hint}]"
        result = {
            "output": combined,
            "exit_code": 1 if page_errors or fill_error else (proc.returncode or 0),
            "untrusted_content": True,
        }
        if page_errors:
            result["error"] = (
                "The local HTML page opened, but JavaScript page errors were "
                "detected. Fix the artifact and reopen it to verify."
            )
        elif fill_error:
            result["error"] = fill_error
            result["browser_command_exit_code"] = proc.returncode or 0
        if (
            action == "screenshot"
            and screenshot_path
            and (proc.returncode or 0) == 0
            and screenshot_path.exists()
            and screenshot_path.stat().st_size > 0
        ):
            image = self._image_payload_from_path(screenshot_path)
            if image:
                result["images"] = [image]
        elif action in self._AUTO_SCREENSHOT_ACTIONS and (proc.returncode or 0) == 0:
            image = await self._capture_screenshot(cmd_prefix, env, timeout_s)
            if image:
                result["images"] = [image]
        if batch_screenshot_paths and (proc.returncode or 0) == 0:
            images = [self._image_payload_from_path(path) for path in batch_screenshot_paths]
            images = [image for image in images if image]
            if images:
                result["images"] = images
        return result

    async def _capture_post_click_state(
        self,
        cmd_prefix: list[str],
        env: dict[str, str],
        timeout_s: int,
        *,
        verify_fill: tuple[str, str] | None = None,
    ) -> tuple[str, str]:
        """Return a bounded settled observation without repeating an action."""
        commands = [["wait", "1000"], ["snapshot"]]
        unverified = "Browser fill could not be verified; the input outcome is unknown." if verify_fill else ""
        if verify_fill:
            # Read using the old handle BEFORE snapshot replaces the ref map.
            # Never repeat the fill or disclose input values in diagnostics.
            commands.insert(1, ["get", "value", verify_fill[0]])
        from src.turn_contract import active_turn_contract
        model_choice = getattr(active_turn_contract(), 'routing_experiment', '') == 'recent_model_choice'
        # A navigation can acknowledge the click before the destination renders.
        # Retry only an explicitly empty observation, once, within ONE deadline.
        # Never repeat the action or read old fill refs after a snapshot refresh.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(timeout_s, 20)
        text, observation_note = "", ""
        first_rows, rows = [], []
        for attempt in range(2):
            proc = None
            try:
                async with asyncio.timeout(max(0, deadline - loop.time())):
                    proc = await _spawn_browser_cli(
                        *cmd_prefix, "batch", "--json",
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        env=env, start_new_session=True,
                    )
                    stdout, stderr = await proc.communicate(json.dumps(commands).encode())
                if (proc.returncode or 0) != 0:
                    raise RuntimeError('observation failed')
            except Exception:
                if proc is not None:
                    with contextlib.suppress(Exception):
                        self._terminate_subprocess(proc)
                if not attempt:
                    return "", unverified
                observation_note = "A fresh page snapshot could not be obtained; the last observation was empty."
                break
            observed = stdout.decode("utf-8", errors="replace").strip()
            if not observed:
                observed = stderr.decode("utf-8", errors="replace").strip()
            try:
                observed_rows = json.loads(observed)
                if not isinstance(observed_rows, list):
                    observed_rows = []
            except (ValueError, TypeError):
                observed_rows = []
            snapshots = [row['result']['snapshot'] for row in observed_rows
                if isinstance(row, dict) and row.get('success') is True
                and isinstance(row.get('result'), dict)
                and isinstance(row['result'].get('snapshot'), str)]
            if attempt and not snapshots:
                observation_note = "A fresh page snapshot could not be obtained; the last observation was empty."
                break
            text, rows = observed, observed_rows
            if not attempt:
                first_rows = rows
            if not snapshots or not self._empty_dom_observation(observed):
                break
            commands = [["wait", "1000"], ["snapshot"]]
        if not observation_note and self._empty_dom_observation(text):
            observation_note = (
                "Browser observation incomplete: the page still has no readable content after waiting. "
                "Navigation success is not evidence that results loaded. Do not infer page results."
            )
        fill_error = ""
        if verify_fill:
            fill_error = unverified
            for row in first_rows:
                if not isinstance(row, dict) or row.get("command") != ["get", "value", verify_fill[0]]:
                    continue
                value = row.get("result")
                if row.get("success") is True and isinstance(value, dict) and isinstance(value.get("value"), str):
                    fill_error = "" if value["value"] == verify_fill[1] else (
                        "Browser input did not retain the requested text; fill is incomplete."
                    )
                break
            # Keep only snapshot rows. A missing/malformed snapshot must never
            # fall back to dumping the raw value-verification response.
            text = json.dumps([row for row in rows if isinstance(row, dict)
                and isinstance(row.get("result"), dict)
                and isinstance(row["result"].get("snapshot"), str)])
        if model_choice:
            text = self._snapshot_observation(text)
        if observation_note:
            text += '\n' + observation_note
        if len(text) > MAX_OUTPUT_CHARS:
            from src.browser_observation import compact_browser_observation
            text = compact_browser_observation(text, budget=MAX_OUTPUT_CHARS)
        return text, fill_error

    @staticmethod
    def _empty_dom_observation(text: str) -> bool:
        """Recognize empty accessibility scaffolding, not an actual no-results message."""
        try:
            payload = json.loads(text)
        except (ValueError, TypeError):
            payload = None
        if isinstance(payload, list):
            snapshots = [row['result']['snapshot'] for row in payload
                if isinstance(row, dict) and row.get('success') is True
                and isinstance(row.get('result'), dict)
                and isinstance(row['result'].get('snapshot'), str)]
        else:
            snapshots = [text] if isinstance(text, str) and text.strip() else []
        scaffolding = {'- generic', '- main', '- none', '- presentation', '(empty page)'}
        return bool(snapshots) and all(
            all(line.strip() in scaffolding for line in snapshot.splitlines() if line.strip())
            for snapshot in snapshots
        )

    @staticmethod
    def _dialog_first_snapshot(snapshot: str) -> str:
        """Keep modal controls ahead of long page content without inventing refs."""
        lines = snapshot.splitlines(keepends=True)
        dialogs = []
        remainder = []
        index = 0
        while index < len(lines):
            match = re.match(r'^(\s*)- (?:dialog|alertdialog)(?:\s|$)', lines[index])
            if not match:
                remainder.append(lines[index])
                index += 1
                continue
            indent = len(match[1])
            end = index + 1
            while end < len(lines):
                line = lines[end]
                if line.strip() and len(line) - len(line.lstrip()) <= indent:
                    break
                end += 1
            # A nested dialog stays with its parent; no duplicated handles.
            dialogs.append(''.join(line[indent:] if line.strip() else line
                                   for line in lines[index:end]))
            index = end
        if not dialogs or not ''.join(remainder).strip():
            return snapshot
        return '\n'.join(dialogs) + '\n[Remaining page snapshot]\n' + ''.join(remainder)

    @staticmethod
    def _snapshot_observation(text: str) -> str:
        """Put the actual DOM before redundant CLI lifecycle/ref metadata."""
        try:
            rows = json.loads(text)
        except (ValueError, TypeError):
            return text
        if not isinstance(rows, list):
            return text
        snapshots = []
        errors = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get('error'):
                errors.append(str(row['error']))
            result = row.get('result')
            if isinstance(result, dict) and isinstance(result.get('snapshot'), str):
                snapshot = PrivateBrowserTool._dialog_first_snapshot(result['snapshot'])
                snapshots.append((str(result.get('origin') or '') + '\n' + snapshot).strip())
        return '\n\n'.join(snapshots + errors) if snapshots else text


    async def _close_popup(self, cmd_prefix: list[str], env: dict[str, str]) -> bool:
        proc = None
        try:
            proc = await _spawn_browser_cli(
                *cmd_prefix, "dialog", "dismiss",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env=env, start_new_session=True,
            )
            await asyncio.wait_for(proc.wait(), timeout=10)
        except (OSError, asyncio.TimeoutError):
            if proc is not None:
                with contextlib.suppress(Exception):
                    self._terminate_subprocess(proc)
            return False
        return proc.returncode == 0

    async def _reset_browser_session(
        self,
        cmd_prefix: list[str],
        env: dict[str, str],
        timeout_s: int,
    ) -> None:
        """Best-effort reset of state retained by a persistent browser session."""
        proc = None
        try:
            proc = await _spawn_browser_cli(
                *cmd_prefix,
                "close",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
            await asyncio.wait_for(
                proc.communicate(),
                timeout=min(timeout_s, 20),
            )
        except Exception:
            if proc is not None:
                with contextlib.suppress(Exception):
                    self._terminate_subprocess(proc)

    async def _capture_page_errors(
        self,
        cmd_prefix: list[str],
        env: dict[str, str],
        timeout_s: int,
    ) -> str:
        """Return bounded JavaScript errors from the current browser page."""
        proc = None
        try:
            proc = await _spawn_browser_cli(
                *cmd_prefix,
                "errors",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
            stdout, _stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=min(timeout_s, 20),
            )
        except Exception:
            if proc is not None:
                with contextlib.suppress(Exception):
                    self._terminate_subprocess(proc)
            return ""
        if (proc.returncode or 0) != 0:
            return ""
        text = stdout.decode("utf-8", errors="replace").strip()
        if not text or re.fullmatch(
            r"(?:no (?:page )?errors?(?: found)?|0 errors?|\[\])\.?",
            text,
            re.IGNORECASE,
        ):
            return ""
        return text[:4000]

    async def _capture_screenshot(
        self,
        cmd_prefix: list[str],
        env: dict[str, str],
        timeout_s: int,
    ) -> dict[str, str] | None:
        screenshot_path = self._new_screenshot_path()
        command, stdin_data, err = self._command_for_action(
            cmd_prefix,
            "screenshot",
            {"path": str(screenshot_path)},
        )
        if err or stdin_data is not None:
            return None
        proc = None
        try:
            proc = await _spawn_browser_cli(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
            await asyncio.wait_for(proc.communicate(), timeout=min(timeout_s, 20))
        except Exception:
            if proc is not None:
                with contextlib.suppress(Exception):
                    proc.kill()
            return None
        if (proc.returncode or 0) != 0:
            return None
        return self._image_payload_from_path(screenshot_path)

    def _new_screenshot_path(self) -> Path:
        configured = os.getenv("ODYSSEUS_BROWSER_SCREENSHOT_DIR")
        candidates = [
            Path(configured) if configured else Path("/app/data/tmp/private-browser"),
            Path(tempfile.gettempdir()) / "odysseus-private-browser",
        ]
        screenshot_dir = candidates[-1]
        for candidate in candidates:
            try:
                candidate.mkdir(parents=True, exist_ok=True)
                screenshot_dir = candidate
                break
            except OSError:
                continue
        with tempfile.NamedTemporaryFile(
            prefix="browser-",
            suffix=".png",
            dir=screenshot_dir,
            delete=False,
        ) as tmp:
            return Path(tmp.name)

    def _normalize_batch_screenshots(self, commands: Any) -> tuple[Any, list[Path]]:
        if not isinstance(commands, list):
            return commands, []
        paths: list[Path] = []
        normalized: list[Any] = []
        for command in commands:
            if isinstance(command, list) and command:
                action = str(command[0]).strip().lower()
                if action == "wait":
                    # Compact/OpenAI schemas sometimes preserve an omitted
                    # selector as null and put the timeout in the next slot:
                    # ["wait", null, 2500]. agent-browser accepts only arrays
                    # of strings, so recover the intended timeout instead of
                    # rejecting the whole browser batch.
                    wait_args = [value for value in command[1:] if value is not None]
                    normalized.append(["wait", *[str(value) for value in wait_args]])
                    continue
                if action in {"open", "read"} and len(command) >= 2:
                    candidate_url = str(command[1] or "").strip()
                    if (
                        candidate_url.lower().startswith("file://")
                        or candidate_url == "/workspace"
                        or candidate_url.startswith("/workspace/")
                    ):
                        normalized.append([
                            "open",
                            self._resolve_local_file_url(candidate_url),
                            *command[2:],
                        ])
                        continue
                    if action == "read" and not re.match(
                        r"^(?:https?|file)://", candidate_url, re.IGNORECASE
                    ):
                        # The top-level read action treats target/selector as
                        # DOM text extraction. Keep batch semantics identical;
                        # agent-browser's bare `read h1` instead interprets h1
                        # as a URL/path and fails before the model can answer.
                        normalized.append(["get", "text", candidate_url])
                        continue
                if action == "evaluate":
                    normalized.append(["eval", *command[1:]])
                    continue
                if action == "find" and len(command) == 2:
                    normalized.append(["find", "text", str(command[1]), "text"])
                    continue
            if isinstance(command, dict):
                action = str(command.get("action") or "").strip().lower()
                candidate_url = str(command.get("url") or "").strip()
                if action in {"open", "read"} and (
                    candidate_url.lower().startswith("file://")
                    or candidate_url == "/workspace"
                    or candidate_url.startswith("/workspace/")
                ):
                    updated = dict(command)
                    updated["action"] = "open"
                    updated["url"] = self._resolve_local_file_url(candidate_url)
                    command = updated
            if isinstance(command, list) and command and str(command[0]).strip().lower() == "screenshot":
                path = self._new_screenshot_path()
                paths.append(path)
                normalized.append(["screenshot", str(path)])
                continue
            elif isinstance(command, dict) and str(command.get("action") or "").strip().lower() == "screenshot":
                path = self._new_screenshot_path()
                paths.append(path)
                normalized.append(["screenshot", str(path)])
                continue
            if isinstance(command, dict):
                action = str(command.get("action") or "").strip().lower()
                converted, stdin_data, error = self._command_for_action([], action, command)
                if not error and stdin_data is None and converted:
                    normalized.append(converted)
                    continue
            normalized.append(command)
        # Opening a page invalidates every prior element ref. A small router
        # sometimes guesses human labels ("search input") and places fill or
        # click immediately after open in the same batch. That cannot use the
        # new DOM and predictably fails. End that batch at a snapshot so the
        # next model round receives real refs; preserve explicit refs/CSS for
        # callers that intentionally supplied a stable selector.
        open_index = next((
            index for index, command in enumerate(normalized)
            if (
                isinstance(command, list) and command
                and str(command[0]).strip().lower() == "open"
            ) or (
                isinstance(command, dict)
                and str(command.get("action") or "").strip().lower() == "open"
            )
        ), None)
        if open_index is not None:
            for index in range(open_index + 1, len(normalized)):
                command = normalized[index]
                if isinstance(command, list) and command:
                    action = str(command[0]).strip().lower()
                    target = str(command[1] if len(command) > 1 else "").strip()
                elif isinstance(command, dict):
                    action = str(command.get("action") or "").strip().lower()
                    target = str(command.get("selector") or command.get("target") or "").strip()
                else:
                    continue
                if action == "snapshot":
                    break
                if action not in {"click", "fill", "wait"}:
                    continue
                explicit_selector = bool(
                    target.startswith(("@", "#", ".", "[", "//", "xpath=", "css="))
                    or any(char in target for char in (">", ":", "[", "]"))
                )
                if target and not explicit_selector:
                    normalized = [*normalized[:index], ["snapshot"]]
                    break
        return normalized, paths

    def _image_payload_from_path(self, path: Path) -> dict[str, str] | None:
        try:
            if not path.exists() or path.stat().st_size <= 0:
                return None
            return {
                "data": base64.b64encode(path.read_bytes()).decode("ascii"),
                "mimeType": "image/png",
            }
        except Exception:
            return None

    def _parse_args(self, content: str) -> tuple[dict, str | None]:
        raw = (content or "").strip()
        if not raw:
            return {}, "private_browser: provide a JSON object with an action"
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {"action": "read", "url": raw}, None
        if not isinstance(parsed, dict):
            return {}, "private_browser: arguments must be a JSON object"
        return parsed, None

    def _timeout_seconds(self, args: dict, *, action: str = "") -> int:
        value = args.get("timeout_ms")
        if isinstance(value, int) and value > 0:
            if action == "wait" and not any(
                str(args.get(key) or "").strip()
                for key in ("selector", "target", "key")
            ):
                # For a bare wait, timeout_ms is the requested sleep duration,
                # not the subprocess deadline. Leave startup/IPC headroom so
                # `wait 2000` cannot race an asyncio timeout at exactly 2s.
                return min(125, max(45, (value + 999) // 1000 + 5))
            return max(1, min(120, value // 1000 or 1))
        return 45

    def _command_for_action(
        self,
        prefix: list[str],
        action: str,
        args: dict,
    ) -> tuple[list[str], str | None, str | None]:
        if action in {"read", "wait", "click", "fill"} and "ref" in args:
            # Snapshots label elements as ref=eN. Accept that explicit handle
            # as a transport alias, not as permission to infer a CSS selector.
            ref = str(args.get("ref") or "").strip()
            if not re.fullmatch(r"@?e[0-9]+", ref):
                return [], None, "private_browser: ref must be an element handle such as e2 or @e2"
            target = "@" + ref.lstrip("@")
            supplied = [str(args[key]).strip() for key in ("selector", "target") if args.get(key)]
            if any(value not in {target, target[1:]} for value in supplied):
                return [], None, "private_browser: ref conflicts with selector/target; specify one element"
            args = {**args, "selector": target}
        if action == "open":
            url = str(args.get("url") or "").strip()
            if not url:
                # Without an address this means the page that is open now.
                return [*prefix, "snapshot"], None, None
            return [*prefix, "open", url], None, None
        if action == "read":
            target = str(args.get("selector") or args.get("target") or "").strip()
            if target:
                return [*prefix, "get", "text", target], None, None
            url = str(args.get("url") or "").strip()
            # agent-browser has no `read` command. Navigate and extract in one
            # client call so the text is observed after this navigation.
            if url:
                return [*prefix, "batch", "--json"], json.dumps(
                    [["open", url], ["get", "text", "body"]]
                ), None
            return [*prefix, "get", "text", "body"], None, None
        if action == "snapshot":
            return [*prefix, "snapshot"], None, None
        if action == "find":
            value = str(args.get("find") or args.get("text") or args.get("value") or "").strip()
            if not value:
                return [], None, "private_browser find: find/text is required"
            return [*prefix, "find", "text", value, "text"], None, None
        if action == "evaluate":
            script = str(args.get("script") or args.get("text") or args.get("value") or "").strip()
            if not script:
                return [], None, "private_browser evaluate: script is required"
            return [*prefix, "eval", script], None, None
        if action == "close":
            return [*prefix, "close"], None, None
        if action == "scroll":
            direction = str(
                args.get("direction") or args.get("target") or "down"
            ).strip().lower()
            if direction in {"bottom", "end"}:
                return [*prefix, "press", "End"], None, None
            if direction in {"top", "home"}:
                return [*prefix, "press", "Home"], None, None
            if direction not in {"up", "down", "left", "right"}:
                return [], None, (
                    "private_browser scroll: direction must be up, down, left, "
                    "right, top, or bottom"
                )
            raw_amount = args.get("amount", 300)
            try:
                amount = max(1, min(100_000, int(raw_amount)))
            except (TypeError, ValueError):
                return [], None, "private_browser scroll: amount must be an integer"
            # Compact routers often express scrolling as 1-10 wheel steps even
            # though this wrapper accepts pixels. Five pixels is effectively a
            # no-op and caused repeated snapshot loops. Interpret these tiny
            # values as conventional 300px wheel steps.
            if amount <= 10:
                amount *= 300
            return [*prefix, "scroll", direction, str(amount)], None, None
        if action == "wait":
            target = str(args.get("selector") or args.get("target") or "").strip()
            if target:
                return [*prefix, "wait", target], None, None
            duration_ms = args.get("timeout_ms")
            if isinstance(duration_ms, int) and duration_ms > 0:
                return [*prefix, "wait", str(min(120_000, duration_ms))], None, None
            return [], None, "private_browser wait: selector/target or timeout_ms is required"
        if action in {"click", "press"}:
            target = str((action == "press" and args.get("key")) or args.get("selector") or args.get("target")
                         or args.get("key") or "").strip()
            label = str(args.get("text") or args.get("value") or "").strip()
            if action == "click" and not target and label:
                return [*prefix, "find", "text", label, "click"], None, None
            if not target:
                return [], None, f"private_browser {action}: selector/target/key is required"
            if action == "click":
                role_name = str(args.get("text") or args.get("value") or "").strip()
                role = target.casefold()
                if role_name and role in {
                    "link", "button", "menuitem", "tab", "checkbox", "radio",
                }:
                    return [
                        *prefix, "find", "role", role, "click", "--name", role_name,
                    ], None, None
                quoted_role = re.fullmatch(
                    r"(?P<role>link|button|menuitem|tab|checkbox|radio)\s+"
                    r"(?P<quote>['\"])(?P<name>.*?)(?P=quote)",
                    target,
                    re.IGNORECASE,
                )
                if quoted_role:
                    return [
                        *prefix, "find", "role", quoted_role.group("role").lower(),
                        "click", "--name", quoted_role.group("name").strip(),
                    ], None, None
                visible_text = re.fullmatch(
                    r"(?P<tag>[a-z][a-z0-9_-]*)?:has-text\(\s*"
                    r"(?P<quote>['\"])(?P<text>.*?)(?P=quote)\s*\)",
                    target,
                    re.IGNORECASE,
                )
                if visible_text:
                    text = visible_text.group("text").strip()
                    role = {
                        "a": "link",
                        "button": "button",
                    }.get((visible_text.group("tag") or "").lower())
                    if role:
                        return [
                            *prefix, "find", "role", role, "click", "--name", text,
                        ], None, None
                    return [*prefix, "find", "text", text, "click"], None, None
                # "Sign in" is what the page shows, not a CSS selector.
                if re.fullmatch(r"[^@#.\[\]/>:=*~+]+", target) and (" " in target or target[0].isupper()):
                    return [*prefix, "find", "text", target, "click"], None, None
            return [*prefix, action, target], None, None
        if action == "fill":
            selector = str(args.get("selector") or args.get("target") or "").strip()
            text = str(args.get("text") or args.get("value") or "")
            if not selector:
                return [], None, "private_browser fill: selector is required"
            return [*prefix, "fill", selector, text], None, None
        if action == "screenshot":
            path = str(args.get("path") or "").strip()
            command = [*prefix, "screenshot"]
            if path:
                command.append(path)
            return command, None, None
        commands = args.get("commands")
        if not isinstance(commands, list):
            return [], None, "private_browser batch: commands must be a list"
        if not commands:
            # Some compact routers emit an empty batch as "continue inspecting
            # the current page". Treat it as a harmless snapshot so the agent
            # gets state back instead of burning failed rounds and being forced
            # to stop before it can scroll/click/read.
            return [*prefix, "snapshot"], None, None
        return [*prefix, "batch", "--json"], json.dumps(commands), None

    def _with_session_args(self, prefix: list[str], ctx: dict) -> list[str]:
        exact = str((ctx or {}).get("browser_session_exact") or "").strip()
        if exact:
            args = [*prefix, "--session", exact]
            profile = str((ctx or {}).get("browser_profile") or "").strip()
            if profile:
                args += ["--profile", profile]
            return args
        session_id = str((ctx or {}).get("session_id") or "").strip()
        if not session_id:
            return prefix
        runtime_env = (ctx or {}).get("subproc_env") if isinstance(ctx, dict) else None
        namespace = str(
            (runtime_env or {}).get("ODYSSEUS_BROWSER_NAMESPACE")
            or os.getenv("ODYSSEUS_BROWSER_NAMESPACE", "odysseus-ui")
        ).strip() or "odysseus-ui"
        # Upstream agent-browser exposes --session, not --namespace. Fold the
        # runtime namespace into the session key so independent Odysseus
        # runtimes remain isolated without relying on a fork-only CLI flag.
        scoped_session = _scoped_browser_session(namespace, session_id)
        _ACTIVE_BROWSER_SESSIONS.add(scoped_session)
        return [*prefix, "--session", scoped_session]
