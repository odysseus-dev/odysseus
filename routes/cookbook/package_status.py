"""What Cookbook says about its optional packages, on this or another server."""
import asyncio
import importlib
import json
import logging
import os
import shlex
import site
import sys
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_PROBE = Path(__file__).with_name("package_probe.py").read_text(encoding="utf-8")
_ROOT = Path(__file__).resolve().parents[2]
_LOAD_TIMEOUT = 90
_LOADED_FOR = 600
# These are started as programs of their own, so finding the command is enough.
_COMMANDS = {"vllm": "vllm", "llama_cpp": "llama-server"}
# What loaded, by name and installed versions. Failures are tried again.
_loaded: dict[tuple, tuple[float, dict]] = {}


def use_new_installs() -> None:
    """Let this process import what was installed since it started.

    The user folder may not have existed then. addsitedir() also runs its .pth
    files, one of which brings back distutils for the image packages.
    """
    importlib.invalidate_caches()
    try:
        folder = site.getusersitepackages()
        if folder and os.path.isdir(folder):
            site.addsitedir(folder)
    except Exception:
        logger.debug("Could not add the user package folder", exc_info=True)


def probe_command(names: list[str]) -> str:
    """The shell command that reports on these packages where it is run."""
    return shlex.join(["python3", "-c", _PROBE, *names])


def probe_source_bytes() -> bytes:
    """The probe program itself, for shells that run it from standard input.

    Remote Windows probes pipe it into `python -X utf8 -` inside an encoded
    PowerShell wrapper, so neither cmd.exe nor PowerShell parses its quotes.
    """
    return _PROBE.encode("utf-8")


def read_report(output: str) -> dict:
    """The report in the output of a probe, which may follow other text."""
    for line in reversed(output.splitlines()):
        if line.lstrip().startswith("{"):
            report = json.loads(line)
            return {name: found for name, found in report.items() if isinstance(found, dict)}
    raise ValueError("the package check printed no result")


async def _run_here(names: list[str], *options: str) -> dict:
    process = await asyncio.create_subprocess_exec(
        sys.executable or "python3", "-c", _PROBE, "--user-site", *options, *names,
        cwd=_ROOT, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout=_LOAD_TIMEOUT)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return read_report(output.decode("utf-8", errors="replace"))


async def _check_loading(name: str, found: dict, slots: asyncio.Semaphore) -> None:
    """Add to a package's report whether it can be imported."""
    key = (name, *sorted(found["dists"].items()))
    async with slots:
        known = _loaded.get(key)
        if known is None or time.monotonic() - known[0] > _LOADED_FOR:
            try:
                report = (await _run_here([name], "--load"))[name]
            except asyncio.TimeoutError:
                logger.warning("Importing %s took longer than %s s; assuming it works", name, _LOAD_TIMEOUT)
                return
            except ValueError:
                report = {"loads": False, "error": "the import ended the Python process"}
            known = (time.monotonic(), {key: report[key] for key in ("loads", "error", "gpu") if key in report})
            if known[1]["loads"]:
                _loaded[key] = known
    found.update(known[1])


async def local_report(names: list[str]) -> dict:
    """Report on packages of this server, importing the installed ones elsewhere."""
    if not names:
        return {}
    report = await _run_here(names)
    slots = asyncio.Semaphore(2)  # importing PyTorch takes much memory for a moment
    await asyncio.gather(*(
        _check_loading(name, found, slots) for name, found in report.items()
        if is_installed(name, found) and not found["binaries"].get(_COMMANDS.get(name, ""))
    ))
    return report


def forget_local_checks() -> None:
    """Look again after something was installed."""
    _loaded.clear()


