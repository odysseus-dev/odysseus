"""Observe the argv bash builds from a Cookbook serve command.

The serve runner hands the validated command to bash with `eval`. These helpers
run the same `eval` with each allowlisted serve binary replaced by a shell
function that prints its arguments, so a test can compare what two command
strings would execute without launching a model server.
"""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest

SERVE_BINARIES = ("vllm", "llama-server", "python", "python3", "node", "npx", "uv", "ollama", "sglang", "lmdeploy")

_STUBS = "".join(
    f'{name}() {{ printf "<%s>" "{name}" "$@"; echo; }}; ' for name in SERVE_BINARIES
)


def bash_argv(cmd: str, *, home: str = "/home/odysseus-test", model_file: str = "/models/model.gguf") -> str:
    """Return each stubbed invocation's argv as `<name><arg>...` lines.

    Output also carries stderr and the exit status, so a command that bash
    would run in place of a stub shows up in the comparison. Skips the calling
    test on Windows or when bash is unavailable. Only pass commands whose other effects are
    harmless: anything besides the stubs runs for real with the default PATH.
    """
    # Windows runs serve commands through PowerShell, and a bare `bash` there
    # is usually the WSL launcher, which cannot see this process's paths.
    if os.name == "nt":
        pytest.skip("the bash serve runner is POSIX only")
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is required to observe serve argv")
    env = {"HOME": home, "MODEL_FILE": model_file, "PATH": os.defpath, "LC_ALL": "C"}
    proc = subprocess.run(
        [bash, "-c", _STUBS + 'eval "$1"', "serve-argv", cmd],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.stdout + proc.stderr + f"[exit {proc.returncode}]"
