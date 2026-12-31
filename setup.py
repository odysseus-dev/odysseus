#!/usr/bin/env python3
"""Odysseus — first-time setup script.

Creates data directories, initializes the database, and sets up an
initial admin user. Safe to re-run (skips what already exists).
"""

import os
import platform
import shutil
import subprocess
import sys

MIN_PYTHON_VERSION = (3, 11, 5)


def check_python_version(version_info=None) -> None:
    """Fail fast on Python < 3.11.5 (required for patched soupsieve>=4.0.0)."""
    current = tuple((version_info or sys.version_info)[:3])
    if current < MIN_PYTHON_VERSION:
        cur_str = ".".join(str(x) for x in current)
        req_str = ".".join(str(x) for x in MIN_PYTHON_VERSION)
        print(
            f"  [error] Odysseus requires Python {req_str} or newer (found Python {cur_str}).\n"
            f"          Python >= {req_str} is required for patched dependency constraints (soupsieve>=4.0.0).\n"
            "          Upgrade Python (3.11.5+, 3.12, or 3.14) and recreate your virtual environment.",
            file=sys.stderr,
        )
        sys.exit(1)


check_python_version()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
from src.constants import (
    DATA_DIR, AUTH_FILE, UPLOAD_DIR, PERSONAL_DIR, PERSONAL_UPLOADS_DIR,
    TTS_CACHE_DIR, GENERATED_IMAGES_DIR, DEEP_RESEARCH_DIR, CHROMA_DIR,
    RAG_DIR, MEMORY_VECTORS_DIR, AGENT_WORKSPACE_DIR, PASSWORD_MIN_LENGTH,
)
from core.auth import RESERVED_USERNAMES
from core.platform_compat import safe_chmod

DIRS = [
    DATA_DIR,
    UPLOAD_DIR,
    PERSONAL_DIR,
    PERSONAL_UPLOADS_DIR,
    TTS_CACHE_DIR,
    GENERATED_IMAGES_DIR,
    DEEP_RESEARCH_DIR,
    CHROMA_DIR,
    RAG_DIR,
    MEMORY_VECTORS_DIR,
    AGENT_WORKSPACE_DIR,
    os.path.join(BASE_DIR, "logs"),
]


def create_dirs():
    for d in DIRS:
        os.makedirs(d, exist_ok=True)
        print(f"  [ok] {os.path.relpath(d, BASE_DIR)}/")


def init_database():
    """Create all SQLAlchemy tables."""
    sys.path.insert(0, BASE_DIR)
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{os.path.join(DATA_DIR, 'app.db')}")

    from core.database import Base, engine
    Base.metadata.create_all(bind=engine)
    print("  [ok] Database initialized")


def _prompt_admin_credentials():
    """Interactively ask for admin username and password when running in a terminal."""
    import getpass

    print()
    print("  Set up your admin account:")
    print("  (Press Enter to accept defaults)")
    print()

    while True:
        username = input("  Username [admin]: ").strip().lower()
        if not username:
            username = "admin"
        if username in RESERVED_USERNAMES:
            print(f"  '{username}' is a reserved username. Choose another.")
            continue
        break

    while True:
        password = getpass.getpass("  Password: ")
        if not password:
            print("  Password cannot be empty.")
            continue
        min_len = int(PASSWORD_MIN_LENGTH)
        if len(password) < min_len:
            print(f"  Password must be at least {min_len} characters.")
            continue
        confirm = getpass.getpass("  Confirm password: ")
        if password != confirm:
            print("  Passwords don't match. Try again.")
            continue
        break

    return username, password


