"""Local, single-user MCP bridge for isolated Compose projects."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import unicodedata
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Literal
from urllib.parse import urlsplit

import bcrypt
import httpx
import app_access
import routes
import template_store
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ToolAnnotations

ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".workers"
# Use the signed 64-bit "infinite" value on disk. Existing numeric-only proxies
# can honor a persistent switch without restarting a running sandbox.
UNTIL_REVOKED = (1 << 63) - 1
server = FastMCP("Agent workers")
WEB_STACKS = {"modern-web": 5173, "internal-tools": 8080}
STANDALONE = {*WEB_STACKS, "guestbook"}
COLORS = ("Amber Arctic Azure Blue Bronze Cedar Cherry Cobalt Copper Coral Crimson Dawn "
          "Emerald Golden Hazel Honey Indigo Ivory Jade Lilac Maple Mint Misty Olive "
          "Opal Pearl Pine Ruby Sage Silver Sunny Violet").split()
ANIMALS = ("Badger Bear Bee Bison Bobcat Crane Deer Dolphin Eagle Falcon Finch Fox "
           "Heron Koala Lynx Martin Moose Otter Owl Panda Penguin Puffin Raven Robin "
           "Seal Sparrow Swan Tiger Turtle Whale Wolf Wren").split()


def portable() -> bool:
    return bool(os.environ.get("AW_STATE_VOLUME"))


def native_linux() -> bool:
    return portable() and os.getenv("AW_HOST_NETWORK") == "1"


def funnel_workers() -> bool:
    """Only the operator's explicit, persistent setting enables public management."""
    path = STATE / "funnel-workers"
    try:
        info = path.lstat()
        return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == 6
                and (os.name != "posix" or (info.st_uid == 0 and not info.st_mode & 0o077))
                and path.read_bytes() == b"admin\n")
    except OSError:
        return False


