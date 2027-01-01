"""Progressive guards for the Harness V2 dependency direction."""

import ast
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_OBSOLETE_COORDINATORS = {"src.agent_loop", "src.clean_agent_preview"}
# Ajax was trained and measured on its own engine, so its one entry point may reach it.
_AJAX_ENGINE_CALL = ("src/ajax_loop.py", "src.clean_agent_preview")
_SOURCE_PACKAGES = ("src", "backend", "routes", "services", "core")


def _module_name(path):
    relative = path.relative_to(_ROOT).with_suffix("")
    parts = list(relative.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolved_imports(path):
    module = ast.parse(path.read_text(encoding="utf-8"), filename=path.as_posix())
    current = _module_name(path)
    package = current if path.name == "__init__.py" else current.rpartition(".")[0]
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                if node.level <= len(base):
                    base = base[: len(base) - node.level + 1]
                    if node.module:
                        base.extend(node.module.split("."))
                    target = ".".join(base)
                else:
                    continue
            else:
                target = node.module or ""
            if target:
                yield target
                # ``from package import submodule`` also imports the submodule.
                for alias in node.names:
                    if alias.name != "*":
                        yield f"{target}.{alias.name}"


def _transitive_legacy_reaches():
    files = [
        path
        for package in _SOURCE_PACKAGES
        for path in (_ROOT / package).rglob("*.py")
    ]
    by_module = {_module_name(path): path for path in files}
    starts = {
        _module_name(path)
        for path in files
        if path.is_relative_to(_ROOT / "src/agent_runtime")
        or path.is_relative_to(_ROOT / "backend/agent")
    }
    reached = set()
    predecessors = {}
    pending = list(starts)
    while pending:
        source = pending.pop()
        if source in reached:
            continue
        reached.add(source)
        path = by_module.get(source)
        if path is None:
            continue
        for target in _resolved_imports(path):
            if target in _OBSOLETE_COORDINATORS:
                if (path.relative_to(_ROOT).as_posix(), target) == _AJAX_ENGINE_CALL:
                    continue
                predecessors[(target, source)] = path.relative_to(_ROOT).as_posix()
                continue
            if target in by_module and target not in reached:
                pending.append(target)
    return predecessors

def _module_references(node):
    if isinstance(node, ast.Import):
        yield from ((alias.name, "static") for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
        if node.module == "src" or (node.level == 2 and node.module is None):
            yield from ((f"src.{alias.name}", "static") for alias in node.names)
        elif node.level == 2 and node.module:
            yield f"src.{node.module}", "static"
        elif not node.level:
            yield node.module, "static"
    elif isinstance(node, ast.Call) and node.args:
        if ast.unparse(node.func) in {"sys.modules.get", "importlib.import_module", "__import__"}:
            if isinstance(node.args[0], ast.Constant):
                yield node.args[0].value, "dynamic"
    elif isinstance(node, ast.Subscript) and ast.unparse(node.value) == "sys.modules":
        if isinstance(node.slice, ast.Constant):
            yield node.slice.value, "dynamic"


def _references_in(*packages):
    for package in packages:
        for path in (_ROOT / package).rglob("*.py"):
            relative = path.relative_to(_ROOT).as_posix()
            module = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
            for node in ast.walk(module):
                for target, kind in _module_references(node):
                    if isinstance(target, str):
                        yield relative, node.lineno, target, kind


def test_canonical_runtime_has_no_obsolete_coordinator_or_route_dependencies():
    references = [
        (path, line, target, kind)
        for path, line, target, kind in _references_in("src/agent_runtime", "backend/agent")
        if target in _OBSOLETE_COORDINATORS or target.split(".")[0] == "routes"
    ]
    assert not references


def test_production_has_no_dynamic_obsolete_coordinator_hooks():
    references = [
        (path, line, target, kind)
        for path, line, target, kind in _references_in("src", "backend", "routes", "services")
        if kind == "dynamic" and target in _OBSOLETE_COORDINATORS
    ]
    assert not references


def test_canonical_runtime_has_no_transitive_obsolete_coordinator_dependencies():
    predecessors = _transitive_legacy_reaches()
    assert not predecessors, predecessors


def test_only_remaining_compatibility_callers_import_legacy_coordinators():
    references = {
        (path, target)
        for path, _line, target, _kind in _references_in(*_SOURCE_PACKAGES)
        if target in _OBSOLETE_COORDINATORS
    }
    assert references <= {
        ("routes/chat_routes.py", "src.agent_loop"),
        _AJAX_ENGINE_CALL,
    }, references
