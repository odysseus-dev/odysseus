"""Controlled identity invalidation; page execution remains unsupported."""
import pytest

from src import browser_identity as browser
from src.agent_runtime.authority import OperationGrant, RequestAuthority
from tests.test_browser_resource_identity import producer, observed  # noqa: F401
from tests.test_approval_lifecycle_concurrency import exact, dispatch


@pytest.mark.parametrize("closure", ["invalidate", "unregister"])
async def test_closed_session_invalidates_exact_approval_without_claim(producer, closure):
    record = await observed(producer)
    authority = RequestAuthority("closed-browser", "alice", "thread", "",
                                 (OperationGrant("private_browser"),))
    case = authority, "private_browser", '{"action":"session_info"}'
    grant = exact(case)
    assert grant.pending.browser_operation is not None
    if closure == "invalidate":
        record.invalidate()
    else:
        browser._REGISTRY.pop(("alice", "thread"))
    producer.calls.clear()
    producer.cdp_calls.clear()
    _, result = await dispatch(case, grant)
    assert result.get("exit_code") == 1 and not grant._claimed, result
    assert producer.calls == producer.cdp_calls == []


@pytest.mark.parametrize("change", ["closed", "target", "loader"])
async def test_page_resource_validation_rejects_closed_or_replaced_observation(producer, change):
    record = await observed(producer)
    captured = record.pages[0]
    if change == "closed":
        record.pages = ()
    else:
        setattr(producer, change, "B" * 32 if change == "target" else "replacement-loader")
        await browser.observe_registered(record)
    with pytest.raises(ValueError):
        captured.validate()
