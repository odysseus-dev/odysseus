"""Launch installs a missing engine instead of failing with "command not found"."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from routes import cookbook_helpers as helpers
from src.host_docker_access import on_docker_desktop_for_windows

ROOT = Path(__file__).resolve().parents[1]
posix_shell = pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="runs bash")


def _tools(tmp_path, **bodies):
    folder = tmp_path / "bin"
    folder.mkdir()
    for name, body in bodies.items():
        (folder / name.replace("_", "-")).write_text("#!/bin/bash\n" + body, encoding="utf-8")
        (folder / name.replace("_", "-")).chmod(0o755)
    return folder


def _run(tmp_path, lines, tools, **env):
    script = "\n".join([*lines, 'echo "exit=$ODYSSEUS_PREFLIGHT_EXIT"'])
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=20,
        env={"HOME": str(tmp_path), "PATH": f"{tools}:/usr/bin:/bin", **env},
    ).stdout


@posix_shell
def test_windows_launch_installs_llama_cpp_once(tmp_path):
    package = tmp_path / "Microsoft/WinGet/Packages/ggml.llamacpp_x"
    tools = _tools(
        tmp_path, cygpath='echo "$2"\n',
        winget=f'echo "winget $1 $3"; mkdir -p "{package}"; touch "{package}/llama-server.exe" "{package}/llama-server"; chmod +x "{package}"/*\n',
    )
    lines = []
    helpers._append_windows_llama_setup_lines(lines)
    first = _run(tmp_path, lines, tools, LOCALAPPDATA=str(tmp_path))
    assert "winget install ggml.llamacpp" in first and "exit=\n" in first
    assert "winget" not in _run(tmp_path, lines, tools, LOCALAPPDATA=str(tmp_path))


@posix_shell
def test_windows_runs_the_llama_cpp_already_on_the_path(tmp_path):
    package = tmp_path / "Microsoft/WinGet/Packages/ggml.llamacpp_x"
    package.mkdir(parents=True)
    for name in ("llama-server", "llama-server.exe"):
        (package / name).write_text("#!/bin/bash\necho winget build\n", encoding="utf-8")
        (package / name).chmod(0o755)
    lines = []
    helpers._append_windows_llama_setup_lines(lines)
    tools = _tools(tmp_path, cygpath='echo "$2"\n', llama_server="echo own build\n")
    assert "own build" in _run(tmp_path, [*lines, "llama-server"], tools, LOCALAPPDATA=str(tmp_path))


@posix_shell
def test_windows_without_winget_is_told_what_to_do(tmp_path):
    lines = []
    helpers._append_windows_llama_setup_lines(lines)
    out = _run(tmp_path, lines, _tools(tmp_path, cygpath='echo "$2"\n'), LOCALAPPDATA=str(tmp_path))
    assert "App Installer" in out and "exit=127" in out


def _vllm_lines():
    lines = []
    helpers._append_engine_setup_lines(lines, label="vLLM", folder="ody-engine", module="ody_missing", spec="vllm", nvidia=True)
    return lines


@posix_shell
def test_an_engine_that_cannot_run_here_names_one_that_can(tmp_path):
    out = _run(tmp_path, _vllm_lines(), _tools(tmp_path, nvidia_smi="exit 1\n"))
    assert "needs an NVIDIA" in out and "llama.cpp" in out and "exit=127" in out


@posix_shell
def test_a_missing_engine_goes_into_its_own_folder(tmp_path):
    uv = tmp_path / ".local/share/odysseus/engines/uv/bin/uv"
    uv.parent.mkdir(parents=True)
    uv.write_text(
        '#!/bin/bash\nfor last; do :; done\n'
        'if [ "$1" = venv ]; then mkdir -p "$last/bin"; printf "#!/bin/bash\\nexit 0\\n" | tee "$last/bin/python3" > "$last/bin/ody-engine"; chmod +x "$last"/bin/*\n'
        'else echo "uv $*"; fi\n', encoding="utf-8")
    uv.chmod(0o755)
    tools = _tools(tmp_path, nvidia_smi='echo "GPU 0: test"\n')
    lines = [*_vllm_lines(), "command -v ody-engine"]
    first = _run(tmp_path, lines, tools)
    assert "Installing vLLM" in first and "engines/ody-engine/bin/ody-engine" in first and "exit=\n" in first
    assert "Installing" not in _run(tmp_path, lines, tools)


@pytest.mark.parametrize("configured", [False, True])
@posix_shell
def test_only_a_configured_environment_is_installed_into(tmp_path, configured):
    lines = []
    helpers._append_engine_setup_lines(lines, label="MLX", folder="ody-engine", module="ody_missing", spec="mlx-lm",
                                       nvidia=False, configured_env=configured)
    out = _run(tmp_path, lines, _tools(tmp_path, python3='case "$*" in *import*) exit 1;; esac; echo "python3 $*"\n'),
               VIRTUAL_ENV="/srv/app/venv", CONDA_PREFIX="/srv/conda")
    assert ("Installing MLX in /srv/app/venv" in out) is configured
    assert ("python3 -m pip install mlx-lm" in out) is configured


def test_a_saved_python_launch_on_windows_does_not_need_llama_server():
    saved = 'python -m llama_cpp.server --model "C:/Models/m.gguf" --port 8000'
    assert helpers.runs_llama_cpp_python(saved)
    assert not helpers.runs_llama_cpp_python("llama-server --model m.gguf")
    assert not helpers.runs_llama_cpp_python("python3 -m llama_cpp.server --model m.gguf || llama-server --model m.gguf")
    lines = []
    helpers._append_llama_cpp_python_check_lines(lines)
    for text in ("\n".join(lines), "\n".join(helpers._llama_cpp_python_check_ps_lines())):
        assert "winget" not in text and helpers.LLAMA_CPP_PYTHON_MISSING in text and "127" in text


def test_powershell_runner_installs_the_same_package():
    text = "\n".join(helpers._windows_llama_setup_ps_lines())
    assert helpers.WINGET_LLAMA_CPP.format(action="install") in text and "exit 127" in text


def test_docker_desktop_on_windows_is_recognised_by_its_kernel(tmp_path):
    release = tmp_path / "osrelease"
    for text, expected in (("6.6.87.2-microsoft-standard-WSL2\n", True), ("6.12.0-linuxkit\n", False)):
        release.write_text(text, encoding="utf-8")
        assert on_docker_desktop_for_windows(str(release)) is expected
    assert on_docker_desktop_for_windows(str(tmp_path / "missing")) is False


def test_windows_connect_script_is_plain_ascii_and_reports_the_platform():
    script = (ROOT / "docker/connect-this-computer.ps1").read_bytes()
    assert script.isascii()  # Windows PowerShell garbles anything else that comes through a pipe
    assert b"echo $user windows > /app/data/cookbook_this_computer" in script
    assert b"Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0'" in script
    assert b"Microsoft.OpenSSH.Preview" in script
    assert b"--source winget" in script
    assert b"--disable-interactivity" in script
    assert b"Get-Command winget -CommandType Application" in script


@posix_shell
@pytest.mark.parametrize("exists", [False, True])
def test_a_missing_environment_never_installs_into_the_one_odysseus_runs_in(tmp_path, exists):
    activate = tmp_path / "engine env/bin/activate"
    if exists:
        activate.parent.mkdir(parents=True)
        activate.write_text(f'export VIRTUAL_ENV="{activate.parent.parent}"\n', encoding="utf-8")
    lines = [helpers.FORGET_ACTIVE_ENVIRONMENT,
             helpers._safe_env_prefix(f'source "{activate}"') + helpers.FORGET_ON_FAILED_ACTIVATION]
    helpers._append_engine_setup_lines(lines, label="MLX", folder="ody-engine", module="ody_missing", spec="mlx-lm",
                                       nvidia=False, configured_env=True)
    out = _run(tmp_path, lines, _tools(tmp_path, python3='case "$*" in *import*) exit 1;; esac; echo "python3 $*"\n'),
               VIRTUAL_ENV="/srv/app/venv", CONDA_PREFIX="/srv/conda")
    assert "/srv/" not in out
    assert ("python3 -m pip install mlx-lm" in out) is exists
    assert (helpers.ENVIRONMENT_NOT_FOUND in out and "exit=127" in out) is not exists


@posix_shell
@pytest.mark.parametrize("name", ["engines", "missing"])
def test_a_wrong_conda_name_does_not_install_into_base(tmp_path, name):
    # Like the real hook: base is active before the chosen environment is looked up.
    hook = ("export CONDA_PREFIX=/opt/conda; conda() { if [ \"$2\" = engines ]; then "
            "export CONDA_PREFIX=/opt/conda/envs/engines; else echo EnvironmentNameNotFound; return 1; fi; }")
    tools = _tools(tmp_path, conda=f"cat <<'HOOK'\n{hook}\nHOOK\n",
                   python3='case "$*" in *import*) exit 1;; esac; echo "python3 $*"\n')
    lines = [helpers.FORGET_ACTIVE_ENVIRONMENT,
             helpers._safe_env_prefix(f'eval "$(conda shell.bash hook)" && conda activate {name}')
             + helpers.FORGET_ON_FAILED_ACTIVATION]
    helpers._append_engine_setup_lines(lines, label="MLX", folder="ody-engine", module="ody_missing", spec="mlx-lm",
                                       nvidia=False, configured_env=True)
    out = _run(tmp_path, lines, tools)
    assert ("Installing MLX in /opt/conda/envs/engines" in out) is (name == "engines")
    assert ("pip install" in out) is (name == "engines")
    assert (helpers.ENVIRONMENT_NOT_FOUND in out and "exit=127" in out) is (name == "missing")
