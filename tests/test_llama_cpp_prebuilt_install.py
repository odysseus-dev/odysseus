"""Cookbook installs llama.cpp's own Linux build when one fits, and says so when none does."""
import os
import shutil
import subprocess
import sys
import tarfile

import pytest

from routes.cookbook_helpers import _LLAMA_CPP_PREBUILT

pytestmark = pytest.mark.skipif(sys.platform != "linux" or os.uname().machine != "x86_64" or shutil.which("bash") is None, reason="Linux x86-64 only")
FILES = "https://files.test/b9"


def _install(tmp_path, *, server="exit 0", nvidia=False, files=("llama-b9-bin-ubuntu-x64", "llama-b9-bin-ubuntu-arm64")):
    web, tools, home = tmp_path / "web", tmp_path / "tools", tmp_path / "home"
    for folder in (web, tools, home):
        folder.mkdir()
    program = tmp_path / "llama-server"
    program.write_text(f"#!/bin/sh\necho CUDA0\n{server}\n")
    for name in files:
        with tarfile.open(web / f"{name}.tar.gz", "w:gz") as archive:
            archive.add(program, f"llama-b9/{'libcudart.so.12' if name.startswith('cudart') else 'llama-server'}")
    listing = lambda *names: "\n".join(f'"browser_download_url": "{FILES}/{name}"' for name in names) + "\n"
    (web / "latest").write_text(listing("nightly-tag.txt"))
    (web / "nightly-tag.txt").write_text("b9\n")
    (web / "b9").write_text(listing(*(f"{name}.tar.gz" for name in files)))
    fakes = {
        "curl": f'for a; do case "$a" in https:*) u="$a";; archive) o=archive;; esac; done\necho "$u" >> {tmp_path}/asked\nexec cat {web}/"${{u##*/}}" ${{o:+> archive}}'.replace('exec cat', 'if [ -n "$o" ]; then exec cat', 1).replace(' ${o:+> archive}', ' > archive; else exec cat ' + f'{web}/"${{u##*/}}"; fi'),
        "nvidia-smi": 'echo "GPU 0: test"' if nvidia else "exit 1",
        "ls": 'case "$*" in *dri*) exit 1;; esac; exec /bin/ls "$@"',
        "lspci": "exit 0",
    }
    for name, body in fakes.items():
        (tools / name).write_text(f"#!/bin/sh\n{body}\n")
        (tools / name).chmod(0o755)
    run = subprocess.run(
        ["bash", "-c", _LLAMA_CPP_PREBUILT + '\necho "have=$_odysseus_have_prebuilt"; command -v llama-server'],
        env={"HOME": str(home), "PATH": f"{home}/.local/bin:{tools}:/usr/bin:/bin"}, capture_output=True, text=True, timeout=30)
    return run.stdout, (tmp_path / "asked").read_text(), home


def test_the_build_named_by_a_versioned_release_is_installed(tmp_path):
    out, asked, home = _install(tmp_path)
    assert "have=1" in out and str(home / ".local/bin/llama-server") in out, out
    assert "releases/tags/b9" in asked and asked.rstrip().endswith("llama-b9-bin-ubuntu-x64.tar.gz")


def test_an_nvidia_computer_gets_the_nvidia_build_with_its_runtime(tmp_path):
    names = ("llama-b9-bin-ubuntu-x64", "llama-b9-bin-ubuntu-cuda-12.8-x64", "cudart-llama-b9-bin-ubuntu-cuda-12.8-x64")
    out, _, home = _install(tmp_path, nvidia=True, files=names)
    assert "have=1" in out and "cuda-12.8-x64" in out, out
    assert list((home / ".local/share/odysseus/llama-cpp").rglob("libcudart.so.12"))


def test_a_build_that_does_not_start_is_not_kept(tmp_path):
    names = ("llama-b9-bin-ubuntu-cuda-12.8-x64", "cudart-llama-b9-bin-ubuntu-cuda-12.8-x64")
    out, asked, home = _install(tmp_path, nvidia=True, files=names, server="exit 1")
    assert "does not run here" in out and "have=\n" in out, out
    assert "cudart" not in asked
    assert not (home / ".local/bin/llama-server").exists()


def test_no_fitting_build_is_said_plainly(tmp_path):
    out, _, _ = _install(tmp_path, files=("llama-b9-bin-ubuntu-arm64",))
    assert "No ready-made llama.cpp for this computer" in out and "have=\n" in out
