"""Regression tests for core.middleware and core.auth reload isolation.

Verifies that tests clearing cached core modules restore sys.modules and
parent-package attributes afterwards so route dependencies bound at import
time (such as routes.hwfit_routes.require_admin) continue to share the same
core.middleware module and INTERNAL_TOOL_TOKEN as internal tool callers.
"""

import sys

import pytest

from tests import test_reserved_username_admin_escalation as _escalation_tests
from tests import test_s1_hwfit_sealed_contract as _hwfit_contract_tests
from tests.helpers.import_state import clear_module, preserve_import_state
from tests.hwfit_publication_fixtures import publication_catalog  # noqa: F401


def test_escalation_admin_gate_preserves_core_middleware_identity_and_token(tmp_path):
    """Clearing core.middleware in the escalation test must restore the original module."""
    import core
    import core.middleware as middleware_before
    import routes.hwfit_routes as hwfit_routes
    from src.tools._common import _internal_headers

    token_before = middleware_before.INTERNAL_TOOL_TOKEN
    header_name = middleware_before.INTERNAL_TOOL_HEADER
    assert sys.modules["core.middleware"] is middleware_before
    assert core.middleware is middleware_before
    assert hwfit_routes.require_admin.__globals__["INTERNAL_TOOL_TOKEN"] == token_before

    with preserve_import_state("core.middleware", "core.auth"):
        with pytest.MonkeyPatch.context() as esc_mp:
            _escalation_tests.test_legacy_reserved_username_session_cannot_pass_admin_gate(
                tmp_path, esc_mp
            )

        assert sys.modules["core.middleware"] is middleware_before
        assert core.middleware is middleware_before
        assert sys.modules["core.middleware"].INTERNAL_TOOL_TOKEN == token_before
        assert _internal_headers()[header_name] == token_before


def test_escalation_admin_gate_restores_absent_core_middleware(tmp_path):
    """When core.middleware was absent before the test, it must be absent afterwards."""
    import core
    import core.middleware  # ensure restored to a real module after this test

    with preserve_import_state("core.middleware", "core.auth"):
        clear_module("core.middleware")
        assert "core.middleware" not in sys.modules
        assert not hasattr(core, "middleware")

        with pytest.MonkeyPatch.context() as esc_mp:
            _escalation_tests.test_legacy_reserved_username_session_cannot_pass_admin_gate(
                tmp_path, esc_mp
            )

        assert "core.middleware" not in sys.modules
        assert not hasattr(core, "middleware")


def test_escalation_helpers_preserve_core_auth_identity(tmp_path):
    """Clearing core.auth in escalation helpers must restore the original module."""
    import core
    import core.auth as auth_before

    assert sys.modules["core.auth"] is auth_before
    assert core.auth is auth_before

    with preserve_import_state("core.auth"):
        _escalation_tests._fresh_auth_manager(tmp_path)
        assert sys.modules["core.auth"] is auth_before
        assert core.auth is auth_before

        _escalation_tests.test_token_cache_owner_normalization_requires_current_user()
        assert sys.modules["core.auth"] is auth_before
        assert core.auth is auth_before


@pytest.mark.asyncio
async def test_hwfit_sealed_read_succeeds_after_escalation_admin_gate(
    tmp_path,
    publication_catalog,  # noqa: F811
    monkeypatch,
):
    """Deterministic ordering regression: hwfit import -> escalation gate -> hwfit sealed read."""
    import core
    import core.middleware as middleware_before
    import routes.hwfit_routes as hwfit_routes

    token_before = middleware_before.INTERNAL_TOOL_TOKEN
    assert hwfit_routes.require_admin.__globals__["INTERNAL_TOOL_TOKEN"] == token_before

    with preserve_import_state("core.middleware", "core.auth"):
        # Step 1: force the escalation test's module clearing to run after
        # routes.hwfit_routes has already bound require_admin at import time.
        with pytest.MonkeyPatch.context() as esc_mp:
            _escalation_tests.test_legacy_reserved_username_session_cannot_pass_admin_gate(
                tmp_path, esc_mp
            )

        # Step 2: run the real sealed hwfit read contract across the route boundary.
        # On unmodified dev this fails with HTTP 403 {"detail": "Admin only"}
        # because _internal_headers() reads the reloaded module's token while
        # routes.hwfit_routes.require_admin validates against the original token.
        await _hwfit_contract_tests.test_sealed_hwfit_read_reaches_real_ranker(
            publication_catalog, monkeypatch
        )

        assert sys.modules["core.middleware"] is middleware_before
        assert core.middleware is middleware_before
