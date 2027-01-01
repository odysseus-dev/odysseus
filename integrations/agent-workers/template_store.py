"""Admin-installed web starters. Never execute source or accept raw Compose definitions."""

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import shutil
import stat
from tempfile import mkdtemp, NamedTemporaryFile


@dataclass(frozen=True)
class Template:
    id: str
    title: str
    description: str
    extends: str
    directory: Path
    services: tuple[str, ...]

    @property
    def compose_file(self) -> Path:
        return self.directory / "compose.json"


_BASES = ("modern-web", "internal-tools")
_RESERVED = {"worker", "app", "backend", "builder", "jobs", "db", "cache", "view",
             "egress", "site", "localhost", "host", "gateway", "database", "lab", "edge", "outside"}
_IMAGE = re.compile(
    r"(?:[a-z0-9]+(?:[.-][a-z0-9]+)*:[0-9]{1,5}/)?"
    r"[a-z0-9]+(?:[._/-][a-z0-9]+)*(?::[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127})?"
    r"(?:@sha256:[a-f0-9]{64})?"
)
_MANIFEST = Path("template.json")
_COMPOSE = Path("compose.json")
_LIMIT = 16 * 1024 * 1024
_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", re.IGNORECASE)


def _identifier(name):
    if (not isinstance(name, str) or len(name) > 40 or _DEVICE.fullmatch(name)
            or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name)):
        raise ValueError("Use a lowercase name starting with a letter, up to 40 letters, digits and hyphens.")
    return name


def _compose(services):
    if not isinstance(services, dict) or len(services) > 8:
        raise ValueError("Use an object with up to eight optional services.")
    result = {}
    for name, service in services.items():
        if _identifier(name) in _RESERVED:
            raise ValueError(f"Service name {name} is reserved.")
        if not isinstance(service, dict) or set(service) != {"image"}:
            raise ValueError("An additional service accepts only an image.")
        image = service["image"]
        if (not isinstance(image, str) or len(image) > 255 or not _IMAGE.fullmatch(image)
                or "agent-workers/" in image):
            raise ValueError(f"Invalid or reserved container image for {name}.")
        result[name] = {
            "image": image, "networks": ["lab"], "user": "1000:1000",
            "read_only": True, "tmpfs": ["/tmp:size=64m,mode=1777"],
            "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"],
            "mem_limit": "256m", "pids_limit": 128, "cpus": 1, "restart": "unless-stopped",
        }
    return json.dumps({"services": result}, sort_keys=True).encode() + b"\n"


def _plain(info, *, directory=False, trusted=False):
    regular = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not regular or (os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Templates require ordinary directories and files without links.")
    if trusted and os.name == "posix" and (info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022):
        raise ValueError("The installed template must be controlled by the administrator.")


def _directory(path):
    path = Path(path).absolute()
    for parent in (*reversed(path.parents), path):
        _plain(parent.lstat(), directory=True)
    return path


def _walk(directory):
    def fail(error):
        raise error
    if os.name == "posix":
        # Resolve names relative to each open directory, even if the source is being moved.
        yield from os.fwalk(directory, onerror=fail)
    else:
        for folder, dirs, files in os.walk(directory, onerror=fail):
            yield folder, dirs, files, None


def _snapshot(directory, *, installed, metadata_only):
    """Read the exact bytes to install in one bounded pass, rejecting special files before opening."""
    contents = {}
    # The generated Compose file is outside the source quota.
    remaining, count = _LIMIT, -int(installed)
    for folder, dirs, files, fd in _walk(directory):
        relative = Path(folder).relative_to(directory)
        if not relative.parts:
            allowed = {"template.json", "compose.json"} if installed else {"template.json"}
            if set(files) != allowed or set(dirs) - {"frontend", "backend"}:
                raise ValueError("Expected template.json and optional frontend/ and backend/ folders.")
        count += len(dirs) + len(files)
        if count > 512 or len(relative.parts) > 12:
            raise ValueError("Template exceeds 512 entries or 12 levels of directories.")
        for name in dirs + files:
            if (not re.fullmatch(r"[a-zA-Z0-9_@][a-zA-Z0-9_.+@-]{0,127}", name)
                    or name.endswith(".") or name.casefold() == "node_modules" or _DEVICE.fullmatch(name)):
                raise ValueError("Use portable source filenames without hidden files or node_modules.")
            path = name if fd is not None else Path(folder) / name
            info = os.lstat(path, dir_fd=fd)
            _plain(info, directory=name in dirs, trusted=installed)
            if name in dirs:
                continue
            generated = installed and relative / name == _COMPOSE
            limit = 32768 if generated else min(remaining, 32768) if not relative.parts else remaining
            if info.st_size > limit:
                raise ValueError("Template exceeds 16 MiB or its manifest exceeds 32 KiB.")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(path, flags, dir_fd=fd), "rb") as stream:
                opened = os.fstat(stream.fileno())
                _plain(opened, trusted=installed)
                if not os.path.samestat(info, opened):
                    raise ValueError("Template changed during validation.")
                data = stream.read(info.st_size + 1)
            if len(data) != info.st_size:
                raise ValueError("Template changed during validation.")
            contents[relative / name] = data
            if not generated:
                remaining -= len(data)
        if metadata_only:
            dirs.clear()
    return contents


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key in template.json.")
    return result


