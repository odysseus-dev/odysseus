"""Existing sensitive-path policy shared by tools and evidence observation.

This is a deny predicate, not an authorization grant or a workspace scope.
"""
import os
import re

CODENAV_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "venv", ".venv", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build",
    ".next", ".cache", "site-packages", ".idea", ".tox",
})

_SENSITIVE_BASENAMES: set[str] = {
    ".ssh", ".gnupg", ".gitconfig",
    ".bashrc", ".bash_profile", ".bash_logout",
    ".zshrc", ".zprofile", ".zshenv",
    ".profile", ".tcshrc", ".cshrc", ".env", ".netrc",
    ".app_key", ".initial_admin_password", "mcp_oauth",
}
_SENSITIVE_FILE_PATTERNS: tuple[str, ...] = (
    "authorized_keys", "id_rsa", "id_dsa", "id_ed25519", "id_ecdsa",
    "id_ed25519_sk", "id_ecdsa_sk",
    "known_hosts", "auth.json", "sessions.json", "vault.json",
    "embedding_endpoint.json", "cookbook_state.json", "integrations.json",
    "telegram.json",
    "app.db", "app.db-wal", "app.db-shm", "app.db-journal",
    "odysseus.db", "odysseus.db-wal", "odysseus.db-shm", "odysseus.db-journal",
    "settings.json",
)
_SAFE_ENV_TEMPLATES_CF = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
})
_SENSITIVE_BASENAMES_CF = frozenset(b.casefold() for b in _SENSITIVE_BASENAMES)
_SENSITIVE_FILE_PATTERNS_CF = frozenset(p.casefold() for p in _SENSITIVE_FILE_PATTERNS)


def _is_sensitive_path(resolved: str) -> bool:
    # Split on both POSIX '/' and Windows '\' regardless of host OS so foreign
    # separators cannot smuggle sensitive components past the deny policy.
    # Strip trailing dots/spaces per segment for Windows filename normalization,
    # and case-fold even on POSIX (default macOS volumes are case-insensitive).
    raw_parts = re.split(r"[/\\]+", str(resolved or ""))
    parts = [p.rstrip(". ").casefold() for p in raw_parts if p]
    if not parts:
        return False
    filename = parts[-1]
    if any(part in _SENSITIVE_BASENAMES_CF for part in parts):
        return True
    if filename in _SENSITIVE_FILE_PATTERNS_CF:
        return True
    if filename.startswith(".env.") and filename not in _SAFE_ENV_TEMPLATES_CF:
        return True
    return False

def git_metadata_directory(path=".", *, dir_fd=None):
    """Recognize Git storage and linked worktree directories under any name."""
    def present(name):
        try:
            os.stat(os.path.join(path, name), dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        except OSError:
            # An inaccessible marker cannot establish a routine write.
            return True
        return True

    return ((present("objects") and present("refs"))
            or (present("commondir") and present("gitdir")))
