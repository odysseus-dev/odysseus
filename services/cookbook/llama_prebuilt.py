"""Install llama.cpp's official ``llama-server`` instead of compiling it.

Runs on the machine that will serve the model, which may be reached over SSH, so
it uses only the standard library and works from ``python3 -``. The Cookbook
runner embeds this file as it is.

Exit status 0 means ``~/bin/llama-server`` is ready. Anything else means the
caller should build from source, and the reason has been printed.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

# Builds are attached to prerelease tags such as b13665, which GitHub's
# "latest release" endpoint skips.
RELEASES_URL = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10"
DOWNLOAD_PREFIX = "https://github.com/ggml-org/llama.cpp/releases/download/"
ARCHITECTURES = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
COMPLETE = ".complete"
# What --list-devices prints when a GPU build can really use the GPU.
DEVICE_PREFIX = {"cuda": "CUDA", "vulkan": "Vulkan"}


def say(message: str) -> None:
    print(f"[odysseus] {message}", flush=True)


def choose_files(releases: list, variant: str, arch: str) -> list:
    """The files to unpack together for the newest release that has all of them.

    CUDA 12 comes first because it runs on every supported card and older drivers.
    CUDA 13 dropped Maxwell, Pascal and Volta.
    """
    names = {
        "cuda": [r"cuda-12[.\d]*", r"cuda-[.\d]+"],
        "vulkan": ["vulkan"],
        "cpu": [""],
    }[variant]
    for name in names:
        middle = f"-{name}" if name else ""
        wanted = re.compile(rf"llama-b\d+-bin-ubuntu{middle}-{arch}\.tar\.gz")
        for release in releases:
            assets = {asset.get("name"): asset for asset in release.get("assets") or []}
            match = next((key for key in sorted(assets, key=str) if key and wanted.fullmatch(key)), None)
            if match is None:
                continue
            if variant != "cuda":
                return [assets[match]]
            # The CUDA libraries are a separate file, uploaded a little later.
            runtime = assets.get(f"cudart-{match}")
            if runtime:
                return [assets[match], runtime]
    return []


def variants_for_this_machine() -> list:
    if glob.glob("/dev/nvidia[0-9]*") or "GPU " in output_of(["nvidia-smi", "-L"]):
        return ["cuda", "vulkan"]
    if glob.glob("/dev/dri/renderD*") and has_vulkan_loader():
        return ["vulkan", "cpu"]
    return ["cpu"]


def has_vulkan_loader() -> bool:
    return "libvulkan.so.1" in output_of(["ldconfig", "-p"]) or bool(glob.glob("/usr/lib*/**/libvulkan.so.1"))


def output_of(command: list, timeout: int = 60) -> str:
    """Combined output of a command, or an empty string if it fails."""
    try:
        done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else ""


def works(server: str, variant: str) -> bool:
    """Whether the build starts here and, for a GPU build, sees a GPU."""
    if not output_of([server, "--version"]):
        say("This build does not start here. It needs a newer Linux (glibc 2.38 or later).")
        return False
    prefix = DEVICE_PREFIX.get(variant)
    if prefix and not re.search(rf"\b{prefix}\d+", output_of([server, "--list-devices"])):
        say(f"The {variant} build starts but finds no usable GPU.")
        return False
    return True


def download(asset: dict, folder: str) -> str:
    """Fetch one release file and check it against the digest GitHub publishes."""
    name, url, digest = asset["name"], asset["browser_download_url"], str(asset.get("digest") or "")
    if not url.startswith(DOWNLOAD_PREFIX) or not digest.startswith("sha256:"):
        raise ValueError(f"{name} has no trusted address and checksum")
    path = os.path.join(folder, os.path.basename(name))
    checksum, received, shown = hashlib.sha256(), 0, time.monotonic()
    size = int(asset.get("size") or 0)
    say(f"Downloading {name} ({size // 1_000_000} MB)")
    with urllib.request.urlopen(url, timeout=60) as response, open(path, "wb") as target:
        while True:
            block = response.read(1 << 20)
            if not block:
                break
            target.write(block)
            checksum.update(block)
            received += len(block)
            if time.monotonic() - shown > 5 and size:
                shown = time.monotonic()
                say(f"  {received * 100 // size}%")
    if checksum.hexdigest() != digest[len("sha256:"):]:
        raise ValueError(f"{name} does not match its published checksum")
    return path


def unpack(archive: str, folder: str) -> None:
    """Put the files of an archive directly in ``folder``, without its top directory."""
    with tarfile.open(archive) as bundle:
        for member in bundle:
            name = os.path.basename(member.name)
            target = os.path.join(folder, name)
            if member.issym() and os.path.basename(member.linkname) == member.linkname:
                os.symlink(member.linkname, target)
            elif member.isfile() and name:
                with bundle.extractfile(member) as source, open(target, "xb") as copy:
                    shutil.copyfileobj(source, copy)
                os.chmod(target, 0o755 if member.mode & 0o100 else 0o644)


def link(server: str, home: str) -> None:
    """Point ``~/bin/llama-server`` at the build."""
    os.makedirs(os.path.join(home, "bin"), exist_ok=True)
    target = os.path.join(home, "bin", "llama-server")
    temporary = f"{target}.{os.getpid()}"
    os.symlink(server, temporary)
    os.replace(temporary, target)
    # Written by earlier versions. The library path in it would now take
    # precedence over the libraries that belong to this build.
    try:
        os.remove(os.path.join(home, ".config", "odysseus-llama-cpp-env"))
    except FileNotFoundError:
        pass


def install(variant: str, arch: str, releases: list, root: str) -> str | None:
    """Download, check and move one build into place. Returns its ``llama-server``."""
    files = choose_files(releases, variant, arch)
    if not files:
        say(f"llama.cpp publishes no {variant} build for {arch}.")
        return None
    final = os.path.join(root, variant)
    needed = sum(int(asset.get("size") or 0) for asset in files) * 3
    if shutil.disk_usage(root).free < needed:
        say(f"Not enough disk space for the {variant} build: {needed // 1_000_000} MB needed in {root}.")
        return None
    staging = tempfile.mkdtemp(prefix=".new-", dir=root)
    try:
        build = os.path.join(staging, "build")
        os.mkdir(build)
        for asset in files:
            archive = download(asset, staging)
            unpack(archive, build)
            os.remove(archive)
        if not works(os.path.join(build, "llama-server"), variant):
            return None
        with open(os.path.join(build, COMPLETE), "w", encoding="utf-8") as marker:
            marker.write(files[0]["name"] + "\n")
        # Another launch may have finished first. Its build is just as good.
        if not os.path.exists(os.path.join(final, COMPLETE)):
            shutil.rmtree(final, ignore_errors=True)
            os.rename(build, final)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return os.path.join(final, "llama-server")


def has_rocm_compiler() -> bool:
    """ROCm's runtime alone also creates /opt/rocm, but cannot compile anything."""
    roots = ("/opt/rocm", os.environ.get("ROCM_PATH"), os.environ.get("HIP_PATH"))
    return bool(shutil.which("hipconfig")) or any(
        os.access(os.path.join(root, "bin", "hipconfig"), os.X_OK) for root in roots if root)


