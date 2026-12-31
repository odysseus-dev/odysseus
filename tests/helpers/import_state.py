"""Shared helper for saving and restoring Python import state in tests.

Use ``preserve_import_state`` as a context manager around any block that needs
to mutate ``sys.modules`` or parent-package attributes temporarily. On exit
(normal or exception), every named module is restored to exactly the state it
had before the block — present, absent, or carrying a parent-package attribute.

Use ``clear_module`` to drop a single module from both ``sys.modules`` and its
parent-package attribute (e.g. before forcing a fresh import inside the block).

Use ``clear_fake_database_modules`` to evict a *stubbed* ``core.database`` (and
its companion ``src.database``) that another test left in import state, without
touching a real ``core.database`` loaded from disk.

Use ``clear_fake_endpoint_resolver_modules`` to evict a *stubbed*
``src.endpoint_resolver`` (and the route modules that imported it) that another
test left in import state, without touching a real ``src.endpoint_resolver``
loaded from disk.

Background: importing ``routes.session_routes`` also sets ``session_routes`` on
the parent ``routes`` package object. A ``from routes import session_routes``
or ``import routes.session_routes as X`` statement resolves through that parent
attribute, so restoring ``sys.modules`` alone is not sufficient — the parent
attribute must be restored too. This helper handles both.

Restoration in ``preserve_import_state`` is two-phased: all ``sys.modules``
entries are written back first, then all parent-package attributes. This means
parent-attr restoration always resolves the parent through the already-restored
``sys.modules``, so results are deterministic regardless of argument order —
safe for callers that pass both a parent package and a child module.
"""

import sys
import types
from contextlib import contextmanager

_ABSENT = object()


def _save_one(dotted_name):
    saved_mod = sys.modules.get(dotted_name, _ABSENT)
    pkg_name, _, attr = dotted_name.rpartition(".")
    pkg = sys.modules.get(pkg_name)
    saved_attr = getattr(pkg, attr, _ABSENT) if pkg is not None else _ABSENT
    return saved_mod, saved_attr


def _restore_parent_attr(dotted_name, saved_attr):
    pkg_name, _, attr = dotted_name.rpartition(".")
    pkg = sys.modules.get(pkg_name)
    if pkg is None:
        return
    if saved_attr is _ABSENT:
        if hasattr(pkg, attr):
            delattr(pkg, attr)
    else:
        setattr(pkg, attr, saved_attr)


def _restore_one(dotted_name, saved_mod, saved_attr):
    if saved_mod is _ABSENT:
        sys.modules.pop(dotted_name, None)
    else:
        sys.modules[dotted_name] = saved_mod
    _restore_parent_attr(dotted_name, saved_attr)


def clear_module(dotted_name):
    """Remove a module from sys.modules and its parent-package attribute."""
    _restore_one(dotted_name, _ABSENT, _ABSENT)


def clear_fake_database_modules():
    """Evict a *stubbed* ``core.database`` (and ``src.database``) from import state.

    Test-only. Some tests install a fake ``core.database`` — a stub module with
    no on-disk ``__file__`` — into ``sys.modules`` and onto the ``core`` package.
    A later test that needs the real database module must evict that stub first,
    or its ``import core.database`` resolves to the fake.

    This is deliberately conservative and mirrors the per-file helpers it
    replaces:

    * It acts only when ``core.database`` is a fake/stub, detected by a missing
      string ``__file__``. A real ``core.database`` loaded from disk is left
      untouched, as is the case where nothing is cached.
    * When it does act, it also drops the cached ``src.database`` entry.
    * It removes the ``core.database`` parent-package attribute only when that
      attribute is the same fake object being evicted.
    """
    parent = sys.modules.get("core")
    attr = getattr(parent, "database", None) if parent is not None else None
    mod = sys.modules.get("core.database") or attr
    if mod is None or isinstance(getattr(mod, "__file__", None), str):
        return
    sys.modules.pop("core.database", None)
    sys.modules.pop("src.database", None)
    if parent is not None and attr is mod:
        delattr(parent, "database")


def clear_fake_endpoint_resolver_modules(*extra_modules):
    """Evict a *stubbed* ``src.endpoint_resolver`` (and dependent route modules).

    Test-only. Several route tests need the *real* ``src.endpoint_resolver`` URL
    helpers, but another test may have installed a fake — a stub module with no
    on-disk ``__file__`` — into ``sys.modules`` and onto the ``src`` package
    during collection. The route modules (``routes.model_routes`` and any extras
    passed in, e.g. ``routes.chat_routes``) get cached against that fake on first
    import, so they must be evicted too.

    Conservative, mirroring ``clear_fake_database_modules`` and the per-file
    guards it replaces:

    * It acts only when ``src.endpoint_resolver`` is a fake/stub, detected by a
      falsy ``__file__`` (missing, ``None``, or empty string) — exactly the
      truthiness check the old inline guards used. A real resolver loaded from
      disk carries a truthy ``__file__`` and is left untouched, as is the case
      where nothing is cached. When the resolver is real, the dependent route
      modules are left untouched too.
    * When it does act, it drops ``routes.model_routes`` plus every name in
      ``extra_modules``.
    * It removes the ``src.endpoint_resolver`` parent-package attribute only when
      that attribute is the same fake object being evicted.

    Behavior delta vs. the old bare ``sys.modules.pop(...)`` guards: dependent
    modules are dropped via :func:`clear_module`, which also clears the parent
    ``routes`` package attribute (e.g. ``routes.model_routes``), not just the
    ``sys.modules`` entry. This prevents a stale parent attribute from shadowing
    the fresh import — the same parent-attr handling the rest of this helper
    family already applies.
    """
    parent = sys.modules.get("src")
    attr = getattr(parent, "endpoint_resolver", None) if parent is not None else None
    mod = sys.modules.get("src.endpoint_resolver") or attr
    if mod is None or getattr(mod, "__file__", None):
        return
    sys.modules.pop("src.endpoint_resolver", None)
    if parent is not None and attr is mod:
        delattr(parent, "endpoint_resolver")
    clear_module("routes.model_routes")
    for name in extra_modules:
        clear_module(name)


