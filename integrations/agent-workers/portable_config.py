"""Configuration shared by the manager, its CLI and agent-initiated jobs."""
from functools import lru_cache
import os
import re
import subprocess
from urllib.parse import urlsplit


def _origin(value, *, local_http=False):
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if (parsed.scheme not in ("http", "https") or not host
            or parsed.username is not None or parsed.password is not None
            or not re.fullmatch("[A-Za-z0-9._-]+", host)
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or parsed.port == 0 or parsed.netloc.endswith(":")):
        raise ValueError("Use an HTTP(S) origin with a hostname and optional port, without a path or credentials.")
    if local_http and parsed.scheme == "http" and host not in {"localhost", "127.0.0.1"}:
        raise ValueError("Use an HTTPS WORKERS_ORIGIN outside localhost.")
    port = parsed.port
    omit = port is None or port == (443 if parsed.scheme == "https" else 80)
    return f"{parsed.scheme}://{host}" + ("" if omit else f":{port}")


def public_origin():
    return _origin(os.getenv("AW_ORIGIN", "http://localhost:7090"), local_http=True)


def upstream():
    return _origin(os.getenv("AW_UPSTREAM", "http://odysseus:7000"))


def setup_link(origin, upstream):
    """Offer a loopback link only when both ends have a known local address."""
    browser, server = urlsplit(origin), urlsplit(upstream)
    if (browser.scheme != "http" or browser.hostname not in {"localhost", "127.0.0.1"}
            or server.scheme != "http"):
        return None
    if server.hostname == "odysseus":
        raw = os.getenv("AW_APP_PORT", "7011")
        if not re.fullmatch("[0-9]{1,5}", raw):
            return None
        port = int(raw)
    elif server.hostname in {"localhost", "127.0.0.1", "host.docker.internal"}:
        port = server.port or 80
    else:
        return None
    if 1 <= port <= 65535 and port != (browser.port or 80):
        return f"http://{browser.hostname}:{port}/login"
    return None


@lru_cache(maxsize=1)
def check_engine():
    """Fail before starting any container if volume.subpath could be ignored."""
    def command(*args):
        return subprocess.check_output(["docker", *args], text=True, timeout=15).strip()

    api = command("version", "--format", "{{.Server.APIVersion}} {{.Server.Os}}").split()
    if (len(api) != 2 or api[1] != "linux" or tuple(map(int, api[0].split("."))) < (1, 45)
            or os.environ.get("DOCKER_API_VERSION")):
        raise RuntimeError("Workers require Linux containers and automatic Docker API negotiation (1.45+).")
    version = re.match(r"v?(\d+)\.(\d+)", command("compose","version","--short"))
    if not version or tuple(map(int, version.groups())) < (2, 35):
        raise RuntimeError("Use the bundled Compose plugin for volume subpaths (2.35 or newer).")
    volume = os.environ["AW_STATE_VOLUME"]
    network = os.environ["AW_EDGE_NETWORK"]
    if not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name) for name in (volume, network)):
        raise ValueError("Invalid Docker volume or network name.")
    if (os.getenv("AW_HOST_NETWORK") != "1"
            and command("network", "inspect", "--format", "{{.Internal}}", network) != "true"):
        raise RuntimeError("The viewer network must be internal.")
    command("volume", "inspect", "--format", "{{.Name}}", volume)