def main(home: str | None = None) -> int:
    home = home or os.path.expanduser("~")
    arch = ARCHITECTURES.get(platform.machine().lower())
    if platform.system() != "Linux" or arch is None:
        say(f"llama.cpp publishes no build for {platform.system()} {platform.machine()}.")
        return 1
    if has_rocm_compiler():
        say("ROCm is installed, so llama-server will be compiled for it.")
        return 1

    # Kept under ~/.local, which the Docker setup stores outside the container.
    root = os.path.join(home, ".local", "share", "odysseus", "llama-cpp")
    os.makedirs(root, exist_ok=True)
    variants = variants_for_this_machine()
    for variant in variants:
        server = os.path.join(root, variant, "llama-server")
        if os.path.exists(os.path.join(root, variant, COMPLETE)) and works(server, variant):
            link(server, home)
            say(f"Using the llama.cpp build installed earlier: {server}")
            return 0

    request = urllib.request.Request(RELEASES_URL, headers={"Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        releases = json.load(response)
    for variant in variants:
        server = install(variant, arch, releases, root)
        if server:
            link(server, home)
            say(f"Installed the official llama.cpp build: {server}")
            return 0
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # noqa: BLE001 - any failure falls back to compiling
        say(f"Could not install the official llama.cpp build: {error}")
        sys.exit(1)
