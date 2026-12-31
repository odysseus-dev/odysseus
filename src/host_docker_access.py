"""Policy checks for explicit host Docker access from a container."""

import os
import re
import stat
from collections.abc import Mapping


HOST_DOCKER_ENV_VAR = "ODYSSEUS_ENABLE_HOST_DOCKER"
HOST_DOCKER_SOCKET_PATH = "/var/run/docker.sock"
DOCKERENV_PATH = "/.dockerenv"
# Podman (and other OCI runtimes) create no /.dockerenv; they mark containers
# with this file and container=podman instead.
CONTAINERENV_PATH = "/run/.containerenv"
CGROUP_PATH = "/proc/1/cgroup"

HOST_DOCKER_ACCESS_HINT = (
    "Local Docker daemon access is disabled inside the Odysseus container; a "
    "Docker CLI alone is not enough. Default Docker Compose intentionally does "
    "not mount the host Docker socket. Raw socket access is high-trust and can "
    "grant broad control over the host Docker daemon. If you accept that risk, "
    "enable docker/host-docker.yml. Remote server Docker workflows over SSH "
    "remain preferred."
)


def running_in_container(
    dockerenv_path: str | None = None,
    cgroup_path: str | None = None,
    *,
    containerenv_path: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    env = os.environ if environ is None else environ
    if (os.path.exists(dockerenv_path or DOCKERENV_PATH)
            or os.path.exists(containerenv_path or CONTAINERENV_PATH)
            or env.get("container", "").strip().lower() == "podman"):
        return True
    # On cgroup v2 hosts /proc/1/cgroup is just "0::/", so this only helps on v1.
    try:
        with open(cgroup_path or CGROUP_PATH, "r", encoding="utf-8") as handle:
            contents = handle.read()
    except OSError:
        return False
    return any(token in contents for token in ("docker", "containerd", "kubepods"))


def container_id(mountinfo_path: str = "/proc/self/mountinfo") -> str:
    """This container's id, or "" when it cannot be told (hostname is not reliable)."""
    try:
        with open(mountinfo_path, "r", encoding="utf-8") as handle:
            match = re.search(r"/containers/(?:overlay-containers/)?([0-9a-f]{64})/", handle.read())
    except OSError:
        return ""
    return match.group(1)[:12] if match else ""


def docker_host_windows_command(container: str, script: str) -> str:
    """Like docker_host_command, in a form both PowerShell and Command Prompt accept."""
    return (
        'powershell -NoProfile -ExecutionPolicy Bypass -Command "& ([scriptblock]::Create('
        f"(docker exec {container} cat /app/docker/{script}.ps1) -join [char]10)) {container}\""
    )


def docker_host_command(container: str, script: str) -> str:
    """Shell command that fetches docker/<script>.sh from the container and runs it on the host.

    Docker Desktop, Colima and rootless Docker each add their own context, and
    the active one may not be the one running Odysseus, so every context is tried.
    """
    fetch = f"docker exec {container} cat /app/docker/{script}.sh"
    run = f'exec sh -c "$s" odysseus {container}'
    return (
        "sh -c 'for c in $(docker context ls -q); do export DOCKER_CONTEXT=$c; "
        f"s=$({fetch} 2>/dev/null) && {run}; done; unset DOCKER_CONTEXT; "
        f'[ "$(uname)" = Linux ] && s=$(sudo {fetch}) && {run}; '
        'echo "Could not find Odysseus in Docker here. Run this on the computer where Odysseus is installed, with Docker running."\''
    )


def on_docker_desktop_for_windows(osrelease_path: str = "/proc/sys/kernel/osrelease") -> bool:
    """Whether the container's kernel is the WSL one, which Docker Desktop uses on Windows."""
    try:
        with open(osrelease_path, "r", encoding="utf-8") as handle:
            return "microsoft" in handle.read().lower()
    except OSError:
        return False


def host_docker_access_enabled(
    socket_path: str = HOST_DOCKER_SOCKET_PATH,
    *,
    environ: Mapping[str, str] | None = None,
) -> bool:
    env = os.environ if environ is None else environ
    if env.get(HOST_DOCKER_ENV_VAR, "").strip().lower() != "true":
        return False
    try:
        mode = os.stat(socket_path).st_mode
    except OSError:
        return False
    return stat.S_ISSOCK(mode)


def local_docker_available(
    *,
    cli_available: bool,
    in_container: bool | None = None,
    environ: Mapping[str, str] | None = None,
    socket_path: str = HOST_DOCKER_SOCKET_PATH,
) -> bool:
    if not cli_available:
        return False
    containerized = running_in_container() if in_container is None else in_container
    if not containerized:
        return True
    return host_docker_access_enabled(socket_path, environ=environ)
