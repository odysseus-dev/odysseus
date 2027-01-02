"""Server-side live browser backed by agent-browser's streaming mode.

The browser runs on the Odysseus host with a persistent Chrome profile so a
user can log in once through the web panel and keep the session for later
agent use. No inbound ports are exposed: the streaming socket stays on
loopback and this module's routes relay it to authenticated web clients.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus

if TYPE_CHECKING:
    import aiohttp


def _require_aiohttp():
    try:
        import aiohttp as _aiohttp
        return _aiohttp
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Live browser streaming requires the 'aiohttp' package. Reinstall requirements.txt to enable it."
        ) from exc

from core.platform_compat import sanitized_subprocess_env
from src import browser_lifecycle, browser_tool, local_server
from src.adult_sites import (
    ADULT_BLOCK_MESSAGE,
    CUSTOM_BLOCK_MESSAGE,
    host_from_url,
    is_blocked_url,
    route_patterns,
)
from src.adblock import route_patterns as ad_route_patterns
from src.constants import DATA_DIR
from src.host_docker_access import running_in_container
from src.live_browser_proxy import CLOSED_PROXY, LiveBrowserProxy, origin_of
from src.remote_blocklist import fetch_blocklist, normalize_blocklist_url
from src.settings import get_setting
from src.url_safety import check_outbound_url

# Two installs of one user share the folder agent-browser keeps its sessions in.
SESSION_NAME = f"odysseus-live-{hashlib.sha256(str(Path(DATA_DIR).resolve()).encode()).hexdigest()[:8]}"
_PROFILE_LOCKED_RE = re.compile(r"ProcessSingleton|profile (?:directory|appears to be in use)", re.I)
_PROFILE_IN_USE = "The browser did not close properly last time and still holds its profile. Close it or restart Odysseus, then press Enter in the address bar to try again."
_POPUP_OPEN_RE = re.compile(r"A JavaScript \w+ dialog is blocking the page: |dialog dismiss` to resolve it|dialog dismiss`, then retry `")
# Anchored at the end: the page chooses the text before it.
_POPUP_RETRY_RE = re.compile(r", then retry `[\w-]+`\.\s*\Z")
PROFILE_DIR = Path(DATA_DIR) / "live_browser" / "profile"
_TIMEOUT = 90
_OPEN_TIMEOUT = 45
# A chat counts as browsing for this many seconds after its last browser step.
_CHAT_BROWSING_FOR = 120
_STREAM_TIMEOUT = 12
AUDIO_SINK = "odybrowser"
AUDIO_MONITOR = f"{AUDIO_SINK}.monitor"
_AUDIO_CHROME_ARG = "--autoplay-policy=no-user-gesture-required"
_STEALTH_SCRIPT = Path(__file__).resolve().with_name("live_browser_stealth.js")
_STEALTH_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36"
)
_AUTOMATION_FLAG = "--disable-blink-features=AutomationControlled"
# WebRTC would otherwise send UDP past the proxy.
_WEBRTC_FLAG = "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"
logger = logging.getLogger(__name__)

_AUDIO_ENV_KEYS = ("PULSE_SERVER", "PULSE_RUNTIME_PATH", "PULSE_CLIENTCONFIG")
_BROWSER_ENV_KEYS = (
    "AGENT_BROWSER_EXECUTABLE_PATH", "AGENT_BROWSER_SOCKET_DIR",
    "AGENT_BROWSER_ARGS", "AGENT_BROWSER_INIT_SCRIPTS", "AGENT_BROWSER_USER_AGENT",
    "AGENT_BROWSER_STREAM_QUALITY", "AGENT_BROWSER_STREAM_MAX_WIDTH",
    "AGENT_BROWSER_STREAM_MAX_HEIGHT", "AGENT_BROWSER_IDLE_TIMEOUT_MS",
)


def audio_subprocess_env() -> dict[str, str]:
    return sanitized_subprocess_env(extra_allow=_AUDIO_ENV_KEYS)


def _ensure_audio_sink() -> None:
    """Best-effort null sink so browser audio can be captured separately."""
    pactl = shutil.which("pactl")
    if not pactl:
        return
    try:
        listed = subprocess.run(
            [pactl, "list", "short", "sinks"],
            capture_output=True, text=True, timeout=5, env=audio_subprocess_env(),
        )
        names = {line.split("\t")[1] for line in (listed.stdout or "").splitlines() if "\t" in line}
        if AUDIO_SINK in names:
            return
        subprocess.run(
            [pactl, "load-module", "module-null-sink", f"sink_name={AUDIO_SINK}",
             f"sink_properties=device.description={AUDIO_SINK}"],
            capture_output=True, timeout=8, env=audio_subprocess_env(),
        )
    except Exception as exc:
        logger.debug(f"Live browser audio sink unavailable: {exc}")


def _audio_env(env: dict[str, str]) -> None:
    env["PULSE_SINK"] = AUDIO_SINK
    extra = str(env.get("AGENT_BROWSER_ARGS") or "").strip()
    if _AUDIO_CHROME_ARG not in extra:
        env["AGENT_BROWSER_ARGS"] = (extra + "," if extra else "") + _AUDIO_CHROME_ARG


def _stealth_env(env: dict[str, str]) -> None:
    """Reduce the obvious headless/automation fingerprint of agent-browser.

    This does not defeat sophisticated bot checks, but stops sites from
    rejecting the browser solely because its UA says HeadlessChrome and
    ``navigator.webdriver`` is true.
    """
    script = str(_STEALTH_SCRIPT)
    scripts = [
        item.strip()
        for item in str(env.get("AGENT_BROWSER_INIT_SCRIPTS") or "").split(",")
        if item.strip()
    ]
    if script not in scripts:
        scripts.insert(0, script)
    env["AGENT_BROWSER_INIT_SCRIPTS"] = ",".join(scripts)
    env.setdefault("AGENT_BROWSER_USER_AGENT", _STEALTH_UA)
    extra = str(env.get("AGENT_BROWSER_ARGS") or "").strip()
    if _AUTOMATION_FLAG not in extra:
        env["AGENT_BROWSER_ARGS"] = (extra + "," if extra else "") + _AUTOMATION_FLAG


def _chromium_env(env: dict[str, str]) -> None:
    program = browser_tool.chromium(browser_tool.find())
    if program:
        env["AGENT_BROWSER_EXECUTABLE_PATH"] = program
        env.setdefault("AGENT_BROWSER_USER_AGENT", re.sub(r"Chrome/\d+", f"Chrome/{browser_tool.CHROMIUM_VERSION.split('.')[0]}", _STEALTH_UA))


def _proxy_env(env: dict[str, str], proxy_url: str) -> None:
    """Send every request of the browser through the address check."""
    env["AGENT_BROWSER_PROXY"] = proxy_url
    # Chrome skips a proxy for localhost unless told not to.
    env["AGENT_BROWSER_PROXY_BYPASS"] = "<-loopback>"
    extra = str(env.get("AGENT_BROWSER_ARGS") or "").strip()
    kept = [arg for arg in extra.split(",") if arg and not arg.strip().startswith(("--proxy-", "--no-proxy-server"))]
    env["AGENT_BROWSER_ARGS"] = ",".join([*kept, _WEBRTC_FLAG])


class LiveBrowserError(RuntimeError):
    pass


def _binary() -> str:
    found = browser_tool.find()
    if found:
        return found
    raise LiveBrowserError("agent-browser is not installed")


def _search_instance() -> str:
    base = str(os.getenv("SEARXNG_INSTANCE") or "http://127.0.0.1:8080").strip()
    if not base.lower().startswith(("http://", "https://")):
        base = "http://127.0.0.1:8080"
    return base.rstrip("/")


def _search_origin() -> tuple[str, int] | None:
    """The one private address the browser may open: the configured search server."""
    return origin_of(_search_instance())


def check_address(value: str | None) -> None:
    """Refuse a typed address on a private network with a readable reason.

    The proxy enforces the same rule for redirects and page resources.
    """
    url = _clean_url(value)
    if url == "about:blank" or origin_of(url) == _search_origin():
        return
    ok, reason = check_outbound_url(url, block_private=True)
    if not ok:
        raise LiveBrowserError(f"The browser panel cannot open this address: {reason}")


def _search_base() -> str:
    """Configured search instance root, used for the start page and queries."""
    base = _search_instance()
    # Only the Docker install brings its own search server.
    return base if local_server.answers(base) else "https://duckduckgo.com"


def _default_url() -> str:
    """Start page for a new private-browser session (operator configurable)."""
    return _clean_url(_search_base())


def _is_search_text(value: str) -> bool:
    """True when a URL-bar entry is a query rather than a host/path."""
    if re.search(r"\s", value):
        return True
    host = value.split("/", 1)[0].lower()
    if host.startswith(("localhost", "127.", "[::1]")):
        return False
    return "." not in host and ":" not in host


def _search_url(query: str) -> str:
    base = _search_base()
    return base + ("/?q=" if base == "https://duckduckgo.com" else "/search?q=") + quote_plus(query)


def _clean_url(value: str | None) -> str:
    url = str(value or "").strip()
    if not url:
        return "about:blank"
    if len(url) > 4096:
        raise LiveBrowserError("URL is too long")
    if url.lower() == "about:blank":
        return "about:blank"
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url) and not url.startswith("//") and _is_search_text(url):
        return _search_url(url)
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        if url.startswith("//"):
            url = "https:" + url
        else:
            host = url.split("/", 1)[0].lower()
            scheme = "http" if host.startswith(("localhost", "127.", "[::1]")) else "https"
            url = f"{scheme}://{url}"
    if not url.lower().startswith(("http://", "https://")):
        raise LiveBrowserError("Only http and https URLs are supported")
    return url


def normalize_home_url(value: str | None) -> str:
    """Validate a saved Private Browser home page.

    An empty value resets the browser to its default start page. Search-like
    text is rejected so the field cannot silently become a search query.
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) > 4096:
        raise LiveBrowserError("Home page URL is too long")
    if re.match(r"^(?:about|data|javascript|file|vbscript):", raw, re.IGNORECASE):
        raise LiveBrowserError("Enter an http or https URL")
    if _is_search_text(raw):
        raise LiveBrowserError("Enter a full URL, not a search query")
    cleaned = _clean_url(raw)
    if cleaned == "about:blank":
        raise LiveBrowserError("Enter a full URL")
    return cleaned


