"""Installing llama.cpp's official builds instead of compiling them."""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from routes.cookbook_helpers import (
    _append_llama_cpp_linux_accel_build_lines, _llama_cpp_rebuild_cmd, _parse_serve_phase,
)
from services.cookbook import llama_prebuilt

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="llama.cpp's Linux builds")

# As published for b13665, with other platforms that must never be picked.
PUBLISHED = [
    "cudart-llama-{}-bin-ubuntu-cuda-12.8-x64.tar.gz", "cudart-llama-{}-bin-ubuntu-cuda-13.5-arm64.tar.gz",
    "cudart-llama-{}-bin-ubuntu-cuda-13.5-x64.tar.gz", "cudart-llama-bin-win-cuda-12.4-x64.zip",
    "llama-{}-bin-android-arm64.tar.gz", "llama-{}-bin-linux-arm64-snapdragon.tar.gz", "llama-{}-bin-macos-arm64.tar.gz",
    "llama-{}-bin-ubuntu-26.04-s390x.tar.gz", "llama-{}-bin-ubuntu-arm64.tar.gz",
    "llama-{}-bin-ubuntu-cuda-12.8-x64.tar.gz", "llama-{}-bin-ubuntu-cuda-13.5-arm64.tar.gz",
    "llama-{}-bin-ubuntu-cuda-13.5-x64.tar.gz", "llama-{}-bin-ubuntu-openvino-2026.5.1-x64.tar.gz",
    "llama-{}-bin-ubuntu-sycl-fp16-x64.tar.gz", "llama-{}-bin-ubuntu-vulkan-arm64.tar.gz",
    "llama-{}-bin-ubuntu-vulkan-x64.tar.gz", "llama-{}-bin-ubuntu-x64.tar.gz", "llama-{}-bin-win-cpu-x64.zip",
]


def published(tag, without=()):
    names = [name.format(tag) for name in PUBLISHED]
    return {"tag_name": tag, "assets": [{"name": n} for n in names if not any(w in n for w in without)]}


STABLE = {"tag_name": "v1.2.0", "assets": [{"name": "llama-v1.2.0.tar.gz"}]}


@pytest.mark.parametrize("variant, arch, expected", [
    ("cuda", "x64", ["llama-b2-bin-ubuntu-cuda-12.8-x64.tar.gz", "cudart-llama-b2-bin-ubuntu-cuda-12.8-x64.tar.gz"]),
    ("cuda", "arm64", ["llama-b2-bin-ubuntu-cuda-13.5-arm64.tar.gz", "cudart-llama-b2-bin-ubuntu-cuda-13.5-arm64.tar.gz"]),
    ("vulkan", "x64", ["llama-b2-bin-ubuntu-vulkan-x64.tar.gz"]),
    ("vulkan", "arm64", ["llama-b2-bin-ubuntu-vulkan-arm64.tar.gz"]),
    ("cpu", "x64", ["llama-b2-bin-ubuntu-x64.tar.gz"]),
    ("cpu", "arm64", ["llama-b2-bin-ubuntu-arm64.tar.gz"]),
])
def test_the_newest_matching_files_are_chosen(variant, arch, expected):
    files = llama_prebuilt.choose_files([STABLE, published("b2"), published("b1")], variant, arch)

    assert [asset["name"] for asset in files] == expected


def test_a_cuda_build_is_only_used_with_its_libraries():
    still_uploading = published("b2", without=["cudart"])
    files = llama_prebuilt.choose_files([still_uploading, published("b1")], "cuda", "x64")

    assert [asset["name"][:16] for asset in files] == ["llama-b1-bin-ubu", "cudart-llama-b1-"]
    assert llama_prebuilt.choose_files([still_uploading], "cuda", "x64") == []


def test_cuda_13_is_used_once_cuda_12_is_gone():
    files = llama_prebuilt.choose_files([published("b2", without=["cuda-12"])], "cuda", "x64")

    assert "cuda-13.5-x64" in files[0]["name"]


# ── The generated launch script, against a local copy of the release server ──

SERVER = """#!/bin/sh
case "$1" in
  --version) echo "version: {tag}" ;;
  --list-devices) echo "Available devices:"; cat "$(dirname "$(readlink -f "$0")")/devices" 2>/dev/null ;;
  *) echo "RUN {tag} $*" ;;
esac
"""


