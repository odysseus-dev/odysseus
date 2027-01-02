#!/usr/bin/env python3
"""Initialize the mounted settings as the non-root SearXNG service user."""

import json
import os
import secrets
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

CONFIG = Path("/etc/searxng/settings.yml")
TEMPLATE = Path("/tmp/searxng-settings.yml.template")
CACHE_ROOT = Path("/var/cache/searxng")
LEGACY_SECRET_PLACEHOLDERS = (
    "odysseus-local-searxng-json-2026-05-30",
    "__SEARXNG_SECRET__",
)


def initialize():
    if os.getuid() == 0 or os.getgid() == 0:
        raise ValueError("SearXNG requires a non-root service UID/GID")
    # The image entrypoint checks the data path, while Python caches use TMPDIR.
    cache = tempfile.mkdtemp(dir=CACHE_ROOT)
    os.environ["__SEARXNG_DATA_PATH"] = cache
    os.environ["TMPDIR"] = cache
    try:
        info = CONFIG.lstat()
    except FileNotFoundError:
        contents = ""
    else:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("settings.yml must be a regular file")
        contents = CONFIG.read_text(encoding="utf-8")
    if not contents or any(marker in contents for marker in LEGACY_SECRET_PLACEHOLDERS):
        template = TEMPLATE.read_text(encoding="utf-8")
        marker = '"__SEARXNG_SECRET__"'
        if template.count(marker) != 1:
            raise ValueError("invalid SearXNG settings template")
        secret = os.environ.get("SEARXNG_SECRET") or secrets.token_urlsafe(48)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix=".settings-", dir=CONFIG.parent, delete=False
            ) as handle:
                temporary = Path(handle.name)
                handle.write(template.replace(marker, json.dumps(secret)))
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(CONFIG)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    # Keep the existing advisory migration semantics. SearXNG evaluates the
    # resulting or retained configuration and owns the final startup result.
    subprocess.run([sys.executable, "-I", "/tmp/migrate-searxng-settings.py", str(CONFIG)], check=False)
    os.execv("/usr/local/searxng/entrypoint.sh", ["/usr/local/searxng/entrypoint.sh"])


if __name__ == "__main__":
    try:
        initialize()
    except (OSError, ValueError):
        print(
            "SearXNG initialization failed. Check that the selected UID/GID can read "
            "settings.yml and write /etc/searxng and /var/cache/searxng. "
            "See docs/searxng-trust-image.md.",
            file=sys.stderr,
        )
        sys.exit(1)
