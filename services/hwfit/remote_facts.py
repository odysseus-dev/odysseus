"""What a hardware scan asks a Linux server or a Mac, in one SSH connection.

The answers are kept by the command that gives them, so the detection code
reads the same whether it runs a command here or finds the answer there.
"""

import re
import secrets
import shlex
import subprocess

from core.platform_compat import NVIDIA_PATH_CANDIDATES, posix_shell_command, run_ssh_command

TIMEOUT = 25
CONNECTION_FAILED = 255  # the exit code that ssh keeps for its own errors

_TOOL_FOLDERS = ":".join(sorted({path.rsplit("/", 1)[0] for path in NVIDIA_PATH_CANDIDATES}
                                | {"/opt/rocm/bin", "/usr/local/bin", "/usr/sbin", "/sbin"}))

_SCRIPT = r"""
PATH="$PATH:""" + _TOOL_FOLDERS + r""""
ask() {
  printf '%s ? %s\n' "$MARK" "$*"
  "$@" 2>/dev/null
  printf '\n%s = %s\n' "$MARK" "$?"
}
nvidia() { ask nvidia-smi "--query-gpu=$1" --format=csv,noheader,nounits; }
command -v nvidia-smi >/dev/null 2>&1 ||
  PATH="$PATH:$(bash -lc 'printf "\n%s" "$PATH"' 2>/dev/null </dev/null | tail -n 1)"
ask uname -s
ask uname -m
ask test -d /data/data/com.termux
ask nproc
ask cat /proc/meminfo
ask cat /proc/cpuinfo
for name in hw.memsize hw.ncpu machdep.cpu.brand_string iogpu.wired_limit_mb; do ask sysctl -n $name; done
if [ "$(uname -s)" = Darwin ]; then
  ask system_profiler SPDisplaysDataType -json
  ask system_profiler SPDisplaysDataType
fi
nvidia memory.total,name
nvidia compute_cap
ask ls /sys/class/drm
amd=
for card in /sys/class/drm/card[0-9]*/device; do
  case "$card" in *-*) continue ;; esac
  ask cat "$card/vendor"
  [ "$(cat "$card/vendor" 2>/dev/null)" = 0x1002 ] || continue
  amd=1
  for file in mem_info_vram_total mem_info_vis_vram_total mem_info_gtt_total product_name; do ask cat "$card/$file"; done
done
if [ -n "$amd" ]; then
  ask rocminfo
  command -v rocminfo >/dev/null 2>&1 || ask /opt/rocm/bin/rocminfo
  for tool in rocminfo hipconfig vulkaninfo; do ask which $tool; done
fi
"""


class Unreachable(Exception):
    """SSH could not connect to the server, or it did not answer in time."""


def gather(host: str, port: str | None) -> dict[str, str | None]:
    """The answers by command, None for a command that failed.

    Empty when the server has no POSIX shell, as on Windows.
    """
    mark = f"ody-{secrets.token_hex(12)}"
    try:
        done = run_ssh_command(
            host, port, posix_shell_command(f"MARK={mark}\n{_SCRIPT}"),
            timeout=TIMEOUT, connect_timeout=5, strict_host_key_checking=False, text=False)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise Unreachable(type(error).__name__) from error
    if done.returncode == CONNECTION_FAILED:
        raise Unreachable(done.stderr.decode("utf-8", "replace").strip()[-200:])
    answers = re.findall(rf"^{mark} \? (.*?)\n(.*?)\n{mark} = (\d+)$",
                         done.stdout.decode("utf-8", "replace"), re.DOTALL | re.MULTILINE)
    return {command: output.strip() if code == "0" else None for command, output, code in answers}


def key(command: list[str] | str) -> str:
    return command if isinstance(command, str) else shlex.join(str(word) for word in command)