@contextmanager
def preserve_import_state(*module_names):
    """Save and restore sys.modules entries and parent-package attributes.

    Restoration is two-phased: sys.modules entries are written back first,
    then parent-package attributes. This ensures parent-attr restoration always
    sees the correctly restored parent in sys.modules, regardless of argument
    order — safe for callers that pass both a parent and a child module.

    On exit (normal or exception), each named module is restored to its state
    before the block — whether present, absent, or carrying a parent attribute.
    """
    saved = {name: _save_one(name) for name in module_names}
    try:
        yield
    finally:
        # Phase 1: restore all sys.modules entries.
        for name, (saved_mod, _) in saved.items():
            if saved_mod is _ABSENT:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved_mod
        # Phase 2: restore all parent-package attributes.
        for name, (_, saved_attr) in saved.items():
            _restore_parent_attr(name, saved_attr)


# Names under these prefixes are the ones a leaked stub actually breaks: a
# later test doing ``import src.x`` or ``import core.x`` silently gets the
# empty stub instead of the real module.
_GUARDED_PREFIXES = ("src.", "core.")


def realign_package_attributes():
    """Make ``package.module`` and ``sys.modules["package.module"]`` the same module again.

    Tests load a second copy of a module by removing it from ``sys.modules``,
    and monkeypatch puts back only that entry. ``import a.b as x`` reads the
    attribute of the package, so a later test would patch the forgotten copy.
    """
    for name, module in list(sys.modules.items()):
        if not name.startswith(("backend.", "core.", "routes.", "services.", "src.")):
            continue
        package, _, attr = name.rpartition(".")
        current = getattr(sys.modules.get(package), attr, None)
        if isinstance(current, types.ModuleType) and isinstance(module, types.ModuleType) and current is not module:
            setattr(sys.modules[package], attr, module)


def bare_module_stubs():
    """Return the ``src.*``/``core.*`` names currently bound to a bare stub.

    A bare stub is a plain :class:`types.ModuleType` with no on-disk
    ``__file__`` — the object ``types.ModuleType(name)`` produces. That is the
    same "is this a fake?" test the ``clear_fake_*`` helpers above use, so a
    module imported from disk is never reported.

    ``MagicMock`` stand-ins are deliberately out of scope: they answer every
    attribute, so they fail loudly at use rather than silently, and several
    test modules install them on purpose.
    """
    found = set()
    for name, mod in sys.modules.copy().items():
        if not name.startswith(_GUARDED_PREFIXES):
            continue
        if type(mod) is not types.ModuleType:
            continue
        if getattr(mod, "__file__", None):
            continue
        found.add(name)
    return found


def _drop_if_same(dotted_name, expected):
    if sys.modules.get(dotted_name) is expected:
        sys.modules.pop(dotted_name, None)
    pkg_name, _, attr = dotted_name.rpartition(".")
    pkg = sys.modules.get(pkg_name)
    if pkg is not None and getattr(pkg, "__dict__", {}).get(attr) is expected:
        delattr(pkg, attr)


@contextmanager
def import_under_stubs(stub_names, *targets):
    """Import ``targets`` with ``MagicMock`` stubs for heavy modules, then undo exactly that.

    Only modules absent from ``sys.modules`` are stubbed. On exit every stub
    this call installed is removed (with its parent-package attribute), and
    each target that was first imported inside the block is dropped, because
    it captured references to the stubs. Names already imported for real are
    never touched, so the surrounding suite's import state is unchanged.
    Objects imported inside the block keep working for the calling module.
    """
    from unittest.mock import MagicMock

    preexisting = {target: sys.modules.get(target) for target in targets}
    injected = {}
    for name in stub_names:
        if name not in sys.modules:
            injected[name] = sys.modules[name] = MagicMock()
    try:
        yield
    finally:
        for target, before in preexisting.items():
            imported = sys.modules.get(target)
            if before is None and imported is not None:
                _drop_if_same(target, imported)
        for name, stub in injected.items():
            _drop_if_same(name, stub)


def _in_tree(name, prefixes):
    return any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)


@contextmanager
def preserve_module_trees(*prefixes):
    """Restore every module under ``prefixes`` (package and submodules) on exit.

    Use around a block that re-imports a package fresh, for example to get a
    real copy while heavy dependencies are stubbed. Modules first imported in
    the block are dropped, replaced modules are reinstated, and parent-package
    attributes are restored, so the rest of the suite keeps the module objects
    it already holds. Objects imported in the block keep working for the caller.
    """
    saved = {name: module for name, module in sys.modules.items() if _in_tree(name, prefixes)}
    saved_attrs = {name: _save_one(name)[1] for name in saved}
    try:
        yield
    finally:
        for name in [name for name in sys.modules if _in_tree(name, prefixes) and name not in saved]:
            clear_module(name)
        for name, module in saved.items():
            sys.modules[name] = module
        for name, attr in saved_attrs.items():
            _restore_parent_attr(name, attr)