def create_default_admin():
    """Create an initial admin user if none exists.

    Commit-order and recovery contract:
    - Never resets or overwrites an existing non-symlink auth.json ("exists").
    - For generated one-time passwords, durably persists .initial_admin_password
      (atomic 0600, O_NOFOLLOW, fsync) BEFORE committing auth.json (atomic 0600,
      O_NOFOLLOW, fsync) so a partial write failure can never leave an
      initialized admin account with an unrecoverable generated password.
    - If auth.json commit fails after .initial_admin_password was written,
      best-effort removes .initial_admin_password and returns "failed".
    - If interrupted between the two commits, auth.json remains absent and the
      next startup cleanly replaces .initial_admin_password and commits a
      matching auth.json.
    - Explicit credentials (env vars or interactive prompt) are preserved
      without creating .initial_admin_password, and generated passwords are
      never printed to stdout, stderr, or logs.
    """
    auth_path = AUTH_FILE
    if os.path.islink(auth_path):
        print(f"  [error] Refusing to use symlink auth store: {auth_path}", file=sys.stderr)
        return "failed"
    if os.path.exists(auth_path):
        print("  [skip] auth.json already exists")
        return "exists"

    try:
        import bcrypt

        # Priority: env vars > interactive prompt > generated one-time password
        env_user = os.getenv("ODYSSEUS_ADMIN_USER", "").strip().lower()
        env_password = os.getenv("ODYSSEUS_ADMIN_PASSWORD", "").strip()
        generated_password = False

        if env_user and env_user in RESERVED_USERNAMES:
            print(f"  [error] ODYSSEUS_ADMIN_USER '{env_user}' is a reserved username", file=sys.stderr)
            return "failed"

        if env_password:
            min_len = int(PASSWORD_MIN_LENGTH)
            if len(env_password) < min_len:
                print(
                    f"  [error] ODYSSEUS_ADMIN_PASSWORD must be at least {min_len} characters",
                    file=sys.stderr,
                )
                return "failed"
            username = env_user or "admin"
            password = env_password
        elif sys.stdin.isatty() and not os.getenv("ODYSSEUS_SKIP_ADMIN_PROMPT"):
            # Interactive terminal: ask the user
            username, password = _prompt_admin_credentials()
        else:
            # Non-interactive (Docker, CI, or ODYSSEUS_SKIP_ADMIN_PROMPT): generate one-time password
            username = env_user or "admin"
            password = __import__("secrets").token_urlsafe(18)
            generated_password = True

        username = username or "admin"
        raw_password = password.encode("utf-8")
        if len(raw_password) > 72:
            print("  [error] Admin password must be at most 72 UTF-8 bytes", file=sys.stderr)
            return "failed"
        hashed = bcrypt.hashpw(raw_password, bcrypt.gensalt()).decode()
        auth_data = {
            "users": {
                username: {
                    "password_hash": hashed,
                    "password_policy": "bcrypt-72-v1",
                    "is_admin": True,
                }
            }
        }
        from core.atomic_io import atomic_write_json, atomic_write_text

        pw_path = os.path.join(os.path.dirname(auth_path) or ".", ".initial_admin_password")
        if os.path.islink(auth_path):
            print(f"  [error] Refusing to write auth store through symlink: {auth_path}", file=sys.stderr)
            return "failed"
        if generated_password and os.path.islink(pw_path):
            print(f"  [error] Refusing to write bootstrap credential through symlink: {pw_path}", file=sys.stderr)
            return "failed"

        if generated_password:
            try:
                atomic_write_text(pw_path, password + "\n", mode=0o600, reject_symlink=True)
            except Exception as exc:
                print(
                    f"  [error] Failed to persist bootstrap credential file ({type(exc).__name__}); "
                    "auth.json was not created.",
                    file=sys.stderr,
                )
                return "failed"

            try:
                atomic_write_json(auth_path, auth_data, indent=2, mode=0o600, reject_symlink=True)
            except Exception as exc:
                try:
                    if not os.path.islink(pw_path) and os.path.isfile(pw_path):
                        os.unlink(pw_path)
                except OSError:
                    pass
                print(
                    f"  [error] Failed to persist auth store ({type(exc).__name__}); "
                    "rolled back bootstrap credential file.",
                    file=sys.stderr,
                )
                return "failed"

            print(f"  [ok] Initial admin user created ({username})")
            print(f"        Temporary password written to {pw_path} (mode 0600).")
            print("        ** It is removed automatically after first admin login or password change, or set ODYSSEUS_ADMIN_PASSWORD. **")
            return "created"

        try:
            atomic_write_json(auth_path, auth_data, indent=2, mode=0o600, reject_symlink=True)
        except Exception as exc:
            print(f"  [error] Failed to persist auth store ({type(exc).__name__}).", file=sys.stderr)
            return "failed"

        # Remove any stale regular .initial_admin_password left by a prior
        # interrupted generated-bootstrap run now that explicit credentials
        # are committed. Never follow or unlink a symlink.
        try:
            if not os.path.islink(pw_path) and os.path.isfile(pw_path):
                os.unlink(pw_path)
        except OSError:
            pass

        if env_password:
            print(f"  [ok] Initial admin user created ({username})")
        else:
            print(f"  [ok] Admin account created ({username})")
        return "created"
    except ImportError as e:
        if "incompatible architecture" in str(e).lower():
            # bcrypt is present but built for the wrong CPU architecture — the
            # same Apple Silicon mismatch check_arch() guards against, caught here
            # for the rarer case of an x86 wheel inside an arm64 venv.
            print("  [error] bcrypt loaded with the wrong CPU architecture.")
            print("          Rebuild the venv with an arm64 Python 3.11.5+:")
            print("            rm -rf venv && /opt/homebrew/bin/python3.11 -m venv venv")
            print("            ./venv/bin/pip install -r requirements.txt")
            return "skipped"
        print("  [warn] bcrypt not installed — skipping admin user creation")
        print("         Run: pip install bcrypt")
        return "skipped"


