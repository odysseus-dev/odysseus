#!/usr/bin/env python3
"""Run container initialization under the service identity."""

import filecmp
import os
import shutil
import sys
import tempfile
from pathlib import Path

APP = Path("/app")
MARKER_TEMP_PREFIX = ".odysseus-storage.tmp-"


class StartupError(RuntimeError):
    """An operator-facing error without credentials or raw exception data."""


def check_writable_directory(directory):
    """Prove the actual service identity can use a required writable root."""
    if directory.is_symlink() or not directory.is_dir():
        raise StartupError(f"{directory} must be a non-symlink directory")
    if not os.access(directory, os.R_OK | os.W_OK | os.X_OK):
        raise StartupError(f"{directory} must be readable and writable by the service UID/GID")
    try:
        # A named temporary file exercises creation and unlink, including on
        # storage servers where mode bits alone do not describe access.
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".odysseus-access-") as probe:
            probe.write(b"odysseus")
            probe.flush()
            probe.seek(0)
            if probe.read() != b"odysseus":
                raise OSError("directory access probe read failed")
    except OSError as error:
        raise StartupError(f"{directory} failed the service UID/GID access probe") from error


def _names(directory):
    try:
        return sorted(os.listdir(directory))
    except FileNotFoundError:
        return []


def _write_marker(marker, state):
    # Keep the previous state intact until the replacement is on disk.
    temp = tempfile.NamedTemporaryFile(dir=marker.parent, prefix=MARKER_TEMP_PREFIX, delete=False)
    try:
        with temp:
            temp.write(state.encode("utf-8"))
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, marker)
    except OSError:
        Path(temp.name).unlink(missing_ok=True)
        raise


def move_cookbook_storage():
    """Take over the Cookbook folders that older versions kept inside the data folder.

    SSH keys and installed tools move out of it. Models can be hundreds of GB on
    another mount, where moving means copying, so they stay and are linked.
    """
    if os.environ.get("ODYSSEUS_COMPOSE_SPLIT_STORAGE") != "1":
        return
    places = {
        "ssh": APP / ".ssh", "local": APP / ".local", "huggingface": APP / ".cache/huggingface",
    }
    # Once only: later, anything in the data folder was put there by someone else.
    marker = places["local"] / ".odysseus-storage"
    # Older versions could leave an empty marker during either write. Resume those moves.
    state = marker.read_text(encoding="utf-8") if marker.is_file() else None
    if state == "done":
        return
    try:
        old = {}
        for name in places:
            legacy = APP / "data" / name
            if legacy.is_symlink():
                raise StartupError(f"{legacy} must be a non-symlink directory. See docs/container-startup.md.")
            if _names(legacy):
                old[name] = legacy
        if state is None:
            for name, legacy in old.items():
                entries = _names(places[name])
                if name == "local":
                    # A kill before replace can leave the temporary marker behind.
                    entries = [entry for entry in entries if not entry.startswith(MARKER_TEMP_PREFIX)]
                if entries:
                    advice = "Keep one of them."
                    if name == "huggingface":
                        advice = f"Do not empty {legacy}. The new folder may contain only links to your models there."
                    raise StartupError(
                        f"{legacy} and {places[name]} both hold files. {advice} "
                        "See docs/container-startup.md.")
            _write_marker(marker, "moving")
        for name, legacy in old.items():
            for entry in _names(legacy):
                source, target = legacy / entry, places[name] / entry
                if name == "huggingface":
                    if not os.path.lexists(target):
                        target.symlink_to(source)
                    continue
                if not os.path.lexists(target):
                    part = places[name] / f".moving-{entry}"
                    _remove(part)
                    if source.is_dir() and not source.is_symlink():
                        shutil.copytree(source, part, symlinks=True)
                    else:
                        shutil.copy2(source, part, follow_symlinks=False)
                    part.rename(target)
                elif target != marker:  # A rollback copies the marker back; it holds no user data.
                    kept = _not_in(source, target)
                    if kept:
                        raise StartupError(
                            f"{kept} is not the same as {places[name] / kept.relative_to(legacy)}, or is missing "
                            "there. Both were left as they are. Choose which one to keep. "
                            "See docs/container-startup.md.")
                _remove(source)
            print(f"Cookbook storage: {name} {'linked' if name == 'huggingface' else 'moved'} from the data folder.")
        _write_marker(marker, "done")
    except (OSError, shutil.Error) as error:
        reason = _reason(error)
        raise StartupError(
            f"The old Cookbook folders could not be moved out of the data folder ({reason}). "
            "Nothing was lost; it goes on at the next start. See docs/container-startup.md.") from error