def archive(files, links=()):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as bundle:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(text.encode()), 0o755
            bundle.addfile(info, io.BytesIO(text.encode()))
        for name, target in links:
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            bundle.addfile(info)
    return data.getvalue()


def build(tag, devices=""):
    return archive({f"llama-{tag}/llama-server": SERVER.format(tag=tag), f"llama-{tag}/devices": devices})


class Host:
    """A machine with its own home folder and commands, and a release server."""

    def __init__(self, tmp_path):
        self.home, self.files, self.bin = tmp_path / "home", tmp_path / "files", tmp_path / "bin"
        for folder in (self.home, self.files, self.bin):
            folder.mkdir()
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(self.files)))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}/"
        self.releases = []
        for name in ("bash", "sh", "uname", "dirname", "readlink", "cat", "mkdir", "rm", "ln", "grep", "sed", "ls",
                     "env", "nproc", "mktemp", "tail", "head", "sleep"):
            (self.bin / name).symlink_to(shutil.which(name))
        (self.bin / "python3").symlink_to(sys.executable)
        self.command("git", "exit 1")
        self.command("lspci", "exit 0")
        self.command("ldconfig", "exit 0")

    def command(self, name, script):
        path = self.bin / name
        path.unlink(missing_ok=True)
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)

    def publish(self, tag, contents, digest=None):
        assets = []
        for name, data in contents.items():
            name = name.format(tag)
            (self.files / name).write_bytes(data)
            assets.append({"name": name, "size": len(data), "browser_download_url": self.base + name,
                           "digest": digest or f"sha256:{hashlib.sha256(data).hexdigest()}"})
        self.releases.append({"tag_name": tag, "assets": assets})
        (self.files / "releases").write_text(json.dumps(self.releases))

    def launch(self):
        lines = ["#!/bin/bash", "NPROC=1"]
        _append_llama_cpp_linux_accel_build_lines(lines)
        script = "\n".join([*lines, 'echo "EXIT=$ODYSSEUS_PREFLIGHT_EXIT"'])
        script = script.replace(llama_prebuilt.RELEASES_URL, self.base + "releases")
        script = script.replace(llama_prebuilt.DOWNLOAD_PREFIX, self.base)
        # This machine's own GPU must not decide the outcome.
        script = script.replace('"/dev/nvidia[0-9]*"', '"/nonexistent*"').replace('"/dev/dri/renderD*"', '"/nonexistent*"')
        done = subprocess.run(["bash", "-c", script], cwd=self.home, capture_output=True, text=True, timeout=60,
                              env={"HOME": str(self.home), "PATH": str(self.bin), "NO_PROXY": "*"})
        return done.stdout + done.stderr

    def serve(self, *arguments):
        return subprocess.run([str(self.home / "bin/llama-server"), *arguments],
                              capture_output=True, text=True, timeout=10).stdout


@pytest.fixture
def host(tmp_path):
    machine = Host(tmp_path)
    yield machine
    machine.server.shutdown()


CPU = "llama-{}-bin-ubuntu-" + llama_prebuilt.ARCHITECTURES.get(os.uname().machine, "x64") + ".tar.gz"
CUDA = CPU.replace("ubuntu-", "ubuntu-cuda-12.8-")


def with_nvidia(machine):
    machine.command("nvidia-smi", 'echo "GPU 0: NVIDIA GeForce RTX 2080 Ti (UUID: GPU-0)"')


def test_a_launch_installs_the_official_build_without_compiling(host):
    host.publish("b9", {CPU: build("b9")})
    stale = host.home / ".config/odysseus-llama-cpp-env"
    stale.parent.mkdir()
    stale.write_text('export LD_LIBRARY_PATH="/old"')

    output = host.launch()

    assert host.serve("-m", "x.gguf") == "RUN b9 -m x.gguf\n"
    assert "Compiling" not in output and "EXIT=\n" in output
    assert not stale.exists(), "an old library path would take precedence over the new libraries"
    assert _parse_serve_phase("Native llama-server not found.\n" + output) == {}


def test_a_later_launch_reuses_it_without_the_network(host):
    host.publish("b9", {CPU: build("b9")})
    host.launch()
    shutil.rmtree(host.files)
    shutil.rmtree(host.home / "bin")  # as when a container is recreated

    assert "installed earlier" in host.launch()
    assert host.serve() == "RUN b9 \n"