def _reset_profile_dir() -> None:
    """Delete and recreate the browser profile (cookies, cache, history)."""
    last_error: OSError | None = None
    for attempt in range(3):
        if attempt:
            time.sleep(0.2 * attempt)
        try:
            if PROFILE_DIR.exists():
                shutil.rmtree(PROFILE_DIR)
            PROFILE_DIR.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(PROFILE_DIR, 0o700)
            except OSError:
                pass
            return
        except OSError as exc:
            last_error = exc
    raise LiveBrowserError(f"Could not clear the browser profile: {last_error}")


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True


def _release_stale_profile_lock() -> None:
    """Drop a profile lock left under an earlier name of this computer.

    Chromium records "<hostname>-<pid>" and refuses a profile locked under
    another hostname. Every container update changes the hostname while the
    profile stays, so the browser would never start again.
    """
    try:
        host, _, pid = os.readlink(PROFILE_DIR / "SingletonLock").rpartition("-")
    except OSError:
        return
    if not host or not pid.isdigit() or host == socket.gethostname():
        return
    if not running_in_container() and _process_alive(int(pid)):
        return
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        with contextlib.suppress(OSError):
            (PROFILE_DIR / name).unlink()


def _stop_forgotten_browser() -> bool:
    """Stop a browser that still holds our profile although nothing controls it any more."""
    try:
        host, _, pid = os.readlink(PROFILE_DIR / "SingletonLock").rpartition("-")
    except OSError:
        return False
    if host != socket.gethostname() or not pid.isdigit() or int(pid) <= 1:
        return False
    found = subprocess.run(["ps", "-ww", "-o", "command=", "-p", pid], capture_output=True, text=True, timeout=5)
    if f"--user-data-dir={PROFILE_DIR} " not in f"{found.stdout.strip()} ":
        return False
    for sent, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 2)):
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pid), sent)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not _process_alive(int(pid)):
                return True
            time.sleep(0.1)
    return False