def _not_in(old, new):
    """Return the first path in old that new does not hold with the same content.

    An interrupted removal leaves only part of old, so new may hold more.
    """
    if old.is_symlink():
        same = new.is_symlink() and os.readlink(old) == os.readlink(new)
    elif new.is_symlink():
        same = False
    elif old.is_dir():
        if new.is_dir():
            return next(filter(None, (_not_in(old / name, new / name) for name in _names(old))), None)
        same = False
    else:
        same = old.is_file() and new.is_file() and filecmp.cmp(old, new, shallow=False)
    return None if same else old


def _reason(error):
    """Say what failed, and on which file when the error names one."""
    if isinstance(error, shutil.Error) and error.args and isinstance(error.args[0], list):
        # copytree collects (source, target, message) for each file it could not copy.
        source, _, message = error.args[0][0]
        return message if str(source) in message else f"{source}: {message}"
    reason = error.strerror or type(error).__name__
    return f"{error.filename}: {reason}" if error.filename else reason


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif os.path.lexists(path):
        path.unlink()


def initialize_gpu_caches():
    """Initialize only image-provided cache defaults, after dropping root."""
    for name, relative in (
        ("CUDA_CACHE_PATH", ".cache/cuda"),
        ("TRITON_CACHE_DIR", ".cache/triton"),
    ):
        directory = APP / relative
        if os.environ.get(name) == str(directory):
            try:
                directory.mkdir(exist_ok=True)
            except OSError as error:
                raise StartupError(f"{directory} could not be initialized") from error
            check_writable_directory(directory)


def main():
    if os.getuid() == 0 or os.getgid() == 0:
        raise StartupError("container setup requires a non-root UID and GID")
    os.environ["ODYSSEUS_SKIP_ADMIN_PROMPT"] = "1"
    for path in (
        "data", "logs", ".ssh", ".local", ".cache", ".npm", "bin",
        ".config", "llama.cpp", "services/cache/search",
    ):
        check_writable_directory(APP / path)
    move_cookbook_storage()
    models = APP / ".cache/huggingface"
    if models.is_symlink():
        raise StartupError(f"{models} must be a non-symlink directory")
    if models.exists():
        if not models.is_dir():
            raise StartupError(f"{models} must be a directory")
        if os.statvfs(models).f_flag & os.ST_RDONLY:
            if not os.access(models, os.R_OK | os.X_OK):
                raise StartupError(f"{models} must be readable by the service UID/GID")
        else:
            check_writable_directory(models)
    initialize_gpu_caches()

    sys.path.insert(0, str(APP))
    import setup

    strict_setup = getattr(setup, "setup_container", None)
    if strict_setup is not None:
        if strict_setup() not in (None, 0):
            raise StartupError("Backend container initialization returned an error")
        return

    # Compatibility before the Backend container hook lands. Use the existing
    # setup operations directly so errors reach the entrypoint. Never enter
    # the legacy generated-password branch in a container.
    from dotenv import load_dotenv
    load_dotenv(APP / ".env", encoding="utf-8-sig")
    auth_file = Path(setup.AUTH_FILE)
    if auth_file.is_symlink() or (auth_file.exists() and not auth_file.is_file()):
        raise StartupError("existing admin state must be a regular file")
    existing_auth = auth_file.is_file()
    if existing_auth:
        if not os.access(auth_file, os.R_OK | os.W_OK):
            raise StartupError("existing admin state must be readable and writable by the service UID/GID")
    else:
        if not os.getenv("ODYSSEUS_ADMIN_PASSWORD", "").strip():
            raise StartupError("set ODYSSEUS_ADMIN_PASSWORD for first boot of this image")
        os.environ["ODYSSEUS_ADMIN_USER"] = os.getenv("ODYSSEUS_ADMIN_USER", "").strip() or "admin"
    setup.create_dirs()
    setup.create_env()
    setup.init_database()
    if not existing_auth and setup.create_default_admin() not in {"exists", "created"}:
        raise StartupError("administrator initialization failed; check the configured username and credential")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        if isinstance(error, StartupError):
            print(f"Container setup failed: {error}", file=sys.stderr)
        else:
            print(f"Container setup failed ({type(error).__name__}).", file=sys.stderr)
        print("Check deployment settings and volume permissions in docs/container-startup.md.", file=sys.stderr)
        sys.exit(1)
