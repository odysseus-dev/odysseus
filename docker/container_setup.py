#!/usr/bin/env python3
"""Run container initialization under the service identity."""

import os
import sys
import tempfile
from pathlib import Path

APP = Path("/app")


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


def check_cookbook_storage():
    """Do not boot with empty Cookbook mounts in place of existing state."""
    if os.environ.get("ODYSSEUS_COMPOSE_SPLIT_STORAGE") != "1":
        return
    for name in ("ssh", "huggingface", "local"):
        legacy = APP / "data" / name
        try:
            if not legacy.is_symlink():
                with os.scandir(legacy) as entries:
                    if next(entries, None) is None:
                        continue
        except FileNotFoundError:
            continue
        except OSError as error:
            raise StartupError(f"Check {legacy} before migrating to APP_COOKBOOK_DIR") from error
        raise StartupError(
            f"Review {legacy} and migrate existing Cookbook storage to APP_COOKBOOK_DIR "
            "before starting. See docs/container-startup.md."
        )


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
    check_cookbook_storage()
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
