"""A Linux kernel without namespaces and Landlock (Unraid) follows the same switch as Windows and macOS."""
import pytest

from src import containment


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(containment.sys, "platform", "linux")
    monkeypatch.setattr(containment, "_LINUX_SANDBOX", None)

    def answers(landlock, bwrap=False):
        found = iter(landlock)
        monkeypatch.setattr(containment, "_landlock_available", lambda: next(found))
        monkeypatch.setattr(containment, "_bwrap_available", lambda: bwrap)
    return answers


@pytest.mark.parametrize("landlock, bwrap, expected", [
    ([True], False, True), ([False], True, True), ([False, True], False, True), ([False, False], False, False),
])
def test_sandbox_is_looked_for_and_remembered(linux, landlock, bwrap, expected):
    linux(landlock, bwrap)
    assert [containment._platform_has_sandbox() for _ in range(3)] == [expected] * 3


@pytest.mark.parametrize("sandbox, allowed, live, mode", [
    (False, True, True, containment.MODE_REPORT_ONLY),
    (False, False, True, containment.MODE_ENFORCING),
    (False, True, False, containment.MODE_ENFORCING),
    (True, True, True, containment.MODE_ENFORCING),
])
def test_switch_only_counts_without_a_sandbox(linux, monkeypatch, sandbox, allowed, live, mode):
    from types import SimpleNamespace

    import src.agent_runtime.authority as authority
    import src.settings as settings
    import src.tool_security as tool_security
    linux([sandbox, sandbox])
    monkeypatch.setattr(authority, "active_request_authority",
                        lambda: SimpleNamespace(inherited=False, live_owner_chat=live, owner="admin"))
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(settings, "get_setting", lambda key, default=None: allowed)
    assert containment._effective_mode() == mode
