"""Replace manager-local bind paths with restricted subpaths of its Docker volume."""

import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile


_ID = "${AW_WORKSPACE_ID:?Missing worker ID}"
_RUNTIME = "compose/runtime/"
_WEB = ("modern-web", "internal-tools")


def _mounts(base, persistent):
    data = f"data/{_ID}/"
    services = {}

    def mount(service, target, subpath, *, writable=False):
        services.setdefault(service, []).append({
            "type": "volume", "source": "worker-state", "target": target,
            "read_only": not writable, "volume": {"subpath": subpath, "nocopy": True},
        })

    mount("egress", "/egress.py", _RUNTIME + "egress.py")
    mount("egress", "/policy", _ID + ".policy")
    mount("view", "/etc/caddy/Caddyfile", _RUNTIME + "Caddyfile")
    mount("view", "/srv/index.html", _RUNTIME + "index.html")
    if persistent:
        mount("worker", "/workspace", data + "workspace", writable=True)

    if base == "guestbook":
        mount("app", "/demo.py", _RUNTIME + "demo.py")
        if persistent:
            mount("app", "/data", data + "app", writable=True)
    elif base == "wordpress":
        if persistent:
            mount("app", "/var/www/html", data + "app", writable=True)
            mount("db", "/var/lib/mysql", data + "database", writable=True)
    elif base in _WEB:
        web = _RUNTIME + "apps/modern-web/"
        mount("builder", "/make-release.mjs", web + "make-release.mjs")
        mount("builder", "/workspace", data + "workspace")
        mount("builder", "/build", data + "build", writable=True)
        mount("db", "/var/lib/postgresql/data", data + "database", writable=True)
        mount("db", "/docker-entrypoint-initdb.d/01-app.sh", web + "init-db.sh")
        if base == "modern-web":
            mount("app", "/workspace", data + "workspace")
            mount("backend", "/workspace", data + "workspace")
            mount("site", "/etc/caddy/Caddyfile", web + "Caddyfile")
            mount("site", "/release", data + "release")
        else:
            mount("app", "/etc/caddy/Caddyfile", web + "Caddyfile")
            for service in ("app", "backend", "jobs"):
                mount(service, "/release", data + "release")
    elif not isinstance(base, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,39}", base):
        raise ValueError("Invalid template ID.")
    # Trusted additional apps/*.yaml supply their own service definitions.
    # Only the common worker, egress and view mounts are managed for them.
    return services


def _directory(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    try:
        info = path.lstat()
    except FileNotFoundError:
        # Compose config and pull also run before a worker has storage.
        if not create:
            return
        raise
    if not stat.S_ISDIR(info.st_mode) or (os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Portable mounts require real directories without links.")


def _file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024 * 1024:
        raise ValueError("Expected a small, unlinked runtime file.")
    return info


def _write(path, contents, mode):
    try:
        info = _file(path)
    except FileNotFoundError:
        pass
    else:
        if ((os.name != "posix" or stat.S_IMODE(info.st_mode) == mode)
                and path.read_bytes() == contents):
            return
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(contents)
            if os.name == "posix":
                os.fchmod(temp.fileno(), mode)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _stage(root, runtime, relative):
    source, destination = root, runtime
    for part in Path(relative).parts[:-1]:
        source /= part
        destination /= part
        _directory(source)
        _directory(destination, create=True)
    path = root / relative
    _file(path)
    _write(runtime / relative, path.read_bytes(), 0o555 if relative.endswith(".sh") else 0o444)


def prepare(root: Path, state: Path, record: dict, volume: str) -> Path:
    """Return a last Compose override. Set AW_WORKSPACE_ID from this record for each command.

    The caller must verify Engine and Compose support for volume subpaths before use.
    The named volume is mounted at state in the manager, never wholesale in a worker.
    """
    wid = record["id"]
    if not isinstance(wid, str) or not re.fullmatch("[a-f0-9]{24}", wid):
        raise ValueError("Invalid worker ID.")
    if not isinstance(volume, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", volume):
        raise ValueError("Expected a Docker volume name.")
    base = record.get("base_template", record["template"])
    persistent = record.get("storage") == 1
    services = _mounts(base, persistent)
    directory = state / "compose"
    runtime = directory / "runtime"
    _directory(root)
    for folder in (state, directory, runtime):
        _directory(folder, create=True)

    # Replace complete mount lists so inherited bind options cannot survive a merge.
    lines = ["volumes:", '  worker-state: ' + json.dumps({"external": True, "name": volume}), "services:"]
    for service, mounts in services.items():
        lines.extend([f"  {service}:", "    volumes: !override"])
        for mount in mounts:
            source = mount["volume"]["subpath"]
            if source.startswith(_RUNTIME):
                _stage(root, runtime, source.removeprefix(_RUNTIME))
            else:
                folder = state
                for part in source.replace(_ID, wid).split("/"):
                    folder /= part
                    _directory(folder)
            lines.append("      - " + json.dumps(mount))
    path = directory / f"{base}-{'managed' if persistent else 'legacy'}-{volume}.yaml"
    _write(path, ("\n".join(lines) + "\n").encode(), 0o600)
    return path