def is_installed(name: str, probe: dict) -> bool:
    """Return whether an optional dependency is usable by Cookbook.

    A Python import alone is not enough: namespace packages can be created by a
    same-named directory, and vLLM serving needs the CLI on PATH. Keep this
    aligned with the actual serve command each backend launches.
    """
    binaries = probe.get("binaries") if isinstance(probe.get("binaries"), dict) else {}
    dists = probe.get("dists") if isinstance(probe.get("dists"), dict) else {}
    modules = probe.get("modules") if isinstance(probe.get("modules"), dict) else {}
    files = probe.get("files") if isinstance(probe.get("files"), dict) else {}

    if probe.get("loads") is False:
        return False
    if name == "vllm":
        return bool(binaries.get("vllm"))
    if name == "llama_cpp":
        return bool(binaries.get("llama-server") or dists.get("llama-cpp-python"))
    if name == "sglang":
        return bool(dists.get("sglang") or modules.get("sglang", {}).get("real_module"))
    if name == "mlx_lm":
        return bool(dists.get("mlx-lm") or modules.get("mlx_lm", {}).get("real_module"))
    if name == "mflux":
        return bool(
            dists.get("mflux")
            or modules.get("mflux", {}).get("real_module")
            or binaries.get("mflux-generate-qwen")
            or binaries.get("mflux-generate")
        )
    if name == "boogu_image_mlx":
        return bool(
            dists.get("boogu-image-mlx")
            or modules.get("boogu_image_mlx", {}).get("real_module")
        )
    if name == "mlx_lama_swift":
        return bool(
            (binaries.get("odysseus-mlx-inpaint") or binaries.get("mlx-lama-serve"))
            and (files.get("mlx.metallib") or files.get("default.metallib"))
        )
    if name == "mlx_ddcolor_swift":
        return bool(
            (binaries.get("odysseus-mlx-colorize") or binaries.get("mlx-ddcolor-serve"))
            and (files.get("mlx.metallib") or files.get("default.metallib"))
        )
    if name == "diffusers":
        return bool(
            (dists.get("diffusers") or modules.get("diffusers", {}).get("real_module"))
            and (dists.get("torch") or modules.get("torch", {}).get("real_module"))
        )
    if name == "krea_diffusers":
        return bool(
            (dists.get("diffusers") or modules.get("diffusers", {}).get("real_module"))
            and (dists.get("torch") or modules.get("torch", {}).get("real_module"))
        )
    if name == "sam_mask":
        return bool(
            (dists.get("transformers") or modules.get("transformers", {}).get("real_module"))
            and (dists.get("torch") or modules.get("torch", {}).get("real_module"))
        )
    if name == "office_docs":
        return bool(
            dists.get("markitdown")
            or modules.get("markitdown", {}).get("real_module")
            or dists.get("python-docx")
            or modules.get("docx", {}).get("real_module")
        )
    if name == "psd_tools":
        return bool(dists.get("psd-tools") or modules.get("psd_tools", {}).get("real_module"))
    if name == "pymupdf":
        return bool(dists.get("PyMuPDF") or modules.get("fitz", {}).get("real_module"))
    if name == "libreoffice":
        return bool(binaries.get("soffice") or binaries.get("libreoffice"))
    return bool(dists.get(name) or modules.get(name, {}).get("real_module"))


