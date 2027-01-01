"""Tell a server on this computer that is not running from one that is."""
import socket
from urllib.parse import urlsplit


def answers(url: str) -> bool:
    """False when `url` is on this computer and nothing listens there."""
    parts = urlsplit(url)
    if parts.hostname not in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        socket.create_connection((parts.hostname, parts.port or 80), timeout=0.3).close()
        return True
    except OSError:
        return False