def create_env():
    """Copy .env.example to .env if it doesn't exist."""
    env_path = os.path.join(BASE_DIR, ".env")
    example_path = os.path.join(BASE_DIR, ".env.example")
    if os.path.exists(env_path):
        print("  [skip] .env already exists")
        return
    if os.path.exists(example_path):
        import shutil
        shutil.copy2(example_path, env_path)
        safe_chmod(env_path, 0o600)
        print("  [ok] .env created from .env.example")
        print("        ** Edit .env with your LLM host and API keys **")
    else:
        print("  [warn] .env.example not found — create .env manually")


def check_deps():
    """Check for common missing dependencies."""
    missing = []
    for mod in ["fastapi", "uvicorn", "sqlalchemy", "bcrypt", "httpx", "dotenv"]:
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    if missing:
        print(f"\n  [warn] Missing packages: {', '.join(missing)}")
        print(f"         Run: pip install -r requirements.txt")
    else:
        print("  [ok] All core dependencies installed")

    if os.name != "nt" and shutil.which("tmux") is None:
        print("\n  [warn] tmux not found")
        print("         Cookbook uses tmux for background downloads and model serves.")
        print("         Install it with your OS package manager, for example:")
        if sys.platform == "darwin":
            print("           brew install tmux")
        else:
            print("           sudo apt install tmux")
            print("           sudo pacman -S tmux")
            print("           sudo dnf install tmux")
    elif os.name != "nt":
        print("  [ok] tmux installed")


