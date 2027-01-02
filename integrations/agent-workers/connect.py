"""Connect a local Odysseus installation to Agent Workers through a Unix socket."""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys


ROOT = Path(__file__).resolve().parent
UNITS = Path("/etc/systemd/system")
SOCKET = "agent-workers-mcp.socket"
SERVICE = "agent-workers-mcp@.service"
MARKER = "# Managed by Agent Workers connect\n"
RELAY = "relay.py"
NATIVE = Path("/var/lib/agent-workers-odysseus")
CONTAINER = Path("/app/data/.agent-workers")


def run(*argv):
    result = subprocess.run(argv, text=True, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"{argv[0]} failed")
    return result.stdout.strip()


def detect_container():
    rows = run("docker", "ps", "--format",
               '{{.Names}}\t{{.Image}}\t{{.Label "com.docker.compose.service"}}')
    matches = []
    for row in rows.splitlines():
        name, image, service = (row.split("\t") + ["", ""])[:3]
        repo = image.split("@")[0].split("/")[-1].split(":")[0]
        if service == "odysseus" or repo == "odysseus" or name == "odysseus":
            matches.append(name)
    if len(matches) != 1:
        raise ValueError(f"Found {len(matches)} Odysseus containers. "
                         "Use --container NAME or --native USER.")
    return matches[0]


def docker_target(name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
        raise ValueError("Invalid Docker container name or ID")
    raw = run("docker", "inspect", "--type", "container", "--format",
              "{{.State.Pid}}\t{{json .Mounts}}", name)
    pid, mounts = raw.split("\t", 1)
    if not pid.isdecimal() or int(pid) <= 0:
        raise ValueError("Start the Odysseus container before connecting.")
    data = [m for m in json.loads(mounts) if m.get("Destination") == "/app/data"
            and m.get("Type") in ("bind", "volume") and m.get("RW")]
    if len(data) != 1 or not data[0].get("Source"):
        raise ValueError("Expected an existing writable Docker mount at /app/data.")
    source = Path(data[0]["Source"])
    proc = Path("/proc") / pid
    # Check the live Linux mount and read the host-visible filesystem UID.
    # docker exec can report root even after Odysseus has switched users.
    if not source.is_absolute() or not source.samefile(proc / "root/app/data"):
        raise ValueError("Odysseus must be running on this Docker host.")
    line = next(s for s in (proc / "status").read_text().splitlines() if s.startswith("Uid:"))
    uid = int(line.split()[4])
    if uid == 0:
        # Some deployments put a root init process above the application.
        rows = run("docker", "top", name, "-eo", "uid,comm").splitlines()
        owners = {int(fields[0]) for row in rows if len(fields := row.split()) == 2
                  and fields[0].isdecimal() and fields[1] == "uvicorn"}
        if len(owners) > 1:
            raise ValueError("Multiple uvicorn owners found in the Odysseus container.")
        if owners:
            uid = owners.pop()
    return source / CONTAINER.name, uid


def safe_path(path):
    # These values go into systemd directives. Exclude escapes and specifiers.
    if not re.fullmatch(r"/[a-zA-Z0-9_./@+-]+", str(path)) or ".." in path.parts:
        raise ValueError(f"Use a simple absolute Linux path without spaces or substitutions: {path!r}")
    return str(path)


def unit_contents(directory, uid, root=ROOT):
    address = safe_path(directory / "mcp.sock")
    if len(os.fsencode(address)) > 107:
        raise ValueError("Unix socket path exceeds 107 bytes. Use a shorter /app/data mount path.")
    if type(uid) is not int or not 0 <= uid < 2**32 - 1:
        raise ValueError("Invalid Odysseus UID")
    return {
        SOCKET: MARKER + f"""[Unit]
Description=Agent Workers local MCP socket

[Socket]
ListenStream={address}
Accept=yes
SocketUser={uid}
SocketMode=0600
MaxConnections=8
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
""",
        SERVICE: MARKER + f"""[Unit]
Description=Agent Workers MCP session
PartOf={SOCKET}
CollectMode=inactive-or-failed

[Service]
ExecStart={safe_path(root / 'worker')} mcp
StandardInput=socket
StandardOutput=socket
StandardError=journal
NoNewPrivileges=yes
PrivateTmp=yes
UMask=0077
""",
    }


def require_trusted(info, path):
    if info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError(f"Root must own {path} with no group or other write access. "
                         "Use a root-owned installation directory and trusted parent directories.")


def service_path(root):
    path = safe_path(root)
    # PrivateTmp and ProtectHome hide these trees inside service namespaces.
    if any(path == d or path.startswith(d + "/") for d in
           ("/home", "/root", "/run/user", "/tmp", "/var/tmp")):
        raise ValueError("Install system services outside home and temporary directories.")
    return path


def check_service_install(root, *files):
    if sys.platform != "linux" or os.geteuid() != 0 or not Path("/run/systemd/system").is_dir():
        raise ValueError("Run this command as root on a Linux host with systemd.")
    service_path(root)
    for path in (*root.parents, root, root / "worker", root / ".venv", *(root / f for f in files)):
        require_trusted(path.lstat(), path)


def open_directory(path, *, create=False):
    """Walk without following links, keeping an fd open for subsequent writes."""
    safe_path(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for i, part in enumerate(path.parts[1:], 1):
            made = False
            if create and i == len(path.parts) - 1:
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                    made = True
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if made:
                os.fchmod(fd, 0o755)  # the worker wrapper sets umask 077
        require_trusted(os.fstat(fd), path)
        return fd
    except BaseException:
        os.close(fd)
        raise


def existing(fd, name, marker):
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Refusing to replace a link or special file at {name}")
    require_trusted(info, name)
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), encoding="utf-8") as f:
        text = f.read()
    if not text.startswith(marker):
        raise ValueError(f"Refusing to replace an unmanaged {name}")
    return text


