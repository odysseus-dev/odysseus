"""Resolve native filesystem selectors once, after operation admission.

Resolution produces inert bindings; the dispatcher still owns authority,
TurnContract, security and approval gates. No remote filesystem is resolved here.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path, PureWindowsPath
import secrets
import stat
from urllib.parse import unquote, urlsplit

from src.agent_runtime.authority import ExactOperation
from src.agent_runtime.identity import _is_link_info, _raw_path_has_link
from src.agent_runtime.resources import FileObjectIdentity, FilesystemResource, FilesystemRoot, ResourceIdentityError
from src.path_confinement import canonical_root, confine


NATIVE_FILESYSTEM_TOOLS = frozenset({
    "read_file", "write_file", "edit_file", "apply_patch", "ls", "glob", "grep",
})
_DIRFD_LINK_SUPPORTED = getattr(os, "link", None) in os.supports_dir_fd and os.unlink in os.supports_dir_fd
_DIRECTORY_OPS = {os.open, os.mkdir}


def _has_directory_fds():
    return (_DIRECTORY_OPS <= os.supports_dir_fd
            and all(hasattr(os, name) for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC")))


def _checked_stat(path, kind):
    info = os.lstat(path)
    matches = stat.S_ISDIR(info.st_mode) if kind == "directory" else stat.S_ISREG(info.st_mode)
    if not matches or _is_link_info(Path(path), info):
        raise ResourceIdentityError("Sealed path contains a link or unexpected file type")
    return info


@dataclass(frozen=True)
class _BoundParent:
    """A pinned directory or, without dir_fd, a chain to recheck before each use."""
    fd: int | None
    chain: tuple[tuple[str, FileObjectIdentity], ...] = ()

    def validate(self):
        for path, expected in self.chain:
            info = _checked_stat(path, "directory")
            if (info.st_dev, info.st_ino) != (expected.device, expected.inode):
                raise ResourceIdentityError("Sealed parent directory changed")

    def _path(self, name):
        self.validate()
        return os.path.join(self.chain[-1][0], name)

    def same_directory(self, other):
        if self.fd is None or other.fd is None:
            return self.chain == other.chain
        return os.path.samestat(os.fstat(self.fd), os.fstat(other.fd))

    def stat_file(self, name):
        if self.fd is not None:
            return os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        return _checked_stat(self._path(name), "file")

    def open_existing(self, name, flags, expected, mode=0o666):
        if self.fd is not None:
            return os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=self.fd)
        # Windows cannot pin the directory. Check both the name and the
        # opened object before giving the caller a non-truncating handle.
        before = self.stat_file(name)
        if (before.st_dev, before.st_ino) != expected:
            raise ResourceIdentityError("Sealed filesystem identity changed")
        return self._checked_open(name, flags, mode, before)

    def create(self, name, mode):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if self.fd is not None:
            return os.open(name, flags | os.O_CLOEXEC, mode, dir_fd=self.fd)
        return self._checked_open(name, flags, mode)

    def _checked_open(self, name, flags, mode, before=None):
        fd = os.open(self._path(name), flags | getattr(os, "O_BINARY", 0), mode)
        try:
            opened = os.fstat(fd)
            if ((before is not None and not os.path.samestat(before, opened))
                    or not os.path.samestat(opened, self.stat_file(name))
                    or (before is None and opened.st_nlink != 1)):
                raise ResourceIdentityError("Sealed filesystem identity changed during open")
            return fd
        except BaseException:
            os.close(fd)
            raise

    def link(self, source, target):
        if self.fd is not None:
            os.link(source, target, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
        else:
            os.link(self._path(source), self._path(target))

    def rename(self, source, target):
        if self.fd is not None:
            os.rename(source, target, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        else:
            os.rename(self._path(source), self._path(target))

    def unlink(self, name):
        if self.fd is not None:
            os.unlink(name, dir_fd=self.fd)
        else:
            os.unlink(self._path(name))

    def sync(self):
        if self.fd is not None:
            os.fsync(self.fd)


def _checked_parent(resource, relative, create_parents, created_parents):
    observed = {ancestor.path: ancestor.identity for ancestor in resource.ancestors}
    chain = [(resource.root.path, resource.root.identity)]
    for part in relative[:-1]:
        path = os.path.join(chain[-1][0], part)
        expected = observed.get(path)
        if expected is None and created_parents is not None:
            expected = created_parents.get(path)
        if expected is None:
            if not create_parents:
                raise ResourceIdentityError("Sealed parent directory is missing")
            _BoundParent(None, tuple(chain)).validate()
            os.mkdir(path)
            info = _checked_stat(path, "directory")
            expected = FileObjectIdentity(info.st_dev, info.st_ino, "directory")
            if created_parents is not None:
                created_parents[path] = expected
        chain.append((path, expected))
    parent = _BoundParent(None, tuple(chain))
    parent.validate()
    return parent


def _create_stage(parent, mode):
    """Prefer unnamed Linux staging. Only unsupported features allow a retry."""
    if parent.fd is not None and hasattr(os, "O_TMPFILE") and os.path.isdir("/proc/self/fd"):
        try:
            return os.open(".", os.O_TMPFILE | os.O_WRONLY | os.O_CLOEXEC, mode, dir_fd=parent.fd), None
        except OSError as error:
            if error.errno not in {errno.EOPNOTSUPP, errno.EINVAL, errno.EISDIR, errno.ENOSYS}:
                raise
    name = ".odysseus-write-" + secrets.token_hex(16)
    return parent.create(name, mode & 0o600), name


def _remove_stage(parent, name, info):
    if not os.path.samestat(info, parent.stat_file(name)):
        raise ResourceIdentityError("Staged file identity changed")
    parent.unlink(name)


def local_pdf_selector(content):
    """Recognize local PDF input without resolving a path or doing I/O."""
    raw = content.strip() if isinstance(content, str) else ""
    args = json.loads(raw) if raw.startswith("{") else content if isinstance(content, dict) else {}
    if not isinstance(args, dict):
        return None
    local = args.get("path")
    url = args.get("url")
    if local and url and local != url:
        raise ValueError("pdf_extract requires one PDF source")
    source = local or url or raw.partition("\n")[0]
    if not isinstance(source, str):
        raise ValueError("PDF source must be a string")
    source = source.strip()
    if source.lower().startswith("file://"):
        parsed = urlsplit(source)
        if parsed.netloc not in {"", "localhost"} or parsed.query or parsed.fragment:
            raise ValueError("Invalid local PDF URL")
        return unquote(parsed.path)
    # The reader accepts these forms on every system, so the answer must not
    # depend on what this system calls an absolute path.
    if PureWindowsPath(source).anchor or (local and "://" not in source):
        return source
    return None


def requires_filesystem_binding(operation):
    return operation.tool in NATIVE_FILESYSTEM_TOOLS or (
        operation.tool == "pdf_extract" and local_pdf_selector(operation.input) is not None)


def _require_access(path, mode):
    # This is an early refusal. The producer's descriptor and permission
    # checks still govern the eventual open, publication or replacement.
    if not os.access(path, mode, effective_ids=os.access in os.supports_effective_ids,
                     follow_symlinks=os.access not in os.supports_follow_symlinks):
        raise PermissionError("The sealed filesystem target or parent is not accessible for this write")


@dataclass(frozen=True)
class ResourceBinding:
    role: str
    resource: FilesystemResource

    def __post_init__(self):
        if self.role not in {"source", "target", "destination", "search_root"} or not isinstance(self.resource, FilesystemResource):
            raise ValueError("Malformed operation resource binding")


@dataclass(frozen=True)
class BoundFilesystemOperation:
    operation: ExactOperation
    execution_input: str
    bindings: tuple[ResourceBinding, ...]
    # Empty only for inert proposal resolution without an originating request.
    request_id: str = ""

    def __post_init__(self):
        if (not isinstance(self.operation, ExactOperation)
                or not isinstance(self.execution_input, str)
                or not isinstance(self.bindings, tuple) or not self.bindings
                or any(not isinstance(b, ResourceBinding) for b in self.bindings)):
            raise ValueError("Malformed resource-bound operation")
        if not isinstance(self.request_id, str) or any(c in self.request_id for c in ("\0", "\n", "\r")):
            raise ValueError("Malformed resource operation request identity")
        if (self.operation.action in {"move", "rename"}
                and (len(self.bindings) != 2 or {b.role for b in self.bindings} != {"source", "destination"}
                     or len({b.resource.path for b in self.bindings}) != 2
                     or next(b for b in self.bindings if b.role == "source").resource.identity is None)):
            raise ValueError("Move/rename must bind distinct source and destination")

    @property
    def write_intent(self):
        """Trusted original intent; execution_input only normalizes the path."""
        if self.operation.tool != "write_file":
            return None
        from src.agent_tools.filesystem_tools import _parse_write_intent
        return _parse_write_intent(self.operation.input)

    def validate(self):
        for binding in self.bindings:
            binding.resource.validate()

    def to_dict(self):
        return {"request_id": self.request_id, "tool": self.operation.transport_tool, "input": self.operation.input,
                "execution_input": self.execution_input,
                "bindings": [{"role": b.role, "resource": b.resource.to_dict()} for b in self.bindings]}

    def resolve_path(self, selector, *, search=False):
        """Consume declared canonical targets; permit bounded search descendants."""
        if not isinstance(selector, str):
            raise ValueError("Resource selector must be a string")
        value = selector.strip()
        for binding in self.bindings:
            resource = binding.resource
            if value == resource.path or (search and not value and binding.role == "search_root"):
                resource.validate()
                return resource.path
        if not search:
            for binding in self.bindings:
                resource = binding.resource
                if binding.role == "search_root" and resource.identity.kind == "directory":
                    resource.validate()
                    try:
                        path = confine(resource.path, value)
                        return FilesystemResource.resolve(resource.root, path).path
                    except (ValueError, OSError, RuntimeError):
                        continue
        raise ValueError("Path is not declared by the resource-bound operation")

    @contextmanager
    def _open_parent(self, selector, *, create_parents=False, read_only=False, created_parents=None):
        """Pin the sealed parent when supported, otherwise recheck its entire chain."""
        # A patch can add multiple files under the same directories that it
        # creates during this dispatch. Only those newly observed inodes may
        # extend the original sealed ancestor chains.
        path = self.resolve_path(selector) if created_parents is None else selector
        binding = next((b for b in self.bindings if b.resource.path == path), None)
        allowed_roles = {"source", "target", "destination"} if read_only else {"target", "destination"}
        if binding is None or binding.role not in allowed_roles:
            raise ResourceIdentityError("Sealed file has no matching operation role")
        if read_only and (create_parents or binding.resource.identity is None):
            raise ResourceIdentityError("Sealed read requires an existing file")
        resource = binding.resource
        relative = Path(path).relative_to(resource.root.path).parts
        if not relative:
            raise ResourceIdentityError("Filesystem root is not a file target")
        if not _has_directory_fds():
            parent = _checked_parent(resource, relative, create_parents, created_parents)
            yield parent, relative[-1], resource
            return
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        root_fd = os.open(resource.root.path, directory_flags)
        current_fd = root_fd
        try:
            self._require_identity(current_fd, resource.root.identity)
            observed = {ancestor.path: ancestor.identity for ancestor in resource.ancestors}
            current_path = resource.root.path
            for part in relative[:-1]:
                next_path = os.path.join(current_path, part)
                expected = observed.get(next_path)
                if expected is None and created_parents is not None:
                    expected = created_parents.get(next_path)
                if expected is None:
                    if not create_parents:
                        raise ResourceIdentityError("Sealed parent directory is missing")
                    try:
                        os.mkdir(part, dir_fd=current_fd)
                        os.fsync(current_fd)
                    except FileExistsError as error:
                        raise ResourceIdentityError("Missing parent changed before creation") from error
                next_fd = os.open(part, directory_flags, dir_fd=current_fd)
                try:
                    if expected is not None:
                        self._require_identity(next_fd, expected)
                    elif created_parents is not None:
                        info = os.fstat(next_fd)
                        created_parents[next_path] = FileObjectIdentity(info.st_dev, info.st_ino, "directory")
                except BaseException:
                    os.close(next_fd)
                    raise
                if current_fd != root_fd:
                    os.close(current_fd)
                current_fd = next_fd
                current_path = next_path
            yield _BoundParent(current_fd), relative[-1], resource
        finally:
            if current_fd != root_fd:
                os.close(current_fd)
            os.close(root_fd)

    @contextmanager
    def open_file(self, selector, *, create_parents=False, mode=0o666, read_only=False, write_only=False):
        """Open an existing sealed regular file without accepting a substituted object."""
        if read_only and write_only:
            raise ValueError("File descriptor cannot be both read-only and write-only")
        if create_parents:
            raise ValueError("Existing sealed file cannot create parents")
        path = self.resolve_path(selector)
        binding = next((b for b in self.bindings if b.resource.path == path), None)
        if binding is not None and binding.resource.identity is None:
            raise ResourceIdentityError("Sealed missing target requires atomic publication")
        with self._open_parent(selector, create_parents=create_parents, read_only=read_only) as (parent, name, resource):
            access = os.O_RDONLY if read_only else os.O_WRONLY if write_only else os.O_RDWR
            expected = (resource.identity.device, resource.identity.inode)
            target_fd = parent.open_existing(name, access, expected, mode)
            try:
                self._require_identity(target_fd, resource.identity)
                if not read_only and os.fstat(target_fd).st_nlink != 1:
                    raise ResourceIdentityError("Sealed write target has another link")
                yield target_fd
            finally:
                os.close(target_fd)

    def publish_new_file(self, selector, content: bytes, *, create_parents=False, mode=0o666):
        """Publish complete bytes for a sealed missing target without replacement."""
        if not isinstance(content, bytes):
            raise TypeError("Published file content must be bytes")
        if not hasattr(os, "link") or (_has_directory_fds() and not _DIRFD_LINK_SUPPORTED):
            raise ResourceIdentityError("Descriptor-bound atomic publication is unavailable")
        with self._open_parent(selector, create_parents=create_parents) as (parent, name, resource):
            if resource.identity is not None:
                raise ResourceIdentityError("Atomic publication requires a sealed missing target")
            stage_fd, stage = _create_stage(parent, mode)
            info = None
            try:
                info = os.fstat(stage_fd)
                remaining = memoryview(content)
                while remaining:
                    written = os.write(stage_fd, remaining)
                    if written <= 0:
                        raise OSError("Staged file write made no progress")
                    remaining = remaining[written:]
                os.fsync(stage_fd)
                if stage is None:
                    os.link(f"/proc/self/fd/{stage_fd}", name,
                            dst_dir_fd=parent.fd, follow_symlinks=True)
                else:
                    if parent.fd is None:
                        # Windows cannot unlink a stage held open by the CRT.
                        closing, stage_fd = stage_fd, None
                        os.close(closing)
                    staged = parent.stat_file(stage)
                    if not os.path.samestat(info, staged) or staged.st_nlink != 1:
                        raise ResourceIdentityError("Staged file identity changed")
                    parent.link(stage, name)
                    _remove_stage(parent, stage, info)
                    stage = None
                parent.sync()
                published = FilesystemResource.resolve(resource.root, resource.path)
                if (published.path != resource.path or published.identity !=
                        FileObjectIdentity(info.st_dev, info.st_ino, "file")):
                    raise ResourceIdentityError("Published file is not visible at the sealed target")
                return published.identity
            finally:
                try:
                    if stage_fd is not None:
                        os.close(stage_fd)
                finally:
                    if stage is not None and info is not None:
                        _remove_stage(parent, stage, info)

    @staticmethod
    def _require_identity(fd, expected):
        info = os.fstat(fd)
        kind = "file" if stat.S_ISREG(info.st_mode) else "directory" if stat.S_ISDIR(info.st_mode) else None
        if kind is None or FileObjectIdentity(info.st_dev, info.st_ino, kind) != expected:
            raise ResourceIdentityError("Sealed filesystem identity changed")


def _resolve(roots, selector, *, workspace, allow_missing):
    if not isinstance(selector, str) or not selector.strip():
        raise ValueError("Resource path is required and must be a string")
    value = selector.strip()
    # The virtual alias belongs to the request workspace, even when a child
    # narrows its root to a subdirectory of that workspace.
    if value == "/workspace" or value.startswith("/workspace/"):
        if not workspace:
            raise ValueError("Workspace alias has no server-owned workspace")
        base = canonical_root(workspace)
        value = base if value == "/workspace" else os.path.join(base, value[len("/workspace/"):])
    elif not os.path.isabs(os.path.expanduser(value)):
        if workspace:
            value = os.path.join(canonical_root(workspace), value)
        elif len(roots) == 1:
            value = os.path.join(roots[0].path, value)
        else:
            raise ValueError("Relative resource path has no unambiguous server root")
    for root in roots:
        try:
            if not _has_directory_fds() and _raw_path_has_link(value, root.path, Path(root.path)):
                continue
            return FilesystemResource.resolve(root, value, allow_missing=allow_missing)
        except (ValueError, OSError, RuntimeError):
            continue
    boundary = "the workspace" if workspace else "the sealed roots"
    raise ValueError(f"Resource path is outside {boundary}, sensitive, missing or changed")


def resolve_filesystem_operation(operation, *, roots, workspace="", request_id=""):
    """Server adapter. This does not grant the operation or authorize its roots."""
    if not isinstance(operation, ExactOperation) or not requires_filesystem_binding(operation):
        raise ValueError("Operation has no native filesystem adapter")
    if (not isinstance(roots, tuple) or not roots
            or any(not isinstance(r, FilesystemRoot) for r in roots)):
        raise ValueError("Native filesystem operation requires a sealed resource root")
    content = operation.input
    if operation.tool == "write_file":
        from src.agent_tools.filesystem_tools import _parse_write_intent
        original_path, _, section, _ = _parse_write_intent(content)
        if not section:
            raise ValueError("write_file: content required; missing content section")
        if original_path.endswith(("/", "\\")):
            raise ValueError("write_file: target is a directory")
    args = json.loads(content) if content.lstrip().startswith("{") else None
    if args is not None and not isinstance(args, dict):
        raise ValueError("Filesystem input must be an object")
    bindings = []

    def bind(selector, role, *, missing=False):
        resource = _resolve(roots, selector, workspace=workspace, allow_missing=missing)
        if role in {"target", "destination"}:
            from src.tool_execution import require_not_own_code
            require_not_own_code(resource.path)
        bindings.append(ResourceBinding(role, resource))
        return resource.path

    tool = operation.tool
    if tool == "pdf_extract":
        path = bind(local_pdf_selector(content), "source")
        if Path(path).suffix.casefold() != ".pdf":
            raise ValueError("Local PDF source must be a .pdf file")
        query = args.get("query") if args is not None else ", ".join(content.splitlines()[1:])
        execution_input = json.dumps({"path": path, "query": query}, allow_nan=False)
    elif tool == "apply_patch":
        from src.agent_tools.filesystem_tools import _parse_agent_patch
        if args is None:
            patch = content
        else:
            variants = [args[k] for k in ("patch_text", "patchText", "patch") if k in args]
            if not variants or any(not isinstance(p, str) or p != variants[0] for p in variants):
                raise ValueError("Patch requires one unambiguous patch_text")
            patch = variants[0]
        ops = _parse_agent_patch(patch)
        paths = [bind(op["path"], "destination" if op["kind"] == "add" else "target",
                      missing=op["kind"] == "add") for op in ops]
        objects = [b.resource.identity for b in bindings if b.resource.identity is not None]
        if len(set(paths)) != len(paths) or len(set(objects)) != len(objects):
            raise ValueError("Patch targets resolve to the same resource")
        path_iter = iter(paths)
        lines = patch.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        for i, line in enumerate(lines):
            for marker in ("*** Add File: ", "*** Update File: ", "*** Delete File: "):
                if line.startswith(marker):
                    lines[i] = marker + next(path_iter)
                    break
        execution_input = json.dumps({"patch_text": "\n".join(lines)}, sort_keys=True)
    else:
        search = tool in {"ls", "glob", "grep"}
        if args is None:
            if tool == "write_file":
                path, _, body = content.partition("\n")
                args = {"path": path.strip(), "content": body}
            elif tool == "edit_file":
                raise ValueError("edit_file requires a JSON object")
            elif tool in {"glob", "grep"}:
                args = {"pattern": content.strip()}
            else:
                args = {"path": content.split("\n", 1)[0].strip()}
        selector = args.get("path", "" if search else None)
        if search and selector == "":
            if workspace:
                selector = canonical_root(workspace)
            elif len(roots) == 1:
                selector = roots[0].path
            else:
                raise ValueError("Search root is unresolved")
        args["path"] = bind(selector, "search_root" if search else
                            "source" if tool == "read_file" else "destination" if tool == "write_file" else "target",
                            missing=tool in {"write_file", "read_file"})
        execution_input = json.dumps(args, sort_keys=True, allow_nan=False)
    bound = BoundFilesystemOperation(operation, execution_input, tuple(bindings), request_id)
    bound.validate()
    if tool in {"write_file", "edit_file", "apply_patch"}:
        for binding in bindings:
            resource = binding.resource
            if tool == "apply_patch" or resource.identity is None:
                _require_access(resource.ancestors[-1].path, os.W_OK | os.X_OK)
                if tool == "apply_patch" and resource.identity is not None:
                    _require_access(resource.path, os.R_OK)
            else:
                _require_access(resource.path, os.W_OK | (os.R_OK if tool == "edit_file" else 0))
    return bound


_ACTIVE: ContextVar[BoundFilesystemOperation | None] = ContextVar("resource_operation", default=None)


def active_resource_operation():
    return _ACTIVE.get()


@contextmanager
def bind_resource_operation(operation):
    if operation is not None and not isinstance(operation, BoundFilesystemOperation):
        raise TypeError("Resource operation must be server-owned")
    if operation is not None:
        operation.validate()
    token = _ACTIVE.set(operation)
    try:
        yield operation
    finally:
        _ACTIVE.reset(token)