class LiveBrowser:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._stream_lock = asyncio.Lock()
        self._port: int | None = None
        self._url = ""
        self._task: asyncio.Task | None = None
        self._error = ""
        self._http: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task | None = None
        self._frame = b""
        self._frame_seq = 0
        self._viewport = (0, 0)
        self._last_stream_check = 0.0
        self._adult_block_enabled = False
        self._ad_block_enabled = True
        self._adult_block_installed: frozenset[str] = frozenset()
        self._custom_block_domains: frozenset[str] = frozenset()
        self._custom_blocklist_url = ""
        self._custom_blocklist_checked = 0.0
        self._custom_blocklist_loaded = False
        self._custom_blocklist_error = ""
        self._home_url = ""
        self._clear_on_close = False
        self._proxy: LiveBrowserProxy | None = None
        self._chat = ""
        self._chat_used = 0.0
        self._chat_tabs: dict[str, str] = {}
        # Set while the user looks at another tab than the one the chat works in.
        self._agent_tab = ""
        self._user_tab = ""

    async def _ensure_proxy(self) -> None:
        if self._proxy is not None:
            return
        proxy = LiveBrowserProxy(_search_origin)
        await proxy.start()
        self._proxy = proxy
        # A browser left over from a crash still uses the old proxy address.
        if list(browser_lifecycle.runtime_root(self.command_env()).glob(f"{SESSION_NAME}.*")):
            with contextlib.suppress(LiveBrowserError):
                await self._run("close", timeout=_STREAM_TIMEOUT)

    def command_env(self) -> dict[str, str]:
        """Environment used for every command against the live browser session."""
        env = sanitized_subprocess_env(extra_allow=_AUDIO_ENV_KEYS + _BROWSER_ENV_KEYS)
        # Pin every CLI call to this daemon. Relying only on --session/--profile
        # flags lets a stale daemon with the same session name win the lookup.
        env["AGENT_BROWSER_SESSION"] = SESSION_NAME
        env["AGENT_BROWSER_PROFILE"] = str(PROFILE_DIR)
        env["AGENT_BROWSER_COLOR_SCHEME"] = "dark"
        env.setdefault("AGENT_BROWSER_STREAM_QUALITY", "70")
        env.setdefault("AGENT_BROWSER_STREAM_MAX_WIDTH", "1600")
        env.setdefault("AGENT_BROWSER_STREAM_MAX_HEIGHT", "1000")
        _chromium_env(env)
        _stealth_env(env)
        _audio_env(env)
        _proxy_env(env, self._proxy.url if self._proxy is not None else CLOSED_PROXY)
        return env

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock

    @property
    def is_running(self) -> bool:
        return bool(self._port)

    async def _run(self, *args: str, timeout: int = _TIMEOUT, stdin: str | None = None) -> dict[str, Any]:
        try:
            return await self._run_once(*args, timeout=timeout, stdin=stdin)
        except LiveBrowserError as exc:
            if not _POPUP_OPEN_RE.search(str(exc)):
                raise
            # The panel cannot show or answer confirm() and prompt(), and an open
            # one blocks every later command, so it is closed with Cancel.
            await self._run_once("dialog", "dismiss", timeout=_STREAM_TIMEOUT)
            if not _POPUP_RETRY_RE.search(str(exc)):
                raise
            # The popup was there already, so this command never reached the page.
            return await self._run_once(*args, timeout=timeout, stdin=stdin)

    async def _run_once(self, *args: str, timeout: int, stdin: str | None = None) -> dict[str, Any]:
        binary = _binary()
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(PROFILE_DIR, 0o700)
        except OSError:
            pass
        argv = [binary, "--session", SESSION_NAME, "--profile", str(PROFILE_DIR), *args]
        env = self.command_env()
        # agent-browser keeps a daemon alive; it inherits the CLI's stdio, so
        # reading pipes until EOF would block even after the CLI exits. Capture
        # to temporary files and wait only for the CLI process itself.
        with (
            tempfile.TemporaryFile() as out_file,
            tempfile.TemporaryFile() as err_file,
            tempfile.TemporaryFile() as in_file,
        ):
            if stdin is not None:
                in_file.write(stdin.encode("utf-8"))
                in_file.seek(0)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=in_file if stdin is not None else None,
                stdout=out_file,
                stderr=err_file,
                env=env,
                start_new_session=True,
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=timeout)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
                raise
            except asyncio.TimeoutError as exc:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
                raise LiveBrowserError("The browser did not respond in time") from exc
            out_file.seek(0)
            err_file.seek(0)
            out = out_file.read()
            err = err_file.read()
        text = out.decode("utf-8", "replace").strip()
        if proc.returncode != 0:
            detail = err.decode("utf-8", "replace").strip() or text
            raise LiveBrowserError(detail[-500:] or "The browser command failed")
        if not text:
            return {}
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"output": text}

    async def _stream_port(self) -> int | None:
        result = await self._run("stream", "status", "--json", timeout=_STREAM_TIMEOUT)
        data = result.get("data") or {}
        port = data.get("port")
        return int(port) if port else None

    async def _read_frames(self) -> None:
        aiohttp_mod = _require_aiohttp()
        ws = self._ws
        if ws is None:
            return
        try:
            async for message in ws:
                if message.type != aiohttp_mod.WSMsgType.TEXT:
                    if message.type in {aiohttp_mod.WSMsgType.CLOSED, aiohttp_mod.WSMsgType.ERROR}:
                        break
                    continue
                try:
                    data = json.loads(message.data)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(data, dict):
                    continue
                if data.get("type") == "frame" and data.get("data"):
                    if self._user_tab:
                        continue
                    try:
                        self._frame = base64.b64decode(data["data"])
                    except Exception:
                        continue
                    meta = data.get("metadata") or {}
                    try:
                        vw = int(meta.get("deviceWidth") or 0)
                        vh = int(meta.get("deviceHeight") or 0)
                        if vw > 0 and vh > 0:
                            self._viewport = (vw, vh)
                    except (TypeError, ValueError):
                        pass
                    self._frame_seq += 1
                elif data.get("type") == "url" and data.get("url") and not self._user_tab:
                    self._url = str(data["url"])
        except (aiohttp_mod.ClientError, asyncio.CancelledError):
            pass
        except Exception as exc:
            logger.debug(f"Live browser frame reader stopped: {exc}")
        finally:
            # Leave the socket marked dead so latest_frame/ensure_stream can
            # reconnect instead of serving keepalives over a frozen canvas.
            if self._ws is ws:
                self._ws = None

    async def _close_stream(self) -> None:
        reader, self._reader = self._reader, None
        if reader is not None and not reader.done():
            reader.cancel()
            with contextlib.suppress(Exception):
                await reader
        ws, self._ws = self._ws, None
        if ws is not None and not ws.closed:
            with contextlib.suppress(Exception):
                await ws.close()
        http, self._http = self._http, None
        if http is not None and not http.closed:
            with contextlib.suppress(Exception):
                await http.close()
        self._frame = b""
        self._frame_seq += 1

    async def _connect_stream(self, port: int) -> None:
        await self._close_stream()
        http = _require_aiohttp().ClientSession()
        try:
            ws = await http.ws_connect(
                f"http://127.0.0.1:{int(port)}/",
                heartbeat=30,
                max_msg_size=16 * 1024 * 1024,
            )
        except Exception:
            await http.close()
            raise
        self._http = http
        self._ws = ws
        await ws.send_str(json.dumps({"type": "config", "maxFps": 15}))
        self._reader = asyncio.create_task(self._read_frames())

    async def ensure_stream(self) -> bool:
        async with self._stream_lock:
            ws = self._ws
            if ws is not None and not ws.closed:
                return True
            if not self._port:
                return False
            try:
                await self._connect_stream(self._port)
                return True
            except Exception as exc:
                logger.warning(f"Live browser stream connect failed: {exc}")
                await self._close_stream()
            # The daemon may have been replaced while the page survived; the
            # cached stream port can then be stale. Rediscover it instead of
            # leaving the panel stuck in a 409 reconnect loop.
            try:
                port = await self._stream_port()
                if port:
                    await self._connect_stream(port)
                    self._port = port
                    return True
                await self._run("stream", "enable", "--json", timeout=_STREAM_TIMEOUT)
                port = await self._stream_port()
                if port:
                    self._port = port
                    await self._connect_stream(port)
                    return True
            except Exception as exc:
                logger.warning(f"Live browser stream rediscovery failed: {exc}")
                await self._close_stream()
            self._port = None
            return False

    @property
    def viewport(self) -> tuple[int, int]:
        return self._viewport

    async def _capture_frame(self) -> None:
        """Push a fresh screenshot into the stream after a tab switch.

        Chrome does not always repaint a background tab the moment it becomes
        active, so the stream can keep showing the tab that was just closed.
        """
        if not self._port:
            return
        path = Path(tempfile.gettempdir()) / f"ody-lb-{uuid.uuid4().hex}.jpg"
        try:
            await self._run(
                "screenshot",
                "--screenshot-format",
                "jpeg",
                "--screenshot-quality",
                "70",
                str(path),
                timeout=_STREAM_TIMEOUT,
            )
            data = path.read_bytes()
            if data:
                self._frame = data
                self._frame_seq += 1
        except Exception as exc:
            logger.debug(f"Live browser frame capture failed: {exc}")
        finally:
            with contextlib.suppress(OSError):
                path.unlink()

    async def latest_frame(self, after_seq: int, timeout: float = 15.0) -> tuple[bytes, int]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if self._frame and self._frame_seq != after_seq:
                return self._frame, self._frame_seq
            if not self._port:
                return b"", after_seq
            ws = self._ws
            if (ws is None or ws.closed) and loop.time() - self._last_stream_check >= 2.0:
                self._last_stream_check = loop.time()
                if await self.ensure_stream():
                    await self._capture_frame()
            if loop.time() >= deadline:
                return b"", after_seq
            await asyncio.sleep(0.02)

    async def send_input(self, payload: dict[str, Any]) -> None:
        if not self._port:
            raise LiveBrowserError("The browser is not running")
        if self._user_tab:
            # The chat's tab is in front for a moment; this input is for the user's.
            async with self._lock:
                pass
        if not await self.ensure_stream():
            raise LiveBrowserError("The browser stream is not available")
        ws = self._ws
        if ws is None or ws.closed:
            raise LiveBrowserError("The browser stream is not available")
        await ws.send_str(json.dumps(payload))

    async def _launch(self, target: str) -> None:
        try:
            await self._run("open", target, timeout=_OPEN_TIMEOUT)
        except LiveBrowserError as exc:
            if not _PROFILE_LOCKED_RE.search(str(exc)):
                raise
            if not await asyncio.to_thread(_stop_forgotten_browser):
                raise LiveBrowserError(_PROFILE_IN_USE) from exc
            logger.info("Stopped a forgotten browser that held the live browser profile")
            await self._run("open", target, timeout=_OPEN_TIMEOUT)

    async def _open_task(self, target: str) -> None:
        await asyncio.to_thread(_release_stale_profile_lock)
        self._error = ""
        try:
            await browser_tool.ensure()
        except (RuntimeError, OSError) as exc:
            logger.warning(f"Live browser could not be installed: {exc}")
            self._error = f"The browser could not be downloaded: {exc}. Check the internet connection of the computer running Odysseus, then press Enter in the address bar to try again."
            return
        await self._ensure_proxy()
        try:
            await self.ensure_custom_blocklist()
        except Exception as exc:
            logger.warning(f"Live browser custom blocklist load failed: {exc}")
        if self._adult_block_enabled or self._custom_block_domains or self._ad_block_enabled:
            # Install abort routes before the first navigation so a start page
            # or redirect chain cannot paint before the network guard exists.
            try:
                # The first command also starts Chrome, which can take longer
                # than the short limit of a route command.
                await self._launch("about:blank")
                async with self._lock:
                    self._adult_block_installed = frozenset()
                    await self._sync_adult_block_locked()
            except Exception as exc:
                logger.warning(f"Live browser block route preload failed: {exc}")
        try:
            await self._launch(target)
        except Exception as exc:
            logger.warning(f"Live browser open failed: {exc}")
            self._error = f"The browser could not open: {exc}"
        try:
            port = await self._stream_port()
            if not port:
                await self._run("stream", "enable", "--json", timeout=_STREAM_TIMEOUT)
                port = await self._stream_port()
            if port:
                self._port = int(port)
                async with self._lock:
                    await self._sync_adult_block_locked()
                if not await self.ensure_stream():
                    self._port = None
        except Exception as exc:
            logger.warning(f"Live browser stream lookup failed: {exc}")
            self._port = None

    def set_home_url(self, value: str | None) -> str:
        """Set the saved launch page (empty string restores the default)."""
        normalized = normalize_home_url(value)
        self._home_url = normalized
        return normalized

    def set_clear_on_close(self, enabled: bool) -> None:
        self._clear_on_close = bool(enabled)

    def _start_url(self) -> str:
        return self._home_url or _default_url()

    def _matches_custom_block(self, url: str | None) -> bool:
        host = host_from_url(url)
        if not host:
            return False
        return any(
            host == domain or host.endswith("." + domain)
            for domain in self._custom_block_domains
        )

    def is_url_blocked(self, url: str | None) -> bool:
        if not url:
            return False
        if self._matches_custom_block(url):
            return True
        return bool(self._adult_block_enabled and is_blocked_url(url))

    def block_message_for(self, url: str | None) -> str:
        if self._matches_custom_block(url):
            return CUSTOM_BLOCK_MESSAGE
        return ADULT_BLOCK_MESSAGE

    async def ensure_custom_blocklist(self, force: bool = False) -> None:
        """Load or refresh the admin-managed remote blocklist."""
        try:
            url = normalize_blocklist_url(get_setting("browser_blocklist_url", "") or "")
        except Exception as exc:
            logger.warning("Invalid custom browser blocklist URL: %s", exc)
            url = ""
        now = time.monotonic()
        if not url:
            changed = bool(self._custom_blocklist_url or self._custom_block_domains)
            async with self._lock:
                self._custom_blocklist_url = ""
                self._custom_block_domains = frozenset()
                self._custom_blocklist_checked = now
                self._custom_blocklist_loaded = True
                self._custom_blocklist_error = ""
                if changed and self._port:
                    await self._sync_adult_block_locked()
            return
        if (
            not force
            and url == self._custom_blocklist_url
            and self._custom_blocklist_loaded
            and now - self._custom_blocklist_checked < 1800
        ):
            return
        try:
            domains = await fetch_blocklist(url, force=force)
        except Exception as exc:
            async with self._lock:
                self._custom_blocklist_url = url
                self._custom_blocklist_checked = now
                self._custom_blocklist_error = str(exc)
            logger.warning("Live browser custom blocklist unavailable: %s", exc)
            return
        async with self._lock:
            self._custom_blocklist_url = url
            self._custom_block_domains = frozenset(domains)
            self._custom_blocklist_checked = now
            self._custom_blocklist_loaded = True
            self._custom_blocklist_error = ""
            if self._port:
                await self._sync_adult_block_locked()
        await self._blank_blocked_active_tab()

    async def apply_adult_block(self, enabled: bool) -> None:
        """Enable or disable the optional adult/gambling network block list."""
        enabled = bool(enabled)
        async with self._lock:
            was_enabled = self._adult_block_enabled
            self._adult_block_enabled = enabled
            if self._port:
                await self._sync_adult_block_locked()
        if enabled and not was_enabled:
            await self._blank_blocked_active_tab()

    async def apply_ad_block(self, enabled: bool) -> None:
        """Enable or disable the built-in ad/tracker network block list."""
        async with self._lock:
            self._ad_block_enabled = bool(enabled)
            if self._port:
                await self._sync_adult_block_locked()

    async def _blank_blocked_active_tab(self) -> None:
        """Immediately clear an already-open blocked tab when the filter is enabled."""
        try:
            state = await self.tabs()
        except Exception as exc:
            logger.debug(f"Live browser blocked-tab check failed: {exc}")
            return
        active = next(
            (tab for tab in (state.get("tabs") or []) if tab.get("active")),
            None,
        )
        if active and self.is_url_blocked(active.get("url")):
            try:
                await self.navigate("url", "about:blank")
            except LiveBrowserError as exc:
                logger.warning(f"Live browser could not blank a blocked tab: {exc}")

    async def _run_batch(self, commands: list[list[str]]) -> bool:
        """Run commands in one program start; many starts take seconds on Windows."""
        if len(commands) < 2:
            return False
        try:
            await self._run("batch", "--bail", stdin=json.dumps(commands), timeout=30)
        except LiveBrowserError as exc:
            logger.debug(f"Live browser batch failed, running commands one by one: {exc}")
            return False
        return True

    async def _sync_adult_block_locked(self) -> None:
        """Install/remove abort routes for built-in and custom block domains."""
        desired = frozenset(route_patterns(
            self._custom_block_domains,
            include_builtin=self._adult_block_enabled,
        ))
        if self._ad_block_enabled:
            desired |= frozenset(ad_route_patterns())
        if desired == self._adult_block_installed:
            return
        installed = set(self._adult_block_installed)
        removed = sorted(installed - desired)
        if await self._run_batch([["network", "unroute", pattern] for pattern in removed]):
            installed.difference_update(removed)
        for pattern in installed - desired:
            try:
                await self._run("network", "unroute", pattern, timeout=10)
            except LiveBrowserError as exc:
                logger.debug(f"Live browser unroute failed: {exc}")
            else:
                installed.discard(pattern)
        missing = sorted(desired - installed)
        if await self._run_batch([["network", "route", pattern, "--abort"] for pattern in missing]):
            installed.update(missing)
        for pattern in desired - installed:
            try:
                await self._run("network", "route", pattern, "--abort", timeout=10)
            except LiveBrowserError as exc:
                logger.warning(f"Live browser block route failed: {exc}")
            else:
                installed.add(pattern)
        self._adult_block_installed = frozenset(installed)

    async def ensure_started(self, timeout: float = 60.0) -> bool:
        """Start the persistent browser if needed and wait until it can be driven."""
        if self._port:
            return True
        await asyncio.to_thread(_ensure_audio_sink)
        async with self._lock:
            if self._port:
                return True
            task = self._task
            if task is None or task.done():
                self._url = self._start_url()
                task = asyncio.create_task(self._open_task(self._url))
                self._task = task
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            logger.warning("Live browser did not finish starting in time")
        return bool(self._port)

    async def navigate(self, action: str = "", url: str | None = None) -> dict[str, Any]:
        """Navigate the running browser without restarting its session."""
        async with self._lock:
            if not self._port:
                raise LiveBrowserError("The browser is not running")
            if url:
                target = _clean_url(url)
                if self._adult_block_enabled or self._custom_block_domains or self._ad_block_enabled:
                    await self._sync_adult_block_locked()
                await self._run("open", target, timeout=_OPEN_TIMEOUT)
                self._url = target
                return {"ok": True, "url": target}
            action = str(action or "").strip().lower()
            if action not in {"back", "forward", "reload"}:
                raise LiveBrowserError("Unsupported navigation action")
            await self._run(action, timeout=30)
            return {"ok": True, "action": action}

    async def press(self, keys: str) -> dict[str, Any]:
        """Send a named key or shortcut to the active page."""
        allowed = {"Backspace": "Backspace", "Control+a": "Control+a"}
        command = allowed.get(str(keys or ""))
        if not command:
            raise LiveBrowserError("Unsupported key")
        async with self._lock:
            if not self._port:
                raise LiveBrowserError("The browser is not running")
            await self._run("press", command, timeout=30)
            return {"ok": True, "keys": command}

    async def focus_state(self) -> dict[str, Any]:
        """Report whether the active page element accepts text entry."""
        if not self._port:
            return {"editable": False, "tag": ""}
        script = (
            "(() => {"
            " let el = document.activeElement;"
            " for (let i = 0; i < 3 && el && el.tagName === 'IFRAME'; i += 1) {"
            "  try { el = el.contentDocument && el.contentDocument.activeElement; }"
            "  catch (_) { el = null; }"
            " }"
            " const tag = String((el && el.tagName) || '').toUpperCase();"
            " const type = String((el && el.type) || '').toLowerCase();"
            " const textInput = tag === 'INPUT' && !['button','checkbox','color','file',"
            "'hidden','image','radio','range','reset','submit'].includes(type);"
            " const editable = !!(el && !el.disabled && !el.readOnly && ("
            "  el.isContentEditable || textInput || tag === 'TEXTAREA'"
            "  || el.getAttribute('contenteditable') === 'true'));"
            " return { editable: editable, tag: tag };"
            "})()"
        )
        async with self._lock:
            if not self._port:
                return {"editable": False, "tag": ""}
            result = await self._run("eval", "--json", script, timeout=10)
        data = result.get("data") if isinstance(result, dict) else None
        value = data.get("result") if isinstance(data, dict) else None
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                value = None
        if not isinstance(value, dict):
            return {"editable": False, "tag": ""}
        return {
            "editable": bool(value.get("editable")),
            "tag": str(value.get("tag") or ""),
        }

    async def set_viewport(self, width: int, height: int) -> dict[str, Any]:
        """Resize the running browser viewport (used by phone-sized clients)."""
        try:
            width, height = int(width), int(height)
        except (TypeError, ValueError) as exc:
            raise LiveBrowserError("Viewport must be numeric") from exc
        if not (320 <= width <= 1920 and 320 <= height <= 1200):
            raise LiveBrowserError("Viewport is out of range")
        async with self._lock:
            if not self._port:
                raise LiveBrowserError("The browser is not running")
            await self._run("set", "viewport", str(width), str(height), timeout=20)
            return {"ok": True, "width": width, "height": height}

    async def start(self, url: str | None = None) -> dict[str, Any]:
        target = _clean_url(url) if str(url or "").strip() else self._start_url()
        await asyncio.to_thread(_ensure_audio_sink)
        async with self._lock:
            self._url = target
            current = self._task
            if current is not None and not current.done():
                current.cancel()
            self._task = asyncio.create_task(self._open_task(target))
            return {"running": True, "starting": True, "url": target}

    def start_turn(self, chat: str | None) -> None:
        """A new message works on the page the user has open now."""
        if str(chat or "") == self._chat:
            self._agent_tab = ""

    def _chat_is_browsing(self) -> bool:
        return bool(self._chat) and time.monotonic() - self._chat_used < _CHAT_BROWSING_FOR

    async def _list_tabs(self) -> tuple[set[str], str]:
        result = await self._run("tab", "list", "--json", timeout=_STREAM_TIMEOUT)
        tabs = [tab for tab in (result.get("data") or {}).get("tabs") or [] if isinstance(tab, dict)]
        active = next((str(tab.get("tabId") or "") for tab in tabs if tab.get("active")), "")
        return {str(tab.get("tabId") or "") for tab in tabs}, active

    async def _enter_agent_tab(self) -> None:
        try:
            open_tabs, active = await self._list_tabs()
            if self._agent_tab not in open_tabs or self._agent_tab == active:
                self._agent_tab = ""
                return
            self._user_tab = active
            await self._run("tab", self._agent_tab, timeout=_STREAM_TIMEOUT)
            # A tab change drops the element refs; the same page gets the same ones again.
            await self._run("snapshot", timeout=_STREAM_TIMEOUT)
        except LiveBrowserError as exc:
            logger.debug("Could not return to the chat's browser tab: %s", exc)

    async def leave_agent_tab(self) -> None:
        """Show the user's own tab again after a step in the chat's tab. Hold ``lock``."""
        user_tab = self._user_tab
        if not user_tab:
            return
        try:
            open_tabs, active = await self._list_tabs()
            self._agent_tab = active
            if user_tab in open_tabs and user_tab != active:
                await self._run("tab", user_tab, timeout=_STREAM_TIMEOUT)
            else:
                self._agent_tab = ""
        except LiveBrowserError as exc:
            logger.debug("Could not return to the user's browser tab: %s", exc)
        finally:
            self._user_tab = ""
        await self._capture_frame()

    async def use_tab_of_chat(self, chat: str | None, opens_page: bool) -> None:
        """Give chats that browse at the same time a tab each. Hold ``lock`` while calling this.

        A single chat keeps to the tab that is open, so it sees the page the user is looking at.
        If the user switches tabs while it works, it stays in the tab it was in.
        """
        chat = str(chat or "")
        if self._agent_tab and chat == self._chat:
            self._chat_used = time.monotonic()
            await self._enter_agent_tab()
            return
        agent_tab, self._agent_tab = self._agent_tab, ""
        busy = self._chat_is_browsing()
        previous, self._chat, self._chat_used = self._chat, chat, time.monotonic()
        if not chat or not previous or chat == previous:
            return
        known = self._chat_tabs.get(chat)
        if not known and not (busy and opens_page):
            return
        try:
            open_tabs, active = await self._list_tabs()
            self._chat_tabs = {key: tab for key, tab in self._chat_tabs.items() if tab in open_tabs}
            if active:
                self._chat_tabs[previous] = agent_tab or active
            if known and known in open_tabs:
                if known != active:
                    await self._run("tab", known, timeout=_STREAM_TIMEOUT)
                    # A tab change drops the element refs; the same page gets the same ones again.
                    await self._run("snapshot", timeout=_STREAM_TIMEOUT)
            elif busy and opens_page:
                await self._run("tab", "new", "about:blank", timeout=_OPEN_TIMEOUT)
        except LiveBrowserError as exc:
            logger.debug("Could not change the browser tab: %s", exc)

    async def tabs(self) -> dict[str, Any]:
        """Return the browser's open tabs and which one is active."""
        async with self._lock:
            if not self._port:
                return {"running": False, "tabs": []}
            try:
                result = await self._run("tab", "list", "--json", timeout=_STREAM_TIMEOUT)
            except LiveBrowserError as exc:
                logger.debug(f"Live browser tab list failed: {exc}")
                return {"running": True, "tabs": []}
            data = result.get("data") if isinstance(result, dict) else None
            raw = data.get("tabs") if isinstance(data, dict) else None
            tabs = []
            for item in raw or []:
                if not isinstance(item, dict):
                    continue
                tabs.append({
                    "id": str(item.get("tabId") or ""),
                    "title": str(item.get("title") or ""),
                    "url": str(item.get("url") or ""),
                    "active": bool(item.get("active")),
                })
            for tab in tabs:
                if tab["active"] and tab["url"]:
                    self._url = tab["url"]
            agent_tab = self._agent_tab or next((tab["id"] for tab in tabs if tab["active"]), "")
            return {"running": True, "tabs": tabs, "agent_tab": agent_tab}

    async def tab_action(
        self, action: str, tab_id: str | None = None, url: str | None = None
    ) -> dict[str, Any]:
        """Create, close, or select a tab without restarting the browser."""
        action = str(action or "").strip().lower()
        if action not in {"new", "close", "select"}:
            raise LiveBrowserError("Unsupported tab action")
        async with self._lock:
            if not self._port:
                raise LiveBrowserError("The browser is not running")
            if action in {"new", "select"} and not self._agent_tab and self._chat_is_browsing():
                with contextlib.suppress(LiveBrowserError):
                    _, self._agent_tab = await self._list_tabs()
            if action == "new":
                target = _clean_url(url) if str(url or "").strip() else self._start_url()
                await self._run("tab", "new", target, timeout=_OPEN_TIMEOUT)
            elif action == "close":
                if not tab_id:
                    raise LiveBrowserError("A tab id is required")
                try:
                    await self._run("tab", "close", tab_id, timeout=_STREAM_TIMEOUT)
                except LiveBrowserError as exc:
                    if "last tab" not in str(exc).lower():
                        raise
                    await self._run("open", self._start_url(), timeout=_OPEN_TIMEOUT)
                    self._url = self._start_url()
            else:
                if not tab_id:
                    raise LiveBrowserError("A tab id is required")
                await self._run("tab", tab_id, timeout=_STREAM_TIMEOUT)
                if tab_id == self._agent_tab:
                    self._agent_tab = ""
        result = await self.tabs()
        if action in {"close", "select"}:
            active = next(
                (tab for tab in result.get("tabs") or [] if tab.get("active")), None
            )
            if active is None:
                async with self._lock:
                    if self._port:
                        try:
                            await self._run(
                                "tab", "new", self._start_url(), timeout=_OPEN_TIMEOUT
                            )
                        except LiveBrowserError:
                            pass
                result = await self.tabs()
            elif not str(active.get("url") or "").strip() or active.get("url") == "about:blank":
                try:
                    await self.navigate(url=self._start_url())
                except LiveBrowserError:
                    pass
                result = await self.tabs()
            await self._capture_frame()
        return {"ok": True, **result}

    async def status(self) -> dict[str, Any]:
        task = self._task
        if task is not None and not task.done():
            return {"running": True, "starting": True, "installing": browser_tool.is_installing(),
                    "url": self._url, "default_url": self._start_url()}
        if not self._port:
            return {"running": False, "url": "", "default_url": self._start_url(), "error": self._error}
        # Trust the discovered port; probing the CLI here can block behind a
        # slow page load and make the panel look stopped.
        return {"running": True, "url": self._url, "port": self._port, "default_url": self._start_url()}

    async def stop(self, clear_data: bool | None = None) -> dict[str, Any]:
        async with self._lock:
            was_running = bool(self._port or (self._task is not None and not self._task.done()))
            self._port = None
            self._adult_block_installed = frozenset()
            self._url = ""
            if self._task is not None and not self._task.done():
                self._task.cancel()
            self._task = None
            await self._close_stream()
            try:
                await self._run("close")
            except LiveBrowserError:
                pass
            clear = self._clear_on_close if clear_data is None else bool(clear_data)
            cleared = False
            if clear:
                try:
                    await asyncio.to_thread(_reset_profile_dir)
                    cleared = True
                except LiveBrowserError:
                    if clear_data is not None:
                        raise
                    logger.warning("Could not clear the Private Browser profile", exc_info=True)
            return {"running": False, "was_running": was_running, "cleared": cleared}

    async def shutdown(self) -> None:
        """Close the browser when Odysseus stops; one this copy did not open stays."""
        try:
            if self._port or self._task is not None:
                await self.stop()
        finally:
            proxy, self._proxy = self._proxy, None
            if proxy is not None:
                await proxy.close()

    async def clear_data(self) -> dict[str, Any]:
        """Stop the browser and delete its cookies, history, and cache."""
        return await self.stop(clear_data=True)

    @property
    def port(self) -> int | None:
        return self._port


live_browser = LiveBrowser()