def write_managed(fd, name, text):
    tmp = ".tmp-" + secrets.token_hex(12)
    raw = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
    try:
        with os.fdopen(raw, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
        os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
    except BaseException:
        os.unlink(tmp, dir_fd=fd)
        raise


def install(units_fd, old, directory, uid):
    contents = unit_contents(directory, uid)
    relay = (ROOT / RELAY).read_text(encoding="utf-8")
    fd = open_directory(directory, create=True)
    try:
        try:
            info = os.stat("mcp.sock", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(info.st_mode) or not old[SOCKET]:
                raise ValueError("Refusing to replace an unexpected mcp.sock")
        if existing(fd, RELAY, "# Agent Workers stdio relay\n") != relay:
            write_managed(fd, RELAY, relay)
    finally:
        os.close(fd)

    if old != contents:
        if old[SOCKET]:
            run("systemctl", "stop", SOCKET)
        for name in (SERVICE, SOCKET):
            write_managed(units_fd, name, contents[name])
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", SOCKET)
    run("systemctl", "is-active", "--quiet", SOCKET)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--container", metavar="NAME", help="running Odysseus container")
    group.add_argument("--native", nargs="?", const="", metavar="USER",
                       help="native Odysseus service account (default sudo caller)")
    group.add_argument("--disconnect", action="store_true", help="disable and remove managed systemd units")
    args = parser.parse_args()
    if sys.platform != "linux" or os.geteuid() != 0 or not Path("/run/systemd/system").is_dir():
        raise ValueError("Run sudo ./worker connect on the Linux systemd host.")

    fd = open_directory(UNITS)
    try:
        old = {name: existing(fd, name, MARKER) for name in (SOCKET, SERVICE)}
        if args.disconnect:
            if old[SOCKET]:
                run("systemctl", "disable", "--now", SOCKET)
            for name, text in old.items():
                if text:
                    os.unlink(name, dir_fd=fd)
            run("systemctl", "daemon-reload")
            print("Disconnected. Remove the MCP entry in Odysseus. The inert relay.py remains.")
            return

        # A system service must never run a checkout writable by another user.
        check_service_install(ROOT, "workers.py", "compose.yaml", "apps")

        if args.native is not None:
            import pwd
            user = args.native or os.environ.get("SUDO_USER", "root")
            try:
                uid = pwd.getpwnam(user).pw_uid
            except KeyError:
                raise ValueError(f"Unknown Odysseus service user {user!r}") from None
            directory = client = NATIVE
        else:
            name = args.container or detect_container()
            directory, uid = docker_target(name)
            client = CONTAINER
            print(f"Using Docker container {name} with data mount {directory.parent}")
        install(fd, old, directory, uid)
    finally:
        os.close(fd)
    print(f"Socket active for host UID {uid}. Only grant access to a trusted Odysseus instance.")
    print("Odysseus Settings > Integrations > Add MCP Server")
    print("Name       Agent Workers\nTransport  stdio\nCommand    python3")
    print("Args       " + json.dumps(["-I", "-u", str(client / RELAY)]))
    print("Leave Env empty. Save, then check the status is Connected.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        sys.exit(str(exc))
