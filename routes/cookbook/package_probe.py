"""Print which optional packages this Python environment has, as one JSON line.

This file runs where the packages would be used: on another POSIX server as
``python3 -c <this text> NAME...`` over SSH, on Windows as ``python -X utf8 - NAME...``
with this text on stdin, and here in a process of its own.
It uses the standard library only and has to work on older Pythons.

``--load`` also imports what is installed. Some packages import only with the
right libraries, and importing them in the web server would block it and keep
PyTorch in its memory.
"""
import glob
import importlib
import importlib.metadata
import importlib.util
import json
import os
import shutil
import site
import sys

# name: (modules, distributions, commands). The rest use their own name.
PACKAGES = {
    "vllm": (["vllm"], ["vllm"], ["vllm"]),
    "llama_cpp": (["llama_cpp"], ["llama-cpp-python"], ["llama-server"]),
    "mlx_lm": (["mlx_lm"], ["mlx-lm"], []),
    "mlx_vlm": (["mlx_vlm"], ["mlx-vlm"], []),
    "mflux": (["mflux"], ["mflux"], ["mflux-generate-qwen", "mflux-generate"]),
    "boogu_image_mlx": (["boogu_image_mlx"], ["boogu-image-mlx"], []),
    "mlx_lama_swift": ([], [], ["odysseus-mlx-inpaint", "mlx-lama-serve"]),
    "mlx_ddcolor_swift": ([], [], ["odysseus-mlx-colorize", "mlx-ddcolor-serve"]),
    "diffusers": (["diffusers", "torch"], ["diffusers", "torch"], []),
    "krea_diffusers": (["diffusers", "torch"], ["diffusers", "torch"], []),
    "sam_mask": (["transformers", "torch"], ["transformers", "torch"], []),
    "office_docs": (["markitdown", "docx"], ["markitdown", "python-docx"], []),
    "psd_tools": (["psd_tools"], ["psd-tools"], []),
    "pymupdf": (["fitz"], ["PyMuPDF"], []),
    "libreoffice": ([], [], ["soffice", "libreoffice"]),
}
METAL_FILES = ("mlx.metallib", "default.metallib")


def add_command_folders():
    """Find commands that a login shell would find."""
    home = os.path.expanduser("~")
    folders = [
        os.path.join(site.getuserbase(), "bin"),
        os.path.join(home, "bin"),
        os.path.join(home, "llama.cpp", "build", "bin"),
        os.path.join(home, "llama.cpp", "build-vulkan", "bin"),
        os.path.join(home, ".local", "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    if os.name == "nt":
        # pip --user scripts and winget-installed llama.cpp live outside the
        # non-interactive OpenSSH PATH on Windows.
        user_scripts = os.path.join(os.path.dirname(site.getusersitepackages()), "Scripts")
        folders.append(user_scripts)
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        if local_app_data:
            winget = os.path.join(local_app_data, "Microsoft", "WinGet")
            folders.append(os.path.join(winget, "Links"))
            folders.extend(glob.glob(os.path.join(glob.escape(os.path.join(winget, "Packages")), "ggml.llamacpp*")))
    present = [part for part in os.environ.get("PATH", "").split(os.pathsep) if part]
    os.environ["PATH"] = os.pathsep.join([f for f in folders if f not in present] + present)


def module(name):
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        spec = None
    loader = getattr(spec, "loader", None)
    return {
        "found": spec is not None,
        "origin": getattr(spec, "origin", None),
        "locations": list(getattr(spec, "submodule_search_locations", None) or []),
        # A folder that happens to have the same name has no loader or no file.
        "real_module": loader is not None and getattr(spec, "origin", None) is not None,
    }


def versions(names):
    found = {}
    for name in names:
        try:
            found[name] = importlib.metadata.version(name)
        except Exception:
            pass
    return found


def command_version(command, dist):
    """Version of ``dist`` in the environment that owns ``command``, which may not be this one."""
    root = os.path.dirname(os.path.dirname(os.path.realpath(command or "")))
    patterns = [
        os.path.join(glob.escape(root), "lib", "python3*", "site-packages", dist + "-*.dist-info"),
        os.path.join(glob.escape(root), "Lib", "site-packages", dist + "-*.dist-info"),
    ]
    found = sorted({match for pattern in patterns for match in glob.glob(pattern)})
    return os.path.basename(found[0])[len(dist) + 1:-len(".dist-info")] if command and len(found) == 1 else ""


def probe(name):
    modules, dists, commands = PACKAGES.get(name, ([name], [name, name.replace("_", "-")], []))
    binaries = {command: shutil.which(command) for command in commands}
    files = {}
    if name in ("mlx_lama_swift", "mlx_ddcolor_swift"):
        beside = [os.path.dirname(path) for path in binaries.values() if path]
        for key in METAL_FILES:
            files[key] = next((os.path.join(d, key) for d in beside if os.path.exists(os.path.join(d, key))), None)
    return {
        "modules": {item: module(item) for item in modules},
        "dists": versions(dists),
        "binaries": binaries,
        "files": files,
        "cli_version": command_version(binaries.get("vllm"), "vllm"),
    }


def load(name, found):
    """Import what was found. Return whether that works, and why not."""
    try:
        from src.optional_deps import prepare_optional_dependency_import
        prepare_optional_dependency_import(name)
    except ImportError:
        pass
    try:
        for item, state in found["modules"].items():
            if state["real_module"]:
                importlib.import_module(item)
    except (Exception, SystemExit) as error:  # some packages exit when a library is missing
        text = str(error).strip().splitlines()
        return {"loads": False, "error": (type(error).__name__ + ": " + (text[0] if text else ""))[:200]}
    return {"loads": True}


def main(names):
    loading = "--load" in names
    if "--user-site" in names:
        # The web server adds this folder too, so that packages installed from
        # the page are found inside a virtual environment.
        folder = site.getusersitepackages()
        if os.path.isdir(folder):
            site.addsitedir(folder)
    add_command_folders()
    out, sys.stdout = sys.stdout, sys.stderr  # imports may print
    report = {}
    for name in names:
        if not name.startswith("--"):
            report[name] = probe(name)
            if loading:
                report[name].update(load(name, report[name]))
    print(json.dumps(report), file=out, flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
