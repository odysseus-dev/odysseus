"""The program Odysseus drives web pages with: find it, or fetch it when it is missing."""
import asyncio
import importlib.util
import logging
import os
import shutil
import sys
from pathlib import Path

from core.platform_compat import sanitized_subprocess_env
from src.constants import DATA_DIR
from src.host_docker_access import running_in_container

logger = logging.getLogger(__name__)
INSTALLER = Path(__file__).resolve().parents[1] / "scripts" / "install_agent_browser.py"
FOLDER = Path(DATA_DIR) / "agent-browser"
_install: asyncio.Task | None = None
_OFF_VALUES = frozenset({"", "0", "false", "no", "off"})


def _installer_metadata():
    try:
        from scripts.install_agent_browser import VERSION, binary_name
        return VERSION, binary_name
    except ImportError:
        spec = importlib.util.spec_from_file_location("install_agent_browser", INSTALLER)
        if spec is None or spec.loader is None:
            raise
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.VERSION, module.binary_name


_PINNED_VERSION, _binary_name = _installer_metadata()


def find() -> str | None:
    configured = os.getenv("AGENT_BROWSER_BIN") or shutil.which("agent-browser")
    if configured:
        return configured
    # The service PATH does not always include the operator's local bin.
    fallback = Path.home() / ".local" / "bin" / "agent-browser"
    if fallback.is_file():
        return str(fallback)
    downloaded = Path(FOLDER) / _PINNED_VERSION / _binary_name()
    part = downloaded.with_name(downloaded.name + ".part")
    if downloaded.is_file() and downloaded.stat().st_size > 0 and not part.exists():
        return str(downloaded)
    return None


def installs_itself() -> bool:
    # The Docker image has it, in a place the app may not write to.
    raw = os.getenv("ODYSSEUS_BROWSER_AUTO_INSTALL", "1").strip().lower()
    return raw not in _OFF_VALUES and not running_in_container()


async def _fetch() -> str:
    logger.info("Getting the web browser tool (about 200 MB, first time only)")
    # Its own session: a restart of Odysseus must not leave half a browser behind.
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(INSTALLER), str(FOLDER), env=sanitized_subprocess_env(), start_new_session=True,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await process.communicate()
    path = out.decode(errors="replace").strip().splitlines()[-1:]
    if process.returncode or not path:
        reason = err.decode(errors="replace").strip().splitlines()[-1:] or ["unknown error"]
        raise RuntimeError(reason[0][-300:])
    os.environ["AGENT_BROWSER_BIN"] = path[0]
    logger.info("The web browser tool is ready")
    return path[0]


def is_installing() -> bool:
    return _install is not None and not _install.done()


async def ensure() -> str:
    """Path of the browser program, fetched first if needed. Raises RuntimeError with the reason."""
    global _install
    found = None if is_installing() else find()
    if found:
        return found
    if not installs_itself():
        raise RuntimeError("it is missing and automatic download is off here")
    if not is_installing():
        _install = asyncio.create_task(_fetch())
    return await asyncio.shield(_install)


async def ensure_at_startup() -> None:
    if find() or not installs_itself():
        return
    try:
        await ensure()
    except (RuntimeError, OSError) as error:
        logger.warning("The web browser tool could not be installed, opening the browser tries again: %s", error)
