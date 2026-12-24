"""Choosing how much of a llama.cpp model goes on the GPU."""
import shutil
import subprocess

import pytest

from routes.cookbook_helpers import _diagnose_serve_output, append_llama_gpu_layer_lines
from src.tools.cookbook import _cookbook_apply_retry_suggestion

HELP = {"current": "-fit, --fit [on|off]   adjust unset arguments to fit in device memory", "old": "-ngl N   layers"}


def launch(tmp_path, build, cmd, env=()):
    """Run the generated lines with a stand-in server that prints how it was started."""
    server = tmp_path / "llama-server"
    server.write_text(f"""#!/bin/sh
if [ "$1" = --help ]; then echo "{HELP[build]}"; exit; fi
echo "$* | target=$LLAMA_ARG_FIT_TARGET gpus=$CUDA_VISIBLE_DEVICES"
""")
    server.chmod(0o755)
    lines = []
    append_llama_gpu_layer_lines(lines, cmd)
    done = subprocess.run([shutil.which("bash"), "-c", "\n".join([*lines, cmd])], capture_output=True, text=True,
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin", **dict(env)}, timeout=10)
    assert done.stderr == ""
    return done.stdout.strip()


@pytest.mark.skipif(not shutil.which("bash"), reason="runs a bash script")
@pytest.mark.parametrize("build, cmd, expected", [
    ("current", "CUDA_VISIBLE_DEVICES=1 llama-server -c 8192", "-c 8192 | target=512 gpus=1"),
    # A build that cannot choose keeps getting all layers.
    ("old", "CUDA_VISIBLE_DEVICES=1 llama-server -c 8192", "-c 8192 -ngl 99 | target=512 gpus=1"),
    ("old", 'MODEL_FILE="a b" && llama-server --model "$MODEL_FILE"', "--model a b -ngl 99 | target=512 gpus="),
    # A number in the command is the user's choice.
    ("current", "llama-server -ngl 20 -c 8192", "-ngl 20 -c 8192 | target= gpus="),
    ("old", "llama-server --n-gpu-layers=0 -c 8192", "--n-gpu-layers=0 -c 8192 | target= gpus="),
])
def test_layers_are_left_to_llama_cpp_when_it_can_choose(tmp_path, build, cmd, expected):
    assert launch(tmp_path, build, cmd) == expected


@pytest.mark.skipif(not shutil.which("bash"), reason="runs a bash script")
def test_a_memory_target_set_by_the_user_is_kept(tmp_path):
    assert "target=2048" in launch(tmp_path, "current", "llama-server", {"LLAMA_ARG_FIT_TARGET": "2048"}.items())


def test_other_servers_are_left_alone():
    lines = []
    append_llama_gpu_layer_lines(lines, "vllm serve org/model")
    assert lines == []


@pytest.mark.parametrize("line", [
    "alloc_tensor_range: failed to allocate CUDA0 buffer of size 8589934592",
    "llama_model_load: error loading model: unable to allocate Vulkan0 buffer",
    "llama_init_from_model: failed to initialize the context: failed to allocate compute pp buffers",
    "ggml_vulkan: Device memory allocation of size 1073741824 failed.",
])
def test_a_full_gpu_is_explained_with_a_way_out(line):
    found = _diagnose_serve_output(line)

    assert "do not fit in GPU memory" in found["message"]
    cmd = "llama-server --model m.gguf -ngl 99 -c 32768"
    assert [_cookbook_apply_retry_suggestion(cmd, s) for s in found["suggestions"]] == [
        "llama-server --model m.gguf -c 32768", "llama-server --model m.gguf -ngl 99 -c 4096"]


def test_running_out_of_main_memory_is_not_blamed_on_the_gpu():
    found = _diagnose_serve_output("alloc_tensor_range: failed to allocate CPU buffer of size 8589934592")
    assert not found or "GPU memory" not in found["message"]