def templates() -> list[str]:
    standard = {p.stem for p in (ROOT / "apps").glob("*.yaml")
                if re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", p.stem) and not p.is_symlink()}
    return sorted(standard | template_store.extensions(ROOT).keys())


def template_details():
    return [dict(id=t.id, title=t.title, description=t.description, extends=t.extends)
            for t in template_store.extensions(ROOT).values()]


def base_template(record):
    return record.get("base_template", record["template"])


def state_file(workspace: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{24}", workspace):
        raise ValueError("Invalid workspace ID")
    return STATE / f"{workspace}.json"


def load(workspace: str) -> dict:
    path = state_file(workspace)
    if not path.is_file():
        raise ValueError("Unknown or stopped workspace")
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("id") != workspace:
        raise ValueError("Workspace identity mismatch")
    return record


def policy_path(workspace):
    return state_file(workspace).with_suffix(".policy")


def data_dir(workspace):
    """Stable host path. Display names never participate in filesystem operations."""
    return state_file(workspace).parent / "data" / workspace


def seed_web(directory, template):
    """Only the trusted sample sources are copied into a fresh worker."""
    for component, filenames in {
        "frontend": ("index.html", "src.jsx", "style.css", "vite.config.mjs", "package.json", "package-lock.json"),
        "backend": ("main.py", "requirements.txt") + (("jobs.py", "database.py") if template == "internal-tools" else ()),
    }.items():
        folder = directory / component
        folder.mkdir(mode=0o755)
        for filename in filenames:
            source = ROOT / "apps" / template / component / filename
            if not source.is_file():
                source = ROOT / "apps" / "modern-web" / component / filename
            shutil.copyfile(source, folder / filename)
        if template == "internal-tools" and component == "backend":
            with (folder / "requirements.txt").open("a") as req:
                req.write("\nredis==6.4.0\n")
        for item in (folder, *folder.iterdir()):
            if os.name == "posix" and os.geteuid() == 0:
                os.chown(item, 1000, 1000)
                item.chmod(0o755 if item == folder else 0o644)
            else:
                item.chmod(0o777 if item == folder else 0o666)


def storage_paths(record, *, create=False):
    root = data_dir(record["id"])
    owners = {"workspace": 1000}  # gem, the browser worker's shell user
    if record["template"] == "guestbook":
        owners["app"] = 65534
    if record["template"] == "wordpress":
        owners.update(app=33, database=999)
    if base_template(record) in WEB_STACKS:
        owners["database"] = 999
        owners["release"] = 1000
    if root.parent.is_symlink() or root.is_symlink():
        raise ValueError("The worker's data directory cannot be a link.")
    if create:
        root.parent.mkdir(mode=0o700, exist_ok=True)
        root.mkdir(mode=0o700)
    for name, uid in owners.items():
        path = root / name
        if create:
            path.mkdir(mode=0o700)
            if os.name == "posix" and os.geteuid() == 0:
                os.chown(path, uid, uid)
            else:
                # Non-root Docker clients cannot chown. The host parent remains private.
                path.chmod(0o777)
        if path.is_symlink() or not path.is_dir():
            raise ValueError(f"Missing or unsafe storage for {name}. Restore it before resuming.")
    if base_template(record) in WEB_STACKS and create:
        seed_web(root / "workspace", base_template(record))
    return root


def is_stopped(workspace):
    return state_file(workspace).with_suffix(".stopped").exists()


def require_running(workspace):
    if is_stopped(workspace):
        raise ValueError("This worker is stopped. Resume it first.")


@contextmanager
def exclusive_record(workspace, *, create=False):
    """Serialize startup, deletion and policy writes across Linux portal, MCP and CLI."""
    path = state_file(workspace)
    mode = os.O_CREAT | os.O_EXCL | os.O_WRONLY if create else os.O_RDONLY
    try:
        fd = os.open(path, mode | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileNotFoundError:
        raise ValueError("Unknown or deleted workspace") from None
    with os.fdopen(fd, "w" if create else "r", encoding="utf-8") as f:
        if os.name == "posix":
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("This worker is busy. Try again shortly.") from None
            if not create and not os.fstat(fd).st_nlink:
                raise ValueError("This worker was already deleted.")
        elif not create:
            f.close()
        yield f


def approval_code():
    path = STATE / "approval-code"
    if not path.exists():
        STATE.mkdir(exist_ok=True, mode=0o700)
        try:
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
                f.write(secrets.token_urlsafe(15))
        except FileExistsError:
            pass
    return path.read_text().strip()


def set_internet(workspace, minutes):
    with exclusive_record(workspace):
        return _set_internet(workspace, minutes)


def _set_internet(workspace, minutes):
    if not load(workspace).get("proxy"):
        raise ValueError("This older workspace is offline. Launch a fresh workspace for internet access.")
    if minutes != "on" and (type(minutes) is not int or not 0 <= minutes <= 60):
        raise ValueError("Choose on, off, or a duration of 1–60 minutes")
    policy = policy_path(workspace) / "enabled"
    if minutes == 0:
        policy.unlink(missing_ok=True)
        return 0
    require_running(workspace)
    expiry = UNTIL_REVOKED if minutes == "on" else int(time.time()) + 60 * minutes
    tmp = policy.with_name("grant-" + secrets.token_hex(5))
    tmp.write_text(str(expiry))
    if os.name == "posix":
        tmp.chmod(0o444)
    os.replace(tmp, policy)
    return None if expiry == UNTIL_REVOKED else expiry


def set_paused(workspace, paused):
    with exclusive_record(workspace):
        load(workspace)
        path = state_file(workspace).with_suffix(".paused")
        if paused:
            path.touch(mode=0o600)
        else:
            path.unlink(missing_ok=True)


def check_unpaused(workspace):
    if state_file(workspace).with_suffix(".paused").exists():
        raise ValueError("The operator has paused agent control. Wait for the operator to resume it.")


def check_agent(workspace):
    check_unpaused(workspace)
    require_running(workspace)


def default_name(record):
    # This fallback also gives pre-existing workers stable names without migrating credentials.
    if "default_name" in record:
        return record["default_name"]
    number = int(record["id"][:8], 16)
    return f"{COLORS[number // len(ANIMALS) % len(COLORS)]} {ANIMALS[number % len(ANIMALS)]}"


def names(record):
    template = record["template"]
    app = record.get("template_title") or ("WordPress" if template == "wordpress" else re.sub("[-_]+", " ", template).title())
    try:
        overrides = json.loads(state_file(record["id"]).with_suffix(".names").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        overrides = {}
    return {"name": overrides.get("name") or default_name(record),
            "app_name": overrides.get("app_name") or app}


@contextmanager
def reserved_names(workspace):
    """Hold the directory lock only while assigning names, never during a Docker pull."""
    fd = None
    if os.name == "posix":
        import fcntl
        fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        taken = set()
        for path in STATE.glob("*.json"):
            if path.stem == workspace:
                continue
            try:
                other = load(path.stem)
                # Also reserve each original name so that a reset is always possible.
                taken.update((default_name(other).casefold(), names(other)["name"].casefold()))
            except (OSError, ValueError):
                continue
        yield taken
    finally:
        if fd is not None:
            os.close(fd)


def rename(workspace, name, app_name):
    def clean(value):
        if not isinstance(value, str) or not value.isprintable() or len(value) > 40:
            raise ValueError("Use up to 40 printable characters for each name.")
        return unicodedata.normalize("NFC", value.strip())

    name, app_name = clean(name), clean(app_name)
    with exclusive_record(workspace), reserved_names(workspace) as taken:
        record = load(workspace)
        if name and name.casefold() in taken:
            raise ValueError("Another worker uses that name. Choose a different worker name.")
        # Keep display labels separate from the original record, including for migrated workers.
        path = state_file(workspace).with_suffix(".names")
        if name or app_name:
            tmp = path.with_suffix(".names.tmp")
            try:
                tmp.write_text(json.dumps({"name": name, "app_name": app_name}), encoding="utf-8")
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        else:
            path.unlink(missing_ok=True)
        return describe(record)


def describe(record):
    wid = record["id"]
    expiry = -1
    if record.get("proxy"):
        try:
            until = int((policy_path(wid) / "enabled").read_text())
            if until == UNTIL_REVOKED:
                expiry = None
            else:
                expiry = until if until > time.time() else 0
        except (OSError, ValueError):
            expiry = 0
    direct = routes.link(STATE, wid)
    alias = routes.slug(STATE, wid) if direct else None
    public = (f"https://{routes._hostname(STATE)}/apps/{alias}/"
              if alias and not portable() and (funnel_workers() or (STATE / "public-password").is_file()) else None)
    mode = app_access.mode(STATE, wid)
    return {"id": wid, **names(record), "template": record["template"], "expires": expiry,
            "base_template": base_template(record), "access_mode": mode, "has_app_password": mode == "password",
            "publishable": base_template(record) in STANDALONE and (portable() or (STATE / "portal.conf").is_file()),
            "standalone_url": public or direct, "tailnet_url": None if portable() else direct,
            "can_deploy": base_template(record) in WEB_STACKS,
            "internet": expiry is None or expiry > 0,
            "persistent": record.get("storage") == 1, "stopped": is_stopped(wid),
            "app_url": f"http://app.test:{record['app_port']}/",
            "paused": state_file(wid).with_suffix(".paused").exists()}


def compose(record: dict, *args: str) -> str:
    template = base_template(record)
    if record["template"] not in templates():
        raise ValueError(f"Choose one of the installed app templates: {templates()}")
    extension = template_store.extensions(ROOT).get(record["template"])
    if (extension.extends if extension else record["template"]) != template:
        raise ValueError("The installed template does not match this worker's base.")
    docker = shutil.which("docker")
    standalone = shutil.which("docker-compose")
    if not docker and not standalone:
        raise RuntimeError("Install Docker with Compose v2 or newer on this host.")
    prefix = [docker, "compose"] if docker else [standalone]
    cmd = [*prefix, "-p", "aw-" + record["id"],
           "-f", "compose.yaml", "-f", f"apps/{template}.yaml"]
    env = dict(os.environ, WORKER_KEY=record["key"], VIEW_HASH=record["hash"],
               APP_PASSWORD=record["app_password"], POLICY_DIR=policy_path(record["id"]).as_posix())
    if template in WEB_STACKS:
        env["DB_ADMIN_PASSWORD"] = record["db_admin_password"]
        cmd.extend(["-f", "apps/storage/postgres.yaml"])
    if template == "internal-tools":
        env["CACHE_PASSWORD"] = record["cache_password"]
    if record.get("storage") == 1:
        env["DATA_DIR"] = data_dir(record["id"]).as_posix()
        cmd.extend(["-f", "apps/storage/base.yaml"])
        if template in ("guestbook", "wordpress"):
            cmd.extend(["-f", f"apps/storage/{template}.yaml"])
    if extension and extension.services:
        cmd.extend(["-f", str(extension.compose_file)])
    if portable():
        from portable_mounts import prepare
        from portable_config import check_engine
        check_engine()
        wid = record["id"]
        env.update(AW_WORKSPACE_ID=wid, AW_VIEW_NAME=f"aw-{wid}-view",
                   AW_APP_UPSTREAM={"modern-web":"site:8080", "internal-tools":"app:8080",
                                    "guestbook":"app:8000"}.get(template, "127.0.0.1:1"))
        override = prepare(ROOT, STATE, record, env["AW_STATE_VOLUME"])
        if not native_linux():
            cmd.extend(["-f", "compose.portable.yaml"])
        cmd.extend(["-f", str(override)])
    cmd.extend(args)
    try:
        result = subprocess.run(cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, encoding="utf-8", errors="replace",
                                timeout=900)
    except FileNotFoundError:
        raise RuntimeError("Docker CLI unavailable. Install Docker with Compose v2 on this host.") from None
    if result.returncode:
        detail = result.stderr
        for secret in ("key", "hash", "app_password", "db_admin_password", "cache_password"):
            if secret in record:
                detail = detail.replace(record[secret], "***")
        raise RuntimeError(detail.strip()[-800:] or "Docker Compose failed")
    return result.stdout.strip()


def url(record: dict) -> str:
    # Resolve from Docker every time. Never let a tool argument supply a host URL.
    if portable() and not native_linux():
        state_file(record["id"])
        return f"http://aw-{record['id']}-view:8080"
    address = compose(record, "port", "view", "8080")
    if not re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]{0,4}", address):
        raise RuntimeError("Expected a running viewer on IPv4 loopback")
    return f"http://{address}"


def new_record(template: str, app_port: int | None) -> dict:
    if not isinstance(template, str) or template not in templates():
        raise ValueError(f"Use a template from {templates()}")
    extension = template_store.extensions(ROOT).get(template)
    base = extension.extends if extension else template
    if app_port is None:
        app_port = {"wordpress": 80, **WEB_STACKS}.get(base, 8000)
    if base in WEB_STACKS and app_port != WEB_STACKS[base]:
        raise ValueError(f"Omit app_port or use {WEB_STACKS[base]} for this template.")
    if type(app_port) is not int or not 1 <= app_port <= 65535:
        raise ValueError(f"Use a template from {templates()} and port 1–65535")
    password = secrets.token_urlsafe(24)
    record = dict(id=secrets.token_hex(12), template=template, app_port=app_port, proxy=True, storage=1,
                  key=secrets.token_urlsafe(32), password=password, app_password=secrets.token_hex(24),
                  hash=bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=10)).decode())
    if extension:
        record.update(base_template=base, template_title=extension.title)
    if base in WEB_STACKS:
        record["db_admin_password"] = secrets.token_hex(24)
    if base == "internal-tools":
        record["cache_password"] = secrets.token_hex(24)
    return record


def pull(template):
    record = new_record(template, None)
    if base_template(record) not in WEB_STACKS:
        compose(record, "pull")
        return
    # Never give Docker a user-editable workspace (or the state folder) as build context.
    base_services = ["worker", "egress", "view", "db"]
    extension = template_store.extensions(ROOT).get(template)
    if extension:
        base_services.extend(extension.services)
    targets = [("modern-web","frontend"), ("modern-web","backend")]
    if base_template(record) == "internal-tools":
        base_services.append("cache")
        targets.append(("internal-tools", "backend"))
    compose(record, "pull", *base_services)
    build_runtimes(targets)


def build_runtimes(targets, *, missing_only=False):
    for stack, service in targets:
        image = f"agent-workers/{stack}-{service}:1"
        if missing_only and not subprocess.run(["docker", "image", "inspect", image],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15).returncode:
            continue
        print(f"Preparing {stack} {service} runtime.", flush=True)
        result = subprocess.run(["docker", "build", "-t", image,
                                 str(ROOT / "apps" / stack / service)], timeout=1200)
        if result.returncode:
            raise RuntimeError(f"Failed to build the {service} runtime.")


def build_release(record, *, initial=False):
    """Compile offline as uid 1000. Switch only after a successful build."""
    root = storage_paths(record)
    build, releases = root / "build", root / "release"
    if build.is_symlink():
        raise ValueError("Unsafe build directory.")
    if build.exists():
        shutil.rmtree(build)
    build.mkdir(mode=0o700)
    if os.name == "posix" and os.geteuid() == 0:
        os.chown(build, 1000, 1000)
    else:
        build.chmod(0o777)
    tag = secrets.token_hex(8)
    active = releases / "current"
    previous = os.readlink(active) if active.is_symlink() else None
    if previous and not re.fullmatch("[0-9a-f]{16}", previous):
        raise ValueError("Unexpected release reference.")
    production = base_template(record) == "internal-tools"

    def switch(version):
        link = releases / f".next-{tag}"
        link.symlink_to(version, target_is_directory=True)
        os.replace(link, active)

    try:
        compose(record, "run", "--rm", "--no-deps", "-T", "builder")
        if any(p.is_symlink() for p in build.rglob("*")) or not (build / "site/index.html").is_file():
            raise ValueError("Build produced links or a missing index.html. Check the frontend.")
        if production and not all((build / "backend" / f).is_file() for f in ("main.py","jobs.py")):
            raise ValueError("Expected main.py and jobs.py.")
        build.rename(releases / tag)
        switch(tag)
        if production and not initial:
            try:
                compose(record, "restart", "backend", "jobs")
                # Probe through the same HTTP path as users before accepting this update.
                compose(record, "exec", "-T", "worker", "curl", "-fsS", "--max-time", "3",
                        "--retry", "9", "--retry-delay", "1", "--retry-all-errors",
                        "http://app.test:8080/api/health")
            except Exception as exc:
                if previous:
                    switch(previous)
                    compose(record, "restart", "backend", "jobs")
                    shutil.rmtree(releases / tag)
                    raise RuntimeError("API failed its health check. Restored the previous code.") from exc
                raise
        for folder in releases.iterdir():
            if (re.fullmatch("[a-f0-9]{16}", folder.name) and folder.name not in (tag, previous)
                    and folder.is_dir() and not folder.is_symlink()):
                shutil.rmtree(folder)
    finally:
        if build.is_dir() and not build.is_symlink():
            shutil.rmtree(build)


def deploy(workspace):
    with exclusive_record(workspace):
        record = load(workspace)
        require_running(workspace)
        if base_template(record) not in WEB_STACKS:
            raise ValueError("This template has no build step.")
        build_release(record)
        return describe(record)


def reserve_slug(record):
    """Pick a stable URL once, independent of all future display-name edits."""
    wid = record["id"]
    with reserved_names(wid):
        if routes.slug(STATE, wid):
            return
        base = re.sub("[^a-z0-9]+", "-", names(record)["app_name"].lower()).strip("-")[:40]
        if not base or not base[0].isalpha():
            base = "app-" + (base or wid[:8])
        used = {p.read_text().strip() for p in STATE.glob("*.slug")}
        candidate = base
        n = 1
        while candidate in used:
            n += 1
            candidate = f"{base}-{n}"
        path = state_file(wid).with_suffix(".slug")
        tmp = path.with_suffix(".slug.tmp")
        tmp.write_text(candidate)
        os.replace(tmp, path)


def configure_access(workspace, mode, *, password=None, confirm=None):
    with exclusive_record(workspace):
        record = load(workspace)
        if base_template(record) not in STANDALONE:
            raise ValueError("This template does not support standalone links.")
        if mode == "password" and confirm is None:
            app_access.set_password(STATE, workspace, password)
        elif mode == "builtin" and confirm == workspace and password is None:
            app_access.set_builtin(STATE, workspace)
        elif mode == "public" and confirm == workspace and password is None:
            app_access.set_public(STATE, workspace)
        else:
            raise ValueError("Set an app password or confirm built-in sign-in or public access for this worker.")
        state_file(workspace).with_suffix(".initial").unlink(missing_ok=True)
        return describe(record)


def initial_passwords():
    """Only the server operator can retrieve passwords generated during migration."""
    for port, wid in routes._read(STATE).items():
        if not wid:
            continue
        path = state_file(wid).with_suffix(".initial")
        if not path.is_file() or path.is_symlink():
            continue
        value = path.read_text().strip()
        if app_access.verify(app_access.read(STATE, wid), value):
            print(f"{routes.slug(STATE, wid) or port}  {value}")


def publish(workspace, enabled):
    with exclusive_record(workspace):
        record = load(workspace)
        if enabled:
            require_running(workspace)
            if base_template(record) not in STANDALONE:
                raise ValueError("This template does not support standalone links.")
            if app_access.mode(STATE, workspace) == "unset":
                raise ValueError("Choose App access before enabling the link.")
            reserve_slug(record)
        routes.set_published(STATE, workspace, enabled)
        return describe(record)


def start(template: str, app_port: int | None = None) -> dict:
    record = new_record(template, app_port)
    compose(record, "config", "--quiet")
    if portable() and base_template(record) in WEB_STACKS and os.getenv("AW_AUTO_BUILD","1") == "1":
        targets = [("modern-web","frontend"), ("modern-web","backend")]
        if base_template(record) == "internal-tools":
            targets.append(("internal-tools","backend"))
        build_runtimes(targets, missing_only=True)
    STATE.mkdir(exist_ok=True, mode=0o700)
    policy = policy_path(record["id"])
    policy.mkdir()
    policy.chmod(0o755)  # Only this directory is mounted inside the non-root proxy.
    # Save before launch so a CLI user can recover after an interrupted pull.
    with exclusive_record(record["id"], create=True) as f:
        with reserved_names(record["id"]) as taken:
            base = candidate = default_name(record)
            suffix = 1
            while candidate.casefold() in taken:
                suffix += 1
                candidate = f"{base} {suffix}"
            record["default_name"] = candidate
            json.dump(record, f)
            f.flush()
        if os.name != "posix":
            f.close()
        # Do not adopt (or delete) pre-existing directories, even on launch failure.
        root = storage_paths(record, create=True)
        try:
            if "base_template" in record:
                extension = template_store.extensions(ROOT)[record["template"]]
                template_store.seed(extension, root / "workspace")
            if base_template(record) in WEB_STACKS:
                build_release(record, initial=True)
            compose(record, "up", "-d")
            viewer = url(record)
        except Exception as error:
            try:
                _remove(record)
            except Exception:
                raise RuntimeError(f"{error}. Cleanup incomplete. Retry workers.py delete {record['id']}") from error
            raise
    portal = STATE / "portal.conf"
    if portable():
        viewer = f"{routes.origin()}/_workers/?id={record['id']}"
    elif portal.is_file():
        host = json.loads(portal.read_text())["host"]
        if funnel_workers():
            host = routes._hostname(STATE)
        viewer = f"https://{host}/_workers/?id={record['id']}"
    instructions = {
        "modern-web": "Edit /workspace/frontend/src.jsx and /workspace/backend/main.py. Vite and FastAPI reload automatically. Ask the operator to Deploy the standalone frontend.",
        "internal-tools": "Edit /workspace/frontend/src.jsx and /workspace/backend/main.py or jobs.py. Keep /api/health. Ask the operator to Deploy changes in Workers before verifying.",
    }
    return {"workspace": record["id"], **names(record), "viewer": viewer,
            "app_in_browser": f"http://app.test:{record['app_port']}/",
            "next": instructions.get(base_template(record), "Use /workspace for persistent files.")
                    + " Call worker_browser with action open_app. Web access is off until the operator approves it in Workers."}


def remove_legacy_copy(path):
    """Only remove a byte-identical migrated record from the registered directory."""
    config = STATE / "legacy.conf"
    if not config.is_file():
        return
    old = json.loads(config.read_text())
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        directory = os.open(old["directory"], flags | os.O_DIRECTORY)
    except FileNotFoundError:
        return
    try:
        info = os.fstat(directory)
        if (info.st_dev, info.st_ino) != (old["device"], old["inode"]):
            raise RuntimeError("The original worker directory has changed. Check legacy.conf and retry.")
        try:
            fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return
        with os.fdopen(fd, "rb") as original:
            node = os.fstat(fd)
            if (not stat.S_ISREG(node.st_mode) or node.st_nlink != 1
                    or original.read(path.stat().st_size + 1) != path.read_bytes()
                    or not os.path.samestat(node, os.stat(path.name, dir_fd=directory, follow_symlinks=False))):
                raise RuntimeError("The original worker record does not match. Check the legacy copy before retrying.")
            os.unlink(path.name, dir_fd=directory)
    finally:
        os.close(directory)


def _remove(record):
    workspace = record["id"]
    path = state_file(workspace)
    if routes.link(STATE, workspace):
        routes.set_published(STATE, workspace, False)
    policy = policy_path(workspace)
    if record.get("proxy"):
        (policy / "enabled").unlink(missing_ok=True)
    compose(record, "down", "--volumes", "--remove-orphans")
    if policy.is_dir() and not policy.is_symlink():
        for item in policy.iterdir():
            if re.fullmatch("grant-[0-9a-f]{10}", item.name):
                item.unlink()
        policy.rmdir()
    if not record.get("proxy"):
        remove_legacy_copy(path)
    if record.get("storage") == 1:
        root = data_dir(workspace)
        if root.parent.is_symlink() or root.is_symlink():
            raise ValueError("Refusing to remove a linked data directory.")
        if root.exists():
            shutil.rmtree(root)
    for suffix in (".paused", ".names", ".names.tmp", ".stopped", ".slug", ".slug.tmp", ".access", ".initial"):
        path.with_suffix(suffix).unlink(missing_ok=True)
    path.unlink()


def delete(workspace: str) -> None:
    with exclusive_record(workspace):
        record = load(workspace)
        try:
            _remove(record)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError("Deletion incomplete. The worker record was kept for retry.") from error


def backup(workspace, part="all"):
    """Cold, host-only export. Never archive a running database or internet grants."""
    with exclusive_record(workspace):
        record = load(workspace)
        if record.get("storage") != 1:
            raise ValueError("This older worker has no managed data folder. Export files before stopping it.")
        if not is_stopped(workspace) or compose(record, "ps", "--quiet", "--status", "running"):
            raise ValueError("Stop the worker before backing it up.")
        root = storage_paths(record)
        if part not in ("all", "workspace", "app", "database"):
            raise ValueError("Unknown backup selection.")
        if part != "all" and (not (root / part).is_dir() or (root / part).is_symlink()):
            raise ValueError("This worker does not have that data directory.")
        destination = (STATE if portable() else STATE.parent) / "backups"
        if destination.is_symlink():
            raise ValueError("The backups directory cannot be a link.")
        destination.mkdir(mode=0o700, exist_ok=True)
        slug = re.sub("[^a-z0-9]+", "-", names(record)["name"].lower()).strip("-") or "worker"
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        path = destination / f"{slug}-{workspace}-{part}-{stamp}-{secrets.token_hex(3)}.tar.gz"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream, tarfile.open(fileobj=stream, mode="w:gz", dereference=False) as archive:
                source = root if part == "all" else root / part
                archive.add(source, arcname=source.relative_to(STATE).as_posix())
                if part == "all":
                    for ext in (".json", ".names", ".paused", ".stopped", ".policy"):
                        item = state_file(workspace).with_suffix(ext)
                        if item.exists():
                            archive.add(item, arcname=item.name, recursive=False)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return path


def stop(workspace: str, *, agent=False):
    with exclusive_record(workspace):
        if agent:
            check_unpaused(workspace)
        record = load(workspace)
        if not is_stopped(workspace):
            compose(record, "stop")
            state_file(workspace).with_suffix(".stopped").touch(mode=0o600)
        return describe(record)


def resume(workspace: str, *, agent=False):
    with exclusive_record(workspace):
        if agent:
            check_unpaused(workspace)
        record = load(workspace)
        if record.get("storage") == 1:
            storage_paths(record)
            # Never replace an existing writable layer. Recover missing containers
            # from the project's original credentials and durable data.
            compose(record, "up", "-d", "--no-recreate")
        elif record.get("proxy"):
            compose(record, "start")
        else:
            # First-generation projects have no proxy and use an older Compose file.
            # Start only their actual containers without applying the new definition.
            ids = compose(record, "ps", "--all", "--quiet").splitlines()
            if not ids or not all(re.fullmatch("[0-9a-f]{12,64}", cid) for cid in ids):
                raise RuntimeError("Cannot find the original containers for this legacy worker.")
            result = subprocess.run(["docker", "start", *ids], capture_output=True, timeout=120)
            if result.returncode:
                raise RuntimeError("Docker could not resume the original worker containers.")
        url(record)
        state_file(workspace).with_suffix(".stopped").unlink(missing_ok=True)
        return describe(record)


@asynccontextmanager
async def worker_session(workspace: str):
    require_running(workspace)
    record = load(workspace)
    base = await asyncio.to_thread(url, record)
    async with httpx.AsyncClient(auth=("worker", record["password"]),
                                 trust_env=False, timeout=90) as client:
        # AIO may still be booting when Compose returns.
        for attempt in range(45):
            try:
                response = await client.get(base + "/v1/shell/sessions", timeout=3)
                if response.status_code == 200:
                    break
                if response.status_code in (401, 403, 404):
                    response.raise_for_status()
            except httpx.TransportError:
                pass
            if attempt == 44:
                raise RuntimeError("AIO did not become ready. Check the worker and view container logs.")
            await asyncio.sleep(1)
        async with streamable_http_client(base + "/mcp", http_client=client) as (r, w, _):
            async with ClientSession(r, w) as session:
                await session.initialize()
                yield session


@server.tool()
def app_templates() -> list[str]:
    """List installed template IDs, including custom starters. Pass the exact ID to worker_start.
    modern-web includes React, FastAPI and PostgreSQL. internal-tools adds cache and a job queue."""
    return templates()


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def worker_list() -> list[dict]:
    """Find a worker by name or app_name. Pass its id as workspace. Ask if the app matches several.
    Resume a stopped worker before use. Save files to /workspace on persistent workers.
    internet reports web access. expires is null until revoked, a Unix time for a timed grant,
    0 when off, or -1 for older offline-only workers.
    Prefer the ID the user selected. For external browsing, ask them to grant internet in Workers.
    """
    items = []
    for f in STATE.glob("*.json"):
        if re.fullmatch("[0-9a-f]{24}", f.stem):
            try:
                items.append((f.stat().st_mtime_ns, describe(load(f.stem))))
            except (OSError, ValueError):
                pass
    return [row for _, row in sorted(items, key=lambda item: (item[1]["expires"] == -1, -item[0]))]


@server.tool()
async def worker_start(template: str = "guestbook", app_port: int | None = None) -> dict[str, str]:
    """Launch an isolated project. Use modern-web for React + FastAPI + PostgreSQL, internal-tools for compiled releases, Valkey caching and a PostgreSQL job queue.
    Omit app_port to use the template's internal default.
    """
    return await asyncio.to_thread(start, template, app_port)


@server.tool()
async def worker_tools(workspace: str, search: str = "") -> list[dict]:
    """Discover worker tool names. Pass a substring such as navigate, click or bash for input schemas."""
    async with worker_session(workspace) as session:
        tools = (await session.list_tools()).tools
        return [{"name": t.name, **({"input": t.inputSchema} if search else {})}
                for t in tools if search.lower() in t.name.lower()]


@server.tool(structured_output=False)
async def worker_call(workspace: str, tool: str, arguments: dict[str, Any]) -> CallToolResult:
    """Control Chromium in the user's Workers panel, or run a worker shell tool. Use worker_tools for input schemas.
    For example browser_navigate with {"url":"http://app.test:8000/"} then browser_get_text with {}.
    """
    check_agent(workspace)
    async with worker_session(workspace) as session:
        check_agent(workspace)
        return await session.call_tool(tool, arguments)


@server.tool(structured_output=False)
async def worker_browser(
        workspace: str,
        action: Literal["open_app", "navigate", "text", "elements", "click", "fill", "screenshot"],
        url: str = "", index: int = -1, value: str = "") -> CallToolResult:
    """Use the SAME Chromium tab shown in Workers and Browser > Worker apps.
    Use worker_list to pick the ID. open_app visits its local app. For external URLs ask
    the user to turn on internet access first. Get elements before filling or clicking
    by index. Read text or screenshot to verify. Do not handle other workers by default.
    """
    record = load(workspace)
    arguments = {}
    if action == "open_app":
        url = describe(record)["app_url"]
        action = "navigate"
    if action == "navigate":
        target = urlsplit(url)
        if target.scheme not in ("http", "https") or not target.hostname:
            raise ValueError("An HTTP or HTTPS URL is required")
        arguments["url"] = url
    if action in ("click", "fill"):
        if index < 0:
            raise ValueError("Call elements first and provide the target index")
        arguments["index"] = index
        if action == "fill":
            arguments.update(value=value, clear=True)
    methods = {"navigate": "browser_navigate", "text": "browser_get_text",
               "elements": "browser_get_clickable_elements", "click": "browser_click",
               "fill": "browser_form_input_fill", "screenshot": "browser_screenshot"}
    return await worker_call(workspace, methods[action], arguments)


@server.tool()
async def worker_stop(workspace: str) -> str:
    """Stop containers to save resources and keep files. Unsaved work and legacy in-memory notes are lost."""
    await asyncio.to_thread(stop, workspace, agent=True)
    return "Stopped. Use worker_resume to start this worker again."


@server.tool()
async def worker_resume(workspace: str) -> dict:
    """Resume a stopped worker with its previous files and operator-approved network settings."""
    return await asyncio.to_thread(resume, workspace, agent=True)


def show(workspace: str) -> None:
    record = load(workspace)
    labels = names(record)
    heading = f"{workspace}  {labels['name']}  {labels['app_name']} ({record['template']})"
    if is_stopped(workspace):
        print(f"{heading}  Stopped")
        return
    if portable():
        print(f"{heading}  {routes.origin()}/_workers/?id={workspace}")
        return
    try:
        address = url(record)
    except RuntimeError as error:
        print(f"{workspace}  {error}")
        return
    print(f"{heading}  {address}/")
    print(f"  Login: worker   Password: {record['password']}")
    print(f"  Inside the worker: http://app.test:{record['app_port']}/")
    if "SSH_CONNECTION" in os.environ:
        port = address.rsplit(":", 1)[1]
        print(f"  From your own computer: ssh -N -L 127.0.0.1:{port}:127.0.0.1:{port} USER@SERVER")


async def open_app(project: dict) -> None:
    """Bring up the application for a human launching a worker from the CLI."""
    try:
        result = await worker_call(project["workspace"], "browser_navigate",
                                   {"url": project["app_in_browser"]})
        if not result.isError:
            print("Sent the app URL to the worker browser.")
            return
    except Exception as error:
        print(f"Browser startup returned {type(error).__name__}.", file=sys.stderr)
    print("The project is still running. Open the app URL in the worker browser once it is ready.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("mcp", help="serve MCP over stdio")
    commands.add_parser("client-config", help="print MCP client JSON for this Python environment")
    commands.add_parser("list", help="print viewer URLs and passwords locally")
    commands.add_parser("approval-code", help="show the operator-only internet approval code")
    internet = commands.add_parser("internet", help="switch public web access on or off")
    internet.add_argument("workspace")
    internet.add_argument("setting", metavar="on|off|MINUTES")
    commands.add_parser("stop", help="stop worker processes and keep files").add_argument("workspace")
    commands.add_parser("resume", help="restart a stopped worker").add_argument("workspace")
    commands.add_parser("delete", help="permanently remove the worker and its data").add_argument("workspace")
    commands.add_parser("storage", help="show worker names, IDs and persistent data locations")
    commands.add_parser("app-passwords", help="show the initial passwords of previously published apps")
    commands.add_parser("templates", help="list installed templates and their bases")
    for verb in ("check-template", "install-template"):
        commands.add_parser(verb).add_argument("directory", type=Path)
    for action in ("publish", "unpublish", "deploy"):
        commands.add_parser(action).add_argument("workspace")
    commands.add_parser("lan-apps", help="configure local HTTPS access").add_argument("network")
    export = commands.add_parser("backup", help="back up a stopped worker to the private backups directory")
    export.add_argument("workspace")
    export.add_argument("part", nargs="?", default="all", choices=["all", "workspace", "app", "database"])
    for name in ("start", "pull", "check"):
        command = commands.add_parser(name)
        command.add_argument("template", nargs="?", default="guestbook", choices=templates())
        if name == "start":
            command.add_argument("--port", type=int)
    args = parser.parse_args()
    if args.action == "mcp":
        server.run(transport="stdio")
    elif args.action == "approval-code":
        print(approval_code())
    elif args.action == "internet":
        setting = args.setting.lower()
        if setting == "off":
            setting = 0
        elif setting.isdecimal():
            setting = int(setting)
        expiry = set_internet(args.workspace, setting)
        if expiry is None:
            print("Internet on until switched off or the worker is deleted.")
        else:
            print("Allowed until " + time.ctime(expiry) if expiry else "Offline")
    elif args.action == "client-config":
        settings = {"command": sys.executable, "args": [str(ROOT / "workers.py"), "mcp"]}
        print(json.dumps({"mcpServers": {"agent-workers": settings}}, indent=2))
    elif args.action == "list":
        for file in sorted(STATE.glob("*.json")):
            show(file.stem)
    elif args.action == "start":
        print("Starting containers. The first launch pulls several GB of images.", flush=True)
        project = start(args.template, args.port)
        show(project["workspace"])
        asyncio.run(open_app(project))
    elif args.action == "stop":
        stop(args.workspace)
        print(f"Stopped worker {args.workspace}. Resume with worker resume {args.workspace}")
    elif args.action == "resume":
        resume(args.workspace)
        show(args.workspace)
    elif args.action == "storage":
        for item in worker_list():
            path = data_dir(item["id"]) if item["persistent"] else "Legacy container storage"
            print(f"{item['name']} · {item['app_name']}  {item['id']}  {path}")
    elif args.action == "app-passwords":
        initial_passwords()
    elif args.action == "templates":
        extensions = template_store.extensions(ROOT)
        for name in templates():
            ext = extensions.get(name)
            print(f"{name}  {ext.title}  (extends {ext.extends})  {ext.description}" if ext else name)
    elif args.action in ("check-template", "install-template"):
        if args.action == "check-template":
            ext = template_store.validate(args.directory.absolute())
            print(f"Valid template {ext.id} extends {ext.extends}.")
        else:
            ext = template_store.install(ROOT, args.directory.absolute())
            print(f"Installed {ext.id}. Choose {ext.title} in Workers or run ./worker start {ext.id}.")
    elif args.action == "deploy":
        deploy(args.workspace)
        print("Release deployed.")
    elif args.action in ("publish", "unpublish"):
        result = publish(args.workspace, args.action == "publish")
        print(result["standalone_url"] or "Standalone link disabled.")
    elif args.action == "lan-apps":
        import lan_apps
        lan_apps.prepare(STATE, args.network)
    elif args.action == "backup":
        print(backup(args.workspace, args.part))
    elif args.action == "delete":
        delete(args.workspace)
        print(f"Deleted worker {args.workspace}.")
    elif args.action == "pull":
        print("Caching container images. The first download can take several minutes.", flush=True)
        pull(args.template)
        print("Images cached.")
    elif args.action == "check":
        compose(new_record(args.template, None), "config", "--quiet")
        print("Compose configuration is valid.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        sys.exit(str(error))
