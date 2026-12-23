"""Cookbook GPU commands and hardware-specific probes."""

import asyncio
import shlex
from collections.abc import Awaitable, Callable

from services.hwfit.hardware import drm_card_names

_ShellRunner = Callable[..., Awaitable[tuple[str | None, str | None]]]


async def _run_nvidia_smi(
    query: str, host: str | None, ssh_port: str | None, timeout: int = 8, *, run_ssh,
) -> tuple[str | None, str | None]:
    """Run nvidia-smi locally or over SSH. Returns (stdout, error_or_None)."""
    try:
        if host:
            rc, stdout, stderr = await run_ssh(
                host,
                ssh_port,
                query,
                timeout=timeout,
                connect_timeout=5,
                strict_host_key_checking=False,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                *shlex.split(query),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
                raise
            rc = proc.returncode or 0
    except asyncio.TimeoutError:
        return None, "nvidia-smi timed out"
    except (FileNotFoundError, PermissionError, NotImplementedError):
        return None, "SSH execution unavailable" if host else "nvidia-smi execution unavailable"
    if rc != 0:
        err = (stderr.decode("utf-8", errors="replace") or "").strip()[:200]
        return None, err or "nvidia-smi failed"
    return stdout.decode("utf-8", errors="replace"), None


async def _run_gpu_shell(
    cmd_text: str, host: str | None, ssh_port: str | None, timeout: int = 8, *, run_ssh, is_windows: bool,
) -> tuple[str | None, str | None]:
    """Run a small GPU probe shell command locally or over SSH."""
    if not host and is_windows:
        return None, "POSIX GPU probe unavailable on native Windows"
    try:
        if host:
            quoted_cmd = shlex.quote(cmd_text)
            remote_cmd = (
                f"if command -v sh >/dev/null 2>&1; then sh -lc {quoted_cmd}; "
                f"elif command -v bash >/dev/null 2>&1; then bash -lc {quoted_cmd}; "
                f"elif command -v zsh >/dev/null 2>&1; then zsh -lc {quoted_cmd}; "
                "else echo 'No POSIX shell found for GPU probe' >&2; exit 127; fi"
            )
            rc, stdout, stderr = await run_ssh(
                host,
                ssh_port,
                remote_cmd,
                timeout=timeout,
                connect_timeout=5,
                strict_host_key_checking=False,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                "/bin/sh", "-c", cmd_text,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
                raise
            rc = proc.returncode or 0
    except asyncio.TimeoutError:
        return None, "GPU probe timed out"
    except (FileNotFoundError, PermissionError, NotImplementedError):
        return None, "SSH execution unavailable" if host else "POSIX GPU probe unavailable"
    if rc != 0:
        err = (stderr.decode("utf-8", errors="replace") or "").strip()[:200]
        return None, err or f"GPU probe failed ({rc})"
    return stdout.decode("utf-8", errors="replace"), None


async def _gpu_read_file(path: str, run_shell: _ShellRunner) -> str | None:
    out, err = await run_shell(f"cat {shlex.quote(path)} 2>/dev/null", timeout=4)
    if err is not None or out is None:
        return None
    return out.strip()


async def _probe_gpu_device_processes(run_shell: _ShellRunner) -> list[dict]:
    pid_cmd = (
        "{ command -v lsof >/dev/null 2>&1 && "
        "lsof -w -t /dev/kfd /dev/dri/renderD* 2>/dev/null || true; "
        "command -v fuser >/dev/null 2>&1 && "
        "fuser /dev/kfd /dev/dri/renderD* 2>/dev/null || true; } "
        "| tr ' ' '\\n' | sed '/^[0-9][0-9]*$/!d' | sort -n -u"
    )
    out, err = await run_shell(pid_cmd, timeout=5)
    if err is not None or not out:
        return []
    processes = []
    seen = set()
    for raw in out.splitlines():
        try:
            pid = int(raw.strip())
        except ValueError:
            continue
        if pid in seen:
            continue
        seen.add(pid)
        name_out, _ = await run_shell(f"ps -p {pid} -o comm= 2>/dev/null", timeout=3)
        name = (name_out or "").strip().splitlines()[0] if (name_out or "").strip() else "process"
        processes.append({"pid": pid, "name": name[:80], "used_mb": 0})
    return processes


async def _probe_amd_sysfs(run_shell: _ShellRunner) -> list[dict]:
    out, err = await run_shell("ls -1 /sys/class/drm 2>/dev/null", timeout=4)
    if err is not None or not out:
        return []
    # Pick the runtime label up-front so each GPU dict gets the
    # right `backend`. AMD silicon can be driven by ROCm/HIP (native)
    # OR Vulkan (mesa RADV). Reporting "rocm" on a host where no
    # ROCm toolchain is installed misleads the frontend env-var
    # prefix logic. It would emit `HIP_VISIBLE_DEVICES=` for a
    # Vulkan-only stack, which is a silent no-op at best.
    rt_out, _ = await run_shell(
        'command -v rocminfo >/dev/null 2>&1 && echo rocm '
        '|| (command -v hipconfig >/dev/null 2>&1 && echo rocm) '
        '|| (command -v vulkaninfo >/dev/null 2>&1 && echo vulkan) '
        '|| echo unknown',
        timeout=4,
    )
    _amd_runtime = (rt_out or "").strip().splitlines()[-1:][0].strip() if rt_out else "rocm"
    if _amd_runtime not in ("rocm", "vulkan"):
        # Default to rocm so existing ROCm-installed hosts keep
        # working; "unknown" only happens when neither toolchain is
        # detected (e.g. minimal sysfs read on a fresh box).
        _amd_runtime = "rocm"
    gpus = []
    amd_index = -1
    for entry in drm_card_names(out.split()):
        base = f"/sys/class/drm/{entry}/device"
        vendor = await _gpu_read_file(f"{base}/vendor", run_shell)
        if vendor != "0x1002":
            continue
        amd_index += 1
        vram_raw = await _gpu_read_file(f"{base}/mem_info_vram_total", run_shell)
        vis_raw = await _gpu_read_file(f"{base}/mem_info_vis_vram_total", run_shell)
        gtt_raw = await _gpu_read_file(f"{base}/mem_info_gtt_total", run_shell)
        vram_bytes = int(vram_raw) if vram_raw and vram_raw.isdigit() else 0
        vis_bytes = int(vis_raw) if vis_raw and vis_raw.isdigit() else 0
        gtt_bytes = int(gtt_raw) if gtt_raw and gtt_raw.isdigit() else 0
        total_bytes = max(vram_bytes, vis_bytes)
        used_attr = "mem_info_vis_vram_used" if vis_bytes and vis_bytes >= vram_bytes else "mem_info_vram_used"
        unified = bool(vis_bytes and vis_bytes >= vram_bytes)
        if total_bytes <= 0:
            total_bytes = gtt_bytes
            used_attr = "mem_info_gtt_used"
            unified = True
        if total_bytes <= 0:
            continue
        used_raw = await _gpu_read_file(f"{base}/{used_attr}", run_shell)
        used_bytes = int(used_raw) if used_raw and used_raw.isdigit() else 0
        name = await _gpu_read_file(f"{base}/product_name", run_shell)
        if not name:
            device = await _gpu_read_file(f"{base}/device", run_shell)
            name = f"AMD GPU {device or entry}"
        total_mb = max(0, int(total_bytes / (1024 * 1024)))
        used_mb = max(0, min(total_mb, int(used_bytes / (1024 * 1024))))
        free_mb = max(0, total_mb - used_mb)
        # GTT = the system-RAM pool the GPU pages into when VRAM is full.
        # On a discrete card a large gtt_used means the model spilled past
        # VRAM into RAM over PCIe, which is much slower. Surface it so the UI can
        # warn "spilling to RAM" instead of the user wondering why it's slow.
        gtt_used_raw = await _gpu_read_file(f"{base}/mem_info_gtt_used", run_shell)
        gtt_used_mb = max(0, int(int(gtt_used_raw) / (1024 * 1024))) if (gtt_used_raw and gtt_used_raw.isdigit()) else 0
        gpus.append({
            "index": amd_index, "name": name, "uuid": entry,
            "free_mb": free_mb, "total_mb": total_mb, "used_mb": used_mb,
            "gtt_used_mb": gtt_used_mb,
            "util_pct": 0, "busy": bool(total_mb and (free_mb / total_mb) < 0.85),
            "processes": [], "backend": _amd_runtime, "source": "amd-sysfs",
            "unified_memory": unified,
        })
    if gpus:
        processes = await _probe_gpu_device_processes(run_shell)
        if processes:
            gpus[0]["processes"] = processes
            gpus[0]["busy"] = True
    return gpus


async def _probe_apple_unified_memory(run_shell: _ShellRunner) -> dict | None:
    """Best-effort Apple Silicon unified-memory probe, local or over SSH."""
    cmd = (
        "uname -s; uname -m; "
        "sysctl -n hw.memsize 2>/dev/null || true; "
        "vm_stat 2>/dev/null | awk '"
        "/page size of/ {gsub(/[^0-9]/, \"\", $8); page=$8} "
        "/Pages free/ {gsub(/[^0-9]/, \"\", $3); free=$3} "
        "/Pages inactive/ {gsub(/[^0-9]/, \"\", $3); inactive=$3} "
        "/Pages speculative/ {gsub(/[^0-9]/, \"\", $3); speculative=$3} "
        "/Pages purgeable/ {gsub(/[^0-9]/, \"\", $3); purgeable=$3} "
        "END {if (!page) page=16384; print page, free+inactive+speculative+purgeable}'"
    )
    out, err = await run_shell(cmd, timeout=6)
    if err is not None or not out:
        return None
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if len(lines) < 4:
        return None
    if lines[0] != "Darwin" or lines[1] not in {"arm64", "arm64e"}:
        return None
    try:
        total_bytes = int(lines[2])
        page_parts = lines[3].split()
        page_size = int(page_parts[0])
        available_pages = int(page_parts[1])
    except (ValueError, IndexError):
        return None
    if total_bytes <= 0:
        return None
    total_mb = int(total_bytes / (1024 * 1024))
    free_mb = max(0, min(total_mb, int((page_size * available_pages) / (1024 * 1024))))
    used_mb = max(0, total_mb - free_mb)
    return {
        "ok": True,
        "gpus": [{
            "index": 0,
            "name": "Apple Silicon unified memory",
            "uuid": "apple-metal-0",
            "free_mb": free_mb,
            "total_mb": total_mb,
            "used_mb": used_mb,
            "util_pct": 0,
            "busy": bool(total_mb and (free_mb / total_mb) < 0.2),
            "processes": [],
            "backend": "metal",
            "source": "apple-vm-stat",
            "unified_memory": True,
        }],
        "backend": "metal",
        "source": "apple-vm-stat",
    }
