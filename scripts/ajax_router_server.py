#!/usr/bin/env python3
"""Install (first run only) and start the Ajax Router: the small model that picks tools for Ajax.

    python3 scripts/ajax_router_server.py --adapters <folder with ajax-router and ajax-think-router> --port 8765

The router is two adapters on the open source decision model "Jeff". Both the server code and the base model are
pinned: the adapters only work on the exact base weights they were trained on, and newer releases replaced them.
Needs git. A missing or old uv (0.12.19 is needed) is replaced by a private copy, the installed one stays as it is.
"""
import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

SERVER_REPO = "https://github.com/firelex/jeff"
SERVER_COMMIT = "3720e7c66d73b79a6e90189f3d5b0d6ecf03ddc0"
BASE_REPO = "mstrasser/jeff-base"
BASE_COMMIT = "3cf045d8a52dc3ac2c6d0c842071235984d5fdf5"  # v1.3
ADAPTERS = ("ajax-router", "ajax-think-router")
MIN_UV = (0, 12, 19)
# PyTorch in the server's lock file has no build for Python 3.15. uv downloads a Python when none fits.
PYTHON = ">=3.12,<3.15"
WINDOWS = os.name == "nt"
AMD_TORCH = ("torch==2.14.0+rocm7.2", "torchvision==0.29.0+rocm7.2")  # the versions the server pins, built for AMD


def fail(message):
    sys.exit(f"ERROR: {message}")


def program(venv, name):
    return venv / ("Scripts" if WINDOWS else "bin") / (f"{name}.exe" if WINDOWS else name)


def run(*cmd, cwd=None):
    print("+", " ".join(map(str, cmd)), flush=True)
    if subprocess.run([str(c) for c in cmd], cwd=cwd).returncode:
        fail(f"{cmd[0]} failed, see the lines above.")


def uv_is_new_enough(text):
    found = re.search(r"(\d+)\.(\d+)\.(\d+)", text)
    return bool(found) and tuple(map(int, found.groups())) >= MIN_UV


def find_adapters(folder):
    """The folder itself, or an error naming what is missing."""
    folder = Path(folder).expanduser().resolve()
    if not (folder / ADAPTERS[0] / "adapter_model.safetensors").is_file():
        fail(f"{folder} does not contain {ADAPTERS[0]}/adapter_model.safetensors.")
    return folder


def find_uv(home):
    """The installed uv, or a private copy when it is missing or too old."""
    private = program(home / "tools", "uv")
    for uv in (shutil.which("uv"), private):
        if uv and Path(uv).is_file() and uv_is_new_enough(
                subprocess.run([str(uv), "--version"], capture_output=True, text=True).stdout):
            return uv
    run(sys.executable, "-m", "venv", home / "tools")
    run(program(home / "tools", "python"), "-m", "pip", "install", "--quiet", "--upgrade",
        "uv>=" + ".".join(map(str, MIN_UV)))
    return private


def has_amd_gpu():
    """An AMD card with its ROCm driver, and no NVIDIA card."""
    return (platform.system() == "Linux" and platform.machine() == "x86_64"
            and not shutil.which("nvidia-smi") and os.access("/dev/kfd", os.R_OK | os.W_OK))


def nvidia_packages(lock):
    """The default PyTorch in the server's lock file and the NVIDIA libraries it brings along."""
    return re.findall(r'^name = "(torch|torchvision|triton|nvidia-[\w-]+|cuda-[\w-]+)"$', lock, re.MULTILINE)


def install(home):
    if not shutil.which("git"):
        fail("git is not installed.")
    uv = find_uv(home)
    code, base = home / f"server-{SERVER_COMMIT[:8]}", home / f"base-{BASE_COMMIT[:8]}"
    if not (code / ".git").is_dir():
        run("git", "clone", "--quiet", SERVER_REPO, code)
    run("git", "checkout", "--quiet", SERVER_COMMIT, cwd=code)
    extras = ["--extra", "lora"]
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        extras += ["--extra", "mac"]
    elif shutil.which("nvidia-smi"):
        extras += ["--extra", "cuda"]
    # The model's engine installs at the same time and shares large downloads; uv gives up on the other after 5 minutes.
    os.environ.setdefault("UV_LOCK_TIMEOUT", "7200")
    amd = has_amd_gpu()
    if amd:  # the lock file only has the NVIDIA build, and a plain sync would put it back on every start
        extras += ["--inexact"]
        for package in nvidia_packages((code / "uv.lock").read_text(encoding="utf-8")):
            extras += ["--no-install-package", package]
    run(uv, "sync", "--python", PYTHON, "--no-default-groups", *extras, cwd=code)
    if amd:
        run(uv, "pip", "install", "--python", program(code / ".venv", "python"), "--torch-backend", "rocm7.2",
            *AMD_TORCH, cwd=code)
    # Quick when complete, and it finishes a download that was cut off.
    run(program(code / ".venv", "hf"), "download", BASE_REPO, "--revision", BASE_COMMIT, "--local-dir", base)
    return code, base


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--adapters", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--home", default="~/.local/share/odysseus/ajax-router")
    args = parser.parse_args()
    adapters = find_adapters(args.adapters)
    home = Path(args.home).expanduser()
    home.mkdir(parents=True, exist_ok=True)
    code, base = install(home)
    # Only the router's own adapters: the server would load everything else in that folder too.
    links = home / "adapters"
    links.mkdir(exist_ok=True)
    for name in ADAPTERS:
        link = links / name
        if WINDOWS:  # links need extra rights there
            if (adapters / name).is_dir():
                shutil.copytree(adapters / name, link, dirs_exist_ok=True)
            continue
        if link.is_symlink():
            link.unlink()
        if (adapters / name).is_dir() and not link.exists():
            link.symlink_to(adapters / name)
    env = {**os.environ, "JEFF_CHECKPOINT": str(base), "JEFF_ADAPTERS": str(links),
           "JEFF_HOST": args.host, "PORT": str(args.port)}
    env.setdefault("JEFF_QUEUE_MS", "3000")
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        env.setdefault("JEFF_BACKEND", "mlx")  # the default runs on the CPU: 6 seconds per decision instead of a fraction
    print(f"Starting the Ajax Router on http://{args.host}:{args.port}", flush=True)
    server = str(program(code / ".venv", "jeff-serve"))
    os.chdir(code)
    if WINDOWS:  # exec would detach it from the process Cookbook stops
        sys.exit(subprocess.run([server], env=env).returncode)
    os.execve(server, [server], env)


if __name__ == "__main__":
    main()