def _load(source, *, installed=False, metadata_only=False):
    directory = _directory(source)
    _plain(directory.lstat(), directory=True, trusted=installed)
    files = _snapshot(directory, installed=installed, metadata_only=metadata_only)
    try:
        data = json.loads(files[_MANIFEST].decode("utf-8"), object_pairs_hook=_unique)
    except (KeyError, ValueError, RecursionError) as exc:
        raise ValueError("Invalid template.json.") from exc
    if not isinstance(data, dict) or set(data) - {"id", "title", "description", "extends", "services"}:
        raise ValueError("Only id, title, description, extends and services are supported.")
    name = _identifier(data.get("id"))
    if name in (*_BASES, "wordpress", "guestbook", "storage", "custom") or (installed and directory.name != name):
        raise ValueError("Reserved or mismatched template ID.")
    if data.get("extends") not in _BASES:
        raise ValueError("Extend modern-web or internal-tools.")
    for key, limit in (("title", 60), ("description", 240)):
        value = data.get(key, "")
        if (not isinstance(value, str) or not value.isprintable() or len(value) > limit
                or (key == "title" and not value.strip())):
            raise ValueError(f"Use a printable {key} up to {limit} characters.")
    services = data.get("services", {})
    compose = _compose(services)
    if installed and files.get(_COMPOSE) != compose:
        raise ValueError("Installed Compose file does not match the approved service definitions.")
    files[_COMPOSE] = compose
    return Template(name, data["title"].strip(), data.get("description", "").strip(), data["extends"],
                    directory, tuple(services)), files


def validate(source: Path) -> Template:
    """Validate an unpacked source folder without installing or executing it."""
    return _load(source)[0]


def extensions(root: Path) -> dict[str, Template]:
    """List usable manifests. Broken entries must not prevent access to other workers."""
    registry = Path(root) / "apps/custom"
    try:
        _plain(_directory(registry).lstat(), directory=True, trusted=True)
        entries = sorted(registry.iterdir())
    except (OSError, ValueError):
        return {}
    result = {}
    for path in entries:
        try:
            _identifier(path.name)
            if (registry.parent / (path.name + ".yaml")).exists():
                continue
            template, _ = _load(path, installed=True, metadata_only=True)
            result[template.id] = template
        except (OSError, ValueError):
            continue
    return result


def install(root: Path, source: Path) -> Template:
    """Publish a private snapshot by rename. Existing IDs are never replaced."""
    template, files = _load(source)
    apps = _directory(root) / "apps"
    apps.mkdir(mode=0o755, exist_ok=True)
    _plain(apps.lstat(), directory=True, trusted=True)
    registry = apps / "custom"
    registry.mkdir(mode=0o700, exist_ok=True)
    _plain(registry.lstat(), directory=True, trusted=True)
    target = registry / template.id
    if target.exists() or target.is_symlink() or (apps / (template.id + ".yaml")).exists():
        raise ValueError("Template ID is already installed. Choose a new ID.")
    staging = Path(mkdtemp(prefix=".install-", dir=registry))
    try:
        for relative, data in files.items():
            out = staging / relative
            parent = staging
            for name in relative.parts[:-1]:
                parent = parent / name
                parent.mkdir(mode=0o700, exist_ok=True)
            with out.open("xb") as f:
                f.write(data)
            if os.name == "posix":
                out.chmod(0o400)
        staging.rename(target)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return replace(template, directory=target)


def _worker_access(path, *, folder=False):
    if os.name == "posix" and os.geteuid() == 0:
        os.chown(path, 1000, 1000)
        path.chmod(0o755 if folder else 0o644)
    else:
        path.chmod(0o777 if folder else 0o666)


def seed(template: Template, workspace_path: Path) -> None:
    """Overlay only validated sources onto a freshly seeded, not-yet-running worker."""
    current, files = _load(template.directory, installed=True)
    if current != template:
        raise ValueError("Template changed before worker creation.")
    workspace = _directory(workspace_path)
    for relative, data in files.items():
        if relative in (_MANIFEST, _COMPOSE):
            continue
        folder = workspace
        for name in relative.parts[:-1]:
            folder = folder / name
            try:
                folder.mkdir()
            except FileExistsError:
                _plain(folder.lstat(), directory=True)
            else:
                _worker_access(folder, folder=True)
        out = folder / relative.name
        if out.exists() or out.is_symlink():
            _plain(out.lstat())
        temporary = NamedTemporaryFile(dir=folder, delete=False)
        try:
            with temporary:
                temporary.write(data)
            _worker_access(Path(temporary.name))
            os.replace(temporary.name, out)
        finally:
            Path(temporary.name).unlink(missing_ok=True)