def check_arch():
    """Stop early, with guidance, if we're on Apple Silicon but running an
    Intel (x86_64) Python through Rosetta.

    A venv built with such an interpreter installs and loads compiled packages
    (bcrypt, pydantic-core, onnxruntime, …) for the wrong CPU architecture, then
    dies deep inside an import with a cryptic
    "(mach-o file, but is an incompatible architecture)" error. Catching it here
    turns that into one clear, actionable message.
    """
    if sys.platform != "darwin" or platform.machine() == "arm64":
        return  # Not macOS, or already an arm64-native interpreter — nothing to do.

    # platform.machine() == "x86_64": either a genuine Intel Mac (fine) or an x86
    # interpreter running under Rosetta on Apple Silicon (the case we must catch).
    try:
        translated = subprocess.run(
            ["sysctl", "-n", "sysctl.proc_translated"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except Exception:
        translated = ""
    if translated != "1":
        return  # Genuine Intel Mac — carry on.

    print("\n  [error] This is an Apple Silicon Mac, but setup is running under an")
    print("          Intel (x86_64) Python through Rosetta. Compiled packages would")
    print('          load as the wrong architecture and crash with "incompatible')
    print('          architecture" later on.')
    print("\n          Rebuild the environment with Homebrew's arm64 Python (3.11.5+):")
    print("            brew install python@3.11          # ensure Python 3.11.5+ is installed")
    print("            rm -rf venv")
    print("            /opt/homebrew/bin/python3.11 -m venv venv")
    print("            ./venv/bin/pip install -r requirements.txt")
    print("            ./venv/bin/python setup.py")
    print("\n          Tip: ./start-macos.sh does all of this with the right Python.\n")
    sys.exit(1)


def _published_on_loopback() -> bool:
    """True when compose or a launcher says only this computer can reach the web UI."""
    return os.getenv("APP_BIND", "").strip().lower() in {"127.0.0.1", "::1", "[::1]", "localhost"}


def _browser_creates_first_account() -> bool:
    return (
        not os.path.lexists(AUTH_FILE)
        and not os.getenv("ODYSSEUS_ADMIN_PASSWORD", "").strip()
        and _published_on_loopback()
    )


def setup_container() -> int:
    """Strict non-interactive container initialization hook for docker/container_setup.py.

    Enforces the Python >= 3.11.5 floor and non-root execution (UID/GID != 0 on
    POSIX), runs with stdin closed / non-interactive mode, preserves write-ahead
    mode-0600 bootstrap credential persistence when ODYSSEUS_ADMIN_PASSWORD is
    not pre-seeded and the web UI is reachable from other machines (on loopback
    the browser creates the first account instead), honors pre-seeded credentials when supplied, and fails
    closed (non-zero return) on any initialization or permission error.
    """
    check_python_version()

    if hasattr(os, "getuid") and (os.getuid() == 0 or os.getgid() == 0):
        print(
            "  [error] Container setup requires a non-root UID and GID.",
            file=sys.stderr,
        )
        return 1

    os.environ["ODYSSEUS_SKIP_ADMIN_PROMPT"] = "1"

    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(BASE_DIR, ".env"), encoding="utf-8-sig")
    except Exception as exc:
        print(
            f"  [error] Failed to load environment configuration ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 1

    auth_path = AUTH_FILE
    if os.path.islink(auth_path) or (os.path.exists(auth_path) and not os.path.isfile(auth_path)):
        print(
            f"  [error] Refusing to use non-regular or symlink auth store: {auth_path}",
            file=sys.stderr,
        )
        return 1

    if os.path.isfile(auth_path) and not os.access(auth_path, os.R_OK | os.W_OK):
        print(
            f"  [error] Existing auth store is not readable and writable by service UID/GID: {auth_path}",
            file=sys.stderr,
        )
        return 1

    pw_path = os.path.join(os.path.dirname(auth_path) or ".", ".initial_admin_password")
    if os.path.islink(pw_path):
        print(
            f"  [error] Refusing to use symlink bootstrap credential file: {pw_path}",
            file=sys.stderr,
        )
        return 1

    try:
        create_dirs()
        create_env()
        init_database()
    except Exception as exc:
        print(
            f"  [error] Container initialization failed ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 1

    if _browser_creates_first_account():
        print("  [ok] No accounts yet: open Odysseus in your browser to create the admin account.")
        return 0

    try:
        admin_status = create_default_admin()
    except Exception as exc:
        print(
            f"  [error] Administrator initialization failed ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 1

    if admin_status not in {"exists", "created"}:
        print(
            "  [error] Administrator initialization did not complete; "
            "check configured username, password policy, and data directory permissions.",
            file=sys.stderr,
        )
        return 1

    return 0


def main():
    check_python_version()
    print("\n=== Odysseus Setup ===\n")

    # Load .env so pre-seeded ODYSSEUS_ADMIN_USER / ODYSSEUS_ADMIN_PASSWORD (and
    # other deployment vars) are honored on native installs, not just when they
    # are exported in the shell. Mirrors app.py: encoding="utf-8-sig" tolerates a
    # UTF-8 BOM in a Notepad-saved .env. load_dotenv does not override already
    # exported OS env vars, so the existing precedence is preserved. python-dotenv
    # is a hard dependency (requirements.txt) and is verified by check_deps below.
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE_DIR, ".env"), encoding="utf-8-sig")

    # Fail fast with a clear message if the CPU architecture is wrong (Apple
    # Silicon under an x86/Rosetta Python) before importing anything native.
    check_arch()

    print("1. Creating directories...")
    create_dirs()

    print("\n2. Environment file...")
    create_env()

    print("\n3. Checking dependencies...")
    check_deps()

    print("\n4. Initializing database...")
    try:
        init_database()
    except Exception as e:
        print(f"  [warn] Database init failed: {e}")
        print("         This is OK if dependencies aren't installed yet.")

    print("\n5. Creating initial admin...")

    admin_status = "failed"

    try:
        admin_status = "browser" if _browser_creates_first_account() else create_default_admin()
    except Exception as e:
        print(f"  [warn] Admin creation failed: {e}")
        admin_status = "failed"

    print("\n=== Setup complete ===")
    # start-macos.sh launches the server itself (on its own port) right after
    # this, so suppress the manual hint there to avoid a contradictory URL.
    if not os.getenv("ODYSSEUS_SKIP_RUN_HINT"):
        print(f"\nStart the server with:")
        print(f"  python -m uvicorn app:app --host 127.0.0.1 --port 7000")
        print(f"\nThen open http://localhost:7000")

    # Cleaned, action-focused final instruction strings
    if admin_status == "created":
        print("Login with your admin credentials.\n")
    elif admin_status == "exists":
        print("Login with your existing admin credentials.\n")
    elif admin_status == "browser":
        print("No accounts yet: open Odysseus in your browser to create the admin account.\n")
    elif admin_status == "skipped":
        print("Admin creation did not happen: dependencies are missing.\nRun 'pip install bcrypt' and rerun setup.\n")
    elif admin_status == "failed":
        print(
            "Admin creation did not happen: a system, validation, or file error occurred.\n"
            "Check write permissions and configuration for the 'data' directory and rerun setup.\n",
            file=sys.stderr,
        )
        sys.exit(1)
    else:  # handling any unhandled edge case
        print(
            "Admin creation did not happen: a system, validation, or file error occurred.\n"
            "Check write permissions and configuration for the 'data' directory and rerun setup.\n",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