def test_the_rebuild_action_makes_the_next_launch_fetch_the_newest_build(host):
    host.publish("b9", {CPU: build("b9")})
    host.launch()
    host.releases.clear()
    host.publish("b10", {CPU: build("b10")})

    subprocess.run(["bash", "-c", _llama_cpp_rebuild_cmd()], env={"HOME": str(host.home), "PATH": str(host.bin)}, check=True)
    host.launch()

    assert host.serve() == "RUN b10 \n"


def test_a_cuda_build_brings_its_libraries_and_must_see_the_gpu(host):
    with_nvidia(host)
    host.publish("b9", {CUDA: build("b9", "  CUDA0: NVIDIA GeForce RTX 2080 Ti (11264 MiB)"),
                        "cudart-" + CUDA: archive({"cudart/libcudart.so.12": "library"})})
    host.launch()

    installed = (host.home / "bin/llama-server").resolve().parent
    assert (installed / "libcudart.so.12").read_text() == "library"
    assert host.serve() == "RUN b9 \n"


def test_a_gpu_build_that_sees_no_gpu_is_not_installed(host):
    # It would run on the CPU without saying so.
    with_nvidia(host)
    host.publish("b9", {CUDA: build("b9"), "cudart-" + CUDA: archive({"cudart/libcudart.so.12": "library"}),
                        CPU: build("b9")})
    output = host.launch()

    assert "finds no usable GPU" in output and "Compiling llama-server from source" in output
    assert not (host.home / "bin/llama-server").exists()


@pytest.mark.parametrize("contents, digest, reason", [
    (build("b9"), "sha256:" + "0" * 64, "does not match its published checksum"),
    (build("b9"), "none", "no trusted address and checksum"),
    (archive({"llama-b9/llama-server": "#!/bin/sh\nexit 1\n"}), None, "does not start here"),
    (b"not an archive", None, "Could not install"),
])
def test_a_build_that_cannot_be_trusted_or_run_is_not_installed(host, contents, digest, reason):
    host.publish("b9", {CPU: contents}, digest)

    output = host.launch()

    assert reason in output and "Compiling llama-server from source" in output
    assert not (host.home / "bin/llama-server").exists()
    assert list((host.home / ".local/share/odysseus/llama-cpp").iterdir()) == []


def test_an_archive_cannot_write_outside_its_folder(host, tmp_path):
    hostile = archive({"llama-b9/llama-server": SERVER.format(tag="b9"), "../../../../escaped": "x",
                       str(tmp_path / "absolute"): "x"},
                      links=[("llama-b9/up", "../../.."), ("llama-b9/libggml.so", "libggml.so.1")])
    host.publish("b9", {CPU: hostile})
    host.launch()

    installed = (host.home / "bin/llama-server").resolve().parent
    assert not (tmp_path / "absolute").exists() and not list(tmp_path.glob("**/up"))
    assert [p for p in tmp_path.rglob("escaped") if p.parent != installed] == []
    assert os.readlink(installed / "libggml.so") == "libggml.so.1"


def test_a_failed_source_download_does_not_touch_the_home_folder(host):
    # "rm -rf build" used to run wherever the shell was when the checkout was missing.
    precious = host.home / "build/thesis.txt"
    precious.parent.mkdir()
    precious.write_text("keep")

    output = host.launch()  # nothing published, and git fails

    assert precious.read_text() == "keep"
    assert "source could not be downloaded" in output and "EXIT=127" in output


CASES = json.loads((Path(__file__).parent / "fixtures/serve_phase_cases.json").read_text())


@pytest.mark.parametrize("output, expected", CASES)
def test_the_server_reads_a_serve_log_like_the_browser(output, expected):
    assert _parse_serve_phase(output) == expected


@pytest.mark.parametrize("compiler", [True, False])
@pytest.mark.parametrize("variable", ["ROCM_PATH", "HIP_PATH"])
def test_only_a_rocm_compiler_makes_it_compile(tmp_path, monkeypatch, variable, compiler):
    monkeypatch.setattr(llama_prebuilt.shutil, "which", lambda name: None)
    for name in ("ROCM_PATH", "HIP_PATH"):
        monkeypatch.delenv(name, raising=False)
    before = llama_prebuilt.has_rocm_compiler()
    (tmp_path / "bin").mkdir()
    if compiler:
        tool = tmp_path / "bin" / "hipconfig"
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
    monkeypatch.setenv(variable, str(tmp_path))
    assert llama_prebuilt.has_rocm_compiler() is (compiler or before)
