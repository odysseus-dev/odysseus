"""Every name imported from one of our own modules exists there.

A missing name inside a function or a try block raises only when that line runs,
or is swallowed, so nothing else reports it.
"""
import ast
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("backend", "companion", "core", "mcp_servers", "routes", "scripts", "services", "src")


def _python_files():
    yield from ROOT.glob("*.py")
    for package in PACKAGES:
        yield from (ROOT / package).rglob("*.py")
    for script in (ROOT / "scripts").iterdir():
        if script.is_file() and not script.suffix and "python" in script.read_text(encoding="utf-8").split("\n", 1)[0]:
            yield script


@cache
def _tree(path):
    return ast.parse(path.read_text(encoding="utf-8"))


def _module(name):
    base = ROOT.joinpath(*name.split("."))
    return next((path for path in (base.with_suffix(".py"), base / "__init__.py") if path.is_file()), None)


def _source(path, node):
    if not node.level:
        return node.module or ""
    package = path.relative_to(ROOT).parts[:-node.level]
    return ".".join((*package, *([node.module] if node.module else [])))


@cache
def _names(path):
    """Names a module defines, or None when it builds them at run time."""
    if "sys.modules[" in path.read_text(encoding="utf-8"):
        return None
    found = set()
    for node in ast.walk(_tree(path)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            found.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    source = _module(_source(path, node))
                    exported = _names(source) if source else None
                    if exported is None:
                        return None
                    found |= exported
                found.add((alias.asname or alias.name).split(".")[0])
    return None if "__getattr__" in found else found


def _missing(path):
    for node in ast.walk(_tree(path)):
        if not isinstance(node, ast.ImportFrom):
            continue
        source = _source(path, node)
        if source.split(".")[0] not in PACKAGES:
            continue
        module = _module(source)
        names = _names(module) if module else set()
        if names is None:
            continue
        for alias in node.names:
            if alias.name != "*" and alias.name not in names and not _module(f"{source}.{alias.name}"):
                if module or not ROOT.joinpath(*source.split("."), alias.name).is_dir():
                    yield f"{path.relative_to(ROOT)}:{node.lineno} {source}.{alias.name}"


def test_names_imported_from_our_own_modules_exist():
    assert [entry for path in _python_files() for entry in _missing(path)] == []