def status_note(name: str, probe: dict) -> str:
    binaries = probe.get("binaries") if isinstance(probe.get("binaries"), dict) else {}
    modules = probe.get("modules") if isinstance(probe.get("modules"), dict) else {}
    dists = probe.get("dists") if isinstance(probe.get("dists"), dict) else {}
    files = probe.get("files") if isinstance(probe.get("files"), dict) else {}
    if probe.get("loads") is False:
        return f"Installed, but it cannot be loaded: {probe.get('error') or 'unknown reason'}"
    module = modules.get(name) if isinstance(modules.get(name), dict) else {}
    locations = module.get("locations") or []
    if name == "vllm":
        if binaries.get("vllm"):
            parts = [f"vLLM CLI: {binaries['vllm']}"]
            if dists.get("vllm"):
                parts.append(f"python package: vllm {dists['vllm']}")
            return "; ".join(parts)
        if module.get("found") and not dists.get("vllm"):
            loc = locations[0] if locations else module.get("origin") or "unknown path"
            return f"Python sees a vllm namespace at {loc}, but no vLLM CLI is on PATH."
        return "vLLM CLI not found on PATH."
    if name == "llama_cpp":
        parts = []
        if binaries.get("llama-server"):
            parts.append(f"native llama-server: {binaries['llama-server']}")
        if dists.get("llama-cpp-python"):
            parts.append(
                f"python package: llama-cpp-python {dists['llama-cpp-python']}"
            )
        return (
            "; ".join(parts)
            if parts
            else "No native llama-server or llama-cpp-python server package found."
        )
    if name == "diffusers":
        if is_installed(name, probe):
            return f"diffusers {dists.get('diffusers', 'available')} with torch {dists.get('torch', 'available')}"
        return "Diffusers serving needs both diffusers and torch."
    if name == "krea_diffusers":
        if is_installed(name, probe):
            return f"Latest Diffusers runtime: diffusers {dists.get('diffusers', 'available')} with torch {dists.get('torch', 'available')}. Use Update/Reinstall to pull latest Diffusers from Git."
        return "Some newer image models need torch plus latest Diffusers from Git."
    if name == "sam_mask":
        if is_installed(name, probe):
            return f"SAM object masks: transformers {dists.get('transformers', 'available')} with torch {dists.get('torch', 'available')}"
        return "SAM click/object mask selection needs transformers and torch."
    if name == "office_docs":
        if is_installed(name, probe):
            if dists.get("markitdown"):
                return f"Office document extraction: markitdown {dists['markitdown']}"
            if dists.get("python-docx"):
                return f"Word document extraction: python-docx {dists['python-docx']}"
            return "Office document extraction available"
        return "Office attachments need MarkItDown for full fidelity; DOCX has a basic built-in fallback."
    if name == "psd_tools":
        if is_installed(name, probe):
            return f"PSD support: psd-tools {dists.get('psd-tools', 'available')}"
        return "PSD files need psd-tools for layer/image parsing."
    if name == "pymupdf":
        if is_installed(name, probe):
            return f"PDF forms/rendering: PyMuPDF {dists.get('PyMuPDF', 'available')}"
        return "Advanced PDF open/render/form features need PyMuPDF."
    if name == "libreoffice":
        if binaries.get("soffice"):
            return f"DOCX signable preview converter: {binaries['soffice']}"
        if binaries.get("libreoffice"):
            return f"DOCX signable preview converter: {binaries['libreoffice']}"
        return "DOCX signing preview needs LibreOffice/soffice to convert Word files to PDF."
    if name == "mlx_lm":
        if is_installed(name, probe):
            return f"MLX LM {dists.get('mlx-lm', 'available')}"
        return "MLX serving needs mlx-lm on an Apple Silicon Mac."
    if name == "mflux":
        if is_installed(name, probe):
            parts = []
            if dists.get("mflux"):
                parts.append(f"mflux {dists['mflux']}")
            if binaries.get("mflux-generate-qwen"):
                parts.append(f"Qwen CLI: {binaries['mflux-generate-qwen']}")
            if binaries.get("mflux-generate"):
                parts.append(f"Flux CLI: {binaries['mflux-generate']}")
            return "; ".join(parts) if parts else "mflux available"
        return "MLX image serving needs mflux on an Apple Silicon Mac."
    if name == "boogu_image_mlx":
        if is_installed(name, probe):
            return f"Boogu MLX pipeline {dists.get('boogu-image-mlx', 'available')}"
        return "Boogu image models need boogu-image-mlx on an Apple Silicon Mac."
    if name == "mlx_lama_swift":
        if is_installed(name, probe):
            found = [
                binaries.get("odysseus-mlx-inpaint"),
                binaries.get("mlx-lama-serve"),
            ]
            return f"LaMa/MI-GAN Swift MLX runner: {next((p for p in found if p), 'available')}"
        if binaries.get("odysseus-mlx-inpaint") or binaries.get("mlx-lama-serve"):
            return "LaMa/MI-GAN Swift runner is installed, but mlx.metallib is missing next to the runner."
        return "LaMa/MI-GAN inpainting models need an Odysseus-compatible mlx-lama-swift bridge on an Apple Silicon Mac."
    if name == "mlx_ddcolor_swift":
        if is_installed(name, probe):
            found = [
                binaries.get("odysseus-mlx-colorize"),
                binaries.get("mlx-ddcolor-serve"),
            ]
            return f"DDColor Swift MLX runner: {next((p for p in found if p), 'available')}"
        if binaries.get("odysseus-mlx-colorize") or binaries.get("mlx-ddcolor-serve"):
            return "DDColor Swift runner is installed, but mlx.metallib is missing next to the runner."
        return "DDColor colorization models need an Odysseus-compatible mlx-ddcolor-swift bridge on an Apple Silicon Mac."
    if name in dists:
        return f"{name} {dists[name]}"
    return ""
